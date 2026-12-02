"""A-05 曝光 / 关注量时间窗随机分摊：算法不变量 + 入账幂等 + 终止。

覆盖文档 07 §6.5.2 A-05 的验收（GWT）：
- 2h / 300：20 片、总和 300、任意连续 3 片不全为 0、累计单调不减；
- 1 小时时累计在 90–210（±30%）且此前有 ≥5 个非零片；
- 时间窗结束恰好 300，且不早于结束时间到达；
- 定时任务重复执行 3 次累计不重复增加；
- 中途终止后续不再增长，已发放不回滚；
- 同 seed 同结果。
"""

import json
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts_staff.models import (
    PlatformPermission,
    PlatformRole,
    StaffAccount,
    StaffRoleAssignment,
)
from accounts_staff.services import create_staff_session
from merchant_ops.growth_services import (
    apply_due_slices,
    create_growth_campaign,
    cumulative_series,
    plan_growth_slices,
    terminate_campaign,
)
from merchant_ops.models import GrowthCampaign, GrowthSlice
from merchants.models import Merchant


class PlanInvariantTests(TestCase):
    def test_two_hours_300(self):
        planned = plan_growth_slices(300, 20, 20261202)
        self.assertEqual(len(planned), 20)
        self.assertEqual(sum(planned), 300)
        self.assertTrue(all(value >= 0 for value in planned))
        for start in range(len(planned) - 2):
            self.assertGreater(sum(planned[start : start + 3]), 0, f"窗口 {start} 全为 0")
        series = cumulative_series(planned)
        self.assertEqual(series, sorted(series))  # 累计单调不减
        self.assertEqual(series[-1], 300)
        self.assertTrue(all(value <= 300 for value in series))  # 永不超过目标量

    def test_remainder_merged_into_last_slice(self):
        planned = plan_growth_slices(301, 20, 7)
        self.assertEqual(sum(planned), 301)

    def test_same_seed_same_result(self):
        self.assertEqual(plan_growth_slices(500, 20, 42), plan_growth_slices(500, 20, 42))

    def test_different_seed_different_result(self):
        self.assertNotEqual(plan_growth_slices(500, 20, 42), plan_growth_slices(500, 20, 43))

    def test_tiny_target_shrinks_slices_to_stay_feasible(self):
        """目标量 2 时 20 片不可能「每 3 片都有值」，片数自动收窄且总和不乱。"""

        planned = plan_growth_slices(2, 20, 20261202)
        self.assertEqual(sum(planned), 2)
        for start in range(len(planned) - 2):
            self.assertGreater(sum(planned[start : start + 3]), 0)

    def test_zero_target(self):
        self.assertEqual(plan_growth_slices(0, 20, 1), [0] * 20)


class ApplyCommandTests(TestCase):
    def setUp(self):
        self.merchant = Merchant.objects.create(
            slug="growth-slices-shop",
            display_name="分摊测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )
        self.start = timezone.now().replace(microsecond=0)

    # --- helpers ----------------------------------------------------
    def make_campaign(self, *, metric="EXPOSURE", target=300, hours=2, seed=20261202):
        return create_growth_campaign(
            merchant=self.merchant,
            metric=metric,
            target_total=target,
            window_hours=hours,
            start_at=self.start,
            seed=seed,
            now=self.start,
        )

    def exposure(self):
        self.merchant.refresh_from_db()
        return self.merchant.exposure

    # --- tests ------------------------------------------------------
    def test_plan_is_persisted_with_unique_index(self):
        campaign = self.make_campaign()
        self.assertEqual(campaign.status, GrowthCampaign.Status.RUNNING)
        self.assertEqual(campaign.slices_total, 20)
        self.assertEqual(campaign.slice_seconds, 360)
        rows = GrowthSlice.objects.filter(campaign=campaign).order_by("index")
        self.assertEqual(rows.count(), 20)
        self.assertEqual(sum(row.planned for row in rows), 300)
        # 2026-12-02：入账时刻带随机抖动 ⇒ 最后一片不晚于窗口结束，但不再恰好等于。
        span = timedelta(seconds=360 * 0.4)
        self.assertLessEqual(rows.last().scheduled_at, self.start + timedelta(hours=2))
        self.assertGreaterEqual(
            rows.last().scheduled_at, self.start + timedelta(hours=2) - span
        )

    def test_slice_times_are_jittered_but_monotonic(self):
        """入账时刻不规则（不是固定等差），但仍严格递增且同 seed 可复现。"""

        campaign = self.make_campaign()
        times = [
            row.scheduled_at
            for row in GrowthSlice.objects.filter(campaign=campaign).order_by("index")
        ]
        gaps = {
            round((times[i] - times[i - 1]).total_seconds()) for i in range(1, len(times))
        }
        self.assertGreater(len(gaps), 1, "固定节拍说明抖动没生效")
        self.assertTrue(all(times[i] > times[i - 1] for i in range(1, len(times))))
        self.assertLessEqual(times[-1], campaign.end_at)

        # 同 seed 再建一次，时刻完全一致（可复现）
        other = self.make_campaign(seed=campaign.seed)
        other_times = [
            row.scheduled_at
            for row in GrowthSlice.objects.filter(campaign=other).order_by("index")
        ]
        self.assertEqual(times, other_times)

    def test_half_window_accumulates_90_to_210(self):
        campaign = self.make_campaign()
        apply_due_slices(now=self.start + timedelta(hours=1))
        applied = GrowthSlice.objects.filter(campaign=campaign, applied=True)
        # 抖动会让半窗附近的片前后移动，允许 ±1 片；累计值仍须落在 90~210。
        self.assertIn(applied.count(), (9, 10, 11))
        self.assertGreaterEqual(sum(row.planned for row in applied), 90)
        self.assertLessEqual(sum(row.planned for row in applied), 210)
        self.assertGreaterEqual(applied.filter(planned__gt=0).count(), 5)
        total = self.exposure()
        self.assertGreaterEqual(total, 90)
        self.assertLessEqual(total, 210)

    def test_end_of_window_hits_exact_target(self):
        campaign = self.make_campaign()
        apply_due_slices(now=self.start + timedelta(hours=2, seconds=-1))
        self.assertLess(self.exposure(), 300)  # 不早于结束时间到达
        apply_due_slices(now=self.start + timedelta(hours=2))
        self.assertEqual(self.exposure(), 300)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, GrowthCampaign.Status.DONE)

    def test_repeat_runs_do_not_double_count(self):
        self.make_campaign()
        now = self.start + timedelta(hours=1)
        for _ in range(3):
            apply_due_slices(now=now)
        first = self.exposure()
        # 抖动让半窗附近片数在 9~11 之间浮动；幂等的判据是「重跑不增加」。
        applied_after_first = GrowthSlice.objects.filter(applied=True).count()
        self.assertIn(applied_after_first, (9, 10, 11))
        for _ in range(3):
            apply_due_slices(now=now)
        self.assertEqual(self.exposure(), first)  # 重跑不重复加
        # 抖动让半窗附近片数在 9~11 之间浮动；幂等的判据是「重跑不增加」。
        applied_after_first = GrowthSlice.objects.filter(applied=True).count()
        self.assertIn(applied_after_first, (9, 10, 11))

    def test_follower_metric_goes_to_manual_bucket(self):
        self.make_campaign(metric="FOLLOWER", target=100, hours=1)
        apply_due_slices(now=self.start + timedelta(hours=1))
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.followers, 100)
        self.assertEqual(self.merchant.follower_count, 0)  # 真实关注不受影响
        self.assertEqual(self.merchant.followers_total, 100)

    def test_terminate_stops_further_growth(self):
        campaign = self.make_campaign()
        apply_due_slices(now=self.start + timedelta(minutes=30))
        frozen = self.exposure()
        terminate_campaign(campaign, staff=None)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, GrowthCampaign.Status.TERMINATED)
        self.assertIsNotNone(campaign.terminated_at)

        apply_due_slices(now=self.start + timedelta(hours=2))
        self.assertEqual(self.exposure(), frozen)  # 已发放不回滚，后续不再增长
        self.assertIn(
            GrowthSlice.objects.filter(campaign=campaign, applied=True).count(), (4, 5, 6)
        )

    def test_command_outputs_json_stats(self):
        self.make_campaign()
        from io import StringIO

        out = StringIO()
        call_command(
            "apply_growth_slices",
            now=(self.start + timedelta(hours=2)).isoformat(),
            stdout=out,
        )
        payload = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(payload["slices_applied"], 20)
        self.assertEqual(payload["amount_applied"], 300)

    def test_dry_run_does_not_write(self):
        self.make_campaign()
        stats = apply_due_slices(now=self.start + timedelta(hours=2), dry_run=True)
        self.assertEqual(stats["slices_applied"], 20)
        self.assertEqual(self.exposure(), 0)
        self.assertFalse(GrowthSlice.objects.filter(applied=True).exists())


class CampaignApiTests(TestCase):
    def setUp(self):
        self.staff = self._staff("growth-api@joybuy.test")
        token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token
        self.merchant = Merchant.objects.create(
            slug="growth-api-shop",
            display_name="接口测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )

    def _staff(self, email):
        role, _ = PlatformRole.objects.get_or_create(
            code="growth-role", defaults={"name": "Growth", "is_system": False}
        )
        permission, _ = PlatformPermission.objects.get_or_create(
            code="merchants.growth.manage", defaults={"name": "growth"}
        )
        role.permissions.set([permission])
        staff, _ = StaffAccount.objects.get_or_create(
            email=email, defaults={"display_name": "测试管理员", "password": "x"}
        )
        staff.set_password("Passw0rd!demo")
        staff.status = StaffAccount.Status.ACTIVE
        staff.save()
        StaffRoleAssignment.objects.get_or_create(staff=staff, role=role)
        return staff

    def post_json(self, url, payload):
        return self.client.post(url, data=json.dumps(payload), content_type="application/json")

    def test_create_list_detail_and_terminate(self):
        response = self.post_json(
            "/api/v1/admin/growth/campaigns",
            {
                "merchant": str(self.merchant.public_id),
                "metric": "EXPOSURE",
                "target_total": 300,
                "window_hours": 2,
                "seed": 20261202,
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        campaign_id = response.json()["campaign"]["id"]
        self.assertEqual(response.json()["campaign"]["slices_total"], 20)

        listing = self.client.get("/api/v1/admin/growth/campaigns")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(len(listing.json()["items"]), 1)

        detail = self.client.get(f"/api/v1/admin/growth/campaigns/{campaign_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(len(detail.json()["slices"]), 20)

        terminated = self.post_json(
            f"/api/v1/admin/growth/campaigns/{campaign_id}/actions",
            {"action": "terminate", "reason": "测试终止"},
        )
        self.assertEqual(terminated.status_code, 200, terminated.content)
        self.assertEqual(terminated.json()["campaign"]["status"], "TERMINATED")
        campaign = GrowthCampaign.objects.get(pk=campaign_id)
        self.assertEqual(campaign.terminated_by_id, self.staff.pk)

    def test_create_rejects_bad_payload(self):
        response = self.post_json(
            "/api/v1/admin/growth/campaigns",
            {
                "merchant": str(self.merchant.public_id),
                "metric": "CLICKS",
                "target_total": 100,
                "window_hours": 1,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "METRIC_INVALID")

        response = self.post_json(
            "/api/v1/admin/growth/campaigns",
            {
                "merchant": str(self.merchant.public_id),
                "metric": "EXPOSURE",
                "target_total": 0,
                "window_hours": 1,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "TARGET_INVALID")
