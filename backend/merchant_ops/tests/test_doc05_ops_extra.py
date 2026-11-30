"""迭代05 追加项：游客客服 / 聊天多图 / 提现审核双段状态 / 节点 code / 子单号。

对应团队追加需求（都是"前端已接线、后端补字段"的收口）：
- C2-03 游客客服（X-Guest-Id、同 id 复用、标题「游客->Joyb客服」、server_time）；
- X2-06 6.4 一条消息多图（买家/管理端/商家端三处写入 + 回显，≤9 张，纯图允许）；
- A2-06 ``review_status`` / ``transfer_status`` / ``applied_at`` / ``reviewed_at``；
- A2-12 节点 ``code``（node_0…node_7）提交与错误定位；
- A2-03 ``child_order_nos``；X2-01 资金流水 ``merchant_order_no``。
"""

import json
from datetime import timedelta

from django.utils import timezone

from merchant_ops.models import MerchantWalletEntry, SupportChatThread

from .test_doc05_admin_ops import Ops05TestBase
from .test_merchant_modules import MerchantModuleTestBase
from .test_support_chat import BUYER_MESSAGES_URL, BUYER_THREAD_URL, SupportChatTestBase


class GuestSupportChatTests(SupportChatTestBase):
    """C2-03：未登录游客也能用客服，且与买家账号永不合并。"""

    GUEST = "guest-test-0001"

    def _guest_post(self, path, payload=None):
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type="application/json",
            HTTP_X_GUEST_ID=self.GUEST,
        )

    def test_guest_can_open_thread_and_reuse_it(self):
        self.client.cookies.clear()
        first = self.client.post(BUYER_THREAD_URL, data="{}", content_type="application/json")
        self.assertEqual(first.status_code, 401)
        self.assertEqual(first.json()["error"]["code"], "BUYER_AUTH_REQUIRED")

        created = self._guest_post(BUYER_THREAD_URL, {})
        self.assertEqual(created.status_code, 201, created.content)
        thread_id = created.json()["thread"]["id"]
        self.assertTrue(created.json()["thread"]["is_guest"])
        self.assertTrue(created.json()["thread"]["server_time"])
        thread = SupportChatThread.objects.get(public_id=thread_id)
        self.assertIsNone(thread.buyer_id)
        self.assertEqual(thread.guest_id, self.GUEST)

        again = self._guest_post(BUYER_THREAD_URL, {})
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(again.json()["thread"]["id"], thread_id)
        self.assertEqual(SupportChatThread.objects.count(), 1)


    def test_guest_post_works_without_csrf_cookie(self):
        """购物端首次点客服时既没有登录态也没有 csrftoken，POST 必须直接可用。"""

        from django.test import Client

        client = Client(enforce_csrf_checks=True)
        created = client.post(
            BUYER_THREAD_URL,
            data="{}",
            content_type="application/json",
            HTTP_X_GUEST_ID="guest-csrf-0001",
        )
        self.assertEqual(created.status_code, 201, created.content)
        sent = client.post(
            BUYER_MESSAGES_URL,
            data=json.dumps({"content": "只带 content 字段", "guest_id": "guest-csrf-0001"}),
            content_type="application/json",
            HTTP_X_GUEST_ID="guest-csrf-0001",
        )
        self.assertEqual(sent.status_code, 201, sent.content)
        self.assertEqual(sent.json()["message"]["body"], "只带 content 字段")

    def test_guest_messages_round_trip_with_server_time(self):
        self.client.cookies.clear()
        created = self._guest_post(BUYER_THREAD_URL, {})
        thread_id = created.json()["thread"]["id"]

        sent = self._guest_post(BUYER_MESSAGES_URL, {"body": "在吗"})
        self.assertEqual(sent.status_code, 201, sent.content)

        read = self.client.get(BUYER_MESSAGES_URL, HTTP_X_GUEST_ID=self.GUEST)
        self.assertEqual(read.status_code, 200, read.content)
        payload = read.json()
        self.assertTrue(payload["server_time"])
        self.assertTrue(payload["thread"]["server_time"])
        self.assertEqual(payload["messages"][0]["body"], "在吗")
        self.assertEqual(payload["thread"]["id"], thread_id)

    def test_guest_thread_is_never_merged_into_a_buyer(self):
        self.client.cookies.clear()
        self._guest_post(BUYER_THREAD_URL, {})

        # 同一个浏览器登录买家：拿到的必须是买家自己的线程（新建），不是游客线程。
        self._login_buyer(self.buyer)
        self.client.cookies["X-Guest-Id"] = self.GUEST
        response = self.client.post(
            BUYER_THREAD_URL,
            data="{}",
            content_type="application/json",
            HTTP_X_GUEST_ID=self.GUEST,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(response.json()["thread"]["is_guest"])
        self.assertEqual(SupportChatThread.objects.count(), 2)
        self.assertEqual(SupportChatThread.objects.filter(guest_id=self.GUEST).count(), 1)

    def test_admin_sees_guest_title(self):
        self.client.cookies.clear()
        self._guest_post(BUYER_THREAD_URL, {})
        thread = SupportChatThread.objects.get()
        self.client.cookies.clear()
        self._login_staff()
        response = self.client.get(f"/api/v1/admin/support-chat/threads/{thread.public_id}/messages")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["thread"]
        self.assertEqual(payload["title"], "游客->Joyb客服")
        self.assertEqual(payload["buyer"]["display_name"], "游客->Joyb客服")
        self.assertTrue(payload["is_guest"])


class ChatMultiImageTests(SupportChatTestBase):
    """X2-06 6.4：一条消息最多 9 张图，纯图合法。"""

    def test_buyer_message_keeps_image_order(self):
        thread = self._create_thread()
        urls = ["/media/chat/a.webp", "/media/chat/b.webp"]
        response = self._post_json(BUYER_MESSAGES_URL, {"body": "", "image_urls": urls})
        self.assertEqual(response.status_code, 201, response.content)
        message = response.json()["message"]
        self.assertEqual(message["image_urls"], urls)
        self.assertEqual(message["image_url"], urls[0])

        self._login_staff()
        admin = self.client.get(
            f"/api/v1/admin/support-chat/threads/{thread.public_id}/messages"
        )
        self.assertEqual(admin.status_code, 200, admin.content)
        self.assertEqual(admin.json()["messages"][0]["image_urls"], urls)

    def test_nine_images_ok_ten_rejected(self):
        self._create_thread()
        ok = self._post_json(
            BUYER_MESSAGES_URL, {"image_urls": [f"/media/chat/{i}.webp" for i in range(9)]}
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        too_many = self._post_json(
            BUYER_MESSAGES_URL, {"image_urls": [f"/media/chat/{i}.webp" for i in range(10)]}
        )
        self.assertEqual(too_many.status_code, 400, too_many.content)
        self.assertEqual(too_many.json()["error"]["code"], "CHAT_IMAGE_LIMIT_EXCEEDED")
        self.assertEqual(too_many.json()["error"]["message"], "单条消息最多 9 张图片。")

    def test_support_reply_with_images_only(self):
        thread = self._create_thread()
        self._login_staff()
        response = self._post_json(
            f"/api/v1/admin/support-chat/threads/{thread.public_id}/messages",
            {"images": ["/media/chat/s1.webp"]},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["message"]["body"], "")
        self.assertEqual(response.json()["message"]["image_urls"], ["/media/chat/s1.webp"])

    def test_legacy_single_image_still_readable(self):
        thread = self._create_thread()
        from merchant_ops.models import SupportChatMessage

        message = SupportChatMessage.objects.create(
            thread=thread,
            sender_kind=SupportChatMessage.SenderKind.BUYER,
            body="老数据",
            image_urls=["/media/chat/legacy.webp"],
        )
        self._login_buyer(self.buyer)
        payload = self.client.get(BUYER_MESSAGES_URL).json()
        self.assertEqual(payload["messages"][0]["id"], message.pk)
        self.assertEqual(payload["messages"][0]["image_urls"], ["/media/chat/legacy.webp"])
        self.assertEqual(payload["messages"][0]["image_url"], "/media/chat/legacy.webp")


class WithdrawalReviewFieldTests(Ops05TestBase):
    """A2-06：review_status 必须能区分「被拒」与「转账失败」。"""

    def make_withdrawal(self, **kwargs):
        from decimal import Decimal

        from merchant_ops.models import MerchantWithdrawal

        defaults = {
            "merchant": self.merchant,
            "method": MerchantWithdrawal.Method.BANK,
            "amount": Decimal("100.00"),
            "currency": "CNY",
            "bank_name": "招商银行",
            "bank_account": "6225880000000000",
            "bank_holder": "张三",
        }
        defaults.update(kwargs)
        return MerchantWithdrawal.objects.create(**defaults)

    def row(self):
        return self.client.get("/api/v1/admin/finance/withdrawals").json()["items"][0]

    def test_pending(self):
        self.make_withdrawal()
        row = self.row()
        self.assertEqual(row["review_status"], "PENDING")
        self.assertEqual(row["transfer_status"], "PENDING")
        self.assertTrue(row["applied_at"])
        self.assertIsNone(row["reviewed_at"])
        self.assertEqual(row["review_reason"], "")

    def test_rejected_is_review_status_rejected(self):
        self.make_withdrawal(state="REJECTED", reason="资料不符")
        row = self.row()
        self.assertEqual(row["review_status"], "REJECTED")
        self.assertEqual(row["review_reason"], "资料不符")
        self.assertTrue(row["reviewed_at"])
        self.assertEqual(len(row["nodes"]), 2)

    def test_failed_transfer_keeps_review_passed(self):
        now = timezone.now()
        self.make_withdrawal(state="FAILED", approved_at=now, reason="银行退票")
        row = self.row()
        # 转账失败 ≠ 审核失败：审核是过的。
        self.assertEqual(row["review_status"], "PASSED")
        self.assertEqual(row["transfer_status"], "FAILED")
        self.assertEqual(row["review_reason"], "银行退票")
        self.assertEqual(row["nodes"][1]["label"], "审核通过")
        self.assertEqual(row["nodes"][2]["state"], "failed")

    def test_paid(self):
        now = timezone.now()
        self.make_withdrawal(state="PAID", approved_at=now, paid_at=now)
        row = self.row()
        self.assertEqual(row["review_status"], "PASSED")
        self.assertEqual(row["transfer_status"], "PASSED")
        self.assertTrue(row["paid_at"])
        self.assertEqual(len(row["nodes"]), 3)


class NodeCodeAndChildOrderTests(Ops05TestBase):
    """A2-12 节点 code 提交 / A2-03 child_order_nos / X2-01 流水子单号。"""

    def make_shipped_order(self):
        from datetime import timedelta

        from orders.models import MerchantOrder

        order = self.make_merchant_order()
        now = timezone.now()
        times = [(now - timedelta(hours=4)).isoformat(), (now - timedelta(hours=3)).isoformat()]
        times += [None] * 6
        MerchantOrder.objects.filter(pk=order.pk).update(
            created_at=now - timedelta(hours=6),
            node_times=times,
            progress=1,
            status=MerchantOrder.Status.SHIPPED,
        )
        order.refresh_from_db()
        return order, now

    def test_detail_exposes_node_code_and_name(self):
        order, _now = self.make_shipped_order()
        payload = self.detail(order)
        first = payload["nodes"][0]
        self.assertEqual(first["code"], "node_0")
        self.assertEqual(first["name"], "待出库")
        self.assertTrue(first["occurred_at"])
        self.assertTrue(first["editable"])
        self.assertEqual(payload["node_time_fields"]["nodes"][2]["code"], "node_2")

    def test_submit_by_node_code_and_error_carries_code(self):
        order, now = self.make_shipped_order()
        ok = self.patch_order(
            order,
            {"node_times": [{"code": "node_1", "occurred_at": order.node_times[0]}]},
        )
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(ok.json()["updated"][0]["field"], "node_times[1]")

        clash = self.patch_order(
            order,
            {"node_times": [{"code": "node_1", "occurred_at": (now - timedelta(hours=5)).isoformat()}]},
        )
        self.assertEqual(clash.status_code, 400, clash.content)
        error = clash.json()["error"]
        self.assertEqual(error["code"], "NODE_OUT_OF_ORDER")
        self.assertEqual(error["details"]["node_code"], "node_1")
        self.assertEqual(error["details"]["node_index"], 1)

    def test_advance_accepts_alias_and_returns_next(self):

        from merchant_ops.models import MerchantWalletEntry
        from merchant_ops.services import record_wallet_entry, ship_merchant_order
        from orders.models import MerchantOrder

        record_wallet_entry(
            merchant_id=self.merchant.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=100,
            idempotency_key="seed-alias",
        )
        order = ship_merchant_order(self.make_merchant_order(), actor=self.staff)
        response = self.action(order, {"action": "advance_progress", "node_index": 1})
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["progress"], 1)
        self.assertEqual(payload["next"], {"index": 2, "label": "已揽收"})
        order.refresh_from_db()
        self.assertEqual(order.progress, 1)
        self.assertTrue(
            MerchantOrder.objects.filter(pk=order.pk, node_times__isnull=False).exists()
        )

    def test_auto_order_exposes_child_order_nos(self):
        from accounts_buyers.models import BuyerAccount
        from orders.models import AutoOrderTask

        buyer = BuyerAccount.objects.create(email="child-nos@joybuy.test", password="x")
        task = AutoOrderTask.objects.create(
            account=buyer,
            merchant=self.merchant,
            product_title="任务",
            trigger_at=timezone.now(),
        )
        row = self.client.get("/api/v1/admin/auto-orders").json()["items"][0]
        self.assertEqual(row["child_order_nos"], [])
        self.assertEqual(row["order_no_display"], "—")
        self.assertEqual(row["id"], str(task.public_id))

        order = self.make_merchant_order()
        AutoOrderTask.objects.filter(pk=task.pk).update(executed_order=order.order)
        row = self.client.get("/api/v1/admin/auto-orders").json()["items"][0]
        self.assertEqual(row["child_order_nos"], [str(order.public_id)])

    def test_ledger_row_carries_child_order_no(self):
        order = self.make_merchant_order()
        entry = MerchantWalletEntry.objects.create(
            merchant=self.merchant,
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            amount=40,
            balance_before=0,
            balance_after=40,
            currency="GBP",
            order=order,
            occurred_at=timezone.now(),
        )
        row = self.client.get("/api/v1/admin/finance/ledger").json()["items"][0]
        self.assertEqual(row["id"], str(entry.public_id))
        self.assertEqual(row["merchant_order_no"], str(order.public_id))
        self.assertEqual(row["merchant_order_id"], str(order.public_id))


class MerchantConversationImageTests(MerchantModuleTestBase):
    """商家端「平台客服会话」发图（X2-06 6.4）：文字可为空、最多 9 张、回显数组。"""

    def make_conversation(self):
        from merchant_ops.models import SupportConversation

        return SupportConversation.objects.create(
            merchant=self.shop,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="客服中心",
            last_message_at=timezone.now(),
        )

    def test_merchant_reply_with_images_round_trips(self):
        conversation = self.make_conversation()
        urls = ["/media/chat/m1.webp", "/media/chat/m2.webp"]
        response = self.post(
            f"/api/v1/merchant/conversations/{conversation.public_id}/messages",
            {"text": "看这个", "images": urls},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["message"]["images"], urls)
        self.assertEqual(response.json()["message"]["image_url"], urls[0])

        detail = self.get(f"/api/v1/merchant/conversations/{conversation.public_id}")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["conversation"]["messages"][0]["images"], urls)

    def test_merchant_image_only_reply_and_limit(self):
        conversation = self.make_conversation()
        ok = self.post(
            f"/api/v1/merchant/conversations/{conversation.public_id}/messages",
            {"images": ["/media/chat/only.webp"]},
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        too_many = self.post(
            f"/api/v1/merchant/conversations/{conversation.public_id}/messages",
            {"text": "太多", "images": [f"/media/chat/{i}.webp" for i in range(10)]},
        )
        self.assertEqual(too_many.status_code, 400, too_many.content)
        self.assertEqual(too_many.json()["error"]["code"], "CHAT_IMAGE_LIMIT_EXCEEDED")
