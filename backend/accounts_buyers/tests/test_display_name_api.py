"""PATCH /api/v1/account/profile：账户页【编辑名称】（迭代文档04 C05）。

只允许改 display_name：空/超长被拦截，email/password 等字段出现即 400；
改名后 session 接口立刻下发新名称（顶部问候 / 账户页同步）。
"""

import json

from django.conf import settings
from django.test import Client, TestCase

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session

PROFILE_URL = "/api/v1/account/profile"
SESSION_URL = "/api/v1/auth/buyer/session"


class BuyerDisplayNameApiTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]
        self.account = BuyerAccount(email="rename@joybuy.test", status=BuyerAccount.Status.ACTIVE)
        self.account.set_password("OldPassword1!")
        self.account.save()
        self.token, _session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = self.token

    def patch_json(self, payload, *, csrf=True):
        headers = {"HTTP_X_CSRFTOKEN": self.csrf_token} if csrf else {}
        return self.client.patch(
            PROFILE_URL,
            data=json.dumps(payload),
            content_type="application/json",
            **headers,
        )

    def test_renames_after_trim_and_session_reflects_it(self):
        response = self.patch_json({"display_name": "  小乔  "})

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.display_name, "小乔")
        session = self.client.get(SESSION_URL).json()
        self.assertTrue(session["authenticated"])
        self.assertEqual(session["account"]["display_name"], "小乔")

    def test_rejects_empty_name(self):
        response = self.patch_json({"display_name": "   "})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "DISPLAY_NAME_REQUIRED")
        self.account.refresh_from_db()
        self.assertEqual(self.account.display_name, "")

    def test_rejects_name_longer_than_30_characters(self):
        response = self.patch_json({"display_name": "x" * 31})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "DISPLAY_NAME_TOO_LONG")

    def test_rejects_email_and_password_fields(self):
        for payload in (
            {"display_name": "New Name", "email": "other@joybuy.test"},
            {"display_name": "New Name", "password": "Hacked123!"},
        ):
            response = self.patch_json(payload)
            self.assertEqual(response.status_code, 400, payload)
            self.assertEqual(response.json()["error"]["code"], "DISPLAY_NAME_FIELD_NOT_ALLOWED")

        self.account.refresh_from_db()
        self.assertEqual(self.account.email, "rename@joybuy.test")
        self.assertTrue(self.account.check_password("OldPassword1!"))

    def test_requires_csrf_token(self):
        response = self.patch_json({"display_name": "New Name"}, csrf=False)

        self.assertEqual(response.status_code, 403)

    def test_requires_login(self):
        anonymous = Client(enforce_csrf_checks=True)
        csrf_token = anonymous.get(SESSION_URL).json()["csrf_token"]
        response = anonymous.patch(
            PROFILE_URL,
            data=json.dumps({"display_name": "New Name"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_token,
        )

        self.assertEqual(response.status_code, 401)
