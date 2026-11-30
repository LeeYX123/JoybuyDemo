"""05 S2-01 / S2-02 / A2-02 / S2-05 / S2-06 / A2-14 / S2-03 / S2-04 服务端测试。

覆盖「资金 / 封店 / 钱包」这组需求不能被破坏的边界：
1. 发货前校验顺序 状态 → 封店 → 余额；失败不落任何副作用；
2. 封店禁发货、禁提现（提示文案原文照用）；
3. 店铺总收益只算【已完成】订单；
4. 资金明细把同一提现单的 −/+ 合并成一行，且分页按合并后的行计数；
5. 物流进度只允许单步正向推进；
6. 订单详情返回逐行明细 + 完整收货地址（空数据不报错）。
"""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from django.utils import timezone

from merchant_ops.models import MerchantWalletEntry, MerchantWithdrawal
from merchant_ops.services import (
    MerchantOpsError,
    advance_progress,
    complete_all_nodes,
    reserve_withdrawal,
    return_withdrawal,
    ship_merchant_order,
)
from merchant_ops.tests.test_admin_commerce import CommerceTestBase
from merchant_ops.tests.test_merchant_modules import MerchantModuleTestBase
from merchants.models import Merchant
from orders.models import MerchantOrder


class ShipGuardTests(MerchantModuleTestBase):
    """S2-01 / S2-02：发货前的三道校验与副作用为零。"""

    def _ship(self, order):
        return self.post(f"/api/v1/merchant/orders/{order.public_id}/ship", {})

    def test_insufficient_balance_keeps_everything_untouched(self):
        self.top_up("100.00")
        order = self.make_order(cost_total="200.00")
        response = self._ship(order)
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "INSUFFICIENT_WALLET_BALANCE")
        self.assertEqual(error["message"], "余额不足，无法发货")
        order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.PENDING)
        self.assertEqual(order.progress, -1)
        self.assertIsNone(order.shipped_at)
        self.assertEqual(order.tracking_reference, "")
        self.assertEqual(self.shop.wallet_balance, Decimal("100.00"))
        self.assertFalse(MerchantWalletEntry.objects.filter(order=order).exists())

    def test_zero_balance_cannot_ship(self):
        order = self.make_order(cost_total="20.00")
        response = self._ship(order)
        self.assertEqual(response.status_code, 400, response.content)
        order.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.PENDING)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("0.00"))

    def test_enough_balance_ships_and_writes_one_cost_entry(self):
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        response = self._ship(order)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.SHIPPED)
        self.assertEqual(order.progress, 0)
        self.assertIsNotNone(order.shipped_at)
        self.assertEqual(self.shop.wallet_balance, Decimal("80.00"))
        entry = MerchantWalletEntry.objects.filter(order=order).get()
        self.assertEqual(entry.amount, Decimal("-20.00"))
        self.assertEqual(entry.kind, MerchantWalletEntry.Kind.ORDER_SHIPPING)

    def test_suspension_wins_over_insufficient_balance(self):
        """校验顺序：封店提示优先于余额提示。"""
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
        )
        order = self.make_order(cost_total="200.00")
        response = self._ship(order)
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "MERCHANT_SUSPENDED")
        self.assertEqual(error["message"], "您当前店铺状态是已封店，无法发货，如需发货请联系客服。")

    def test_already_shipped_order_is_rejected_before_other_checks(self):
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        ship_merchant_order(order)
        response = self._ship(order)
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "ORDER_ALREADY_SHIPPED")

    def test_suspended_merchant_cannot_withdraw(self):
        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "100.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": "6222020200011112222", "holder": "张三"},
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "MERCHANT_SUSPENDED")
        self.assertEqual(error["message"], "您当前店铺状态是已封店，无法提现！")
        self.assertFalse(MerchantWithdrawal.objects.filter(merchant=self.shop).exists())

    def test_unsuspended_merchant_can_ship_again(self):
        """S2-02：解封后立即恢复可发货（24h 冷却只作用于自动封店判定）。"""
        from merchants.services import set_merchant_suspension

        self.top_up("100.00")
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
        )
        order = self.make_order(cost_total="20.00")
        self.assertEqual(self._ship(order).status_code, 400)

        set_merchant_suspension(self.shop, suspended=False)
        response = self._ship(order)
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.SHIPPED)

    def test_withdrawal_submitted_before_suspension_still_flows(self):
        """封店前已提交的提现不受影响（管理端仍能审核/打回）。"""
        self.top_up("500.00")
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=self.shop,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal("100.00"),
        )
        reserve_withdrawal(self.shop, withdrawal=withdrawal)
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
        )
        entry = return_withdrawal(withdrawal, reason="资料不符")
        withdrawal.refresh_from_db()
        self.assertTrue(withdrawal.returned)
        self.assertEqual(withdrawal.state, MerchantWithdrawal.State.REJECTED)
        self.assertIsNotNone(entry)


class WalletTotalsTests(MerchantModuleTestBase):
    """S2-06：店铺总收益只算【已完成】订单。"""

    def test_total_profit_counts_completed_orders_only(self):
        self.top_up("1000.00")
        in_flight = self.make_order(items_total="500.00", cost_total="200.00")
        ship_merchant_order(in_flight)
        done = self.make_order(items_total="300.00", cost_total="100.00")
        ship_merchant_order(done)
        complete_all_nodes(done)

        payload = self.get("/api/v1/merchant/wallet").json()
        # 只算已完成那单：300 − 100 = 200（在途的 500/200 不计）。
        self.assertEqual(payload["shipping_profit_total"], "200.00")
        self.assertEqual(payload["completed_profit_total"], "200.00")

        # 在途单完成后总收益变为 200 + (500 − 200) = 500。
        complete_all_nodes(in_flight)
        payload = self.get("/api/v1/merchant/wallet").json()
        self.assertEqual(payload["shipping_profit_total"], "500.00")


class LedgerMergeTests(MerchantModuleTestBase):
    """S2-05：提现申请与退回合并成一行，分页按合并后的行计数。"""

    def _make_returned_withdrawal(self, amount="100.00", *, fund=True):
        if fund:
            self.top_up("500.00")
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=self.shop,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal(amount),
        )
        reserve_withdrawal(self.shop, withdrawal=withdrawal)
        withdrawal.state = MerchantWithdrawal.State.FAILED
        withdrawal.save(update_fields=["state", "updated_at"])
        return_withdrawal(withdrawal, reason="银行账号不存在")
        withdrawal.refresh_from_db()
        return withdrawal

    def test_failed_withdrawal_merges_into_one_row(self):
        withdrawal = self._make_returned_withdrawal()
        payload = self.get("/api/v1/merchant/wallet/entries").json()
        rows = [
            row for row in payload["items"] if row["withdrawal_id"] == str(withdrawal.public_id)
        ]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["merged"])
        self.assertEqual(row["kind"], MerchantWalletEntry.Kind.WITHDRAWAL)
        self.assertEqual(row["kind_label"], "提现申请")
        self.assertEqual(row["amount"], "0.00")
        self.assertIn("已退回", row["amount_note"])
        self.assertEqual(row["state_label"], "转账失败")
        withdrawal_no = f"WD{withdrawal.created_at:%Y%m%d}{withdrawal.pk:06d}"
        self.assertEqual(row["serial"], withdrawal_no)
        self.assertEqual(row["withdrawal_no"], withdrawal_no)
        # 提现行不带子单号（X2-01 关联订单块按 merchant_order_no 判空）。
        self.assertIsNone(row["merchant_order_no"])
        self.assertEqual(row["status"], "FAILED")
        self.assertEqual(len(row["details"]), 2)
        self.assertEqual(
            sorted(detail["amount"] for detail in row["details"]), ["-100.00", "100.00"]
        )
        # 库里仍是两条（记账不动）。
        self.assertEqual(
            MerchantWalletEntry.objects.filter(withdrawal=withdrawal).count(),
            2,
        )

    def test_paid_withdrawal_stays_single_negative_row(self):
        self.top_up("500.00")
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=self.shop,
            method=MerchantWithdrawal.Method.BANK,
            amount=Decimal("50.00"),
            state=MerchantWithdrawal.State.PAID,
        )
        reserve_withdrawal(self.shop, withdrawal=withdrawal)
        payload = self.get("/api/v1/merchant/wallet/entries").json()
        row = next(
            item for item in payload["items"] if item["withdrawal_id"] == str(withdrawal.public_id)
        )
        self.assertFalse(row["merged"])
        self.assertEqual(row["amount"], "-50.00")
        self.assertEqual(row["state"], "PAID")
        self.assertEqual(row["state_label"], "已到账")
        self.assertEqual(len(row["details"]), 1)

    def test_pagination_counts_merged_rows(self):
        """合并后共 N 行时，total 与页内行数一致，同一单号不被拆到两页。"""
        # 直接给余额，避免多加一条充值流水干扰行数（本用例只验证合并后的行计数）。
        Merchant.objects.filter(pk=self.shop.pk).update(wallet_balance=Decimal("500.00"))
        self._make_returned_withdrawal(fund=False)
        for amount in ("10.00", "20.00", "30.00", "40.00"):
            self.top_up(amount)

        merged = self.get("/api/v1/merchant/wallet/entries?page_size=2").json()
        # 原始流水 5 条（−100 / +100 / 10 / 20 / 30 / 40 → 6 条，其中提现两条合并），
        # 先确认余额足够再提现，因此这里按实际条数断言。
        self.assertEqual(merged["total"], 5)
        self.assertEqual(len(merged["items"]), 2)

        seen = []
        second = self.get("/api/v1/merchant/wallet/entries?page_size=2&page=2").json()
        self.assertEqual(second["total"], 5)
        self.assertEqual(len(second["items"]), 2)
        third = self.get("/api/v1/merchant/wallet/entries?page_size=2&page=3").json()
        self.assertEqual(len(third["items"]), 1)
        self.assertFalse(third["has_next"])

        seen.extend(
            item["withdrawal_id"] for item in merged["items"] + second["items"] + third["items"]
        )
        withdrawn = [value for value in seen if value is not None]
        self.assertEqual(len(withdrawn), len(set(withdrawn)))

    def test_order_entries_expose_child_order_no(self):
        """X2-01：订单类流水行带子单号（MerchantOrder.public_id），提现行不带。"""
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        ship_merchant_order(order)
        rows = self.get("/api/v1/merchant/wallet/entries").json()["items"]
        row = next(item for item in rows if item["merchant_order_no"])
        self.assertEqual(row["merchant_order_no"], str(order.public_id))
        self.assertEqual(row["merchant_order_id"], str(order.public_id))
        self.assertIsNone(row["withdrawal_no"])
        self.assertEqual(row["status"], row["state"])

    def test_export_keeps_raw_entries(self):
        withdrawal = self._make_returned_withdrawal()
        response = self.get("/api/v1/merchant/wallet/entries/export")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertEqual(
            MerchantWalletEntry.objects.filter(withdrawal=withdrawal).count(),
            2,
        )
        self.assertIn("-100.00", body)
        self.assertIn("100.00", body)


class AdvanceProgressTests(MerchantModuleTestBase):
    """A2-14：服务层只允许单步正向推进。"""

    def _shipped(self):
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        return ship_merchant_order(order)

    def test_single_step_forward_is_allowed(self):
        order = self._shipped()
        advanced = advance_progress(order, node_index=1)
        self.assertEqual(advanced.progress, 1)

    def test_skip_is_rejected(self):
        order = self._shipped()
        with self.assertRaises(MerchantOpsError) as ctx:
            advance_progress(order, node_index=3)
        self.assertEqual(ctx.exception.code, "NODE_SKIP")
        order.refresh_from_db()
        self.assertEqual(order.progress, 0)

    def test_backwards_is_rejected(self):
        order = self._shipped()
        advance_progress(order, node_index=1)
        advance_progress(order, node_index=2)
        with self.assertRaises(MerchantOpsError) as ctx:
            advance_progress(order, node_index=1)
        self.assertEqual(ctx.exception.code, "NODE_NOT_FORWARD")
        order.refresh_from_db()
        self.assertEqual(order.progress, 2)

    def test_repeated_target_is_reported_as_stale(self):
        order = self._shipped()
        advance_progress(order, node_index=1)
        with self.assertRaises(MerchantOpsError) as ctx:
            advance_progress(order, node_index=1)
        self.assertEqual(ctx.exception.code, "ORDER_PROGRESS_CHANGED")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.message, "订单进度已变更，请刷新后重试")

    def test_unshipped_order_cannot_advance(self):
        order = self.make_order()
        with self.assertRaises(MerchantOpsError) as ctx:
            advance_progress(order, node_index=1)
        self.assertEqual(ctx.exception.code, "ORDER_NOT_SHIPPED")


class OrderDetailPayloadTests(MerchantModuleTestBase):
    """S2-03 / S2-04：详情返回逐行明细与完整收货地址。"""

    def test_detail_returns_every_item_with_image_and_spec(self):
        order = self.make_order()
        second = self.make_order()
        # 同一父单下再加一个明细行（3 个商品就 3 行）。
        from orders.models import OrderItem

        first_item = order.items.first()
        OrderItem.objects.create(
            order=order.order,
            merchant_order=order,
            offer=first_item.offer,
            spu_public_id=first_item.spu_public_id,
            title="第二个商品",
            quantity=1,
            unit_price=Decimal("20.00"),
            unit_cost=Decimal("10.00"),
            currency="GBP",
        )
        payload = self.get(f"/api/v1/merchant/orders/{order.public_id}").json()["order"]
        self.assertEqual(len(payload["items"]), 2)
        for row in payload["items"]:
            for key in (
                "title",
                "specification",
                "image_url",
                "quantity",
                "unit_price",
                "amount",
            ):
                self.assertIn(key, row)
        self.assertEqual(payload["items_amount_total"], "60.00")
        self.assertEqual(second.status, MerchantOrder.Status.PENDING)

    def test_detail_address_and_recipient_come_from_shipping_snapshot(self):
        order = self.make_order()
        order.order.shipping_address = {
            "full_name": "张三",
            "phone": "+447700900123",
            "line1": "221B Baker Street",
            "line2": "Flat 2",
            "city": "London",
            "county": "Greater London",
            "postcode": "NW1 6XE",
            "country_code": "GB",
        }
        order.order.save(update_fields=["shipping_address"])
        payload = self.get(f"/api/v1/merchant/orders/{order.public_id}").json()["order"]
        self.assertEqual(payload["recipient_name"], "张三")
        self.assertEqual(payload["recipient_phone"], "+447700900123")
        self.assertIn("221B Baker Street", payload["recipient_address"])
        self.assertEqual(payload["shipping_address"]["postcode"], "NW1 6XE")

    def test_empty_address_returns_blank_values_without_error(self):
        """一键下单产生的空地址单：返回空串/null，不报错（前端显示「未填写」）。"""
        order = self.make_order()
        order.order.shipping_address = {}
        order.order.save(update_fields=["shipping_address"])
        response = self.get(f"/api/v1/merchant/orders/{order.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["order"]
        self.assertEqual(payload["recipient_name"], "")
        self.assertEqual(payload["recipient_address"], "")
        self.assertEqual(
            payload["shipping_address"],
            {
                "full_name": "",
                "phone": "",
                "line1": "",
                "line2": "",
                "city": "",
                "county": "",
                "postcode": "",
                "country_code": "",
            },
        )


class CooldownAdminApiTests(CommerceTestBase):
    """A2-01：冷却期内保存「未发货自动封店天数」不触发即时封店。"""

    def _make_overdue_order(self, *, days_ago=5):
        from datetime import timedelta

        from orders.models import Order

        order = self.make_merchant_order()
        created = timezone.now() - timedelta(days=days_ago)
        MerchantOrder.objects.filter(pk=order.pk).update(created_at=created)
        Order.objects.filter(pk=order.order_id).update(status=Order.Status.PAID)
        Merchant.objects.filter(pk=self.merchant.pk).update(
            ban_after_days=4,
            admission_approved=True,
            deposit_initial_paid=True,
        )
        return order

    def test_saving_ban_days_within_cooldown_does_not_suspend(self):
        self._make_overdue_order()
        Merchant.objects.filter(pk=self.merchant.pk).update(
            unsuspended_at=timezone.now(),
        )
        response = self.patch_json(
            f"/api/v1/admin/merchants/{self.merchant.public_id}",
            {"ban_after_days": 1, "confirm_suspend": True},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.ACTIVE)
        self.assertEqual(self.merchant.ban_after_days, 1)

    def test_saving_ban_days_without_cooldown_still_suspends(self):
        self._make_overdue_order()
        response = self.patch_json(
            f"/api/v1/admin/merchants/{self.merchant.public_id}",
            {"ban_after_days": 1, "confirm_suspend": True},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.SUSPENDED)

    def test_patch_payload_exposes_readonly_cooldown_fields(self):
        """2026-12-01 起口径变更：**详情**返回冷却三字段（只读），列表仍不展示。"""

        unsuspended = timezone.now().replace(microsecond=0)
        Merchant.objects.filter(pk=self.merchant.pk).update(unsuspended_at=unsuspended)
        response = self.client.get(f"/api/v1/admin/merchants/{self.merchant.public_id}")
        merchant = json.loads(response.content)["merchant"]
        self.assertTrue(merchant["in_cooldown"])
        self.assertEqual(
            datetime.fromisoformat(merchant["unsuspended_at"]),
            unsuspended.astimezone(timezone.get_current_timezone()),
        )
        self.assertEqual(
            datetime.fromisoformat(merchant["cooldown_until"]),
            (unsuspended + timedelta(hours=24)).astimezone(timezone.get_current_timezone()),
        )

        listed = self.client.get("/api/v1/admin/merchants")
        self.assertEqual(listed.status_code, 200, listed.content)
        for row in json.loads(listed.content)["items"]:
            self.assertNotIn("unsuspended_at", row)
            self.assertNotIn("cooldown_until", row)
            self.assertNotIn("in_cooldown", row)


class BuyerLedgerChildOrderNoTests(CommerceTestBase):
    """X2-01：管理端买家详情流水带子订单号（唯一才给，多子单/无订单给 null）。"""

    def setUp(self):
        super().setUp()
        # 买家详情接口要 buyers.manage / buyers.view，CommerceTestBase 的默认
        # 权限集里没有这两项，这里换一个带权限的运营账号。
        from accounts_staff.services import create_staff_session

        buyer_staff = self._make_staff(
            ("buyers.manage", "buyers.view", "whitelist.view"),
            email="buyer-ledger@joybuy.test",
        )
        token, _session = create_staff_session(
            staff=buyer_staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token

    def _ledger(self, account):
        response = self.client.get(f"/api/v1/admin/buyers/accounts/{account.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["buyer"]["ledger"]

    def test_single_child_order_exposes_child_order_no(self):
        merchant_order = self.make_merchant_order()
        from accounts_buyers.models import BuyerWalletEntry

        account = merchant_order.order.account
        BuyerWalletEntry.objects.create(
            account=account,
            kind=BuyerWalletEntry.Kind.PURCHASE,
            amount=Decimal("-20.00"),
            order=merchant_order.order,
            occurred_at=timezone.now(),
        )
        row = self._ledger(account)[0]
        self.assertEqual(row["merchant_order_no"], str(merchant_order.public_id))
        self.assertEqual(row["merchant_order_id"], str(merchant_order.public_id))

    def test_multiple_child_orders_return_null(self):
        """父单拆成两个子单时不做猜测：两张流水行都返回 null（不回退父单号）。"""
        from orders.models import MerchantOrder

        merchant_order = self.make_merchant_order()
        parent = merchant_order.order
        other_merchant = Merchant.objects.create(
            slug="buyer-ledger-other",
            display_name="别家店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
        )
        MerchantOrder.objects.create(
            order=parent,
            merchant=other_merchant,
            currency=self.currency.code,
            items_total=Decimal("20.00"),
            cost_total=Decimal("10.00"),
        )
        from accounts_buyers.models import BuyerWalletEntry

        BuyerWalletEntry.objects.create(
            account=parent.account,
            kind=BuyerWalletEntry.Kind.PURCHASE,
            amount=Decimal("-20.00"),
            order=parent,
            occurred_at=timezone.now(),
        )
        row = self._ledger(parent.account)[0]
        self.assertIsNone(row["merchant_order_no"])
        self.assertIsNone(row["merchant_order_id"])
        self.assertEqual(row["order_id"], str(parent.public_id))

    def test_entry_without_order_returns_null(self):
        from accounts_buyers.models import BuyerAccount

        account = BuyerAccount.objects.create(email="no-order@joybuy.test", password="x")
        from accounts_buyers.models import BuyerWalletEntry

        BuyerWalletEntry.objects.create(
            account=account,
            kind=BuyerWalletEntry.Kind.RECHARGE,
            amount=Decimal("100.00"),
            occurred_at=timezone.now(),
        )
        row = self._ledger(account)[0]
        self.assertIsNone(row["merchant_order_no"])
        self.assertIsNone(row["order_id"])
