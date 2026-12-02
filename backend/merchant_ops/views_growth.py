"""A15 商家关注与曝光：只做增量调整，不承载平台规则配置。

A-05 起增加「时间窗内随机分摊」的活动入口（``/admin/growth/campaigns``）：
活动只生成分摊计划，真正的入账由 ``manage.py apply_growth_slices`` 推进。
"""

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.permissions import StaffRbacPermission
from audit.models import AuditLog
from audit.services import record_audit
from merchant_ops.api_utils import OpsAPIView, iso, paginate, parse_positive_int
from merchant_ops.growth_services import (
    GrowthError,
    campaign_payload,
    campaign_slice_rows,
    create_growth_campaign,
    terminate_campaign,
)
from merchant_ops.models import GrowthCampaign
from merchants.models import Merchant
from merchants.services import add_exposure, add_followers


def _row(merchant: Merchant) -> dict:
    from django.utils import timezone

    return {
        "id": str(merchant.public_id),
        "name": merchant.display_name,
        "status": merchant.onboarding_status,
        # C-14：``followers`` 给**展示总量**（真实关注 + 人工调整），
        # ``followers_manual`` / ``follower_count`` 保留两条来源，便于对账。
        "followers": merchant.followers_total,
        "followers_manual": merchant.followers,
        "follower_count": merchant.follower_count,
        "follow_delta": merchant.follow_delta,
        "follow_day": merchant.follow_day.isoformat() if merchant.follow_day else None,
        "exposure": merchant.exposure,
        # 今日曝光度 = 当日累计新增，每天自动清零（WP-42 文档 M01 §4）。
        "exposure_delta": merchant.exposure_delta
        if merchant.exposure_day == timezone.localdate()
        else 0,
        "exposure_day": merchant.exposure_day.isoformat() if merchant.exposure_day else None,
    }


class AdminGrowthView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]
    view_permissions = ["merchants.growth.view"]

    def get(self, request):
        queryset = Merchant.objects.exclude(merchant_type=Merchant.Type.IMPORT_FALLBACK).exclude(
            onboarding_status=Merchant.OnboardingStatus.DRAFT
        )
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：占位提示「店铺 ID」此前实际不生效，补上编号搜索。
            queryset = queryset.filter(
                Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(public_id__icontains=query)
            )
        rows, meta = paginate(
            # 按入驻时间固定排序：调整关注/曝光后列表顺序不变（用户要求）。
            queryset.order_by("-created_at", "-pk"),
            request,
        )
        return Response({"items": [_row(merchant) for merchant in rows], **meta})


class AdminGrowthActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]

    def post(self, request, public_id):
        from accounts_staff.api_exceptions import StaffApiError

        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        before = {"followers": merchant.followers, "exposure": merchant.exposure}

        if action == "add_followers":
            count = parse_positive_int(payload.get("count"), field="新增关注")
            merchant = add_followers(merchant, count=count)
            audit_action = "MERCHANT_FOLLOWERS_ADDED"
        elif action == "add_exposure":
            count = parse_positive_int(payload.get("count"), field="新增曝光")
            merchant = add_exposure(merchant, count=count)
            audit_action = "MERCHANT_EXPOSURE_ADDED"
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )

        record_audit(
            request=request,
            actor=request.staff_account,
            action=audit_action,
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state=before,
            after_state={"followers": merchant.followers, "exposure": merchant.exposure},
            tenant_type="merchant",
            tenant_id=str(merchant.public_id),
        )
        return Response({"merchant": _row(merchant)})


class AdminGrowthRecordsView(OpsAPIView):
    """调整记录：直接读审计日志（关注/曝光调整本就要求留痕）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]
    view_permissions = ["merchants.growth.view"]

    def get(self, request):
        queryset = AuditLog.objects.select_related("actor").filter(
            action__in=["MERCHANT_FOLLOWERS_ADDED", "MERCHANT_EXPOSURE_ADDED"]
        )
        merchant_id = (request.query_params.get("merchant") or "").strip()
        if merchant_id:
            queryset = queryset.filter(target_id=merchant_id)
        rows, meta = paginate(queryset.order_by("-created_at"), request)
        # 店铺名一次性解析，避免每行查库；记录里的店铺可能已删除，名字回退为空。
        from merchants.models import Merchant as MerchantModel

        target_ids = {log.target_id for log in rows}
        names = (
            {
                str(m.public_id): m.display_name
                for m in MerchantModel.objects.filter(public_id__in=target_ids)
            }
            if target_ids
            else {}
        )
        return Response(
            {
                "items": [
                    {
                        "id": str(log.pk),
                        "occurred_at": iso(log.created_at),
                        "operator": log.actor.display_name if log.actor else "系统",
                        "action": log.action,
                        "target_id": log.target_id,
                        "target_name": names.get(log.target_id, ""),
                        "before": log.before_state,
                        "after": log.after_state,
                    }
                    for log in rows
                ],
                **meta,
            }
        )


# --------------------------------------------------------------------------
# A-05 时间窗内随机分摊（活动 / 计划 / 终止）
# --------------------------------------------------------------------------


def _parse_start_at(raw):
    """``start_at`` 允许空（立即开始）或 ISO 8601（可带时区）。"""

    from django.utils.dateparse import parse_datetime

    from accounts_staff.api_exceptions import StaffApiError

    text = (raw or "").strip() if isinstance(raw, str) else ""
    if not text:
        return None
    parsed = parse_datetime(text.replace("Z", "+00:00"))
    if parsed is None:
        raise StaffApiError(
            business_code="START_AT_INVALID",
            message="开始时间格式不正确（ISO 8601）。",
            status_code=400,
        )
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


class AdminGrowthCampaignsView(OpsAPIView):
    """A-05：活动列表 + 新建活动（新建即生成分摊计划）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]
    view_permissions = ["merchants.growth.view"]

    def get(self, request):
        queryset = GrowthCampaign.objects.select_related("merchant", "terminated_by")
        merchant_id = (request.query_params.get("merchant") or "").strip()
        if merchant_id:
            queryset = queryset.filter(merchant__public_id=merchant_id)
        status_param = (request.query_params.get("status") or "").strip().upper()
        if status_param:
            queryset = queryset.filter(status=status_param)
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        return Response({"items": [campaign_payload(row) for row in rows], **meta})

    def post(self, request):
        from accounts_staff.api_exceptions import StaffApiError

        payload = request.data or {}
        merchant_public_id = (payload.get("merchant") or payload.get("merchant_id") or "").strip()
        merchant = Merchant.objects.filter(public_id=merchant_public_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        try:
            campaign = create_growth_campaign(
                merchant=merchant,
                metric=(payload.get("metric") or "").strip().upper(),
                target_total=payload.get("target_total"),
                window_hours=payload.get("window_hours"),
                start_at=_parse_start_at(payload.get("start_at")),
                seed=payload.get("seed"),
                slices=payload.get("slices"),
                created_by=request.staff_account,
            )
        except GrowthError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc

        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_GROWTH_CAMPAIGN_CREATED",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state={},
            after_state={
                "metric": campaign.metric,
                "target_total": campaign.target_total,
                "window_hours": str(campaign.window_hours),
                "slices_total": campaign.slices_total,
                "seed": campaign.seed,
            },
            tenant_type="merchant",
            tenant_id=str(merchant.public_id),
        )
        return Response({"campaign": campaign_payload(campaign)}, status=201)


class AdminGrowthCampaignDetailView(OpsAPIView):
    """A-05：单个活动 + 分摊明细（``slices``）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]
    view_permissions = ["merchants.growth.view"]

    def get(self, request, campaign_id):
        from accounts_staff.api_exceptions import StaffApiError

        campaign = (
            GrowthCampaign.objects.select_related("merchant", "terminated_by")
            .filter(pk=campaign_id)
            .first()
        )
        if campaign is None:
            raise StaffApiError(
                business_code="CAMPAIGN_NOT_FOUND", message="活动不存在。", status_code=404
            )
        return Response(
            {"campaign": campaign_payload(campaign), "slices": campaign_slice_rows(campaign)}
        )


class AdminGrowthCampaignActionsView(OpsAPIView):
    """A-05：中途终止（``{"action": "terminate"}``）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.growth.manage"]

    def post(self, request, campaign_id):
        from accounts_staff.api_exceptions import StaffApiError

        campaign = GrowthCampaign.objects.filter(pk=campaign_id).first()
        if campaign is None:
            raise StaffApiError(
                business_code="CAMPAIGN_NOT_FOUND", message="活动不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        if action != "terminate":
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )
        before = {"status": campaign.status, "applied_total": campaign.applied_total}
        try:
            campaign = terminate_campaign(campaign, staff=request.staff_account)
        except GrowthError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_GROWTH_CAMPAIGN_TERMINATED",
            target_type="merchant",
            target_id=str(campaign.merchant.public_id),
            reason=(request.data or {}).get("reason") or "",
            before_state=before,
            after_state={"status": campaign.status, "applied_total": campaign.applied_total},
            tenant_type="merchant",
            tenant_id=str(campaign.merchant.public_id),
        )
        return Response({"campaign": campaign_payload(campaign)})
