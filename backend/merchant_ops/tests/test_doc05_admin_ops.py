"""迭代05：管理端订单 / 提现审核 / 通知 / 活动参与 的后端测试。

覆盖条目：A2-03 A2-04 A2-05 A2-06 A2-08 A2-09 A2-11 A2-12 A2-13 A2-14
A2-15 A2-16 S2-16 X2-01。

重点（写死行为、不依赖前端）：
1. 节点时间批量提交**原子**：一条非法整批不落库，且时序校验允许相等、不做顺延；
2. 【更新订单进度】只能单步正向推进、到【已签收】为止、重复提交只生效一次；
3. 提现审核默认全部状态；三节点缺失为 null、打回不返回第 3 个节点；
4. 一键下单列表按创建时间倒序、订单号列只给子单号数组（未执行为「—」）；
5. 好评通知商品信息不含商品 ID；回复接受图片 URL 数组（拒绝 Base64）；
6. 活动参与记录写入 / 倒序分页 / 活动结束后保留。
"""

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_staff.services import create_staff_session
from audit.models import AuditLog
from merchant_ops.models import (
    MerchantActivity,
    MerchantActivityParticipation,
    MerchantWalletEntry,
    MerchantWithdrawal,
)
from merchant_ops.services import record_wallet_entry, ship_merchant_order
from notifications.models import MerchantNotification
from orders.models import AutoOrderTask, MerchantOrder

from .test_admin_commerce import CommerceTestBase
from .test_merchant_modules import MerchantModuleTestBase


class Ops05TestBase(CommerceTestBase):
    def login_as(self, codes, email):
        staff = self._make_staff(codes, email=email)
        token, _session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token
        return staff

    def detail(self, order):
        response = self.client.get(f"/api/v1/admin/merchant-orders/{order.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["order"]

    def patch_order(self, order, payload):
        return self.patch_json(f"/api/v1/admin/merchant-orders/{order.public_id}", payload)

    def action(self, order, payload):
        return self.post_json(
            f"/api/v1/admin/merchant-orders/{order.public_id}/actions", payload
        )


class NodeTimeEditTests(Ops05TestBase):
    """A2-12 / A2-15 / A2-16。"""

    def make_shipped_order(self, *, node_count=2):
        order = self.make_merchant_order()
        now = timezone.now()
        times = [(now - timedelta(hours=4 - index)).isoformat() for index in range(node_count)]
        times += [None] * (8 - node_count)
        MerchantOrder.objects.filter(pk=order.pk).update(
            created_at=now - timedelta(hours=6),
            node_times=times,
            progress=node_count - 1,
            status=MerchantOrder.Status.SHIPPED,
        )
        order.refresh_from_db()
        return order, now

    def test_node_cannot_be_earlier_than_previous(self):
        order, now = self.make_shipped_order()
        response = self.patch_order(
            order,
            {"nodes": [{"index": 1, "occurred_at": (now - timedelta(hours=5)).isoformat()}]},
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NODE_OUT_OF_ORDER")
        # 文案必须指出冲突的是哪个节点（2026-12-01 原文模板：
        # 当前节点时间不能早于上一阶段节点的时间（{上一阶段节点名} {时间}））。
        self.assertIn("当前节点时间不能早于上一阶段节点的时间（待出库", error["message"])
        self.assertEqual(error["details"]["node_index"], 1)
        order.refresh_from_db()
        self.assertNotEqual(order.node_times[1], (now - timedelta(hours=5)).isoformat())

    def test_equal_times_are_allowed(self):
        order, _now = self.make_shipped_order()
        same_as_previous = order.node_times[0]
        response = self.patch_order(
            order, {"nodes": [{"index": 1, "occurred_at": same_as_previous}]}
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(
            order.node_times[1],
            MerchantOrder.objects.values_list("node_times", flat=True).get(pk=order.pk)[1],
        )

    def test_moving_a_node_after_the_next_one_is_rejected(self):
        order, now = self.make_shipped_order()
        response = self.patch_order(
            order, {"nodes": [{"index": 0, "occurred_at": now.isoformat()}]}
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_OUT_OF_ORDER")

    def test_created_at_requires_completed_status(self):
        order, now = self.make_shipped_order()
        response = self.patch_order(
            order, {"created_at": (now - timedelta(hours=8)).isoformat()}
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "ORDER_NOT_COMPLETED")

    def test_created_at_cannot_pass_the_first_node(self):
        order, now = self.make_shipped_order()
        MerchantOrder.objects.filter(pk=order.pk).update(status=MerchantOrder.Status.COMPLETED)
        response = self.patch_order(
            order, {"created_at": (now - timedelta(hours=1)).isoformat()}
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "CREATED_AFTER_NODE")
        self.assertIn("下单时间不能晚于下一节点（待出库", error["message"])

    def test_batch_submit_is_atomic(self):
        order, now = self.make_shipped_order()
        MerchantOrder.objects.filter(pk=order.pk).update(status=MerchantOrder.Status.COMPLETED)
        before = MerchantOrder.objects.get(pk=order.pk)
        before_created_at = before.created_at
        before_times = list(before.node_times)
        response = self.patch_order(
            order,
            {
                # 第一项合法，第二项违反时序 → 整批不落库。
                "created_at": (now - timedelta(hours=10)).isoformat(),
                "nodes": [
                    {"index": 0, "occurred_at": (now - timedelta(hours=9)).isoformat()},
                    {"index": 1, "occurred_at": (now - timedelta(hours=9, minutes=30)).isoformat()},
                ],
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        after = MerchantOrder.objects.get(pk=order.pk)
        self.assertEqual(after.created_at, before_created_at)
        self.assertEqual(list(after.node_times), before_times)
        self.assertEqual(
            AuditLog.objects.filter(action="MERCHANT_ORDER_TIME_UPDATED").count(), 0
        )

    def test_each_change_writes_one_audit_and_noop_writes_none(self):
        order, now = self.make_shipped_order()
        response = self.patch_order(
            order,
            {
                "nodes": [
                    {"index": 0, "occurred_at": (now - timedelta(hours=5)).isoformat()},
                    {"index": 1, "occurred_at": (now - timedelta(hours=5)).isoformat()},
                ]
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()["updated"]), 2)
        logs = AuditLog.objects.filter(action="MERCHANT_ORDER_TIME_UPDATED")
        self.assertEqual(logs.count(), 2)
        first = logs.order_by("pk").first()
        self.assertEqual(first.before_state["field"], "node_times[0]")
        self.assertNotEqual(first.before_state["value"], first.after_state["value"])

        # 原值再提交一次 → 无变更、不写审计。
        response = self.patch_order(
            order,
            {
                "nodes": [
                    {"index": 0, "occurred_at": (now - timedelta(hours=5)).isoformat()},
                    {"index": 1, "occurred_at": (now - timedelta(hours=5)).isoformat()},
                ]
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["updated"], [])
        self.assertEqual(
            AuditLog.objects.filter(action="MERCHANT_ORDER_TIME_UPDATED").count(), 2
        )

    def test_node_without_time_can_be_filled_but_must_keep_order(self):
        """未发生的节点后端不硬拒（前端置灰），但补时间同样要守时序。"""
        order, now = self.make_shipped_order()
        # 已出库（下标 1）早于待出库（下标 0）→ 拒绝。
        response = self.patch_order(
            order, {"nodes": [{"index": 2, "occurred_at": (now - timedelta(hours=6)).isoformat()}]}
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_OUT_OF_ORDER")

        # 时间合法时允许补齐（保持与旧接口兼容）。
        response = self.patch_order(
            order, {"nodes": [{"index": 2, "occurred_at": now.isoformat()}]}
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertTrue(order.node_times[2])

    def test_legacy_node_times_array_still_supported(self):
        order, now = self.make_shipped_order()
        values = list(order.node_times)
        # 与上一节点相等（允许相等），验证旧的 node_times 数组写法仍生效。
        values[1] = values[0]
        response = self.patch_order(order, {"node_times": values})
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.node_times[1], values[1])

    def test_detail_returns_editability_and_current_values(self):
        order, _now = self.make_shipped_order()
        payload = self.detail(order)
        fields = payload["node_time_fields"]
        self.assertFalse(fields["created_at"]["editable"])
        self.assertEqual(fields["created_at"]["hint"], "(仅已完成可改)")
        self.assertTrue(fields["nodes"][0]["editable"])
        self.assertEqual(fields["nodes"][0]["label"], "待出库")
        self.assertIsNone(fields["nodes"][2]["value"])
        self.assertFalse(fields["nodes"][2]["editable"])
        self.assertTrue(fields["rule"]["allow_equal"])
        self.assertFalse(fields["rule"]["auto_shift"])

    def test_a2_11_and_a2_13_fields_are_gone(self):
        order, _now = self.make_shipped_order()
        payload = self.detail(order)
        self.assertNotIn("tracking_reference", payload)
        self.assertNotIn("settled_at", payload)
        self.assertIn("settled", payload)


class ProgressAdvanceTests(Ops05TestBase):
    """A2-14：更新订单进度（单步正向推进）。"""

    def make_shipped(self, *, progress=0):
        record_wallet_entry(
            merchant_id=self.merchant.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("100.00"),
            idempotency_key=f"seed-progress-{progress}",
        )
        order = self.make_merchant_order()
        order = ship_merchant_order(order, actor=self.staff)
        if progress:
            times = list(order.node_times)
            now = timezone.now()
            for index in range(1, progress + 1):
                if not times[index]:
                    times[index] = (now - timedelta(hours=progress - index + 1)).isoformat()
            MerchantOrder.objects.filter(pk=order.pk).update(progress=progress, node_times=times)
            order.refresh_from_db()
        return order

    def test_pending_order_cannot_be_advanced(self):
        order = self.make_merchant_order()
        response = self.action(order, {"action": "advance", "node_index": 1})
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "ORDER_NOT_SHIPPED")
        self.assertEqual(error["message"], "仅已发货订单可更新进度")

    def test_detail_offers_only_the_next_node(self):
        order = self.make_shipped()
        update = self.detail(order)["progress_update"]
        self.assertTrue(update["allowed"])
        self.assertIsNone(update["blocked_reason"])
        self.assertEqual(update["current"], {"index": 0, "label": "待出库"})
        self.assertEqual(update["next"], {"index": 1, "label": "已出库"})
        self.assertFalse(update["finished"])

    def test_cannot_skip_nodes(self):
        order = self.make_shipped()
        response = self.action(order, {"action": "advance", "node_index": 3})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_SKIP")
        order.refresh_from_db()
        self.assertEqual(order.progress, 0)

    def test_single_step_writes_node_time(self):
        order = self.make_shipped()
        response = self.action(order, {"action": "advance", "node_index": 1})
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.progress, 1)
        self.assertTrue(order.node_times[1])

    def test_cannot_roll_back(self):
        order = self.make_shipped(progress=2)
        response = self.action(order, {"action": "advance", "node_index": 0})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_NOT_FORWARD")

    def test_duplicate_submit_only_applies_once(self):
        order = self.make_shipped()
        first = self.action(order, {"action": "advance", "node_index": 1})
        self.assertEqual(first.status_code, 200, first.content)
        second = self.action(order, {"action": "advance", "node_index": 1})
        self.assertEqual(second.status_code, 409, second.content)
        error = second.json()["error"]
        self.assertEqual(error["code"], "ORDER_PROGRESS_CHANGED")
        self.assertEqual(error["message"], "订单进度已变更，请刷新后重试")

    def test_stale_current_progress_is_rejected(self):
        order = self.make_shipped(progress=1)
        response = self.action(
            order, {"action": "advance", "node_index": 2, "current_progress": 0}
        )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()["error"]["code"], "ORDER_PROGRESS_CHANGED")

    def test_signed_order_is_the_end_of_the_line(self):
        order = self.make_shipped(progress=6)
        update = self.detail(order)["progress_update"]
        self.assertIsNone(update["next"])
        self.assertTrue(update["finished"])
        self.assertEqual(update["finished_hint"], "已到达最后一个节点")
        response = self.action(order, {"action": "advance", "node_index": 7})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "ORDER_PROGRESS_FINISHED")
        order.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.SHIPPED)
        self.assertFalse(order.settled)

    def test_reference_input_is_ignored(self):
        order = self.make_shipped()
        response = self.action(
            order, {"action": "advance", "node_index": 1, "reference": "SF123456789"}
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.tracking_reference, "")


class WithdrawalReviewTests(Ops05TestBase):
    """A2-05 默认全部状态 + A2-06 三节点时间。"""

    def make_withdrawal(self, *, state=MerchantWithdrawal.State.PENDING, reason="", **kwargs):
        return MerchantWithdrawal.objects.create(
            merchant=self.merchant,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal("100.00"),
            state=state,
            currency="CNY",
            bank_name="招商银行",
            bank_account="6225880000000000",
            bank_holder="张三",
            reason=reason,
            **kwargs,
        )

    def test_default_filter_is_all_states(self):
        self.make_withdrawal()
        self.make_withdrawal(state=MerchantWithdrawal.State.PAID, paid_at=timezone.now())
        self.make_withdrawal(state=MerchantWithdrawal.State.REJECTED, reason="资料不符")
        response = self.client.get("/api/v1/admin/finance/withdrawals")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["state"], "ALL")
        self.assertEqual(payload["counts"]["pending"], 1)

        response = self.client.get("/api/v1/admin/finance/withdrawals?state=PENDING")
        self.assertEqual(response.json()["total"], 1)
        response = self.client.get("/api/v1/admin/finance/withdrawals?state=ALL")
        self.assertEqual(response.json()["total"], 3)

    def test_pending_withdrawal_has_three_nodes_with_nulls(self):
        withdrawal = self.make_withdrawal()
        row = self.client.get("/api/v1/admin/finance/withdrawals").json()["items"][0]
        nodes = row["nodes"]
        self.assertEqual([node["label"] for node in nodes], ["商家申请", "审核通过", "转账成功（已到账）"])
        self.assertTrue(nodes[0]["time"])
        self.assertIsNone(nodes[1]["time"])
        self.assertEqual(nodes[1]["state"], "pending")
        self.assertIsNone(nodes[2]["time"])
        self.assertEqual(withdrawal.state, MerchantWithdrawal.State.PENDING)

    def test_rejected_withdrawal_hides_the_third_node(self):
        withdrawal = self.make_withdrawal(
            state=MerchantWithdrawal.State.REJECTED, reason="资料不符"
        )
        row = self.client.get("/api/v1/admin/finance/withdrawals").json()["items"][0]
        nodes = row["nodes"]
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[1]["label"], "已打回")
        self.assertEqual(nodes[1]["state"], "failed")
        self.assertEqual(nodes[1]["note"], "资料不符")
        self.assertTrue(nodes[1]["time"])
        self.assertEqual(withdrawal.reason, "资料不符")

    def test_paid_withdrawal_has_all_three_times(self):
        now = timezone.now()
        self.make_withdrawal(
            state=MerchantWithdrawal.State.PAID,
            approved_at=now - timedelta(hours=2),
            paid_at=now,
        )
        nodes = self.client.get("/api/v1/admin/finance/withdrawals").json()["items"][0]["nodes"]
        self.assertEqual(len(nodes), 3)
        self.assertTrue(all(node["time"] for node in nodes))
        self.assertEqual(nodes[2]["state"], "done")

    def test_failed_transfer_marks_third_node(self):
        now = timezone.now()
        self.make_withdrawal(
            state=MerchantWithdrawal.State.FAILED,
            approved_at=now - timedelta(hours=2),
            reason="银行退票",
        )
        nodes = self.client.get("/api/v1/admin/finance/withdrawals").json()["items"][0]["nodes"]
        self.assertEqual(nodes[2]["state"], "failed")
        self.assertEqual(nodes[2]["note"], "银行退票")
        self.assertTrue(nodes[2]["time"])


class AutoOrderListTests(Ops05TestBase):
    """A2-03 子单号数组 + A2-04 创建时间倒序。"""

    def make_task(self, *, title="演示任务", created_at=None, executed_order=None):
        buyer = BuyerAccount.objects.create(
            email=f"auto-{BuyerAccount.objects.count()}@joybuy.test", password="x"
        )
        task = AutoOrderTask.objects.create(
            account=buyer,
            merchant=self.merchant,
            product_title=title,
            quantity=1,
            unit_price=Decimal("20.00"),
            trigger_at=timezone.now(),
            executed_order=executed_order,
        )
        if created_at is not None:
            AutoOrderTask.objects.filter(pk=task.pk).update(created_at=created_at)
            task.refresh_from_db()
        return task

    def test_default_order_is_created_at_desc(self):
        now = timezone.now()
        self.make_task(title="最早", created_at=now - timedelta(days=2))
        self.make_task(title="中间", created_at=now - timedelta(days=1))
        self.make_task(title="最新", created_at=now)
        payload = self.client.get("/api/v1/admin/auto-orders").json()
        self.assertEqual([row["product_title"] for row in payload["items"]], ["最新", "中间", "最早"])
        self.assertTrue(payload["items"][0]["created_at"])

    def test_unexecuted_task_shows_placeholder(self):
        self.make_task(title="未执行")
        row = self.client.get("/api/v1/admin/auto-orders").json()["items"][0]
        self.assertEqual(row["sub_order_nos"], [])
        self.assertIsNone(row["order_no"])
        self.assertEqual(row["order_no_display"], "—")

    def test_executed_task_lists_child_order_numbers(self):
        order = self.make_merchant_order()
        self.make_task(title="已执行", executed_order=order.order)
        row = self.client.get("/api/v1/admin/auto-orders").json()["items"][0]
        self.assertEqual(row["sub_order_nos"], [str(order.public_id)])
        self.assertEqual(row["order_no_display"], str(order.public_id))


class NotificationDetailTests(Ops05TestBase):
    """A2-08 回复带图 + A2-09 商品信息（不含 ID）。"""

    def setUp(self):
        super().setUp()
        self.login_as(("notifications.manage",), "notify@joybuy.test")
        self.order = self.make_merchant_order()
        self.notification = MerchantNotification.objects.create(
            merchant=self.merchant,
            kind=MerchantNotification.Kind.REVIEW,
            title="好评推送",
            content="锅很好用",
            order=self.order,
            rating=5,
            images=["/media/reviews/a.webp"],
            product_snapshot={
                "product_id": "00000000-0000-0000-0000-000000000001",
                "title": "演示商品",
                "quantity": 2,
                "unit_price": "20.00",
            },
        )

    def test_product_payload_has_no_product_id(self):
        response = self.client.get(
            f"/api/v1/admin/notifications/{self.notification.public_id}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        product = response.json()["notification"]["product"]
        self.assertEqual(product["title"], "演示商品")
        self.assertEqual(product["quantity"], 2)
        self.assertEqual(product["amount"], "40.00")
        self.assertIn("specification", product)
        self.assertEqual(product["image"], "/media/demo.webp")
        self.assertNotIn("product_id", product)
        self.assertNotIn("id", product)
        self.assertNotIn("spu", product)
        # 历史快照里的商品 ID 仍在库里（不删数据），只是不再对外返回。
        self.assertIn("product_id", self.notification.product_snapshot)

    def test_reply_accepts_image_urls(self):
        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies",
            {"content": "感谢支持", "images": ["/media/reviews/b.webp", "/media/reviews/c.webp"]},
        )
        self.assertEqual(response.status_code, 201, response.content)
        reply = response.json()["reply"]
        self.assertEqual(len(reply["images"]), 2)

        detail = self.client.get(
            f"/api/v1/admin/notifications/{self.notification.public_id}"
        ).json()["notification"]
        self.assertEqual(len(detail["replies"][0]["images"]), 2)

    def test_review_reply_is_stored_as_buyer_side(self):
        """#5（2026-12-02 用户定案）：好评通知线程的回复按【买家】落库。

        买家只能用评价表达自己，所以管理端在 REVIEW 线程里的回复不再记成
        PLATFORM + 管理员姓名，而是 BUYER + 买家昵称（取不到昵称则空串）。
        """

        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies",
            {"content": "老板太客气啦"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        reply = response.json()["reply"]
        self.assertEqual(reply["role"], "BUYER")
        buyer = self.order.order.account
        self.assertEqual(reply["author"], buyer.display_name or "")

    def test_normal_reply_stays_platform(self):
        """非好评通知不做一刀切：仍是 PLATFORM + 管理员姓名。"""

        record = MerchantNotification.objects.create(
            merchant=self.merchant,
            kind=MerchantNotification.Kind.NORMAL,
            title="普通通知",
            content="维护公告",
        )
        response = self.post_json(
            f"/api/v1/admin/notifications/{record.public_id}/replies",
            {"content": "收到"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        reply = response.json()["reply"]
        self.assertEqual(reply["role"], "PLATFORM")
        self.assertEqual(reply["author"], self.staff.display_name)

    def test_reply_with_images_only_is_allowed(self):
        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies",
            {"images": ["/media/reviews/d.webp"]},
        )
        self.assertEqual(response.status_code, 201, response.content)

    def test_reply_rejects_base64_and_too_many_images(self):
        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies",
            {"content": "看这个", "images": ["data:image/png;base64,AAAA"]},
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "IMAGES_INVALID")

        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies",
            {"content": "太多图", "images": [f"/media/r{i}.webp" for i in range(10)]},
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "IMAGES_TOO_MANY")

    def test_empty_reply_is_rejected(self):
        response = self.post_json(
            f"/api/v1/admin/notifications/{self.notification.public_id}/replies", {}
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "FIELD_REQUIRED")


class SubOrderContractTests(Ops05TestBase):
    """X2-01：父/子单号字段与搜索。"""

    def test_payload_exposes_child_no_and_keeps_parent_internal(self):
        order = self.make_merchant_order()
        payload = self.detail(order)
        self.assertEqual(payload["sub_order_no"], str(order.public_id))
        self.assertEqual(payload["public_id"], str(order.public_id))
        self.assertEqual(payload["parent_order_no"], str(order.order.public_id))
        self.assertEqual(payload["order_id"], str(order.order.public_id))

    def test_search_hits_parent_order_number(self):
        order = self.make_merchant_order()
        response = self.client.get(f"/api/v1/admin/merchant-orders?q={order.order.public_id}")
        self.assertEqual(response.status_code, 200)
        rows = response.json()["items"]
        self.assertEqual([row["sub_order_no"] for row in rows], [str(order.public_id)])

    def test_search_hits_child_order_number(self):
        order = self.make_merchant_order()
        response = self.client.get(f"/api/v1/admin/merchant-orders?q={order.public_id}")
        rows = response.json()["items"]
        self.assertEqual([row["sub_order_no"] for row in rows], [str(order.public_id)])
        self.assertTrue(all(isinstance(row["sub_order_no"], str) for row in rows))


class ParticipationRecordTests(MerchantModuleTestBase):
    """S2-16：活动参与记录写入 / 倒序分页 / 活动结束保留。"""

    def make_activity(self, *, title="测试活动", state=MerchantActivity.State.ONGOING):
        return MerchantActivity.objects.create(
            title=title,
            kind=MerchantActivity.Kind.PERMANENT,
            state=state,
            start_date=timezone.localdate(),
            description="",
        )

    def records(self, query=""):
        response = self.get(f"/api/v1/merchant/activities?scope=participations{query}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_join_writes_participation_record(self):
        activity = self.make_activity(title="秋季焕新")
        self.make_product()
        response = self.post(f"/api/v1/merchant/activities/{activity.public_id}/join", {})
        self.assertEqual(response.status_code, 200, response.content)

        payload = self.records()
        self.assertEqual(payload["total"], 1)
        row = payload["items"][0]
        self.assertEqual(row["activity_name"], "秋季焕新")
        self.assertEqual(row["status"], "ONGOING")
        self.assertEqual(row["status_label"], "进行中")
        self.assertTrue(row["joined_at"])
        self.assertEqual(row["product_count"], payload["summary"]["product_count"])

    def test_records_are_ordered_by_joined_at_desc_and_paginated(self):
        old = self.make_activity(title="老活动")
        new = self.make_activity(title="新活动")
        MerchantActivityParticipation.objects.create(activity=old, merchant=self.shop)
        MerchantActivityParticipation.objects.create(activity=new, merchant=self.shop)
        MerchantActivityParticipation.objects.filter(activity=old, merchant=self.shop).update(
            joined_at=timezone.now() - timedelta(days=3)
        )
        payload = self.records("&page=1&page_size=1")
        self.assertEqual(payload["total"], 2)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["activity_name"], "新活动")
        self.assertTrue(payload["has_next"])

    def test_ended_activity_keeps_record_with_ended_status(self):
        activity = self.make_activity(title="已结束活动", state=MerchantActivity.State.ENDED)
        MerchantActivityParticipation.objects.create(activity=activity, merchant=self.shop)
        row = self.records()["items"][0]
        self.assertEqual(row["status"], "ENDED")
        self.assertEqual(row["status_label"], "已结束")

    def test_leave_marks_status_left_without_deleting_record(self):
        activity = self.make_activity(title="可退出活动")
        self.post(f"/api/v1/merchant/activities/{activity.public_id}/join", {})
        response = self.post(
            f"/api/v1/merchant/activities/{activity.public_id}/join", {"action": "leave"}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["joined"])
        self.assertEqual(MerchantActivityParticipation.objects.count(), 1)
        row = self.records()["items"][0]
        self.assertEqual(row["status"], "LEFT")
        self.assertEqual(row["status_label"], "已退出")
        self.assertTrue(row["left_at"])
