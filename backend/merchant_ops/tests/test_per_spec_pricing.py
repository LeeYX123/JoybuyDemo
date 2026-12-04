"""定价管线规格级化（2026-12-01「商家上架后所有规格同价」修复）的针对性测试。

新口径一句话：商家上架 / 改价时，每个规格（SKU）的成交价、划线价 = 该规格
自己的**规格级基价**（``spec_base_price``：自营 ACTIVE 价 → 该 SKU 全部
ACTIVE 最低价 → ``spu.retail_price`` 兜底，**不打折扣**）；成本价 =
基价 × (1 − 商家折扣%)（``compute_listing_cost_for_base``）。

覆盖：
1. 上架后各规格 current_price / list_price / cost = 规格级基价 × 折扣口径
   （多规格 + 单规格 + 无自营回落 SPU / 回落最低 ACTIVE 报价）；
2. ``reprice_offers_per_spec``：dry-run 不写库、--apply 写库、幂等、--spu 过滤、
   自营报价不参与、写库前有 JSON 备份；
3. 恢复路径不变（恢复仍保原价）——由 ``test_multi_sku_consistency`` /
   ``test_pool_sku_prices`` 的既有用例继续守护，这里补一条回归；
4. ``reprice_listed_offers``（管理端改价 / 改折扣触发）逐 SKU 重算成本；
5. 商家端商品池列表/详情 payload 新增 ``sku_price`` / ``sku_cost``（旧字段保留）；
6. 订单成本快照不受影响：下单时 ``MerchantOrder.cost_total`` 锁定的是生成时刻
   的 Offer ``cost_price`` 快照，本改动只改「上架/改价管线与存量 ACTIVE Offer
   价格」，不触碰 ``backend/orders/**``，已生成订单不重算（用户拍板）——
   因此这里不跑 orders 用例，只声明边界。
"""

import json
import tempfile
from decimal import Decimal
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings

from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session
from catalog.models import Sku
from merchant_ops.services import (
    compute_listing_cost_for_base,
    reprice_listed_offers,
    spec_base_price,
)
from merchant_ops.tests.test_multi_sku_consistency import (
    AdminSessionMixin,
    MultiSkuDataMixin,
)
from merchants.models import Merchant, MerchantMembership, MerchantRole
from merchants.services import SELF_OPERATED_MERCHANT_ID
from offers.models import Offer


class MerchantSessionMixin:
    """商家端登录（与 test_multi_sku_consistency.MerchantSkuConsistencyTests 同款）。"""

    def _login_merchant(self):
        role = MerchantRole.objects.get(code="merchant_owner")
        self.staff = StaffAccount.objects.create(
            email="spec-pricing@joybuy.test", display_name="规格定价店长", status="ACTIVE"
        )
        self.staff.set_password("Seller#2026pass")
        self.staff.save()
        MerchantMembership.objects.create(
            merchant=self.merchant, staff=self.staff, role=role, status="ACTIVE"
        )
        token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token

    def _post_listing(self, spu):
        return self.client.post(
            "/api/v1/merchant/listings",
            data=json.dumps({"product_id": str(spu.public_id)}),
            content_type="application/json",
            HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
        )


class SpecBasePriceHelperTests(MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)

    def test_self_operated_price_wins_per_spec(self):
        spu, skus = self.make_spu(price="10.00", sku_count=2)
        for sku, price in zip(skus, ("11.00", "22.00"), strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price)
            self.make_offer(spu, sku=sku, merchant=self.other_merchant, price="5.00")
        self.assertEqual(spec_base_price(skus[0], spu), Decimal("11.00"))
        self.assertEqual(spec_base_price(skus[1], spu), Decimal("22.00"))

    def test_falls_back_to_lowest_active_then_spu(self):
        spu, skus = self.make_spu(price="30.00", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.other_merchant, price="18.00")
        self.assertEqual(spec_base_price(skus[0], spu), Decimal("18.00"))
        self.assertEqual(spec_base_price(skus[1], spu), Decimal("30.00"))


class ListingPerSpecPriceTests(AdminSessionMixin, MerchantSessionMixin, MultiSkuDataMixin, TestCase):
    """商家端上架后：各规格各价（核心回归）。"""

    def setUp(self):
        super().setUp()
        self._login_merchant()
        self._login_admin()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)

    def _expected_cost(self, base) -> Decimal:
        return compute_listing_cost_for_base(self.merchant, base, is_activity=False)

    def test_multi_spec_listing_uses_self_operated_price_per_spec(self):
        spu, skus = self.make_spu(title="iPad Air", price="1499.00", sku_count=4)
        spec_prices = ["1499.00", "1699.00", "1899.00", "2299.00"]
        for sku, price in zip(skus, spec_prices, strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price)

        response = self._post_listing(spu)
        self.assertEqual(response.status_code, 201, response.content)
        offers = {
            offer.sku_id: offer
            for offer in Offer.objects.filter(merchant=self.merchant, sku__spu=spu)
        }
        for sku, price in zip(skus, spec_prices, strict=True):
            offer = offers[sku.pk]
            self.assertEqual(offer.current_price, Decimal(price))
            self.assertEqual(offer.list_price, Decimal(price))
            self.assertEqual(offer.cost_price, self._expected_cost(Decimal(price)))

    def test_single_spec_without_offers_falls_back_to_spu_price(self):
        spu, skus = self.make_spu(title="单规格商品", price="49.00", sku_count=1)
        response = self._post_listing(spu)
        self.assertEqual(response.status_code, 201, response.content)
        offer = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        self.assertEqual(offer.current_price, Decimal("49.00"))
        self.assertEqual(offer.list_price, Decimal("49.00"))
        self.assertEqual(offer.cost_price, self._expected_cost(Decimal("49.00")))

    def test_spec_without_self_operated_falls_back_to_lowest_active(self):
        spu, skus = self.make_spu(title="混合报价商品", price="100.00", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.other_merchant, price="88.00")
        response = self._post_listing(spu)
        self.assertEqual(response.status_code, 201, response.content)
        first = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        self.assertEqual(first.current_price, Decimal("88.00"))
        self.assertEqual(first.list_price, Decimal("88.00"))
        self.assertEqual(first.cost_price, self._expected_cost(Decimal("88.00")))
        second = Offer.objects.get(merchant=self.merchant, sku=skus[1])
        self.assertEqual(second.current_price, Decimal("100.00"))

    def test_restore_path_still_keeps_original_prices(self):
        """恢复路径不动：恢复上架保留原价（回归守护）。"""
        spu, skus = self.make_spu(title="恢复保价", price="20.00", sku_count=1)
        offer = self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            price="17.50",
            cost="14.00",
            removed_by_platform=True,
        )
        response = self.client.post(
            f"/api/v1/admin/skus/{skus[0].public_id}/actions",
            data=json.dumps({"action": "publish"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.Status.ACTIVE)
        self.assertEqual(offer.current_price, Decimal("17.50"))
        self.assertEqual(offer.cost_price, Decimal("14.00"))


class RepriceListedOffersPerSpecTests(MultiSkuDataMixin, TestCase):
    """管理端改 SPU 价 / 改商家折扣触发的重定价：逐 SKU 重算成本。"""

    def setUp(self):
        super().setUp()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)

    def test_reprice_uses_spec_level_base_per_sku(self):
        spu, skus = self.make_spu(price="1499.00", sku_count=2)
        for sku, price in zip(skus, ("1499.00", "2299.00"), strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price)
        merchant_offer_a = self.make_offer(
            spu, sku=skus[0], merchant=self.merchant, price="1499.00"
        )
        merchant_offer_b = self.make_offer(
            spu, sku=skus[1], merchant=self.merchant, price="1499.00"
        )
        Merchant.objects.filter(pk=self.merchant.pk).update(
            discount_rate=Decimal("10.00"), activity_discount_rate=Decimal("10.00")
        )

        updated = reprice_listed_offers(merchant=self.merchant)
        self.assertEqual(updated, 2)
        merchant_offer_a.refresh_from_db()
        merchant_offer_b.refresh_from_db()
        self.assertEqual(merchant_offer_a.cost_price, Decimal("1349.10"))  # 1499×0.9
        self.assertEqual(merchant_offer_b.cost_price, Decimal("2069.10"))  # 2299×0.9

    def test_reprice_covers_inactive_offers(self):
        """2026-12-03：折扣变更时，已下架（INACTIVE）报价的成本也要重算。

        商家端上架中心/商品池对「有报价但当前不在售」的规格同样展示 cost 快照，
        只算 ACTIVE 会让这些行停在旧折扣（例如活动折扣 30%→50% 后仍显示 30% 的成本）。
        """

        spu, skus = self.make_spu(price="100.00", sku_count=1)
        offer = self.make_offer(spu, sku=skus[0], merchant=self.merchant, price="100.00")
        Offer.objects.filter(pk=offer.pk).update(
            status=Offer.Status.INACTIVE, cost_price=Decimal("70.00")
        )
        Merchant.objects.filter(pk=self.merchant.pk).update(
            discount_rate=Decimal("20.00"), activity_discount_rate=Decimal("50.00")
        )

        updated = reprice_listed_offers(merchant=self.merchant)
        self.assertGreaterEqual(updated, 1)
        offer.refresh_from_db()
        self.assertEqual(offer.cost_price, Decimal("80.00"))  # 100×0.8（普通折扣）

    def test_reprice_skips_when_cost_unchanged(self):
        spu, skus = self.make_spu(price="50.00", sku_count=1)
        self.make_offer(
            spu, sku=skus[0], merchant=self.merchant, price="50.00", cost="50.00"
        )
        self.assertEqual(reprice_listed_offers(merchant=self.merchant), 0)


class RepricePerSpecCommandTests(MerchantSessionMixin, MultiSkuDataMixin, TestCase):
    """``reprice_offers_per_spec``：dry-run / apply / 幂等 / --spu / 备份。"""

    def setUp(self):
        super().setUp()
        self._login_merchant()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
        # 备份写到临时目录，绝不污染仓库（命令从 settings.BASE_DIR 拼路径）。
        tmp = tempfile.mkdtemp(prefix="reprice_per_spec_test_")
        self._base_dir_patch = override_settings(BASE_DIR=Path(tmp))
        self._base_dir_patch.enable()
        self.addCleanup(self._base_dir_patch.disable)
        self.backup_dir = Path(tmp) / "var" / "reprice_per_spec_20261201"

    def _make_legacy_listing(self, spu, skus, self_prices):
        """复刻旧管线的数据形态：自营逐规格定价、商家全部同价（SPU 价）。"""

        for sku, price in zip(skus, self_prices, strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price)
        for sku in skus:
            self.make_offer(
                spu,
                sku=sku,
                merchant=self.merchant,
                price=str(spu.retail_price),
                cost=str(spu.retail_price),
            )

    def test_dry_run_does_not_write_and_reports_changes(self):
        spu, skus = self.make_spu(title="iPad 命令", price="1499.00", sku_count=2)
        self._make_legacy_listing(spu, skus, ("1499.00", "1699.00"))
        offer_b = Offer.objects.get(merchant=self.merchant, sku=skus[1])

        out = StringIO()
        call_command("reprice_offers_per_spec", stdout=out)
        self.assertIn("WILL-CHANGE", out.getvalue())
        offer_b.refresh_from_db()
        self.assertEqual(offer_b.current_price, Decimal("1499.00"))  # 未写库

    def test_apply_reprices_per_spec_and_leaves_self_operated_alone(self):
        spu, skus = self.make_spu(title="iPad apply", price="1499.00", sku_count=2)
        self._make_legacy_listing(spu, skus, ("1499.00", "1699.00"))

        call_command("reprice_offers_per_spec", "--apply")
        offer_a = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        offer_b = Offer.objects.get(merchant=self.merchant, sku=skus[1])
        self.assertEqual(offer_a.current_price, Decimal("1499.00"))
        self.assertEqual(offer_b.current_price, Decimal("1699.00"))
        self.assertEqual(offer_b.list_price, Decimal("1699.00"))
        self.assertEqual(
            offer_b.cost_price,
            compute_listing_cost_for_base(self.merchant, Decimal("1699.00")),
        )
        self.assertEqual(
            offer_a.cost_price,
            compute_listing_cost_for_base(self.merchant, Decimal("1499.00")),
        )
        # 自营报价不参与：三个价格字段原样保留（make_offer 的默认快照）。
        self_offer = Offer.objects.get(merchant=self.self_operated, sku=skus[1])
        self.assertEqual(self_offer.current_price, Decimal("1699.00"))
        self.assertEqual(self_offer.cost_price, Decimal("20.00"))

    def test_backup_file_written_before_apply(self):
        spu, skus = self.make_spu(title="备份商品", price="100.00", sku_count=1)
        self._make_legacy_listing(spu, skus, ("120.00",))

        call_command("reprice_offers_per_spec", "--apply")
        files = sorted(self.backup_dir.glob("offers_backup_*.json"))
        self.assertEqual(len(files), 1)
        data = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual(data["affected_count"], 1)
        row = data["rows"][0]
        # money() 口径保留 4 位小数（与库内 DecimalField 一致）。
        self.assertEqual(Decimal(row["old_current_price"]), Decimal("100.00"))
        self.assertEqual(Decimal(row["new_current_price"]), Decimal("120.00"))
        self.assertEqual(Decimal(row["new_list_price"]), Decimal("120.00"))

    def test_apply_is_idempotent(self):
        spu, skus = self.make_spu(title="幂等商品", price="100.00", sku_count=1)
        self._make_legacy_listing(spu, skus, ("120.00",))
        call_command("reprice_offers_per_spec", "--apply")
        offer = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        self.assertEqual(offer.current_price, Decimal("120.00"))

        second = StringIO()
        call_command("reprice_offers_per_spec", "--apply", stdout=second)
        self.assertIn("0 行需要更新", second.getvalue())

    def test_spu_filter_limits_scope(self):
        spu_a, skus_a = self.make_spu(title="SPU甲", price="100.00", sku_count=1)
        spu_b, skus_b = self.make_spu(title="SPU乙", price="200.00", sku_count=1)
        self._make_legacy_listing(spu_a, skus_a, ("110.00",))
        self._make_legacy_listing(spu_b, skus_b, ("220.00",))
        call_command("reprice_offers_per_spec", "--apply", "--spu", str(spu_a.public_id))
        offer_b = Offer.objects.get(merchant=self.merchant, sku=skus_b[0])
        self.assertEqual(offer_b.current_price, Decimal("200.00"))  # 未被波及
        offer_a = Offer.objects.get(merchant=self.merchant, sku=skus_a[0])
        self.assertEqual(offer_a.current_price, Decimal("110.00"))

    def test_pricing_iron_rule_variant_price_wins_not_reset_to_retail(self):
        """防复发核心用例（AGENTS.md 定价铁律）：有变体价时不得改回 retail_price。"""

        spu, skus = self.make_spu(title="规格价防复发", price="999.00", sku_count=2)
        Sku.objects.filter(pk=skus[0].pk).update(variant_price=Decimal("649.00"))
        Sku.objects.filter(pk=skus[1].pk).update(variant_price=Decimal("1499.00"))
        # 复刻被拉平后的存量：商家两条报价都是 retail（999）。
        for sku in skus:
            self.make_offer(
                spu,
                sku=sku,
                merchant=self.merchant,
                price=str(spu.retail_price),
                cost=str(spu.retail_price),
            )

        call_command("reprice_offers_per_spec", "--apply")

        offer_a = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        offer_b = Offer.objects.get(merchant=self.merchant, sku=skus[1])
        self.assertEqual(offer_a.current_price, Decimal("649.00"))  # 不是 999
        self.assertEqual(offer_b.current_price, Decimal("1499.00"))
        self.assertEqual(offer_a.list_price, Decimal("649.00"))
        self.assertEqual(offer_b.list_price, Decimal("1499.00"))
        self.assertEqual(
            offer_a.cost_price,
            compute_listing_cost_for_base(self.merchant, Decimal("649.00")),
        )


class MerchantCatalogPayloadTests(MerchantSessionMixin, MultiSkuDataMixin, TestCase):
    """商家端商品池列表/详情 payload 的 sku_price / sku_cost（转达前端的字段）。"""

    def setUp(self):
        super().setUp()
        self._login_merchant()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)

    def _get(self, path):
        return self.client.get(path, HTTP_X_MERCHANT_ID=str(self.merchant.public_id))

    def test_catalog_products_card_carries_representative_sku_price(self):
        spu, skus = self.make_spu(title="卡片商品", price="1499.00", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.self_operated, price="1499.00")
        self.make_offer(spu, sku=skus[1], merchant=self.self_operated, price="1699.00")

        payload = self._get("/api/v1/merchant/catalog/products?page_size=10").json()
        row = next(item for item in payload["items"] if item["id"] == str(spu.public_id))
        self.assertEqual(row["price"], "1499.00")  # 旧字段语义不变
        self.assertIn(row["sku_price"], {"1499.00", "1699.00"})
        self.assertEqual(row["sku_price_source"], "SELF_OPERATED")

    def test_catalog_product_detail_lists_per_sku_price(self):
        spu, skus = self.make_spu(title="详情商品", price="1499.00", sku_count=2)
        for sku, price in zip(skus, ("1499.00", "1899.00"), strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price)

        payload = self._get(f"/api/v1/merchant/catalog/products/{spu.public_id}").json()
        product = payload["product"]
        self.assertEqual(product["sku_price_source"], "SELF_OPERATED")
        rows = {row["id"]: row for row in product["skus"]}
        self.assertEqual(rows[str(skus[0].public_id)]["sku_price"], "1499.00")
        self.assertEqual(rows[str(skus[1].public_id)]["sku_price"], "1899.00")
        # 旧字段保留：price 仍是本店报价/SPU 兜底口径。
        self.assertEqual(rows[str(skus[0].public_id)]["price"], "1499.00")



class PricingIronRuleTests(MultiSkuDataMixin, TestCase):
    """AGENTS.md「定价铁律 2026-12-04」：报价价 = variant_price，为空才回退 retail。"""

    def setUp(self):
        super().setUp()
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)

    def test_resolve_listing_price_prefers_variant_price(self):
        from catalog.pricing import resolve_listing_price

        spu, skus = self.make_spu(price="999.00", sku_count=1)
        Sku.objects.filter(pk=skus[0].pk).update(variant_price=Decimal("649.00"))
        skus[0].refresh_from_db()
        self.assertEqual(resolve_listing_price(skus[0], spu=spu), Decimal("649.00"))

    def test_resolve_listing_price_falls_back_to_retail_price(self):
        from catalog.pricing import resolve_listing_price

        spu, skus = self.make_spu(price="999.00", sku_count=1)
        self.assertIsNone(skus[0].variant_price)
        self.assertEqual(resolve_listing_price(skus[0], spu=spu), Decimal("999.00"))

    def test_spec_base_price_variant_price_wins_over_offers(self):
        spu, skus = self.make_spu(price="30.00", sku_count=2)
        Sku.objects.filter(pk=skus[0].pk).update(variant_price=Decimal("11.00"))
        self.make_offer(spu, sku=skus[0], merchant=self.self_operated, price="22.00")
        self.make_offer(spu, sku=skus[0], merchant=self.other_merchant, price="5.00")
        skus[0].refresh_from_db()
        self.assertEqual(spec_base_price(skus[0], spu), Decimal("11.00"))

        # 没有变体价的规格仍按「自营 ACTIVE → 最低 ACTIVE」口径。
        self.make_offer(spu, sku=skus[1], merchant=self.self_operated, price="33.00")
        self.assertEqual(spec_base_price(skus[1], spu), Decimal("33.00"))

    def test_spec_base_price_falls_back_to_retail_when_variant_missing(self):
        spu, skus = self.make_spu(price="30.00", sku_count=1)
        self.assertIsNone(skus[0].variant_price)
        self.assertEqual(spec_base_price(skus[0], spu), Decimal("30.00"))


class ListingVariantPriceTests(AdminSessionMixin, MerchantSessionMixin, MultiSkuDataMixin, TestCase):
    """商家上架：成交价/划线价 = 规格变体价，成本 = 变体价 × (1 − 折扣)。"""

    def setUp(self):
        super().setUp()
        self._login_merchant()

    def test_listing_uses_variant_price_per_spec(self):
        spu, skus = self.make_spu(price="999.00", sku_count=2)
        Sku.objects.filter(pk=skus[0].pk).update(variant_price=Decimal("649.00"))
        Sku.objects.filter(pk=skus[1].pk).update(variant_price=Decimal("1499.00"))

        response = self._post_listing(spu)
        self.assertEqual(response.status_code, 201, response.content)
        offers = {
            offer.sku_id: offer
            for offer in Offer.objects.filter(merchant=self.merchant, sku__spu=spu)
        }
        for sku, price in zip(skus, ("649.00", "1499.00"), strict=True):
            offer = offers[sku.pk]
            self.assertEqual(offer.current_price, Decimal(price))
            self.assertEqual(offer.list_price, Decimal(price))
            self.assertEqual(
                offer.cost_price,
                compute_listing_cost_for_base(self.merchant, Decimal(price), is_activity=False),
            )
