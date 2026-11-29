"""跨端登录态广播（迭代文档04 C01）：同域 cookie `logout_at` + 服务端时间戳校验。

购物端（`joybuy_buyer_session`）与商家端（`joybuy_staff_session`）是两套独立
会话，但共用同一个浏览器域（开发 localhost，生产 *.joyfumi.com）。任一端
退出登录时：

1. 撤销自己这一端的会话并删自己的会话 cookie（原有行为不变）；
2. 额外写一个**同域、前端可读**的 `logout_at` cookie（服务端毫秒时间戳）。

另一端在解析会话时（middleware，每个请求 / 页面初始化都会走到）比较
`session.created_at` 与 `logout_at`：会话早于退出时间即视为已退出——顺手把
该会话置为撤销并当作未登录。这样「商家端退出后回到商家端仍是登录态」不会
发生（staff 会话已撤销 + 时间戳兜底），购物端打开时也直接是未登录。

选择服务端时间戳而不是浏览器 `Date.now()`：两端时间戳同源，不存在客户端
时钟偏差导致误判的问题。前端只需比较 `logout_at` 与 session 端点下发的
`session_started_at`（同为本会话 created_at 的毫秒值）即可做初始化自检。
"""

from datetime import datetime

from django.conf import settings

LOGOUT_AT_COOKIE = "logout_at"
# logout_at 至少要覆盖一次最长会话的生命周期：超过这个窗口的旧会话本来也已
# 过期，保留更久没有意义，还会让 cookie 无限增长。
LOGOUT_AT_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


def now_ms() -> int:
    from django.utils import timezone

    return int(timezone.now().timestamp() * 1000)


def created_at_ms(created_at: datetime | None) -> int:
    if created_at is None:
        return 0
    return int(created_at.timestamp() * 1000)


def _cookie_domain(request) -> str | None:
    """生产把 cookie 域放宽到 `.joyfumi.com`（商家端在独立子域）；本地不设 domain。

    与商家端会话 cookie 的域策略保持一致（见 views_shop_application：本地
    127.0.0.1/localhost 保持 host-only）。开发环境购物端 :3000 与商家端 :5174
    同 host、不同端口——cookie 不区分端口，天然共享。
    """

    host = ""
    if request is not None:
        host = (request.get_host() or "").split(":")[0].lower()
    return ".joyfumi.com" if host.endswith("joyfumi.com") else None


def set_logout_at_cookie(response, request) -> None:
    """写 `logout_at`：非 httpOnly（前端初始化自检要读），path=/ 全站可见。"""

    response.set_cookie(
        key=LOGOUT_AT_COOKIE,
        value=str(now_ms()),
        max_age=LOGOUT_AT_MAX_AGE_SECONDS,
        httponly=False,
        secure=settings.SESSION_COOKIE_SECURE,
        samesite="Lax",
        path="/",
        domain=_cookie_domain(request),
    )


def logout_at_value(request) -> int:
    raw = (request.COOKIES.get(LOGOUT_AT_COOKIE) or "").strip() if request is not None else ""
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def session_invalidated_by_logout(request, created_at: datetime | None) -> bool:
    """会话创建时间早于最近一次（任一端）退出时间 → 视为已退出。

    比较用毫秒：会话创建时间与退出时间同一毫秒时也按"已退出"处理——只有
    紧贴在退出之后、同一毫秒内完成的登录才会被误伤，实际不可能发生；反过来
    用严格小于会让"刚创建就退出"的测试/极端并发出现漏判。
    """

    logout_at = logout_at_value(request)
    if not logout_at or created_at is None:
        return False
    return created_at_ms(created_at) <= logout_at
