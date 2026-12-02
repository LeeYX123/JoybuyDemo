"""Crisp 客服消息镜像（需求 18 / 批次 V）。

自有 ``SupportConversation`` / ``SupportMessage`` 仍是唯一事实源；本模块把商家端、
管理端聊天里「商家 ↔ 系统客服」的消息旁路镜像到 Crisp，让系统客服在 Crisp Inbox
里以统一会话工作。设计约束（见 ``var/crisp_integration_research_20261122/research.md``）：

- ``from=operator`` 无法指定操作者身份，且**客服端 Inbox 不认消息级 ``user.nickname``**
  （只影响访客端 chatbox）→ 客服侧区分靠**会话 meta nickname**（``🟢 买家 → 🟠 商家ID``
  一类的三段式标题）；消息正文保持干净，不用 ``[商家]``/``[平台]`` 前缀；消息
  ``user.nickname`` 仍传（chatbox 加分项）；
- 会话 ``PATCH .../meta`` 补 ``nickname``/``email``，Inbox 列表不再显示 anonymous；
  历史会话 meta 为空时，下次发消息自动补写一次（进程内缓存，失败只 warning）；
- 2026-11-29 起 meta 还带 **结构化数据**：``data`` = 场景 + 双方 public_id
  （``thread`` / ``scenario`` / ``buyer_id`` / ``merchant_id``），``segments`` =
  场景中文名（Inbox 标签筛选）。实测真实会话 PATCH 后 GET 回读，``data``/``segments``
  均原样保存（无清洗、无需后台预建）；标题口径不变，ID 不再挤在标题里；
- 新建会话后必须有一条 ``from=user`` 的消息才会进 Inbox；
- 建会话无幂等键、无自定义 session_id → ``CrispMirrorSession`` 落库映射；
- 每条消息带 ``fingerprint``（必须是 number：取 ``sha256(thread_key:message_id)`` 前 48 bit），
  Crisp 侧也能据此去重；
- 未配置 token → 返回 ``skipped`` 且不发任何 HTTP（只写一条日志，便于排查）；
- 任何 HTTP 失败都不抛给主流程，写 ``CrispMirrorLog`` 后由后续重试/命令补发。
- 迭代07 S-31：Crisp 侧会话可能被删除/合并 → ``CrispMirrorSession`` 记录状态机，
  仅 404/410（或 400 + 明确文案）判为「会话失效」并自愈重建 1 次（冷却 60s、
  10min 内 5 次熔断、整段 ≤2s）；429/401/403/5xx 只记错误，绝不重建。
- 迭代07 S-30：买家改名后 ``refresh_titles_for_buyer`` 用 ``force`` 补写会话
  meta 标题（``bp:`` / ``bm:`` 两类线程），单条失败不影响改名本身。
"""

import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from merchant_ops.models import (
    CrispMirrorLog,
    CrispMirrorSession,
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatMessage,
    SupportChatThread,
    SupportConversation,
    SupportMessage,
)

logger = logging.getLogger(__name__)

API_BASE_URL = "https://api.crisp.chat/v1"
REQUEST_TIMEOUT_SECONDS = 5
# 一次调用最多 2 次 HTTP 尝试（1 次同步 + 1 次重试），避免在请求线程里长时间阻塞。
MAX_HTTP_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 0.5

SENDER_MERCHANT = "merchant"
SENDER_PLATFORM = "platform"
SENDER_USER = "user"
# 批次 AA（需求 23.2 / Q8）：``merchant:``（商家 ↔ 平台）线程里商家消息改成
# ``from=user`` + 昵称=店名 —— 该线程的 Crisp 访客本来就是商家，语义正确；
# ``bm:``（买家 ↔ 商家）线程的访客是买家，商家仍用 ``SENDER_MERCHANT``（operator），
# 否则商家会顶替买家的访客身份。
SENDER_MERCHANT_VISITOR = "merchant_visitor"

STATUS_SKIPPED = "skipped"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_DUPLICATE = "duplicate"

# ---------------------------------------------------------------------------
# 图片（文件）消息
#
# 2026-12-01：用户实测「商家发图，Crisp 客服端只收到文字」。根因是这里只拼
# ``type=text`` 的 payload。Crisp REST API v1「Send A Message In Conversation」
# 的文件消息（文档里的 Send File Message 示例）是：
#
#   {"type": "file", "from": "operator", "origin": "chat",
#    "content": {"name": "Thats awesome.jpg",
#                "url": "https://storage.crisp.chat/.../x.jpg",
#                "type": "image/jpeg"}}
#
# 即 ``content`` 是对象，``name`` / ``url`` / ``type``（MIME）三个键都是必需项；
# 一条消息只能带一张图 → 本地一条含 N 张图的消息要发 N 条 file 消息。
# Crisp 服务器要自己 GET 这个 ``url``，所以 localhost / 内网 / 相对 ``/media/``
# 地址在生产一律发不出去（必须拼成公网绝对地址或降级，见 ``public_file_url``）。
# 2026-12-01 补充：实测 Crisp 的发送接口**不校验** url 可达性（回环地址也 202 接受），
# 图片是客服浏览器渲染时才去取的 → dev 用 ``CRISP_MEDIA_ALLOW_LOCAL`` 放行回环地址，
# 生产仍禁止（见 ``media_allow_local``）。
# ---------------------------------------------------------------------------
MESSAGE_TYPE_TEXT = "text"
MESSAGE_TYPE_FILE = "file"
# 同一本地消息拆成多条投递时的日志/指纹后缀（重试沿用同一指纹，不重复发）。
IMAGE_PART_SUFFIX = ":img:"
# 图片地址不可公网访问时的降级文案前缀（客服至少能看到「这条消息带图」）。
IMAGE_DEGRADED_PREFIX = "[图片]"
# 生产环境媒体对外的站点根（本仓库 /media/ 由 https://www.joyfumi.com 提供）。
# 可用 env ``CRISP_MEDIA_PUBLIC_BASE_URL`` 覆盖（如换 CDN/对象存储域名）。
DEFAULT_PUBLIC_MEDIA_BASE = "https://www.joyfumi.com"
# dev（``APP_ENV=development/test``）的媒体站点根：本地 runserver。
# 2026-12-01 修：以前 dev 默认返回空串 → ``/media/...`` 必然降级成「[图片] 路径」文本，
# 客服在 Crisp 里永远看不到图。实测 Crisp API 接受 ``http://127.0.0.1:8000/media/...``
# 的 file 消息（202 dispatched，不校验可达性），Inbox 在**客服自己的浏览器**里渲染时
# 才去取这个地址 —— 本机 dev 场景下能取到。开关见 ``media_allow_local()``。
DEFAULT_DEV_MEDIA_BASE = "http://127.0.0.1:8000"
DEFAULT_FILE_NAME = "image"
DEFAULT_IMAGE_MIME = "image/jpeg"
# 回环地址：生产绝不允许（Crisp 客服浏览器访问不到），dev 由 ``CRISP_MEDIA_ALLOW_LOCAL``
# 放行（默认 dev=true / 生产=false）。
_LOOPBACK_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
# 本机 / 容器内 / 内网 / 局域网域名：Crisp 服务器一定访问不到，必须降级。
# 注意：不拦 ``.test``/``.example`` 这类保留 TLD（生产不会用它们，测试里当公网域名用）。
_LOCAL_HOSTNAMES = frozenset(
    {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
)
_LOCAL_HOST_SUFFIXES = (".local", ".localhost", ".internal")
_PRIVATE_HOST_RE = re.compile(r"^(10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.)")

# 新会话的第一条 from=user 消息：Crisp 收到它才会把会话推进 Inbox。
# 文案为官方客服英文问候（2026-12-01 按用户要求替换原来的 "Conversation started"）。
SESSION_OPENING_MESSAGE = (
    "Hello, this is Joybuy official customer service. How can we help you today?"
)
# 平台（系统客服）消息在气泡上显示的昵称；可在 settings/env 用 CRISP_PLATFORM_NICKNAME 覆盖。
DEFAULT_PLATFORM_NICKNAME = "Joybuy 客服"
# Crisp meta nickname 长度未实测，按调研建议本地截断，避免超长被拒。
META_NICKNAME_MAX_LENGTH = 40
# 2026-11-29：Inbox 会话标题改为带角色 emoji 的「左 → 右」，三个场景都保留双方
# 身份：买家在左用 🟢、商家在左（merchant: 线程）用 🟠，中间 `` → ``（前后各一空格）。
# 平台侧在**标题**里固定写「JoyBuy客服」（注意大小写、且**不加 emoji**）——它与消息
# 气泡上的 ``CRISP_PLATFORM_NICKNAME``（默认「Joybuy 客服」）是两个口径，不要合并/复用。
# 注意箭头：2026-12-02 起由 ``➡️``（U+27A1 + U+FE0F 两个码位、且作为 emoji 变体渲染时
# 占宽明显大于一个字符，Crisp Inbox 列表里会被显示成 ``>`` 并挤压后文）改为 ``→``
# （U+2192，单码位，``len()`` 算 1）。改后 40 字上限下左侧名字多出 1 字空间；
# 截断只动名字，emoji/箭头属于固定部分，永远完整保留。
META_EMOJI_BUYER = "🟢"
META_EMOJI_MERCHANT = "🟠"
META_TITLE_ARROW = "→"
META_TITLE_PLATFORM_NAME = "JoyBuy客服"
# 名牌缺失时的退化名：避免出现「🟢  → JoyBuy客服」这种空头标题。
META_TITLE_BUYER_FALLBACK = "买家"
META_TITLE_MERCHANT_FALLBACK = "商家"
# 标题里「左右两侧分别是谁」：决定 emoji 前缀。平台侧无 emoji。
META_TITLE_ROLE_BUYER = "buyer"
META_TITLE_ROLE_MERCHANT = "merchant"
META_TITLE_ROLE_PLATFORM = "platform"

# 会话 meta.data 里的线程类型（与 ``thread_key`` 前缀一致）与中文场景名。
# ``segments`` 用同一个场景名（Inbox 标签筛选）。三种场景固定，不新增。
META_THREAD_BUYER_PLATFORM = "bp"
META_THREAD_BUYER_MERCHANT = "bm"
META_THREAD_MERCHANT_PLATFORM = "merchant"
SCENARIO_BUYER_PLATFORM = "买家咨询平台"
SCENARIO_BUYER_MERCHANT = "买家咨询商家"
SCENARIO_MERCHANT_PLATFORM = "商家咨询平台"


class CrispRequestError(RuntimeError):
    """Crisp REST 调用失败（网络错误、非 2xx、响应无法解析）。

    ``status`` 是 HTTP 状态码（网络错误/超时时为 ``None``）——S-31 的失败分类
    （会话失效 / 限流 / 凭据 / 远端故障）必须先拿到码，不能只靠异常文案。
    """

    def __init__(self, message: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------------------
# S-31 P0：失败分类 + 会话失效自愈
#
# 只有「会话在 Crisp 侧真的不存在」才允许重建（重建会产生一条新会话，Inbox 里
# 很显眼）；限流 / 凭据 / 远端故障一律**不重建**，否则一次 429 或 401 就会把
# 所有线程的会话都刷成新会话。判定集中在 ``is_session_invalid``。
# ---------------------------------------------------------------------------
# 会话已不存在：404/410 是权威信号；Crisp 偶尔用 400 + 明确文案表达同一件事，
# 所以 400 才允许看 body，其它 4xx（401/403/429/422…）绝不算失效。
SESSION_INVALID_STATUSES = frozenset({404, 410})
SESSION_INVALID_BODY_MARKERS = (
    "not_found",
    "the route does not exist",
    "invalid session",
    "session not found",
    "conversation not found",
)

# 自愈状态（与 ``CrispMirrorSession.Status`` 取值一致，这里只做本地常量便于读）。
SESSION_STATUS_ACTIVE = "active"
SESSION_STATUS_STALE = "stale"
SESSION_STATUS_REBUILDING = "rebuilding"
SESSION_STATUS_BROKEN = "broken"
# 同一线程 60s 内只重建一次（防抖）；10min 内最多 5 次，超过即熔断。
REBUILD_COOLDOWN_SECONDS = 60
REBUILD_BREAKER_COUNT = 5
REBUILD_BREAKER_WINDOW_SECONDS = 600
# 自愈整段（建会话 + PATCH meta + 重发）的总预算：超过就置 STALE 交给 P1 对账，
# 绝不在请求线程里无限等。
REBUILD_TOTAL_TIMEOUT_SECONDS = 2.0
# 等别的请求重建完成时的轮询间隔。
REBUILD_WAIT_INTERVAL_SECONDS = 0.02
# ``REBUILDING`` 超过这个时长还没写回（进程崩溃/被杀）就允许别的请求接手，
# 避免一行卡在「重建中」让该线程永久失败。
REBUILDING_STALE_SECONDS = 30


def _coerce_status(resp_status) -> int:
    try:
        return int(resp_status)
    except (TypeError, ValueError):
        return 0


def is_session_invalid(resp_status, body_text: str = "") -> bool:
    """Crisp 的这次失败是否代表「会话已不存在」（唯一允许重建的情形）。

    - ``404`` / ``410`` → 失效；
    - ``401`` / ``403``（凭据）/ ``429``（限流）→ 明确不是失效，即便文案里
      出现 not_found 也不能重建；
    - 其它 5xx / 超时（status=0）→ 远端故障，不是失效；
    - ``400`` 且 body 明确说会话/路由不存在 → 失效（Crisp 少数路由的文案口径）；
      其它 4xx（400 无标记、422 等）→ 不是失效。
    """

    status = _coerce_status(resp_status)
    if status in SESSION_INVALID_STATUSES:
        return True
    if status != 400:
        return False
    text = str(body_text or "").lower()
    return any(marker in text for marker in SESSION_INVALID_BODY_MARKERS)


def _error_summary(exc: CrispRequestError, limit: int = 300) -> str:
    """异常 → 落库的短摘要（单行、截断）。"""

    text = str(exc or "").replace("\n", " ").strip()
    return text[:limit]


def crisp_config() -> dict:
    """当前进程读到的 Crisp 配置（settings 启动时从 env 读一次）。"""

    return {
        "website_id": getattr(settings, "CRISP_WEBSITE_ID", "") or "",
        "website_token": getattr(settings, "CRISP_WEBSITE_TOKEN", "") or "",
        "plugin_id": getattr(settings, "CRISP_PLUGIN_ID", "") or "",
        "plugin_token": getattr(settings, "CRISP_PLUGIN_TOKEN", "") or "",
        "api_token_id": getattr(settings, "CRISP_API_TOKEN_ID", "") or "",
        "api_token_key": getattr(settings, "CRISP_API_TOKEN_KEY", "") or "",
        "api_tier": getattr(settings, "CRISP_API_TIER", "") or "website",
        "platform_nickname": platform_nickname(),
    }


def platform_nickname() -> str:
    """平台客服消息的显示名（settings.CRISP_PLATFORM_NICKNAME，默认「Joybuy 客服」）。"""

    value = (getattr(settings, "CRISP_PLATFORM_NICKNAME", "") or "").strip()
    return value or DEFAULT_PLATFORM_NICKNAME


def is_configured() -> bool:
    """有 website id + 任一凭据才认为可镜像；缺任意一项都静默跳过。"""

    config = crisp_config()
    if not config["website_id"]:
        return False
    return bool(
        (config["api_token_id"] and config["api_token_key"])
        or config["website_token"]
        or (config["plugin_id"] and config["plugin_token"])
    )


def _credentials() -> tuple[str, str, str]:
    """返回 ``(identifier, key, tier)``。

    优先级：workspace API token > plugin token > website token。API token 的
    identifier/key 即后台「API 令牌」的 identifier + key，tier 由 ``CRISP_API_TIER``
    指定（官网 workspace 令牌用默认 ``website``）。
    """

    config = crisp_config()
    if config["api_token_id"] and config["api_token_key"]:
        return config["api_token_id"], config["api_token_key"], config["api_tier"]
    if config["plugin_id"] and config["plugin_token"]:
        return config["plugin_id"], config["plugin_token"], "plugin"
    return config["website_id"], config["website_token"], "website"


def _error_detail(exc: urllib.error.HTTPError, limit: int = 300) -> str:
    """读取 HTTP 错误响应体（截断），用于 CrispRequestError 文案；读失败不影响主流程。"""

    try:
        body = exc.read() or b""
    except Exception:  # noqa: BLE001 - 读错误体失败只影响文案
        return ""
    text = body.decode("utf-8", "replace").strip().replace("\n", " ")
    if not text:
        return ""
    return f" body={text[:limit]}"


def _http_request(
    method: str, path: str, payload: dict | None, timeout: float | None = None
) -> dict:
    """向 Crisp 发一次 REST 请求；所有网络/协议错误统一抛 CrispRequestError。

    抽成单一函数便于测试 mock（测试绝不真连 Crisp）。``timeout`` 供入站同步
    （``crisp_inbound``）按请求线程预算收紧，默认仍用 ``REQUEST_TIMEOUT_SECONDS``。
    """

    identifier, key, tier = _credentials()
    token = base64.b64encode(f"{identifier}:{key}".encode()).decode()
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(API_BASE_URL + path, data=body, method=method)
    request.add_header("Authorization", f"Basic {token}")
    request.add_header("X-Crisp-Tier", tier)
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")

    try:
        with urllib.request.urlopen(
            request, timeout=timeout or REQUEST_TIMEOUT_SECONDS
        ) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        # 把 Crisp 返回的错误体摘要带进异常：排查 401/403 时必须看到 reason。
        # S-31：同时带上状态码，供 ``is_session_invalid`` 做失败分类。
        raise CrispRequestError(
            f"{method} {path} -> HTTP {exc.code}{_error_detail(exc)}", status=exc.code
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CrispRequestError(f"{method} {path} -> {exc}") from exc

    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise CrispRequestError(f"{method} {path} -> invalid JSON response") from exc


def _http_post(path: str, payload: dict | None, timeout: float | None = None) -> dict:
    return _http_request("POST", path, payload, timeout=timeout)


def _http_patch(path: str, payload: dict | None, timeout: float | None = None) -> dict:
    return _http_request("PATCH", path, payload, timeout=timeout)


def _http_get(path: str, payload: dict | None = None) -> dict:
    # ``payload`` 只是为了满足 ``_request_with_retry`` 的统一调用约定 ``send(path, payload)``。
    # 批次 AA 修：这个签名以前只有 ``path``，``_get_with_retry`` 传两个参数会抛 TypeError，
    # 导致"已存在会话"的补写 meta 分支一进来就崩，后续消息全部不再镜像（只在真机才复现，
    # 测试里 ``_http_get`` 一直被 mock，所以没暴露）。
    return _http_request("GET", path, None)


def _request_with_retry(method: str, send, path: str, payload: dict | None) -> dict:
    """1 次同步尝试 + 最多 1 次重试；两次都失败才抛 CrispRequestError。

    ``send`` 是单次发送函数（``_http_post`` / ``_http_patch``），单独传入便于测试 mock。
    """

    last_error: CrispRequestError | None = None
    for attempt in range(1, MAX_HTTP_ATTEMPTS + 1):
        try:
            return send(path, payload)
        except CrispRequestError as exc:
            last_error = exc
            if attempt < MAX_HTTP_ATTEMPTS and RETRY_DELAY_SECONDS:
                time.sleep(RETRY_DELAY_SECONDS)
    raise last_error if last_error else CrispRequestError(f"{method} {path} failed")


def _post_with_retry(path: str, payload: dict | None) -> dict:
    return _request_with_retry("POST", _http_post, path, payload)


def _patch_with_retry(path: str, payload: dict | None) -> dict:
    return _request_with_retry("PATCH", _http_patch, path, payload)


def _get_with_retry(path: str) -> dict:
    return _request_with_retry("GET", _http_get, path, None)


# 2026-12-03（用户实测）：Crisp Inbox 里 **pending 的会话是浅蓝底**（官方文档：
# “Pending conversations use a light blue background”，含义=访客还没收到过客服回复）。
# 我们的会话全部由 API 创建、消息也由 API 发出，Crisp 不会自动把状态从 pending
# 推成 unresolved ⇒ 整个列表清一色浅蓝，已读未读看起来一样。
# 既然我们明确知道"这一侧已经回复过"，就在出站 operator 消息成功后显式推进状态。
_STATE_PATCHED: set[str] = set()
STATE_UPDATE_TIMEOUT_SECONDS = 3.0


def mark_conversation_unresolved(session_id: str) -> bool:
    """把会话状态推到 ``unresolved``（best-effort，失败只记日志）。

    同一进程内每个 session 只推一次（新访客消息不会把状态打回 pending，
    重复 PATCH 没有意义，也省 Crisp 的限流额度）。
    """

    sid = str(session_id or "").strip()
    if not sid or not is_configured() or sid in _STATE_PATCHED:
        return False
    try:
        _http_request(
            "PATCH",
            f"/website/{crisp_config()['website_id']}/conversation/{sid}/state",
            {"state": "unresolved"},
            timeout=STATE_UPDATE_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - 状态推进失败绝不影响消息投递
        logger.debug("crisp conversation state patch failed: %s", sid)
        return False
    if len(_STATE_PATCHED) > 2000:
        _STATE_PATCHED.clear()
    _STATE_PATCHED.add(sid)
    return True


def _conversation_path(session_id: str) -> str:
    return f"/website/{crisp_config()['website_id']}/conversation/{session_id}/message"


def _conversation_meta_path(session_id: str) -> str:
    return f"/website/{crisp_config()['website_id']}/conversation/{session_id}/meta"


def _conversation_unread_path(session_id: str) -> str:
    """Mark Conversation As Unread 路由（``PATCH .../unread``，body ``{"from":"user"}``）。"""

    return f"/website/{crisp_config()['website_id']}/conversation/{session_id}/unread"


def _extract_session_id(response: dict) -> str:
    data = response.get("data") if isinstance(response, dict) else None
    if isinstance(data, dict):
        return str(data.get("session_id") or "").strip()
    return ""


def patch_conversation_meta(
    session_id: str,
    nickname: str = "",
    email: str = "",
    data: dict | None = None,
    segments: list[str] | None = None,
    timeout: float | None = None,
) -> bool:
    """给 Crisp 会话补 ``nickname``/``email``/``data``/``segments``。

    只把**有值**的键放进请求体（空字符串/空 dict/空列表一律不带，避免把 Crisp
    已存的值清空）。``data`` 是结构化元数据（场景 + 双方 public_id），``segments``
    是 Inbox 标签；实测两者都会被原样保存。

    ``timeout`` 只给自愈路径用（整段 ≤2s 预算）：此时**不重试**，单次超时即失败。
    常规路径传 ``None``，沿用「1 次同步 + 1 次重试」。

    失败只记 warning、返回 False，绝不影响后续发消息（Inbox 仍能用，只是缺元数据）。
    """

    body: dict = {}
    nickname = (nickname or "").strip()[:META_NICKNAME_MAX_LENGTH]
    if nickname:
        body["nickname"] = nickname
    email = (email or "").strip()
    if email:
        body["email"] = email
    if isinstance(data, dict) and data:
        body["data"] = dict(data)
    if segments:
        cleaned = [str(item).strip() for item in segments if str(item).strip()]
        if cleaned:
            body["segments"] = cleaned
    if not body:
        return False

    try:
        if timeout is None:
            _patch_with_retry(_conversation_meta_path(session_id), body)
        else:
            _http_patch(_conversation_meta_path(session_id), body, timeout=timeout)
    except CrispRequestError as exc:
        logger.warning(
            "crisp conversation meta patch failed",
            extra={"event": "crisp_meta_patch_failed", "session_id": session_id},
        )
        logger.debug("crisp meta patch error: %s", exc)
        return False
    return True


def fetch_conversation_meta(session_id: str) -> dict | None:
    """读会话 meta；失败只记 warning 并返回 None（不阻塞发消息）。"""

    try:
        response = _get_with_retry(_conversation_meta_path(session_id))
    except CrispRequestError as exc:
        logger.warning(
            "crisp conversation meta fetch failed",
            extra={"event": "crisp_meta_fetch_failed", "session_id": session_id},
        )
        logger.debug("crisp meta fetch error: %s", exc)
        return None
    data = response.get("data") if isinstance(response, dict) else None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------------------
# 商家回复的未读提醒（2026-12-01）
#
# ``bm:``（买家 ↔ 商家）线程里商家回复以 ``from=operator`` 发进 Crisp —— Crisp
# **不会为操作员自己的消息响铃**，客服端「能看到内容但没叮咚」。API 侧能做的
# 上限：把会话标回「未读」（``PATCH .../unread``，body ``{"from":"user"}``），
# 会话在客服端 Inbox 显示未读角标（浏览器/桌面通知仍取决于客服自己的 Crisp
# 通知设置；真正的响铃只对访客来信触发）。
#
# 覆盖范围（拍板）：``bm:`` 线程的商家消息（operator）与 ``merchant:`` 线程的
# 平台客服消息（operator）。``merchant:`` 线程里商家的消息本来就是
# ``from=user``（访客来信，Crisp 自会响铃），``bp:``/``bpg:`` 线程不在本次范围。
# 开关 ``CRISP_MARK_UNREAD_ON_OPERATOR_MESSAGE`` 默认开，env/settings 可关。
# ---------------------------------------------------------------------------

UNREAD_MARK_FROM = "user"


def mark_unread_on_operator_message() -> bool:
    """开关 ``CRISP_MARK_UNREAD_ON_OPERATOR_MESSAGE``（默认 True，env 可关）。"""

    return _as_bool(_raw_setting_or_env("CRISP_MARK_UNREAD_ON_OPERATOR_MESSAGE"), True)


def _thread_needs_operator_unread(thread_key: str, sender_kind: str) -> bool:
    """该条镜像消息是否属于「operator 发言、需要标回未读」的范围。"""

    if sender_kind == SENDER_MERCHANT:
        # ``bm:``（买家 ↔ 商家）：商家回复是 operator，Crisp 不响铃 → 标未读。
        return thread_key.startswith(f"{META_THREAD_BUYER_MERCHANT}:")
    if sender_kind == SENDER_PLATFORM:
        # ``merchant:``（商家 ↔ 平台）：平台客服回复也是 operator → 标未读。
        return thread_key.startswith(f"{META_THREAD_MERCHANT_PLATFORM}:")
    return False


def mark_conversation_unread(session_id: str) -> bool:
    """把 Crisp 会话标回「未读」（Inbox 显示未读角标）。

    失败只记 warning、返回 False，**绝不影响消息投递**（unread 只是提醒增强）。
    """

    try:
        _patch_with_retry(
            _conversation_unread_path(session_id), {"from": UNREAD_MARK_FROM}
        )
    except CrispRequestError as exc:
        logger.warning(
            "crisp mark conversation unread failed",
            extra={
                "event": "crisp_mark_unread_failed",
                "session_id": session_id,
            },
        )
        logger.debug("crisp mark unread error: %s", exc)
        return False
    return True


# 本进程内 meta 已补全（nickname + data + segments）的会话：历史会话只补一次，
# 避免每条消息都 GET。补写失败不进集合，下次发消息再试。
_META_READY: set[str] = set()


def _meta_data_complete(meta: dict, data: dict, segments: list[str] | None) -> bool:
    """meta 里的 ``data``（以及有场景时的 ``segments``）是否已经写过。"""

    existing_data = meta.get("data")
    if not isinstance(existing_data, dict) or not existing_data:
        return False
    if segments:
        existing_segments = meta.get("segments")
        if not existing_segments:
            return False
    return True


def _backfill_conversation_meta(
    session_id: str,
    nickname: str,
    email: str = "",
    data: dict | None = None,
    segments: list[str] | None = None,
    force: bool = False,
) -> bool:
    """历史会话 meta 缺内容时补写（幂等）：先 GET，只补缺的部分再 PATCH。

    2026-11-29 起不再只看 nickname：``nickname`` 已有但 ``data``/``segments`` 缺失
    时也补一次（老会话都在这一批里）。结果缓存到本进程的 ``_META_READY``（语义 =
    nickname + data + segments 都已就绪）：无缺项或补写成功后不再重复读。
    GET/PATCH 失败都不抛出（只 warning），下次发消息时再试。

    ``force=True``（迭代07 S-30 方案 B：买家改名后刷新标题）：忽略「标题已存在」
    的短路，并且**清掉本进程缓存**，保证这次一定 GET + PATCH 覆盖旧昵称。
    """

    if force:
        _META_READY.discard(session_id)
    elif session_id in _META_READY:
        return False
    wants_nickname = bool((nickname or "").strip())
    wants_data = bool(data)
    if not wants_nickname and not wants_data:
        return False
    meta = fetch_conversation_meta(session_id)
    if meta is None:
        return False

    body: dict = {}
    if wants_nickname and (force or not (meta.get("nickname") or "").strip()):
        body["nickname"] = nickname
        if (email or "").strip():
            body["email"] = email
    if wants_data and not _meta_data_complete(meta, data, segments):
        body["data"] = data
        if segments:
            body["segments"] = segments
    if not body:
        _META_READY.add(session_id)
        return False
    if patch_conversation_meta(session_id, **body):
        _META_READY.add(session_id)
        return True
    return False


def ensure_session(
    thread_key: str,
    nickname: str = "",
    occurred_at: datetime | None = None,
    email: str = "",
    data: dict | None = None,
    segments: list[str] | None = None,
) -> str:
    """取（或首次创建）线程对应的 Crisp 会话 id。

    首次创建顺序：``POST /conversation`` → 落库映射 → ``PATCH .../meta``（会话昵称/
    邮箱/结构化数据/标签）→ 发一条 ``from=user`` 的官方客服问候
    （``SESSION_OPENING_MESSAGE``）。先落库
    再发首消息，避免首消息失败后重试又建一个会话。``occurred_at`` 用于把开场消息时间
    排在正式消息之前（Inbox 列表取最新一条做预览）。

    会话已存在时只做一次「meta 缺什么补什么」检查（历史会话是 anonymous / 无 data 的）。
    """

    existing = CrispMirrorSession.objects.filter(thread_key=thread_key).first()
    if existing is not None:
        _backfill_conversation_meta(
            existing.session_id, nickname, email, data=data, segments=segments
        )
        return existing.session_id

    response = _post_with_retry(f"/website/{crisp_config()['website_id']}/conversation", None)
    session_id = _extract_session_id(response)
    if not session_id:
        raise CrispRequestError("create conversation returned no session_id")

    session, created = CrispMirrorSession.objects.get_or_create(
        thread_key=thread_key, defaults={"session_id": session_id}
    )
    if not created:
        # 并发下别的线程先落库：复用它的会话，丢弃本次刚建的孤儿会话。
        return session.session_id

    # 先补 meta 再发首消息：Inbox 里一出现会话就带昵称/场景标签（失败仅记日志，不阻塞）。
    if patch_conversation_meta(
        session_id, nickname=nickname, email=email, data=data, segments=segments
    ):
        _META_READY.add(session_id)

    when = occurred_at or timezone.now()
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    opening = {
        "type": "text",
        "from": SENDER_USER,
        "origin": "chat",
        "content": SESSION_OPENING_MESSAGE,
        # 比正式消息早 1s：Crisp Inbox 预览取最新一条，否则开场语会盖住真正的首条消息。
        "timestamp": int(when.timestamp() * 1000) - 1000,
    }
    if nickname:
        opening["user"] = {"type": "website", "nickname": nickname}
    _post_with_retry(_conversation_path(session_id), opening)
    return session_id


# ---------------------------------------------------------------------------
# S-31 P0：会话状态机 + 404 自愈
#
# 发送路径（``_send_message_to_session``）：
#   1. 先按映射里的 session_id 发；
#   2. 失败后由 ``is_session_invalid`` 分类 —— 只有真正的「会话不存在」才自愈，
#      429 / 401 / 403 / 5xx / 超时只记 ``last_error``，绝不重建；
#   3. 重建前做冷却（60s）与熔断（10min 内 5 次）判断；
#   4. 重建过程用「条件 UPDATE 抢占 REBUILDING」做互斥（``select_for_update``
#      在支持的库上再用一层行锁），10 条并发消息只会有 1 条真正建会话；
#   5. 抢不到重建权的请求等它写回新 session_id 后直接用新会话发送；
#   6. 建会话 + PATCH meta + 重发共用一个 ≤2s 的 deadline，超时置 STALE 交给
#      P1 对账（消息本身已落站内库，``crisp_status=failed``）。
# ---------------------------------------------------------------------------


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _session_row(thread_key: str) -> CrispMirrorSession | None:
    return CrispMirrorSession.objects.filter(thread_key=thread_key).first()


def _record_session_ok(thread_key: str) -> None:
    """发送成功：ACTIVE + last_ok_at，清掉旧错误。"""

    CrispMirrorSession.objects.filter(thread_key=thread_key).update(
        status=SESSION_STATUS_ACTIVE,
        last_ok_at=timezone.now(),
        last_error="",
        updated_at=timezone.now(),
    )


def _record_session_error(thread_key: str, message: str, status: str | None = None) -> None:
    """非「会话失效」的失败：只记摘要（不重建、不改 session_id）。"""

    values = {"last_error": (message or "")[:2000], "updated_at": timezone.now()}
    if status:
        values["status"] = status
    CrispMirrorSession.objects.filter(thread_key=thread_key).update(**values)


def _claim_rebuild(
    thread_key: str, failed_session_id: str, deadline: float
) -> tuple[CrispMirrorSession | None, str]:
    """抢占「重建会话」的权利，返回 ``(session, action)``。

    ``action``：
    - ``claimed``：本次负责重建（该行已置 REBUILDING）；
    - ``fresh``：别的请求已经重建完（``session_id`` 已变），直接用新会话发送；
    - ``cooldown`` / ``broken``：冷却 / 熔断，拒绝重建；
    - ``waiting``：别的请求正在重建但等到 deadline，交给 P1 对账；
    - ``missing``：没有映射行（非本线程，无从重建）。
    """

    last_seen: CrispMirrorSession | None = None
    while True:
        with transaction.atomic():
            queryset = CrispMirrorSession.objects.all()
            # SQLite 不支持 SELECT ... FOR UPDATE（会抛 NotSupportedError），
            # 生产 MySQL 上仍用行锁把并发请求挡住。
            if connection.features.has_select_for_update:
                queryset = queryset.select_for_update()
            session = queryset.filter(thread_key=thread_key).first()
            if session is None:
                return None, "missing"
            last_seen = session
            if session.session_id != failed_session_id:
                return session, "fresh"
            now = timezone.now()
            rebuilding = session.status == SESSION_STATUS_REBUILDING
            # 重建中的行只有「明显卡死」才允许接手（正常重建 ≤2s 就写回）。
            stale_rebuilding = bool(
                rebuilding
                and session.updated_at
                and now - session.updated_at > timedelta(seconds=REBUILDING_STALE_SECONDS)
            )
            if not rebuilding or stale_rebuilding:
                if session.rebuild_at and now - session.rebuild_at < timedelta(
                    seconds=REBUILD_COOLDOWN_SECONDS
                ):
                    return session, "cooldown"
                if (
                    session.rebuild_count >= REBUILD_BREAKER_COUNT
                    and session.rebuild_at
                    and now - session.rebuild_at
                    < timedelta(seconds=REBUILD_BREAKER_WINDOW_SECONDS)
                ):
                    session.status = SESSION_STATUS_BROKEN
                    session.last_error = "rebuild circuit open"
                    session.save(update_fields=["status", "last_error", "updated_at"])
                    logger.error(
                        "crisp session rebuild circuit open",
                        extra={
                            "event": "crisp_session_rebuild_open",
                            "thread_key": thread_key,
                            "session_id": session.session_id,
                            "rebuild_count": session.rebuild_count,
                        },
                    )
                    return session, "broken"
                # 条件 UPDATE 即「抢占」：谁把行从非 REBUILDING 改成 REBUILDING
                # 谁负责重建；返回 0 说明别人已经抢走。
                claimable = CrispMirrorSession.objects.filter(
                    pk=session.pk,
                    session_id=failed_session_id,
                )
                if stale_rebuilding:
                    # 接手卡死的 REBUILDING：用 updated_at 旧值做 CAS，只有一个请求能抢到。
                    claimable = claimable.filter(
                        status=SESSION_STATUS_REBUILDING,
                        updated_at__lt=now - timedelta(seconds=REBUILDING_STALE_SECONDS),
                    )
                else:
                    claimable = claimable.exclude(status=SESSION_STATUS_REBUILDING)
                claimed = claimable.update(status=SESSION_STATUS_REBUILDING, updated_at=now)
                if claimed:
                    session.status = SESSION_STATUS_REBUILDING
                    return session, "claimed"
        if _remaining(deadline) <= 0:
            return last_seen, "waiting"
        time.sleep(REBUILD_WAIT_INTERVAL_SECONDS)


def _create_replacement_session(
    thread_key: str,
    session: CrispMirrorSession,
    nickname: str,
    email: str,
    data: dict | None,
    segments: list[str] | None,
    deadline: float,
) -> str:
    """建新会话 → PATCH meta（当前昵称）→ 写回映射；返回新 session_id。"""

    remaining = _remaining(deadline)
    if remaining <= 0:
        raise CrispRequestError("rebuild budget exhausted", status=None)
    response = _http_post(
        f"/website/{crisp_config()['website_id']}/conversation", None, timeout=remaining
    )
    new_session_id = _extract_session_id(response)
    if not new_session_id:
        raise CrispRequestError("create conversation returned no session_id")

    remaining = _remaining(deadline)
    if remaining > 0:
        # 重建时也用**当前**昵称：顺带覆盖 S-30 的「改名后标题不刷新」场景。
        patch_conversation_meta(
            new_session_id,
            nickname=nickname,
            email=email,
            data=data,
            segments=segments,
            timeout=remaining,
        )
    # 新会话必须有 from=user 的首条消息才会进 Inbox；预算不够就跳过（消息本身
    # 仍会发出，只是会话可能停在未进 Inbox 的状态，P1 对账可补）。
    remaining = _remaining(deadline)
    if remaining > 0 and nickname:
        opening = {
            "type": MESSAGE_TYPE_TEXT,
            "from": SENDER_USER,
            "origin": "chat",
            "content": SESSION_OPENING_MESSAGE,
            "timestamp": int(timezone.now().timestamp() * 1000) - 1000,
            "user": {"type": "website", "nickname": nickname},
        }
        try:
            _http_post(_conversation_path(new_session_id), opening, timeout=remaining)
        except CrispRequestError as exc:
            logger.warning(
                "crisp rebuilt session opening message failed",
                extra={"event": "crisp_session_opening_failed", "thread_key": thread_key},
            )
            logger.debug("crisp rebuilt opening error: %s", exc)

    old_session_id = session.session_id
    session.session_id = new_session_id
    session.status = SESSION_STATUS_ACTIVE
    session.rebuild_count = session.rebuild_count + 1
    session.rebuild_at = timezone.now()
    session.last_error = ""
    session.save(
        update_fields=[
            "session_id",
            "status",
            "rebuild_count",
            "rebuild_at",
            "last_error",
            "updated_at",
        ]
    )
    _META_READY.discard(old_session_id)
    # meta 已 PATCH 过（成功与否都以「本次已尝试」为准，失败下次发消息会重试）。
    logger.warning(
        "crisp session recreated",
        extra={
            "event": "crisp_session_recreated",
            "thread_key": thread_key,
            "old_session_id": old_session_id,
            "new_session_id": new_session_id,
            "rebuild_count": session.rebuild_count,
        },
    )
    return new_session_id


def _rebuild_and_resend(
    thread_key: str,
    failed_session_id: str,
    payload: dict,
    original_error: CrispRequestError,
    nickname: str,
    email: str,
    data: dict | None,
    segments: list[str] | None,
    *,
    response_out: dict | None = None,
) -> str:
    """会话失效自愈：重建一次并**只重发一次**；失败抛 CrispRequestError。

    ``response_out`` 非空时把最终那次 ``POST /message`` 的响应体塞进
    ``response_out["response"]``（供 fingerprint 回写，见 ``mirror_message``）。
    """

    deadline = time.monotonic() + REBUILD_TOTAL_TIMEOUT_SECONDS
    session, action = _claim_rebuild(thread_key, failed_session_id, deadline)

    if action == "fresh" and session is not None:
        # 别的请求刚重建完：直接用新会话发送（不再重建、不再递归自愈）。
        try:
            response = _http_post(
                _conversation_path(session.session_id),
                payload,
                timeout=max(_remaining(deadline), 0.1),
            )
        except CrispRequestError as exc:
            _record_session_error(thread_key, _error_summary(exc))
            raise
        if response_out is not None:
            response_out["response"] = response
        _record_session_ok(thread_key)
        return session.session_id

    if action == "claimed" and session is not None:
        try:
            new_session_id = _create_replacement_session(
                thread_key, session, nickname, email, data, segments, deadline
            )
        except CrispRequestError as exc:
            # 重建半途失败：把 REBUILDING 落回 STALE，别让后续请求一直等锁。
            _record_session_error(thread_key, _error_summary(exc), status=SESSION_STATUS_STALE)
            if _remaining(deadline) <= 0:
                logger.warning(
                    "crisp session rebuild timed out, marked stale",
                    extra={"event": "crisp_session_rebuild_timeout", "thread_key": thread_key},
                )
            raise
        try:
            response = _http_post(
                _conversation_path(new_session_id), payload, timeout=max(_remaining(deadline), 0.1)
            )
        except CrispRequestError as exc:
            _record_session_error(thread_key, _error_summary(exc), status=SESSION_STATUS_STALE)
            raise
        if response_out is not None:
            response_out["response"] = response
        _record_session_ok(thread_key)
        return new_session_id

    if action in {"cooldown", "broken", "waiting", "missing"}:
        summary = f"session invalid, rebuild skipped ({action}): {_error_summary(original_error)}"
        # 熔断态要保留 BROKEN（别被下面的 STALE 覆盖），其余拒绝重建的情形置 STALE。
        _record_session_error(
            thread_key,
            summary,
            status=None if action == "broken" else SESSION_STATUS_STALE,
        )
        raise CrispRequestError(summary, status=original_error.status) from original_error

    # 理论上不可达；保守按失败处理（绝不静默丢消息）。
    raise original_error


def _send_message_to_session(
    thread_key: str,
    session_id: str,
    payload: dict,
    meta: dict,
    *,
    response_out: dict | None = None,
) -> str:
    """把一条消息发到指定会话；会话失效时自愈并重发一次。返回最终 session_id。

    ``response_out`` 非空时回填 ``response_out["response"]``（Crisp 的响应体），
    用于把 Crisp 生成的 ``fingerprint`` 回写到消息行（迭代07 9.6 ② 兜底定位）。
    """

    try:
        response = _post_with_retry(_conversation_path(session_id), payload)
        if response_out is not None:
            response_out["response"] = response
    except CrispRequestError as exc:
        if not is_session_invalid(exc.status, str(exc)):
            _record_session_error(thread_key, _error_summary(exc))
            if exc.status in {401, 403}:
                logger.error(
                    "crisp credentials rejected",
                    extra={
                        "event": "crisp_credentials_rejected",
                        "thread_key": thread_key,
                        "status": exc.status,
                    },
                )
            raise
        logger.warning(
            "crisp session invalid, rebuilding",
            extra={
                "event": "crisp_session_invalid",
                "thread_key": thread_key,
                "session_id": session_id,
                "status": exc.status,
            },
        )
        return _rebuild_and_resend(
            thread_key,
            session_id,
            payload,
            exc,
            nickname=meta.get("nickname", ""),
            email=meta.get("email", ""),
            data=meta.get("data"),
            segments=meta.get("segments"),
            response_out=response_out,
        )
    _record_session_ok(thread_key)
    return session_id


def _numeric_fingerprint(thread_key: str, message_id: str) -> int:
    """Crisp 的 ``fingerprint`` 必须是 number（字符串会 400 invalid_data）。

    用 ``sha256(thread_key:message_id)`` 前 48 bit 生成稳定整数：同一本地消息永远得到
    同一个值（Crisp 侧可据此去重），且远小于 JS 安全整数 2^53-1。
    """

    digest = hashlib.sha256(f"{thread_key}:{message_id}".encode()).hexdigest()
    return int(digest[:12], 16)


def _extract_fingerprint(response) -> int | None:
    """从 ``POST /conversation/{id}/message`` 的响应里取 Crisp 的 ``fingerprint``。

    响应形状不保证（实测可能是 ``{"data": {"fingerprint": 123}}`` 或直接在顶层），
    取不到就返回 ``None`` —— 迭代07 9.6 的规定是**绝不为此再发一次 GET**：
    缺这一列时反算主路径（``crisp_delete_sync.resolve_fingerprint``）仍然可用。
    """

    if not isinstance(response, dict):
        return None
    candidates = [response.get("fingerprint")]
    data = response.get("data")
    if isinstance(data, dict):
        candidates.append(data.get("fingerprint"))
    for value in candidates:
        if value is None or isinstance(value, bool):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def _thread_frozen(thread_key: str) -> bool:
    """该线程是否正在被删除（``crisp_delete_sync`` 的内存标记，不落库）。

    删除过程中如果再镜像，会重新建会话 + 重建映射（"删了又复活"，S-32/9.7）。
    延迟导入避免 ``crisp_delete_sync`` ↔ ``crisp_mirror`` 的循环依赖。
    """

    try:
        from merchant_ops import crisp_delete_sync

        return crisp_delete_sync.is_thread_frozen(thread_key)
    except Exception:  # noqa: BLE001 - 标记不可用绝不影响正常镜像
        return False


def _write_back_fingerprint(thread_key: str, message_id: str, fingerprint) -> None:
    """把 Crisp 回传的 fingerprint 写回消息行（best-effort，失败只记日志）。

    迭代07 9.6 ②：``message:removed`` 在「未映射会话」时只能靠 ``crisp_fingerprint``
    命中，所以出站成功后顺手回写；拿不到指纹就不写（无额外 HTTP 请求）。
    """

    if fingerprint is None:
        return
    try:
        from merchant_ops import crisp_delete_sync

        crisp_delete_sync.write_back_fingerprint(thread_key, message_id, fingerprint)
    except Exception:  # noqa: BLE001 - 回写是旁路，绝不能影响镜像结果
        logger.warning(
            "crisp fingerprint write-back crashed",
            extra={
                "event": "crisp_fingerprint_writeback_crashed",
                "thread_key": thread_key,
                "message_id": str(message_id),
            },
        )


def app_env() -> str:
    """当前运行环境（``development`` / ``test`` / 其它＝生产口径）。

    ``settings.APP_ENV`` 由 ``config/settings.py`` 从 env 读一次；取不到时再回落到 env。
    """

    value = getattr(settings, "APP_ENV", "") or os.getenv("APP_ENV", "") or "development"
    return str(value).strip().lower()


def is_dev_env() -> bool:
    """dev/test 口径（与 ``config/settings.py`` 里 ``APP_ENV not in {development, test}`` 一致）。"""

    return app_env() in {"development", "test"}


def _raw_setting_or_env(name: str):
    """读一个配置项原值：先 ``settings``（可用 ``override_settings`` 在测试里改），再回落 env。

    ``config/settings.py`` 没有声明 ``CRISP_MEDIA_*`` 这几个键（本次改动不允许动
    settings.py），所以 env 回落是必要的：``settings.py`` 启动时已 ``load_dotenv``
    把仓库根 ``.env`` 灌进 ``os.environ``，这里能读到。

    注意不能写成 ``getattr(settings, name, "") or ""``：布尔 ``False`` 会被当成空值
    而错误地回落到 env / 默认值。
    """

    value = getattr(settings, name, None)
    if value is not None and str(value).strip() != "":
        return value
    return os.getenv(name, "")


def _setting_or_env(name: str) -> str:
    return str(_raw_setting_or_env(name) or "").strip()


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def media_allow_local() -> bool:
    """是否允许把**回环地址**（``127.0.0.1`` / ``localhost`` / ``[::1]``）发给 Crisp。

    2026-12-01 新增开关 ``CRISP_MEDIA_ALLOW_LOCAL``：

    - 默认 **dev/test = True、生产 = False**（沿用 ``APP_ENV`` 口径）；
    - 显式配置（settings 或 env）优先，可强行打开/关闭；
    - 打开后 ``public_file_url()`` 对回环地址也返回绝对地址。实测 Crisp API 收到
      ``type=file`` + ``content.url=http://127.0.0.1:8000/media/...`` 返回 202 dispatched
      （它不校验可达性），图片在**客服自己的浏览器**里渲染时才去取该地址 —— 本机 dev
      场景下可达；生产仍禁止（客服浏览器访问不到开发机）。
    """

    default = is_dev_env()
    return _as_bool(_raw_setting_or_env("CRISP_MEDIA_ALLOW_LOCAL"), default)


def public_media_base_url() -> str:
    """媒体对外可访问的站点根地址（``https://www.example.com``），空串 = 不可公网访问。

    取值顺序：

    1. ``CRISP_MEDIA_PUBLIC_BASE_URL``（兼容 ``MEDIA_PUBLIC_BASE_URL``）—— env/settings
       显式覆盖，最可靠；
    2. 生产（``APP_ENV`` 不是 development/test）默认 ``https://www.joyfumi.com``：
       本仓库媒体对外就是 ``https://www.joyfumi.com/media/...``；
    3. dev/test 默认 ``http://127.0.0.1:8000``（本地 runserver）—— **前提**是
       ``media_allow_local()`` 为真；关掉开关时仍返回空串 → ``/media/...`` 走降级分支
       （与 2026-12-01 之前的行为一致）。
    """

    for name in ("CRISP_MEDIA_PUBLIC_BASE_URL", "MEDIA_PUBLIC_BASE_URL"):
        value = _setting_or_env(name).rstrip("/")
        if value:
            return value
    if is_dev_env():
        return DEFAULT_DEV_MEDIA_BASE if media_allow_local() else ""
    return DEFAULT_PUBLIC_MEDIA_BASE


def is_public_host(host: str) -> bool:
    """域名是否公网可达（localhost / 内网 IP / 保留域名一律 False）。"""

    value = str(host or "").strip().strip("[]").lower()
    if not value:
        return False
    if value in _LOCAL_HOSTNAMES:
        return False
    if value.endswith(_LOCAL_HOST_SUFFIXES):
        return False
    if _PRIVATE_HOST_RE.match(value):
        return False
    # 没有点的主机名（如 ``myserver``）在公网 DNS 里解析不到，按不可达处理。
    return "." in value


def is_loopback_host(host: str) -> bool:
    """回环地址（``127.0.0.1`` / ``localhost`` / ``::1`` / ``0.0.0.0``）。"""

    return str(host or "").strip().strip("[]").lower() in _LOOPBACK_HOSTNAMES


def _host_acceptable(host: str) -> bool:
    """该主机能否出现在发给 Crisp 的图片地址里：公网永远可以；回环看 dev 开关。"""

    return is_public_host(host) or (is_loopback_host(host) and media_allow_local())


def public_file_url(url: str) -> str:
    """图片地址 → Crisp 服务器可取到的绝对地址；取不到返回空串（调用方降级）。

    - ``http(s)://`` 绝对地址：域名公网可达就原样使用（Crisp CDN / 外部图床直存外链）；
      回环地址仅在 ``CRISP_MEDIA_ALLOW_LOCAL`` 打开（dev 默认）时放行；
    - ``/media/...`` 等站内相对地址：拼 ``public_media_base_url()``；站点根本身是回环/
      内网时同样按上面的开关判定，不可用时返回空串（调用方降级成文本）。
    """

    value = str(url or "").strip()
    if not value:
        return ""
    if value.startswith(("http://", "https://")):
        return value if _host_acceptable(urlsplit(value).hostname or "") else ""
    if value.startswith("/"):
        base = public_media_base_url()
        if not base or not _host_acceptable(urlsplit(base).hostname or ""):
            return ""
        return f"{base}{value}"
    return ""


def _file_name(url: str) -> str:
    """文件消息里展示的文件名：取 URL 最后一段（取不到给 ``image``）。"""

    name = (urlsplit(url).path or "").rsplit("/", 1)[-1].strip()
    return name or DEFAULT_FILE_NAME


def _file_mime(url: str) -> str:
    """文件消息的 MIME（Crisp 文件消息必填）：按扩展名猜，猜不到按 JPEG。"""

    guessed, _encoding = mimetypes.guess_type(urlsplit(url).path or url)
    return guessed or DEFAULT_IMAGE_MIME


def _apply_sender(payload: dict, sender_kind: str, sender_name: str) -> dict:
    """把发送方身份写进消息体（``from`` + 消息级 ``user.nickname``）。

    实测 operator 消息的 ``user.nickname`` 也会被 Crisp 原样保留并在气泡上显示，
    正文不再带 ``[商家]``/``[平台]`` 前缀；客服端 Inbox 靠会话 meta 标题区分身份。
    """

    if sender_kind == SENDER_MERCHANT:
        payload["from"] = "operator"
        payload["user"] = {"type": "website", "nickname": sender_name or "商家"}
    elif sender_kind == SENDER_MERCHANT_VISITOR:
        # ``merchant:`` 线程：商家就是该 Crisp 会话的访客（Q8），平台客服仍是 operator。
        payload["from"] = SENDER_USER
        payload["user"] = {"type": "website", "nickname": sender_name or "商家"}
    elif sender_kind == SENDER_PLATFORM:
        payload["from"] = "operator"
        payload["user"] = {"type": "website", "nickname": platform_nickname()}
    elif sender_kind == SENDER_USER:
        payload["from"] = "user"
        payload["user"] = {"type": "website", "nickname": sender_name or "访客"}
    else:
        raise ValueError(f"unsupported sender_kind: {sender_kind}")
    return payload


def _message_envelope(
    occurred_at: datetime | None, thread_key: str, message_id: str
) -> dict:
    """消息体公共部分：类型无关的时间戳 + 数字指纹。"""

    when = occurred_at or timezone.now()
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return {
        "origin": "chat",
        "timestamp": int(when.timestamp() * 1000),
        "fingerprint": _numeric_fingerprint(thread_key, message_id),
    }


def build_message_payload(
    sender_kind: str,
    sender_name: str,
    body: str,
    occurred_at: datetime | None,
    thread_key: str,
    message_id: str,
) -> dict:
    """构造 Crisp 文本消息体（``type=text``，``content`` 是字符串）。"""

    payload = {
        "type": MESSAGE_TYPE_TEXT,
        **_message_envelope(occurred_at, thread_key, message_id),
        "content": body,
    }
    return _apply_sender(payload, sender_kind, sender_name)


def build_file_payload(
    sender_kind: str,
    sender_name: str,
    file_url: str,
    occurred_at: datetime | None,
    thread_key: str,
    message_id: str,
) -> dict:
    """构造 Crisp 文件（图片）消息体：``type=file`` + ``content={name,url,type}``。

    ``file_url`` 必须是 Crisp 服务器能抓到的公网绝对地址（见 ``public_file_url``）。
    """

    payload = {
        "type": MESSAGE_TYPE_FILE,
        **_message_envelope(occurred_at, thread_key, message_id),
        "content": {
            "name": _file_name(file_url),
            "url": file_url,
            "type": _file_mime(file_url),
        },
    }
    return _apply_sender(payload, sender_kind, sender_name)


def _claim_log(thread_key: str, message_id: str, sender_kind: str) -> tuple[CrispMirrorLog, bool]:
    """取（或创建）投递记录；已 SENT 的记录不再重复发送。"""

    log, created = CrispMirrorLog.objects.get_or_create(
        thread_key=thread_key,
        message_id=message_id,
        defaults={"sender_kind": sender_kind, "status": CrispMirrorLog.Status.PENDING},
    )
    if not created and log.status != CrispMirrorLog.Status.SENT:
        # SKIPPED / FAILED 允许重试：配置补齐或故障恢复后可以补发同一条。
        log.sender_kind = sender_kind
        log.error = ""
        log.save(update_fields=["sender_kind", "error", "updated_at"])
    return log, created


def _mark(log: CrispMirrorLog, status: str, error: str = "", *, bump_attempts: bool) -> None:
    log.status = status
    log.error = error[:2000]
    if bump_attempts:
        log.attempts += 1
    log.save(update_fields=["status", "error", "attempts", "updated_at"])


def _log_parts(
    message_id: str, text: str, image_urls: list[str]
) -> list[tuple[str, str, str]]:
    """一条本地消息要拆成的投递单元：``[(log_message_id, kind, value)]``。

    ``kind`` 是 ``text`` / ``file``，``value`` 是正文或图片地址。图片部分的
    ``log_message_id`` 用 ``{message_id}:img:{i}``（CrispMirrorLog 唯一约束据此
    保证「重试不重复发」，指纹也从同一个键派生）。
    """

    parts: list[tuple[str, str, str]] = []
    if text:
        parts.append((message_id, MESSAGE_TYPE_TEXT, text))
    for index, url in enumerate(image_urls):
        parts.append((f"{message_id}{IMAGE_PART_SUFFIX}{index}", MESSAGE_TYPE_FILE, url))
    return parts


def mirror_message(
    thread_key: str,
    sender_kind: str,
    sender_name: str,
    body: str,
    occurred_at: datetime | None = None,
    message_id: str = "",
    session_nickname: str = "",
    session_email: str = "",
    session_data: dict | None = None,
    session_segments: list[str] | None = None,
    images: list[str] | None = None,
) -> dict:
    """把一条聊天消息（文字 + 最多 N 张图）镜像到 Crisp（幂等、失败不抛异常）。

    ``images`` 是图片地址数组（站内 ``/media/...`` 或 http(s)）。每张图单独发一条
    ``type=file`` 消息（Crisp 一条消息只能带一张），图片地址不是公网可达时**降级**
    成一条 ``[图片] <地址>`` 文本消息并写 warning 日志 + 投递记录的 error 字段，
    绝不静默丢弃。纯图片消息（``body`` 为空）不再额外发「[图片]」占位，文字为空时
    只发文件消息。

    ``session_nickname``/``session_email``/``session_data``/``session_segments`` 只用于
    会话 meta：首次建会话时一次写入；已有会话仅在缺失时补写一次（见
    ``_backfill_conversation_meta``）。``session_data`` 是场景 + 双方 public_id。

    返回 ``{"status": skipped|sent|failed|duplicate, "session_id": str, "error": str}``；
    多单元时取最差状态（有失败即 failed，全部已发过才是 duplicate）。
    """

    thread_key = str(thread_key or "").strip()
    if not thread_key:
        raise ValueError("thread_key is required")
    message_id = str(message_id or "").strip() or uuid.uuid4().hex
    text = str(body or "").strip()
    image_urls = [str(url).strip() for url in (images or []) if str(url or "").strip()]

    parts = _log_parts(message_id, text, image_urls)
    if not parts:
        # 既没有文字也没有图片：不发、不占日志（空消息本来就不该产生投递记录）。
        return {"status": STATUS_SKIPPED, "session_id": "", "error": ""}

    if _thread_frozen(thread_key):
        # 迭代07 9.7「先断链路」：线程正在被 Crisp 删除同步清空，此时再发消息会
        # 重建一个只含 1 条消息的新会话（"删了又复活"）。
        logger.info(
            "crisp mirror skipped: thread being deleted",
            extra={
                "event": "crisp_mirror_skipped_frozen",
                "thread_key": thread_key,
                "message_id": message_id,
            },
        )
        return {"status": STATUS_SKIPPED, "session_id": "", "error": "thread being deleted"}

    if not is_configured():
        # 未配置不是错误：每个单元留一条 skipped 记录，绝不发 HTTP。
        for log_message_id, _kind, _value in parts:
            log, _created = _claim_log(thread_key, log_message_id, sender_kind)
            if log.status != CrispMirrorLog.Status.SENT:
                _mark(log, CrispMirrorLog.Status.SKIPPED, "", bump_attempts=False)
        return {"status": STATUS_SKIPPED, "session_id": "", "error": ""}

    statuses: list[str] = []
    errors: list[str] = []
    session_id = ""
    session_failed = ""

    for log_message_id, kind, value in parts:
        log, created = _claim_log(thread_key, log_message_id, sender_kind)
        if not created and log.status == CrispMirrorLog.Status.SENT:
            statuses.append(STATUS_DUPLICATE)
            continue
        if session_failed:
            # 会话都建不出来：本单元直接失败，不再重复打 HTTP。
            _mark(log, CrispMirrorLog.Status.FAILED, session_failed, bump_attempts=True)
            statuses.append(STATUS_FAILED)
            errors.append(session_failed)
            continue

        degraded = ""
        if kind == MESSAGE_TYPE_TEXT:
            payload = build_message_payload(
                sender_kind, sender_name, value, occurred_at, thread_key, log_message_id
            )
        else:
            public_url = public_file_url(value)
            if public_url:
                payload = build_file_payload(
                    sender_kind,
                    sender_name,
                    public_url,
                    occurred_at,
                    thread_key,
                    log_message_id,
                )
            else:
                # dev / localhost / 内网：Crisp 抓不到这张图 → 降级成一条文字说明。
                degraded = f"image url not publicly reachable: {value or '(empty)'}"
                payload = build_message_payload(
                    sender_kind,
                    sender_name,
                    f"{IMAGE_DEGRADED_PREFIX} {value}".strip(),
                    occurred_at,
                    thread_key,
                    log_message_id,
                )

        # 会话 meta 的当前值：首次建会话用一次；自愈重建时也用它 PATCH 新会话
        # （S-30：改名后的标题因此能在重建路径里一并刷新）。
        session_meta = {
            "nickname": session_nickname or _opening_nickname(sender_kind, sender_name),
            "email": session_email,
            "data": session_data,
            "segments": session_segments,
        }
        # 迭代07 9.6 ②：把这次 POST 的响应留下来，看 Crisp 是否回传 fingerprint。
        response_out: dict = {}
        try:
            if not session_id:
                session_id = ensure_session(
                    thread_key,
                    # 开场 from=user 消息的访客名（同时作为 meta 昵称的兜底）。
                    nickname=session_meta["nickname"],
                    occurred_at=occurred_at,
                    email=session_email,
                    data=session_data,
                    segments=session_segments,
                )
            # S-31 P0：失败分类 + 会话失效自愈（只有真 404 才重建，重发 1 次）。
            session_id = _send_message_to_session(
                thread_key, session_id, payload, session_meta, response_out=response_out
            )
        except CrispRequestError as exc:
            message = str(exc)
            _mark(log, CrispMirrorLog.Status.FAILED, message, bump_attempts=True)
            statuses.append(STATUS_FAILED)
            errors.append(message)
            if not session_id:
                session_failed = message
            logger.warning(
                "crisp mirror failed",
                extra={"event": "crisp_mirror_failed", "thread_key": thread_key},
            )
            continue

        _mark(log, CrispMirrorLog.Status.SENT, degraded, bump_attempts=True)
        # 出站客服/商家回复成功 ⇒ 该 Crisp 会话不再算 "访客还没收到回复"，
        # 推到 unresolved 去掉列表里那层浅蓝底（见 mark_conversation_unresolved 注释）。
        if payload.get("from") == "operator":
            mark_conversation_unresolved(session_id)
        # 迭代07 9.6 ②：响应里带 fingerprint 就回写（图片单元不回写，见函数注释）。
        _write_back_fingerprint(
            thread_key, log_message_id, _extract_fingerprint(response_out.get("response"))
        )
        if degraded:
            logger.warning(
                "crisp image mirror degraded to text message",
                extra={
                    "event": "crisp_image_mirror_degraded",
                    "thread_key": thread_key,
                    "message_id": log_message_id,
                    "reason": degraded,
                },
            )
        statuses.append(STATUS_SENT)

    if STATUS_FAILED in statuses:
        overall = STATUS_FAILED
    elif STATUS_SENT in statuses:
        overall = STATUS_SENT
    else:
        overall = STATUS_DUPLICATE

    # 商家/平台客服的 operator 消息发成功后，把会话标回「未读」（2026-12-01）。
    # 幂等口径：只有本次真正发送过（overall == SENT）才打 unread —— 同一条消息
    # 重复镜像时各投递单元命中的是已 SENT 的 CrispMirrorLog（duplicate），不会
    # 再次标未读；失败/未配置时也不标，重试补发成功的那次会标。
    if (
        overall == STATUS_SENT
        and session_id
        and mark_unread_on_operator_message()
        and _thread_needs_operator_unread(thread_key, sender_kind)
    ):
        mark_conversation_unread(session_id)

    return {"status": overall, "session_id": session_id, "error": "; ".join(errors)}


def _opening_nickname(sender_kind: str, sender_name: str) -> str:
    if sender_kind in {SENDER_MERCHANT, SENDER_MERCHANT_VISITOR}:
        return sender_name or "商家"
    if sender_kind == SENDER_PLATFORM:
        # 与平台消息气泡上的昵称保持一致。
        return platform_nickname()
    return sender_name or "访客"


def thread_key_for_conversation(conversation: SupportConversation) -> str:
    """同一商家的平台客服消息共用一个 Crisp 会话（商家/平台两侧都落这里）。"""

    return f"merchant:{conversation.merchant.public_id}"


def merchant_platform_meta_nickname(merchant) -> str:
    """``merchant:`` 线程的 Inbox 会话标题：``🟠 {商家ID} → JoyBuy客服``。

    商家侧用 ``Merchant.public_id``（不展示店名），取不到 ID 时退化「商家」；
    平台侧固定「JoyBuy客服」且不带 emoji。
    """

    return build_session_title(
        merchant_title_name(merchant),
        META_TITLE_PLATFORM_NAME,
        left_role=META_TITLE_ROLE_MERCHANT,
        right_role=META_TITLE_ROLE_PLATFORM,
    )


# ---------------------------------------------------------------------------
# 会话 meta 结构化数据（2026-11-29）
#
# 用户口径：**标题保持现状**（不把双方 ID 塞进标题），场景与双方 ID 收进
# ``meta.data``，场景同时写入 ``meta.segments`` 供 Inbox 标签筛选：
#
#   data = {"thread": "bp|bm|merchant", "scenario": "<中文场景>",
#           "buyer_id": "JYU…", "merchant_id": "JYM…"}
#
# 四个键**始终齐全**，不适用的一侧留空串（``merchant:`` 线程没有买家）。
# 真实 Crisp 实测：PATCH 后 GET 回读 ``data``/``segments`` 原样保存。
# ---------------------------------------------------------------------------
def public_id_of(instance) -> str:
    """取 ``public_id``（``JYU…`` / ``JYM…``）；对象缺失或字段为空时返回空串。"""

    return str(getattr(instance, "public_id", "") or "").strip()


def build_meta_data(
    thread: str, scenario: str, buyer=None, merchant=None
) -> dict:
    """拼 ``meta.data``：场景 + 双方 public_id（不适用的一侧为空串）。"""

    return {
        "thread": thread,
        "scenario": scenario,
        "buyer_id": public_id_of(buyer),
        "merchant_id": public_id_of(merchant),
    }


def meta_segments(scenario: str) -> list[str]:
    """场景名同时作为 Inbox 标签（``meta.segments``）；空场景不打标签。"""

    scenario = (scenario or "").strip()
    return [scenario] if scenario else []


def support_chat_meta_data(thread) -> dict:
    """``bp:``（买家 ↔ 平台客服）：只有买家，``merchant_id`` 留空。"""

    return build_meta_data(
        META_THREAD_BUYER_PLATFORM,
        SCENARIO_BUYER_PLATFORM,
        buyer=getattr(thread, "buyer", None),
    )


def merchant_chat_meta_data(thread) -> dict:
    """``bm:``（买家 ↔ 商家）：双方 public_id 都有。"""

    return build_meta_data(
        META_THREAD_BUYER_MERCHANT,
        SCENARIO_BUYER_MERCHANT,
        buyer=getattr(thread, "buyer", None),
        merchant=getattr(thread, "merchant", None),
    )


def merchant_platform_meta_data(merchant) -> dict:
    """``merchant:``（商家 ↔ 平台客服）：该线程没有买家，``buyer_id`` 留空。"""

    return build_meta_data(
        META_THREAD_MERCHANT_PLATFORM,
        SCENARIO_MERCHANT_PLATFORM,
        merchant=merchant,
    )


def queue_support_message_mirror(message: SupportMessage) -> None:
    """商家端/管理端聊天消息落库后调用：事务提交后再镜像，且绝不影响接口返回。

    只镜像 ``PLATFORM_SUPPORT``（商家 ↔ 系统客服）。买家咨询属于「用户 ↔ 商家」，
    走 ``queue_merchant_chat_mirror``。
    """

    conversation = message.conversation
    if conversation.kind != SupportConversation.Kind.PLATFORM_SUPPORT:
        return
    if message.sender == SupportMessage.Sender.MERCHANT:
        # 批次 AA（Q8）：merchant: 线程的访客是商家 → from=user + 昵称=店名。
        sender_kind = SENDER_MERCHANT_VISITOR
        sender_name = conversation.merchant.display_name
    elif message.sender == SupportMessage.Sender.PLATFORM:
        sender_kind = SENDER_PLATFORM
        sender_name = message.author_label or "平台客服"
    else:
        return

    thread_key = thread_key_for_conversation(conversation)
    payload = {
        "thread_key": thread_key,
        "sender_kind": sender_kind,
        "sender_name": sender_name,
        "body": message.text,
        # X2-06 6.4：一条商家消息可带多图（≤9 张）→ 每张图单独投递一条 Crisp
        # 文件消息（``mirror_message(images=...)`` 负责切片、幂等与降级）。
        "images": list(message.images or []),
        "occurred_at": message.created_at,
        "message_id": str(message.pk),
        # 这条线程的「访客」是商家：会话 meta 标题 = 「🟠 商家ID → JoyBuy客服」
        # （2026-11-29 口径：商家显示 public_id，不展示店名），Inbox 列表不再 anonymous。
        "session_nickname": merchant_platform_meta_nickname(conversation.merchant),
        # 结构化元数据：该线程没有买家，buyer_id 留空；场景打 Inbox 标签。
        "session_data": merchant_platform_meta_data(conversation.merchant),
        "session_segments": meta_segments(SCENARIO_MERCHANT_PLATFORM),
    }

    message_pk = message.pk

    def _run() -> None:
        # 迭代07 S-32：Crisp 侧删除对话会物理删掉本地消息行；在途消息的回调若照常
        # 镜像，会重新建会话 + 重建映射（"删了又复活"）。消息行不存在就跳过。
        if not SupportMessage.objects.filter(pk=message_pk).exists():
            logger.info(
                "crisp mirror skipped: message no longer exists",
                extra={
                    "event": "crisp_mirror_skipped_deleted",
                    "thread_key": payload.get("thread_key", ""),
                    "message_id": str(message_pk),
                },
            )
            return
        try:
            mirror_message(**payload)
        except Exception:  # noqa: BLE001 - 镜像失败绝不能让 on_commit 抛回请求
            logger.exception(
                "crisp mirror crashed", extra={"event": "crisp_mirror_crashed"}
            )

    transaction.on_commit(_run)


def thread_key_for_merchant_chat(thread) -> str:
    """买家 ↔ 商家一对一会话的 Crisp 线程标识（需求 19.2）。

    每个 (买家, 商家) 组合一条独立 Crisp 会话，系统客服在 Inbox 里看到完整往来。
    """

    return f"bm:{thread.buyer.public_id}:{thread.merchant.public_id}"


def merchant_chat_buyer_name(buyer) -> str:
    """Crisp 访客昵称：买家昵称 → 邮箱前缀 → 「买家」。"""

    name = (buyer.display_name or "").strip()
    if name:
        return name
    email = (buyer.email or "").strip()
    if email:
        return email.split("@")[0]
    return "买家"


def _title_role_prefix(role: str) -> str:
    """角色 emoji 前缀（``🟢 `` / ``🟠 ``）；平台侧不带 emoji，返回空串。"""

    if role == META_TITLE_ROLE_BUYER:
        return f"{META_EMOJI_BUYER} "
    if role == META_TITLE_ROLE_MERCHANT:
        return f"{META_EMOJI_MERCHANT} "
    return ""


def _title_role_fallback(role: str) -> str:
    """名牌为空时的退化名：买家 → 「买家」，商家 → 「商家」。"""

    if role == META_TITLE_ROLE_MERCHANT:
        return META_TITLE_MERCHANT_FALLBACK
    return META_TITLE_BUYER_FALLBACK


def merchant_title_name(merchant) -> str:
    """标题里的商家身份用 ``Merchant.public_id``（``JYM`` + 10 位），不展示店名。

    2026-11-29 用户口径：Crisp 会话标题里商家统一显示 ID（店名可能重名/改名）。
    取不到 ID（商家对象缺失或字段为空）时退化「商家」，绝不返回空串。
    """

    public_id = str(getattr(merchant, "public_id", "") or "").strip()
    return public_id or META_TITLE_MERCHANT_FALLBACK


def build_session_title(
    left_name: str,
    right_name: str,
    left_role: str = META_TITLE_ROLE_BUYER,
    right_role: str = META_TITLE_ROLE_MERCHANT,
) -> str:
    """拼 Crisp Inbox 会话标题：``{左emoji} 左名 → {右emoji} 右名``。

    例：``🟢 小明 → 🟠 JYMWMRIH9DQQJ`` / ``🟢 小明 → JoyBuy客服`` /
    ``🟠 JYMWMRIH9DQQJ → JoyBuy客服``（平台侧无 emoji；商家侧显示 public_id）。
    角色前缀与箭头是**固定部分**，
    超长（``META_NICKNAME_MAX_LENGTH`` = 40）时**优先截左侧名字**，右侧角色名与两侧
    emoji/箭头完整保留——否则会出现「JYMWMRIH9DQQJ → JoyBuy客」这种半截后缀。只有
    右侧自身就超过 40 字时才截右侧名字（其 emoji 前缀仍保留），左侧保留 1 字。
    """

    left = (left_name or "").strip()
    right = (right_name or "").strip()
    left_prefix = _title_role_prefix(left_role)
    right_prefix = _title_role_prefix(right_role)
    fallback = _title_role_fallback(left_role)
    if not right:
        return f"{left_prefix}{left or fallback}"[:META_NICKNAME_MAX_LENGTH]
    separator = f" {META_TITLE_ARROW} "
    right_label = f"{right_prefix}{right}"
    room = META_NICKNAME_MAX_LENGTH - len(left_prefix) - len(separator) - len(right_label)
    if room >= 1:
        head = left[:room] if left else fallback
        return f"{left_prefix}{head}{separator}{right_label}"
    head = (left or fallback)[:1]
    tail_room = max(
        META_NICKNAME_MAX_LENGTH
        - len(left_prefix)
        - len(head)
        - len(separator)
        - len(right_prefix),
        0,
    )
    return f"{left_prefix}{head}{separator}{right_prefix}{right[:tail_room]}"


def merchant_chat_meta_nickname(thread) -> str:
    """Inbox 会话标题：``🟢 {买家昵称} → 🟠 {商家ID}``。

    客服端 Inbox 的 operator 气泡只显示席位账号（不认 ``user.nickname``），所以把
    「哪位买家 + 哪家店」放进会话 meta nickname，客服靠列表标题区分。商家侧用
    ``Merchant.public_id``（不展示店名），取不到 ID 时退化为「商家」，不会出现空头标题。
    """

    buyer_name = merchant_chat_buyer_name(thread.buyer)
    merchant_name = merchant_title_name(thread.merchant)
    return build_session_title(
        buyer_name,
        merchant_name,
        left_role=META_TITLE_ROLE_BUYER,
        right_role=META_TITLE_ROLE_MERCHANT,
    )


def queue_merchant_chat_mirror(message: MerchantChatMessage) -> None:
    """买家 ↔ 商家消息落库后调用：事务提交后镜像到 Crisp，并回写 ``crisp_status``。

    失败/未配置都不影响消息本身（沿用批次 V 口径）：``mirror_message`` 已把异常
    吞掉并写 ``CrispMirrorLog``，这里只做兜底，绝不把异常抛回请求。
    """

    thread = (
        MerchantChatThread.objects.select_related("buyer", "merchant")
        .filter(pk=message.thread_id)
        .first()
    )
    if thread is None:
        return
    if message.sender_kind == MerchantChatMessage.SenderKind.BUYER:
        sender_kind = SENDER_USER
        sender_name = merchant_chat_buyer_name(thread.buyer)
    elif message.sender_kind == MerchantChatMessage.SenderKind.MERCHANT:
        sender_kind = SENDER_MERCHANT
        sender_name = thread.merchant.display_name
    else:
        return

    thread_key = thread_key_for_merchant_chat(thread)
    # 2026-12-01：图片不再只发「[图片]」占位 —— 每张图单独投递一条 Crisp 文件消息
    # （``mirror_message(images=...)``）；``image_url``（老字段/首图）也要带上。
    image_urls = list(message.image_urls or [])
    if not image_urls and message.image_url:
        image_urls = [message.image_url]
    payload = {
        "thread_key": thread_key,
        "sender_kind": sender_kind,
        "sender_name": sender_name,
        "body": message.body or "",
        "images": image_urls,
        "occurred_at": message.created_at,
        "message_id": str(message.pk),
        # Inbox 会话标题：买家昵称-->店名（客服端只认这个，不认消息 user.nickname）；
        # 有邮箱一并带上（Crisp 可能不保存，失败不影响消息）。
        "session_nickname": merchant_chat_meta_nickname(thread),
        "session_email": (thread.buyer.email or "").strip(),
        # 结构化元数据：bm 线程买家与商家都在，双方 public_id 都带上。
        "session_data": merchant_chat_meta_data(thread),
        "session_segments": meta_segments(SCENARIO_BUYER_MERCHANT),
    }
    message_pk = message.pk

    def _run() -> None:
        # 迭代07 S-32：删除对话瞬间在途的这条消息，行已被级联物理删除 → 不镜像、
        # 不建会话、不重建映射（无需 deleted_at 标记）。
        if not MerchantChatMessage.objects.filter(pk=message_pk).exists():
            logger.info(
                "merchant chat crisp mirror skipped: message no longer exists",
                extra={
                    "event": "crisp_mirror_skipped_deleted",
                    "thread_key": payload.get("thread_key", ""),
                    "message_id": str(message_pk),
                },
            )
            return
        try:
            result = mirror_message(**payload)
            status = result.get("status")
            if status == STATUS_DUPLICATE:
                status = STATUS_SENT
            if status in {STATUS_SENT, STATUS_SKIPPED, STATUS_FAILED}:
                MerchantChatMessage.objects.filter(pk=message_pk).update(crisp_status=status)
        except Exception:  # noqa: BLE001 - 镜像失败绝不能让 on_commit 抛回请求
            logger.exception(
                "merchant chat crisp mirror crashed",
                extra={"event": "merchant_chat_crisp_mirror_crashed"},
            )

    transaction.on_commit(_run)


def thread_key_for_support_chat(thread) -> str:
    """买家 ↔ 平台客服会话的 Crisp 线程标识（需求 21.3-1）。

    每个买家一条独立 Crisp 会话：``bp:{buyer_public_id}``，与 ``bm:``（买家 ↔ 商家）
    和 ``merchant:``（商家 ↔ 平台）完全隔离。
    迭代05 C2-03：游客会话用 ``bpg:{guest_id}``，绝不与任何买家线程混用。
    """

    if getattr(thread, "buyer", None) is None:
        return f"bpg:{thread.guest_id}"
    return f"bp:{thread.buyer.public_id}"


def support_chat_peer_name(thread) -> str:
    """客服会话里"对方"的展示名：买家昵称；游客固定「游客->Joyb客服」（C2-03 原文）。"""

    buyer = getattr(thread, "buyer", None)
    if buyer is None:
        return "游客->Joyb客服"
    return merchant_chat_buyer_name(buyer)


def support_chat_meta_nickname(thread) -> str:
    """Inbox 会话标题 = ``🟢 {买家昵称} → JoyBuy客服``（客服端只认 meta nickname）。

    买家 ↔ 平台没有「店名」维度，右侧固定写平台客服名「JoyBuy客服」（不带 emoji）；
    客服回复时标题也不变（仍以买家名开头）。
    """

    return build_session_title(
        support_chat_peer_name(thread),
        META_TITLE_PLATFORM_NAME,
        left_role=META_TITLE_ROLE_BUYER,
        right_role=META_TITLE_ROLE_PLATFORM,
    )


def queue_support_chat_mirror(message: SupportChatMessage) -> None:
    """买家 ↔ 平台客服消息落库后调用：事务提交后镜像，并回写 ``crisp_status``。

    口径与批次 V/W 一致：买家 → ``from=user`` + 买家昵称；客服 → ``from=operator``
    （``user.nickname`` = ``CRISP_PLATFORM_NICKNAME``）；正文无前缀；会话 meta 标题
    始终是 ``{买家昵称}-->JoyBuy客服``（即使客服先回复也不改）。失败/未配置都不影响
    已落库消息。
    """

    thread = SupportChatThread.objects.select_related("buyer").filter(pk=message.thread_id).first()
    if thread is None:
        return
    if message.sender_kind == SupportChatMessage.SenderKind.BUYER:
        sender_kind = SENDER_USER
        sender_name = support_chat_peer_name(thread)
    elif message.sender_kind == SupportChatMessage.SenderKind.SUPPORT:
        sender_kind = SENDER_PLATFORM
        sender_name = platform_nickname()
    else:
        return

    payload = {
        "thread_key": thread_key_for_support_chat(thread),
        "sender_kind": sender_kind,
        "sender_name": sender_name,
        "body": message.body,
        # X2-06 6.4：买家/客服一条消息可带多图 → 每张图一条 Crisp 文件消息。
        "images": list(message.image_urls or []),
        "occurred_at": message.created_at,
        "message_id": str(message.pk),
        # Inbox 会话标题：始终买家昵称（客服端只认这个）；游客为「游客->Joyb客服」。
        "session_nickname": support_chat_meta_nickname(thread),
        "session_email": (
            ((thread.buyer.email or "").strip() if getattr(thread, "buyer", None) else "")
        ),
        # 结构化元数据：bp 线程只有买家，merchant_id 留空。
        "session_data": support_chat_meta_data(thread),
        "session_segments": meta_segments(SCENARIO_BUYER_PLATFORM),
    }
    message_pk = message.pk

    def _run() -> None:
        # 迭代07 S-32：删除对话瞬间在途的这条消息，行已被级联物理删除 → 不镜像、
        # 不建会话、不重建映射（无需 deleted_at 标记）。
        if not SupportChatMessage.objects.filter(pk=message_pk).exists():
            logger.info(
                "support chat crisp mirror skipped: message no longer exists",
                extra={
                    "event": "crisp_mirror_skipped_deleted",
                    "thread_key": payload.get("thread_key", ""),
                    "message_id": str(message_pk),
                },
            )
            return
        try:
            result = mirror_message(**payload)
            status = result.get("status")
            if status == STATUS_DUPLICATE:
                status = STATUS_SENT
            if status in {STATUS_SENT, STATUS_SKIPPED, STATUS_FAILED}:
                SupportChatMessage.objects.filter(pk=message_pk).update(crisp_status=status)
        except Exception:  # noqa: BLE001 - 镜像失败绝不能让 on_commit 抛回请求
            logger.exception(
                "support chat crisp mirror crashed",
                extra={"event": "support_chat_crisp_mirror_crashed"},
            )

    transaction.on_commit(_run)


# ---------------------------------------------------------------------------
# S-30 方案 B：买家改名后刷新 Crisp 会话标题
#
# 会话标题（meta nickname）是「🟢 买家昵称 → 右侧」三段式，买家在购物端改名后
# 旧标题会一直挂着旧名字（``_backfill_conversation_meta`` 只在标题为空时补写）。
# 改名接口在 ``transaction.on_commit`` 里调 ``refresh_titles_for_buyer``：按
# ``bp:<buyer_id>`` 与 ``bm:<buyer_id>:`` 两个前缀找到该买家的所有镜像会话，逐条
# 重算标题并 PATCH；单条失败只 warning，绝不回滚改名。
# 右侧（``Merchant.public_id`` / 「JoyBuy客服」）与标题格式完全沿用现有约定。
# ---------------------------------------------------------------------------


def title_for_buyer_thread(thread_key: str, buyer_name: str) -> str:
    """按线程键重算标题（右侧不动）：``bp:`` → 平台；``bm:`` → 商家 public_id。"""

    key = str(thread_key or "").strip()
    name = (buyer_name or "").strip()
    if key.startswith(f"{META_THREAD_BUYER_PLATFORM}:"):
        return build_session_title(
            name,
            META_TITLE_PLATFORM_NAME,
            left_role=META_TITLE_ROLE_BUYER,
            right_role=META_TITLE_ROLE_PLATFORM,
        )
    if key.startswith(f"{META_THREAD_BUYER_MERCHANT}:"):
        parts = key.split(":", 2)
        merchant_id = parts[2].strip() if len(parts) > 2 else ""
        return build_session_title(
            name,
            merchant_id or META_TITLE_MERCHANT_FALLBACK,
            left_role=META_TITLE_ROLE_BUYER,
            right_role=META_TITLE_ROLE_MERCHANT,
        )
    return ""


def refresh_titles_for_buyer(buyer) -> dict:
    """买家改名后刷新其全部 Crisp 会话标题（``bp:`` 与 ``bm:``）。

    逐条 ``force`` 补写 meta（绕过「标题已存在」判断与进程内 ``_META_READY``
    缓存）；单条异常/失败只 warning 并计入 ``failed``，不影响其他会话，也不把
    异常抛回调用方（改名接口的 on_commit 钩子依赖这一点）。

    返回 ``{"total": n, "updated": n, "failed": n}``，便于测试与排查。
    """

    stats = {"total": 0, "updated": 0, "failed": 0}
    buyer_id = public_id_of(buyer)
    if not buyer_id:
        return stats
    buyer_name = merchant_chat_buyer_name(buyer)
    email = str(getattr(buyer, "email", "") or "").strip()
    sessions = {
        row.thread_key: row
        for row in CrispMirrorSession.objects.filter(
            Q(thread_key=f"{META_THREAD_BUYER_PLATFORM}:{buyer_id}")
            | Q(thread_key__startswith=f"{META_THREAD_BUYER_MERCHANT}:{buyer_id}:")
        )
    }
    for thread_key, session in sessions.items():
        stats["total"] += 1
        title = title_for_buyer_thread(thread_key, buyer_name)
        if not title:
            stats["failed"] += 1
            continue
        try:
            ok = _backfill_conversation_meta(
                session.session_id, title, email, force=True
            )
        except Exception:  # noqa: BLE001 - 单条失败不影响其他会话与改名结果
            logger.warning(
                "crisp title refresh crashed",
                extra={
                    "event": "crisp_title_refresh_crashed",
                    "thread_key": thread_key,
                    "session_id": session.session_id,
                },
            )
            stats["failed"] += 1
            continue
        if ok:
            stats["updated"] += 1
        else:
            stats["failed"] += 1
            logger.warning(
                "crisp title refresh failed",
                extra={
                    "event": "crisp_title_refresh_failed",
                    "thread_key": thread_key,
                    "session_id": session.session_id,
                },
            )
    return stats
