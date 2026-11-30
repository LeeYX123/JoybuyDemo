"""管理端订单详情「节点时间」时区与校验顺序 —— 2026-12-01 P0 修复。

真实缺陷（订单 JYO20261130LOYGCP，2026-11-30 20:05 UTC 发货）：用户把【待出库】
改到早于发货时间，弹「节点时间不能晚于当前系统时间」；改成晚于发货时间后仍弹同一句，
存不进去。根因两层：

1. **时区**：前端 ``datetime-local`` 回传浏览器本地墙上时间（用户机器 +08:00，
   不带 offset），后端按站点时区（Europe/London）补 tz → 整体偏移 8 小时，
   正常的过去时间被判成 future。修法：naive 值按 ``X-Client-Timezone`` 解释，
   缺失才回退站点时区；带 offset 的直接采信。
2. **校验顺序**：先判 future 再判「与上一阶段」的先后，报错指向错误方向。修法：
   先比先后（含发货时间），再比 future。

文案原文：**「当前节点时间不能早于上一阶段节点的时间」**（可补上一阶段节点名与时间）。
"""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

from orders.models import MerchantOrder

from .test_doc05_admin_ops import Ops05TestBase

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _wall(value, tz=SHANGHAI) -> str:
    """把 aware datetime 转成「浏览器本地墙上时间」字符串（不带 offset）。"""

    return value.astimezone(tz).strftime("%Y-%m-%dT%H:%M")


class NodeTimeTimezoneTests(Ops05TestBase):
    def _make_shipped(self, *, shipped_ago_hours=2):
        order = self.make_merchant_order()
        shipped_at = timezone.now() - timedelta(hours=shipped_ago_hours)
        MerchantOrder.objects.filter(pk=order.pk).update(
            created_at=shipped_at - timedelta(days=2),
            status=MerchantOrder.Status.SHIPPED,
            progress=0,
            shipped_at=shipped_at,
            node_times=[shipped_at.isoformat()] + [None] * 7,
        )
        order.refresh_from_db()
        return order, shipped_at

    def _patch(self, order, payload, *, tz="Asia/Shanghai"):
        kwargs = {}
        if tz:
            kwargs["HTTP_X_CLIENT_TIMEZONE"] = tz
        return self.client.patch(
            f"/api/v1/admin/merchant-orders/{order.public_id}",
            data=json.dumps(payload),
            content_type="application/json",
            **kwargs,
        )

    # ---- 1) 早于「发货时间」→ 报先后，不报 future ----
    def test_node_before_shipped_time_reports_previous_stage(self):
        order, shipped_at = self._make_shipped()
        earlier = _wall(shipped_at - timedelta(hours=1))

        response = self._patch(order, {"nodes": [{"index": 0, "occurred_at": earlier}]})

        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NODE_OUT_OF_ORDER")
        self.assertTrue(
            error["message"].startswith("当前节点时间不能早于上一阶段节点的时间"),
            error["message"],
        )
        # 文案点明上一阶段是「发货时间」，并给出该时间（按浏览器时区展示）。
        self.assertIn("发货时间", error["message"])
        self.assertEqual(error["details"]["node_code"], "node_0")
        self.assertNotIn("晚于当前系统时间", error["message"])
        order.refresh_from_db()
        self.assertEqual(
            MerchantOrder.objects.values_list("node_times", flat=True).get(pk=order.pk)[0],
            shipped_at.isoformat(),
        )

    # ---- 2) 不早于发货时间且不晚于 now → 保存成功（+08 浏览器场景） ----
    def test_node_after_shipped_time_saves(self):
        order, shipped_at = self._make_shipped()
        value = _wall(shipped_at + timedelta(minutes=10))

        response = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]})

        self.assertEqual(response.status_code, 200, response.content)
        stored = MerchantOrder.objects.values_list("node_times", flat=True).get(pk=order.pk)[0]
        # 存的是**正确时刻**（+08 墙上时间 → UTC 20:15 这类），不是偏移 8 小时的值。
        expected = datetime.fromisoformat(value).replace(tzinfo=SHANGHAI)
        self.assertEqual(datetime.fromisoformat(stored), expected)

    # ---- 3) 只有真的晚于服务器 now 才是 NODE_IN_FUTURE ----
    def test_future_node_reports_node_in_future(self):
        order, _shipped_at = self._make_shipped()
        future = _wall(timezone.now() + timedelta(hours=3))

        response = self._patch(order, {"nodes": [{"index": 1, "occurred_at": future}]})

        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NODE_IN_FUTURE")
        self.assertEqual(error["message"], "节点时间不能晚于当前系统时间。")

    # ---- 4) 顺序：先比先后，再比 future ----
    def test_order_violation_wins_over_future(self):
        order, shipped_at = self._make_shipped()
        response = self._patch(
            order,
            {
                "nodes": [
                    {"index": 0, "occurred_at": _wall(shipped_at - timedelta(hours=1))},
                    {"index": 1, "occurred_at": _wall(timezone.now() + timedelta(hours=3))},
                ]
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "NODE_OUT_OF_ORDER")
        self.assertEqual(error["details"]["node_code"], "node_0")

    # ---- 5) naive 值按浏览器时区解释（无 header 才回退站点时区） ----
    def test_naive_value_uses_client_timezone(self):
        order, shipped_at = self._make_shipped()
        value = _wall(shipped_at + timedelta(minutes=10))

        ok = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]})
        self.assertEqual(ok.status_code, 200, ok.content)

        # 还原成「待出库 = 发货时间」，再用同一串墙上时间、不带 header 提交：
        # 按站点时区（Europe/London）解释相当于往后挪 8 小时 → 复现用户看到的
        # 「节点时间不能晚于当前系统时间」。
        MerchantOrder.objects.filter(pk=order.pk).update(
            node_times=[shipped_at.isoformat()] + [None] * 7
        )
        bad = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]}, tz=None)
        self.assertEqual(bad.status_code, 400, bad.content)
        self.assertEqual(bad.json()["error"]["code"], "NODE_IN_FUTURE")

    # ---- 6) 带 offset 的 ISO 直接采信 ----
    def test_offset_iso_is_used_as_is(self):
        order, shipped_at = self._make_shipped()
        value = (shipped_at + timedelta(minutes=5)).astimezone(SHANGHAI).isoformat()

        response = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]})

        self.assertEqual(response.status_code, 200, response.content)
        stored = MerchantOrder.objects.values_list("node_times", flat=True).get(pk=order.pk)[0]
        self.assertEqual(
            datetime.fromisoformat(stored),
            datetime.fromisoformat(value),
        )

    # ---- 7) 历史脏数据（待出库早于发货时间）不阻断其它节点 ----
    def test_legacy_dirty_head_does_not_block_other_nodes(self):
        order, shipped_at = self._make_shipped()
        dirty = shipped_at - timedelta(hours=5)
        MerchantOrder.objects.filter(pk=order.pk).update(
            node_times=[dirty.isoformat()] + [None] * 7
        )
        order.refresh_from_db()

        response = self._patch(
            order, {"nodes": [{"index": 1, "occurred_at": _wall(shipped_at + timedelta(minutes=5))}]}
        )
        self.assertEqual(response.status_code, 200, response.content)
