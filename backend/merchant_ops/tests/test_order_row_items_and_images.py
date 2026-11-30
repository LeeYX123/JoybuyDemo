"""商家订单列表行商品明细 + 一键下单商品选项图片（2026-12-01 补字段）。

两个缺陷（同批修复，分属两个接口文件）：

1. 商家订单**列表**行只给金额不给明细，前端只能显示「1 件」且无法展开多商品；
2. 一键下单向导的商品卡没有图：原来读 ``Spu.image_urls``，但真实库里几乎全空
   （17,894 个 ACTIVE SPU 只有 4 个有 ``image_urls``），图实际在媒体库
   ``MediaUsage(role="gallery")``。

本文件把「字段名 + 兜底顺序 + 查询条数恒定」钉死，防止后续被改回去。
"""

from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from catalog.models import Spu
from media.models import MediaAsset, MediaUsage
from offers.models import Offer
from orders.models import OrderItem

from .test_doc02_round3 import AutoOrderBase
from .test_merchant_modules import MerchantModuleTestBase

LIST_ITEM_KEYS = {"title", "quantity", "spu_public_id"}


class MerchantOrderListItemsTests(MerchantModuleTestBase):
    """商家订单列表：``items`` / ``items_count`` / ``items_quantity_total``。"""

    def _add_item(self, order, *, title, quantity, price="20.00"):
        """给子单再加一行商品（独立 SPU/SKU/Offer + 独立中文标题）。"""

        spu = Spu.objects.create(
            local_category=self.category,
            status=Spu.Status.ACTIVE,
            cost_price=Decimal("10.00"),
            retail_price=Decimal(price),
        )
        spu.translations.create(locale="zh-CN", title=title)
        sku = spu.skus.create(specification={}, specification_signature="extra")
        offer = Offer.objects.create(
            merchant=order.merchant,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal(price),
            cost_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
        )
        return OrderItem.objects.create(
            order=order.order,
            merchant_order=order,
            offer=offer,
            spu_public_id=str(spu.public_id),
            title=title,
            quantity=quantity,
            unit_price=Decimal(price),
            unit_cost=Decimal("10.00"),
            currency="GBP",
        )

    def _list_row(self, order):
        response = self.get("/api/v1/merchant/orders")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        return next(row for row in payload["items"] if row["id"] == str(order.public_id))

    def test_two_products_row_carries_items_and_quantity_total(self):
        order = self.make_order(quantity=2)  # 第一行：演示商品 ×2
        self._add_item(order, title="第二件商品", quantity=3)

        row = self._list_row(order)

        self.assertEqual(row["items_count"], 2)
        self.assertEqual(row["items_quantity_total"], 5)
        # 商家端前端先读 ``total_quantity``，别名必须同值。
        self.assertEqual(row["total_quantity"], 5)
        self.assertEqual(len(row["items"]), 2)
        self.assertEqual([item["quantity"] for item in row["items"]], [2, 3])
        self.assertEqual({item["title"] for item in row["items"]}, {"演示商品", "第二件商品"})
        # 列表分支保持轻量：只给三键，不带图片/单价/小计。
        for item in row["items"]:
            self.assertEqual(set(item), LIST_ITEM_KEYS)
        # 旧字段 ``quantity`` 仍是首行数量（不破坏既有调用方）。
        self.assertEqual(row["quantity"], 2)

    def test_single_product_three_units(self):
        order = self.make_order(quantity=3)

        row = self._list_row(order)

        self.assertEqual(row["items_count"], 1)
        self.assertEqual(row["items_quantity_total"], 3)
        self.assertEqual(row["total_quantity"], 3)
        self.assertEqual(row["items"][0]["quantity"], 3)

    def test_items_capped_at_twenty_rows_but_quantity_total_is_full(self):
        """超过 20 行时只截断 ``items``，行数与数量合计仍按全部行统计。"""

        order = self.make_order(quantity=1)
        for index in range(24):
            self._add_item(order, title=f"批量商品 {index}", quantity=1)

        row = self._list_row(order)

        self.assertEqual(len(row["items"]), 20)
        self.assertEqual(row["items_count"], 25)
        self.assertEqual(row["items_quantity_total"], 25)
        self.assertEqual(row["total_quantity"], 25)

    def test_list_query_count_does_not_grow_with_orders(self):
        """列表 SQL 条数与订单数无关（预取 + 批量译文，禁止逐单查库）。"""

        self.make_order(quantity=2)
        # 先打一次「热」请求：首次调用会多一条一次性查询（会话/权限缓存预热），
        # 与订单数无关，不算进对比基线。
        self.get("/api/v1/merchant/orders")
        with CaptureQueriesContext(connection) as single:
            first = self.get("/api/v1/merchant/orders")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(len(first.json()["items"]), 1)

        for _index in range(5):
            self.make_order(quantity=2)
        with CaptureQueriesContext(connection) as many:
            response = self.get("/api/v1/merchant/orders")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(len(response.json()["items"]), 6)

        self.assertEqual(
            len(single.captured_queries),
            len(many.captured_queries),
            f"1 单 {len(single.captured_queries)} 条 vs 6 单 {len(many.captured_queries)} 条",
        )
        # 上限写死，翻倍订单数也不能破（含会话/计数/预取/批量译文）。
        self.assertLessEqual(len(many.captured_queries), 20)


class AutoOrderOptionsImageTests(AutoOrderBase):
    """一键下单商品选项：``items[].image`` 兜底链。"""

    def _options(self):
        response = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        items = response.json()["items"]
        self.assertEqual(len(items), 1)
        return items[0]

    def _link_gallery(self, spu, *, relative_path="products/original/aa/bb/orig.webp"):
        now = timezone.now()
        asset = MediaAsset.objects.create(
            sha256="b" * 64,
            kind=MediaAsset.Kind.PRODUCT,
            relative_path=relative_path,
            mime_type="image/webp",
            first_seen_at=now,
            last_seen_at=now,
        )
        MediaUsage.objects.create(
            asset=asset,
            content_type=ContentType.objects.get_for_model(Spu),
            object_id=spu.pk,
            role="gallery",
        )
        return asset

    def test_image_comes_from_gallery_media(self):
        asset = self._link_gallery(self.spu)

        self.assertEqual(self._options()["image"], f"/media/{asset.relative_path}")

    def test_gallery_first_image_wins_over_image_urls(self):
        asset = self._link_gallery(self.spu)
        Spu.objects.filter(pk=self.spu.pk).update(
            image_urls=["https://cdn.example.com/spu-first.webp"]
        )

        self.assertEqual(self._options()["image"], f"/media/{asset.relative_path}")

    def test_falls_back_to_image_urls_without_gallery(self):
        Spu.objects.filter(pk=self.spu.pk).update(
            image_urls=["https://cdn.example.com/spu-first.webp"]
        )

        self.assertEqual(self._options()["image"], "https://cdn.example.com/spu-first.webp")

    def test_empty_string_when_no_image_at_all(self):
        self.assertEqual(self._options()["image"], "")

    def test_offers_do_not_carry_images(self):
        self._link_gallery(self.spu)

        self.assertNotIn("image", self._options()["offers"][0])
