"""商品池「多规格同价」修复的针对性测试（2026-12-01）。

背景（用户报的 P0）：商品池列表从 2026-11-29 起一行一个 SKU，但价格一直取
SPU 级 ``spu.retail_price`` / ``spu.cost_price``，同一个 SPU 的每个规格行都拿到
同一个数字，看起来就是「256G/512G/1TB/2TB 全部同价」。

修复后每行新增 ``sku_price`` / ``sku_cost``（与来源标记 ``sku_price_source`` /
``sku_cost_source``），取值口径：

* 零售价：本规格自营 ACTIVE 报价 → 本规格全部 ACTIVE 报价最低价 → SPU 兜底；
* 成本价：本规格自营 ACTIVE 成本快照 → SPU 成本 → 本规格最低 ACTIVE 报价成本。

覆盖：
1. 每个规格行拿到自己的自营价（不被更便宜的其他商家盖掉）；
2. 没有自营报价 → 回落到最低 ACTIVE 报价（INACTIVE 更低价不参与）；
3. 没有任何报价 → 回落 SPU 价（含无规格占位行）；
4. 成本价三级兜底；
5. 列表 SQL 条数不随页内 SKU 数增长（价格聚合与既有 Offer 统计共用一条 SQL）。
"""

import json
from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from merchant_ops.tests.test_multi_sku_consistency import (
    AdminSessionMixin,
    MultiSkuDataMixin,
)
from merchants.models import Merchant
from merchants.services import SELF_OPERATED_MERCHANT_ID
from offers.models import Offer


def _json_length(raw):
    """SQLite 版 ``JSON_LENGTH``（MySQL 内置函数）。

    商品池列表的详情摘要用 ``JSON_LENGTH`` 只取区块数（避免拉整块 JSON），
    这是既有的 MySQL-only 依赖。SQLite 没有该函数，测试进程里补一个最小实现，
    让本组用例可以在 ``DJANGO_DATABASE_ENGINE=sqlite`` 下运行。
    """

    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return len(value) if isinstance(value, (list, dict, str)) else None


def _enable_sqlite_json_length():
    if connection.vendor != "sqlite":
        return
    connection.ensure_connection()
    connection.connection.create_function("JSON_LENGTH", 1, _json_length)


class PoolSkuPriceTests(AdminSessionMixin, MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        _enable_sqlite_json_length()
        self._login_admin()
        # 自营 = 系统导入商家（merchants/migrations/0002 种子行，pk 恒为 1）。
        self.self_operated = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
        self.assertEqual(self.self_operated.slug, "joybuy-self-operated-import")

    def _rows_by_sku(self):
        payload = self.client.get("/api/v1/admin/products?page_size=100").json()
        return payload, {row["sku_id"]: row for row in payload["items"] if row["sku_id"]}

    def test_each_sku_row_gets_its_own_self_operated_price(self):
        """用户举例的形态：同一 SPU 多规格、自营逐规格定价，行价格必须各不相同。"""
        spu, skus = self.make_spu(title="多规格同价复现", price="10.00", sku_count=3)
        expected = ["11.00", "22.00", "33.00"]
        for sku, price in zip(skus, expected, strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price, cost="9.00")
        # 另一商家对全部规格都报同一个更低价：展示仍以自营价为准（平台自营直售）。
        for sku in skus:
            self.make_offer(spu, sku=sku, merchant=self.other_merchant, price="5.00", cost="4.00")

        payload, rows = self._rows_by_sku()
        self.assertEqual(payload["total"], 3)
        for sku, price in zip(skus, expected, strict=True):
            row = rows[str(sku.public_id)]
            self.assertEqual(row["sku_price"], price)
            self.assertEqual(row["sku_price_source"], "SELF_OPERATED")
            self.assertEqual(row["sku_cost"], "9.00")
            self.assertEqual(row["sku_cost_source"], "SELF_OPERATED")
            # 旧字段语义不变：price / cost 仍是 SPU 建议价（选择器、活动商品页在用）。
            self.assertEqual(row["price"], "10.00")
            self.assertIsNone(row["cost"])  # SPU 没有成本价 → None，不伪造 0
        self.assertEqual(len({row["sku_price"] for row in rows.values()}), 3)

    def test_sku_price_falls_back_to_lowest_active_offer(self):
        spu, skus = self.make_spu(price="30.00", sku_count=2)
        # 自营只有 INACTIVE 报价（更便宜）：不参与 ACTIVE 取价。
        self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.self_operated,
            status=Offer.Status.INACTIVE,
            price="1.00",
            cost="1.00",
        )
        self.make_offer(spu, sku=skus[0], merchant=self.merchant, price="18.00", cost="12.00")
        self.make_offer(spu, sku=skus[0], merchant=self.other_merchant, price="21.00", cost="13.00")

        _payload, rows = self._rows_by_sku()
        row = rows[str(skus[0].public_id)]
        self.assertEqual(row["sku_price"], "18.00")
        self.assertEqual(row["sku_price_source"], "LOWEST_ACTIVE_OFFER")
        # 两个商家都没设 SPU 成本价 → 用最低 ACTIVE 成本快照并如实标来源。
        self.assertEqual(row["sku_cost"], "12.00")
        self.assertEqual(row["sku_cost_source"], "OFFER")
        # 同一 SPU 的另一个规格没有任何报价 → 回落 SPU 价。
        sibling = rows[str(skus[1].public_id)]
        self.assertEqual(sibling["sku_price"], "30.00")
        self.assertEqual(sibling["sku_price_source"], "SPU_FALLBACK")

    def test_sku_price_and_cost_fall_back_to_spu_level_values(self):
        spu, skus = self.make_spu(price="30.00", sku_count=1)
        # SPU 上有人工录入的成本价：规格没报价时用它兜底。
        type(spu).objects.filter(pk=spu.pk).update(cost_price="20.00")

        _payload, rows = self._rows_by_sku()
        row = rows[str(skus[0].public_id)]
        self.assertEqual(row["sku_price"], "30.00")
        self.assertEqual(row["sku_price_source"], "SPU_FALLBACK")
        self.assertEqual(row["sku_cost"], "20.00")
        self.assertEqual(row["sku_cost_source"], "SPU_FALLBACK")
        self.assertEqual(row["pool_status"], "UNLISTED")

    def test_orphan_spu_row_keeps_spu_price_and_null_sku(self):
        """无 SKU 的占位行继续显示（前端规格列显示「无规格」），价格用 SPU 值。"""
        spu, _skus = self.make_spu(title="无规格商品", price="42.00", sku_count=0)

        payload, _rows = self._rows_by_sku()
        orphan = next(row for row in payload["items"] if row["id"] == str(spu.public_id))
        self.assertIsNone(orphan["sku_id"])
        self.assertEqual(orphan["sku_price"], "42.00")
        self.assertEqual(orphan["sku_price_source"], "SPU_FALLBACK")
        self.assertEqual(orphan["spec_label"], "")

    def test_restore_after_unpublish_keeps_each_spec_price(self):
        """下架 → 恢复不得重新定价：恢复后逐规格价格仍是各自原价。

        旧行为会把 current_price 重置成 spu.retail_price（1499），
        2599 的规格一次「下架→恢复」就被抹平，这是「所有规格同价」的另一半。
        """
        spu, skus = self.make_spu(title="恢复保价商品", price="1499.00", sku_count=2)
        # 文档 04 M05：恢复在售要求商家已补录折扣（自营导入商家默认未补）。
        Merchant.objects.filter(pk=self.self_operated.pk).update(
            discount_rate=Decimal("0.01"), activity_discount_rate=Decimal("0.01")
        )
        expected = {}
        for sku, price in zip(skus, ("1699.00", "2599.00"), strict=True):
            self.make_offer(spu, sku=sku, merchant=self.self_operated, price=price, cost="1199.20")
            expected[str(sku.public_id)] = price

        for sku in skus:
            unpublish = self.post_json(
                f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "unpublish"}
            )
            self.assertEqual(unpublish.status_code, 200, unpublish.content)
        for sku in skus:
            publish = self.post_json(
                f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "publish"}
            )
            self.assertEqual(publish.status_code, 200, publish.content)

        _payload, rows = self._rows_by_sku()
        self.assertEqual({sku_id: row["sku_price"] for sku_id, row in rows.items()}, expected)
        for row in rows.values():
            self.assertEqual(row["sku_price_source"], "SELF_OPERATED")

    def test_pool_list_query_count_does_not_grow_with_page_skus(self):
        """价格聚合必须批量取：页内 SKU 数变化时 SQL 条数不变。"""
        for index in range(4):
            spu, skus = self.make_spu(title=f"分页商品{index}", price="20.00", sku_count=3)
            for sku in skus:
                self.make_offer(spu, sku=sku, merchant=self.self_operated, price="20.00")
        # 预热 ContentType 等进程级缓存，避免首请求多 1 条查询造成误判。
        self.client.get("/api/v1/admin/products?page_size=1")
        with CaptureQueriesContext(connection) as few:
            small = self.client.get("/api/v1/admin/products?page=1&page_size=2")
        with CaptureQueriesContext(connection) as many:
            large = self.client.get("/api/v1/admin/products?page=1&page_size=10")
        self.assertEqual(len(small.json()["items"]), 2)
        self.assertEqual(len(large.json()["items"]), 10)
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))
