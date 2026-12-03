"""迭代04 M03 / M07 / M08 / M09：资金链路（A 组）接口级测试。"""

from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from audit.models import AuditLog
from merchant_ops.models import (
    MerchantFinanceNode,
    MerchantWalletEntry,
    MerchantWithdrawal,
)
from merchant_ops.services import record_wallet_entry, reserve_withdrawal
from merchant_ops.tests.test_admin_commerce import CommerceTestBase
from merchants.models import Merchant
from notifications.models import MerchantNotification


class FinanceDoc04Base(CommerceTestBase):
    def make_withdrawal(self, *, amount="50.00"):
        record_wallet_entry(
            merchant_id=self.merchant.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("100.00"),
            idempotency_key=f"seed-wallet-{self._testMethodName}",
        )
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=self.merchant,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal(amount),
            bank_name="招商银行",
            bank_account="6225880212345678",
            bank_holder="张三",
        )
        reserve_withdrawal(self.merchant, withdrawal=withdrawal, actor=self.staff)
        self.merchant.refresh_from_db()
        return withdrawal

    def reserve_entry(self, withdrawal):
        return MerchantWalletEntry.objects.get(
            withdrawal=withdrawal,
            kind=MerchantWalletEntry.Kind.WITHDRAWAL,
            amount__lt=0,
        )

    def action_url(self, withdrawal):
        return f"/api/v1/admin/finance/withdrawals/{withdrawal.public_id}/actions"

    def nodes_url(self, entry):
        return f"/api/v1/admin/finance/ledger/{entry.public_id}/nodes"


class WithdrawalThreeStateTests(FinanceDoc04Base):
    def test_approve_moves_to_transferring_with_three_buttons_state(self):
        withdrawal = self.make_withdrawal()
        response = self.post_json(self.action_url(withdrawal), {"action": "approve", "fee": "2.00"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["withdrawal"]["state"], "TRANSFERRING")
        # 审核通过后节点：申请 / 审核 / 转账（审核通过即发起转账）。
        entry = self.reserve_entry(withdrawal)
        codes = list(
            MerchantFinanceNode.objects.filter(wallet_entry=entry)
            .order_by("occurred_at", "pk")
            .values_list("node_code", flat=True)
        )
        self.assertEqual(codes, ["APPLIED", "APPROVED", "TRANSFERRING"])

        response = self.post_json(self.action_url(withdrawal), {"action": "mark_paid"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["withdrawal"]["state"], "PAID")
        codes = list(
            MerchantFinanceNode.objects.filter(wallet_entry=entry)
            .order_by("occurred_at", "pk")
            .values_list("node_code", flat=True)
        )
        self.assertEqual(codes, ["APPLIED", "APPROVED", "TRANSFERRING", "PAID"])
        # 已到账后不再允许审核/打回（状态机拦截）。
        response = self.post_json(self.action_url(withdrawal), {"action": "approve"})
        self.assertEqual(response.status_code, 409)

    def test_mark_failed_requires_reason_1_to_100_and_notifies(self):
        withdrawal = self.make_withdrawal()
        url = self.action_url(withdrawal)
        self.post_json(url, {"action": "approve", "fee": "0"})

        for payload in (
            {"action": "mark_failed"},
            {"action": "mark_failed", "reason": "   "},
        ):
            response = self.post_json(url, payload)
            self.assertEqual(response.status_code, 400, response.content)
            self.assertEqual(response.json()["error"]["code"], "REASON_REQUIRED")

        response = self.post_json(url, {"action": "mark_failed", "reason": "银" * 101})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "REASON_TOO_LONG")

        reason = "银行账号不存在"
        response = self.post_json(url, {"action": "mark_failed", "reason": reason})
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["withdrawal"]
        self.assertEqual(payload["state"], "FAILED")
        self.assertEqual(payload["reason"], reason)

        withdrawal.refresh_from_db()
        self.assertTrue(withdrawal.returned)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.wallet_balance, Decimal("100.00"))

        # 失败原因落在提现单 + 退回流水 note 上（商家端资金明细两个来源都能显示）。
        entry = self.reserve_entry(withdrawal)
        failed_node = MerchantFinanceNode.objects.get(wallet_entry=entry, node_code="FAILED")
        self.assertEqual(failed_node.label, "转账失败")
        refund = MerchantWalletEntry.objects.get(
            withdrawal=withdrawal,
            kind=MerchantWalletEntry.Kind.WITHDRAWAL,
            amount__gt=0,
        )
        self.assertIn(reason, refund.note)

        # 05 S2-09：资金类通知全部关闭——转账失败**不再**写站内信。
        self.assertFalse(MerchantNotification.objects.filter(merchant=self.merchant).exists())

    def test_reject_requires_reason_refunds_and_never_creates_transfer_nodes(self):
        withdrawal = self.make_withdrawal()
        url = self.action_url(withdrawal)

        response = self.post_json(url, {"action": "reject"})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "REASON_REQUIRED")
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.state, "PENDING")

        response = self.post_json(url, {"action": "reject", "reason": "资料不符"})
        self.assertEqual(response.status_code, 200, response.content)
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.state, "REJECTED")
        self.assertEqual(withdrawal.reason, "资料不符")
        self.assertTrue(withdrawal.returned)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.wallet_balance, Decimal("100.00"))

        entry = self.reserve_entry(withdrawal)
        codes = set(
            MerchantFinanceNode.objects.filter(wallet_entry=entry).values_list(
                "node_code", flat=True
            )
        )
        # 打回路径不产生审核通过/转账/到账节点。
        self.assertEqual(codes, {"APPLIED", "REJECTED"})

        # 05 S2-09：打回同样不发站内信（原因只留提现单与节点 note）。
        self.assertFalse(MerchantNotification.objects.filter(merchant=self.merchant).exists())


class RechargeTests(FinanceDoc04Base):
    def test_recharge_rejects_non_positive_amount_and_creates_nodes(self):
        url = "/api/v1/admin/finance/recharges"
        for amount in ("0", "-5", ""):
            response = self.post_json(
                url, {"merchant_id": str(self.merchant.public_id), "amount": amount}
            )
            self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(MerchantWalletEntry.objects.count(), 0)

        response = self.post_json(
            url, {"merchant_id": str(self.merchant.public_id), "amount": "88.80"}
        )
        self.assertEqual(response.status_code, 201, response.content)
        entry = MerchantWalletEntry.objects.get()
        nodes = MerchantFinanceNode.objects.filter(wallet_entry=entry).order_by("occurred_at", "pk")
        self.assertEqual([node.node_code for node in nodes], ["APPLIED", "POSTED"])
        self.assertEqual(nodes[0].occurred_at, nodes[1].occurred_at)


class LedgerMerchantFilterTests(FinanceDoc04Base):
    def setUp(self):
        super().setUp()
        self.other = Merchant.objects.create(
            slug="north-star",
            display_name="北极星旗舰店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MTEST0002",
        )
        for index in range(3):
            record_wallet_entry(
                merchant_id=self.merchant.pk,
                kind=MerchantWalletEntry.Kind.RECHARGE,
                amount=Decimal("10.00") + index,
                idempotency_key=f"filter-a-{index}",
            )
        record_wallet_entry(
            merchant_id=self.other.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("99.00"),
            idempotency_key="filter-b-0",
        )
        record_wallet_entry(
            merchant_id=self.other.pk,
            kind=MerchantWalletEntry.Kind.ADJUSTMENT,
            amount=Decimal("5.00"),
            idempotency_key="filter-b-1",
        )

    def test_merchant_id_and_name_fuzzy_search(self):
        by_id = self.client.get(
            f"/api/v1/admin/finance/ledger?merchant={str(self.merchant.public_id)[:6]}"
        )
        self.assertEqual(by_id.status_code, 200, by_id.content)
        self.assertEqual(by_id.json()["total"], 3)

        by_name = self.client.get("/api/v1/admin/finance/ledger?merchant=北极星")
        self.assertEqual(by_name.status_code, 200, by_name.content)
        self.assertEqual(by_name.json()["total"], 2)
        self.assertTrue(
            all(
                item["merchant"]["id"] == str(self.other.public_id)
                for item in by_name.json()["items"]
            )
        )

    def test_merchant_and_kind_intersection_and_paging_keep_filter(self):
        response = self.client.get("/api/v1/admin/finance/ledger?merchant=北极星&kind=ADJUSTMENT")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["total"], 1)

        first = self.client.get(
            f"/api/v1/admin/finance/ledger?merchant={self.merchant.public_id}&page=1&page_size=2"
        )
        self.assertEqual(first.status_code, 200, first.content)
        payload = first.json()
        self.assertEqual(payload["total"], 3)
        self.assertEqual(len(payload["items"]), 2)
        self.assertTrue(payload["has_next"])
        self.assertTrue(
            all(item["merchant"]["id"] == str(self.merchant.public_id) for item in payload["items"])
        )

        second = self.client.get(
            f"/api/v1/admin/finance/ledger?merchant={self.merchant.public_id}&page=2&page_size=2"
        )
        second_payload = second.json()
        self.assertEqual(len(second_payload["items"]), 1)
        self.assertFalse(second_payload["has_next"])
        self.assertTrue(
            all(
                item["merchant"]["id"] == str(self.merchant.public_id)
                for item in second_payload["items"]
            )
        )


class AdminLedgerKeepsOrderEntriesTests(FinanceDoc04Base):
    """2026-12-03 第二轮：管理端资金流水照常展示订单发货/订单回款（商家端才隐藏）。"""

    def test_admin_ledger_still_lists_order_kinds(self):
        record_wallet_entry(
            merchant_id=self.merchant.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("50.00"),
            idempotency_key="admin-ledger-seed",
        )
        for kind, amount, key in (
            (MerchantWalletEntry.Kind.ORDER_SHIPPING, Decimal("-20.00"), "admin-ledger-ship"),
            (MerchantWalletEntry.Kind.ORDER_SETTLEMENT, Decimal("40.00"), "admin-ledger-settle"),
        ):
            record_wallet_entry(
                merchant_id=self.merchant.pk,
                kind=kind,
                amount=amount,
                idempotency_key=key,
            )
        response = self.client.get(
            f"/api/v1/admin/finance/ledger?merchant={self.merchant.public_id}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        kinds = [item["kind"] for item in response.json()["items"]]
        self.assertEqual(response.json()["total"], 3)
        self.assertIn(MerchantWalletEntry.Kind.ORDER_SHIPPING, kinds)
        self.assertIn(MerchantWalletEntry.Kind.ORDER_SETTLEMENT, kinds)
        # 管理端 kind 过滤仍能单独筛出订单流水。
        filtered = self.client.get(
            f"/api/v1/admin/finance/ledger?merchant={self.merchant.public_id}&kind=ORDER_SHIPPING"
        )
        self.assertEqual(filtered.json()["total"], 1)


class FinanceNodeDetailTests(FinanceDoc04Base):
    def test_nodes_expose_time_and_operator(self):
        withdrawal = self.make_withdrawal()
        self.post_json(self.action_url(withdrawal), {"action": "approve", "fee": "0"})
        self.post_json(self.action_url(withdrawal), {"action": "mark_paid"})
        entry = self.reserve_entry(withdrawal)

        response = self.client.get(self.nodes_url(entry))
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(
            [node["code"] for node in payload["nodes"]],
            ["APPLIED", "APPROVED", "TRANSFERRING", "PAID"],
        )
        approved = next(node for node in payload["nodes"] if node["code"] == "APPROVED")
        self.assertEqual(approved["label"], "审核")
        self.assertEqual(approved["operator"]["id"], str(self.staff.public_id))

    def test_edit_main_node_updates_entry_and_audit(self):
        entry = record_wallet_entry(
            merchant_id=self.merchant.pk,
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            amount=Decimal("30.00"),
            idempotency_key="settle-node-edit",
        )
        response = self.client.get(self.nodes_url(entry))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([node["code"] for node in response.json()["nodes"]], ["OCCURRED"])

        new_time = (timezone.now() - timedelta(hours=5)).replace(microsecond=0)
        response = self.client.patch(
            f"{self.nodes_url(entry)}/OCCURRED",
            data=f'{{"occurred_at": "{new_time.isoformat()}"}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["node"]["source"], "EDITED")
        entry.refresh_from_db()
        self.assertEqual(entry.occurred_at, new_time)

        log = AuditLog.objects.get(action="FINANCE_NODE_TIME_UPDATED")
        self.assertEqual(log.target_id, str(entry.public_id))
        self.assertEqual(log.actor_id, self.staff.pk)
        self.assertEqual(log.before_state["field"], "OCCURRED")
        self.assertEqual(log.after_state["field"], "OCCURRED")
        self.assertNotEqual(log.before_state["occurred_at"], log.after_state["occurred_at"])
        # 列表接口同步用新时间（occurred_at 已写回）。
        listed = self.client.get("/api/v1/admin/finance/ledger?kind=ORDER_SETTLEMENT")
        self.assertEqual(listed.json()["items"][0]["occurred_at"], payload["node"]["occurred_at"])

    def test_edit_paid_node_syncs_withdrawal_field(self):
        withdrawal = self.make_withdrawal()
        self.post_json(self.action_url(withdrawal), {"action": "approve", "fee": "0"})
        self.post_json(self.action_url(withdrawal), {"action": "mark_paid"})
        entry = self.reserve_entry(withdrawal)
        withdrawal.refresh_from_db()
        new_time = (withdrawal.approved_at + timedelta(seconds=1)).replace(microsecond=0)
        response = self.client.patch(
            f"{self.nodes_url(entry)}/PAID",
            data=f'{{"occurred_at": "{new_time.isoformat()}"}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        withdrawal.refresh_from_db()
        self.assertEqual(withdrawal.paid_at, new_time)
        # 提现行在列表里的「发生时间」是申请时刻（APPLIED 节点），不随到账时间变化。
        entry.refresh_from_db()
        self.assertEqual(response.json()["entry"]["occurred_at"], entry.occurred_at.isoformat())

    def test_edit_applied_node_syncs_list_time(self):
        withdrawal = self.make_withdrawal()
        entry = self.reserve_entry(withdrawal)
        self.client.get(self.nodes_url(entry))
        new_time = (withdrawal.created_at - timedelta(hours=2)).replace(microsecond=0)
        response = self.client.patch(
            f"{self.nodes_url(entry)}/APPLIED",
            data=f'{{"occurred_at": "{new_time.isoformat()}"}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        withdrawal.refresh_from_db()
        entry.refresh_from_db()
        # 申请节点同时是列表「发生时间」：两处都同步新值。
        self.assertEqual(withdrawal.created_at, new_time)
        self.assertEqual(entry.occurred_at, new_time)
        listed = self.client.get("/api/v1/admin/finance/ledger?kind=WITHDRAWAL")
        self.assertEqual(
            listed.json()["items"][0]["occurred_at"], response.json()["node"]["occurred_at"]
        )

    def test_out_of_order_edit_is_blocked(self):
        withdrawal = self.make_withdrawal()
        self.post_json(self.action_url(withdrawal), {"action": "approve", "fee": "0"})
        entry = self.reserve_entry(withdrawal)
        self.client.get(self.nodes_url(entry))

        # 把「申请」改到「审核」之后 → 时间晚于下一节点。
        too_late = (timezone.now() + timedelta(hours=1)).replace(microsecond=0)
        response = self.client.patch(
            f"{self.nodes_url(entry)}/APPLIED",
            data=f'{{"occurred_at": "{too_late.isoformat()}"}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_OUT_OF_ORDER")
        self.assertEqual(response.json()["error"]["message"], "时间不能晚于下一节点")

        # 把「审核」改到「申请」之前 → 时间早于上一节点（文档指定提示语）。
        too_early = (withdrawal.created_at - timedelta(hours=2)).replace(microsecond=0)
        response = self.client.patch(
            f"{self.nodes_url(entry)}/APPROVED",
            data=f'{{"occurred_at": "{too_early.isoformat()}"}}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "NODE_OUT_OF_ORDER")
        self.assertEqual(response.json()["error"]["message"], "时间不能早于上一节点")
        self.assertEqual(AuditLog.objects.filter(action="FINANCE_NODE_TIME_UPDATED").count(), 0)

        # 原时间未被改动。
        withdrawal.refresh_from_db()
        node = MerchantFinanceNode.objects.get(wallet_entry=entry, node_code="APPROVED")
        self.assertEqual(node.occurred_at, withdrawal.approved_at)
