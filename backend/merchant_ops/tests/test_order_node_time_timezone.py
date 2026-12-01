"""管理端订单详情「节点时间」时区与校验顺序 —— 2026-12-01 P0 修复。

真实缺陷（订单 JYO20261130LOYGCP，2026-11-30 20:05 UTC 发货）：用户把【待出库】
改到早于发货时间，弹「节点时间不能晚于当前系统时间」；改成晚于发货时间后仍弹同一句，
存不进去。根因两层：

1. **时区**：前端 ``datetime-local`` 回传浏览器本地墙上时间（不带 offset），后端
   按站点时区（Europe/London）补 tz → 整体偏移。**2026-12-01 用户拍板新口径：
   全平台统一平台时区（Europe/London），前端按平台时区展示/回填，naive 输入一律
   按平台时区解释，请求头 ``X-Client-Timezone`` 不再参与任何换算**；带 offset 的
   输入仍直接采信绝对时刻。
2. **校验顺序**：先判 future 再判「与上一阶段」的先后，报错指向错误方向。修法：
   先比先后（含发货时间），再比 future。

文案原文：**「当前节点时间不能早于上一阶段节点的时间」**（可补上一阶段节点名与时间）。
"""

import json
from datetime import datetime, timedelta

from django.utils import timezone

from orders.models import MerchantOrder

from .test_doc05_admin_ops import Ops05TestBase

# 平台时区（settings.TIME_ZONE = Europe/London）。
PLATFORM_TZ = timezone.get_current_timezone()


def _wall(value, tz=None) -> str:
    """把 aware datetime 转成「墙上时间」字符串（不带 offset），默认平台时区。"""

    return value.astimezone(tz or PLATFORM_TZ).strftime("%Y-%m-%dT%H:%M")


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

    def _patch(self, order, payload, *, tz=None):
        kwargs = {}
        if tz:
            kwargs["HTTP_X_CLIENT_TIMEZONE"] = tz
        return self.client.patch(
            f"/api/v1/admin/merchant-orders/{order.public_id}",
            data=json.dumps(payload),
            content_type="application/json",
            **kwargs,
        )

    def _stored_first_node(self, order):
        return MerchantOrder.objects.values_list("node_times", flat=True).get(pk=order.pk)[0]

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
        # 文案点明上一阶段是「发货时间」，并给出该时间（按平台时区展示）。
        self.assertIn("发货时间", error["message"])
        self.assertEqual(error["details"]["node_code"], "node_0")
        self.assertNotIn("晚于当前系统时间", error["message"])
        order.refresh_from_db()
        self.assertEqual(self._stored_first_node(order), shipped_at.isoformat())

    # ---- 2) 不早于发货时间且不晚于 now → 保存成功 ----
    def test_node_after_shipped_time_saves(self):
        order, shipped_at = self._make_shipped()
        value = _wall(shipped_at + timedelta(minutes=10))

        response = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]})

        self.assertEqual(response.status_code, 200, response.content)
        stored = self._stored_first_node(order)
        # naive 按**平台时区**解释：存的是同一绝对时刻（UTC ISO）。
        expected = datetime.fromisoformat(value).replace(tzinfo=PLATFORM_TZ)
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

    # ---- 5) naive 按平台时区解释；请求头 X-Client-Timezone 完全不影响 ----
    def test_naive_value_uses_platform_timezone_and_ignores_header(self):
        order, shipped_at = self._make_shipped()
        value = _wall(shipped_at + timedelta(minutes=10))
        expected = datetime.fromisoformat(value).replace(tzinfo=PLATFORM_TZ)

        stored_values = []
        for header in (None, "Asia/Shanghai", "America/New_York", "Europe/London"):
            MerchantOrder.objects.filter(pk=order.pk).update(
                node_times=[shipped_at.isoformat()] + [None] * 7
            )
            response = self._patch(
                order, {"nodes": [{"index": 0, "occurred_at": value}]}, tz=header
            )
            self.assertEqual(response.status_code, 200, response.content)
            stored_values.append(datetime.fromisoformat(self._stored_first_node(order)))

        # 四种请求头下解析/存入的时刻完全一致（都按平台时区解释 naive 值）。
        for stored in stored_values:
            self.assertEqual(stored, expected)

    # ---- 6) 带 offset 的 ISO 采信绝对时刻（存 UTC，展示再转平台时区） ----
    def test_offset_iso_is_used_as_is(self):
        order, shipped_at = self._make_shipped()
        value = (
            (shipped_at + timedelta(minutes=5))
            .astimezone(timezone.get_fixed_timezone(480))
            .isoformat()
        )

        response = self._patch(order, {"nodes": [{"index": 0, "occurred_at": value}]})

        self.assertEqual(response.status_code, 200, response.content)
        stored = self._stored_first_node(order)
        self.assertEqual(
            datetime.fromisoformat(stored),
            datetime.fromisoformat(value),
        )
        # 落库统一 UTC（+00:00），不随输入 offset 变化。
        self.assertTrue(stored.endswith("+00:00"), stored)

    # ---- 7) 历史脏数据（待出库早于发货时间）不阻断其它节点 ----
    def test_legacy_dirty_head_does_not_block_other_nodes(self):
        order, shipped_at = self._make_shipped()
        dirty = shipped_at - timedelta(hours=5)
        MerchantOrder.objects.filter(pk=order.pk).update(
            node_times=[dirty.isoformat()] + [None] * 7
        )
        order.refresh_from_db()

        response = self._patch(
            order,
            {"nodes": [{"index": 1, "occurred_at": _wall(shipped_at + timedelta(minutes=5))}]},
        )
        self.assertEqual(response.status_code, 200, response.content)
