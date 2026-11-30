"""05 A2-01：解封后 24h 冷却期内不自动封店（冷却状态不对外暴露）。"""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from merchants.models import Merchant
from merchants.services import (
    auto_suspend_overdue_merchants,
    set_merchant_suspension,
    suspend_merchant_if_overdue,
)
from orders.models import MerchantOrder, Order


class UnsuspendCooldownTests(TestCase):
    def setUp(self):
        self.merchant = Merchant.objects.create(
            slug="cooldown-shop",
            display_name="Cooldown Shop",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            ban_after_days=1,
        )
        from accounts_buyers.models import BuyerAccount
        from offers.models import Currency

        account, _ = BuyerAccount.objects.get_or_create(
            email="cooldown-buyer@example.test",
            defaults={"status": "ACTIVE", "password": "not-a-real-password"},
        )
        currency, _ = Currency.objects.get_or_create(
            code="CNY", defaults={"name": "Chinese Yuan", "symbol": "¥"}
        )
        self.buyer_order = Order.objects.create(
            account=account,
            currency=currency,
            items_subtotal=0,
            shipping_cost=0,
            total=0,
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )

    def _make_overdue_order(self, *, days_ago=3):
        created = timezone.now() - timedelta(days=days_ago)
        order = MerchantOrder.objects.create(
            order=self.buyer_order,
            merchant=self.merchant,
            currency="CNY",
            created_at=created,
            updated_at=created,
        )
        MerchantOrder.objects.filter(pk=order.pk).update(created_at=created)
        return order

    def _unsuspend(self):
        """先封店再解封，模拟管理端「封店 → 解封」链路（解封会写 unsuspended_at）。"""
        set_merchant_suspension(self.merchant, suspended=True, reason="测试封店")
        return set_merchant_suspension(self.merchant, suspended=False)

    def test_unsuspend_records_timestamp(self):
        restored = self._unsuspend()
        self.assertIsNotNone(restored.unsuspended_at)
        self.assertEqual(restored.onboarding_status, Merchant.OnboardingStatus.ACTIVE)

    def test_cooldown_skips_auto_suspend(self):
        """Given 有超期未发货订单，When 刚解封，Then 24h 内跑定时任务不封店。"""
        self._make_overdue_order(days_ago=5)
        self._unsuspend()
        self.assertEqual(auto_suspend_overdue_merchants(), [])
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.ACTIVE)

    def test_cooldown_skips_immediate_check_after_saving_ban_days(self):
        """冷却期内保存「未发货封店天数」走的即时判定同样不封店。"""
        self._make_overdue_order(days_ago=5)
        self._unsuspend()
        merchant = Merchant.objects.get(pk=self.merchant.pk)
        self.assertIsNone(suspend_merchant_if_overdue(merchant))

    def test_cooldown_expiry_restores_auto_suspend(self):
        """解封满 24h 后，超期订单重新触发自动封店。"""
        self._make_overdue_order(days_ago=5)
        self._unsuspend()
        Merchant.objects.filter(pk=self.merchant.pk).update(
            unsuspended_at=timezone.now() - timedelta(hours=25)
        )
        suspended = auto_suspend_overdue_merchants()
        self.assertEqual([item.pk for item in suspended], [self.merchant.pk])

    def test_manual_suspend_resets_cooldown_and_restarts_on_unsuspend(self):
        """冷却期内手动封店立即生效，且计时清零；再解封后重新计 24h。"""
        self._make_overdue_order(days_ago=5)
        self._unsuspend()
        suspended = set_merchant_suspension(self.merchant, suspended=True, reason="人工封店")
        self.assertEqual(suspended.onboarding_status, Merchant.OnboardingStatus.SUSPENDED)
        self.assertIsNone(suspended.unsuspended_at)

        # 再解封：时间刷新为「刚刚」，仍在冷却窗口内。
        restored = set_merchant_suspension(self.merchant, suspended=False)
        self.assertIsNotNone(restored.unsuspended_at)
        self.assertGreater(restored.unsuspended_at, timezone.now() - timedelta(minutes=1))
        self.assertEqual(auto_suspend_overdue_merchants(), [])

    def test_cooldown_not_exposed_in_merchant_api_payload(self):
        """冷却状态不对外暴露：商家端接口不出现 unsuspended_at 字段。"""
        from merchant_ops.merchant_context import merchant_payload

        self._unsuspend()
        payload = merchant_payload(Merchant.objects.get(pk=self.merchant.pk))
        self.assertNotIn("unsuspended_at", payload)
        self.assertNotIn("cooldown", " ".join(payload.keys()))
