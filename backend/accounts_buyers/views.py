import logging
import urllib.parse

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.middleware.csrf import get_token
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts_buyers import oauth
from accounts_buyers.api_exceptions import BuyerApiError
from accounts_buyers.domain import (
    VerificationCodeExpired,
    VerificationCodeInvalid,
    VerificationCodeLocked,
    VerificationDeliveryUnavailable,
)
from accounts_buyers.models import BuyerAccount, VerificationCode
from accounts_buyers.normalization import normalize_identifier
from accounts_buyers.password_policy import PasswordPolicyError, validate_new_password
from accounts_buyers.serializers import (
    BuyerLoginSerializer,
    BuyerPasswordResetRequestSerializer,
    BuyerPasswordResetSerializer,
    BuyerRegisterSerializer,
    VerificationCodeRequestSerializer,
)
from accounts_buyers.services import (
    clear_rate_limit,
    consume_merchant_handoff_token,
    consume_verification_code,
    create_buyer_session,
    delete_buyer_session_cookie,
    deliver_verification_code,
    ensure_display_name,
    increment_rate_limit,
    issue_verification_code,
    rate_limit_key,
    rate_limit_reached,
    revoke_buyer_session,
    set_buyer_session_cookie,
)
from common.platform_time import iso_platform
from common.session_broadcast import created_at_ms, set_logout_at_cookie
from merchants.models import MerchantApplication

logger = logging.getLogger(__name__)

DUMMY_PASSWORD_HASH = make_password(None)

# C-02（迭代文档07）：购物端支持的语言短码。与 storefront 的 i18n 语言列表
# 一致（en/zh/fr/de/nl/ja/ko），落库只存这一个字段。
BUYER_LOCALES = ("en", "zh", "fr", "de", "nl", "ja", "ko")


def _client_ip(request) -> str | None:
    return request.META.get("REMOTE_ADDR")


def _merchant_application_brief(account: BuyerAccount) -> dict:
    """需求 12.2：申请店铺状态随买家 session 一次带回（头部不再单独发请求）。

    只取状态与店铺 public_id 两个轻字段；无申请时两者均为 None。
    """

    application = (
        MerchantApplication.objects.select_related("merchant")
        .only("status", "merchant__public_id")
        .filter(buyer=account)
        .first()
    )
    return {
        "merchant_application_status": application.status if application else None,
        "merchant_id": (
            str(application.merchant.public_id)
            if application is not None and application.merchant is not None
            else None
        ),
    }


def _ensure_display_name(account: BuyerAccount) -> str:
    """兼容旧调用点：生成规则已移到 `services.ensure_display_name`（oauth 也用它）。"""

    return ensure_display_name(account)


# 迭代07 S-30：同一买家 X 秒内最多刷新一次 Crisp 会话标题（防止改名被刷爆 Crisp API）。
CRISP_TITLE_REFRESH_WINDOW_SECONDS = 60


def _queue_crisp_title_refresh(account: BuyerAccount) -> None:
    """改名后刷新该买家的 Crisp 会话标题（``transaction.on_commit``，失败只 warning）。

    改名本身必须成功：钩子里任何异常（含未配置 Crisp、网络失败、频控异常）都被
    吞掉并记 warning，绝不回滚 ``display_name``。限频用现有 ``cache`` 频控设施，
    同一买家 ``CRISP_TITLE_REFRESH_WINDOW_SECONDS`` 内只真正刷新一次。
    """

    account_pk = account.pk

    def _run() -> None:
        try:
            key = rate_limit_key("crisp-title-refresh", str(account_pk))
            if increment_rate_limit(key, CRISP_TITLE_REFRESH_WINDOW_SECONDS) > 1:
                return
            # 延迟导入：accounts_buyers 是底层模块，避免与其他 app 的导入顺序耦合。
            from merchant_ops.crisp_mirror import refresh_titles_for_buyer

            refresh_titles_for_buyer(account)
        except Exception:  # noqa: BLE001 - 钩子异常绝不影响改名结果
            logger.warning("crisp title refresh hook failed", exc_info=True)

    transaction.on_commit(_run)


def _account_payload(account: BuyerAccount) -> dict:
    return {
        "id": str(account.public_id),
        "email": account.email,
        "phone": account.phone_e164,
        "status": account.status,
        # 需求 13.5-6: 头像下拉展示名（未设置时首次生成并固定存库）。
        "display_name": _ensure_display_name(account),
        # 迭代02：登录渠道（EMAIL / FACEBOOK / GOOGLE）。
        "auth_provider": account.auth_provider or BuyerAccount.AuthProvider.EMAIL,
        # 迭代文档05 C2-01：是否已设过平台登录密码（决定下拉显示【设置登录密码】
        # 还是【修改密码】；与 auth_provider 无关）。
        "has_password": account.has_password,
        # docs/12 6-6: storefront gates Buy now / Add to cart on this flag.
        "purchase_whitelisted": account.purchase_whitelisted,
        # 余额仅作为支付方式记录，下单不校验、不扣款（2026-11-28 拍板）；
        # 这里只把真实余额透出给购物端结账页展示（与商家钱包是两套独立账户）。
        "balance": str(account.balance),
        # C-02（迭代文档07）：账号语言偏好（短码，空串 = 从未选择）。
        # 前端优先级：cookie（本机最近一次显式选择）> last_locale > 默认 en；
        # 后端只存与下发，不参与「谁盖谁」的判定（2026-12-02 修正，之前写反了）。
        "last_locale": account.last_locale or "",
        # 需求 12.2：申请店铺状态 + 已开通店铺 id（无申请时均为 None）。
        **_merchant_application_brief(account),
    }


@method_decorator(ensure_csrf_cookie, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class BuyerCsrfAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]


class VerificationCodeView(BuyerCsrfAPIView):
    def post(self, request):
        serializer = VerificationCodeRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        limit_key = rate_limit_key(
            "verification-send",
            data["target"],
            _client_ip(request) or "unknown",
        )
        count = increment_rate_limit(limit_key, settings.VERIFICATION_CODE_SEND_WINDOW_SECONDS)
        if count > settings.VERIFICATION_CODE_SEND_LIMIT:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_RATE_LIMITED",
                message="Too many verification codes were requested. Try again later.",
                status_code=429,
            )

        code, record = issue_verification_code(**data)
        try:
            deliver_verification_code(channel=data["channel"], target=data["target"], code=code)
        except VerificationDeliveryUnavailable as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_DELIVERY_UNAVAILABLE",
                message="This verification channel is not configured.",
                status_code=503,
            ) from exc

        payload = {
            "status": "accepted",
            "expires_at": iso_platform(record.expires_at),
        }
        if settings.VERIFICATION_CODE_TEST_MODE:
            payload["test_code"] = code
        return Response(payload, status=202)


class BuyerRegisterView(BuyerCsrfAPIView):
    def post(self, request):
        serializer = BuyerRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        identifier_field = (
            "email" if data["channel"] == VerificationCode.Channel.EMAIL else "phone_e164"
        )

        if BuyerAccount.objects.filter(**{identifier_field: data["target"]}).exists():
            raise BuyerApiError(
                business_code="BUYER_ACCOUNT_EXISTS",
                message="An account already exists for this identifier.",
                status_code=409,
            )

        try:
            consume_verification_code(
                channel=data["channel"],
                target=data["target"],
                purpose=data["purpose"],
                code=data["verification_code"],
            )
            with transaction.atomic():
                now = timezone.now()
                account = BuyerAccount(
                    **{identifier_field: data["target"]},
                    last_login_at=now,
                    # 批次 CA：新注册买家默认不进购买白名单（后台可手动加入）。
                    purchase_whitelisted=False,
                )
                account.set_password(data["password"])
                if identifier_field == "email":
                    account.email_verified_at = now
                else:
                    account.phone_verified_at = now
                account.save()
        except VerificationCodeExpired as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_EXPIRED",
                message="The verification code has expired.",
                status_code=400,
            ) from exc
        except VerificationCodeLocked as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_LOCKED",
                message="Too many incorrect verification attempts.",
                status_code=429,
            ) from exc
        except VerificationCodeInvalid as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_INVALID",
                message="The verification code is invalid.",
                status_code=400,
            ) from exc
        except IntegrityError as exc:
            raise BuyerApiError(
                business_code="BUYER_ACCOUNT_EXISTS",
                message="An account already exists for this identifier.",
                status_code=409,
            ) from exc

        token, _ = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        response = Response({"account": _account_payload(account)}, status=201)
        set_buyer_session_cookie(response, token)
        return response


@method_decorator(ensure_csrf_cookie, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class BuyerEmailRegisterView(BuyerCsrfAPIView):
    """邮箱手动注册（迭代02 拍板）：自填账号 + 密码即可注册成功，不做邮箱验证码。

    账号（邮箱）唯一，系统 ID 始终唯一，以 ID 区分用户；登录渠道记录为 EMAIL。
    """

    def post(self, request):
        import re

        from django.db import IntegrityError
        from rest_framework.response import Response

        from accounts_buyers.services import create_buyer_session, set_buyer_session_cookie

        payload = request.data or {}
        email = str(payload.get("email") or "").strip().lower()
        password = str(payload.get("password") or "")
        if not email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise BuyerApiError(
                business_code="EMAIL_INVALID", message="请输入有效的邮箱地址。", status_code=400
            )
        if len(password) < 8:
            raise BuyerApiError(
                business_code="PASSWORD_TOO_SHORT", message="密码至少 8 位。", status_code=400
            )
        if BuyerAccount.objects.filter(email=email).exists():
            raise BuyerApiError(
                business_code="BUYER_ACCOUNT_EXISTS",
                message="该邮箱已注册，请直接登录。",
                status_code=409,
            )
        try:
            with transaction.atomic():
                now = timezone.now()
                account = BuyerAccount(
                    email=email,
                    last_login_at=now,
                    auth_provider=BuyerAccount.AuthProvider.EMAIL,
                    email_verified_at=now,
                    # 批次 CA：新注册买家默认不进购买白名单（后台可手动加入）。
                    purchase_whitelisted=False,
                )
                account.set_password(password)
                account.save()
        except IntegrityError as exc:
            raise BuyerApiError(
                business_code="BUYER_ACCOUNT_EXISTS",
                message="该邮箱已注册，请直接登录。",
                status_code=409,
            ) from exc

        token, _ = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        response = Response({"account": _account_payload(account)}, status=201)
        set_buyer_session_cookie(response, token)
        return response


class BuyerPasswordResetRequestView(BuyerCsrfAPIView):
    """POST /api/v1/auth/buyer/password/reset/request：忘记密码第一步（C-08）。

    迭代文档07 C-08 要求购物端「重置密码」可用；本接口向账号邮箱发 6 位验证码，
    复用注册那条发码通道、限流窗口与有效期（``VERIFICATION_CODE_*``）。

    **防账号枚举**：邮箱不存在时同样返回 **200** 且不写任何记录、不发信；响应体
    两种情况完全一致（只有 ``status``），前端统一提示「若该邮箱已注册，验证码
    已发送」。测试模式（``VERIFICATION_CODE_TEST_MODE``）下额外回 ``test_code``
    方便单测，生产环境该开关被 settings 强制关闭。

    状态码取 200（不是注册发码接口的 202）：契约由 team-lead 2026-12-02 定为
    200，且前端按 2xx 处理，两者兼容。
    """

    def post(self, request):
        serializer = BuyerPasswordResetRequestSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        # 限流与注册同一口径：先限流再判存在性，避免「限流只在存在时有反应」
        # 成为另一种探测信号。
        limit_key = rate_limit_key(
            "verification-send",
            email,
            _client_ip(request) or "unknown",
        )
        count = increment_rate_limit(limit_key, settings.VERIFICATION_CODE_SEND_WINDOW_SECONDS)
        if count > settings.VERIFICATION_CODE_SEND_LIMIT:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_RATE_LIMITED",
                message="Too many verification codes were requested. Try again later.",
                status_code=429,
            )

        account = BuyerAccount.objects.filter(email=email).first()
        if account is None:
            return Response({"status": "accepted"}, status=200)

        code, record = issue_verification_code(
            channel=VerificationCode.Channel.EMAIL,
            target=email,
            purpose=VerificationCode.Purpose.PASSWORD_RESET,
        )
        try:
            deliver_verification_code(
                channel=VerificationCode.Channel.EMAIL, target=email, code=code
            )
        except VerificationDeliveryUnavailable as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_DELIVERY_UNAVAILABLE",
                message="This verification channel is not configured.",
                status_code=503,
            ) from exc

        payload = {"status": "accepted"}
        if settings.VERIFICATION_CODE_TEST_MODE:
            payload["test_code"] = code
            payload["expires_at"] = iso_platform(record.expires_at)
        return Response(payload, status=200)


class BuyerPasswordResetView(BuyerCsrfAPIView):
    """POST /api/v1/auth/buyer/password/reset：忘记密码第二步（C-08）。

    校验 ``PASSWORD_RESET`` 验证码 → 按 C-08 口径校验新密码 → **吊销该账号全部
    买家会话**（与改密同一口径：所有设备立即失效，含当前浏览器）→ 落新密码。
    验证码一次性（消费成功即置 ``consumed_at``），失败不消耗。

    顺序说明：先校验密码、后消费验证码，避免「密码不合规白烧掉一次码」；
    密码校验需要账号实体（判断「不得与账号相同」），所以先取账号，
    账号不存在时按验证码无效返回，不区分「无此邮箱」与「码不对」。
    """

    def post(self, request):
        serializer = BuyerPasswordResetSerializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        email = data["email"]
        account = BuyerAccount.objects.filter(email=email).first()
        if account is None:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_INVALID",
                message="The verification code is invalid.",
                status_code=400,
            )

        try:
            new_password = validate_new_password(
                data.get("new_password"),
                confirm=data.get("confirm_password"),
                account=account,
            )
        except PasswordPolicyError as exc:
            raise BuyerApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc

        try:
            consume_verification_code(
                channel=VerificationCode.Channel.EMAIL,
                target=email,
                purpose=VerificationCode.Purpose.PASSWORD_RESET,
                code=data["code"],
            )
        except VerificationCodeExpired as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_EXPIRED",
                message="The verification code has expired.",
                status_code=400,
            ) from exc
        except VerificationCodeLocked as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_LOCKED",
                message="Too many incorrect verification attempts.",
                status_code=429,
            ) from exc
        except VerificationCodeInvalid as exc:
            raise BuyerApiError(
                business_code="VERIFICATION_CODE_INVALID",
                message="The verification code is invalid.",
                status_code=400,
            ) from exc

        with transaction.atomic():
            locked = BuyerAccount.objects.select_for_update().get(pk=account.pk)
            locked.set_password(new_password)
            locked.save(update_fields=["password", "updated_at"])
            # 重置密码 = 换凭证：所有已登录设备立即失效（0d0u 口径）。
            revoked = locked.sessions.filter(revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            )

        return Response({"status": "password_reset", "revoked_sessions": revoked})


class BuyerLoginView(BuyerCsrfAPIView):
    def post(self, request):
        serializer = BuyerLoginSerializer(data=request.data, context={})
        serializer.is_valid(raise_exception=True)
        identifier = serializer.validated_data["identifier"]
        password = serializer.validated_data["password"]
        identifier_field = serializer.context["identifier_field"]
        limit_key = rate_limit_key(
            "login-failure",
            identifier,
            _client_ip(request) or "unknown",
        )

        if rate_limit_reached(limit_key, settings.BUYER_LOGIN_FAILURE_LIMIT):
            raise BuyerApiError(
                business_code="BUYER_LOGIN_RATE_LIMITED",
                message="Too many failed login attempts. Try again later.",
                status_code=429,
            )

        account = BuyerAccount.objects.filter(**{identifier_field: identifier}).first()
        password_valid = (
            account.check_password(password)
            if account
            else check_password(password, DUMMY_PASSWORD_HASH)
        )
        if not account or not password_valid:
            increment_rate_limit(limit_key, settings.BUYER_LOGIN_FAILURE_WINDOW_SECONDS)
            raise BuyerApiError(
                business_code="INVALID_CREDENTIALS",
                message="The identifier or password is incorrect.",
                status_code=401,
            )
        if not account.is_active:
            raise BuyerApiError(
                business_code="BUYER_ACCOUNT_DISABLED",
                message="This account is disabled.",
                status_code=403,
            )

        clear_rate_limit(limit_key)
        account.last_login_at = timezone.now()
        account.save(update_fields=["last_login_at", "updated_at"])
        token, _ = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        response = Response({"account": _account_payload(account)})
        set_buyer_session_cookie(response, token)
        return response


class BuyerLogoutView(BuyerCsrfAPIView):
    def post(self, request):
        revoke_buyer_session(getattr(request, "buyer_session", None))
        response = Response(status=204)
        delete_buyer_session_cookie(response)
        # C01：同域 `logout_at` 时间戳——商家端下一次初始化会据此同步失效。
        set_logout_at_cookie(response, request)
        return response


class BuyerSetPasswordView(BuyerCsrfAPIView):
    """POST /api/v1/auth/buyer/set-password：首次设置平台登录密码（05 C2-01）。

    适用对象：**从未设过密码**的第三方（Google / Facebook）账号——建号时写的是
    Django unusable 哈希，所以这里不要求旧密码。规则与改密入口完全一致（同一份
    ``accounts_buyers.password_policy``），错误码/文案同源。

    * 不修改 ``auth_provider``、不动 ``BuyerIdentity``：第三方一键登录照旧可用；
    * 成功后邮箱 + 密码也能登录（登录接口只看标识与密码哈希，不看渠道）；
    * 拍板 10：**不做邮箱验证**，允许直接设置。
    """

    def post(self, request):
        account = getattr(request, "buyer_account", None)
        if account is None:
            raise BuyerApiError(
                business_code="AUTH_REQUIRED", message="请先登录后再操作。", status_code=401
            )
        if account.has_password:
            raise BuyerApiError(
                business_code="PASSWORD_ALREADY_SET",
                message="该账号已设置登录密码，请使用「修改密码」。",
                status_code=400,
            )

        payload = request.data or {}
        try:
            password = validate_new_password(
                payload.get("new_password"),
                confirm=payload.get("confirm_password"),
                account=account,
            )
        except PasswordPolicyError as exc:
            raise BuyerApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc

        with transaction.atomic():
            # 并发两次提交以第一次为准，避免后到的覆盖前面已设好的密码。
            locked = BuyerAccount.objects.select_for_update().get(pk=account.pk)
            if locked.has_password:
                raise BuyerApiError(
                    business_code="PASSWORD_ALREADY_SET",
                    message="该账号已设置登录密码，请使用「修改密码」。",
                    status_code=400,
                )
            locked.set_password(password)
            locked.save(update_fields=["password", "updated_at"])

        account.refresh_from_db()
        return Response(
            {
                "account": _account_payload(account),
                "password_set": True,
                "has_password": account.has_password,
            }
        )


class BuyerChangePasswordView(BuyerCsrfAPIView):
    """POST /api/v1/account/change-password：已登录买家修改密码。

    校验旧密码（check_password）→ set_password → 撤销该账号全部未撤销会话
    （0d0u 口径：UPDATE buyer_session SET revoked_at=now() WHERE account_id=?
    AND revoked_at IS NULL）→ 立即为当前请求重新签发一个会话并写回 cookie：
    其他设备/标签页被安全登出，当前浏览器保持登录态不被踢出。

    迭代文档05 C2-01：不再按 ``auth_provider`` 拒绝。「是否已有密码」由
    ``account.has_password`` 判定——三方账号设过密码后走这条同一路径；
    从未设过密码的账号引导去 ``/auth/buyer/set-password``（不要求旧密码）。
    """

    def post(self, request):
        account = getattr(request, "buyer_account", None)
        if account is None:
            raise BuyerApiError(
                business_code="AUTH_REQUIRED", message="Sign in required.", status_code=401
            )
        if not account.has_password:
            raise BuyerApiError(
                business_code="PASSWORD_NOT_SET",
                message="该账号还没有登录密码，请先设置登录密码。",
                status_code=400,
            )

        payload = request.data or {}
        old_password = str(payload.get("old_password") or "")
        if not old_password:
            raise BuyerApiError(
                business_code="PASSWORD_REQUIRED",
                message="请输入旧密码和新密码。",
                status_code=400,
            )
        try:
            new_password = validate_new_password(
                payload.get("new_password"),
                confirm=payload.get("confirm_password"),
                account=account,
            )
        except PasswordPolicyError as exc:
            raise BuyerApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc
        if not account.check_password(old_password):
            raise BuyerApiError(
                business_code="INVALID_CREDENTIALS",
                message="旧密码不正确。",
                status_code=400,
            )

        with transaction.atomic():
            account.set_password(new_password)
            account.save(update_fields=["password", "updated_at"])
            # 撤销该账号全部有效会话（含当前请求这条）；随后重新签发当前会话。
            revoked_count = account.sessions.filter(revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            )

        token, _session = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        response = Response(
            {"account": _account_payload(account), "password_changed": True, "revoked_sessions": revoked_count}
        )
        set_buyer_session_cookie(response, token)
        return response


class BuyerDisplayNameView(BuyerCsrfAPIView):
    """PATCH /api/v1/account/profile：账户页【编辑名称】（迭代文档04 C05）。

    只允许改展示名 `display_name`，邮箱/密码等敏感字段一律不接受：
    * 请求体出现 `display_name` 以外的任何键 → 400，避免借改名接口越权；
    * 展示名去首尾空格后 1–30 字符，不允许换行/制表等控制字符。

    改名后购物端重新拉一次 `/auth/buyer/session` 即可同步顶部问候、账户页，
    评论署名读的是 `reviewer.display_name`（实时关联），无需额外同步。
    """

    MAX_LENGTH = 30

    def patch(self, request):
        account = getattr(request, "buyer_account", None)
        if account is None:
            raise BuyerApiError(
                business_code="AUTH_REQUIRED", message="Sign in required.", status_code=401
            )

        payload = request.data or {}
        unexpected = sorted(set(payload) - {"display_name"})
        if unexpected:
            raise BuyerApiError(
                business_code="DISPLAY_NAME_FIELD_NOT_ALLOWED",
                message="只能修改名称，邮箱与密码不可通过该接口变更。",
                status_code=400,
            )

        raw = payload.get("display_name")
        if not isinstance(raw, str):
            raise BuyerApiError(
                business_code="DISPLAY_NAME_INVALID", message="请输入有效的名称。", status_code=400
            )
        name = raw.strip()
        if not name:
            raise BuyerApiError(
                business_code="DISPLAY_NAME_REQUIRED", message="名称不能为空。", status_code=400
            )
        if len(name) > self.MAX_LENGTH:
            raise BuyerApiError(
                business_code="DISPLAY_NAME_TOO_LONG",
                message=f"名称最多 {self.MAX_LENGTH} 个字符。",
                status_code=400,
            )
        if any(ord(char) < 32 for char in name):
            raise BuyerApiError(
                business_code="DISPLAY_NAME_INVALID", message="请输入有效的名称。", status_code=400
            )

        account.display_name = name
        account.save(update_fields=["display_name", "updated_at"])
        # 迭代07 S-30 方案 B：Crisp Inbox 会话标题里的买家昵称跟着改（提交后异步补写）。
        _queue_crisp_title_refresh(account)
        return Response({"account": _account_payload(account)})


class BuyerLocaleView(BuyerCsrfAPIView):
    """POST /api/v1/account/locale：切换语言时把偏好写进账号（C-02）。

    规则（迭代文档07 DC-08）：

    * 已登录：``{locale}`` 必须在 :data:`BUYER_LOCALES` 白名单内，写入
      ``BuyerAccount.last_locale``；同一账号所有设备共用一份偏好。
    * **未登录**：返回 200 但不写库（游客的语言只存 cookie/localStorage，
      前端本就在本地处理），返回 ``authenticated=false``。这样前端可以无脑
      每次切换都调一次，不需要先判断登录态。

    后端只负责存储与下发（登录/会话接口回传 ``last_locale``），跳转由前端按
    「账号字段 > cookie > 默认 en」的优先级决定。
    """

    def post(self, request):
        payload = request.data or {}
        raw = payload.get("locale")
        locale = str(raw or "").strip().lower()
        if locale not in BUYER_LOCALES:
            raise BuyerApiError(
                business_code="LOCALE_INVALID",
                message="不支持的语言。",
                status_code=400,
            )
        account = getattr(request, "buyer_account", None)
        if account is None:
            # 未登录：只确认前端传的码合法，不落库（也没有账号可落）。
            return Response({"authenticated": False, "last_locale": locale})
        if account.last_locale != locale:
            account.last_locale = locale
            account.save(update_fields=["last_locale", "updated_at"])
        return Response({"authenticated": True, "last_locale": locale})


class BuyerSessionView(BuyerCsrfAPIView):
    def get(self, request):
        account = getattr(request, "buyer_account", None)
        session = getattr(request, "buyer_session", None)
        response = Response(
            {
                "authenticated": account is not None,
                "account": _account_payload(account) if account else None,
                # C2-01：顶层也放一份，前端两处都读（account.has_password 同值）。
                "has_password": bool(account and account.has_password),
                "csrf_token": get_token(request),
                # C01：本端登录时间（本会话创建时间的毫秒值），前端与同域
                # `logout_at` 对比即可判断是否已被另一端退出。
                "session_started_at": created_at_ms(session.created_at) if session else 0,
            }
        )
        # 2026-11-27：会话是逐请求的私人数据（管理端审核通过后必须立即可见）。
        # 没有显式缓存头时浏览器/代理可对 GET 做启发式缓存，前端后台再校验会
        # 拿到旧状态；显式 no-store 让每次请求都打到后端。
        response["Cache-Control"] = "no-store"
        return response


class BuyerMerchantHandoffView(BuyerCsrfAPIView):
    """POST /api/v1/auth/buyer/merchant-handoff：兑换商家端一次性 token。

    无需登录（这是登录入口）。与其它买家写接口一致走 ``BuyerCsrfAPIView``：
    storefront 先 GET /auth/buyer/session 拿 csrftoken，再带 X-CSRFToken POST。
    兑换成功后在**购物端自己的 host** 上写 host-only session cookie。
    """

    def post(self, request):
        token = str((request.data or {}).get("token") or "").strip()
        account = consume_merchant_handoff_token(token)
        if account is None:
            raise BuyerApiError(
                business_code="HANDOFF_TOKEN_INVALID",
                message="登录凭证已过期，请从商家端重新进入",
                status_code=400,
            )

        session_token, _session = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        response = Response({"email": account.email})
        set_buyer_session_cookie(response, session_token)
        return response


# ---------------------------------------------------------------------------
# 三方登录（docs/16）：三个端点都是 GET，安全性靠 state + PKCE
# ---------------------------------------------------------------------------


def _oauth_error_redirect(code: str) -> HttpResponseRedirect:
    """失败统一回商城登录页（同域），由前端按 oauth_error 渲染文案。"""

    query = urllib.parse.urlencode({"oauth_error": code})
    return HttpResponseRedirect(f"{settings.STOREFRONT_BASE_URL}/auth/login?{query}")


class OAuthProvidersView(BuyerCsrfAPIView):
    """GET /api/v1/auth/buyer/oauth/providers：全部支持渠道 + enabled 标记。

    未配置凭据的渠道也返回（enabled=False），前端据此渲染同款按钮但点击提示不可用。
    """

    def get(self, request):
        return Response({"providers": oauth.providers_payload()})


class BuyerIdentifierLookupView(BuyerCsrfAPIView):
    """POST /api/v1/auth/buyer/identifier/lookup：email-first 第一步的分流判断。

    只回答「这个邮箱/手机号是否已注册」，**不返回**账号 id、登录渠道、注册时间等任何
    可关联信息。该接口天然可被用于账号枚举（docs/17 §4 / §7），因此：
    - 限额比登录更紧（默认 5 次/60s/IP+标识指纹），且命中与未命中**都计数**；
    - 无论命中与否都跑一次 dummy 哈希校验，避免靠响应耗时侧信道区分。
    """

    def post(self, request):
        raw = str((request.data or {}).get("identifier") or "").strip()
        try:
            field, value = normalize_identifier(raw)
        except ValidationError as exc:
            raise BuyerApiError(
                business_code="IDENTIFIER_INVALID",
                message="请输入有效的邮箱或手机号。",
                status_code=400,
            ) from exc

        limit_key = rate_limit_key(
            "identifier-lookup", value, _client_ip(request) or "unknown"
        )
        if (
            increment_rate_limit(limit_key, settings.IDENTIFIER_LOOKUP_WINDOW_SECONDS)
            > settings.IDENTIFIER_LOOKUP_LIMIT
        ):
            raise BuyerApiError(
                business_code="IDENTIFIER_LOOKUP_RATE_LIMITED",
                message="查询过于频繁，请稍后再试。",
                status_code=429,
            )

        # 禁用账号也按「存在」返回：让用户走正常的密码步，由登录接口报禁用，
        # 避免多一个"存在但被禁用"的可枚举状态。
        exists = BuyerAccount.objects.filter(**{field: value}).exists()
        check_password(value, DUMMY_PASSWORD_HASH)  # 恒定耗时
        return Response({"kind": "EMAIL" if field == "email" else "PHONE", "exists": exists})


class OAuthStartView(BuyerCsrfAPIView):
    """GET .../oauth/<provider>/start?next=/account → 302 到授权页。"""

    def get(self, request, provider):
        limit_key = rate_limit_key(
            "oauth-start", provider, _client_ip(request) or "unknown"
        )
        if (
            increment_rate_limit(limit_key, settings.OAUTH_START_WINDOW_SECONDS)
            > settings.OAUTH_START_LIMIT
        ):
            return _oauth_error_redirect("rate_limited")
        try:
            return HttpResponseRedirect(oauth.start_login(provider, request.GET.get("next")))
        except oauth.OAuthError as exc:
            return _oauth_error_redirect(exc.code)


class OAuthCallbackView(BuyerCsrfAPIView):
    """GET .../oauth/<provider>/callback?code&state：换 token、认人、种 session cookie。

    回调落在商城同域（生产 nginx `/api/` → Django；开发走 Nuxt `/api` 代理），
    所以这里种下的 host-only cookie 浏览器能直接带到商城页面。
    """

    def get(self, request, provider):
        try:
            account, next_path = oauth.complete_login(
                provider, code=request.GET.get("code"), state=request.GET.get("state")
            )
        except oauth.OAuthError as exc:
            # 只记业务码，不记 provider 原文（可能带 code / token）。
            logger.info("buyer_oauth_failed provider=%s code=%s", provider, exc.code)
            return _oauth_error_redirect(exc.code)

        session_token, _session = create_buyer_session(
            account=account,
            ip_address=_client_ip(request),
            user_agent=request.headers.get("User-Agent", ""),
        )
        logger.info(
            "buyer_oauth_login provider=%s account=%s", provider, account.public_id
        )
        response = HttpResponseRedirect(f"{settings.STOREFRONT_BASE_URL}{next_path}")
        set_buyer_session_cookie(response, session_token)
        return response
