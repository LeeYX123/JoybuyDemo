"""购物端中文关键词检索（单文档双语，2026-12-04）。

背景：``product_search_document`` 全库只有 en-GB 文档、``title`` 是英文，
中文关键词 MATCH 英文标题 → 中文搜索恒为 0。方案（用户 2026-12-04 拍板
「方案 1」）：**不按 locale 另建文档**（2026-11-26 试过，德语搜索 32→0 已回滚），
在同一行加 ``search_text`` = 英文 title + 中文标题 + 品牌；中文查询走
``search_text``（icontains + compact 兜底）并在同一列上打分，英文查询保持
``MATCH(title)`` 逻辑不变。

覆盖：
- ``build_search_text`` / ``chinese_titles_for_spus`` 的口径（zh-CN 优先、strip、去重）；
- 重建时 ``search_text`` 被填充，且中文标题**批量**取（1 条查询，无 N+1）；
- 中文命中（含首次支持的三条中文商品名）、无关词 0 结果、中英混写；
- 英文分支零回归：非 CJK 查询**不查** ``search_text``。
"""

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext

from catalog.models import ProductSearchDocument, SpuTranslation
from catalog.search_normalize import normalize_query
from catalog.search_services import (
    build_search_text,
    chinese_titles_for_spus,
    rebuild_search_document,
    rebuild_search_documents,
    search_documents,
)
from catalog.tests.test_search import SearchFixtureBase


class BuildSearchTextTests(SimpleTestCase):
    """``search_text`` 的唯一构造口径（重建流程与一次性脚本共用）。"""

    def test_joins_title_chinese_title_and_brand(self):
        self.assertEqual(
            build_search_text("Yoga Workout Set", "瑜伽锻炼套装", "FitLine"),
            "Yoga Workout Set 瑜伽锻炼套装 FitLine",
        )

    def test_skips_empty_and_duplicate_parts(self):
        # 没有中文标题（全库 20 条）→ 只拼 title + brand，不留多余空格。
        self.assertEqual(
            build_search_text("USB Flash Drive", "", "Kingston"), "USB Flash Drive Kingston"
        )
        self.assertEqual(build_search_text("Title", "  ", ""), "Title")
        # 中文标题与原标题相同时不重复（去重无害）。
        self.assertEqual(build_search_text("Cable", "Cable", ""), "Cable")

    def test_strips_surrounding_whitespace(self):
        # 实测有 3 条 zh 标题带首尾空格，检索文本必须规整。
        self.assertEqual(build_search_text("Title", " 中文标题 ", ""), "Title 中文标题")


class ChineseTitleLookupTests(SearchFixtureBase):
    """``chinese_titles_for_spus``：zh-CN 优先、取第一条非空、空标题忽略。"""

    def make_translation(self, spu, locale, title):
        return SpuTranslation.objects.create(
            spu=spu, locale=locale, title=title, subtitle="", description=""
        )

    def test_prefers_zh_cn_over_other_zh_variants(self):
        document = self.seed_product(
            source_id="zh-precedence", title="Smart Watch", price="10.00", category=self.electronics
        )
        self.make_translation(document.spu, "zh-Hant", "智慧手錶")
        self.make_translation(document.spu, "zh-CN", "智能手表")
        self.assertEqual(chinese_titles_for_spus([document.spu_id]), {document.spu_id: "智能手表"})

    def test_ignores_empty_titles(self):
        document = self.seed_product(
            source_id="zh-empty", title="Plain Product", price="10.00", category=self.electronics
        )
        self.make_translation(document.spu, "zh-CN", "")
        self.assertEqual(chinese_titles_for_spus([document.spu_id]), {})

    def test_ignores_non_chinese_locales(self):
        document = self.seed_product(
            source_id="de-only", title="Plain Product 2", price="10.00", category=self.electronics
        )
        self.make_translation(document.spu, "de-DE", "Einfaches Produkt")
        self.assertEqual(chinese_titles_for_spus([document.spu_id]), {})


class ChineseSearchTests(SearchFixtureBase):
    def seed_bilingual(
        self,
        *,
        source_id,
        title,
        zh_title,
        price,
        category,
        brand_name=None,
    ):
        document = self.seed_product(
            source_id=source_id,
            title=title,
            price=price,
            category=category,
            brand_name=brand_name,
        )
        SpuTranslation.objects.create(
            spu=document.spu, locale="zh-CN", title=zh_title, subtitle="", description=""
        )
        return rebuild_search_document(document.spu, market=self.market)

    def seed_chinese_catalog(self):
        """三条「重建前中文搜不到」的商品 + 一条无关商品。"""

        self.yoga = self.seed_bilingual(
            source_id="yoga",
            title="Yoga Workout Set - High Waist Butt Lifter",
            zh_title="瑜伽锻炼套装 高腰设计 臀部提拉款",
            price="19.99",
            category=self.electronics,
        )
        self.heater = self.seed_bilingual(
            source_id="heater",
            title="DAHTEC 2000W Portable Ceramic Fan Heater",
            zh_title="便携式陶瓷材质风扇加热器 快速加热",
            price="39.99",
            category=self.electronics,
        )
        self.usb = self.seed_bilingual(
            source_id="usb",
            title="Metal USB Flash Drive, USB 2.0 Rotating",
            zh_title="金属制USB闪存盘 32GB",
            price="9.99",
            category=self.phones,
        )
        self.mug = self.seed_bilingual(
            source_id="mug",
            title="Ceramic Coffee Mug",
            zh_title="陶瓷咖啡杯",
            price="5.00",
            category=self.phones,
        )

    def test_rebuild_fills_search_text_with_chinese_title(self):
        document = self.seed_bilingual(
            source_id="filled",
            title="Wireless Earbuds Pro",
            zh_title="无线耳机 Pro",
            price="19.99",
            category=self.phones,
            brand_name="SoundCore",
        )
        self.assertEqual(document.search_text, "Wireless Earbuds Pro 无线耳机 Pro SoundCore")
        # 展示语义不变：title 仍是英文快照。
        self.assertEqual(document.title, "Wireless Earbuds Pro")

    def test_chinese_query_hits_chinese_title(self):
        self.seed_chinese_catalog()
        result = search_documents(market=self.market, query="瑜伽锻炼套装")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["items"][0]["spu_public_id"], str(self.yoga.spu.public_id))
        # 卡片标题仍是英文快照（中文标题只用于检索，不参与展示）。
        self.assertEqual(result["items"][0]["title"], "Yoga Workout Set - High Waist Butt Lifter")

    def test_chinese_multi_word_query_requires_every_term(self):
        self.seed_chinese_catalog()
        both = search_documents(market=self.market, query="便携式 风扇加热器")
        self.assertEqual(
            [item["spu_public_id"] for item in both["items"]], [str(self.heater.spu.public_id)]
        )
        # 第二个词不命中 → 0（多词 AND）。
        self.assertEqual(search_documents(market=self.market, query="便携式 电冰箱")["total"], 0)

    def test_unrelated_chinese_query_returns_clean_empty_state(self):
        self.seed_chinese_catalog()
        result = search_documents(market=self.market, query="火星基地")
        self.assertEqual(result["total"], 0)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["total_pages"], 0)

    def test_mixed_chinese_and_english_query_uses_both_titles(self):
        self.seed_chinese_catalog()
        # 「USB」只在英文标题里，「闪存盘」只在中文标题里：同一 search_text 都能中。
        result = search_documents(market=self.market, query="USB 闪存盘")
        self.assertEqual(
            [item["spu_public_id"] for item in result["items"]], [str(self.usb.spu.public_id)]
        )

    def test_chinese_query_scored_on_search_text_and_ranked(self):
        self.seed_chinese_catalog()
        result = search_documents(market=self.market, query="咖啡")
        self.assertGreater(result["total"], 0)
        first = result["items"][0]
        self.assertEqual(first["spu_public_id"], str(self.mug.spu.public_id))

    def test_english_branch_does_not_read_search_text(self):
        """非 CJK 查询保持原 MATCH/LIKE(title) 分支：中文标题里的英文词不参与。"""

        self.seed_bilingual(
            source_id="en-only",
            title="Ceramic Coffee Mug",
            zh_title="陶瓷咖啡杯 Pro Max",
            price="5.00",
            category=self.phones,
        )
        # 「pro」只在中文标题里：英文分支不查 search_text → 0。
        self.assertEqual(search_documents(market=self.market, query="pro")["total"], 0)
        # 英文标题本身照常命中。
        self.assertEqual(search_documents(market=self.market, query="mug")["total"], 1)
        # 中文查询走 CJK 分支，能命中中文标题。
        self.assertEqual(search_documents(market=self.market, query="咖啡杯")["total"], 1)

    def test_api_endpoint_supports_chinese_query(self):
        self.seed_chinese_catalog()
        response = self.client.get("/api/v1/search", {"q": "瑜伽锻炼套装"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["spu_public_id"], str(self.yoga.spu.public_id))

    def test_cjk_detection_covers_the_query_branch(self):
        """CJK 判定只影响分支选择，不改归一化结果（中文词原样保留）。"""

        self.assertEqual(normalize_query("金属制USB闪存盘"), "金属制usb闪存盘")
        self.assertEqual(normalize_query("瑜伽锻炼套装"), "瑜伽锻炼套装")


class ChineseSearchBatchingTests(SearchFixtureBase):
    def test_rebuild_documents_batches_chinese_titles(self):
        """全市场重建时中文标题只查 1 次（禁止 per-SPU N+1）。"""

        for index in range(4):
            document = self.seed_product(
                source_id=f"batch-zh-{index}",
                title=f"Batch Product {index}",
                price=f"{10 + index}.00",
                category=self.electronics,
            )
            SpuTranslation.objects.create(
                spu=document.spu,
                locale="zh-CN",
                title=f"批量商品 {index}",
                subtitle="",
                description="",
            )

        with CaptureQueriesContext(connection) as queries:
            written = rebuild_search_documents(market=self.market)

        self.assertEqual(written, 4)
        # 只数「按 zh 前缀批量取中文标题」的查询（``locale LIKE 'zh%'``）；
        # 重建本身还会按 locale 查译文（每 SPU 1 条，属既有逻辑）。
        zh_lookups = [
            query
            for query in queries.captured_queries
            if "spu_translation" in query["sql"] and "zh%" in query["sql"]
        ]
        self.assertEqual(len(zh_lookups), 1, "中文标题必须一次批量取，不能 per-SPU 查")
        for index in range(4):
            document = ProductSearchDocument.objects.get(title=f"Batch Product {index}")
            self.assertIn(f"批量商品 {index}", document.search_text)
