"""商家店铺页（2026-12-03）：真分页 + 一级品类 + 同款族去重口径一致。"""

from decimal import Decimal

from django.test import Client, TestCase
from django.utils import timezone

from catalog.models import LocalCategory, Sku, Spu, SpuTranslation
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
