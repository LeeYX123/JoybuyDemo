"""商家店铺页（2026-12-03）：真分页 + 一级品类 + 同款族去重口径一致。"""

from decimal import Decimal

from django.test import Client, TestCase
from django.utils import timezone

from catalog.models import (
    LocalCategory,
    Sku,
    Spu,
    SpuTranslation,
    VariantFamily,
    VariantFamilyMember,
)
from merchants.models import Merchant
from offers.models import Currency, Market, Offer


class MerchantShopPageTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.merchant = Merchant.objects.create(
            slug="shop-page-pagination",
            display_name="分页测试店铺",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )
        self.currency, _ = Currency.objects.get_or_create(
            code="USD", defaults={"name": "US Dollar", "symbol": "$"}
        )
        self.market, _ = Market.objects.get_or_create(
            code="GBT",
            defaults={
                "name": "Test Market",
                "default_locale": "en-GB",
                "time_zone": "UTC",
                "default_currency": self.currency,
            },
        )
        self.root = LocalCategory.objects.create(
            name="Root A", name_en="Root A", slug="root-a", path="root-a", depth=0
        )
        self.child = LocalCategory.objects.create(
            name="Child A1",
            name_en="Child A1",
            slug="child-a1",
            path="root-a/child-a1",
            depth=1,
            parent=self.root,
        )

    def _product(self, title, *, category=None, activity=False, order=0):
        spu = Spu.objects.create(
            status=Spu.Status.ACTIVE,
            retail_price=Decimal("10.00"),
            local_category=category,
            is_activity=activity,
            image_urls=[],
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        sku = Sku.objects.create(
            spu=spu, specification={}, specification_signature=f"sig-{order}"
        )
        Offer.objects.create(
            merchant=self.merchant,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
        return spu

    def _seed(self):
        # 6 个挂二级类目 + 4 个挂一级类目 + 2 个活动商品（无类目）。
        for index in range(6):
            self._product(f"Child product {index}", category=self.child, order=index)
        for index in range(4):
            self._product(f"Root product {index}", category=self.root, order=10 + index)
        for index in range(2):
            self._product(f"Activity product {index}", activity=True, order=20 + index)

    def _get(self, query=""):
        response = self.client.get(f"/api/v1/merchants/{self.merchant.slug}{query}")
        self.assertEqual(response.status_code, 200)
        return response.json()["merchant"]

    def test_true_pagination_and_family_deduped_total(self):
        self._seed()
        first = self._get("?page_size=5")
        self.assertEqual(first["total"], 12)
        self.assertEqual(first["page"], 1)
        self.assertEqual(first["page_size"], 5)
        self.assertTrue(first["has_next"])
        self.assertEqual(len(first["products"]), 5)

        seen = []
        for page in (1, 2, 3):
            payload = self._get(f"?page={page}&page_size=5")
            seen.extend(product["product_id"] for product in payload["products"])
        self.assertEqual(len(seen), 12)  # 不再在第 50 个族静默截断
        self.assertEqual(len(set(seen)), 12)  # 分页之间不重复

        last = self._get("?page=3&page_size=5")
        self.assertEqual(last["total"], 12)
        self.assertFalse(last["has_next"])
        self.assertEqual(len(last["products"]), 2)

    def test_page_size_is_capped_and_can_be_enlarged(self):
        self._seed()
        payload = self._get("?page_size=999")
        self.assertEqual(payload["page_size"], 50)
        self.assertEqual(len(payload["products"]), 12)

    def test_root_category_facets_and_filter(self):
        self._seed()
        payload = self._get()
        categories = {item["key"]: item for item in payload["categories"]}
        self.assertEqual(categories["root-a"]["count"], 10)  # 一级 + 其二级子树
        self.assertEqual(categories["merchant-activity"]["count"], 2)

        root_only = self._get("?category=root-a&page_size=50")
        self.assertEqual(root_only["total"], 10)
        self.assertEqual(
            {product["local_category"]["key"] for product in root_only["products"]},
            {"root-a"},
        )

        activity_only = self._get("?category=merchant-activity")
        self.assertEqual(activity_only["total"], 2)
        self.assertTrue(all(product["is_activity"] for product in activity_only["products"]))

        missing = self._get("?category=not-a-category")
        self.assertEqual(missing["total"], 0)
        self.assertFalse(missing["has_next"])

    def test_product_payload_carries_root_category(self):
        self._seed()
        payload = self._get("?category=root-a&page_size=50")
        product = payload["products"][0]
        self.assertEqual(product["local_category"]["key"], "root-a")
        self.assertEqual(product["local_category"]["id"], str(self.root.public_id))
        self.assertIn("label", product["local_category"])

    # --- 2026-12-03 报障：一个 SPU 多族 / 族成员行指向别家 offer --------------

    def test_spu_in_two_families_counted_once_and_uses_min_family(self):
        """同一 SPU 属 2 个族：族键取 MIN(family_id)，只出一张卡，品类按该族代表。"""

        other_root = LocalCategory.objects.create(
            name="Root B", name_en="Root B", slug="root-b", path="root-b", depth=0
        )
        spu = self._product("Multi family product", category=self.root, order=30)
        sku = spu.skus.first()
        other_spu = Spu.objects.create(
            status=Spu.Status.ACTIVE,
            retail_price=Decimal("10.00"),
            local_category=other_root,
            image_urls=[],
        )
        # 先建的 family id 更小 = SQL / _family_map 共同选中的「代表族」。
        low_family = VariantFamily.objects.create(
            family_key="test-family-low",
            kind=VariantFamily.Kind.SLUG,
            representative_spu=spu,
        )
        high_family = VariantFamily.objects.create(
            family_key="test-family-high",
            kind=VariantFamily.Kind.TITLE,
            representative_spu=other_spu,
        )
        VariantFamilyMember.objects.create(
            family=low_family, spu=spu, sku=sku, offer=None
        )
        VariantFamilyMember.objects.create(
            family=high_family, spu=spu, sku=None, offer=None
        )
        self._product("Orphan product", category=self.root, order=31)

        payload = self._get("?page_size=50")
        self.assertEqual(payload["total"], 2)  # 多族 SPU 只算 1 款
        ids = [product["product_id"] for product in payload["products"]]
        self.assertEqual(len(ids), 2)
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(ids.count(str(spu.public_id)), 1)
        # 品类取最小 family（low_family）的代表 SPU 的根类目，不受 high_family 影响。
        self.assertEqual(
            {category["key"]: category["count"] for category in payload["categories"]},
            {self.root.slug: 2},
        )

    def test_family_member_offer_pointing_elsewhere_still_picks_local_offer(self):
        """族成员行的 ``offer_id`` 常指向自营/别家报价；本店同 SPU 的 offer 仍要出卡。"""

        spu = self._product("Mismatched membership", category=self.root, order=40)
        other_merchant = Merchant.objects.create(
            slug="other-shop",
            display_name="Other shop",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )
        other_sku = Sku.objects.create(
            spu=spu, specification={}, specification_signature="other-sku"
        )
        other_offer = Offer.objects.create(
            merchant=other_merchant,
            sku=other_sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
        family = VariantFamily.objects.create(
            family_key="test-mismatched-offer",
            kind=VariantFamily.Kind.SLUG,
            representative_spu=spu,
        )
        VariantFamilyMember.objects.create(
            family=family, spu=spu, sku=other_sku, offer=other_offer
        )

        payload = self._get("?page_size=50")
        self.assertEqual(payload["total"], 1)
        self.assertEqual(len(payload["products"]), 1)
        self.assertEqual(payload["products"][0]["product_id"], str(spu.public_id))


class MerchantShopPageLocalizationTests(TestCase):
    """2026-12-04 用户口径 10：店铺页除店铺名外，商家数据按请求语言展示。

    品类名与商品名必须有英文；店铺名 ``display_name`` 保持原样。
    复用分页测试的 fixture 构造，但**不继承**它的用例（避免重复执行）。
    """

    setUp = MerchantShopPageTests.setUp
    _product = MerchantShopPageTests._product
    _get = MerchantShopPageTests._get

    def test_category_label_and_product_name_follow_locale(self):
        spu = self._product("中文商品名", category=self.child)
        Spu.objects.filter(pk=spu.pk).update(merchant_category="HOME")
        SpuTranslation.objects.create(spu=spu, locale="en-GB", title="English product name")

        en = self._get("?locale=en-GB")
        self.assertEqual(en["name"], "分页测试店铺")  # 店铺名原样
        product = en["products"][0]
        self.assertEqual(product["name"], "English product name")
        self.assertEqual(product["merchant_category_label"], "Home & Living")

        zh = self._get("?locale=zh-CN")
        self.assertEqual(zh["products"][0]["name"], "中文商品名")
        self.assertEqual(zh["products"][0]["merchant_category_label"], "家居生活")
