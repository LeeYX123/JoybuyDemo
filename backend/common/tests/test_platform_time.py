"""平台时区展示口径（2026-12-01）：管理端/公共 API 的时间字段统一 offset。

回归点：
1. ``iso_platform`` 在 BST（``+01:00``）与 GMT（``+00:00``）下都按
   ``Europe/London`` 输出，且同一绝对时刻两种口径差 1 小时；
2. 同一时间在 ``X-Client-Timezone`` = Asia/Shanghai / Europe/London /
   America/New_York / 不带头的四种请求下返回**完全一致**（平台时区）；
3. 管理端买家选择器与爬虫分类树接口都走平台时区，而不是裸 UTC。
"""

from datetime import UTC, date, datetime, timedelta

from django.test import SimpleTestCase
from django.urls import reverse

from accounts_buyers.models import BuyerAccount
from accounts_staff.models import PlatformPermission, PlatformRole
from catalog.models import SourceCatalog, SourceCategoryTreeVersion
from common.platform_time import aware_platform, iso_platform, strftime_platform
from common.tests.test_admin_api import AdminApiTestBase
from content.models import HomeCampaignCard
from merchant_ops.views_campaign import _payload as campaign_payload

# 客户端时区请求头：这四种都必须得到同一结果（2026-12-01 起请求头被忽略）。
CLIENT_TZ_HEADERS = (None, "Asia/Shanghai", "Europe/London", "America/New_York")

# 2026-07-15 12:00 UTC 处于 BST，伦敦墙上时间为 13:00。
BST_INSTANT = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)
BST_PLATFORM = "2026-07-15T13:00:00+01:00"
# 2026-12-01 12:00 UTC 处于 GMT，伦敦墙上时间与 UTC 相同。
GMT_INSTANT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
GMT_PLATFORM = "2026-12-01T12:00:00+00:00"


def _header_kwargs(header):
    return {"HTTP_X_CLIENT_TIMEZONE": header} if header else {}


class PlatformTimeHelperTests(SimpleTestCase):
    def test_iso_platform_bst_and_gmt_offsets(self):
        self.assertEqual(iso_platform(BST_INSTANT), BST_PLATFORM)
        self.assertEqual(iso_platform(GMT_INSTANT), GMT_PLATFORM)
        # 同一绝对时刻：BST 比 UTC 墙上时间多 1 小时。
        self.assertEqual(
            datetime.fromisoformat(BST_PLATFORM).utcoffset(), timedelta(hours=1)
        )
        self.assertEqual(datetime.fromisoformat(GMT_PLATFORM).utcoffset(), timedelta(0))

    def test_iso_platform_none_date_and_naive(self):
        self.assertIsNone(iso_platform(None))
        # date 不是 datetime，不涉及时差，直接 isoformat。
        self.assertEqual(iso_platform(date(2026, 7, 15)), "2026-07-15")
        # naive 按平台时区解释：BST 期间 12:00 墙上时间 = UTC 11:00。
        self.assertEqual(
            iso_platform(datetime(2026, 7, 15, 12, 0)),
            "2026-07-15T12:00:00+01:00",
        )

    def test_strftime_and_aware_platform(self):
        self.assertEqual(strftime_platform(BST_INSTANT, "%Y-%m-%d %H:%M"), "2026-07-15 13:00")
        self.assertIsNone(strftime_platform(None, "%Y-%m-%d"))
        self.assertEqual(aware_platform(datetime(2026, 12, 1, 12, 0)).isoformat(), GMT_PLATFORM)


class CampaignSerializerPlatformTimeTests(SimpleTestCase):
    def test_campaign_card_times_use_platform_zone(self):
        card = HomeCampaignCard(created_at=BST_INSTANT, updated_at=BST_INSTANT)
        payload = campaign_payload(card)
        self.assertEqual(payload["created_at"], BST_PLATFORM)
        self.assertEqual(payload["updated_at"], BST_PLATFORM)


class AdminApiPlatformTimeTests(AdminApiTestBase):
    def setUp(self):
        super().setUp()
        role = PlatformRole.objects.get(code="platform_admin")
        for code in ("staff.roles.manage", "crawler.jobs.manage"):
            permission, _ = PlatformPermission.objects.get_or_create(
                code=code, defaults={"name": code}
            )
            role.permissions.add(permission)

        self.buyer_bst = BuyerAccount.objects.create(
            email="platform-time-bst@example.test", password="x"
        )
        self.buyer_gmt = BuyerAccount.objects.create(
            email="platform-time-gmt@example.test", password="x"
        )
        BuyerAccount.objects.filter(pk=self.buyer_bst.pk).update(created_at=BST_INSTANT)
        BuyerAccount.objects.filter(pk=self.buyer_gmt.pk).update(created_at=GMT_INSTANT)

        self.catalog = SourceCatalog.objects.create(
            source_system="joybuy_uk", display_name="Joybuy UK"
        )
        SourceCategoryTreeVersion.objects.create(
            catalog=self.catalog,
            version_key="platform-time-bst",
            structure_hash="0" * 64,
            status=SourceCategoryTreeVersion.Status.PUBLISHED,
            captured_at=BST_INSTANT,
            published_at=BST_INSTANT,
        )

    def _buyer_rows(self, header):
        response = self.client.get(reverse("admin-buyers"), **_header_kwargs(header))
        self.assertEqual(response.status_code, 200)
        return {row["email"]: row for row in response.json()["items"]}

    def test_admin_buyers_ignore_client_timezone_header(self):
        snapshots = []
        for header in CLIENT_TZ_HEADERS:
            rows = self._buyer_rows(header)
            snapshots.append(
                (
                    rows[self.buyer_bst.email]["created_at"],
                    rows[self.buyer_gmt.email]["created_at"],
                )
            )
        self.assertEqual(len(set(snapshots)), 1, snapshots)
        bst_value, gmt_value = snapshots[0]
        # BST 自动 +01:00；GMT 为 +00:00。裸 UTC 会把 BST 显示成 12:00。
        self.assertEqual(bst_value, BST_PLATFORM)
        self.assertEqual(gmt_value, GMT_PLATFORM)

    def test_admin_source_tree_ignores_client_timezone_header(self):
        values = []
        for header in CLIENT_TZ_HEADERS:
            response = self.client.get(
                reverse("admin-crawl-source-tree"), **_header_kwargs(header)
            )
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            values.append((payload["captured_at"], payload["published_at"]))
        self.assertEqual(len(set(values)), 1, values)
        self.assertEqual(values[0], (BST_PLATFORM, BST_PLATFORM))
