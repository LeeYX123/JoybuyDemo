"""需求 04 C13：商品搜索归一化与相关度（GWT 验收）。

覆盖：
- ``normalize_query`` / ``relevance_score`` 的规则本身（单复数、空格、标点、档位）；
- ``/api/v1/search`` 的 q 分支：无关商品不进结果与 total；不存在词 → 空结果；
  ``iphone`` / ``iPhones``、``iphone  case`` / ``iphonecase`` 质量一致。
"""

from django.test import SimpleTestCase

from catalog.search_normalize import (
    compact_text,
    merchant_relevance_score,
    normalize_query,
    query_terms,
    relevance_score,
)
from catalog.search_services import search_documents
from catalog.tests.test_search import SearchFixtureBase


class NormalizeQueryTests(SimpleTestCase):
    def test_lowercase_punctuation_and_spaces(self):
        self.assertEqual(normalize_query("  iPhones  "), "iphone")
        self.assertEqual(normalize_query("iphone  case"), "iphone case")
        self.assertEqual(normalize_query("++ --"), "")
        self.assertEqual(query_terms("USB-C Cables"), ["usb", "c", "cable"])

    def test_plural_rules_are_conservative(self):
        for text, expected in [
            ("iphones", "iphone"),
            ("cables", "cable"),
            ("watches", "watch"),
            ("boxes", "box"),
            ("stories", "story"),
            ("glasses", "glass"),
            ("17", "17"),
        ]:
            self.assertEqual(normalize_query(text), expected, msg=text)

    def test_space_insensitive_compact_form(self):
        self.assertEqual(compact_text("iPhone  Case"), compact_text("iphonecase"))
        self.assertEqual(compact_text("USB-C"), compact_text("usbc"))

    def test_relevance_buckets(self):
        # 整串相等 > 整词 > 前缀 > 包含 > 品牌命中 > 无关。
        self.assertEqual(relevance_score(query="iphone", title="iPhone"), 100)
        self.assertEqual(relevance_score(query="iphone", title="Apple iPhone 15"), 80)
        self.assertEqual(relevance_score(query="wire", title="Wireless Earbuds"), 70)
        self.assertEqual(relevance_score(query="iphone18", title="Apple iPhone 18 256GB"), 50)
        self.assertEqual(relevance_score(query="iphonecase", title="iPhone 17 Case"), 45)
        self.assertEqual(
            relevance_score(query="soundcore", title="Wireless Earbuds", brand_name="SoundCore"),
            20,
        )
        self.assertEqual(relevance_score(query="zzzzqqq", title="Apple iPhone 18"), 0)

    def test_plural_query_matches_singular_title_and_back(self):
        self.assertGreater(relevance_score(query="iPhones", title="Apple iPhone 15"), 0)
        self.assertGreater(relevance_score(query="iphone", title="Apple iPhones 15"), 0)

    def test_merchant_relevance_buckets(self):
        self.assertEqual(
            merchant_relevance_score(query="HOMCOM", display_name="HOMCOM", public_id="JYMA"),
            100,
        )
        self.assertEqual(
            merchant_relevance_score(query="hom", display_name="HOMCOM", public_id="JYMA"), 80
        )
        self.assertEqual(
            merchant_relevance_score(query="JYMA", display_name="HOMCOM", public_id="JYMA"), 50
        )
        self.assertEqual(
            merchant_relevance_score(query="nothing", display_name="HOMCOM", public_id="JYMA"), 0
        )


class SearchRelevanceTests(SearchFixtureBase):
    def seed_iphone_catalog(self):
        self.kitchen = self.phone_sibling_category()
        self.seed_product(
            source_id="iphone18",
            title="Apple iPhone 18 256GB",
            price="899.00",
            category=self.phones,
            brand_name="Apple",
        )
        self.seed_product(
            source_id="iphone-case",
            title="iPhone 18 Silicone Case",
            price="29.00",
            category=self.phones,
            brand_name="Apple",
        )
        self.seed_product(
            source_id="iphone17-case",
            title="iPhone 17 Case",
            price="19.00",
            category=self.phones,
            brand_name="Apple",
        )
        self.seed_product(
            source_id="coffee-mug",
            title="Ceramic Coffee Mug",
            price="9.00",
            category=self.kitchen,
        )

    def phone_sibling_category(self):
        from catalog.services import create_local_category

        return create_local_category(
            name="Kitchen", slug="kitchen", parent=None, sort_order=2
        )

    def test_iphone18_only_returns_iphone_products(self):
        """GWT：搜 iPhone18 首屏全为 iPhone 相关商品，无关类目被过滤。"""

        self.seed_iphone_catalog()
        result = search_documents(market=self.market, query="iPhone18")
        self.assertEqual(result["total"], 2)
        self.assertTrue(result["items"])
        for item in result["items"]:
            self.assertIn("iphone", item["title"].lower())

    def test_unknown_query_returns_clean_empty_state(self):
        """GWT：不存在词 → total=0、items=[]，不用无关商品填充。"""

        self.seed_iphone_catalog()
        result = search_documents(market=self.market, query="zzzzqqq")
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["total_pages"], 0)

    def test_plural_query_does_not_reduce_quality(self):
        self.seed_iphone_catalog()
        singular = search_documents(market=self.market, query="iphone")
        plural = search_documents(market=self.market, query="iPhones")
        self.assertGreater(singular["total"], 0)
        self.assertEqual(singular["total"], plural["total"])
        self.assertEqual(
            [item["spu_public_id"] for item in singular["items"]],
            [item["spu_public_id"] for item in plural["items"]],
        )

    def test_spacing_difference_does_not_reduce_quality(self):
        self.seed_iphone_catalog()
        spaced = search_documents(market=self.market, query="iphone  case")
        glued = search_documents(market=self.market, query="iphonecase")
        self.assertEqual(spaced["total"], glued["total"])
        self.assertEqual(
            [item["spu_public_id"] for item in spaced["items"]],
            [item["spu_public_id"] for item in glued["items"]],
        )

    def test_relevance_order_exact_title_first(self):
        self.seed_product(
            source_id="cable-exact",
            title="Cable",
            price="3.00",
            category=self.phones,
        )
        self.seed_product(
            source_id="cable-usb",
            title="USB-C Charging Cable",
            price="4.99",
            category=self.phones,
        )
        result = search_documents(market=self.market, query="Cable")
        self.assertEqual(
            [item["title"] for item in result["items"]], ["Cable", "USB-C Charging Cable"]
        )
