"""C01 退出登录双端同步：同域 `logout_at` 时间戳。

购物端退出 → 商家端下一次初始化失效；商家端退出 → 购物端失效；
两端退出后再进入都不得复活（会话已撤销 + 时间戳兜底）。
"""

from datetime import timedelta

from django.conf import settings
from django.test import Client, TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session

MERCHANT_SESSION_URL = "/api/v1/merchant/session"
MERCHANT_LOGOUT_URL = "/api/v1/merchant/logout"
BUYER_SESSION_URL = "/api/v1/auth/buyer/session"
BUYER_LOGOUT_URL = "/api/v1/auth/buyer/logout"
ADMIN_SESSION_URL = "/api/v1/admin/auth/session"


def _ms(delta_seconds=0):
    return str(int((timezone.now() + timedelta(seconds=delta_seconds)).timestamp() * 1000))


class CrossEndLogoutTests(TestCase):
    def setUp(self):
        self.staff = StaffAccount(
            email="owner@joybuy.test", display_name="Owner", status=StaffAccount.Status.ACTIVE
        )
        self.staff.set_password("StrongPass!234")
        self.staff.save()
        self.staff_token, self.staff_session = create_staff_session(
            staff=self.staff, ip_address=None, user_agent="test", totp_verified=True
        )

        self.buyer = BuyerAccount(email="owner@joybuy.test", status=BuyerAccount.Status.ACTIVE)
        self.buyer.set_password("StrongPass!234")
        self.buyer.save()
        self.buyer_token, self.buyer_session = create_buyer_session(
            account=self.buyer, ip_address="127.0.0.1", user_agent="test"
        )

        self.merchant = Client(enforce_csrf_checks=True)
        self.merchant.cookies[settings.STAFF_SESSION_COOKIE_NAME] = self.staff_token

    def _merchant_logout(self):
        csrf_token = self.merchant.get(MERCHANT_SESSION_URL).json()["csrf_token"]
        return self.merchant.post(
            MERCHANT_LOGOUT_URL,
            data="{}",
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )

    def _buyer_client(self, logout_at=""):
        client = Client()
        client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = self.buyer_token
        if logout_at:
            client.cookies["logout_at"] = logout_at
        return client

    def test_merchant_logout_writes_logout_at_and_kills_merchant_session(self):
        response = self._merchant_logout()

        self.assertEqual(response.status_code, 204)
        self.assertIn("logout_at", response.cookies)
        cookie = response.cookies["logout_at"]
        self.assertTrue(cookie.value.isdigit())
        # 前端初始化要读 → 不能是 httpOnly。
        self.assertFalse(cookie["httponly"])
        self.staff_session.refresh_from_db()
        self.assertIsNotNone(self.staff_session.revoked_at)
        # 回到商家端仍是未登录（不得复活）。
        self.assertFalse(self.merchant.get(MERCHANT_SESSION_URL).json()["authenticated"])

    def test_merchant_logout_invalidates_buyer_session_created_before(self):
        response = self._merchant_logout()
        logout_at = response.cookies["logout_at"].value

        buyer_client = self._buyer_client(logout_at)
        payload = buyer_client.get(BUYER_SESSION_URL).json()

        self.assertFalse(payload["authenticated"])
        self.assertIsNone(payload["account"])
        self.buyer_session.refresh_from_db()
        self.assertIsNotNone(self.buyer_session.revoked_at)

    def test_buyer_logout_invalidates_merchant_staff_session_created_before(self):
        buyer_client = self._buyer_client()
        csrf_token = buyer_client.get(BUYER_SESSION_URL).json()["csrf_token"]
        response = buyer_client.post(
            BUYER_LOGOUT_URL,
            data="{}",
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )
        self.assertEqual(response.status_code, 204)
        logout_at = response.cookies["logout_at"].value
        self.assertTrue(logout_at.isdigit())

        merchant = Client()
        merchant.cookies[settings.STAFF_SESSION_COOKIE_NAME] = self.staff_token
        merchant.cookies["logout_at"] = logout_at
        self.assertFalse(merchant.get(MERCHANT_SESSION_URL).json()["authenticated"])
        self.staff_session.refresh_from_db()
        self.assertIsNotNone(self.staff_session.revoked_at)

    def test_session_created_after_logout_stays_logged_in(self):
        # 上一次退出发生在 5 秒前；之后新建的会话必须仍然有效（重新登录）。
        logout_at = _ms(-5)

        buyer_client = self._buyer_client(logout_at)
        payload = buyer_client.get(BUYER_SESSION_URL).json()

        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["account"]["id"], str(self.buyer.public_id))
        self.assertGreater(payload["session_started_at"], int(logout_at))

    def test_admin_session_is_not_affected_by_logout_at(self):
        admin_token, _admin_session = create_staff_session(
            staff=self.staff, ip_address=None, user_agent="admin", totp_verified=True
        )
        admin = Client()
        admin.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME] = admin_token
        admin.cookies["logout_at"] = _ms()

        self.assertTrue(admin.get(ADMIN_SESSION_URL).json()["authenticated"])
