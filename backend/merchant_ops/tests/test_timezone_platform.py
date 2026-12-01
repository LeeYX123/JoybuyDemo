"""2026-12-01 用户口径：全平台统一平台时区（``settings.TIME_ZONE``），三端一致。

回归点：
1. 同一订单在 ``X-Client-Timezone`` = Asia/Shanghai / Europe/London /
   America/New_York / 不带头的四种请求下，返回的时间字符串**完全一致**，
   且等于 ``timezone.localtime(value).isoformat()``（平台时区，带 offset）；
2. 管理端一键下单任务的 ``trigger_at / executed_at / created_at`` 同口径；
3. naive 输入（管理端资金节点时间 / 一键下单触发时间）按平台时区解释，
   带 offset 的输入采信绝对时刻。
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from merchant_ops.finance_nodes import parse_client_datetime
from merchant_ops.tests.test_doc05_admin_ops import Ops05TestBase
from merchant_ops.tests.test_merchant_modules import MerchantModuleTestBase
from orders.models import AutoOrderTask

# 客户端时区请求头：这四种都必须得到同一结果。
CLIENT_TZ_HEADERS = (None, "Asia/Shanghai", "Europe/London", "America/New_York")
PLATFORM_TZ = timezone.get_current_timezone()


def _header_kwargs(header):
    return {"HTTP_X_CLIENT_TIMEZONE": header} if header else {}


class AdminOrderTimeZonePolicyTests(Ops05TestBase):
    def test_admin_order_times_ignore_client_timezone_header(self):
        order = self.make_merchant_order()
        order.order.paid_at = timezone.now()
        order.order.save(update_fields=["paid_at"])
        expected_created = timezone.localtime(order.created_at).isoformat()

        detail_values = []
        list_values = []
        for header in CLIENT_TZ_HEADERS:
            kwargs = _header_kwargs(header)
            detail = self.client.get(
                f"/api/v1/admin/merchant-orders/{order.public_id}", **kwargs
            ).json()["order"]
            detail_values.append(
                (detail["created_at"], detail["shipped_at"], tuple(detail["node_times"]))
            )
            listing = self.client.get("/api/v1/admin/merchant-orders", **kwargs).json()
            row = next(item for item in listing["items"] if item["id"] == str(order.public_id))
            list_values.append(row["created_at"])

        self.assertEqual(len(set(detail_values)), 1, detail_values)
        self.assertEqual(len(set(list_values)), 1, list_values)
        self.assertEqual(detail_values[0][0], expected_created)
        self.assertEqual(list_values[0], expected_created)
        self.assertIsNone(detail_values[0][1])

    def test_admin_auto_order_task_times_ignore_client_timezone_header(self):
        task = AutoOrderTask.objects.create(
            account=self.make_buyer(),
            merchant=self.merchant,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            product_title="定时商品",
            specification={"颜色": "黑"},
            quantity=1,
            unit_price=Decimal("20.00"),
            trigger_at=timezone.now() + timedelta(hours=2),
        )
        expected_trigger = timezone.localtime(task.trigger_at).isoformat()
        expected_created = timezone.localtime(task.created_at).isoformat()

        seen = []
        for header in CLIENT_TZ_HEADERS:
            kwargs = _header_kwargs(header)
            listing = self.client.get("/api/v1/admin/auto-orders?status=ALL", **kwargs).json()
            row = next(item for item in listing["items"] if item["id"] == str(task.public_id))
            seen.append((row["trigger_at"], row["created_at"], row["executed_at"]))

        self.assertEqual(len(set(seen)), 1, seen)
        self.assertEqual(seen[0][0], expected_trigger)
        self.assertEqual(seen[0][1], expected_created)
        self.assertIsNone(seen[0][2])
        self.assertIn("+00:00", expected_trigger)  # 12 月为 GMT

    def make_buyer(self):
        from accounts_buyers.models import BuyerAccount

        return BuyerAccount.objects.create(email="tz-buyer@joybuy.test", password="x")


class MerchantOrderTimeZonePolicyTests(MerchantModuleTestBase):
    def _get(self, path, header):
        return self.client.get(
            path,
            HTTP_X_MERCHANT_ID=str(self.shop.public_id),
            **_header_kwargs(header),
        )

    def test_merchant_order_times_ignore_client_timezone_header(self):
        order = self.make_order()
        expected = timezone.localtime(order.created_at).isoformat()

        values = []
        for header in CLIENT_TZ_HEADERS:
            listing = self._get("/api/v1/merchant/orders", header).json()
            row = next(item for item in listing["items"] if item["id"] == str(order.public_id))
            values.append(row["created_at"])

        self.assertEqual(len(set(values)), 1, values)
        self.assertEqual(values[0], expected)

    def test_dashboard_day_series_uses_platform_timezone(self):
        self.make_order()
        response = self._get("/api/v1/merchant/overview?range=week", None)
        self.assertEqual(response.status_code, 200, response.content)
        bars = response.json()["charts"]["order_bars"]
        self.assertEqual(bars[-1]["date"], timezone.localtime().date().isoformat())
        self.assertEqual(len(bars), 7)
        # 今天的子单必须落在今天这一格（按天聚合与 created_at__date 同口径）。
        self.assertEqual(sum(bar["count"] for bar in bars), 1)


class NaiveInputUsesPlatformTimezoneTests(TestCase):
    """管理端表单 naive 字符串按平台时区解释；带 offset 采信绝对时刻。"""

    def test_finance_node_naive_input_uses_platform_timezone(self):
        value = parse_client_datetime("2026-07-07T12:00")
        self.assertEqual(value, datetime(2026, 7, 7, 12, 0, tzinfo=PLATFORM_TZ))

    def test_finance_node_offset_input_keeps_instant(self):
        value = parse_client_datetime("2026-07-07T12:00:00+08:00")
        self.assertEqual(value, datetime(2026, 7, 7, 4, 0, tzinfo=UTC))

    def test_merchant_order_naive_node_time_uses_platform_timezone(self):
        """管理端订单节点时间：naive 值按平台时区落库（存 UTC，展示转平台时区）。"""

        from merchant_ops.views_orders import _parse_datetime

        value = _parse_datetime("2026-07-07T12:00")
        self.assertEqual(value, datetime(2026, 7, 7, 11, 0, tzinfo=UTC))
