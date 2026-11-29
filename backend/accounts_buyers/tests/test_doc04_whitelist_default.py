"""文档 04 M11 / R03：注册与 Google 登录默认非白名单（复测固化）。

规则（文档第三节 M11 + 术语）：
* 新注册用户、Google 验证登录**首次建号**的用户，``purchase_whitelisted`` 默认 false；
* 已有白名单用户不受影响（模型默认值仍是 True，只有新建路径显式写 False）；
* 第三方重复登录不得重置白名单状态（只更新 last_login / 绑定身份）。

代码侧早在 2026-11-26 批次 CA 已按此口径实现（``BuyerRegisterView``、
``BuyerEmailRegisterView``、``oauth._create_account`` 三处显式 False），本文件
只做回归固化，不改业务代码；若将来有人把默认值改回 True，这些用例会立刻变红。
"""

import json
import urllib.parse
from unittest import mock

from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts_buyers import oauth
from accounts_buyers.models import BuyerAccount, BuyerIdentity
from orders.order_services import OrderError, place_order

SESSION_URL = "/api/v1/auth/buyer/session"
REGISTER_EMAIL_URL = "/api/v1/auth/buyer/register/email"
LOGIN_URL = "/api/v1/auth/buyer/login"
COOKIE_NAME = "joybuy_buyer_session"

GOOGLE_ONLY = dict(
    GOOGLE_OAUTH_CLIENT_ID="google-client-id",
    GOOGLE_OAUTH_CLIENT_SECRET="google-client-secret",
    FACEBOOK_OAUTH_APP_ID="",
    FACEBOOK_OAUTH_APP_SECRET="",
    OAUTH_REDIRECT_BASE_URL="http://localhost:3000",
    STOREFRONT_BASE_URL="http://localhost:3000",
)

GOOGLE_PROFILE = {
    "sub": "google-whitelist-sub",
    "email": "Whitelist@Example.Test",
    "email_verified": True,
    "name": "Whitelist Buyer",
    "picture": "http://localhost/media/avatar.png",
}


def _fake_http_factory(profile):
    def fake_http(url, data=None, headers=None):
        if "/token" in url and "graph.facebook.com" not in url:
            return {"access_token": "access-token-1"}
        if "openidconnect.googleapis.com" in url:
            return profile
        if "graph.facebook.com" in url:
            return profile
        raise AssertionError(f"unexpected url {url}")

    return fake_http


class BuyerWhitelistDefaultTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]

    def post_json(self, url, payload, client=None):
        return (client or self.client).post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def register_email(self, email="new-buyer@example.test", password="StrongPass!234"):
        return self.post_json(REGISTER_EMAIL_URL, {"email": email, "password": password})

    def google_login(self, profile=GOOGLE_PROFILE, client=None):
        client = client or self.client
        started = client.get("/api/v1/auth/buyer/oauth/google/start?next=/account")
        self.assertEqual(started.status_code, 302)
        state = urllib.parse.parse_qs(urllib.parse.urlparse(started["Location"]).query)["state"][0]
        with mock.patch.object(oauth, "_http_json", side_effect=_fake_http_factory(profile)):
            response = client.get(
                "/api/v1/auth/buyer/oauth/google/callback?"
                + urllib.parse.urlencode({"code": "auth-code", "state": state})
            )
        self.assertEqual(response.status_code, 302)
        return response

    def test_email_registration_defaults_to_non_whitelisted(self):
        response = self.register_email()

        self.assertEqual(response.status_code, 201, response.content)
        account = BuyerAccount.objects.get(email="new-buyer@example.test")
        self.assertFalse(account.purchase_whitelisted)
        self.assertFalse(response.json()["account"]["purchase_whitelisted"])

    @override_settings(**GOOGLE_ONLY)
    def test_google_first_login_creates_non_whitelisted_account(self):
        response = self.google_login()

        self.assertIn(COOKIE_NAME, response.cookies)
        account = BuyerAccount.objects.get(email="whitelist@example.test")
        self.assertEqual(account.auth_provider, BuyerAccount.AuthProvider.GOOGLE)
        self.assertFalse(account.purchase_whitelisted)
        session = self.client.get(SESSION_URL).json()
        self.assertTrue(session["authenticated"])
        self.assertFalse(session["account"]["purchase_whitelisted"])

        # 非白名单首登账号同样在下单闸门被拦（R03「结账被拦截并提示」）。
        with self.assertRaises(OrderError) as raised:
            place_order(account=account, cart_snapshot={}, address_snapshot={})
        self.assertEqual(raised.exception.code, "NOT_WHITELISTED")

    @override_settings(**GOOGLE_ONLY)
    def test_repeated_google_login_does_not_reset_whitelist(self):
        self.google_login()
        account = BuyerAccount.objects.get(email="whitelist@example.test")
        # 模拟后台把该账号加入白名单（管理端「用户管理」的手工操作）。
        BuyerAccount.objects.filter(pk=account.pk).update(purchase_whitelisted=True)

        second = self.google_login()

        self.assertIn(COOKIE_NAME, second.cookies)
        account.refresh_from_db()
        self.assertTrue(account.purchase_whitelisted)
        self.assertEqual(BuyerAccount.objects.filter(email="whitelist@example.test").count(), 1)
        self.assertEqual(
            BuyerIdentity.objects.filter(
                provider=BuyerIdentity.Provider.GOOGLE, subject=GOOGLE_PROFILE["sub"]
            ).count(),
            1,
        )

    @override_settings(**GOOGLE_ONLY)
    def test_google_verified_email_link_keeps_existing_whitelisted_flag(self):
        existing = BuyerAccount(
            email="whitelist@example.test",
            email_verified_at=timezone.now(),
            display_name="Old Buyer",
        )
        existing.set_password("StrongPass!234")
        existing.save()
        BuyerAccount.objects.filter(pk=existing.pk).update(purchase_whitelisted=True)

        self.google_login()

        existing.refresh_from_db()
        # 合并只加身份，不动白名单与首次来源。
        self.assertTrue(existing.purchase_whitelisted)
        self.assertEqual(existing.auth_provider, BuyerAccount.AuthProvider.EMAIL)
        self.assertEqual(BuyerAccount.objects.count(), 1)

    def test_whitelisted_account_keeps_flag_after_password_relogin(self):
        account = BuyerAccount(
            email="old-buyer@example.test",
            email_verified_at=timezone.now(),
            purchase_whitelisted=True,
        )
        account.set_password("StrongPass!234")
        account.save()

        response = self.post_json(
            LOGIN_URL,
            {"identifier": "old-buyer@example.test", "password": "StrongPass!234"},
        )

        self.assertEqual(response.status_code, 200, response.content)
        account.refresh_from_db()
        self.assertTrue(account.purchase_whitelisted)
        self.assertTrue(response.json()["account"]["purchase_whitelisted"])

    def test_new_registered_account_is_blocked_at_checkout(self):
        """新注册账号（白名单 false）下单被拦，且提示明确。"""

        self.register_email()
        account = BuyerAccount.objects.get(email="new-buyer@example.test")
        self.assertFalse(account.purchase_whitelisted)

        with self.assertRaises(OrderError) as raised:
            place_order(
                account=account,
                cart_snapshot={},
                address_snapshot={},
                payment_method="CARD",
            )

        self.assertEqual(raised.exception.code, "NOT_WHITELISTED")
        self.assertIn("白名单", raised.exception.message)
