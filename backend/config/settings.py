import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
REPOSITORY_ROOT = BASE_DIR.parent
load_dotenv(REPOSITORY_ROOT / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ImproperlyConfigured(f"{name} must be a boolean value")


def env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in os.getenv(name, default).split(",") if item.strip()]


APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
DEBUG = env_bool("DEBUG", APP_ENV == "development")

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "joybuy-insecure-development-only")
if APP_ENV not in {"development", "test"} and (
    not SECRET_KEY or SECRET_KEY.startswith("CHANGE_ME") or "insecure" in SECRET_KEY
):
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set to a real secret")

ALLOWED_HOSTS = env_list(
    "DJANGO_ALLOWED_HOSTS",
    # m.localhost 是商城/商家端的手机壳主机名（宽度自动切换会跳到 m. 前缀），
    # 直连 Django 时也要能过 Host 校验。
    "localhost,127.0.0.1,[::1],m.localhost",
)
CSRF_TRUSTED_ORIGINS = env_list(
    "DJANGO_CSRF_TRUSTED_ORIGINS",
    # 3000 商城端 / 5173 平台管理端 / 5174 商家端（三个前端都要能发写请求）
    # localhost 与 127.0.0.1 是不同的 Origin，两个变体都必须配置，
    # 否则用 localhost 访问时所有写请求都会被 CSRF 中间件 403。
    # m.localhost:5174 是商家端手机壳主机名（merchant-web 双壳方案），写请求同样要放行。
    # m.localhost:3000 是商城手机壳主机名 —— 2026-11-24 漏配导致手机端登录/注册全部 403：
    # 经 Nuxt 代理后 Host 被改写成 127.0.0.1:8000，只剩 Origin=http://m.localhost:3000
    # 参与校验，不在白名单就直接 CSRF 失败。
    "http://127.0.0.1:3000,http://127.0.0.1:5173,http://127.0.0.1:5174,"
    "http://localhost:3000,http://localhost:5173,http://localhost:5174,"
    "http://m.localhost:3000,http://m.localhost:5173,http://m.localhost:5174",
)

# 局域网访问（手机 / 同网段电脑）：浏览器直连 nuxt/vite 时 Origin 是本机局域网 IP，
# 例如 http://192.168.1.165:3000，不在上面的白名单里就会让所有写请求 403。
# DEBUG 下自动把本机全部 IPv4 的三个前端端口加进去，换网络/换 IP 都不用改配置。
# 生产不启用该逻辑（生产走真实域名，由 DJANGO_CSRF_TRUSTED_ORIGINS 显式配置）。
if DEBUG:
    import socket as _socket

    def _local_ipv4_addresses() -> set[str]:
        addresses: set[str] = set()
        # UDP connect 不真正发包，但能让系统给出默认出口网卡地址。
        try:
            probe = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            try:
                probe.connect(("8.8.8.8", 80))
                addresses.add(probe.getsockname()[0])
            finally:
                probe.close()
        except OSError:
            pass
        try:
            for info in _socket.getaddrinfo(_socket.gethostname(), None, _socket.AF_INET):
                addresses.add(info[4][0])
        except OSError:
            pass
        return addresses

    for _ip in _local_ipv4_addresses():
        if _ip.startswith("127."):
            continue
        for _port in (3000, 5173, 5174):
            _origin = f"http://{_ip}:{_port}"
            if _origin not in CSRF_TRUSTED_ORIGINS:
                CSRF_TRUSTED_ORIGINS.append(_origin)
        # runserver 绑 0.0.0.0 后，其他设备直连 :8000 时 Host 头是本机局域网 IP，
        # 不在 ALLOWED_HOSTS 里会被 Django 直接 400 (DisallowedHost)。
        if _ip not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_ip)

# ---------------------------------------------------------------------------
# S-09 商家端聊天消息实时到达（WebSocket，DC-03 已拍板用 WS，不用轮询）
# ---------------------------------------------------------------------------
# 默认 **False** 的理由（不要改成 True）：上线顺序必须是「先改 Nginx 放行
# Upgrade，再打开开关」。如果代码默认开启，运维先发后端就会出现：浏览器连
# 不上，Nginx 把 Upgrade 请求当普通 HTTP 处理（400/502），前端连 4403 都拿不
# 到，反而比纯轮询更难排查。开关放 env，由部署动作显式控制，顺序不会被搞反。
CHAT_WS_ENABLED = env_bool("CHAT_WS_ENABLED", False)
# WS 路径**必须**落在 /api/v1/ 下：商家端 staff 会话 cookie 的 path 是
# /api/v1/（见 STAFF_SESSION_COOKIE_PATH），放在 /ws/ 下浏览器根本不会带
# 这个 cookie；要鉴权就只能把 token 塞进 query 串，而 query 串会进 Nginx
# access log / 浏览器历史（需求明令禁止）。所以路径定为 /api/v1/ws/merchant/chat。
CHAT_WS_PATH = "/api/v1/ws/merchant/chat"
# 单实例可跑 InMemoryChannelLayer；**多副本（多进程 gunicorn/daphne 或多机）
# 必须切 redis**：A 实例 publish 的消息，只有订阅了同一个 channel layer 的
# B 实例上的连接才收得到，InMemory 下跨实例直接丢消息、且不会报错。
# 默认值：dev/test 用 memory（本机不一定有 Redis），其余环境用 redis。
# 空串（.env 里写了 `CHAT_WS_LAYER_BACKEND=`）必须按「未配置」处理，
# 否则 load_dotenv 注入的空值会覆盖默认值、直接 raise。
CHAT_WS_LAYER_BACKEND = (
    os.getenv("CHAT_WS_LAYER_BACKEND", "").strip()
    or ("memory" if APP_ENV in {"development", "test"} else "redis")
).lower()
if CHAT_WS_LAYER_BACKEND not in {"memory", "redis"}:
    raise ImproperlyConfigured("CHAT_WS_LAYER_BACKEND must be memory or redis")
CHAT_WS_REDIS_URL = os.getenv("CHAT_WS_REDIS_URL") or os.getenv(
    "REDIS_URL", "redis://127.0.0.1:63790/0"
)

# channels 是**可选依赖**：装不上时 WS 整体不可用，但 HTTP（WSGI）必须照常
# 启动，所以下面所有注册都做存在性判断，绝不 import 失败就崩 settings。
try:  # pragma: no cover - 取决于部署环境装没装 channels
    import channels  # noqa: F401
except ImportError:  # pragma: no cover
    CHANNELS_AVAILABLE = False
else:  # pragma: no cover
    CHANNELS_AVAILABLE = True

INSTALLED_APPS = [
    # daphne 必须排在 django.contrib.staticfiles 之前（它接管 runserver，
    # 让 dev 的 runserver 也能服务 WebSocket）。默认关闭时完全不注册，
    # 现有 WSGI runserver 行为逐字节不变。
    *(["daphne"] if CHANNELS_AVAILABLE and CHAT_WS_ENABLED else []),
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    *(["channels"] if CHANNELS_AVAILABLE else []),
    "rest_framework",
    "common.apps.CommonConfig",
    "accounts_buyers.apps.AccountsBuyersConfig",
    "accounts_staff.apps.AccountsStaffConfig",
    "audit.apps.AuditConfig",
    "merchants.apps.MerchantsConfig",
    "merchant_ops.apps.MerchantOpsConfig",
    "catalog.apps.CatalogConfig",
    "offers.apps.OffersConfig",
    "media.apps.MediaConfig",
    "reviews.apps.ReviewsConfig",
    "crawler_control.apps.CrawlerControlConfig",
    "content.apps.ContentConfig",
    "cart.apps.CartConfig",
    "checkout.apps.CheckoutConfig",
    "orders.apps.OrdersConfig",
    "notifications.apps.NotificationsConfig",
]

MIDDLEWARE = [
    "common.middleware.RequestIdMiddleware",
    # 2026-12-01 用户口径：全平台统一平台时区（TIME_ZONE）展示，
    # 请求头 X-Client-Timezone 不再参与换算，故 ClientTimezoneMiddleware 已停用。
    "django.middleware.security.SecurityMiddleware",
    "accounts_buyers.middleware.BuyerSessionMiddleware",
    "accounts_staff.middleware.StaffSessionMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Channel layer（只在装了 channels 时定义；WSGI 部署完全不读它）。
# 生产多副本必须用 redis：channel layer 就是跨进程/跨机器的消息总线，
# InMemory 只在一个进程内可见 —— 「单实例能跑通、扩到两台就丢消息」是
# 这类功能最典型的翻车方式，扩建前先确认 CHAT_WS_LAYER_BACKEND=redis。
if CHANNELS_AVAILABLE:
    if CHAT_WS_LAYER_BACKEND == "redis":
        CHANNEL_LAYERS = {
            "default": {
                "BACKEND": "channels_redis.core.RedisChannelLayer",
                "CONFIG": {
                    "hosts": [CHAT_WS_REDIS_URL],
                    # capacity=每个 channel 的积压上限；expiry=消息在 Redis 里
                    # 的存活秒数（抢不到消费者的消息 10s 后自动丢弃，避免堆积）。
                    "capacity": 1500,
                    "expiry": 10,
                },
            }
        }
    else:
        CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

database_engine = os.getenv("DJANGO_DATABASE_ENGINE", "mysql").strip().lower()
if database_engine == "sqlite":
    sqlite_name = os.getenv("DJANGO_SQLITE_PATH", str(REPOSITORY_ROOT / "var" / "joybuy.sqlite3"))
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": sqlite_name,
        }
    }
elif database_engine == "mysql":
    mysql_options = {
        "charset": "utf8mb4",
        "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
    }
    # Managed MySQL (e.g. DigitalOcean Managed Database) enforces TLS. Point
    # MYSQL_SSL_CA at the provider CA bundle to enable certificate
    # verification; empty/unset keeps the historical behaviour unchanged.
    mysql_ssl_ca = os.getenv("MYSQL_SSL_CA", "").strip()
    if mysql_ssl_ca:
        mysql_options["ssl"] = {"ca": mysql_ssl_ca}
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.mysql",
            "NAME": os.getenv("MYSQL_DATABASE", "joybuy"),
            "USER": os.getenv("MYSQL_USER", "joybuy"),
            "PASSWORD": os.getenv("MYSQL_PASSWORD", "joybuy_dev_only"),
            "HOST": os.getenv("MYSQL_HOST", "127.0.0.1"),
            "PORT": os.getenv("MYSQL_PORT", "33060"),
            "CONN_MAX_AGE": 60,
            "OPTIONS": mysql_options,
            "TEST": {"CHARSET": "utf8mb4"},
        }
    }
else:
    raise ImproperlyConfigured("DJANGO_DATABASE_ENGINE must be mysql or sqlite")

cache_backend = os.getenv("DJANGO_CACHE_BACKEND", "redis").strip().lower()
if cache_backend == "locmem":
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "joybuy-local-test-cache",
        }
    }
elif cache_backend == "redis":
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": os.getenv("REDIS_URL", "redis://127.0.0.1:63790/0"),
            "KEY_PREFIX": "joybuy",
            "OPTIONS": {
                "socket_connect_timeout": 2,
                "socket_timeout": 2,
            },
        }
    }
else:
    raise ImproperlyConfigured("DJANGO_CACHE_BACKEND must be redis or locmem")

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-gb"
TIME_ZONE = os.getenv("APP_TIME_ZONE", "Europe/London")
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = REPOSITORY_ROOT / "var" / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = REPOSITORY_ROOT / "var" / "media"

# Media storage backend: "local" writes under MEDIA_ROOT (historical default),
# "s3" uploads media objects to MEDIA_S3_BUCKET under MEDIA_S3_PREFIX and keeps
# no local copy (crawler imports and uploads go straight to the bucket).
MEDIA_BACKEND = os.getenv("MEDIA_BACKEND", "local").strip().lower()
MEDIA_S3_BUCKET = os.getenv("MEDIA_S3_BUCKET", "joybuy-media-fra")
MEDIA_S3_PREFIX = os.getenv("MEDIA_S3_PREFIX", "media/")
MEDIA_S3_REGION = os.getenv("MEDIA_S3_REGION", "eu-central-1")
# S3-compatible endpoint (e.g. https://fra1.digitaloceanspaces.com for
# DigitalOcean Spaces). Empty = AWS virtual-host style URLs and the default
# boto3 endpoint; non-empty = path-style URLs against this endpoint.
MEDIA_S3_ENDPOINT = os.getenv("MEDIA_S3_ENDPOINT", "").strip().rstrip("/")
# Canned ACL sent on every put_object (e.g. "public-read" so nginx can
# anonymously proxy the bucket). Empty = no ACL argument, behaviour unchanged.
MEDIA_S3_ACL = os.getenv("MEDIA_S3_ACL", "").strip()
if MEDIA_BACKEND not in {"local", "s3"}:
    raise ImproperlyConfigured("MEDIA_BACKEND must be local or s3")

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SESSION_COOKIE_NAME = "joybuy_django_session"
SESSION_COOKIE_HTTPONLY = True
# Secure 标志默认跟随环境（production/test 之外强制 Secure）。当前生产暂走纯 http
# （无 TLS），浏览器会拒存带 Secure 的 cookie 导致登录/CSRF 全部失效，允许用 env
# 显式关闭作临时降级；配置 TLS 当天删除 .env 里的覆盖行即回滚到默认强制。
SESSION_COOKIE_SECURE = env_bool(
    "DJANGO_SESSION_COOKIE_SECURE", APP_ENV not in {"development", "test"}
)
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SECURE = env_bool("DJANGO_CSRF_COOKIE_SECURE", APP_ENV not in {"development", "test"})
CSRF_COOKIE_SAMESITE = "Lax"
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# HMAC key for source reviewer fingerprints (WP-12); never store reversible ids.
SOURCE_FINGERPRINT_HMAC_KEY = os.getenv("SOURCE_FINGERPRINT_HMAC_KEY", SECRET_KEY)

# Crawler control (WP-13): encrypted account sessions and raw response retention.
CRAWL_SESSION_ENCRYPTION_KEY = os.getenv("CRAWL_SESSION_ENCRYPTION_KEY", SECRET_KEY)
CRAWL_RAW_RETENTION_DAYS = int(os.getenv("CRAWL_RAW_RETENTION_DAYS", "30"))
CRAWL_RAW_ROOT = Path(os.getenv("CRAWL_RAW_ROOT") or str(REPOSITORY_ROOT / "var" / "raw"))

BUYER_SESSION_COOKIE_NAME = os.getenv("BUYER_SESSION_COOKIE_NAME", "joybuy_buyer_session")
# ---------------------------------------------------------------------------
# 会话过期策略（2026-12-01）：三端统一改成「滑动空闲过期」。
#
# 语义：任何一次带有效会话的请求都把会话续到「now + SESSION_IDLE_TTL_SECONDS」；
# 连续 SESSION_IDLE_TTL_SECONDS 内没有任何请求才失效（需重新登录）。不做绝对上限，
# 用户要求「一直在用就一直保持登录」。过期判定的唯一依据是 DB 里的 expires_at，
# 由 accounts_buyers/accounts_staff 的 resolve_*_session 负责滑动续期。
#
# SESSION_COOKIE_LIFETIME_SECONDS 只是浏览器侧兜底：cookie 活得足够久（默认 400 天，
# 也是浏览器对 Max-Age 的上限值），真正的 3 天闲置判定发生在后端 DB。
# ---------------------------------------------------------------------------
SESSION_IDLE_TTL_SECONDS = int(os.getenv("SESSION_IDLE_TTL_SECONDS", str(3 * 24 * 3600)))
SESSION_COOKIE_LIFETIME_SECONDS = int(
    os.getenv("SESSION_COOKIE_LIFETIME_SECONDS", str(400 * 24 * 3600))
)
# 已废弃（2026-12-01）：被 SESSION_IDLE_TTL_SECONDS 取代，仅保留定义兼容外部 env
# 配置与历史文档引用，代码里不再作为会话过期依据。买家原为 14 天绝对过期。
BUYER_SESSION_MAX_AGE_SECONDS = int(os.getenv("BUYER_SESSION_MAX_AGE_SECONDS", "1209600"))
BUYER_SESSION_HMAC_KEY = os.getenv("BUYER_SESSION_HMAC_KEY", SECRET_KEY)
VERIFICATION_CODE_HMAC_KEY = os.getenv("VERIFICATION_CODE_HMAC_KEY", SECRET_KEY)
VERIFICATION_CODE_TEST_MODE = env_bool(
    "VERIFICATION_CODE_TEST_MODE", APP_ENV in {"development", "test"}
)
VERIFICATION_CODE_TTL_SECONDS = int(os.getenv("VERIFICATION_CODE_TTL_SECONDS", "600"))
VERIFICATION_CODE_MAX_ATTEMPTS = int(os.getenv("VERIFICATION_CODE_MAX_ATTEMPTS", "5"))
VERIFICATION_CODE_SEND_LIMIT = int(os.getenv("VERIFICATION_CODE_SEND_LIMIT", "3"))
VERIFICATION_CODE_SEND_WINDOW_SECONDS = int(
    os.getenv("VERIFICATION_CODE_SEND_WINDOW_SECONDS", "3600")
)
BUYER_LOGIN_FAILURE_LIMIT = int(os.getenv("BUYER_LOGIN_FAILURE_LIMIT", "5"))
BUYER_LOGIN_FAILURE_WINDOW_SECONDS = int(os.getenv("BUYER_LOGIN_FAILURE_WINDOW_SECONDS", "900"))
# 登录页 email-first 第一步「这个账号是否存在」的查询限流（docs/17 §4）。
# 该接口天然可被用来枚举账号，所以限额比登录更紧，且命中/未命中都计数。
IDENTIFIER_LOOKUP_LIMIT = int(os.getenv("IDENTIFIER_LOOKUP_LIMIT", "5"))
IDENTIFIER_LOOKUP_WINDOW_SECONDS = int(os.getenv("IDENTIFIER_LOOKUP_WINDOW_SECONDS", "60"))

STAFF_SESSION_COOKIE_NAME = os.getenv("STAFF_SESSION_COOKIE_NAME", "joybuy_staff_session")
# 管理端专用会话 cookie（2026-11-27）。与商家端 handoff 写入的 STAFF cookie 分离：
# 买家「切换商家端」会在商城同域写 staff cookie（正式域名下还会跨子域可见），
# 若不隔离，同浏览器中的管理端登录态会被商家账号会话遮蔽（审核商家后管理员
# 变成该商家账号）。中间件优先读本 cookie，读不到才回退到 STAFF cookie。
STAFF_ADMIN_SESSION_COOKIE_NAME = os.getenv(
    "STAFF_ADMIN_SESSION_COOKIE_NAME", "joybuy_admin_session"
)
# 员工会话要同时服务平台端（/api/v1/admin/*）与商家端（/api/v1/merchant/*），
# 所以作用域是整个 /api/v1/。历史值曾是 "/api/v1/admin/"，见 LEGACY 常量。
STAFF_SESSION_COOKIE_PATH = os.getenv("STAFF_SESSION_COOKIE_PATH", "/api/v1/")
STAFF_SESSION_COOKIE_LEGACY_PATHS = ("/api/v1/admin/",)
# 已废弃（2026-12-01）：被 SESSION_IDLE_TTL_SECONDS 取代，仅保留定义兼容外部 env
# 配置与历史文档引用，代码里不再作为会话过期依据。员工原为 8 小时绝对过期。
STAFF_SESSION_MAX_AGE_SECONDS = int(os.getenv("STAFF_SESSION_MAX_AGE_SECONDS", "28800"))
STAFF_SESSION_HMAC_KEY = os.getenv("STAFF_SESSION_HMAC_KEY", SECRET_KEY)
STAFF_TOTP_ENCRYPTION_KEY = os.getenv("STAFF_TOTP_ENCRYPTION_KEY", SECRET_KEY)
STAFF_TOTP_PERIOD_SECONDS = int(os.getenv("STAFF_TOTP_PERIOD_SECONDS", "30"))
STAFF_TOTP_ALLOWED_DRIFT_STEPS = int(os.getenv("STAFF_TOTP_ALLOWED_DRIFT_STEPS", "1"))
STAFF_LOGIN_FAILURE_LIMIT = int(os.getenv("STAFF_LOGIN_FAILURE_LIMIT", "5"))
STAFF_LOGIN_FAILURE_WINDOW_SECONDS = int(os.getenv("STAFF_LOGIN_FAILURE_WINDOW_SECONDS", "900"))

# 购物端「进入商家中心」的跳转地址（merchant-web 独立应用）。
# 空 = 用当前请求的 Origin 主机 + MERCHANT_WEB_PORT（开发默认 5174），
# 生产必须显式配置，避免把 localhost 地址带回给浏览器。
MERCHANT_WEB_URL = os.getenv("MERCHANT_WEB_URL", "").strip().rstrip("/")
MERCHANT_WEB_PORT = int(os.getenv("MERCHANT_WEB_PORT", "5174"))

# 购物端（storefront）地址：商家端「切换去商城」的 handoff 落地页由后端拼
# （/auth/merchant-handoff?token=...），前端不再自己拼 host。开发默认
# localhost:3000 —— storefront dev server 只绑 ::1/localhost，127.0.0.1 不通。
STOREFRONT_BASE_URL = (
    os.getenv("STOREFRONT_BASE_URL", "http://localhost:3000").strip().rstrip("/")
)

# 购物端三方登录（Facebook / Google，OAuth 2.0 授权码 + PKCE）。
# 回调必须落在**商城同域**：买家会话 cookie 是 host-only（不设 domain），
# 回调落到别的 host 就写不进浏览器会话。所以默认复用 STOREFRONT_BASE_URL，
# 且 Google / Facebook 控制台里登记的重定向 URI 必须与这里拼出来的逐字一致：
#   {OAUTH_REDIRECT_BASE_URL}/api/v1/auth/buyer/oauth/<provider>/callback
# 凭据留空 = 该渠道视为未启用（/oauth/providers 不返回它，前端不渲染按钮）。
OAUTH_REDIRECT_BASE_URL = (
    os.getenv("OAUTH_REDIRECT_BASE_URL") or STOREFRONT_BASE_URL
).strip().rstrip("/")
OAUTH_STATE_TTL_SECONDS = int(os.getenv("OAUTH_STATE_TTL_SECONDS", "600"))
OAUTH_HTTP_TIMEOUT_SECONDS = int(os.getenv("OAUTH_HTTP_TIMEOUT_SECONDS", "10"))
OAUTH_START_LIMIT = int(os.getenv("OAUTH_START_LIMIT", "30"))
OAUTH_START_WINDOW_SECONDS = int(os.getenv("OAUTH_START_WINDOW_SECONDS", "600"))
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
FACEBOOK_OAUTH_APP_ID = os.getenv("FACEBOOK_OAUTH_APP_ID", "").strip()
FACEBOOK_OAUTH_APP_SECRET = os.getenv("FACEBOOK_OAUTH_APP_SECRET", "").strip()
# Graph API 版本集中一处；Facebook 每季度发新版本，升级只改这里。
FACEBOOK_GRAPH_VERSION = os.getenv("FACEBOOK_GRAPH_VERSION", "v23.0").strip() or "v23.0"

# Crisp 客服消息镜像（需求 18 / 批次 V）：商家端、管理端聊天消息旁路镜像到 Crisp Inbox。
# 凭据全部留空 = 镜像直接返回 skipped（只写 CrispMirrorLog，不发任何外部请求、不报错）。
# 优先级：workspace API token > plugin token > website token（同时配置时按此顺序取）。
# CRISP_API_TOKEN_ID/KEY 是「设定 → 工作区 → 进阶设定 → API 令牌」生成的 identifier + key，
# 授权头为 Basic base64(identifier:key)；CRISP_API_TIER 对应 X-Crisp-Tier（默认 website）。
# 注意：官网 token 每日 10,000 次、plugin token 每日 5,000 次，镜像按「一条消息一次 POST」计。
CRISP_WEBSITE_ID = os.getenv("CRISP_WEBSITE_ID", "").strip()
CRISP_WEBSITE_TOKEN = os.getenv("CRISP_WEBSITE_TOKEN", "").strip()
CRISP_PLUGIN_ID = os.getenv("CRISP_PLUGIN_ID", "").strip()
CRISP_PLUGIN_TOKEN = os.getenv("CRISP_PLUGIN_TOKEN", "").strip()
CRISP_API_TOKEN_ID = os.getenv("CRISP_API_TOKEN_ID", "").strip()
CRISP_API_TOKEN_KEY = os.getenv("CRISP_API_TOKEN_KEY", "").strip()
CRISP_API_TIER = os.getenv("CRISP_API_TIER", "website").strip() or "website"
# 平台客服（from=operator）消息在 Crisp 气泡上显示的昵称；留空用默认「Joybuy 客服」。
CRISP_PLATFORM_NICKNAME = os.getenv("CRISP_PLATFORM_NICKNAME", "").strip()

# 迭代07 第九章：Crisp 删除同步（Plugin Hooks）。
# ``CRISP_WEBHOOK_SECRET`` 是 Marketplace → 插件 → Tokens → Signing Secret 的值，
# **绝不写进仓库/文档/代码**，只从环境变量注入；留空 = 端点拒收一切删除事件（只回
# 200 + reason=no_secret 并记 error 日志），绝不进入删除逻辑。
CRISP_WEBHOOK_SECRET = os.getenv("CRISP_WEBHOOK_SECRET", "").strip()
# 过渡开关（默认 false）：产线还没把插件的 webhook 目标从 Website Hooks 切到
# Plugin Hooks 时，从 Website Hooks 打来的请求**没有**签名头。置 true = 无签名也
# 接受（按「未验签」处理并记 warning），仅用于切换期；切完并配好密钥后**必须置 0**。
# 注意：带了签名但验签失败时，无论本开关如何都丢弃（绝不放过错签）。
CRISP_ALLOW_UNSIGNED = env_bool("CRISP_ALLOW_UNSIGNED", False)
# 总开关：异常时改成 false = 只记录不删除（job 直接 SKIPPED）。
CRISP_DELETE_SYNC_ENABLED = env_bool("CRISP_DELETE_SYNC_ENABLED", True)
# 延迟窗口：入队后多少秒才物理删除（60–300，窗口内可撤销，最终态仍无痕）。
CRISP_DELETE_DELAY_SECONDS = int(os.getenv("CRISP_DELETE_DELAY_SECONDS", "60"))
# 熔断：60 秒内同类型删除事件超过阈值 → 不再自动执行，转人工（文档 9.8）。
CRISP_DELETE_CIRCUIT_SESSION_PER_MIN = int(
    os.getenv("CRISP_DELETE_CIRCUIT_SESSION_PER_MIN", "3")
)
CRISP_DELETE_CIRCUIT_MESSAGE_PER_MIN = int(
    os.getenv("CRISP_DELETE_CIRCUIT_MESSAGE_PER_MIN", "20")
)

if APP_ENV not in {"development", "test"}:
    if VERIFICATION_CODE_TEST_MODE:
        raise ImproperlyConfigured("VERIFICATION_CODE_TEST_MODE cannot be enabled outside dev/test")
    for secret_name, secret_value in (
        ("BUYER_SESSION_HMAC_KEY", BUYER_SESSION_HMAC_KEY),
        ("VERIFICATION_CODE_HMAC_KEY", VERIFICATION_CODE_HMAC_KEY),
        ("STAFF_SESSION_HMAC_KEY", STAFF_SESSION_HMAC_KEY),
        ("STAFF_TOTP_ENCRYPTION_KEY", STAFF_TOTP_ENCRYPTION_KEY),
        ("SOURCE_FINGERPRINT_HMAC_KEY", SOURCE_FINGERPRINT_HMAC_KEY),
        ("CRAWL_SESSION_ENCRYPTION_KEY", CRAWL_SESSION_ENCRYPTION_KEY),
    ):
        if not secret_value or secret_value.startswith("CHANGE_ME") or secret_value == SECRET_KEY:
            raise ImproperlyConfigured(f"{secret_name} must be an independent production secret")

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("MAIL_HOST", "127.0.0.1")
EMAIL_PORT = int(os.getenv("MAIL_PORT", "1025"))
EMAIL_USE_TLS = env_bool("MAIL_USE_TLS", False)
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", "Joybuy Local <noreply@localhost>")

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "common.exceptions.api_exception_handler",
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"json": {"()": "common.logging.JsonFormatter"}},
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
        }
    },
    "root": {
        "handlers": ["console"],
        "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
    },
    "loggers": {
        "django.server": {
            "handlers": ["console"],
            "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
            "propagate": False,
        }
    },
}
