"""三态（待发货 / 已发货 / 已完成）三端同口径 —— 2026-12-01 P0 修复。

缺陷：商家点【发货】后子单是 ``status=SHIPPED`` 但 ``progress=0``（停在【待出库】），
历史三态只看 ``progress >= 1``，于是管理端 / 商家端列表继续显示【待发货】。

新口径（唯一实现 ``orders.states``）：status 优先 ——
``COMPLETED`` 或 ``progress >= 7`` → 已完成；``SHIPPED``（含 progress 0–6）→
已发货；其余 → 待发货。本文件把三端（管理端 / 商家端 / 买家端）钉在一起。
"""

from datetime import timedelta

from django.utils import timezone

from orders import states
from orders.models import MerchantOrder

from .test_doc05_admin_ops import Ops05TestBase
from .test_merchant_modules import MerchantModuleTestBase


def _mark_shipped_not_dispatched(order):
    """模拟「已点发货、停在待出库」：status=SHIPPED + progress=0 + 有发货时间。"""

    shipped_at = timezone.now() - timedelta(minutes=30)
    MerchantOrder.objects.filter(pk=order.pk).update(
        status=MerchantOrder.Status.SHIPPED,
        progress=0,
        shipped_at=shipped_at,
        node_times=[shipped_at.isoformat()] + [None] * 7,
    )
    order.refresh_from_db()
    return order


class AdminThreeStateTests(Ops05TestBase):
    def _list_states(self, status):
        response = self.client.get(f"/api/v1/admin/merchant-orders?status={status}&page_size=100")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["items"]

    def test_shipped_order_with_progress_zero_is_shipped(self):
        order = _mark_shipped_not_dispatched(self.make_merchant_order())

        # 详情
        self.assertEqual(self.detail(order)["state"], states.SHIPPED)
        # 已发货 tab 命中、待发货 tab 不命中
        shipped = [row["sub_order_no"] for row in self._list_states("SHIPPED")]
        pending = [row["sub_order_no"] for row in self._list_states("PENDING")]
        self.assertIn(str(order.public_id), shipped)
        self.assertNotIn(str(order.public_id), pending)

    def test_pending_order_is_to_ship(self):
        order = self.make_merchant_order()

        self.assertEqual(self.detail(order)["state"], states.TO_SHIP)
        self.assertIn(str(order.public_id), [row["sub_order_no"] for row in self._list_states("PENDING")])

    def test_progress_seven_is_completed(self):
        order = self.make_merchant_order()
        MerchantOrder.objects.filter(pk=order.pk).update(
            status=MerchantOrder.Status.SHIPPED, progress=7
        )
        order.refresh_from_db()

        self.assertEqual(self.detail(order)["state"], states.COMPLETED)
        self.assertIn(
            str(order.public_id), [row["sub_order_no"] for row in self._list_states("COMPLETED")]
        )


class MerchantThreeStateTests(MerchantModuleTestBase):
    def test_merchant_list_state_and_counts_follow_status(self):
        order = _mark_shipped_not_dispatched(self.make_order())

        response = self.get("/api/v1/merchant/orders")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        row = next(item for item in payload["items"] if item["id"] == str(order.public_id))
        self.assertEqual(row["state"], states.SHIPPED)
        self.assertEqual(payload["counts"]["SHIPPED"], 1)
        self.assertEqual(payload["counts"]["PENDING"], 0)

        # tab 过滤与行内三态同源：已发货 tab 能查到、待发货 tab 查不到。
        shipped = self.get("/api/v1/merchant/orders?status=SHIPPED").json()["items"]
        pending = self.get("/api/v1/merchant/orders?status=PENDING").json()["items"]
        self.assertIn(str(order.public_id), [item["id"] for item in shipped])
        self.assertNotIn(str(order.public_id), [item["id"] for item in pending])


class StateRuleUnitTests(MerchantModuleTestBase):
    """买家端（父单聚合）与规则本身：买家订单页的 ``state`` 也走同一函数。"""

    def test_state_of_status_first(self):
        order = self.make_order()
        cases = [
            (MerchantOrder.Status.PENDING, -1, states.TO_SHIP),
            (MerchantOrder.Status.PENDING, 0, states.TO_SHIP),
            (MerchantOrder.Status.SHIPPED, 0, states.SHIPPED),
            (MerchantOrder.Status.SHIPPED, 6, states.SHIPPED),
            (MerchantOrder.Status.SHIPPED, 7, states.COMPLETED),
            (MerchantOrder.Status.COMPLETED, 0, states.COMPLETED),
        ]
        for status, progress, expected in cases:
            MerchantOrder.objects.filter(pk=order.pk).update(status=status, progress=progress)
            order.refresh_from_db()
            self.assertEqual(states.state_of(order), expected, f"{status}/{progress}")

    def test_parent_order_state_aggregation(self):
        order = self.make_order()
        parent = order.order
        parent.status = "PAID"
        parent.save(update_fields=["status"])

        # 单个子单「已发货停在待出库」→ 父单已发货（买家端列表徽标同源）。
        _mark_shipped_not_dispatched(order)
        parent.refresh_from_db()
        self.assertEqual(states.order_state(parent), states.SHIPPED)

        MerchantOrder.objects.filter(pk=order.pk).update(
            status=MerchantOrder.Status.COMPLETED, progress=7
        )
        parent.refresh_from_db()
        self.assertEqual(states.order_state(parent), states.COMPLETED)
