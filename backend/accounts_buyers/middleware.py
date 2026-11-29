from django.conf import settings

from accounts_buyers.services import resolve_buyer_session, revoke_buyer_session
from common.session_broadcast import session_invalidated_by_logout


class BuyerSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.buyer_account = None
        request.buyer_session = None

        token = request.COOKIES.get(settings.BUYER_SESSION_COOKIE_NAME)
        if token:
            session = resolve_buyer_session(token)
            # C01 跨端退出同步：商家端退出时写的同域 `logout_at` 晚于本会话
            # 创建时间 → 购物端同步失效（顺手撤销，避免旧 cookie 复活）。
            if session and session_invalidated_by_logout(request, session.created_at):
                revoke_buyer_session(session)
                session = None
            if session:
                request.buyer_session = session
                request.buyer_account = session.account

        return self.get_response(request)
