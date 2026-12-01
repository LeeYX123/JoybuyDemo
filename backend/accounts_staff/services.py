import base64
import hashlib
import hmac
import secrets
import struct
import time
from datetime import timedelta
from urllib.parse import quote

from cryptography.fernet import Fernet
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts_staff.domain import TotpInvalid, TotpNotEnrolled, TotpReplay
from accounts_staff.models import StaffAccount, StaffSession, StaffTotpDevice

# 滑动续期节流窗口：5 分钟内的重复请求不重复写库（沿用历史 last_seen_at 的节流值）。
SESSION_RENEW_THROTTLE = timedelta(minutes=5)


def _hmac_digest(secret: str, namespace: str, value: str) -> str:
    message = f"{namespace}:{value}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def session_token_digest(token: str) -> str:
    return _hmac_digest(settings.STAFF_SESSION_HMAC_KEY, "staff-session", token)


def _fernet() -> Fernet:
    derived_key = hashlib.sha256(settings.STAFF_TOTP_ENCRYPTION_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(derived_key))


def encrypt_totp_secret(secret: str) -> str:
    return _fernet().encrypt(secret.encode()).decode()


def decrypt_totp_secret(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode()).decode()


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_code(secret: str, counter: int) -> str:
    padded_secret = secret + "=" * (-len(secret) % 8)
    key = base64.b32decode(padded_secret, casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def current_totp_code(secret: str, timestamp: int | None = None) -> str:
    effective_time = int(time.time()) if timestamp is None else timestamp
    return totp_code(secret, effective_time // settings.STAFF_TOTP_PERIOD_SECONDS)


def provision_totp_device(staff: StaffAccount) -> tuple[StaffTotpDevice, str, str]:
    secret = generate_totp_secret()
    device, _ = StaffTotpDevice.objects.update_or_create(
        staff=staff,
        defaults={
            "secret_ciphertext": encrypt_totp_secret(secret),
            "confirmed_at": timezone.now(),
            "disabled_at": None,
            "last_verified_counter": None,
        },
    )
    label = quote(f"Joybuy:{staff.email}")
    issuer = quote("Joybuy")
    uri = (
        f"otpauth://totp/{label}?secret={secret}&issuer={issuer}"
        f"&period={settings.STAFF_TOTP_PERIOD_SECONDS}&digits=6"
    )
    return device, secret, uri


def verify_totp(staff: StaffAccount, code: str, timestamp: int | None = None) -> None:
    effective_time = int(time.time()) if timestamp is None else timestamp
    current_counter = effective_time // settings.STAFF_TOTP_PERIOD_SECONDS
    error = None

    with transaction.atomic():
        device = (
            StaffTotpDevice.objects.select_for_update()
            .filter(staff=staff, disabled_at__isnull=True)
            .first()
        )
        if device is None:
            error = TotpNotEnrolled()
        else:
            secret = decrypt_totp_secret(device.secret_ciphertext)
            matched_counter = None
            for counter in range(
                current_counter - settings.STAFF_TOTP_ALLOWED_DRIFT_STEPS,
                current_counter + settings.STAFF_TOTP_ALLOWED_DRIFT_STEPS + 1,
            ):
                if hmac.compare_digest(totp_code(secret, counter), code):
                    matched_counter = counter
                    break
            if matched_counter is None:
                error = TotpInvalid()
            elif (
                device.last_verified_counter is not None
                and matched_counter <= device.last_verified_counter
            ):
                error = TotpReplay()
            else:
                device.last_verified_counter = matched_counter
                device.save(update_fields=["last_verified_counter", "updated_at"])

    if error:
        raise error


def create_staff_session(
    *, staff: StaffAccount, ip_address: str | None, user_agent: str, totp_verified: bool
) -> tuple[str, StaffSession]:
    token = secrets.token_urlsafe(32)
    now = timezone.now()
    session = StaffSession.objects.create(
        staff=staff,
        token_digest=session_token_digest(token),
        # 滑动空闲过期：先给一个完整的空闲窗口，之后每次活动都会被续期。
        expires_at=now + timedelta(seconds=settings.SESSION_IDLE_TTL_SECONDS),
        last_seen_at=now,
        totp_verified_at=now if totp_verified else None,
        ip_address=ip_address,
        user_agent=user_agent[:512],
    )
    return token, session


def resolve_staff_session(token: str) -> StaffSession | None:
    now = timezone.now()
    session = (
        StaffSession.objects.select_related("staff")
        .filter(
            token_digest=session_token_digest(token),
            revoked_at__isnull=True,
            expires_at__gt=now,
            staff__status=StaffAccount.Status.ACTIVE,
        )
        .first()
    )
    if session is None:
        return None
    # 滑动空闲过期（2026-12-01）：与管理端 / 购物端同一口径（3 天闲置过期）。
    # 条件见 accounts_buyers.services.resolve_buyer_session 的注释：
    # 距上次活动超过节流窗口，或剩余有效期明显短于一个完整空闲窗口（兼容老会话）。
    # 只续期已经通过 `expires_at__gt=now` 过滤的会话，已过期会话不会被复活。
    idle_ttl = timedelta(seconds=settings.SESSION_IDLE_TTL_SECONDS)
    if (
        session.last_seen_at < now - SESSION_RENEW_THROTTLE
        or session.expires_at < now + idle_ttl - SESSION_RENEW_THROTTLE
    ):
        new_expires_at = now + idle_ttl
        # 一条 SQL 同时更新两列：避免「读-改-写」在并发下互相覆盖。
        StaffSession.objects.filter(pk=session.pk).update(
            last_seen_at=now, expires_at=new_expires_at
        )
        session.last_seen_at = now
        session.expires_at = new_expires_at
    return session


def revoke_staff_session(session: StaffSession | None) -> None:
    if session and session.revoked_at is None:
        session.revoked_at = timezone.now()
        session.save(update_fields=["revoked_at"])


def set_staff_session_cookie(response, token: str, domain: str | None = None) -> None:
    response.set_cookie(
        key=settings.STAFF_SESSION_COOKIE_NAME,
        value=token,
        # 浏览器侧只负责「别把 cookie 弄丢」；真正的 3 天闲置过期由 DB 判定
        # （见 resolve_staff_session 的滑动续期）。
        max_age=settings.SESSION_COOKIE_LIFETIME_SECONDS,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
        path=settings.STAFF_SESSION_COOKIE_PATH,
        domain=domain,
    )


def set_admin_session_cookie(response, token: str) -> None:
    """管理端专用会话 cookie。

    商家端 handoff 写的是 STAFF_SESSION_COOKIE_NAME；管理端单独一个键，
    同浏览器里两者互不遮蔽（2026-11-27 修复：审核商家后管理员被变成商家账号）。
    """

    response.set_cookie(
        key=settings.STAFF_ADMIN_SESSION_COOKIE_NAME,
        value=token,
        max_age=settings.SESSION_COOKIE_LIFETIME_SECONDS,
        httponly=True,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
        path=settings.STAFF_SESSION_COOKIE_PATH,
    )


def delete_admin_session_cookie(response) -> None:
    response.delete_cookie(
        key=settings.STAFF_ADMIN_SESSION_COOKIE_NAME,
        path=settings.STAFF_SESSION_COOKIE_PATH,
        samesite="Lax",
    )


def delete_staff_session_cookie(response) -> None:
    response.delete_cookie(
        key=settings.STAFF_SESSION_COOKIE_NAME,
        path=settings.STAFF_SESSION_COOKIE_PATH,
        samesite="Lax",
    )
    # 兼容历史 Cookie（旧作用域 /api/v1/admin/），避免退出后仍有同名残留。
    for legacy_path in getattr(settings, "STAFF_SESSION_COOKIE_LEGACY_PATHS", ()):
        response.delete_cookie(
            key=settings.STAFF_SESSION_COOKIE_NAME,
            path=legacy_path,
            samesite="Lax",
        )


def rate_limit_key(email: str, ip_address: str) -> str:
    fingerprint = _hmac_digest(
        settings.STAFF_SESSION_HMAC_KEY,
        "staff-login-rate-limit",
        f"{email}:{ip_address}",
    )
    return f"staff-rate:login:{fingerprint}"


def rate_limit_reached(key: str) -> bool:
    return int(cache.get(key, 0)) >= settings.STAFF_LOGIN_FAILURE_LIMIT


def increment_rate_limit(key: str) -> int:
    if cache.add(key, 1, timeout=settings.STAFF_LOGIN_FAILURE_WINDOW_SECONDS):
        return 1
    try:
        return int(cache.incr(key))
    except ValueError:
        cache.set(key, 1, timeout=settings.STAFF_LOGIN_FAILURE_WINDOW_SECONDS)
        return 1


def clear_rate_limit(key: str) -> None:
    cache.delete(key)


def get_staff_permission_codes(staff: StaffAccount) -> set[str]:
    """员工持有的权限码集合。

    ``X.manage`` 会隐式带上 ``X.view``：A16 规定「操作必须同时具备查看」，
    在读取侧统一补齐，避免每个调用点各判一次。
    """

    codes = set(
        staff.roles.values_list("permissions__code", flat=True).exclude(permissions__code=None)
    )
    for code in list(codes):
        if code.endswith(".manage"):
            codes.add(f"{code[: -len('.manage')]}.view")
    return codes
