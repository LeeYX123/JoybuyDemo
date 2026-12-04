"""商品池 ``pool_status`` 行级筛选的针对性测试（2026-12-04）。

背景（用户报障）：商品池里对**单规格**商品点【下架此规格】后，该行仍出现在
「全部商品」里。根因是规格级下架只把该 SKU 的 ACTIVE Offer 置
``removed_by_platform=True``，**不改 SPU 状态**（2026-11-29 Q13=A），而列表
tab 只按 SPU ``status`` 过滤。

修复：``GET /admin/products`` 新增 ``pool_status``（逗号分隔，行级池状态，
与每行 payload 的 ``pool_status`` 同口径），前端各 tab 上送
``status`` + ``pool_status``；「已下架」tab 用 ``status_match=any`` 把两者
改为 OR（既要能看到整品下架，也要能看到规格下架）。

覆盖：
1. 单规格下架 → 从「全部商品/可售」消失，在「已下架」可找到并能恢复；
2. 多规格只下架其中一个 → 只有该规格行消失，其它规格仍在（不能被整表隐藏）；
3. 整品下架 → 全部规格行消失（走 SPU INACTIVE 路径）；
4. 不传 ``pool_status`` 时行为与旧版完全一致（向后兼容）；
5. ``total`` 与分页行数一致、``q`` 与 tab 组合正确、无规格占位行算 UNLISTED。
"""

from unittest.mock import patch

from django.test import TestCase

from catalog.models import Spu
from merchant_ops.tests.test_multi_sku_consistency import (
    AdminSessionMixin,
    MultiSkuDataMixin,
)
from merchant_ops.tests.test_pool_sku_prices import _enable_sqlite_json_length
from offers.models import Offer

ALL_TAB = "status=ACTIVE,DRAFT&pool_status=LISTED,UNLISTED"
ACTIVE_TAB = "status=ACTIVE&pool_status=LISTED"
REMOVED_TAB = "status=INACTIVE&pool_status=PLATFORM_REMOVED&status_match=any"
DRAFT_TAB = "status=DRAFT&pool_status=LISTED,UNLISTED"


class PoolStatusFilterTests(AdminSessionMixin, MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        _enable_sqlite_json_length()
        self._login_admin()

    def _list(self, query="", *, page=1, page_size=100):
        url = f"/api/v1/admin/products?page={page}&page_size={page_size}"
        if query:
            url = f"{url}&{query}"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def _sku_ids(self, payload):
        return {row["sku_id"] for row in payload["items"]}

    def _unpublish_sku(self, sku):
        with patch("catalog.search_services.refresh_spu_search_documents", return_value=0):
            return self.post_json(
                f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "unpublish"}
            )

    def _publish_sku(self, sku):
        with patch("catalog.search_services.refresh_spu_search_documents", return_value=0):
            return self.post_json(
                f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "publish"}
            )

    def _unpublish_product(self, spu):
        with patch("catalog.search_services.refresh_spu_search_documents", return_value=0):
            return self.post_json(
                f"/api/v1/admin/products/{spu.public_id}/actions", {"action": "unpublish"}
            )

    # 1. 单规格下架（用户报障的形态）
    def test_single_sku_unpublish_leaves_all_and_active_tabs_then_restore_brings_back(self):
        spu, skus = self.make_spu(title="单规格下架复现", sku_count=1)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant)

        before = self._list(ALL_TAB)
        self.assertEqual(before["total"], 1)
        self.assertEqual(self._sku_ids(before), {str(skus[0].public_id)})

        response = self._unpublish_sku(skus[0])
        self.assertEqual(response.status_code, 200, response.content)

        # 「全部商品」「可售」里立即消失
        self.assertEqual(self._list(ALL_TAB)["total"], 0)
        self.assertEqual(self._list(ACTIVE_TAB)["total"], 0)
        # SPU 状态没变（Q13=A）：仍能在「已下架」按行级池状态找回
        removed = self._list(REMOVED_TAB)
        self.assertEqual(removed["total"], 1)
        row = removed["items"][0]
        self.assertEqual(row["sku_id"], str(skus[0].public_id))
        self.assertEqual(row["status"], Spu.Status.ACTIVE)
        self.assertEqual(row["pool_status"], "PLATFORM_REMOVED")

        # 【恢复此规格】→ 回到在售并重新出现在「全部商品」
        response = self._publish_sku(skus[0])
        self.assertEqual(response.status_code, 200, response.content)
        restored = self._list(ALL_TAB)
        self.assertEqual(restored["total"], 1)
        self.assertEqual(restored["items"][0]["pool_status"], "LISTED")
        self.assertEqual(self._list(REMOVED_TAB)["total"], 0)

    # 2. 多规格只下架其中一个：其它规格行必须仍在
    def test_multi_sku_unpublish_hides_only_that_spec_row(self):
        spu, skus = self.make_spu(title="多规格下架", sku_count=3)
        for sku in skus:
            self.make_offer(spu, sku=sku, merchant=self.merchant)
        self.assertEqual(self._list(ALL_TAB)["total"], 3)

        response = self._unpublish_sku(skus[1])
        self.assertEqual(response.status_code, 200, response.content)

        remaining = self._list(ALL_TAB)
        self.assertEqual(remaining["total"], 2)
        self.assertEqual(
            self._sku_ids(remaining),
            {str(skus[0].public_id), str(skus[2].public_id)},
        )
        self.assertEqual(self._list(ACTIVE_TAB)["total"], 2)

        removed = self._list(REMOVED_TAB)
        self.assertEqual(removed["total"], 1)
        self.assertEqual(removed["items"][0]["sku_id"], str(skus[1].public_id))

    # 3. 整品下架：全部规格行消失
    def test_whole_product_unpublish_hides_every_spec_row(self):
        spu, skus = self.make_spu(title="整品下架", sku_count=2)
        for sku in skus:
            self.make_offer(spu, sku=sku, merchant=self.merchant)

        response = self._unpublish_product(spu)
        self.assertEqual(response.status_code, 200, response.content)

        self.assertEqual(self._list(ALL_TAB)["total"], 0)
        self.assertEqual(self._list(ACTIVE_TAB)["total"], 0)
        removed = self._list(REMOVED_TAB)
        self.assertEqual(removed["total"], 2)
        self.assertEqual(
            self._sku_ids(removed), {str(sku.public_id) for sku in skus}
        )

    # 4. 不传 pool_status：与旧版完全一致（平台下架行仍在「全部商品」）
    def test_pool_status_absent_keeps_legacy_behaviour(self):
        spu, skus = self.make_spu(title="旧口径兼容", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant)
        self.make_offer(
            spu,
            sku=skus[1],
            merchant=self.other_merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )

        legacy = self._list("status=ACTIVE,DRAFT")
        self.assertEqual(legacy["total"], 2)
        self.assertEqual(
            {row["pool_status"] for row in legacy["items"]}, {"LISTED", "PLATFORM_REMOVED"}
        )
        # 新口径：只保留在售 + 未上架
        filtered = self._list(ALL_TAB)
        self.assertEqual(filtered["total"], 1)
        self.assertEqual(self._sku_ids(filtered), {str(skus[0].public_id)})

    # 5. total/分页一致 + q 组合 + 无规格占位行归类
    def test_pool_status_total_matches_pages_and_q_combination(self):
        listed_spu, listed_skus = self.make_spu(title="在售锅具A", sku_count=1)
        self.make_offer(listed_spu, sku=listed_skus[0], merchant=self.merchant)
        removed_spu, removed_skus = self.make_spu(title="下架锅具B", sku_count=1)
        self.make_offer(
            removed_spu,
            sku=removed_skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )
        unlisted_spu, _ = self.make_spu(title="未上架锅具C", sku_count=1)
        orphan_spu, _ = self.make_spu(title="无规格锅具D", sku_count=0)

        payload = self._list(ALL_TAB)
        # 在售 A + 未上架 C + 无规格占位行 D；平台下架 B 被排除
        self.assertEqual(payload["total"], 3)
        self.assertEqual(len(payload["items"]), 3)
        self.assertNotIn(str(removed_skus[0].public_id), self._sku_ids(payload))

        # 分页：page_size=2 → 第 1 页 2 行、第 2 页 1 行，total 恒为 3
        page1 = self._list(ALL_TAB, page=1, page_size=2)
        page2 = self._list(ALL_TAB, page=2, page_size=2)
        self.assertEqual(page1["total"], 3)
        self.assertEqual(page2["total"], 3)
        self.assertEqual(len(page1["items"]), 2)
        self.assertEqual(len(page2["items"]), 1)
        self.assertEqual(
            [row["sku_id"] for row in page1["items"] + page2["items"]],
            [row["sku_id"] for row in payload["items"]],
        )

        # q 与 tab 组合：搜到的下架商品仍按 pool_status 被排除
        self.assertEqual(self._list(f"q=锅具B&{ALL_TAB}")["total"], 0)
        self.assertEqual(self._list(f"q=锅具B&{REMOVED_TAB}")["total"], 1)
        self.assertEqual(self._list(f"q=锅具&{ALL_TAB}")["total"], 3)

        # 无规格占位行（还没有 SKU）算 UNLISTED：进 UNLISTED，不进 LISTED / 平台下架
        unlisted = self._list("status=ACTIVE,DRAFT&pool_status=UNLISTED")
        self.assertEqual(
            {row["id"] for row in unlisted["items"]},
            {str(unlisted_spu.public_id), str(orphan_spu.public_id)},
        )
        listed = self._list(ACTIVE_TAB)
        self.assertEqual(self._sku_ids(listed), {str(listed_skus[0].public_id)})

    # 6. 草稿 tab：DRAFT + LISTED/UNLISTED
    def test_draft_tab_mapping(self):
        draft_spu, draft_skus = self.make_spu(
            title="草稿商品", sku_count=1, status=Spu.Status.DRAFT
        )
        self.make_offer(draft_spu, sku=draft_skus[0], merchant=self.merchant)
        draft_removed_spu, draft_removed_skus = self.make_spu(
            title="草稿下架商品", sku_count=1, status=Spu.Status.DRAFT
        )
        self.make_offer(
            draft_removed_spu,
            sku=draft_removed_skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )

        payload = self._list(DRAFT_TAB)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["sku_id"], str(draft_skus[0].public_id))
        # 旧口径（不带 pool_status）两行都在
        self.assertEqual(self._list("status=DRAFT")["total"], 2)

    # 7. A2（2026-12-04 用户实测）：搜索态忽略 tab 全部条件，整库能搜到整品下架商品
    def test_q_only_search_finds_inactive_whole_unpublished_product(self):
        spu, skus = self.make_spu(title="整品下架可搜锅具E", sku_count=2)
        for sku in skus:
            self.make_offer(spu, sku=sku, merchant=self.merchant)
        response = self._unpublish_product(spu)
        self.assertEqual(response.status_code, 200, response.content)

        # 旧实现：q + 「全部商品」tab 的 status=ACTIVE,DRAFT → 整品下架后搜不到（报障）。
        self.assertEqual(self._list(f"q=锅具E&{ALL_TAB}")["total"], 0)
        # 修复口径：搜索态不上送 status / pool_status / status_match → 整库可搜到。
        found = self._list("q=锅具E")
        self.assertEqual(found["total"], 2)
        self.assertEqual(
            {row["sku_id"] for row in found["items"]},
            {str(sku.public_id) for sku in skus},
        )
        self.assertEqual({row["status"] for row in found["items"]}, {Spu.Status.INACTIVE})
        # 「已下架」tab 搜索同规则（也走 q-only，不再叠加 tab 条件）。
        self.assertEqual(self._list(f"q=锅具E&{REMOVED_TAB}")["total"], 2)
