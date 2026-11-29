from django.conf import settings

from accounts_staff.services import resolve_staff_session, revoke_staff_session
from common.session_broadcast import session_invalidated_by_logout

# 员工鉴权端点只存在于这两个扁平前缀下（2026-11-29 已核对 config/urls.py 与
# merchant_ops/urls.py：其余前缀都是公开接口或买家会话接口）。
ADMIN_API_PATH_PREFIX = "/api/v1/admin/"
MERCHANT_API_PATH_PREFIX = "/api/v1/merchant/"


class StaffSessionMiddleware:
    """按路径分域解析员工会话。

    2026-11-29 三端会话彻底隔离：管理端独立，禁止与商家/购物端共享 cookie。

    ====================  ==========================  ==============
    路径前缀               读取的 cookie                 其它 cookie
    ====================  ==========================  ==============
    /api/v1/admin/        joybuy_admin_session        一律忽略
    /api/v1/merchant/     joybuy_staff_session        一律忽略
    其它所有路径            不读任何员工 cookie          视为未登录
    ====================  ==========================  ==============

    历史包袱：2026-11-27 曾让管理端 cookie 优先、读不到时回退到 STAFF cookie，
    本意是修「商家会话遮蔽管理员」，但方向反了——商家端 handoff 写入的 STAFF
    cookie（approve 创建的零平台权限 StaffAccount）会在管理端上被接受，导致
    admin-web 的 canView(module) 全 false，用户落到「暂无可用模块」。
    同时管理端会话又会遮蔽商家端（/merchant/shops 变空）。彻底分域后两端互不可见。
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.staff_account = None
        request.staff_session = None

        if request.path.startswith(ADMIN_API_PATH_PREFIX):
            cookie_name = settings.STAFF_ADMIN_SESSION_COOKIE_NAME
        elif request.path.startswith(MERCHANT_API_PATH_PREFIX):
            cookie_name = settings.STAFF_SESSION_COOKIE_NAME
        else:
            # 非员工端点：不解析任何员工 cookie，避免商家/管理会话泄漏到
            # 公开接口或买家接口（也避免未来误把员工鉴权挂到别的前缀）。
            cookie_name = None

        token = request.COOKIES.get(cookie_name) if cookie_name else None
        if token:
            session = resolve_staff_session(token)
            # C01：商家端会话（STAFF cookie）额外做跨端退出同步。管理端会话
            # （ADMIN cookie）与购物端/商家端退出广播隔离，不参与该判定。
            if (
                session
                and cookie_name == settings.STAFF_SESSION_COOKIE_NAME
                and session_invalidated_by_logout(request, session.created_at)
            ):
                revoke_staff_session(session)
                session = None
            if session:
                request.staff_session = session
                request.staff_account = session.staff

        return self.get_response(request)
