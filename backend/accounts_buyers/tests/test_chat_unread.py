"""购物端聊天未读聚合（``GET /api/v1/account/chat/unread``）测试。

覆盖（2026-12-01 修复：右下角【客服】/【联系商家】没有未读红标）：

1. 买家登录态：客服 1 条未读 + 两个商家会话共 2 条未读 → 精确 1 / 2，线程 id 齐全；
2. 游客（``X-Guest-Id``）：只拿到自己客服线程的未读，商家侧恒 0（游客不能发起商家会话）；
3. 无会话 → 全 0 + 两个 id 为 ``null``；完全没有身份（匿名无 header）→ 200 全 0（不 401）；
4. **只读**：连续调两次，``buyer_unread`` / ``support_unread`` / ``last_message_at`` /
   ``updated_at`` / 消息 ``read_at`` 全都不变（红标接口绝不能顺手清零）。
"""

import json

from django.test import TestCase

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from merchant_ops.models import (
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatMessage,
    SupportChatThread,
)
from merchants.models import Merchant

UNREAD_URL = "/api/v1/account/chat/unread"
BUYER_PASSWORD = "Buyer#2026pass"


class ChatUnreadTestBase(TestCase):
    def setUp(self):
        self.client.cookies.clear()
        self.buyer = self._make_buyer("unread-buyer@joybuy.test")
        self.other_buyer = self._make_buyer("unread-other@joybuy.test")

    def _make_buyer(self, email):
        buyer = BuyerAccount(email=email, password="x", display_name="")
        buyer.set_password(BUYER_PASSWORD)
        buyer.save()
        return buyer

    def _login(self, buyer=None):
        token, _session = create_buyer_session(
            account=buyer or self.buyer, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies["joybuy_buyer_session"] = token

    def _merchant(self, slug):
        return Merchant.objects.create(
            slug=slug,
            display_name=f"{slug} 店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code=f"UNRD-{slug}".upper(),
        )

    def _support_thread(self, *, buyer=None, guest_id=""):
        thread = SupportChatThread.objects.create(buyer=buyer, guest_id=guest_id)
        return thread

    def _support_message(self, thread, kind, body="hi"):
        message = SupportChatMessage.objects.create(thread=thread, sender_kind=kind, body=body)
        SupportChatThread.objects.filter(pk=thread.pk).update(last_message_at=message.created_at)
        return message

    def _merchant_thread(self, buyer, slug, *, buyer_unread):
        thread = MerchantChatThread.objects.create(
            buyer=buyer, merchant=self._merchant(slug), buyer_unread=buyer_unread
        )
        MerchantChatMessage.objects.create(
            thread=thread, sender_kind=MerchantChatMessage.SenderKind.MERCHANT, body="在的"
        )
        return thread

    def get_unread(self, **headers):
        return self.client.get(UNREAD_URL, **headers)


class BuyerChatUnreadTests(ChatUnreadTestBase):
    def test_counts_support_and_all_merchant_threads(self):
        thread = self._support_thread(buyer=self.buyer)
        # 客服回 1 条未读（买家侧未读数 = 1）
        SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=1)
        first = self._merchant_thread(self.buyer, "unread-shop-a", buyer_unread=1)
        second = self._merchant_thread(self.buyer, "unread-shop-b", buyer_unread=1)

        self._login()
        response = self.get_unread()

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["support_unread"], 1)
        # Sum 聚合：两个会话各 1 → 2（不是最后一条，也不是 1）
        self.assertEqual(body["merchant_unread"], 2)
        self.assertEqual(body["support_thread_id"], str(thread.public_id))
        self.assertIn(body["merchant_thread_id"], {str(first.public_id), str(second.public_id)})

    def test_other_buyers_threads_are_not_counted(self):
        other_thread = self._support_thread(buyer=self.other_buyer)
        SupportChatThread.objects.filter(pk=other_thread.pk).update(buyer_unread=5)
        self._merchant_thread(self.other_buyer, "unread-shop-other", buyer_unread=3)

        self._login()
        body = self.get_unread().json()

        self.assertEqual(body["support_unread"], 0)
        self.assertEqual(body["merchant_unread"], 0)
        self.assertIsNone(body["support_thread_id"])
        self.assertIsNone(body["merchant_thread_id"])

    def test_zero_when_no_threads_and_ids_are_null(self):
        self._login()
        response = self.get_unread()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "support_unread": 0,
                "merchant_unread": 0,
                # 2026-12-03：按商家维度的未读（无会话 → 空对象，不是 null）。
                "merchant_unreads": {},
                "support_thread_id": None,
                "merchant_thread_id": None,
            },
        )

    def test_anonymous_without_identity_gets_zeros_not_401(self):
        response = self.client.get(UNREAD_URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["support_unread"], 0)
        self.assertEqual(response.json()["merchant_unread"], 0)

    def test_read_only_twice_does_not_clear_unread(self):
        thread = self._support_thread(buyer=self.buyer)
        message = self._support_message(thread, SupportChatMessage.SenderKind.SUPPORT)
        SupportChatThread.objects.filter(pk=thread.pk).update(
            buyer_unread=1, support_unread=0, last_message_at=message.created_at
        )
        merchant_thread = self._merchant_thread(self.buyer, "unread-shop-read", buyer_unread=2)
        merchant_message = merchant_thread.messages.first()

        self._login()
        before_support = SupportChatThread.objects.get(pk=thread.pk)
        before_merchant = MerchantChatThread.objects.get(pk=merchant_thread.pk)

        first = self.get_unread().json()
        second = self.get_unread().json()

        self.assertEqual(first, second)
        self.assertEqual(first["support_unread"], 1)
        self.assertEqual(first["merchant_unread"], 2)

        after_support = SupportChatThread.objects.get(pk=thread.pk)
        after_merchant = MerchantChatThread.objects.get(pk=merchant_thread.pk)
        self.assertEqual(after_support.buyer_unread, before_support.buyer_unread)
        self.assertEqual(after_support.support_unread, before_support.support_unread)
        self.assertEqual(after_support.last_message_at, before_support.last_message_at)
        self.assertEqual(after_support.updated_at, before_support.updated_at)
        self.assertEqual(after_merchant.buyer_unread, before_merchant.buyer_unread)
        self.assertEqual(after_merchant.updated_at, before_merchant.updated_at)

        # 消息的 read_at 也不能被这次「看一眼」改掉（那是 GET /messages 的语义）。
        support_message = SupportChatMessage.objects.get(pk=message.pk)
        self.assertIsNone(support_message.read_at)
        self.assertIsNone(MerchantChatMessage.objects.get(pk=merchant_message.pk).read_at)


class GuestChatUnreadTests(ChatUnreadTestBase):
    def test_guest_sees_own_support_thread_only(self):
        guest_thread = self._support_thread(guest_id="guest-unread-1")
        SupportChatThread.objects.filter(pk=guest_thread.pk).update(buyer_unread=3)
        # 别的游客 + 登录买家的线程都不该算进来
        other_guest = self._support_thread(guest_id="guest-unread-2")
        SupportChatThread.objects.filter(pk=other_guest.pk).update(buyer_unread=4)
        buyer_thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=buyer_thread.pk).update(buyer_unread=9)

        response = self.get_unread(HTTP_X_GUEST_ID="guest-unread-1")

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["support_unread"], 3)
        self.assertEqual(body["support_thread_id"], str(guest_thread.public_id))
        # 游客不能发起商家会话 → 恒 0
        self.assertEqual(body["merchant_unread"], 0)
        self.assertIsNone(body["merchant_thread_id"])

    def test_guest_without_thread_gets_zero(self):
        body = self.get_unread(HTTP_X_GUEST_ID="guest-nobody").json()
        self.assertEqual(body["support_unread"], 0)
        self.assertIsNone(body["support_thread_id"])

    def test_logged_in_buyer_with_guest_header_counts_both_threads(self):
        """fix6（2026-12-01 问题 3）口径修正：登录买家带 X-Guest-Id 时两边都查。

        前端轮询永远带 X-Guest-Id（guestId 持久化），旧口径「登录就忽略 guest 头」
        导致游客期建的会话（buyer=null）在登录后未读恒 0——红标丢失。新口径取
        ``buyer=当前买家 OR guest_id=请求头`` 的并集，两侧 buyer_unread 相加。
        """
        self._login()
        buyer_thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=buyer_thread.pk).update(buyer_unread=2)
        guest_thread = self._support_thread(guest_id="guest-from-before-login")
        SupportChatThread.objects.filter(pk=guest_thread.pk).update(buyer_unread=5)

        body = self.get_unread(HTTP_X_GUEST_ID="guest-from-before-login").json()

        self.assertEqual(body["support_unread"], 7)
        # thread_id 取最近活跃的一条（两条都有 last_message_at 时按最近排）。
        self.assertIn(
            body["support_thread_id"],
            {str(buyer_thread.public_id), str(guest_thread.public_id)},
        )

    def test_logged_in_buyer_without_guest_header_still_sees_buyer_thread(self):
        self._login()
        buyer_thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=buyer_thread.pk).update(buyer_unread=2)
        guest_thread = self._support_thread(guest_id="guest-not-in-request")
        SupportChatThread.objects.filter(pk=guest_thread.pk).update(buyer_unread=5)

        body = self.get_unread().json()

        self.assertEqual(body["support_unread"], 2)
        self.assertEqual(body["support_thread_id"], str(buyer_thread.public_id))

    def test_guest_thread_still_visible_after_same_guest_logs_in(self):
        """验收场景：游客建线程 → 未读 1；同一游客登录后（带同一 guest 头）轮询
        → 仍能看到 1（游客会话不并入账号，但未读不能因此消失）。"""
        guest_thread = self._support_thread(guest_id="guest-continue-1")
        SupportChatThread.objects.filter(pk=guest_thread.pk).update(buyer_unread=1)

        guest_body = self.get_unread(HTTP_X_GUEST_ID="guest-continue-1").json()
        self.assertEqual(guest_body["support_unread"], 1)

        self._login()
        logged_in_body = self.get_unread(HTTP_X_GUEST_ID="guest-continue-1").json()
        self.assertEqual(logged_in_body["support_unread"], 1)
        self.assertEqual(logged_in_body["support_thread_id"], str(guest_thread.public_id))


class ChatUnreadCsrfTests(ChatUnreadTestBase):
    """游客 GET 不能被 CSRF 拦住（前端轮询不能带 csrftoken）。"""

    def test_get_with_csrf_enforced_client_works(self):
        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        response = client.get(UNREAD_URL, HTTP_X_GUEST_ID="guest-csrf")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(json.loads(response.content)["support_unread"], 0)

class MerchantDimensionUnreadTests(ChatUnreadTestBase):
    """2026-12-03：未读必须按**商家维度**返回。

    背景（用户报障）：在商家 A 店里收到 A 的回复 → 【联系商家】亮角标；切到商家 B 的
    商品详情页，角标还挂着（前端只拿到全局总和），点进去却是与 B 的空会话。
    修法：后端一次 ``values("merchant__slug").annotate(Sum)`` 给出 per-merchant 数字，
    前端按当前页面的商家取。
    """

    def test_merchant_unreads_are_grouped_by_slug(self):
        self._merchant_thread(self.buyer, "unread-group-a", buyer_unread=2)
        self._merchant_thread(self.buyer, "unread-group-b", buyer_unread=1)

        self._login()
        body = self.get_unread().json()

        self.assertEqual(body["merchant_unread"], 3)
        self.assertEqual(
            body["merchant_unreads"],
            {"unread-group-a": 2, "unread-group-b": 1},
        )

    def test_merchant_without_unread_is_absent_from_the_map(self):
        self._merchant_thread(self.buyer, "unread-group-read", buyer_unread=0)
        self._merchant_thread(self.buyer, "unread-group-unread", buyer_unread=4)

        self._login()
        body = self.get_unread().json()

        self.assertNotIn("unread-group-read", body["merchant_unreads"])
        self.assertEqual(body["merchant_unreads"], {"unread-group-unread": 4})

    def test_other_buyers_merchant_threads_do_not_leak(self):
        self._merchant_thread(self.other_buyer, "unread-group-other", buyer_unread=7)

        self._login()
        body = self.get_unread().json()

        self.assertEqual(body["merchant_unreads"], {})
        self.assertEqual(body["merchant_unread"], 0)

    def test_guest_still_gets_no_merchant_dimension(self):
        self._merchant_thread(self.buyer, "unread-group-guest", buyer_unread=3)
        thread = self._support_thread(guest_id="guest-dim")
        SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=1)

        response = self.client.get(UNREAD_URL, HTTP_X_GUEST_ID="guest-dim")
        body = json.loads(response.content)

        self.assertEqual(body["support_unread"], 1)
        self.assertEqual(body["merchant_unreads"], {})


class ChatUnreadSyncTests(ChatUnreadTestBase):
    """``?sync=1``：面板关闭时的未读发现（先入站拉一次 Crisp，再聚合，绝不清零）。"""

    def test_sync_pulls_support_and_recent_merchant_threads(self):
        from unittest.mock import patch

        thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=1)
        merchant_thread = self._merchant_thread(self.buyer, "unread-sync-shop", buyer_unread=2)

        self._login()
        with (
            patch("accounts_buyers.views_chat_unread.pull_support_chat") as pull_support,
            patch("accounts_buyers.views_chat_unread.pull_merchant_chat") as pull_merchant,
        ):
            pull_support.return_value = {"status": "pulled", "imported": 0}
            pull_merchant.return_value = {"status": "pulled", "imported": 0}
            body = self.client.get(f"{UNREAD_URL}?sync=1").json()

        pull_support.assert_called_once()
        self.assertEqual(pull_support.call_args.args[0].pk, thread.pk)
        pull_merchant.assert_called_once()
        self.assertEqual(pull_merchant.call_args.args[0].pk, merchant_thread.pk)
        # 拉取之后仍按库里真实未读返回（拉取本身不会清零）。
        self.assertEqual(body["support_unread"], 1)
        self.assertEqual(body["merchant_unreads"], {"unread-sync-shop": 2})

    def test_without_sync_no_inbound_pull_happens(self):
        from unittest.mock import patch

        thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=1)
        self._merchant_thread(self.buyer, "unread-nosync-shop", buyer_unread=1)

        self._login()
        with (
            patch("accounts_buyers.views_chat_unread.pull_support_chat") as pull_support,
            patch("accounts_buyers.views_chat_unread.pull_merchant_chat") as pull_merchant,
        ):
            body = self.client.get(UNREAD_URL).json()

        pull_support.assert_not_called()
        pull_merchant.assert_not_called()
        self.assertEqual(body["support_unread"], 1)
        self.assertEqual(body["merchant_unreads"], {"unread-nosync-shop": 1})

    def test_sync_failure_does_not_break_the_response(self):
        from unittest.mock import patch

        thread = self._support_thread(buyer=self.buyer)
        SupportChatThread.objects.filter(pk=thread.pk).update(buyer_unread=2)

        self._login()
        with patch(
            "accounts_buyers.views_chat_unread.pull_support_chat",
            side_effect=RuntimeError("crisp down"),
        ):
            response = self.client.get(f"{UNREAD_URL}?sync=1")

        # pull_thread 自身吞异常；即便上层抛错，也不该把 5xx 甩给右下角入口轮询。
        self.assertIn(response.status_code, (200,))
        self.assertEqual(response.json()["support_unread"], 2)
