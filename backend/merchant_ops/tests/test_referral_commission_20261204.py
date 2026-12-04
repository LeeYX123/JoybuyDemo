"""2026-12-04 推荐返佣细则（docs/25-推荐返佣活动细则.md）针对性单测。

覆盖：计佣口径（items_total + settled_at）、左闭右开档位与跳档回头算、
ACCRUING 实时累计、月末转 PENDING_PAY、幂等/已发放不动、订单级明细合计、
valid_months 超期、存量就地重算、定时核算命令。
"""

import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from merchant_ops.models import MerchantReferral, ReferralCommission, ReferralProgram
from merchant_ops.services import (
    _month_bounds,
    calculate_commissions,
    completed_order_counts_by_period,
    completed_orders_by_period,
    current_period,
    order_detail_row,
    pay_commission,
    previous_period,
    recalculate_commission,
    refresh_current_accruals,
    resolve_tier_rate,
)
from merchant_ops.tests.test_admin_commerce import CommerceTestBase
from merchant_ops.tests.test_merchant_modules import MerchantModuleTestBase
from merchants.models import Merchant
from offers.models import Currency
from orders.models import MerchantOrder, Order


def _month_start(period):
    return _month_bounds(period)[0]


def _mid_month(period, day=10):
    return _month_bounds(period)[0] + timedelta(days=day - 1)


class ReferralCommissionRuleTests(TestCase):
    def setUp(self):
        self.program = ReferralProgram.load()
        self.program.tiers = [
            {"min": "0", "rate": "1"},
            {"min": "10000", "rate": "2"},
            {"min": "50000", "rate": "3"},
        ]
        self.program.valid_months = 12
        self.program.save()
        self.referrer = Merchant.objects.create(
            slug="rule-referrer", display_name="推荐人", onboarding_status="ACTIVE"
        )
        self.referee = Merchant.objects.create(
            slug="rule-referee", display_name="被邀请店", onboarding_status="ACTIVE"
        )
        Merchant.objects.filter(pk=self.referee.pk).update(
            created_at=timezone.now() - timedelta(days=90)
        )
        self.referee.refresh_from_db()
        self.referral = MerchantReferral.objects.create(
            referrer=self.referrer, referee=self.referee, code_used="MREF00001"
        )
        self.currency = Currency.objects.get(code="GBP")
        self.period = previous_period()

    def _make_order(self, items, *, settled_at, status=MerchantOrder.Status.COMPLETED, cost="0"):
        buyer, _ = BuyerAccount.objects.get_or_create(
            email="rule-buyer@joybuy.test", defaults={"password": "x", "status": "ACTIVE"}
        )
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal(items),
            shipping_cost=Decimal("0.00"),
            total=Decimal(items),
            shipping_address={"region": "London"},
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        return MerchantOrder.objects.create(
            order=order,
            merchant=self.referee,
            currency="GBP",
            items_total=Decimal(items),
            cost_total=Decimal(cost),
            status=status,
            settled=status == MerchantOrder.Status.COMPLETED,
            settled_at=settled_at,
            progress=7 if status == MerchantOrder.Status.COMPLETED else -1,
        )

    def test_basis_is_items_total_and_settlement_month(self):
        start = _month_start(self.period)
        # 计入：本月完成，售价 200 / 成本 150 → 基数 200
        self._make_order("200.00", settled_at=start + timedelta(days=3), cost="150.00")
        # 排除：完成时间在上上个月（发货时间不参与归月）
        self._make_order("500.00", settled_at=start - timedelta(days=5))
        # 排除：未完成（PENDING），即使 settled_at 落在本月
        self._make_order(
            "700.00", settled_at=start + timedelta(days=4), status=MerchantOrder.Status.PENDING
        )
        # 排除：完成在下个月
        self._make_order("900.00", settled_at=start + timedelta(days=40))

        created = calculate_commissions(self.period)
        self.assertEqual(len(created), 1)
        commission = ReferralCommission.objects.get()
        self.assertEqual(commission.shipped_amount, Decimal("200.00"))
        self.assertEqual(commission.rate, Decimal("1.000"))
        self.assertEqual(commission.amount, Decimal("2.00"))
        self.assertEqual(commission.state, ReferralCommission.State.PENDING_PAY)
        self.assertIsNotNone(commission.calculated_at)

    def test_tier_boundaries_are_left_closed_right_open(self):
        self.assertEqual(resolve_tier_rate(self.program, Decimal("9999.99")), Decimal("1"))
        self.assertEqual(resolve_tier_rate(self.program, Decimal("10000")), Decimal("2"))
        self.assertEqual(resolve_tier_rate(self.program, Decimal("49999.99")), Decimal("2"))
        self.assertEqual(resolve_tier_rate(self.program, Decimal("50000")), Decimal("3"))

    def test_accruing_refresh_tracks_jump_across_tiers_same_row(self):
        now = _mid_month(self.period)
        self._make_order("9999.99", settled_at=now)
        rows = refresh_current_accruals(referrer=self.referrer, now=now)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        public_id = row.public_id
        self.assertEqual(row.state, ReferralCommission.State.ACCRUING)
        self.assertEqual(row.shipped_amount, Decimal("9999.99"))
        self.assertEqual(row.rate, Decimal("1.000"))
        self.assertEqual(row.amount, Decimal("100.00"))  # 99.9999 → 四舍五入 2 位

        # 再补 0.01 → 突破 10,000：整月总额（含此前订单）一起按 2% 重算
        self._make_order("0.01", settled_at=now)
        rows = refresh_current_accruals(referrer=self.referrer, now=now)
        self.assertEqual(len(rows), 1)
        row = ReferralCommission.objects.get()
        self.assertEqual(row.public_id, public_id)
        self.assertEqual(row.shipped_amount, Decimal("10000.00"))
        self.assertEqual(row.rate, Decimal("2.000"))
        self.assertEqual(row.amount, Decimal("200.00"))
        self.assertEqual(row.state, ReferralCommission.State.ACCRUING)
        self.assertIsNone(row.calculated_at)

    def test_completed_order_refreshes_accruing_immediately(self):
        now = _mid_month(self.period)
        order = self._make_order("12000.00", settled_at=now)
        self.assertEqual(ReferralCommission.objects.count(), 0)
        from merchant_ops.services import sync_referral_accrual_for_order

        sync_referral_accrual_for_order(order, now=now)
        row = ReferralCommission.objects.get()
        self.assertEqual(row.state, ReferralCommission.State.ACCRUING)
        self.assertEqual(row.amount, Decimal("240.00"))

    def test_month_end_close_is_idempotent_and_preserves_paid(self):
        now = _mid_month(self.period)
        self._make_order("12000.00", settled_at=now)
        refresh_current_accruals(referrer=self.referrer, now=now)

        first = calculate_commissions(self.period)
        second = calculate_commissions(self.period)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        row = ReferralCommission.objects.get()
        self.assertEqual(row.state, ReferralCommission.State.PENDING_PAY)
        self.assertEqual(row.amount, Decimal("240.00"))
        self.assertIsNotNone(row.calculated_at)

        pay_commission(row)
        row.refresh_from_db()
        self.assertEqual(row.state, ReferralCommission.State.PAID)
        paid_amount = row.amount

        # 已发放后补单再核算：记录金额/状态都不动
        self._make_order("30000.00", settled_at=now)
        refresh_current_accruals(referrer=self.referrer, now=now)
        calculate_commissions(self.period)
        row.refresh_from_db()
        self.assertEqual(row.state, ReferralCommission.State.PAID)
        self.assertEqual(row.amount, paid_amount)
        self.assertEqual(row.shipped_amount, Decimal("12000.00"))
        self.assertEqual(ReferralCommission.objects.count(), 1)

    def test_zero_amount_records_are_removed_not_payable(self):
        """0 元记录不会留下可点的【发放】：核算/实时刷新都会清理未发放的 0 元行。"""

        legacy = ReferralCommission.objects.create(
            referral=self.referral,
            period=self.period,
            shipped_amount=Decimal("12000.00"),
            rate=Decimal("1.000"),
            amount=Decimal("120.00"),
            state=ReferralCommission.State.PENDING_PAY,
        )
        calculate_commissions(self.period)
        self.assertFalse(ReferralCommission.objects.filter(pk=legacy.pk).exists())

        zero_accruing = ReferralCommission.objects.create(
            referral=self.referral,
            period=self.period,
            shipped_amount=Decimal("0.00"),
            rate=Decimal("0.000"),
            amount=Decimal("0.00"),
            state=ReferralCommission.State.ACCRUING,
        )
        refresh_current_accruals(referrer=self.referrer, now=_mid_month(self.period))
        self.assertFalse(ReferralCommission.objects.filter(pk=zero_accruing.pk).exists())
        self.assertEqual(ReferralCommission.objects.count(), 0)

    def test_valid_months_expired_referee_not_counted(self):
        # 入驻 13 个月前 → 超过默认 12 个月有效期，不再计佣
        Merchant.objects.filter(pk=self.referee.pk).update(
            created_at=_month_start(self.period) - timedelta(days=400)
        )
        self._make_order("12000.00", settled_at=_mid_month(self.period))
        self.assertEqual(calculate_commissions(self.period), [])
        self.assertEqual(ReferralCommission.objects.count(), 0)

        rows = refresh_current_accruals(referrer=self.referrer, now=_mid_month(self.period))
        self.assertEqual(rows, [])

    def test_order_level_detail_contribution_sums_to_amount(self):
        start = _month_start(self.period)
        for index, items in enumerate(("1000.00", "2000.00", "3000.00")):
            self._make_order(items, settled_at=start + timedelta(days=index + 1))
        calculate_commissions(self.period)
        row = ReferralCommission.objects.get()
        self.assertEqual(row.amount, Decimal("60.00"))

        grouped = completed_orders_by_period([self.referee.pk], [self.period])
        orders = grouped[(self.period, self.referee.pk)]
        self.assertEqual(len(orders), 3)
        details = [order_detail_row(order, row.rate) for order in orders]
        contribution_total = sum(Decimal(item["contribution"]) for item in details)
        self.assertEqual(contribution_total, row.amount)
        self.assertEqual(details[0]["order_public_id"], orders[0].public_id)
        self.assertEqual(details[0]["rate"], "1")
        self.assertEqual(details[0]["items_total"], "1000.00")
        self.assertEqual(details[0]["contribution"], "10.00")

        counts = completed_order_counts_by_period([self.referee.pk], [self.period])
        self.assertEqual(counts[(self.period, self.referee.pk)], 3)

    def test_recalculate_existing_record_in_place(self):
        start = _month_start(self.period)
        self._make_order("80.67", settled_at=start + timedelta(days=2))
        legacy = ReferralCommission.objects.create(
            referral=self.referral,
            period=self.period,
            shipped_amount=Decimal("12000.00"),
            rate=Decimal("1.000"),
            amount=Decimal("120.00"),
            state=ReferralCommission.State.PENDING_PAY,
        )
        public_id = legacy.public_id
        preview = recalculate_commission(legacy)
        legacy.refresh_from_db()
        self.assertEqual(legacy.shipped_amount, Decimal("12000.00"))
        self.assertEqual(preview["before"]["amount"], "120.00")
        self.assertEqual(preview["after"]["shipped_amount"], "80.67")
        self.assertEqual(preview["after"]["amount"], "0.81")
        self.assertEqual(preview["after"]["order_count"], 1)

        recalculate_commission(legacy, apply=True)
        legacy.refresh_from_db()
        self.assertEqual(legacy.public_id, public_id)
        self.assertEqual(legacy.shipped_amount, Decimal("80.67"))
        self.assertEqual(legacy.rate, Decimal("1.000"))
        self.assertEqual(legacy.amount, Decimal("0.81"))
        self.assertEqual(legacy.state, ReferralCommission.State.PENDING_PAY)

    def test_run_referral_sweep_command(self):
        self._make_order("12000.00", settled_at=_mid_month(self.period))
        out = StringIO()
        call_command("run_referral_sweep", period=self.period, stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["period"], self.period)
        self.assertEqual(payload["count"], 1)
        row = ReferralCommission.objects.get()
        self.assertEqual(row.state, ReferralCommission.State.PENDING_PAY)

        dry_out = StringIO()
        call_command("run_referral_sweep", period=self.period, dry_run=True, stdout=dry_out)
        dry_payload = json.loads(dry_out.getvalue())
        self.assertTrue(dry_payload["dry_run"])
        self.assertEqual(dry_payload["count"], 1)
        self.assertEqual(dry_payload["items"][0]["amount"], "240.00")


class ReferralAdminApiTests(CommerceTestBase):
    """管理端：记录列表（ACCRUING/字段）与订单级明细接口。"""

    def setUp(self):
        super().setUp()
        self.referrer = self.merchant
        self.referee = Merchant.objects.create(
            slug="api-referee", display_name="API 被邀请店", onboarding_status="ACTIVE"
        )
        Merchant.objects.filter(pk=self.referee.pk).update(
            created_at=timezone.now() - timedelta(days=60)
        )
        self.referee.refresh_from_db()
        self.referral = MerchantReferral.objects.create(
            referrer=self.referrer, referee=self.referee, code_used=self.referrer.referral_code
        )

    def _make_order(self, items, *, settled_at, status=MerchantOrder.Status.COMPLETED):
        buyer, _ = BuyerAccount.objects.get_or_create(
            email="api-buyer@joybuy.test", defaults={"password": "x", "status": "ACTIVE"}
        )
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal(items),
            shipping_cost=Decimal("0.00"),
            total=Decimal(items),
            shipping_address={"region": "London"},
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        return MerchantOrder.objects.create(
            order=order,
            merchant=self.referee,
            currency=self.currency.code,
            items_total=Decimal(items),
            cost_total=Decimal("0.00"),
            status=status,
            settled=status == MerchantOrder.Status.COMPLETED,
            settled_at=settled_at,
            progress=7 if status == MerchantOrder.Status.COMPLETED else -1,
        )

    def test_admin_orders_endpoint_matches_record_amount(self):
        period = current_period()
        for index, items in enumerate(("1000.00", "2000.00", "3000.00")):
            self._make_order(items, settled_at=timezone.now() - timedelta(minutes=10 - index))
        calculate_commissions(period)
        commission = ReferralCommission.objects.get()

        response = self.client.get(
            f"/api/v1/admin/referrals/commissions/{commission.public_id}/orders"
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["order_count"], 3)
        self.assertEqual(payload["amount"], "60.00")
        self.assertEqual(payload["items_total"], "6000.00")
        self.assertEqual(payload["contribution_total"], "60.00")
        self.assertEqual(payload["rounding_diff"], "0.00")
        self.assertEqual(len(payload["orders"]), 3)
        row = payload["orders"][0]
        self.assertTrue(row["order_public_id"].startswith("JYO"))
        self.assertEqual(row["items_total"], "1000.00")
        self.assertEqual(row["rate"], "1")
        self.assertEqual(row["contribution"], "10.00")
        self.assertEqual(
            sum(Decimal(item["contribution"]) for item in payload["orders"]),
            Decimal("60.00"),
        )

    def test_admin_list_supports_accruing_filter_and_new_fields(self):
        self._make_order("12000.00", settled_at=timezone.now())
        response = self.client.get("/api/v1/admin/referrals/commissions?state=ACCRUING")
        self.assertEqual(response.status_code, 200, response.content)
        items = response.json()["items"]
        self.assertEqual(len(items), 1, items)
        row = items[0]
        self.assertEqual(row["state"], "ACCRUING")
        self.assertEqual(row["state_label"], "累计中")
        self.assertEqual(row["tier_label"], "10,000–49,999 · 2%")
        self.assertEqual(row["order_count"], 1)
        # shipped_amount 字段名保留，但语义已是订单金额合计。
        self.assertEqual(row["shipped_amount"], "12000.00")
        self.assertEqual(row["amount"], "240.00")
        self.assertEqual(row["rate"], "2")


    def _make_commission(self, referral, period, *, state, shipped="1000.00", amount="10.00"):
        return ReferralCommission.objects.create(
            referral=referral,
            period=period,
            shipped_amount=Decimal(shipped),
            rate=Decimal("1"),
            amount=Decimal(amount),
            state=state,
        )

    def test_list_search_matches_referee_and_referrer(self):
        """A1：q 同时匹配被邀请商家与推荐人；商家编号精确命中排最前。"""
        own = self._make_commission(
            self.referral, "2025-11", state=ReferralCommission.State.PAID
        )
        other_referrer = Merchant.objects.create(
            slug="api-other-referrer", display_name="别的推荐人", onboarding_status="ACTIVE"
        )
        other_referee = Merchant.objects.create(
            slug="api-other-referee", display_name="另一被邀请店", onboarding_status="ACTIVE"
        )
        other_referral = MerchantReferral.objects.create(
            referrer=other_referrer,
            referee=other_referee,
            code_used=other_referrer.referral_code or "000000",
        )
        other = self._make_commission(
            other_referral, "2025-11", state=ReferralCommission.State.PENDING_PAY
        )

        # 按被邀请商家编号精确命中
        payload = self.client.get(
            f"/api/v1/admin/referrals/commissions?q={self.referee.public_id}"
        ).json()
        self.assertEqual([row["id"] for row in payload["items"]], [str(own.public_id)])

        # 按推荐人店铺名模糊命中
        payload = self.client.get(
            f"/api/v1/admin/referrals/commissions?q={other_referrer.display_name}"
        ).json()
        self.assertEqual([row["id"] for row in payload["items"]], [str(other.public_id)])

        # 同时命中两类（两个被邀请商家名都含「被邀请店」）
        payload = self.client.get("/api/v1/admin/referrals/commissions?q=被邀请店").json()
        self.assertEqual(
            {row["id"] for row in payload["items"]},
            {str(own.public_id), str(other.public_id)},
        )

        # 精确优先：再建一个「被邀请商家名里含推荐人编号」的模糊行，
        # 按推荐人编号搜索时，编号精确命中的记录必须排第一。
        fuzzy_referee = Merchant.objects.create(
            slug="api-fuzzy-referee",
            display_name=f"模糊店{other_referrer.public_id}",
            onboarding_status="ACTIVE",
        )
        fuzzy_referral = MerchantReferral.objects.create(
            referrer=other_referrer,
            referee=fuzzy_referee,
            code_used=other_referrer.referral_code or "000000",
        )
        fuzzy = self._make_commission(
            fuzzy_referral, "2025-10", state=ReferralCommission.State.PENDING_PAY
        )
        payload = self.client.get(
            f"/api/v1/admin/referrals/commissions?q={other_referrer.public_id}"
        ).json()
        self.assertEqual(payload["items"][0]["id"], str(other.public_id))
        self.assertIn(str(fuzzy.public_id), {row["id"] for row in payload["items"]})

        # 空 q 行为不变（不带任何搜索条件）
        everything = self.client.get("/api/v1/admin/referrals/commissions?q=").json()
        self.assertEqual(everything["total"], 3)


class ReferralMerchantApiTests(MerchantModuleTestBase):
    """商家端：本月概览 + 月度列表状态字段 + 订单级明细。"""

    def setUp(self):
        super().setUp()
        self.referee = Merchant.objects.create(
            slug="merchant-view-referee",
            display_name="商家端被邀请店",
            onboarding_status="ACTIVE",
        )
        Merchant.objects.filter(pk=self.referee.pk).update(
            created_at=timezone.now() - timedelta(days=60)
        )
        self.referee.refresh_from_db()
        MerchantReferral.objects.create(
            referrer=self.shop, referee=self.referee, code_used=self.shop.referral_code
        )

    def _make_order(self, items, *, settled_at, status=MerchantOrder.Status.COMPLETED):
        buyer, _ = BuyerAccount.objects.get_or_create(
            email="merchant-view-buyer@joybuy.test",
            defaults={"password": "x", "status": "ACTIVE"},
        )
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal(items),
            shipping_cost=Decimal("0.00"),
            total=Decimal(items),
            shipping_address={"region": "London"},
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        return MerchantOrder.objects.create(
            order=order,
            merchant=self.referee,
            currency="GBP",
            items_total=Decimal(items),
            cost_total=Decimal("0.00"),
            status=status,
            settled=status == MerchantOrder.Status.COMPLETED,
            settled_at=settled_at,
            progress=7 if status == MerchantOrder.Status.COMPLETED else -1,
        )

    def test_current_month_and_order_details(self):
        self._make_order("12000.00", settled_at=timezone.now())
        self._make_order("5000.00", settled_at=timezone.now(), status=MerchantOrder.Status.PENDING)
        response = self.get("/api/v1/merchant/referral")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()

        month = payload["current_month"]
        self.assertEqual(month["period"], current_period())
        self.assertEqual(month["accrued_total"], "12000.00")
        self.assertEqual(month["tier_label"], "10,000–49,999 · 2%")
        self.assertEqual(month["estimated_amount"], "240.00")
        self.assertEqual(month["order_count"], 1)

        commission = payload["commissions"][0]
        self.assertEqual(commission["state"], "ACCRUING")
        self.assertEqual(commission["state_label"], "累计中")
        self.assertEqual(commission["tier_label"], "10,000–49,999 · 2%")
        self.assertEqual(commission["order_count"], 1)
        self.assertEqual(commission["rate"], "2")

        self.assertEqual(len(payload["order_details"]), 1)
        group = payload["order_details"][0]
        self.assertEqual(group["period"], current_period())
        self.assertEqual(group["referee"]["name"], "商家端被邀请店")
        self.assertEqual(group["order_count"], 1)
        self.assertEqual(group["orders"][0]["contribution"], "240.00")
        self.assertEqual(group["orders"][0]["rate"], "2")

    def test_history_contains_only_paid_aggregated_by_period(self):
        """M3：history 只含 PAID，按 period 汇总，月份倒序最多 12 行。"""
        referral = MerchantReferral.objects.get(referee=self.referee)
        second = Merchant.objects.create(
            slug="merchant-view-referee-2", display_name="第二被邀请店", onboarding_status="ACTIVE"
        )
        second_referral = MerchantReferral.objects.create(
            referrer=self.shop, referee=second, code_used=self.shop.referral_code
        )
        # 13 个已发放月份（2024-01 … 2024-12 + 2023-12），验证最多 12 行。
        for month in range(1, 13):
            ReferralCommission.objects.create(
                referral=referral,
                period=f"2024-{month:02d}",
                shipped_amount=Decimal("1000.00"),
                rate=Decimal("1"),
                amount=Decimal("10.00"),
                state=ReferralCommission.State.PAID,
            )
        ReferralCommission.objects.create(
            referral=referral,
            period="2023-12",
            shipped_amount=Decimal("1000.00"),
            rate=Decimal("1"),
            amount=Decimal("10.00"),
            state=ReferralCommission.State.PAID,
        )
        # 同月第二条 PAID（另一个被邀请商家）→ 汇总成一行。
        ReferralCommission.objects.create(
            referral=second_referral,
            period="2024-12",
            shipped_amount=Decimal("2000.00"),
            rate=Decimal("2"),
            amount=Decimal("40.00"),
            state=ReferralCommission.State.PAID,
        )
        # 未发放（PENDING_PAY / ACCRUING）不得出现在历史记录里。
        ReferralCommission.objects.create(
            referral=second_referral,
            period="2023-11",
            shipped_amount=Decimal("9000.00"),
            rate=Decimal("1"),
            amount=Decimal("90.00"),
            state=ReferralCommission.State.PENDING_PAY,
        )
        ReferralCommission.objects.create(
            referral=referral,
            period="2023-10",
            shipped_amount=Decimal("9000.00"),
            rate=Decimal("1"),
            amount=Decimal("90.00"),
            state=ReferralCommission.State.ACCRUING,
        )

        payload = self.get("/api/v1/merchant/referral").json()
        history = payload["history"]
        self.assertEqual(len(history), 12)
        self.assertEqual(history[0]["period"], "2024-12")
        # 同月聚合：1000 + 2000 = 3000；返佣 10 + 40 = 50。
        self.assertEqual(history[0]["amount"], "3000.00")
        self.assertEqual(history[0]["commission"], "50.00")
        periods = [row["period"] for row in history]
        self.assertEqual(periods, sorted(periods, reverse=True))
        self.assertNotIn("2023-12", periods)
        self.assertNotIn("2023-11", periods)
        self.assertNotIn("2023-10", periods)
