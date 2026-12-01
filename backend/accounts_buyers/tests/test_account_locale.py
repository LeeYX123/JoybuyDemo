"""C-02（迭代文档07，2026-12-02）：语言偏好落库。

覆盖：
* 账号字段默认空串（从未选择）；
* 已登录 POST /api/v1/account/locale 写入并回显，白名单外的码 400；
* 登录成功后返回的账号载荷带 last_locale（前端据此覆盖本地语言）；
* 未登录调用返回 200 但不写库（游客语言只存 cookie）。
"""

import json

from django.conf import settings
from django.test import Client, TestCase

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session

SESSION_URL = "/api/v1/auth/buyer/session"
LOCALE_URL = "/api/v1/account/locale"
LOGIN_URL = "/api/v1/auth/buyer/login"


class BuyerLocalePreferenceTests(TestCase):
    def setUp(self):
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]

    def _login(self, account):
        token, _session = create_buyer_session(
            account=account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = token

    def _post(self, payload, client=None):
        client = client or self.client
        return client.post(
            LOCALE_URL,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def test_field_defaults_to_empty(self):
        account = BuyerAccount.objects.create(email="locale-default@joybuy.test", password="x")
        self.assertEqual(account.last_locale, "")

    def test_authenticated_switch_persists_and_is_echoed(self):
        account = BuyerAccount.objects.create(email="locale-fr@joybuy.test", password="x")
        self._login(account)
        response = self._post({"locale": "fr"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["last_locale"], "fr")
        account.refresh_from_db()
        self.assertEqual(account.last_locale, "fr")
        # 会话接口（登录后前端刷新用）也要带出来。
        self.assertEqual(self.client.get(SESSION_URL).json()["account"]["last_locale"], "fr")

    def test_login_payload_includes_last_locale(self):
        account = BuyerAccount.objects.create(email="locale-de@joybuy.test", password="x")
        account.set_password("Password123!")
        account.last_locale = "de"
        account.save(update_fields=["password", "last_locale"])
        client = Client(enforce_csrf_checks=True)
        csrf = client.get(SESSION_URL).json()["csrf_token"]
        response = client.post(
            LOGIN_URL,
            data=json.dumps({"identifier": "locale-de@joybuy.test", "password": "Password123!"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["account"]["last_locale"], "de")

    def test_rejects_unsupported_locale(self):
        account = BuyerAccount.objects.create(email="locale-xx@joybuy.test", password="x")
        self._login(account)
        response = self._post({"locale": "xx-YY"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "LOCALE_INVALID")
        account.refresh_from_db()
        self.assertEqual(account.last_locale, "")

    def test_anonymous_is_ok_but_not_stored(self):
        anonymous = Client(enforce_csrf_checks=True)
        csrf = anonymous.get(SESSION_URL).json()["csrf_token"]
        response = anonymous.post(
            LOCALE_URL,
            data=json.dumps({"locale": "zh"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["authenticated"])
        self.assertEqual(response.json()["last_locale"], "zh")
