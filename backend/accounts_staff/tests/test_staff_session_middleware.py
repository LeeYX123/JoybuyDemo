"""三端会话彻底隔离（2026-11-29）。

背景：开店审核（approve）创建的 StaffAccount 没有任何平台角色，只绑定
MerchantMembership；商城「切换商家端」会写 STAFF cookie 指向它。历史上
``StaffSessionMiddleware`` 在管理端 API 上也回退接受该 cookie，导致
admin-web 的 canView(module) 全 false → 落到「暂无可用模块」。

用户要求：管理端 / 商家端 / 购物端会话完全隔离，cookie 互不交往。
本文件锁定修复后的矩阵：
1. 商家 cookie 单独存在 → 管理端未登录，商家端正常；
2. 管理 cookie 单独存在 → 管理端正常，商家端未登录；
3. 两者同时存在 → 各看各的，互不干扰；
4. 平台角色账号也不能用 STAFF cookie 进管理端（无回退）；
5. 两端登出只清自己的 cookie / 只撤销自己的会话。
"""

from django.conf import settings
from django.test import RequestFactory, TestCase

from accounts_staff.middleware import StaffSessionMiddleware
from accounts_staff.models import PlatformRole, StaffAccount, StaffRoleAssignment, StaffSession
from accounts_staff.services import create_staff_session
from merchants.models import Merchant, MerchantMembership, MerchantRole

ADMIN_SESSION_URL = "/api/v1/admin/auth/session"
ADMIN_ME_URL = "/api/v1/admin/rbac/me"
ADMIN_LOGOUT_URL = "/api/v1/admin/auth/logout"
MERCHANT_SESSION_URL = "/api/v1/merchant/session"
MERCHANT_LOGOUT_URL = "/api/v1/merchant/logout"
MERCHANT_SHOPS_URL = "/api/v1/merchant/shops"


class ThreeEndSessionIsolationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.merchant = Merchant.objects.create(slug="demo-shop", display_name="Demo Shop")
        cls.admin = StaffAccount.objects.create(
            email="admin@joybuy.test", display_name="Platform Admin", status="ACTIVE"
        )
        cls.admin.set_password("StrongPass!234")
        cls.admin.save()
        StaffRoleAssignment.objects.create(
            staff=cls.admin, role=PlatformRole.objects.get(code="platform_admin")
        )

    def _staff(self, email, role_codes=()):
        staff = StaffAccount(email=email, display_name=email)
        staff.set_password("StrongPass!234")
        staff.save()
        for code in role_codes:
            StaffRoleAssignment.objects.create(
                staff=staff, role=PlatformRole.objects.get(code=code)
            )
        return staff

    def _merchant_only_staff(self, email="123456789@joybuy.com"):
        """与开店审核 approve 创建出来的账号一致：零平台角色 + 商家 membership。"""
        staff = self._staff(email)
        MerchantMembership.objects.create(
            merchant=self.merchant,
            staff=staff,
            role=MerchantRole.objects.get(code="merchant_owner"),
            status=MerchantMembership.Status.ACTIVE,
        )
        return staff

    def _cookie(self, staff):
        token, session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        return token, session

    def _set_admin_cookie(self, staff=None):
        token, _session = self._cookie(staff or self.admin)
        self.client.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME] = token
        return token

    def _set_merchant_cookie(self, staff):
        token, session = self._cookie(staff)
        self.client.cookies[settings.STAFF_SESSION_COOKIE_NAME] = token
        return token, session

    # ------------------------------------------------------------------
    # 1. 商家 cookie 单独存在
    # ------------------------------------------------------------------
    def test_merchant_cookie_alone_is_unauthenticated_on_admin_api(self):
        staff = self._merchant_only_staff()
        self._set_merchant_cookie(staff)

        payload = self.client.get(ADMIN_SESSION_URL).json()

        self.assertFalse(payload["authenticated"])
        self.assertIsNone(payload["staff"])

    def test_merchant_cookie_alone_still_authenticates_merchant_api(self):
        staff = self._merchant_only_staff()
        self._set_merchant_cookie(staff)

        payload = self.client.get(MERCHANT_SESSION_URL).json()
        shops = self.client.get(MERCHANT_SHOPS_URL)

        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["staff"]["email"], staff.email)
        self.assertEqual(shops.status_code, 200)
        self.assertEqual([item["name"] for item in shops.json()["items"]], ["Demo Shop"])

    # ------------------------------------------------------------------
    # 2. 管理 cookie 单独存在
    # ------------------------------------------------------------------
    def test_admin_cookie_alone_authenticates_admin_api_with_permissions(self):
        self._set_admin_cookie()

        payload = self.client.get(ADMIN_SESSION_URL).json()

        self.assertTrue(payload["authenticated"])
        self.assertEqual(payload["staff"]["email"], self.admin.email)
        permissions = payload["staff"]["permissions"]
        self.assertIn("catalog.products.manage", permissions)
        self.assertIn("merchants.manage", permissions)
        # 平台超管应有 50 个权限码（dev 实测基线；seed 迁移变更时同步调整）。
        self.assertGreaterEqual(len(permissions), 50)

    def test_admin_cookie_alone_is_unauthenticated_on_merchant_api(self):
        self._set_admin_cookie()

        session = self.client.get(MERCHANT_SESSION_URL).json()
        shops = self.client.get(MERCHANT_SHOPS_URL)

        self.assertFalse(session["authenticated"])
        self.assertIsNone(session["staff"])
        self.assertEqual(shops.status_code, 401)
        self.assertEqual(shops.json()["error"]["code"], "MERCHANT_AUTH_REQUIRED")

    # ------------------------------------------------------------------
    # 3. 两者同时存在：各看各的
    # ------------------------------------------------------------------
    def test_both_cookies_are_isolated_per_path(self):
        merchant_staff = self._merchant_only_staff()
        self._set_admin_cookie()
        self._set_merchant_cookie(merchant_staff)

        admin_payload = self.client.get(ADMIN_SESSION_URL).json()
        merchant_payload = self.client.get(MERCHANT_SESSION_URL).json()
        shops = self.client.get(MERCHANT_SHOPS_URL)

        self.assertEqual(admin_payload["staff"]["email"], self.admin.email)
        self.assertEqual(merchant_payload["staff"]["email"], merchant_staff.email)
        self.assertEqual([item["name"] for item in shops.json()["items"]], ["Demo Shop"])

    # ------------------------------------------------------------------
    # 4. 无回退：平台账号用 STAFF cookie 也进不了管理端
    # ------------------------------------------------------------------
    def test_platform_role_staff_cookie_is_not_accepted_on_admin_api(self):
        staff = self._staff("ops@joybuy.test", role_codes=["platform_auditor"])
        self._set_merchant_cookie(staff)

        payload = self.client.get(ADMIN_SESSION_URL).json()
        me = self.client.get(ADMIN_ME_URL)

        self.assertFalse(payload["authenticated"])
        self.assertEqual(me.status_code, 401)
        self.assertEqual(me.json()["error"]["code"], "STAFF_AUTH_REQUIRED")

    # ------------------------------------------------------------------
    # 5. 登出只清自己
    # ------------------------------------------------------------------
    def _csrf_token(self, url):
        return self.client.get(url).json()["csrf_token"]

    def test_merchant_logout_only_revokes_staff_session_and_cookie(self):
        merchant_staff = self._merchant_only_staff()
        admin_token = self._set_admin_cookie()
        staff_token, staff_session = self._set_merchant_cookie(merchant_staff)
        csrf_token = self._csrf_token(MERCHANT_SESSION_URL)

        response = self.client.post(
            MERCHANT_LOGOUT_URL, data="", content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(response.status_code, 204)
        staff_session.refresh_from_db()
        self.assertIsNotNone(staff_session.revoked_at)
        self.assertEqual(response.cookies[settings.STAFF_SESSION_COOKIE_NAME]["max-age"], 0)
        self.assertNotIn(settings.STAFF_ADMIN_SESSION_COOKIE_NAME, response.cookies)
        # 管理端会话未受影响：ADMIN cookie 仍可用。
        self.client.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME] = admin_token
        self.assertTrue(self.client.get(ADMIN_SESSION_URL).json()["authenticated"])
        self.assertTrue(StaffSession.objects.filter(staff=self.admin, revoked_at__isnull=True).exists())

    def test_admin_logout_only_revokes_admin_session_and_cookie(self):
        merchant_staff = self._merchant_only_staff()
        admin_token, admin_session = self._cookie(self.admin)
        self.client.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME] = admin_token
        staff_token, _staff_session = self._set_merchant_cookie(merchant_staff)
        csrf_token = self._csrf_token(ADMIN_SESSION_URL)

        response = self.client.post(
            ADMIN_LOGOUT_URL, data="", content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(response.status_code, 204)
        admin_session.refresh_from_db()
        self.assertIsNotNone(admin_session.revoked_at)
        self.assertEqual(response.cookies[settings.STAFF_ADMIN_SESSION_COOKIE_NAME]["max-age"], 0)
        self.assertNotIn(settings.STAFF_SESSION_COOKIE_NAME, response.cookies)
        # 商家端会话未受影响。
        self.client.cookies[settings.STAFF_SESSION_COOKIE_NAME] = staff_token
        merchant_payload = self.client.get(MERCHANT_SESSION_URL).json()
        self.assertTrue(merchant_payload["authenticated"])
        self.assertEqual(merchant_payload["staff"]["email"], merchant_staff.email)

    # ------------------------------------------------------------------
    # 6. 无 cookie
    # ------------------------------------------------------------------
    def test_no_cookie_is_unauthenticated_on_both_ends(self):
        self.assertFalse(self.client.get(ADMIN_SESSION_URL).json()["authenticated"])
        self.assertFalse(self.client.get(MERCHANT_SESSION_URL).json()["authenticated"])

    # ------------------------------------------------------------------
    # 7. 非员工端点不解析任何员工 cookie
    # ------------------------------------------------------------------
    def test_staff_cookie_is_ignored_on_non_staff_paths(self):
        staff = self._merchant_only_staff()
        token, _session = self._cookie(staff)
        middleware = StaffSessionMiddleware(lambda request: None)

        for path in ("/api/v1/orders", "/api/v1/search", "/api/v1/account/support-chat/thread"):
            request = RequestFactory().get(path)
            request.COOKIES[settings.STAFF_ADMIN_SESSION_COOKIE_NAME] = token
            request.COOKIES[settings.STAFF_SESSION_COOKIE_NAME] = token
            middleware(request)
            self.assertIsNone(request.staff_account, path)
            self.assertIsNone(request.staff_session, path)
