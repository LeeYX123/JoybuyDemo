"""首次设置登录密码（迭代文档05 C2-01）。

场景：Google/Facebook 注册的买家建号时写的是 unusable 密码，因此「是否已设密码」
只能看哈希本身（``BuyerAccount.has_password``），不能只看 auth_provider。
本文件覆盖：会话标志、免旧密码设置、强度规则与既有改密一致、设置后邮箱+密码可登录、
第三方登录能力保留、重复设置被拒、改密入口对未设密码账号的引导。
"""

import json

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.test import Client, TestCase

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session

SESSION_URL = "/api/v1/auth/buyer/session"
SET_URL = "/api/v1/auth/buyer/set-password"
SET_ALIAS_URL = "/api/v1/account/set-password"
CHANGE_URL = "/api/v1/account/change-password"
LOGIN_URL = "/api/v1/auth/buyer/login"


def oauth_account(email="googlebuyer2026@joybuy.test", provider="GOOGLE"):
    """三方注册账号：密码是不可用哈希（与 oauth.py 建号口径一致）。"""

    return BuyerAccount.objects.create(
        email=email,
        password=make_password(None),
        auth_provider=provider,
        status=BuyerAccount.Status.ACTIVE,
    )


class SetPasswordTestBase(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]
        self.account = oauth_account()
        token, _session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = token

    def post(self, url, payload, client=None):
        client = client or self.client
        return client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def set_password(self, payload=None, url=SET_URL):
        payload = payload or {
            "new_password": "NewPassword1!",
            "confirm_password": "NewPassword1!",
        }
        return self.post(url, payload)


class SetPasswordTests(SetPasswordTestBase):
    def test_session_exposes_has_password_false_for_oauth_account(self):
        payload = self.client.get(SESSION_URL).json()
        self.assertFalse(payload["has_password"])
        self.assertFalse(payload["account"]["has_password"])
        # auth_provider 保持不变，前端据此仍显示三方登录态
        self.assertEqual(payload["account"]["auth_provider"], "GOOGLE")

    def test_sets_password_without_old_password_and_flips_flag(self):
        response = self.set_password()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["password_set"])
        self.assertTrue(body["has_password"])
        self.assertTrue(body["account"]["has_password"])

        self.account.refresh_from_db()
        self.assertTrue(self.account.has_password)
        self.assertTrue(self.account.check_password("NewPassword1!"))
        # 第三方登录能力保留：渠道不变
        self.assertEqual(self.account.auth_provider, BuyerAccount.AuthProvider.GOOGLE)

        fresh = self.client.get(SESSION_URL).json()
        self.assertTrue(fresh["has_password"])

    def test_alias_path_works(self):
        response = self.set_password(url=SET_ALIAS_URL)
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertTrue(self.account.has_password)

    def test_can_login_with_email_and_password_after_setting(self):
        self.assertEqual(self.set_password().status_code, 200)
        client = Client(enforce_csrf_checks=True)
        csrf = client.get(SESSION_URL).json()["csrf_token"]
        response = client.post(
            LOGIN_URL,
            data=json.dumps(
                {"identifier": "googlebuyer2026@joybuy.test", "password": "NewPassword1!"}
            ),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["account"]["has_password"])

    def test_rejects_second_set_when_password_exists(self):
        self.assertEqual(self.set_password().status_code, 200)
        again = self.set_password(
            {"new_password": "AnotherOne2!", "confirm_password": "AnotherOne2!"}
        )
        self.assertEqual(again.status_code, 400)
        self.assertEqual(again.json()["error"]["code"], "PASSWORD_ALREADY_SET")

    def test_rejects_too_short(self):
        response = self.set_password({"new_password": "Ab1", "confirm_password": "Ab1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_TOO_SHORT")
        self.assertEqual(response.json()["error"]["message"], "密码至少 8 位。")

    def test_rejects_mismatch(self):
        response = self.set_password(
            {"new_password": "NewPassword1!", "confirm_password": "NewPassword2!"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_MISMATCH")

    def test_accepts_any_charset_and_strips_spaces(self):
        """C-08（迭代文档07）：不限字符集，空格视为误触被剔除。"""

        # 纯数字、纯特殊字符、含空格（剔除后 8 位）都放行。
        for password in ("12345678", "!!!!!!!!", "abc 12345", "ab c 123 45"):
            response = self.set_password(
                {"new_password": password, "confirm_password": password}
            )
            self.assertEqual(response.status_code, 200, password)
            # 空格被剔除后入库：用「去空格后的明文」能登录，用原文不能。
            self.account.refresh_from_db()
            self.assertTrue(self.account.check_password(password.replace(" ", "")))
            self.account.password = make_password(None)
            self.account.save(update_fields=["password"])

    def test_rejects_over_thirty(self):
        """C-08：上限 30（原 64）。"""

        too_long = "a" * 31
        response = self.set_password(
            {"new_password": too_long, "confirm_password": too_long}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_TOO_LONG")
        self.assertEqual(response.json()["error"]["message"], "密码不能超过 30 位。")

    def test_rejects_password_equal_to_account(self):
        response = self.set_password(
            {"new_password": "googlebuyer2026", "confirm_password": "googlebuyer2026"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_SAME_AS_ACCOUNT")
        email = self.set_password(
            {
                "new_password": "googlebuyer2026@joybuy.test",
                "confirm_password": "googlebuyer2026@joybuy.test",
            }
        )
        self.assertEqual(email.status_code, 400)
        self.assertEqual(email.json()["error"]["code"], "PASSWORD_SAME_AS_ACCOUNT")

    def test_requires_signin(self):
        anonymous = Client(enforce_csrf_checks=True)
        csrf = anonymous.get(SESSION_URL).json()["csrf_token"]
        response = anonymous.post(
            SET_URL,
            data=json.dumps(
                {"new_password": "NewPassword1!", "confirm_password": "NewPassword1!"}
            ),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "AUTH_REQUIRED")

    def test_change_password_guides_to_set_password_when_not_set(self):
        response = self.post(
            CHANGE_URL,
            {
                "old_password": "whatever",
                "new_password": "NewPassword1!",
                "confirm_password": "NewPassword1!",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_NOT_SET")


class ChangePasswordForOauthAfterSetTests(SetPasswordTestBase):
    """C2-01：三方账号设过密码后，改密走与 EMAIL 账号同一路径。"""

    def test_oauth_account_with_password_can_change_it(self):
        self.assertEqual(self.set_password().status_code, 200)
        response = self.post(
            CHANGE_URL,
            {
                "old_password": "NewPassword1!",
                "new_password": "NewPassword2!",
                "confirm_password": "NewPassword2!",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password("NewPassword2!"))
        self.assertEqual(self.account.auth_provider, BuyerAccount.AuthProvider.GOOGLE)
