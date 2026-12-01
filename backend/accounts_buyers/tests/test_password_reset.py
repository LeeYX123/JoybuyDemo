"""C-08（迭代文档07，2026-12-02）：购物端【忘记密码/重置密码】闭环。

覆盖：
* 发码：已注册邮箱下发 ``PASSWORD_RESET`` 码；**未注册邮箱同样 200 但不写库、
  不发码**（防账号枚举）；邮箱格式非法 400；
* 重置：码错 / 码过期 / 码一次性；C-08 密码口径（8–30、不限字符集、剔除全部
  空格、不得等于账号）；两次不一致；
* 成功重置后该账号**全部买家会话失效**，新密码可登录、旧密码不能登录。
"""

import json
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount, BuyerSession, VerificationCode
from accounts_buyers.services import create_buyer_session

REQUEST_URL = "/api/v1/auth/buyer/password/reset/request"
RESET_URL = "/api/v1/auth/buyer/password/reset"
LOGIN_URL = "/api/v1/auth/buyer/login"
SESSION_URL = "/api/v1/auth/buyer/session"

EMAIL = "reset-buyer@joybuy.test"
OLD_PASSWORD = "OldPass!234"


class PasswordResetTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]
        self.account = BuyerAccount(email=EMAIL, email_verified_at=timezone.now())
        self.account.set_password(OLD_PASSWORD)
        self.account.save()

    def post_json(self, url, payload, client=None):
        client = client or self.client
        return client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def request_code(self, email=EMAIL):
        response = self.post_json(REQUEST_URL, {"email": email})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class PasswordResetRequestTests(PasswordResetTestBase):
    def test_sends_code_for_existing_account(self):
        payload = self.request_code()
        self.assertIn("test_code", payload)
        record = VerificationCode.objects.get(target=EMAIL)
        self.assertEqual(record.purpose, VerificationCode.Purpose.PASSWORD_RESET)
        self.assertIsNone(record.consumed_at)
        self.assertGreater(record.expires_at, timezone.now())

    def test_normalises_email_before_lookup(self):
        payload = self.request_code(email="  RESET-buyer@Joybuy.test ")
        self.assertIn("test_code", payload)
        self.assertEqual(VerificationCode.objects.get().target, EMAIL)

    def test_unknown_email_is_indistinguishable_and_sends_nothing(self):
        response = self.post_json(REQUEST_URL, {"email": "nobody@joybuy.test"})
        self.assertEqual(response.status_code, 200)
        # 响应体与「存在」分支保持一致（不暴露 test_code / expires_at）。
        self.assertEqual(response.json(), {"status": "accepted"})
        self.assertFalse(VerificationCode.objects.exists())

    def test_rejects_malformed_email(self):
        response = self.post_json(REQUEST_URL, {"email": "not-an-email"})
        self.assertEqual(response.status_code, 400)


class PasswordResetConfirmTests(PasswordResetTestBase):
    def test_reset_with_valid_code_revokes_sessions_and_rotates_password(self):
        code = self.request_code()["test_code"]
        # 先给账号造两条有效会话（模拟"多设备登录"）。
        for _ in range(2):
            create_buyer_session(account=self.account, ip_address="127.0.0.1", user_agent="test")
        self.assertEqual(
            BuyerSession.objects.filter(account=self.account, revoked_at__isnull=True).count(), 2
        )

        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "BrandNew!234",
                "confirm_password": "BrandNew!234",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["status"], "password_reset")
        self.assertEqual(response.json()["revoked_sessions"], 2)

        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password("BrandNew!234"))
        self.assertFalse(self.account.check_password(OLD_PASSWORD))
        # 全部会话失效（含重置前签发的两条）。
        self.assertFalse(
            BuyerSession.objects.filter(account=self.account, revoked_at__isnull=True).exists()
        )
        # 码一次性：消费后置 consumed_at。
        record = VerificationCode.objects.get()
        self.assertIsNotNone(record.consumed_at)

        # 新密码可登录，旧密码不行。
        login_client = Client(enforce_csrf_checks=True)
        csrf = login_client.get(SESSION_URL).json()["csrf_token"]
        new_login = login_client.post(
            LOGIN_URL,
            data=json.dumps({"identifier": EMAIL, "password": "BrandNew!234"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(new_login.status_code, 200, new_login.content)
        old_login = login_client.post(
            LOGIN_URL,
            data=json.dumps({"identifier": EMAIL, "password": OLD_PASSWORD}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(old_login.status_code, 401)

    def test_code_is_single_use(self):
        code = self.request_code()["test_code"]
        body = {
            "email": EMAIL,
            "code": code,
            "new_password": "BrandNew!234",
            "confirm_password": "BrandNew!234",
        }
        self.assertEqual(self.post_json(RESET_URL, body).status_code, 200)
        second = self.post_json(
            RESET_URL,
            {**body, "new_password": "Another!234", "confirm_password": "Another!234"},
        )
        self.assertEqual(second.status_code, 400)
        self.assertEqual(second.json()["error"]["code"], "VERIFICATION_CODE_INVALID")

    def test_wrong_code_is_rejected_without_touching_password(self):
        self.request_code()
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": "000000",
                "new_password": "BrandNew!234",
                "confirm_password": "BrandNew!234",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VERIFICATION_CODE_INVALID")
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password(OLD_PASSWORD))

    def test_expired_code_is_rejected(self):
        code = self.request_code()["test_code"]
        VerificationCode.objects.filter(target=EMAIL).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "BrandNew!234",
                "confirm_password": "BrandNew!234",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VERIFICATION_CODE_EXPIRED")

    def test_unknown_email_looks_like_bad_code(self):
        response = self.post_json(
            RESET_URL,
            {
                "email": "nobody@joybuy.test",
                "code": "123456",
                "new_password": "BrandNew!234",
                "confirm_password": "BrandNew!234",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "VERIFICATION_CODE_INVALID")

    def test_password_policy_length_bounds(self):
        code = self.request_code()["test_code"]
        too_short = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "Ab1!xyz",
                "confirm_password": "Ab1!xyz",
            },
        )
        self.assertEqual(too_short.status_code, 400)
        self.assertEqual(too_short.json()["error"]["code"], "PASSWORD_TOO_SHORT")

        too_long = "a" * 31
        response = self.post_json(
            RESET_URL,
            {"email": EMAIL, "code": code, "new_password": too_long, "confirm_password": too_long},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_TOO_LONG")
        # 密码不合规不消耗验证码。
        self.assertIsNone(VerificationCode.objects.get().consumed_at)

    def test_password_charset_is_unrestricted(self):
        code = self.request_code()["test_code"]
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "!!!!!!!!",
                "confirm_password": "!!!!!!!!",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password("!!!!!!!!"))

    def test_spaces_are_stripped_before_length_check(self):
        code = self.request_code()["test_code"]
        # "abc 12345" → 剔除空格后 8 位，应通过；入库的是 "abc12345"。
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "abc 12345",
                "confirm_password": "abc 12345",
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertTrue(self.account.check_password("abc12345"))

    def test_mismatch_is_rejected(self):
        code = self.request_code()["test_code"]
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": "BrandNew!234",
                "confirm_password": "BrandNew!235",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_MISMATCH")

    def test_password_equal_to_account_is_rejected(self):
        code = self.request_code()["test_code"]
        response = self.post_json(
            RESET_URL,
            {
                "email": EMAIL,
                "code": code,
                "new_password": EMAIL,
                "confirm_password": EMAIL,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PASSWORD_SAME_AS_ACCOUNT")
