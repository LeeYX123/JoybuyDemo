"""A08 售后处理 / A09 平台活动与推荐返佣。"""

from decimal import Decimal

from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import (
    OpsAPIView,
    date_str,
    iso,
    money_str,
    paginate,
    parse_amount,
    parse_date,
    require,
)
from merchant_ops.models import (
    AfterSale,
    AfterSaleEvent,
    MerchantActivity,
    MerchantActivityParticipation,
    MerchantReferral,
    ReferralCommission,
    ReferralProgram,
)
from merchant_ops.services import (
    append_after_sale_event,
    calculate_commissions,
    commission_state_label,
    commission_tier_label,
    completed_order_counts_by_period,
    completed_orders_by_period,
    current_period,
    order_detail_row,
    pay_commission,
    previous_period,
    rate_text,
    refresh_current_accruals,
    refresh_referral_accrual,
)
from orders.commerce_payloads import refund_payloads

DECISION_STATE = {
    AfterSale.Decision.INVESTIGATE: AfterSale.State.PLATFORM,
    AfterSale.Decision.COMPLETE: AfterSale.State.COMPLETED,
    AfterSale.Decision.REJECT_RETURN: AfterSale.State.REJECTED,
}


# --------------------------------------------------------------------------
# A08 售后
# --------------------------------------------------------------------------


def _after_sale_payload(record: AfterSale, *, detail=False) -> dict:
    payload = {
        "id": str(record.public_id),
        "merchant": {
            "id": str(record.merchant.public_id),
            "name": record.merchant.display_name,
        },
        "order_id": str(record.order.public_id),
        # X2-01：管理端同样展示子订单号（父订单号仅内部关联）。
        "merchant_order_id": str(record.merchant_order.public_id)
        if record.merchant_order_id
        else None,
        "merchant_order_no": str(record.merchant_order.public_id)
        if record.merchant_order_id
        else None,
        "kind": record.kind,
        "state": record.state,
        "issue": record.issue,
        "progress": record.progress,
        "result": record.result,
        "platform_decision": record.platform_decision,
        "proof": list(record.proof or []),
        "created_at": iso(record.created_at),
        "completed_at": iso(record.completed_at),
    }
    if detail:
        payload["events"] = [
            {
                "id": event.pk,
                "actor": event.actor,
                "actor_label": event.actor_label,
                "action": event.action,
                "content": event.content,
                "created_at": iso(event.created_at),
            }
            for event in record.events.all()
        ]
        payload["order_status"] = record.order.status
        # 阶段 2：售后详情内嵌退款编号（目前只有管理端手动补录的数据）。
        payload["refunds"] = refund_payloads(
            record.refunds.select_related("payment", "after_sale").order_by("created_at", "pk"),
            iso_fn=iso,
        )
    return payload


class AdminAfterSalesView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["aftersales.manage"]
    view_permissions = ["aftersales.view"]

    def get(self, request):
        queryset = AfterSale.objects.select_related("merchant", "order")
        state = (request.query_params.get("state") or "").strip().upper()
        if state and state != "ALL":
            queryset = queryset.filter(state=state)
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind and kind != "ALL":
            queryset = queryset.filter(kind=kind)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：商家编号 JYM 整号/部分号也能搜。
            queryset = queryset.filter(
                Q(merchant__display_name__icontains=query)
                | Q(merchant__public_id__icontains=query)
                | Q(issue__icontains=query)
            )
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        return Response({"items": [_after_sale_payload(row) for row in rows], **meta})


class AdminAfterSaleDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["aftersales.manage"]
    view_permissions = ["aftersales.view"]

    def _get(self, public_id):
        record = (
            AfterSale.objects.select_related("merchant", "order")
            .prefetch_related("events")
            .filter(public_id=public_id)
            .first()
        )
        if record is None:
            raise StaffApiError(
                business_code="AFTER_SALE_NOT_FOUND", message="售后单不存在。", status_code=404
            )
        return record

    def get(self, request, public_id):
        return Response({"after_sale": _after_sale_payload(self._get(public_id), detail=True)})


class AdminAfterSaleActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["aftersales.manage"]
    view_permissions = ["aftersales.view"]

    def post(self, request, public_id):
        record = (
            AfterSale.objects.select_related("merchant", "order")
            .filter(public_id=public_id)
            .first()
        )
        if record is None:
            raise StaffApiError(
                business_code="AFTER_SALE_NOT_FOUND", message="售后单不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        before = {"state": record.state}

        if action == "decide":
            decision = (payload.get("decision") or "").strip().upper()
            if decision not in DECISION_STATE:
                raise StaffApiError(
                    business_code="DECISION_INVALID",
                    message="请选择有效的处理结论。",
                    status_code=400,
                )
            if record.state in {AfterSale.State.COMPLETED, AfterSale.State.REJECTED}:
                raise StaffApiError(
                    business_code="AFTER_SALE_CLOSED",
                    message="该售后已结束，不能重复处理。",
                    status_code=409,
                )
            if (
                decision == AfterSale.Decision.COMPLETE
                and record.kind == AfterSale.Kind.RETURN
                and record.order.status == "COMPLETED"
            ):
                raise StaffApiError(
                    business_code="RETURN_AFTER_RECEIVED",
                    message="订单已确认收货，不能再完成退货处理。",
                    status_code=409,
                )
            record.platform_decision = decision
            record.state = DECISION_STATE[decision]
            if decision == AfterSale.Decision.COMPLETE:
                record.completed_at = timezone.now()
                record.result = (payload.get("result") or "").strip() or record.result
            append_after_sale_event(
                record,
                actor_type=AfterSaleEvent.Actor.PLATFORM,
                actor_label=request.staff_account.display_name,
                action=f"平台结论：{record.get_platform_decision_display()}",
                content=(payload.get("result") or "").strip(),
            )
        elif action == "update_progress":
            record.progress = (payload.get("progress") or "").strip()[:255]
            if record.state == AfterSale.State.PENDING:
                record.state = AfterSale.State.PROCESSING
            append_after_sale_event(
                record,
                actor_type=AfterSaleEvent.Actor.PLATFORM,
                actor_label=request.staff_account.display_name,
                action="更新处理进度",
                content=record.progress,
            )
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )

        record.save()
        record_audit(
            request=request,
            actor=request.staff_account,
            action=f"AFTER_SALE_{action.upper()}",
            target_type="after_sale",
            target_id=str(record.public_id),
            reason="",
            before_state=before,
            after_state={"state": record.state, "decision": record.platform_decision},
            tenant_type="merchant",
            tenant_id=str(record.merchant_id),
        )
        record.refresh_from_db()
        return Response({"after_sale": _after_sale_payload(record, detail=True)})


# --------------------------------------------------------------------------
# A09 平台活动
# --------------------------------------------------------------------------


def _activity_payload(activity: MerchantActivity, *, participants=None) -> dict:
    payload = {
        "id": str(activity.public_id),
        "title": activity.title,
        "kind": activity.kind,
        "state": activity.state,
        "start": date_str(activity.start_date),
        "end": date_str(activity.end_date),
        "description": activity.description,
        "image": activity.image_url,
        "is_referral": activity.is_referral,
        "sort_order": activity.sort_order,
        "participants": participants
        if participants is not None
        else activity.participations.count(),
        "created_at": iso(activity.created_at),
    }
    # 迭代02：常驻活动不展示任何时间（创建即生效），管理端同样隐藏。
    if activity.kind == MerchantActivity.Kind.PERMANENT:
        payload["start"] = None
        payload["end"] = None
    return payload


class AdminActivitiesView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request):
        queryset = MerchantActivity.objects.all()
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind in {"PERMANENT", "LIMITED"}:
            queryset = queryset.filter(kind=kind)
        state = (request.query_params.get("state") or "").strip().upper()
        if state in {"ONGOING", "ENDED"}:
            queryset = queryset.filter(state=state)
        rows, meta = paginate(queryset, request)
        return Response({"items": [_activity_payload(row) for row in rows], **meta})

    def post(self, request):
        payload = request.data or {}
        title = require(payload, "title", label="活动标题").strip()
        # 迭代02：类型勾选 限时/长期。长期（常驻）不设时间、创建即立即生效；
        # 限时活动必须自主设置起止日期，到期自动下架（run_order_sweeps）。
        kind = (
            payload.get("kind")
            if payload.get("kind") in dict(MerchantActivity.Kind.choices)
            else MerchantActivity.Kind.PERMANENT
        )
        if kind == MerchantActivity.Kind.LIMITED:
            start = parse_date(require(payload, "start", label="开始日期"), field="开始日期")
            end = parse_date(require(payload, "end", label="结束日期"), field="结束日期")
        else:
            start = parse_date(payload.get("start"), field="开始日期") or timezone.localdate()
            end = None
        if end and start and end < start:
            raise StaffApiError(
                business_code="DATE_ORDER_INVALID",
                message="结束日期不能早于开始日期。",
                status_code=400,
            )
        is_referral = bool(payload.get("is_referral"))
        if is_referral and MerchantActivity.objects.filter(is_referral=True).exists():
            raise StaffApiError(
                business_code="REFERRAL_ACTIVITY_EXISTS",
                message="推荐返佣常驻活动已存在。",
                status_code=409,
            )
        activity = MerchantActivity.objects.create(
            title=title,
            kind=kind,
            start_date=start,
            end_date=end,
            description=(payload.get("description") or "").strip(),
            image_url=(payload.get("image") or "").strip(),
            is_referral=is_referral,
            sort_order=int(payload.get("sort_order") or 0),
        )
        record_audit(
            request=request,
            actor=request.staff_account,
            action="ACTIVITY_CREATED",
            target_type="merchant_activity",
            target_id=str(activity.public_id),
            reason="",
            before_state={},
            after_state={"title": activity.title, "kind": activity.kind},
        )
        return Response({"activity": _activity_payload(activity)}, status=201)


class AdminActivityDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def _get(self, public_id):
        activity = MerchantActivity.objects.filter(public_id=public_id).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        return activity

    def patch(self, request, public_id):
        activity = self._get(public_id)
        payload = request.data or {}
        before = {"title": activity.title, "state": activity.state}
        if "title" in payload:
            title = (payload.get("title") or "").strip()
            if not title:
                raise StaffApiError(
                    business_code="TITLE_REQUIRED", message="活动标题不能为空。", status_code=400
                )
            activity.title = title
        if "kind" in payload and payload["kind"] in dict(MerchantActivity.Kind.choices):
            activity.kind = payload["kind"]
        if "start" in payload:
            activity.start_date = parse_date(payload.get("start"), field="开始日期")
        if "end" in payload:
            activity.end_date = parse_date(payload.get("end"), field="结束日期")
        if activity.end_date and activity.end_date < activity.start_date:
            raise StaffApiError(
                business_code="DATE_ORDER_INVALID",
                message="结束日期不能早于开始日期。",
                status_code=400,
            )
        if "description" in payload:
            activity.description = (payload.get("description") or "").strip()
        if "image" in payload:
            activity.image_url = (payload.get("image") or "").strip()
        if "sort_order" in payload:
            activity.sort_order = int(payload.get("sort_order") or 0)
        activity.save()
        record_audit(
            request=request,
            actor=request.staff_account,
            action="ACTIVITY_UPDATED",
            target_type="merchant_activity",
            target_id=str(activity.public_id),
            reason="",
            before_state=before,
            after_state={"title": activity.title, "state": activity.state},
        )
        return Response({"activity": _activity_payload(activity)})


class AdminActivityActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def post(self, request, public_id):
        activity = MerchantActivity.objects.filter(public_id=public_id).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        before = {"state": activity.state}
        if action == "end":
            activity.state = MerchantActivity.State.ENDED
        elif action == "reopen":
            activity.state = MerchantActivity.State.ONGOING
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )
        activity.save(update_fields=["state", "updated_at"])
        record_audit(
            request=request,
            actor=request.staff_account,
            action=f"ACTIVITY_{action.upper()}",
            target_type="merchant_activity",
            target_id=str(activity.public_id),
            reason="",
            before_state=before,
            after_state={"state": activity.state},
        )
        return Response({"activity": _activity_payload(activity)})


class AdminActivityParticipationsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request, public_id):
        activity = MerchantActivity.objects.filter(public_id=public_id).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        rows, meta = paginate(
            MerchantActivityParticipation.objects.select_related("merchant")
            .filter(activity=activity)
            .order_by("-joined_at"),
            request,
        )
        return Response(
            {
                "items": [
                    {
                        "id": str(row.merchant.public_id),
                        "merchant": row.merchant.display_name,
                        "joined_at": iso(row.joined_at),
                        "exposure_added": row.exposure_added,
                        "status": activity.state,
                    }
                    for row in rows
                ],
                **meta,
            }
        )

    def post(self, request, public_id):
        """管理端为商家补录参与关系（正常由商家端自行参与）。"""

        activity = MerchantActivity.objects.filter(public_id=public_id).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        payload = request.data or {}
        merchant_id = require(payload, "merchant_id", label="商家")
        from merchants.models import Merchant

        merchant = Merchant.objects.filter(public_id=merchant_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        participation, created = MerchantActivityParticipation.objects.get_or_create(
            activity=activity, merchant=merchant
        )
        return Response(
            {
                "participation": {
                    "id": str(merchant.public_id),
                    "merchant": merchant.display_name,
                    "joined_at": iso(participation.joined_at),
                    "created": created,
                }
            },
            status=201 if created else 200,
        )


# --------------------------------------------------------------------------
# A09 推荐返佣
# --------------------------------------------------------------------------


class AdminReferralProgramView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request):
        program = ReferralProgram.load()
        return Response(
            {
                "program": {
                    "tiers": program.tiers,
                    "valid_months": program.valid_months,
                    "updated_at": iso(program.updated_at),
                }
            }
        )

    def put(self, request):
        payload = request.data or {}
        raw_tiers = payload.get("tiers")
        if not isinstance(raw_tiers, list) or not raw_tiers:
            raise StaffApiError(
                business_code="TIERS_REQUIRED", message="至少需要一个返佣档位。", status_code=400
            )
        tiers = []
        previous_min = None
        for entry in raw_tiers:
            tier_min = parse_amount(entry.get("min"), field="档位最低金额")
            rate = parse_amount(entry.get("rate"), field="返佣比例")
            if tier_min < 0 or rate < 0 or rate > 100:
                raise StaffApiError(
                    business_code="TIER_RANGE_INVALID",
                    message="档位金额不能为负，比例必须在 0 到 100 之间。",
                    status_code=400,
                )
            if previous_min is not None and tier_min <= previous_min:
                raise StaffApiError(
                    business_code="TIER_NOT_INCREASING",
                    message="档位金额必须严格递增。",
                    status_code=400,
                )
            previous_min = tier_min
            tiers.append({"min": str(tier_min), "rate": str(rate)})
        if Decimal(tiers[0]["min"]) != 0:
            raise StaffApiError(
                business_code="TIER_FIRST_NOT_ZERO",
                message="首档最低金额必须为 0。",
                status_code=400,
            )
        months = int(payload.get("valid_months") or 0)
        if months <= 0:
            raise StaffApiError(
                business_code="VALID_MONTHS_INVALID",
                message="返佣有效月数必须大于 0。",
                status_code=400,
            )

        program = ReferralProgram.load()
        before = {"tiers": program.tiers, "valid_months": program.valid_months}
        program.tiers = tiers
        program.valid_months = months
        program.updated_by = request.staff_account
        program.save()
        record_audit(
            request=request,
            actor=request.staff_account,
            action="REFERRAL_PROGRAM_UPDATED",
            target_type="referral_program",
            target_id=str(program.pk),
            reason="",
            before_state=before,
            after_state={"tiers": program.tiers, "valid_months": program.valid_months},
        )
        return Response(
            {
                "program": {
                    "tiers": program.tiers,
                    "valid_months": program.valid_months,
                    "updated_at": iso(program.updated_at),
                }
            }
        )


class AdminReferralCalculateView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def post(self, request):
        payload = request.data or {}
        period = (payload.get("period") or previous_period()).strip()
        if len(period) != 7 or period[4] != "-":
            raise StaffApiError(
                business_code="PERIOD_INVALID",
                message="核算月份格式必须为 YYYY-MM。",
                status_code=400,
            )
        commissions = calculate_commissions(period)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="REFERRAL_CALCULATED",
            target_type="referral_commission",
            target_id=period,
            reason="",
            before_state={},
            after_state={"period": period, "count": len(commissions)},
        )
        return Response({"period": period, "count": len(commissions)})


def _tier_label(
    commission: ReferralCommission, program: ReferralProgram, *, locale: str = "zh"
) -> str:
    """返佣档位标签：``10,000–49,999 · 2%``；规则改过时退回比例。

    比例以记录快照 ``commission.rate`` 为准（2026-12-03 用户拍板：发放实现不变，
    只补展示需要的档位标签）。命中档位的比例与快照不一致 = 规则已改过，此时
    不再展示新规则的区间（会把旧快照说错），只展示比例。

    实现收敛到 :func:`merchant_ops.services.commission_tier_label`，管理端与
    商家端共用同一口径；``locale`` 默认中文（管理端口径）。
    """

    return commission_tier_label(commission, program, locale=locale)


def _rate_text(rate: Decimal) -> str:
    return f"{rate_text(rate)}%"


def _commission_payload(
    commission: ReferralCommission,
    program: ReferralProgram | None = None,
    *,
    order_count: int | None = None,
) -> dict:
    program = program or ReferralProgram.load()
    return {
        "id": str(commission.public_id),
        "period": commission.period,
        "referrer": {
            "id": str(commission.referral.referrer.public_id),
            "name": commission.referral.referrer.display_name,
        },
        "referee": {
            "id": str(commission.referral.referee.public_id),
            "name": commission.referral.referee.display_name,
        },
        # 2026-12-04 口径：shipped_amount 现在是「当月已完成订单的订单金额合计」
        # （items_total，不含运费税费），字段名保留兼容前端。
        "shipped_amount": money_str(commission.shipped_amount),
        "rate": rate_text(commission.rate),
        "tier_label": _tier_label(commission, program),
        "amount": money_str(commission.amount),
        "state": commission.state,
        "state_label": commission_state_label(commission.state),
        "order_count": order_count,
        "calculated_at": iso(commission.calculated_at),
        "paid_at": iso(commission.paid_at),
        # 发放人：列表用 select_related("paid_by") 批量带出，避免 N+1。
        "paid_by": commission.paid_by.display_name if commission.paid_by_id else None,
        "paid_by_name": commission.paid_by.display_name if commission.paid_by_id else None,
    }


class AdminReferralCommissionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request):
        state = (request.query_params.get("state") or "").strip().upper()
        period = (request.query_params.get("period") or "").strip()
        query = (request.query_params.get("q") or "").strip()
        # 实时累计：看「累计中」时先把当月记录刷成最新（写操作只动 ACCRUING）。
        if (not state or state in ("ALL", "ACCRUING")) and (
            not period or period == current_period()
        ):
            refresh_current_accruals()
        queryset = ReferralCommission.objects.select_related(
            "referral__referrer", "referral__referee", "paid_by"
        )
        if state and state != "ALL":
            queryset = queryset.filter(state=state)
        if period:
            queryset = queryset.filter(period=period)
        if query:
            # A1（2026-12-04）：同时匹配**被邀请商家**与**推荐人**。商家编号
            # （JYM…）精确命中排最前，其次店铺名/显示名模糊匹配；空 q 行为不变
            # （不拼任何条件，也不影响状态/月份筛选）。
            exact = Q(referral__referee__public_id__iexact=query) | Q(
                referral__referrer__public_id__iexact=query
            )
            queryset = queryset.filter(
                exact
                | Q(referral__referee__display_name__icontains=query)
                | Q(referral__referrer__display_name__icontains=query)
            ).annotate(
                _q_exact_rank=Case(
                    When(exact, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            queryset = queryset.order_by("_q_exact_rank", "-period", "-pk")
        rows, meta = paginate(queryset, request)
        # 档位标签共用一份规则（避免逐行 ReferralProgram.load()）。
        program = ReferralProgram.load()
        counts = completed_order_counts_by_period(
            [row.referral.referee_id for row in rows], [row.period for row in rows]
        )
        return Response(
            {
                "items": [
                    _commission_payload(
                        row,
                        program,
                        order_count=counts.get((row.period, row.referral.referee_id), 0),
                    )
                    for row in rows
                ],
                **meta,
            }
        )


class AdminReferralCommissionOrdersView(OpsAPIView):
    """某条返佣记录对应 (被邀请商家, 月份) 的已完成订单明细（只读）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request, public_id):
        commission = (
            ReferralCommission.objects.select_related(
                "referral__referrer", "referral__referee", "paid_by"
            )
            .filter(public_id=public_id)
            .first()
        )
        if commission is None:
            raise StaffApiError(
                business_code="COMMISSION_NOT_FOUND", message="返佣记录不存在。", status_code=404
            )
        # 累计中的记录先按最新订单重算一次，保证明细与金额/费率一致。
        if commission.state == ReferralCommission.State.ACCRUING and (
            commission.period == current_period()
        ):
            refresh_referral_accrual(commission.referral, commission.period)
            commission.refresh_from_db()

        grouped = completed_orders_by_period([commission.referral.referee_id], [commission.period])
        orders = grouped.get((commission.period, commission.referral.referee_id), [])
        rate = Decimal(str(commission.rate or "0"))
        items = [order_detail_row(order, rate) for order in orders]
        items_total = sum((Decimal(item["items_total"]) for item in items), Decimal("0"))
        contribution_total = sum((Decimal(item["contribution"]) for item in items), Decimal("0"))
        return Response(
            {
                "id": str(commission.public_id),
                "period": commission.period,
                "referral_id": str(commission.referral.referrer.public_id),
                "referee": {
                    "id": str(commission.referral.referee.public_id),
                    "name": commission.referral.referee.display_name,
                },
                "state": commission.state,
                "rate": rate_text(rate),
                "amount": money_str(commission.amount),
                "shipped_amount": money_str(commission.shipped_amount),
                "order_count": len(items),
                "items_total": money_str(items_total),
                "contribution_total": money_str(contribution_total),
                "rounding_diff": money_str(Decimal(commission.amount) - contribution_total),
                "orders": items,
            }
        )


class AdminReferralCommissionActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def post(self, request, public_id):
        commission = ReferralCommission.objects.filter(public_id=public_id).first()
        if commission is None:
            raise StaffApiError(
                business_code="COMMISSION_NOT_FOUND", message="返佣记录不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        if action != "pay":
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )
        before = {"state": commission.state}
        commission = pay_commission(commission, actor=request.staff_account)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="REFERRAL_COMMISSION_PAID",
            target_type="referral_commission",
            target_id=str(commission.public_id),
            reason="",
            before_state=before,
            after_state={"state": commission.state, "amount": str(commission.amount)},
            tenant_type="merchant",
            tenant_id=str(commission.referral.referrer_id),
        )
        commission.refresh_from_db()
        counts = completed_order_counts_by_period(
            [commission.referral.referee_id], [commission.period]
        )
        return Response(
            {
                "commission": _commission_payload(
                    commission,
                    ReferralProgram.load(),
                    order_count=counts.get((commission.period, commission.referral.referee_id), 0),
                )
            }
        )


class AdminReferralsView(OpsAPIView):
    """推荐关系列表：谁推荐了谁、绑定时间与推荐码。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["activities.manage"]
    view_permissions = ["activities.view"]

    def get(self, request):
        queryset = MerchantReferral.objects.select_related("referrer", "referee")
        rows, meta = paginate(queryset.order_by("-created_at"), request)
        return Response(
            {
                "items": [
                    {
                        "id": str(row.referee.public_id),
                        "referrer": {
                            "id": str(row.referrer.public_id),
                            "name": row.referrer.display_name,
                            "code": row.referrer.referral_code,
                        },
                        "referee": {
                            "id": str(row.referee.public_id),
                            "name": row.referee.display_name,
                        },
                        "code_used": row.code_used,
                        "created_at": iso(row.created_at),
                    }
                    for row in rows
                ],
                **meta,
            }
        )
