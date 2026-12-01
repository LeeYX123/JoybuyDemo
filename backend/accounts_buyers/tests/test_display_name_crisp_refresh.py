"""迭代07 S-30 方案 B：买家改名接口的 Crisp 标题刷新钩子。

改名本身必须成功：Crisp 刷新在 ``transaction.on_commit`` 里执行，异常只记 warning；
同一买家短时间内（``CRISP_TITLE_REFRESH_WINDOW_SECONDS``）只真正刷新一次（防刷）。
"""

import json
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from accounts_buyers.views import CRISP_TITLE_REFRESH_WINDOW_SECONDS

PROFILE_URL = "/api/v1/account/profile"
SESSION_URL = "/api/v1/auth/buyer/session"
REFRESH_TARGET = "merchant_ops.crisp_mirror.refresh_titles_for_buyer"


class DisplayNameCrispRefreshTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]
        self.account = BuyerAccount(email="rename@joybuy.test", status=BuyerAccount.Status.ACTIVE)
        self.account.set_password("OldPassword1!")
        self.account.save()
        self.token, _session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = self.token

    def _rename(self, name: str):
        return self.client.patch(
            PROFILE_URL,
            data=json.dumps({"display_name": name}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=self.csrf_token,
        )

    def test_rename_refreshes_titles_after_commit(self):
        with mock.patch(REFRESH_TARGET) as refresh:
            with self.captureOnCommitCallbacks(execute=True):
                response = self._rename("小乔")

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.display_name, "小乔")
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[0].pk, self.account.pk)
        self.assertEqual(refresh.call_args.args[0].display_name, "小乔")

    def test_refresh_hook_failure_does_not_break_rename(self):
        with mock.patch(REFRESH_TARGET, side_effect=RuntimeError("crisp down")):
            with self.captureOnCommitCallbacks(execute=True):
                response = self._rename("新名字")

        self.assertEqual(response.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.display_name, "新名字")

    def test_repeated_renames_are_rate_limited_to_one_refresh(self):
        with mock.patch(REFRESH_TARGET) as refresh:
            with self.captureOnCommitCallbacks(execute=True):
                first = self._rename("第一次")
            with self.captureOnCommitCallbacks(execute=True):
                second = self._rename("第二次")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.account.refresh_from_db()
        self.assertEqual(self.account.display_name, "第二次")
        # 频控窗口内第二次改名不再打 Crisp。
        refresh.assert_called_once()

    def test_rollback_does_not_refresh_titles(self):
        """改名失败（400）时不注册/不执行刷新。"""

        with mock.patch(REFRESH_TARGET) as refresh:
            with self.captureOnCommitCallbacks(execute=True):
                response = self._rename("   ")

        self.assertEqual(response.status_code, 400)
        refresh.assert_not_called()

    def test_window_constant_is_positive(self):
        self.assertGreater(CRISP_TITLE_REFRESH_WINDOW_SECONDS, 0)
