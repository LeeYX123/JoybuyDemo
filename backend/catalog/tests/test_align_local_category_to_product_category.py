"""``align_local_category_to_product_category`` 的针对性测试（2026-12-01）。

品类页混入其它一级品类商品的根因：SPU 的 ``local_category``（爬虫任务菜单
节点口径）与 ``product_category``（源站商品类目口径，权威）根域不一致，且
重导分支「已有类目不覆盖」让错误永久粘住。本命令只把**根域冲突**的 SPU 重指
到 ``product_category.local_category``。覆盖：DRY RUN 只读；--apply 写库并
重建搜索文档；同根域二级差异不动；活动商品/映射未回填商品跳过；重跑幂等。
"""

import io
import json
import tempfile
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from catalog.models import LocalCategory, ProductCategory, ProductSearchDocument, SourceCatalog, Spu

COMMAND = "align_local_category_to_product_category"


class AlignLocalCategoryToProductCategoryTests(TestCase):
    def setUp(self):
        self.catalog = SourceCatalog.objects.create(
            source_system="joybuy_uk", display_name="Joybuy UK"
        )
        self.local = {}
        for slug, depth, path in (
            ("games-accessories", 0, "/games-accessories/"),
            ("home-living", 0, "/home-living/"),
        ):
            self.local[slug] = LocalCategory.objects.create(
                name=slug, slug=slug, depth=depth, path=path
            )
        self.local["consoles"] = LocalCategory.objects.create(
            name="主机",
            slug="consoles",
            depth=1,
            path="/games-accessories/consoles/",
            parent=self.local["games-accessories"],
        )
        self.local["controllers"] = LocalCategory.objects.create(
            name="手柄",
            slug="controllers",
            depth=1,
            path="/games-accessories/controllers/",
            parent=self.local["games-accessories"],
        )
        self.local["furniture"] = LocalCategory.objects.create(
            name="家具",
            slug="furniture",
            depth=1,
            path="/home-living/furniture/",
            parent=self.local["home-living"],
        )
        # 源站 Gaming 类目：映射回填到 games-accessories 一级。
        self.gaming_pc = self._product_category("3501", "PC Gaming", 1, "/3501/")
        self.gaming_pc.local_category = self.local["games-accessories"]
        self.gaming_pc.save()
        # 源站家具类目：映射回填到 home-living 一级。
        self.furniture_pc = self._product_category("1808", "Furniture", 1, "/1808/")
        self.furniture_pc.local_category = self.local["home-living"]
        self.furniture_pc.save()
        # 源站类目但映射未回填（34 条待确认清单同款）：跳过。
        self.unmapped_pc = self._product_category("4625", "Camping", 1, "/4625/")

    def _product_category(self, source_id, name, depth, path):
        return ProductCategory.objects.create(
            catalog=self.catalog,
            source_id=source_id,
            name=name,
            depth=depth,
            path=path,
        )

    def _spu(self, local_category, product_category, is_activity=False):
        return Spu.objects.create(
            local_category=local_category,
            product_category=product_category,
            is_activity=is_activity,
        )

    def test_dry_run_does_not_write(self):
        cross_root = self._spu(self.local["consoles"], self.furniture_pc)
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            call_command(COMMAND, "--output-dir", tmp, stdout=out)

            cross_root.refresh_from_db()
            self.assertEqual(cross_root.local_category.slug, "consoles")
            self.assertFalse((Path(tmp) / "backup_local_category.json").exists())
            self.assertIn("to_align=1", out.getvalue())
            self.assertIn("DRY RUN", out.getvalue())

    def test_apply_repoints_cross_root_spus_and_rebuilds_docs(self):
        cross_root = self._spu(self.local["consoles"], self.furniture_pc)
        with tempfile.TemporaryDirectory() as tmp:
            # 没有搜索文档的 SPU：不触发重建（无 ACTIVE offer 的市场本来就没有文档）。
            with mock.patch(
                "catalog.management.commands.align_local_category_to_product_category"
                ".rebuild_search_document"
            ) as rebuild:
                call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=io.StringIO())
                rebuild.assert_not_called()

            cross_root.refresh_from_db()
            self.assertEqual(cross_root.local_category.slug, "home-living")

            backup = json.loads((Path(tmp) / "backup_local_category.json").read_text("utf-8"))
            self.assertEqual(len(backup["rows"]), 1)
            self.assertEqual(backup["rows"][0]["local_category_before"], "consoles")
            self.assertEqual(backup["rows"][0]["local_category_after"], "home-living")
            self.assertEqual(backup["rows"][0]["spu_public_id"], str(cross_root.public_id))

    def test_same_root_child_difference_is_untouched(self):
        # 任务节点 = 主机、源站映射 = 游戏（同一根域的二级差异）：人工精修口径
        # 保留，不重指。
        same_root = self._spu(self.local["consoles"], self.gaming_pc)
        with tempfile.TemporaryDirectory() as tmp:
            call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=io.StringIO())
        same_root.refresh_from_db()
        self.assertEqual(same_root.local_category.slug, "consoles")

    def test_activity_and_unmapped_product_category_are_skipped(self):
        activity = self._spu(self.local["consoles"], self.furniture_pc, is_activity=True)
        unmapped = self._spu(self.local["consoles"], self.unmapped_pc)
        no_pc = Spu.objects.create(local_category=self.local["consoles"])
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=out)
        for spu in (activity, unmapped, no_pc):
            spu.refresh_from_db()
            self.assertEqual(spu.local_category.slug, "consoles")
        self.assertIn("to_align=0", out.getvalue())

    def test_rerun_is_idempotent(self):
        self._spu(self.local["consoles"], self.furniture_pc)
        with tempfile.TemporaryDirectory() as tmp:
            call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=io.StringIO())
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=out)
            self.assertIn("to_align=0", out.getvalue())
            backup = json.loads((Path(tmp) / "backup_local_category.json").read_text("utf-8"))
            self.assertEqual(backup["rows"], [])

    def test_rebuilds_existing_market_documents_of_affected_spus(self):
        from offers.models import Currency, Locale, Market

        spu = self._spu(self.local["consoles"], self.furniture_pc)
        currency, _ = Currency.objects.get_or_create(
            code="GBP",
            defaults={"name": "Pound", "symbol": "£", "exponent": 2, "is_active": True},
        )
        locale, _ = Locale.objects.get_or_create(
            code="en-GB",
            defaults={
                "language_code": "en",
                "region_code": "GB",
                "name": "English (UK)",
                "native_name": "English (UK)",
                "is_active": True,
            },
        )
        market, _ = Market.objects.get_or_create(
            code="GB",
            defaults={
                "name": "United Kingdom",
                "default_locale": locale,
                "time_zone": "Europe/London",
                "default_currency": currency,
            },
        )
        ProductSearchDocument.objects.create(
            spu=spu, market=market, locale_code="en-GB", title="x"
        )
        with mock.patch(
            "catalog.management.commands.align_local_category_to_product_category"
            ".rebuild_search_document"
        ) as rebuild:
            with tempfile.TemporaryDirectory() as tmp:
                call_command(COMMAND, "--apply", "--output-dir", tmp, stdout=io.StringIO())
        self.assertEqual(rebuild.call_count, 1)
        self.assertEqual(rebuild.call_args.kwargs["market"], market)
