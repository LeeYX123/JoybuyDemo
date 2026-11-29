"""商家端会话端点：/api/v1/merchant/session 与 /api/v1/merchant/logout。

2026-11-29 三端会话彻底隔离：管理端只认 joybuy_admin_session、商家端只认
joybuy_staff_session，两边都不回退。商家端不能再借 /admin/auth/session 做
门禁，因此在这里提供语义相同的专用端点。
"""

from django.middleware.csrf import get_token
from rest_framework.response import Response

from accounts_staff.services import delete_staff_session_cookie, revoke_staff_session
from accounts_staff.views import StaffCsrfAPIView, _staff_payload


class MerchantSessionView(StaffCsrfAPIView):
    def get(self, request):
        staff = getattr(request, "staff_account", None)
        return Response(
            {
                "authenticated": staff is not None,
                "staff": _staff_payload(staff) if staff else None,
                "csrf_token": get_token(request),
            }
        )


class MerchantLogoutView(StaffCsrfAPIView):
    def post(self, request):
        # 只撤销商家端 STAFF 会话、只删 STAFF cookie；
        # 管理端 ADMIN cookie 与购物端 BUYER cookie 绝不触碰。
        revoke_staff_session(getattr(request, "staff_session", None))
        response = Response(status=204)
        delete_staff_session_cookie(response)
        return response
