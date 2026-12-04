"""成本铁律（2026-12-04 用户口径）的针对性测试。

口径：

- 零售价 = 平台统一售价（按 SKU 变体价，见 AGENTS.md「定价铁律」）；
- 商家 Offer 成本 = ``ceil(该 SKU 零售价 × (1 − 商家折扣率))``；
- **自营（``merchant_id == 1``）Offer 成本恒为 NULL**——平台实际成本内部核算，
  不进系统。

覆盖：

1. ``catalog.pricing.resolve_listing_cost`` 的口径（自营 None / 商家公式 /
   无折扣 = 零售价 / 价或缺商家 = None / 活动商品用活动折扣）；
2. 真实上架服务 ``merchant_ops.listing_services.list_spu_for_merchant``：
   同一商品自营上架 → 成本 NULL；商家上架 → 成本 = ceil(价×(1−折扣))；
3. ``reprice_listed_offers`` 会把自营的存量公式成本清成 NULL、商家按新口径重算；
4. 恢复在售路径 ``_restored_offer_values`` 对自营同样清成 NULL。
"""

from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from catalog.models import Sku, Spu, SpuTranslation
from catalog.pricing import resolve_listing_cost
from merchant_ops.listing_services import list_spu_for_merchant
from merchant_ops.services import reprice_listed_offers
from merchant_ops.views_catalog import _restored_offer_values
from merchants.models import Merchant
from merchants.services import SELF_OPERATED_MERCHANT_ID
from offers.models import Currency, Market, Offer


class CostRuleMixin:
    def setUp(self):
        super().setUp()
        self.currency = Currency.objects.get(code="GBP")
        self.market = Market.objects.get(code="GB")
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
        # 自营通常无折扣/未缴保证金；仅为实测放开上架前置条件（dev/产线不受影响）。
        Merchant.objects.filter(pk=SELF_OPERATED_MERCHANT_ID).update(
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            discount_rate=Decimal("20.00"),
            activity_discount_rate=Decimal("30.00"),
        )
        self.self_operated.refresh_from_db()
        self.merchant = Merchant.objects.create(
            slug="cost-rule-shop",
            display_name="成本口径店铺",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCOST0001",
            discount_rate=Decimal("20.00"),
            activity_discount_rate=Decimal("50.00"),
        )

    def make_spu(self, *, price="25.99", is_activity=False, sku_count=1):
        spu = Spu.objects.create(
            status=Spu.Status.ACTIVE,
            retail_price=Decimal(price),
            is_activity=is_activity,
            merchant_category=Spu.MerchantCategory.HOME,
            description="成本口径测试",
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="成本口径商品")
        skus = [
            spu.skus.create(
                specification={"Colour": f"颜色{index}"},
                specification_signature=f"colour-{index}",
                variant_price=Decimal(price),
                status=Sku.Status.ACTIVE,
            )
            for index in range(sku_count)
        ]
        return spu, skus


class ResolveListingCostTests(CostRuleMixin, TestCase):
    def test_self_operated_cost_is_none(self):
        _spu, skus = self.make_spu(price="6.99")
        self.assertIsNone(resolve_listing_cost(self.self_operated, skus[0], Decimal("6.99")))

    def test_merchant_cost_is_ceiling_of_discounted_price(self):
        _spu, skus = self.make_spu(price="25.99")
        # ceil(25.99 × 0.8) = ceil(20.792) = 20.80，与 WP-42 既有口径一致。
        self.assertEqual(
            resolve_listing_cost(self.merchant, skus[0], Decimal("25.99")),
            Decimal("20.80"),
        )
        self.assertEqual(
            resolve_listing_cost(self.merchant, skus[0], Decimal("0.46")),
            Decimal("0.37"),
        )

    def test_merchant_without_discount_cost_equals_price(self):
        Merchant.objects.filter(pk=self.merchant.pk).update(discount_rate=None)
        self.merchant.refresh_from_db()
        _spu, skus = self.make_spu(price="12.34")
        self.assertEqual(
            resolve_listing_cost(self.merchant, skus[0], Decimal("12.34")),
            Decimal("12.34"),
        )

    def test_activity_spu_uses_activity_discount(self):
        spu, skus = self.make_spu(price="100.00", is_activity=True)
        # 活动折扣 50% → 成本 50.00；非活动折扣是 20%。
        self.assertEqual(
            resolve_listing_cost(self.merchant, skus[0], Decimal("100.00"), spu=spu),
            Decimal("50.00"),
        )

    def test_missing_price_or_merchant_returns_none(self):
        _spu, skus = self.make_spu(price="9.99")
        self.assertIsNone(resolve_listing_cost(self.merchant, skus[0], None))
        self.assertIsNone(resolve_listing_cost(None, skus[0], Decimal("9.99")))


class ListingCostRuleTests(CostRuleMixin, TestCase):
    """真实上架服务：同一商品两家店上架，成本口径不同。"""

    def test_self_listing_writes_null_cost_merchant_listing_writes_formula(self):
        spu, skus = self.make_spu(price="99.99")

        self_listed, _ = list_spu_for_merchant(self.self_operated, spu)
        merchant_listed, _ = list_spu_for_merchant(self.merchant, spu)

        self.assertEqual(len(self_listed), 1)
        self.assertEqual(len(merchant_listed), 1)
        self_offer = Offer.objects.get(merchant=self.self_operated, sku=skus[0])
        merchant_offer = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        # 定价铁律不变：成交价 = 该 SKU 零售价。
        self.assertEqual(self_offer.current_price, Decimal("99.99"))
        self.assertEqual(merchant_offer.current_price, Decimal("99.99"))
        # 成本铁律：自营 NULL；商家 ceil(99.99 × 0.8) = 80.00。
        self.assertIsNone(self_offer.cost_price)
        self.assertEqual(merchant_offer.cost_price, Decimal("80.00"))

    def test_reprice_clears_self_operated_formula_cost(self):
        spu, skus = self.make_spu(price="50.00")
        self_offer = Offer.objects.create(
            merchant=self.self_operated,
            sku=skus[0],
            market=self.market,
            currency=self.currency,
            current_price=Decimal("50.00"),
            list_price=Decimal("50.00"),
            cost_price=Decimal("40.00"),  # 历史公式成本，应被清成 NULL
            local_inventory=100,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
        merchant_offer = Offer.objects.create(
            merchant=self.merchant,
            sku=skus[0],
            market=self.market,
            currency=self.currency,
            current_price=Decimal("50.00"),
            list_price=Decimal("50.00"),
            cost_price=Decimal("1.00"),  # 旧价，应重算成 40.00
            local_inventory=100,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

        updated = reprice_listed_offers(spu=spu)
        self.assertEqual(updated, 2)
        self_offer.refresh_from_db()
        merchant_offer.refresh_from_db()
        self.assertIsNone(self_offer.cost_price)
        self.assertEqual(merchant_offer.cost_price, Decimal("40.00"))

    def test_restore_values_clear_self_operated_cost(self):
        spu, skus = self.make_spu(price="30.00")
        offer = Offer.objects.create(
            merchant=self.self_operated,
            sku=skus[0],
            market=self.market,
            currency=self.currency,
            current_price=Decimal("30.00"),
            list_price=Decimal("30.00"),
            cost_price=Decimal("24.00"),
            local_inventory=0,
            status=Offer.Status.INACTIVE,
            listed_at=timezone.now(),
        )
        values = _restored_offer_values(offer, spu, now=timezone.now())
        self.assertIsNone(values["cost_price"])
        # 2026-12-04 新口径：恢复按当前规格零售价重算（废止「恢复不改价」C4）。
        self.assertEqual(values["current_price"], Decimal("30.00"))
        self.assertEqual(values["list_price"], Decimal("30.00"))
        self.assertEqual(values["status"], Offer.Status.ACTIVE)
        self.assertFalse(values["removed_by_platform"])

    def test_restore_values_recompute_merchant_price_and_cost(self):
        spu, skus = self.make_spu(price="30.00")
        offer = Offer.objects.create(
            merchant=self.merchant,
            sku=skus[0],
            market=self.market,
            currency=self.currency,
            current_price=Decimal("30.00"),
            list_price=Decimal("30.00"),
            cost_price=Decimal("24.00"),
            local_inventory=0,
            status=Offer.Status.INACTIVE,
            listed_at=timezone.now(),
        )
        values = _restored_offer_values(offer, spu, now=timezone.now())
        # 商家折扣 20%（活动折扣 50% 但该商品非活动）→ 成本 = ceil(30 × 80%) = 24.00。
        self.assertEqual(values["current_price"], Decimal("30.00"))
        self.assertEqual(values["list_price"], Decimal("30.00"))
        self.assertEqual(values["cost_price"], Decimal("24.00"))
