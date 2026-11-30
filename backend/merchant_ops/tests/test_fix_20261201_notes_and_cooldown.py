"""资金流水备注白话化 + 商家详情「解封冷却」三字段 —— 2026-12-01 修复。

备注口径（新写入，历史行不动）：

- 提现申请占款 → 「提现申请，暂时冻结该金额」
- 提现退回     → 「提现未成功，金额已退回可用余额」
- 发货扣成本   → 「订单发货，扣减商品成本」
- 订单回款     → 「订单完成，货款到账」

一律**不含任何单号 / ID**：单号在前端「关联订单」列单独展示，备注只讲人话。

冷却字段只在商家**详情**接口返回（列表不展示）：
``unsuspended_at`` / ``cooldown_until``（= +24h）/ ``in_cooldown``。
"""

from datetime import datetime
from decimal import Decimal

from merchant_ops.models import MerchantWalletEntry, MerchantWithdrawal
from merchant_ops.services import (
    complete_all_nodes,
    reserve_withdrawal,
    return_withdrawal,
    ship_merchant_order,
)
from merchants.services import UNSUSPEND_COOLDOWN_HOURS

from .test_doc05_admin_ops import Ops05TestBase
from .test_merchant_modules import MerchantModuleTestBase


class WalletNotePlainTextTests(MerchantModuleTestBase):
    def _withdrawal(self, amount="100.00"):
        self.top_up("500.00")
        return MerchantWithdrawal.objects.create(
            merchant=self.shop,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal(amount),
        )

    def _assert_plain(self, note, expected):
        self.assertEqual(note, expected)
        # 不含任何 ID 片段（UUID hex / 提现单号 / 订单号）。
        self.assertNotRegex(note, r"[0-9A-Fa-f]{8}")

    def test_withdrawal_reserve_note(self):
        withdrawal = self._withdrawal()
        entry = reserve_withdrawal(self.shop, withdrawal=withdrawal)

        self._assert_plain(entry.note, "提现申请，暂时冻结该金额")
        self.assertNotIn(withdrawal.public_id.hex[:8].upper(), entry.note)

    def test_withdrawal_return_note(self):
        withdrawal = self._withdrawal()
        reserve_withdrawal(self.shop, withdrawal=withdrawal)
        entry = return_withdrawal(withdrawal, reason="银行账号不存在")

        self._assert_plain(entry.note, "提现未成功，金额已退回可用余额")
        # 原因不再塞进备注：提现单自己的 reason 字段对外展示。
        self.assertNotIn("银行账号不存在", entry.note)

    def test_shipping_cost_note(self):
        self.top_up("500.00")
        order = self.make_order()

        ship_merchant_order(order, reference="LOG123456")

        entry = MerchantWalletEntry.objects.get(
            kind=MerchantWalletEntry.Kind.ORDER_SHIPPING, order=order
        )
        self._assert_plain(entry.note, "订单发货，扣减商品成本")
        self.assertNotIn(str(order.public_id), entry.note)

    def test_settlement_note(self):
        self.top_up("500.00")
        order = self.make_order()
        ship_merchant_order(order, reference="LOG123456")

        complete_all_nodes(order)

        entry = MerchantWalletEntry.objects.get(
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT, order=order
        )
        self._assert_plain(entry.note, "订单完成，货款到账")
        self.assertNotIn(str(order.public_id), entry.note)


class MerchantCooldownFieldsTests(Ops05TestBase):
    def _detail(self, merchant=None):
        merchant = merchant or self.merchant
        response = self.client.get(f"/api/v1/admin/merchants/{merchant.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["merchant"]

    def _action(self, action, merchant=None):
        merchant = merchant or self.merchant
        response = self.post_json(
            f"/api/v1/admin/merchants/{merchant.public_id}/actions", {"action": action}
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["merchant"]

    def test_no_unsuspend_record_means_no_cooldown(self):
        payload = self._detail()
        self.assertIsNone(payload["unsuspended_at"])
        self.assertIsNone(payload["cooldown_until"])
        self.assertFalse(payload["in_cooldown"])

    def test_unsuspend_starts_cooldown_window(self):
        self._action("suspend")
        self._action("unsuspend")

        payload = self._detail()
        self.assertIsNotNone(payload["unsuspended_at"])
        self.assertTrue(payload["in_cooldown"])
        unsuspended = datetime.fromisoformat(payload["unsuspended_at"])
        until = datetime.fromisoformat(payload["cooldown_until"])
        self.assertEqual(
            (until - unsuspended).total_seconds(), UNSUSPEND_COOLDOWN_HOURS * 3600
        )

    def test_list_does_not_expose_cooldown(self):
        self._action("suspend")
        self._action("unsuspend")

        response = self.client.get("/api/v1/admin/merchants")
        self.assertEqual(response.status_code, 200, response.content)
        row = next(
            item
            for item in response.json()["items"]
            if item["id"] == str(self.merchant.public_id)
        )
        self.assertNotIn("in_cooldown", row)
        self.assertNotIn("cooldown_until", row)
        self.assertNotIn("unsuspended_at", row)
