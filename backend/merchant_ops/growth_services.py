"""A-05 曝光 / 关注量「时间窗内随机分摊」的领域服务。

设计口径（文档 07 §6.5.2 A-05）：

1. 一次活动 = ``GrowthCampaign``（目标量 + 时间窗 + 开始时间 + seed）；
2. 目标量按**固定 seed 的随机权重**切成 ``N`` 片（默认 20 片，片粒度 =
   时间窗 / 20），每片数量满足：总和 = 目标量、单片 ≥ 0、**任意连续 3 片
   不全为 0**、余数并入最后一片；
3. 计划落库 ``GrowthSlice``（``(campaign, index)`` 唯一）→ 幂等的物理基础；
4. 入账走管理命令 ``apply_growth_slices``：只处理 ``RUNNING`` 且
   ``scheduled_at <= now`` 的未应用片，``select_for_update`` 后置
   ``applied=True`` 并累加到商家指标，**重跑不重复加**；
5. 中途终止：``TERMINATED`` 后不再入账，已发放不回滚，记录终止人。
"""

import random
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from merchant_ops.models import GrowthCampaign, GrowthSlice
from merchants.models import Merchant
from merchants.services import add_exposure, add_followers

# 默认时间片数：文档建议「片粒度 = 时间窗 / 20」。
DEFAULT_SLICES = 20
# 默认 seed：固定值便于测试复现（生产可传入时间戳）。
DEFAULT_SEED = 20261202


class GrowthError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


# --------------------------------------------------------------------------
# 分摊计划
# --------------------------------------------------------------------------


def _repair_zero_runs(planned: list[int]) -> None:
    """保证「任意连续 3 片不全为 0」：先钉一个必然命中的支撑集，再补值。

    片数 ≥3 时，索引 ``2, 5, 8, …``（即 ``3k+2``）构成一个**hitting set**：
    每个长度 3 的滑动窗口一定含其中一个。于是只需保证这些位置 ≥1，
    缺失的值从支撑集之外的片（或值 ≥2 的支撑片）挪 1 个过来，总和不变。
    这样不会出现「从窗口里挪走 → 又制造新空窗」的乒乓死循环。
    """

    n = len(planned)
    if n < 3:
        return
    support = list(range(2, n, 3))
    for index in support:
        if planned[index] > 0:
            continue
        donors = [i for i in range(n) if i not in support and planned[i] > 0]
        if not donors:
            donors = [i for i in support if planned[i] > 1]
        if not donors:
            # 总量不足以覆盖全部支撑位（理论上不会发生：片数已被收窄）。
            return
        donor = max(donors, key=lambda i: planned[i])
        planned[donor] -= 1
        planned[index] += 1


def plan_growth_slices(target_total: int, slices: int, seed: int) -> list[int]:
    """把 ``target_total`` 按固定 seed 的随机权重切成 ``slices`` 片。

    返回的列表满足：``sum == target_total``、每项 ≥ 0、
    **任意连续 3 片不全为 0**、同 seed 同结果。
    片数在「不可能满足连续 3 片非全 0」时会自动收窄到 ``3 × 目标量``
    （例如目标量 2 时 20 片无法让每 3 片都有值）。
    """

    total = int(target_total)
    if total < 0:
        raise GrowthError("TARGET_INVALID", "目标量不能为负数。")
    count = int(slices)
    if count < 1:
        count = DEFAULT_SLICES
    # 可行性：每个「连续 3 片」窗口至少要 1，故非零片至少 ceil(count/3)。
    if total > 0 and total * 3 < count:
        count = max(1, total * 3)
    if total == 0:
        return [0] * count

    rng = random.Random(int(seed))
    weights = [0.35 + rng.random() for _ in range(count)]
    weight_sum = sum(weights)
    planned = [int(total * w / weight_sum) for w in weights]
    # 余数并入最后一片（文档口径），因此总和严格等于目标量。
    planned[-1] += total - sum(planned)
    _repair_zero_runs(planned)
    return planned


def cumulative_series(planned: list[int]) -> list[int]:
    """累计曲线（单调不减，末项 = 目标量）。测试与趋势展示共用。"""

    running = 0
    series = []
    for value in planned:
        running += value
        series.append(running)
    return series


# --------------------------------------------------------------------------
# 活动创建
# --------------------------------------------------------------------------


def _parse_window_hours(raw) -> Decimal:
    try:
        value = Decimal(str(raw).strip())
    except Exception as exc:  # noqa: BLE001 - 统一转成业务错误
        raise GrowthError("WINDOW_INVALID", "时间窗（小时）必须是数字。") from exc
    if not value.is_finite() or value <= 0:
        raise GrowthError("WINDOW_INVALID", "时间窗（小时）必须大于 0。")
    if value > Decimal("720"):
        raise GrowthError("WINDOW_INVALID", "时间窗最长 720 小时（30 天）。")
    return value


def _schedule_with_jitter(
    start, end, slice_count: int, slice_seconds: int, seed: int
):
    """给每片算一个带随机抖动的入账时刻（确定性：同 seed 同结果）。

    规则：
    - 第 i 片的锚点仍是 ``start + (i+1)*片长``；
    - 在锚点前后浮动最多 40% 片长，且**严格递增**（后一片至少比前一片晚 1 秒）；
    - 不越过窗口结束时刻 ``end``（最后一片最晚 = end，保证「到点累计达标」）。
    """

    rng = random.Random(int(seed) ^ 0x5EED5EED)
    span = max(1.0, slice_seconds * 0.4)
    planned_times = []
    previous = start
    for index in range(slice_count):
        anchor = start + timedelta(seconds=(index + 1) * slice_seconds)
        offset = rng.uniform(-span, span)
        moment = anchor + timedelta(seconds=offset)
        if moment <= previous:
            moment = previous + timedelta(seconds=1)
        if moment > end:
            moment = end
        if moment <= previous:  # end 已经不足以再递增（片极密时）→ 贴住前一片 +1s
            moment = previous + timedelta(seconds=1)
        planned_times.append(moment)
        previous = moment
    # 最后一片钉在窗口结束时刻：保证「累计 = 目标量」不早于结束时间达成，
    # 也避免结束前 1 秒就提前满额（文档 A-05 验收明确要求「不早于结束时间到达」）。
    if planned_times:
        planned_times[-1] = end
    return planned_times


def create_growth_campaign(
    *,
    merchant: Merchant,
    metric: str,
    target_total,
    window_hours,
    start_at=None,
    seed=None,
    slices=None,
    created_by=None,
    now=None,
) -> GrowthCampaign:
    """建活动 + 落库分摊计划（单个事务，计划只生成一次）。"""

    if metric not in GrowthCampaign.Metric.values:
        raise GrowthError("METRIC_INVALID", "指标只支持 EXPOSURE / FOLLOWER。")
    try:
        total = int(target_total)
    except (TypeError, ValueError) as exc:
        raise GrowthError("TARGET_INVALID", "目标量必须是正整数。") from exc
    if total <= 0:
        raise GrowthError("TARGET_INVALID", "目标量必须大于 0。")
    if total > 10_000_000:
        raise GrowthError("TARGET_INVALID", "目标量过大。")

    hours = _parse_window_hours(window_hours)
    slice_count = int(slices) if slices else DEFAULT_SLICES
    if slice_count < 1 or slice_count > 500:
        raise GrowthError("SLICES_INVALID", "时间片数取值范围 1–500。")

    now = now or timezone.now()
    start = start_at or now
    window = timedelta(seconds=float(hours * 3600))
    slice_seconds = max(1, int(window.total_seconds() // max(1, slice_count)))
    end = start + window
    effective_seed = int(seed) if seed is not None else DEFAULT_SEED

    planned = plan_growth_slices(total, slice_count, effective_seed)
    slice_count = len(planned)  # 计划可能因可行性收窄片数

    # 2026-12-02（用户反馈）：片与片严格等差 ⇒ 商家端看到的是"固定节拍"，太机械。
    # 给每片的入账时刻加**确定性抖动**（同 seed 同结果，便于复现/测试）：
    # 在各自槽位内前后浮动最多 40% 片长，并保证严格递增、不越过窗口结束时刻。
    # 配合「入账任务每分钟跑一次」，商家端看到的就是不规则的增长节奏。
    scheduled_at_list = _schedule_with_jitter(start, end, slice_count, slice_seconds, effective_seed)

    with transaction.atomic():
        campaign = GrowthCampaign.objects.create(
            merchant=merchant,
            metric=metric,
            target_total=total,
            window_hours=hours,
            slices_total=slice_count,
            slice_seconds=slice_seconds,
            start_at=start,
            end_at=end,
            status=GrowthCampaign.Status.RUNNING
            if start <= now
            else GrowthCampaign.Status.SCHEDULED,
            seed=effective_seed,
            created_by=created_by,
        )
        GrowthSlice.objects.bulk_create(
            [
                GrowthSlice(
                    campaign=campaign,
                    index=index,
                    planned=value,
                    # 入账时刻带抖动（见 _schedule_with_jitter）；最后一片不晚于窗口结束。
                    scheduled_at=scheduled_at_list[index],
                )
                for index, value in enumerate(planned)
            ]
        )
    return campaign


# --------------------------------------------------------------------------
# 入账（cron 每 6 分钟）
# --------------------------------------------------------------------------


def _apply_slice(slice_row: GrowthSlice, *, now) -> int | None:
    """入账单片的幂等实现：``select_for_update`` + 条件更新。

    返回实际入账数量；并发下已被别的进程入账则返回 ``None``（计入跳过）。
    """

    with transaction.atomic():
        locked = (
            GrowthSlice.objects.select_for_update().filter(pk=slice_row.pk, applied=False).first()
        )
        if locked is None:
            # 并发进程已经入账过这一片。
            return None
        campaign = GrowthCampaign.objects.select_related("merchant").get(pk=locked.campaign_id)
        planned = int(locked.planned or 0)
        if planned:
            if campaign.metric == GrowthCampaign.Metric.EXPOSURE:
                add_exposure(campaign.merchant, count=planned)
            else:
                add_followers(campaign.merchant, count=planned)
        GrowthSlice.objects.filter(pk=locked.pk).update(applied=True, applied_at=now)
        GrowthCampaign.objects.filter(pk=campaign.pk).update(
            applied_total=F("applied_total") + planned, updated_at=now
        )
        return planned


def _close_if_finished(campaign: GrowthCampaign, *, now) -> None:
    remaining = GrowthSlice.objects.filter(campaign=campaign, applied=False).exists()
    if not remaining or now >= campaign.end_at:
        # 末片到点即完成；已无未应用片同样算完成。
        if not remaining:
            GrowthCampaign.objects.filter(
                pk=campaign.pk, status=GrowthCampaign.Status.RUNNING
            ).update(status=GrowthCampaign.Status.DONE, updated_at=now)


def apply_due_slices(*, now=None, limit=None, dry_run=False) -> dict:
    """把到点的未应用片入账；返回统计（测试与命令输出共用）。

    - 先把到点的 ``SCHEDULED`` 活动转 ``RUNNING``；
    - 只处理 ``RUNNING`` 活动；``TERMINATED`` 一律跳过；
    - 每片一个事务，``applied`` 标记与商家指标累加同时提交 ⇒ 重跑不重复加。
    """

    now = now or timezone.now()
    GrowthCampaign.objects.filter(status=GrowthCampaign.Status.SCHEDULED, start_at__lte=now).update(
        status=GrowthCampaign.Status.RUNNING, updated_at=now
    )

    stats = {
        "now": now.isoformat(),
        "dry_run": bool(dry_run),
        "campaigns": 0,
        "slices_applied": 0,
        "amount_applied": 0,
        "details": [],
    }
    campaigns = (
        GrowthCampaign.objects.select_related("merchant")
        .filter(status=GrowthCampaign.Status.RUNNING)
        .order_by("start_at", "pk")
    )
    for campaign in campaigns:
        stats["campaigns"] += 1
        due = GrowthSlice.objects.filter(
            campaign=campaign, applied=False, scheduled_at__lte=now
        ).order_by("index")
        if limit:
            due = due[: int(limit)]
        rows = list(due)
        applied_count = 0
        applied_amount = 0
        for row in rows:
            if dry_run:
                applied_count += 1
                applied_amount += int(row.planned or 0)
                continue
            amount = _apply_slice(row, now=now)
            if amount is None:
                continue
            applied_count += 1
            applied_amount += amount
        if not dry_run:
            _close_if_finished(campaign, now=now)
        if applied_count:
            stats["details"].append(
                {
                    "campaign_id": campaign.pk,
                    "merchant": str(campaign.merchant.public_id),
                    "metric": campaign.metric,
                    "slices": applied_count,
                    "amount": applied_amount,
                }
            )
        stats["slices_applied"] += applied_count
        stats["amount_applied"] += applied_amount
    return stats


def terminate_campaign(campaign: GrowthCampaign, *, staff=None, now=None) -> GrowthCampaign:
    """中途终止：停止后续分摊，已发放不回滚，记录终止人。"""

    now = now or timezone.now()
    with transaction.atomic():
        locked = GrowthCampaign.objects.select_for_update().get(pk=campaign.pk)
        if locked.status == GrowthCampaign.Status.TERMINATED:
            return locked
        if locked.status == GrowthCampaign.Status.DONE:
            raise GrowthError("CAMPAIGN_DONE", "活动已完成，无需终止。", status_code=400)
        locked.status = GrowthCampaign.Status.TERMINATED
        locked.terminated_by = staff
        locked.terminated_at = now
        locked.save(update_fields=["status", "terminated_by", "terminated_at", "updated_at"])
        return locked


def campaign_payload(campaign: GrowthCampaign) -> dict:
    from common.platform_time import iso_platform

    slices = campaign.slices.order_by("index")
    applied_so_far = slices.filter(applied=True).aggregate(total=Sum("planned"))["total"] or 0
    return {
        "id": campaign.pk,
        "merchant": {
            "id": str(campaign.merchant.public_id),
            "name": campaign.merchant.display_name,
        },
        "metric": campaign.metric,
        "target_total": campaign.target_total,
        "window_hours": str(campaign.window_hours),
        "slices_total": campaign.slices_total,
        "slice_seconds": campaign.slice_seconds,
        "start_at": iso_platform(campaign.start_at),
        "end_at": iso_platform(campaign.end_at),
        "status": campaign.status,
        "seed": campaign.seed,
        "applied_total": campaign.applied_total,
        "applied_planned": applied_so_far,
        "terminated_at": iso_platform(campaign.terminated_at) if campaign.terminated_at else None,
        "terminated_by": campaign.terminated_by.display_name if campaign.terminated_by else "",
        "created_at": iso_platform(campaign.created_at),
    }


def campaign_slice_rows(campaign: GrowthCampaign) -> list[dict]:
    """单片明细（管理端「分摊计划」抽屉 + 验收脚本用）。"""

    from common.platform_time import iso_platform

    return [
        {
            "index": row.index,
            "planned": row.planned,
            "applied": row.applied,
            "scheduled_at": iso_platform(row.scheduled_at),
            "applied_at": iso_platform(row.applied_at) if row.applied_at else None,
        }
        for row in campaign.slices.order_by("index")
    ]
