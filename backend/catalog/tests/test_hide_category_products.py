"""隐藏品类 + 商品平台下架的回归测试（2026-12-01 品类治理）。

覆盖：

1. 类目树接口不含 status=HIDDEN 的品类（含子孙）；
2. ``/s?category=<隐藏 slug>`` 返回 404 CATEGORY_NOT_FOUND（与正常类目可区分），
   隐藏品类下的商品在全局搜索 / 推荐位不再出现；
3. ``hide_category_products --apply`` 幂等：跑两次第二次统计全为 0；
4. 恢复流程：``--restore --apply`` 把类目标记回可见、平台下架报价恢复 ACTIVE、
   搜索文档重建；
5. 首页品类发现楼层锚点过滤指向隐藏品类的卡片。
"""

from io import StringIO

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from catalog.models import LocalCategory, ProductSearchDocument, Sku, Spu
from catalog.search_services import rebuild_search_document
from catalog.services import create_local_category
from catalog.tests.test_search import SearchFixtureBase
from content.campaign_services import campaign_payload
from content.models import HomeCampaignCard
from offers.models import Offer


class HideCategoryProductsTests(SearchFixtureBase):
    def setUp(self):
        super().setUp()
        self.health = create_local_category(
            name="Health & Wellness", slug="health-wellness", parent=None, sort_order=5
        )
        self.mobility = create_local_category(
            name="Mobility & Daily Living Aids",
            slug="mobility-daily-living-aids",
            parent=self.health,
            sort_order=1,
        )
        self.hidden_product = self.seed_product(
            source_id="wheelchair",
            title="Foldable Wheelchair Lite",
            price="99.00",
            category=self.mobility,
            brand_name="MoveEasy",
        )
        self.control_product = self.seed_product(
            source_id="kettle",
            title="Stainless Kettle 1.7L",
            price="19.00",
            category=self.electronics,
            brand_name="HomeKit",
        )

    def _apply_hide(self) -> dict:
        out = StringIO()
        call_command(
            "hide_category_products", "--slug", "mobility-daily-living-aids", "--apply", stdout=out
        )
        return self._parse_stats(out)

    def _parse_stats(self, out: StringIO) -> dict:
        stats = {}
        for line in out.getvalue().splitlines():
            key, _, value = line.strip().rpartition(": ")
            if key and value.isdigit():
                stats[key] = int(value)
        return stats

    # ① 类目树不含隐藏品类
    def test_category_tree_excludes_hidden_categories(self):
        call_command(
            "hide_category_products", "--slug", "mobility-daily-living-aids", "--apply", stdout=StringIO()
        )
        response = self.client.get(reverse("category-tree"))
        self.assertEqual(response.status_code, 200)
        slugs = {
            node["slug"]
            for root in response.json()["categories"]
            for node in [root, *root["children"]]
        }
        self.assertNotIn("mobility-daily-living-aids", slugs)
        self.assertIn("electronics", slugs)

    # ② 直接访问隐藏品类页 404，且全局搜索/推荐不再出现其商品
    def test_hidden_category_page_returns_404_and_products_vanish(self):
        # 下架前：品类页能搜到商品，全局搜索也能命中。
        page = self.client.get(reverse("storefront-search"), {"category": "mobility-daily-living-aids"})
        self.assertEqual(page.status_code, 200)
        titles = [item["title"] for item in page.json()["items"]]
        self.assertIn("Foldable Wheelchair Lite", titles)

        self._apply_hide()

        page = self.client.get(reverse("storefront-search"), {"category": "mobility-daily-living-aids"})
        self.assertEqual(page.status_code, 404)
        self.assertEqual(page.json()["error"]["code"], "CATEGORY_NOT_FOUND")

        search = self.client.get(reverse("storefront-search"), {"q": "wheelchair"})
        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.json()["total"], 0)

        recos = self.client.get(reverse("recommendations"))
        self.assertEqual(recos.status_code, 200)
        self.assertNotIn(
            "Foldable Wheelchair Lite", [item["title"] for item in recos.json()["items"]]
        )
        # 控制组商品不受影响。
        search = self.client.get(reverse("storefront-search"), {"q": "kettle"})
        self.assertEqual(search.json()["total"], 1)

    # ③ 命令口径 + 幂等（跑两次第二次统计全为 0）
    def test_command_apply_is_idempotent(self):
        first = self._apply_hide()
        self.assertEqual(first["categories_hidden"], 1)
        self.assertEqual(first["spus_deactivated"], 1)
        self.assertEqual(first["offers_platform_removed"], 1)
        self.assertEqual(first["search_documents_removed"], 1)

        spu = Spu.objects.get(pk=self.hidden_product.spu_id)
        self.assertEqual(spu.status, Spu.Status.INACTIVE)
        offer = Offer.objects.get(sku__spu=spu)
        self.assertEqual(offer.status, Offer.Status.INACTIVE)
        self.assertTrue(offer.removed_by_platform)
        self.assertIsNotNone(offer.removed_at)
        # Sku.status 恒为 ACTIVE（不表达下架的既有口径）。
        sku = Sku.objects.get(pk=offer.sku_id)
        self.assertEqual(sku.status, Sku.Status.ACTIVE)
        self.assertFalse(
            ProductSearchDocument.objects.filter(spu=spu).exists(),
            "平台下架后搜索文档必须删除",
        )
        self.mobility.refresh_from_db()
        self.assertEqual(self.mobility.status, LocalCategory.Status.HIDDEN)

        second = self._apply_hide()
        for key in (
            "categories_hidden",
            "spus_deactivated",
            "offers_platform_removed",
            "search_documents_removed",
        ):
            self.assertEqual(second.get(key, 0), 0, f"第二次执行 {key} 应为 0")

    # ④ 恢复流程：类目回可见 + 商品恢复 ACTIVE + 搜索文档重建
    def test_restore_flow_recovers_products(self):
        self._apply_hide()
        out = StringIO()
        call_command(
            "hide_category_products",
            "--slug",
            "mobility-daily-living-aids",
            "--restore",
            "--apply",
            stdout=out,
        )
        stats = self._parse_stats(out)
        self.assertEqual(stats["categories_shown"], 1)
        self.assertEqual(stats["offers_restored"], 1)
        self.assertEqual(stats["spus_reactivated"], 1)

        self.mobility.refresh_from_db()
        self.assertEqual(self.mobility.status, LocalCategory.Status.ACTIVE)
        offer = Offer.objects.get(sku__spu__pk=self.hidden_product.spu_id)
        self.assertEqual(offer.status, Offer.Status.ACTIVE)
        self.assertFalse(offer.removed_by_platform)
        spu = Spu.objects.get(pk=self.hidden_product.spu_id)
        self.assertEqual(spu.status, Spu.Status.ACTIVE)
        self.assertEqual(
            ProductSearchDocument.objects.filter(spu=spu, is_searchable=True).count(), 1
        )
        # 恢复后品类页与全局搜索均重新可见。
        search = self.client.get(reverse("storefront-search"), {"q": "wheelchair"})
        self.assertEqual(search.json()["total"], 1)

    # ⑥ 第二道防线：即使报价/商品被重新激活、搜索文档复建，隐藏品类也不回渗搜索
    def test_hidden_category_products_do_not_leak_back_into_search(self):
        self._apply_hide()
        # 模拟异常路径：SPU/Offer 被重新置回 ACTIVE 并重建搜索文档。
        spu = Spu.objects.get(pk=self.hidden_product.spu_id)
        spu.status = Spu.Status.ACTIVE
        spu.save(update_fields=["status", "updated_at"])
        Offer.objects.filter(sku__spu=spu).update(
            status=Offer.Status.ACTIVE, removed_by_platform=False, updated_at=timezone.now()
        )
        rebuild_search_document(spu, market=self.market)
        self.assertTrue(ProductSearchDocument.objects.filter(spu=spu, is_searchable=True).exists())

        search = self.client.get(reverse("storefront-search"), {"q": "wheelchair"})
        self.assertEqual(search.json()["total"], 0)
        recos = self.client.get(reverse("recommendations"))
        self.assertNotIn(
            "Foldable Wheelchair Lite", [item["title"] for item in recos.json()["items"]]
        )

    # ⑤ 首页品类发现楼层锚点过滤隐藏品类
    def test_home_discovery_floor_filters_hidden_category_anchor(self):
        HomeCampaignCard.objects.create(
            section=HomeCampaignCard.Section.DISCOVERY,
            title="Mobility",
            title_zh="护理辅具",
            href="/s?category=mobility-daily-living-aids",
            sort_order=1,
            enabled=True,
        )
        payload = campaign_payload("discovery")
        self.assertIn(
            "/s?category=mobility-daily-living-aids",
            [item.get("href") for item in payload["items"]],
        )

        self._apply_hide()

        payload = campaign_payload("discovery")
        items = (payload or {}).get("items") or []
        self.assertNotIn(
            "/s?category=mobility-daily-living-aids",
            [item.get("href") for item in items],
        )
