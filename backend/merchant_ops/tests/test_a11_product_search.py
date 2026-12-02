"""A-11（2026-12-02）：商品搜索性能改造——形态分流 + ID 左锚定前缀 的行为测试。

四个入口一次覆盖：商品池、报价下拉、一键下单（列表 + 选品）、商家端订单列表。
断言三件事：

1. 完整 UUID / 8 位前缀都能命中（走 ID 分支），**中间片段不再命中**
   （老 ``public_id__icontains`` 是两侧模糊，中间片段也会命中）；
2. 关键词仍按 G-05/A-01 的归一化口径命中（``picker18`` ↔ ``Picker 18``）；
3. SQL 侧只允许左锚定 ``LIKE 'xxx%'``，不允许出现 ``%xxx%`` 或
   ``public_id__icontains``。
"""

from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from catalog.models import Spu, SpuTranslation
from merchant_ops.search_utils import (
    apply_text_or_id_filter,
    build_snapshot_title_q,
    build_title_search_q,
    is_uuid_like,
    rank_applies,
)
from merchant_ops.tests.test_admin_picker_search import PickerSearchTestBase
from orders.models import AutoOrderTask, MerchantOrder, Order, OrderItem


class UuidLikeShapeTests(TestCase):
    def test_is_uuid_like(self):
        self.assertTrue(is_uuid_like("947910f2"))
        self.assertTrue(is_uuid_like(" 947910F2 "))  # 大写 / 前后空格都算 UUID 形态
        self.assertTrue(is_uuid_like("947910f2-fd0a-42cb-a4a7-d7651844dbf0"))
        self.assertFalse(is_uuid_like("iphone18"))
        self.assertFalse(is_uuid_like("94791"))  # 不足 6 位
        self.assertFalse(is_uuid_like(""))  # 纯空格/空串
        self.assertFalse(is_uuid_like("   "))

    def test_rank_only_for_text_queries(self):
        self.assertFalse(rank_applies("947910f2"))
        self.assertFalse(rank_applies("   "))
        self.assertTrue(rank_applies("iphone18"))


class ApplyTextOrIdFilterSqlTests(TestCase):
    def test_full_uuid_uses_equality_and_skips_title_subquery(self):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("20.00"))
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="Picker 18 演示")
        queryset = apply_text_or_id_filter(
            Spu.objects.all(),
            str(spu.public_id),
            title_q_builder=build_title_search_q,
            id_field="public_id",
        )
        sql = str(queryset.query)
        self.assertEqual(queryset.count(), 1)
        self.assertIn("`public_id` =", sql)
        self.assertNotIn("spu_translation", sql)  # UUID 形态不拼标题子查询
        self.assertNotIn("LIKE", sql)

    def test_prefix_uses_left_anchored_like(self):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("20.00"))
        prefix = str(spu.public_id)[:8]
        queryset = apply_text_or_id_filter(
            Spu.objects.all(),
            prefix,
            title_q_builder=build_title_search_q,
            id_field="public_id",
        )
        sql = str(queryset.query)
        self.assertEqual([row.pk for row in queryset], [spu.pk])
        self.assertIn("LIKE", sql)
        self.assertNotIn(f"%{prefix}", sql)  # 不允许两侧模糊
        self.assertNotIn("public_id__icontains", sql)

    def test_middle_fragment_does_not_match(self):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("20.00"))
        middle = str(spu.public_id)[8:16]
        queryset = apply_text_or_id_filter(
            Spu.objects.all(),
            middle,
            title_q_builder=build_title_search_q,
            id_field="public_id",
        )
        self.assertEqual(queryset.count(), 0)

    def test_blank_query_is_no_filter(self):
        queryset = apply_text_or_id_filter(
            Spu.objects.all(), "   ", title_q_builder=build_title_search_q, id_field="public_id"
        )
        self.assertNotIn("WHERE", str(queryset.query))

    def test_snapshot_title_normalises_compact_word(self):
        condition = build_snapshot_title_q("picker 18", field="items__title")
        sql = str(condition)
        self.assertIn("picker 18", sql)
        self.assertIn("picker18", sql)


class ProductSearchEntryTests(PickerSearchTestBase):
    """四个入口各打一组：完整 UUID / 8 位前缀 / 关键词。"""

    def make_spu(self, title="Picker 18 演示商品"):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("20.00"))
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        return spu

    def test_pool_entry_uuid_prefix_and_keyword(self):
        spu = self.make_spu()
        prefix = str(spu.public_id)[:8]
        full = self.client.get(f"/api/v1/admin/products?q={spu.public_id}")
        partial = self.client.get(f"/api/v1/admin/products?q={prefix}")
        middle = self.client.get(f"/api/v1/admin/products?q={str(spu.public_id)[8:16]}")
        keyword = self.client.get("/api/v1/admin/products?q=picker18")
        for response in (full, partial, keyword):
            self.assertEqual(response.status_code, 200)
            self.assertIn(str(spu.public_id), [item["id"] for item in response.json()["items"]])
        self.assertNotIn(str(spu.public_id), [item["id"] for item in middle.json()["items"]])

    def test_offers_entry_uuid_prefix_and_keyword(self):
        spu = self.make_spu(title="Offer Picker 18")
        offer = self.make_offer(spu)
        prefix = str(offer.public_id)[:8]
        partial = self.client.get(f"/api/v1/admin/offers?q={prefix}")
        full = self.client.get(f"/api/v1/admin/offers?q={offer.public_id}")
        keyword = self.client.get("/api/v1/admin/offers?q=offerpicker18")
        for response in (partial, full, keyword):
            self.assertEqual(response.status_code, 200)
            self.assertIn(str(offer.public_id), [item["id"] for item in response.json()["items"]])
        # 商家名称/编号分支在关键词形态下仍然有效
        by_merchant = self.client.get("/api/v1/admin/offers?q=演示杂货铺")
        self.assertIn(str(offer.public_id), [item["id"] for item in by_merchant.json()["items"]])

    def test_auto_order_options_uuid_prefix(self):
        spu = self.make_spu(title="Auto Picker 18")
        self.make_offer(spu)
        prefix = str(spu.public_id)[:8]
        response = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id=JYMPICKER100&q={prefix}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(str(spu.public_id), [item["id"] for item in response.json()["items"]])

    def _make_auto_order_task(self, title="Auto 列表 Picker 18"):
        buyer = BuyerAccount.objects.create(email="a11-auto@joybuy.test", password="x")
        spu = self.make_spu(title=title)
        offer = self.make_offer(spu)
        return AutoOrderTask.objects.create(
            account=buyer,
            merchant=self.merchant,
            offer=offer,
            product_title=title,
            quantity=1,
            trigger_at=timezone.now() + timedelta(hours=1),
        )

    def test_auto_order_list_keyword_and_uuid(self):
        task = self._make_auto_order_task()
        by_keyword = self.client.get("/api/v1/admin/auto-orders?q=picker18")
        by_uuid = self.client.get(f"/api/v1/admin/auto-orders?q={str(task.public_id)[:8]}")
        by_merchant = self.client.get("/api/v1/admin/auto-orders?q=JYMPICKER100")
        self.assertEqual(by_keyword.status_code, 200)
        self.assertIn(str(task.public_id), [item["id"] for item in by_keyword.json()["items"]])
        self.assertIn(str(task.public_id), [item["id"] for item in by_uuid.json()["items"]])
        self.assertIn(str(task.public_id), [item["id"] for item in by_merchant.json()["items"]])

    def test_merchant_order_entry_title_and_order_id(self):
        spu = self.make_spu(title="Order Picker 18")
        offer = self.make_offer(spu)
        buyer = BuyerAccount.objects.create(email="a11-order@joybuy.test", password="x")
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal("20.00"),
            shipping_cost=Decimal("0"),
            total=Decimal("20.00"),
            shipping_address={"region": "London"},
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        merchant_order = MerchantOrder.objects.create(
            order=order,
            merchant=self.merchant,
            currency=self.currency.code,
            items_total=Decimal("20.00"),
            cost_total=Decimal("10.00"),
            tracking_reference="JBA11TEST",
        )
        OrderItem.objects.create(
            order=order,
            merchant_order=merchant_order,
            offer=offer,
            spu_public_id=str(spu.public_id),
            title="Order Picker 18",
            quantity=1,
            unit_price=Decimal("20.00"),
            currency=self.currency.code,
        )
        # 商家端会话：本测试只验证 _filtered_queryset 的口径（视图层鉴权另有测试）。
        from merchant_ops.views_merchant_orders import _filtered_queryset

        class _Request:
            def __init__(self, params):
                self.query_params = params
                self.merchant = self_merchant

        self_merchant = self.merchant
        for query in ("orderpicker18", "Order Picker", "JBA11TEST", str(merchant_order.public_id)):
            ids = [
                str(value)
                for value in _filtered_queryset(_Request({"q": query})).values_list(
                    "public_id", flat=True
                )
            ]
            self.assertIn(str(merchant_order.public_id), ids, msg=f"q={query}")
