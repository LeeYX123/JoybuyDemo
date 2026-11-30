"""资金流水行的 ``reason`` 字段（2026-12-01，商家端缺陷修复）。

缺陷：商家端资金明细把内部备注 ``note``（如「提现申请 8D772880 占用余额」）当成
「原因」渲染，商家看不到真正的打回 / 转账失败原因。

本文件锁死新口径：
- 提现行 ``reason`` = 提现单的 ``MerchantWithdrawal.reason``；
- 打回（REJECTED）与转账失败（FAILED）都有值；
- 充值 / 余额调整等非提现行 ``reason`` 恒为空串（不回落 note）；
- 同一提现单 −/+ 合并出来的那一行也带同一个 ``reason``。
"""

from decimal import Decimal

from merchant_ops.models import MerchantWalletEntry, MerchantWithdrawal
from merchant_ops.services import record_wallet_entry, reserve_withdrawal, return_withdrawal
from merchant_ops.tests.test_merchant_modules import MerchantModuleTestBase


class WalletLedgerReasonTests(MerchantModuleTestBase):
    def _make_withdrawal(self, *, state, reason="", amount="100.00"):
        self.top_up("500.00")
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=self.shop,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal(amount),
        )
        reserve_withdrawal(self.shop, withdrawal=withdrawal)
        if state == MerchantWithdrawal.State.REJECTED:
            return_withdrawal(withdrawal, reason=reason)
        elif state == MerchantWithdrawal.State.FAILED:
            withdrawal.state = MerchantWithdrawal.State.FAILED
            withdrawal.save(update_fields=["state", "updated_at"])
            return_withdrawal(withdrawal, reason=reason)
        else:
            withdrawal.state = state
            withdrawal.reason = reason
            withdrawal.save(update_fields=["state", "reason", "updated_at"])
        withdrawal.refresh_from_db()
        return withdrawal

    def _rows(self):
        response = self.get("/api/v1/merchant/wallet/entries")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["items"]

    def _withdrawal_row(self, withdrawal):
        rows = [row for row in self._rows() if row["withdrawal_id"] == str(withdrawal.public_id)]
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_rejected_withdrawal_row_carries_reason(self):
        withdrawal = self._make_withdrawal(
            state=MerchantWithdrawal.State.REJECTED, reason="资料不符"
        )

        row = self._withdrawal_row(withdrawal)

        # 打回会同时产生「退回 +金额」流水 → 展示层合并成一行，原因仍在合并行上。
        self.assertTrue(row["merged"])
        self.assertEqual(row["status"], "REJECTED")
        self.assertEqual(row["reason"], "资料不符")
        # 不能拿 note 顶替原因（note 是内部备注）。
        self.assertNotEqual(row["reason"], row["note"])

    def test_failed_transfer_row_carries_reason(self):
        withdrawal = self._make_withdrawal(
            state=MerchantWithdrawal.State.FAILED, reason="银行账号不存在"
        )

        row = self._withdrawal_row(withdrawal)

        self.assertTrue(row["merged"])
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(row["reason"], "银行账号不存在")
        self.assertIn("已退回", row["amount_note"])

    def test_pending_withdrawal_row_has_empty_reason(self):
        withdrawal = self._make_withdrawal(state=MerchantWithdrawal.State.PENDING)

        row = self._withdrawal_row(withdrawal)

        self.assertEqual(row["reason"], "")
        # note 仍是流水备注（2026-12-01 起为白话文案「提现申请，暂时冻结该金额」），
        # 但绝不会被当成「原因」回落到 reason。
        self.assertIn("提现申请", row["note"])

    def test_recharge_and_adjustment_rows_have_empty_reason(self):
        recharge = record_wallet_entry(
            merchant_id=self.shop.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("100.00"),
            idempotency_key="reason-test-recharge",
            note="充值到账",
        )
        adjustment = record_wallet_entry(
            merchant_id=self.shop.pk,
            kind=MerchantWalletEntry.Kind.ADJUSTMENT,
            amount=Decimal("-10.00"),
            idempotency_key="reason-test-adjust",
            note="人工调整：扣除误充值",
        )

        rows = {row["id"]: row for row in self._rows()}

        self.assertEqual(rows[str(recharge.public_id)]["reason"], "")
        self.assertEqual(rows[str(recharge.public_id)]["note"], "充值到账")
        self.assertEqual(rows[str(adjustment.public_id)]["reason"], "")
        self.assertEqual(rows[str(adjustment.public_id)]["note"], "人工调整：扣除误充值")
