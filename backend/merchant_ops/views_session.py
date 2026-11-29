"""商家端会话端点：/api/v1/merchant/session 与 /api/v1/merchant/logout。

2026-11-29 三端会话彻底隔离：管理端只认 joybuy_admin_session、商家端只认
joybuy_staff_session，两边都不回退。商家端不能再借 /admin/auth/session 做
门禁，因此在这里提供语义相同的专用端点。
"""

from django.middleware.csrf import get_token
from rest_framework.response import Response

from accounts_staff.services import delete_staff_session_cookie, revoke_staff_session
from accounts_staff.views import StaffCsrfAPIView, _staff_payload
from common.session_broadcast import created_at_ms, set_logout_at_cookie


class MerchantSessionView(StaffCsrfAPIView):
    def get(self, request):
        staff = getattr(request, "staff_account", None)
        session = getattr(request, "staff_session", None)
        return Response(
            {
                "authenticated": staff is not None,
                "staff": _staff_payload(staff) if staff else None,
                "csrf_token": get_token(request),
                # C01：本端登录时间，供商家端初始化时与同域 logout_at 对比。
                "session_started_at": created_at_ms(session.created_at) if session else 0,
            }
        )


class MerchantLogoutView(StaffCsrfAPIView):
    def post(self, request):
        # 只撤销商家端 STAFF 会话、只删 STAFF cookie；
        # 管理端 ADMIN cookie 与购物端 BUYER cookie 绝不触碰。
        revoke_staff_session(getattr(request, "staff_session", None))
        response = Response(status=204)
        delete_staff_session_cookie(response)
        # C01：同域 `logout_at` 时间戳——购物端下一次初始化会据此同步失效。
        set_logout_at_cookie(response, request)
        return response
