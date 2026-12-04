"""商家端 M07 售后中心 / M08 平台活动中心与推荐返佣。"""

from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from audit.services import record_audit
from merchant_ops.api_utils import date_str, iso, money_str, paginate
from merchant_ops.localization import (
    DEFAULT_LOCALE,
    normalize_locale,
    request_locale,
    request_ui_language,
    title_map_by_public_id,
)
from merchant_ops.merchant_context import MerchantAPIView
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
    commission_state_label,
    commission_tier_label,
    completed_order_counts_by_period,
    completed_orders_by_period,
    current_period,
    order_detail_row,
    rate_text,
    refresh_current_accruals,
)
from merchants.services import ensure_referral_code
from orders.commerce_payloads import refund_payloads

AFTER_SALE_KINDS = (AfterSale.Kind.COMPLAINT, AfterSale.Kind.RETURN)


def _after_sale_payload(
    record: AfterSale, *, detail: bool = False, locale: str | None = None
) -> dict:
    payload = {
        "id": str(record.public_id),
        "order_id": str(record.order.public_id),
        # X2-01：售后展示**子订单号**（父订单号仅内部关联）。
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
        "currency": record.currency,
        "created_at": iso(record.created_at),
        "completed_at": iso(record.completed_at),
        "readonly": record.state in (AfterSale.State.COMPLETED, AfterSale.State.REJECTED),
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
        payload["order"] = {
            "id": str(record.order.public_id),
            "status": record.order.status,
            "paid": bool(getattr(record.order, "paid_at", None)),
        }
        item = record.merchant_order.items.first() if record.merchant_order_id else None
        title = item.title if item else ""
        if item and locale:
            # 售后详情只展示一件商品：一次 IN 查询，逐单调用也不构成 N+1。
            title = (
                title_map_by_public_id([item.spu_public_id], locale).get(str(item.spu_public_id))
                or title
            )
        payload["product"] = (
            {
                "title": title,
                "quantity": item.quantity,
                "unit_price": money_str(item.unit_price),
            }
            if item
            else None
        )
        # 阶段 2：售后详情内嵌退款编号（目前只有管理端手动补录的数据）。
        payload["refunds"] = refund_payloads(
            record.refunds.select_related("payment", "after_sale").order_by("created_at", "pk"),
            iso_fn=iso,
        )
    return payload


class MerchantAfterSalesView(MerchantAPIView):
    permission_any = ("merchant.aftersales.manage",)

    def get(self, request):
        queryset = AfterSale.objects.select_related("order", "merchant_order").filter(
            merchant=request.merchant
        )
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind and kind != "ALL" and kind in AFTER_SALE_KINDS:
            queryset = queryset.filter(kind=kind)
        state = (request.query_params.get("state") or "").strip().upper()
        if state and state != "ALL":
            queryset = queryset.filter(state=state)
        query = (request.query_params.get("q") or "").strip()
        if query:
            condition = Q(issue__icontains=query) | Q(progress__icontains=query)
            # 2026-11-27 全站编号改造：售后号 JYA / 订单号 JYO 都是字符串。
            condition |= Q(public_id__iexact=query)
            condition |= Q(order__public_id__iexact=query)
            queryset = queryset.filter(condition).distinct()
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        counts = {
            "ALL": AfterSale.objects.filter(merchant=request.merchant).count(),
            AfterSale.Kind.COMPLAINT: AfterSale.objects.filter(
                merchant=request.merchant, kind=AfterSale.Kind.COMPLAINT
            ).count(),
            AfterSale.Kind.RETURN: AfterSale.objects.filter(
                merchant=request.merchant, kind=AfterSale.Kind.RETURN
            ).count(),
        }
        return Response(
            {"items": [_after_sale_payload(record) for record in rows], "counts": counts, **meta}
        )


class MerchantAfterSaleDetailView(MerchantAPIView):
    permission_any = ("merchant.aftersales.manage",)

    def get(self, request, public_id):
        record = _resolve_after_sale(request, public_id)
        return Response(
            {"after_sale": _after_sale_payload(record, detail=True, locale=request_locale(request))}
        )


def _resolve_after_sale(request, public_id) -> AfterSale:
    record = (
        AfterSale.objects.select_related("order", "merchant_order")
        .filter(merchant=request.merchant, public_id=public_id)
        .first()
    )
    if record is None:
        raise StaffApiError(
            business_code="AFTER_SALE_NOT_FOUND",
            message="售后单不存在或不属于当前店铺。",
            status_code=404,
        )
    return record


class MerchantAfterSaleActionsView(MerchantAPIView):
    permission_any = ("merchant.aftersales.manage",)

    def post(self, request, public_id):
        record = _resolve_after_sale(request, public_id)
        payload = request.data or {}
        action = str(payload.get("action") or "").strip().lower()

        if record.state in (AfterSale.State.COMPLETED, AfterSale.State.REJECTED):
            raise StaffApiError(
                business_code="AFTER_SALE_CLOSED",
                message="该售后单已关闭，不能再处理。",
                status_code=400,
            )

        if action == "progress":
            note = str(payload.get("progress") or "").strip()
            if not note:
                raise StaffApiError(
                    business_code="PROGRESS_REQUIRED", message="请填写处理进度。", status_code=400
                )
            record.progress = note[:255]
            if record.state == AfterSale.State.PENDING:
                record.state = AfterSale.State.PROCESSING
            record.save(update_fields=["progress", "state", "updated_at"])
            append_after_sale_event(
                record,
                actor_type=AfterSaleEvent.Actor.MERCHANT,
                action="更新处理进度",
                content=note,
            )
        elif action == "proof":
            # 售后凭证：只接受本服务上传产生的 /media/ 路径或 http(s) 链接，
            # 前端上传后用返回的 URL 提交，避免把外部乱链写进库里。
            images = payload.get("images")
            if not isinstance(images, list):
                raise StaffApiError(
                    business_code="PROOF_INVALID",
                    message="凭证必须是图片地址数组。",
                    status_code=400,
                )
            cleaned = []
            for item in images:
                url = str(item or "").strip()
                if not url:
                    continue
                if not (
                    url.startswith("/media/")
                    or url.startswith("http://")
                    or url.startswith("https://")
                ):
                    raise StaffApiError(
                        business_code="PROOF_URL_INVALID",
                        message="凭证地址不合法，请通过上传按钮添加。",
                        status_code=400,
                    )
                cleaned.append(url)
            if len(cleaned) > 5:
                raise StaffApiError(
                    business_code="PROOF_TOO_MANY", message="凭证最多 5 张。", status_code=400
                )
            record.proof = cleaned
            record.save(update_fields=["proof", "updated_at"])
            append_after_sale_event(
                record,
                actor_type=AfterSaleEvent.Actor.MERCHANT,
                action="更新凭证",
                content=f"共 {len(cleaned)} 张",
            )
        elif action == "escalate":
            if record.state == AfterSale.State.PLATFORM:
                raise StaffApiError(
                    business_code="AFTER_SALE_ALREADY_PLATFORM",
                    message="该售后单已在平台介入中。",
                    status_code=400,
                )
            note = str(payload.get("note") or "").strip()
            record.state = AfterSale.State.PLATFORM
            record.save(update_fields=["state", "updated_at"])
            append_after_sale_event(
                record,
                actor_type=AfterSaleEvent.Actor.MERCHANT,
                action="申请平台介入",
                content=note,
            )
        elif action == "complete":
            # 用户确认收货（子单已完成）后不得再办理退货类售后；
            # 投诉咨询不受这条限制。
            if (
                record.kind == AfterSale.Kind.RETURN
                and record.merchant_order_id
                and record.merchant_order.status == "COMPLETED"
            ):
                raise StaffApiError(
                    business_code="RETURN_AFTER_RECEIPT_BLOCKED",
                    message="用户已确认收货，不能办理退货类售后。",
                    status_code=400,
                )
            result = str(payload.get("result") or "").strip()
            if not result:
                raise StaffApiError(
                    business_code="RESULT_REQUIRED", message="请填写处理结果。", status_code=400
                )
            record.result = result
            record.state = AfterSale.State.COMPLETED
            record.completed_at = timezone.now()
            record.save(update_fields=["result", "state", "completed_at", "updated_at"])
            append_after_sale_event(
                record, actor_type=AfterSaleEvent.Actor.MERCHANT, action="完成处理", content=result
            )
        else:
            raise StaffApiError(
                business_code="ACTION_INVALID", message="不支持的处理动作。", status_code=400
            )

        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_AFTER_SALE_HANDLED",
            target_type="after_sale",
            target_id=str(record.public_id),
            reason="",
            before_state={},
            after_state={"action": action, "state": record.state},
            tenant_type="MERCHANT",
            tenant_id=str(request.merchant.public_id),
        )
        record.refresh_from_db()
        return Response(
            {"after_sale": _after_sale_payload(record, detail=True, locale=request_locale(request))}
        )


# --------------------------------------------------------------------------
# M08 活动与推荐返佣
# --------------------------------------------------------------------------


def _activity_payload(activity: MerchantActivity, *, joined: bool, joined_at=None) -> dict:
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
        "joined": joined,
        "joined_at": iso(joined_at),
        "participants": activity.participations.count(),
    }
    # 迭代02：常驻活动不展示任何时间（创建即生效）。
    if activity.kind == MerchantActivity.Kind.PERMANENT:
        payload["start"] = None
        payload["end"] = None
    return payload


def _expire_due_activities() -> int:
    """限时活动到期自动下架（迭代02）：end_date < 今天 → ENDED，同步商家端。"""

    from django.utils import timezone as tz

    expired = MerchantActivity.objects.filter(
        kind=MerchantActivity.Kind.LIMITED,
        state=MerchantActivity.State.ONGOING,
        end_date__lt=tz.localdate(),
    ).update(state=MerchantActivity.State.ENDED)
    return expired


# S2-16 参与记录状态（原文照用）：进行中 / 已结束 / 已退出。
PARTICIPATION_STATUS_LABELS = {
    "ONGOING": "进行中",
    "ENDED": "已结束",
    "LEFT": "已退出",
}
# 2026-12-04：固定枚举按请求语言下发（自定义的活动标题/说明仍原样）。
PARTICIPATION_STATUS_LABELS_EN = {
    "ONGOING": "In progress",
    "ENDED": "Ended",
    "LEFT": "Left",
}


def _participation_status_label(status: str, locale: str = "") -> str:
    if (normalize_locale(locale) or DEFAULT_LOCALE).lower().startswith("en"):
        return PARTICIPATION_STATUS_LABELS_EN.get(status) or PARTICIPATION_STATUS_LABELS[status]
    return PARTICIPATION_STATUS_LABELS[status]


def _participation_status(participation: MerchantActivityParticipation) -> str:
    """已退出 > 已结束 > 进行中（活动结束只改状态，记录保留）。"""

    if participation.left_at is not None:
        return "LEFT"
    if participation.activity.state == MerchantActivity.State.ENDED:
        return "ENDED"
    return "ONGOING"


def _merchant_product_count(merchant) -> int:
    """参与记录里的「关联商品数」：该商家当前在售（ACTIVE offer + 可售 SPU）的商品数。

    活动本身不挂商品明细，因此按「商家参与活动时可投放的在售商品」口径统计；
    只算 SPU 粒度，多规格不重复计数。
    """

    from catalog.models import Spu
    from offers.models import Offer

    return (
        Offer.objects.filter(
            merchant=merchant,
            status=Offer.Status.ACTIVE,
            sku__spu__status=Spu.Status.ACTIVE,
        )
        .values("sku__spu_id")
        .distinct()
        .count()
    )


def _participation_payload(
    participation: MerchantActivityParticipation, *, product_count: int, locale: str = ""
) -> dict:
    activity = participation.activity
    status = _participation_status(participation)
    return {
        "id": participation.pk,
        "activity_id": str(activity.public_id),
        # 活动名是运营自定义内容，原样展示（不翻译）。
        "activity_name": activity.title,
        "activity_state": activity.state,
        "joined_at": iso(participation.joined_at),
        "left_at": iso(participation.left_at),
        "status": status,
        "status_label": _participation_status_label(status, locale),
        "product_count": product_count,
        "exposure_added": participation.exposure_added,
    }


def _participation_records(request):
    """我的活动参与记录（S2-16）：按参与时间倒序 + 分页，活动结束的记录保留。"""

    _expire_due_activities()
    queryset = (
        MerchantActivityParticipation.objects.select_related("activity")
        .filter(merchant=request.merchant, activity__is_referral=False)
        .order_by("-joined_at", "-pk")
    )
    rows, meta = paginate(queryset, request)
    product_count = _merchant_product_count(request.merchant)
    locale = request_locale(request)
    return Response(
        {
            "items": [
                _participation_payload(row, product_count=product_count, locale=locale)
                for row in rows
            ],
            "summary": {"product_count": product_count},
            **meta,
        }
    )


class MerchantActivitiesView(MerchantAPIView):
    permission_any = ("merchant.activities.view",)

    def get(self, request):
        # S2-16：参与记录复用本路由（`?scope=participations`），不再新开路由。
        # 记录按参与时间倒序 + 分页，活动结束后状态自动变「已结束」但记录保留。
        if (request.query_params.get("scope") or "").strip().lower() == "participations":
            return _participation_records(request)
        # 惰性到期检查（生产由 run_order_sweeps 兜底）。
        _expire_due_activities()
        queryset = MerchantActivity.objects.filter(
            is_referral=False, state=MerchantActivity.State.ONGOING
        )
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind in (MerchantActivity.Kind.PERMANENT, MerchantActivity.Kind.LIMITED):
            queryset = queryset.filter(kind=kind)
        joined_ids = dict(
            MerchantActivityParticipation.objects.filter(
                merchant=request.merchant,
                activity__in=queryset,
                # S2-16：已退出的记录不算「已参与」，商家可重新参与。
                left_at__isnull=True,
            ).values_list("activity_id", "joined_at")
        )
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        return Response(
            {
                "items": [
                    _activity_payload(
                        activity,
                        joined=activity.pk in joined_ids,
                        joined_at=joined_ids.get(activity.pk),
                    )
                    for activity in rows
                ],
                **meta,
            }
        )


class MerchantActivityDetailView(MerchantAPIView):
    permission_any = ("merchant.activities.view",)

    def get(self, request, public_id):
        activity = MerchantActivity.objects.filter(public_id=public_id, is_referral=False).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        participation = MerchantActivityParticipation.objects.filter(
            activity=activity, merchant=request.merchant
        ).first()
        payload = _activity_payload(
            activity,
            joined=participation is not None and participation.left_at is None,
            joined_at=participation.joined_at if participation else None,
        )
        payload["exposure_added"] = participation.exposure_added if participation else 0
        return Response({"activity": payload})


class MerchantActivityJoinView(MerchantAPIView):
    permission_any = ("merchant.activities.view",)

    def post(self, request, public_id):
        activity = MerchantActivity.objects.filter(public_id=public_id, is_referral=False).first()
        if activity is None:
            raise StaffApiError(
                business_code="ACTIVITY_NOT_FOUND", message="活动不存在。", status_code=404
            )
        # S2-16：同一路由支持退出（``{"action": "leave"}``），退出只记 left_at，
        # **不删参与记录**（记录保留，状态变「已退出」）。
        action = str((request.data or {}).get("action") or "join").strip().lower()
        if action == "leave":
            participation = MerchantActivityParticipation.objects.filter(
                activity=activity, merchant=request.merchant
            ).first()
            if participation is None:
                raise StaffApiError(
                    business_code="PARTICIPATION_NOT_FOUND",
                    message="没有这条活动参与记录。",
                    status_code=404,
                )
            if participation.left_at is None:
                participation.left_at = timezone.now()
                participation.save(update_fields=["left_at"])
                record_audit(
                    request=request,
                    actor=request.staff_account,
                    action="MERCHANT_ACTIVITY_LEFT",
                    target_type="merchant_activity",
                    target_id=str(activity.public_id),
                    reason="",
                    before_state={"joined_at": iso(participation.joined_at)},
                    after_state={"left_at": iso(participation.left_at)},
                    tenant_type="MERCHANT",
                    tenant_id=str(request.merchant.public_id),
                )
            return Response(
                {
                    "joined": False,
                    "left_at": iso(participation.left_at),
                    "participation": _participation_payload(
                        participation,
                        product_count=_merchant_product_count(request.merchant),
                    ),
                }
            )
        if activity.state != MerchantActivity.State.ONGOING:
            raise StaffApiError(
                business_code="ACTIVITY_ENDED", message="活动已结束，不能参与。", status_code=400
            )
        participation, created = MerchantActivityParticipation.objects.get_or_create(
            activity=activity, merchant=request.merchant
        )
        if not created and participation.left_at is not None:
            # 退出后重新参与：复用同一行（一活动一商家只有一条记录），清掉 left_at。
            participation.left_at = None
            participation.save(update_fields=["left_at"])
        if created:
            # 迭代02：参与活动 = 加一点曝光（与【商家关注与曝光】同源），
            # exposure_added 记在参与记录上，商家端/管理端都能看到。
            from merchants.services import add_exposure

            add_exposure(request.merchant, count=1)
            participation.exposure_added = 1
            participation.save(update_fields=["exposure_added"])
            record_audit(
                request=request,
                actor=request.staff_account,
                action="MERCHANT_ACTIVITY_JOINED",
                target_type="merchant_activity",
                target_id=str(activity.public_id),
                reason="",
                before_state={},
                after_state={
                    "merchant": str(request.merchant.public_id),
                    "exposure_added": 1,
                },
                tenant_type="MERCHANT",
                tenant_id=str(request.merchant.public_id),
            )
        return Response(
            {
                "joined": True,
                "created": created,
                "exposure_added": participation.exposure_added,
                "activity": _activity_payload(
                    activity, joined=True, joined_at=participation.joined_at
                ),
            }
        )


class MerchantReferralView(MerchantAPIView):
    permission_any = ("merchant.activities.view",)

    def get(self, request):
        merchant = request.merchant
        code = ensure_referral_code(merchant)
        program = ReferralProgram.load()
        ui_language = request_ui_language(request)
        # 实时累计：先把本人名下被邀请商家的当月 ACCRUING 刷成最新。
        refresh_current_accruals(referrer=merchant)
        commissions = list(
            ReferralCommission.objects.select_related("referral__referee", "referral__referrer")
            .filter(referral__referrer=merchant)
            .order_by("-period", "-pk")
        )
        referrals = list(
            MerchantReferral.objects.filter(referrer=merchant).select_related("referee")
        )
        period = current_period()
        record_keys = {(item.period, item.referral.referee_id): item for item in commissions}
        counts = completed_order_counts_by_period(
            [item.referee_id for item in referrals],
            [item.period for item in commissions] + [period],
        )

        # 本月概览：按被邀请商家分别累计后再汇总（档位每商家独立）。
        current_rows = [
            item
            for item in commissions
            if item.period == period and item.state == ReferralCommission.State.ACCRUING
        ]
        current_labels = {
            commission_tier_label(item, program, locale=ui_language) for item in current_rows
        }
        if len(current_labels) == 1:
            current_tier_label = current_labels.pop()
        elif current_labels:
            current_tier_label = "多档位（按被邀请商家分别计算）"
        else:
            current_tier_label = "—"
        current_month = {
            "period": period,
            "accrued_total": money_str(
                sum((item.shipped_amount for item in current_rows), Decimal("0"))
            ),
            "tier_label": current_tier_label,
            "estimated_amount": money_str(
                sum((item.amount for item in current_rows), Decimal("0"))
            ),
            "order_count": sum(
                counts.get((item.period, item.referral.referee_id), 0) for item in current_rows
            ),
            "referees": [
                {
                    "referee": {
                        "id": str(item.referral.referee.public_id),
                        "name": item.referral.referee.display_name,
                    },
                    "accrued_total": money_str(item.shipped_amount),
                    "rate": rate_text(item.rate),
                    "tier_label": commission_tier_label(
                        item, program, locale=ui_language
                    ),
                    "estimated_amount": money_str(item.amount),
                    "order_count": counts.get((item.period, item.referral.referee_id), 0),
                }
                for item in current_rows
            ],
        }

        # 订单级明细：按 (月份 × 被邀请商家) 分组，只含已完成订单（一次查询）。
        grouped_orders = completed_orders_by_period(
            [item.referee_id for item in referrals],
            [item.period for item in commissions] + [period],
        )
        order_details = []
        for (group_period, merchant_id), orders in grouped_orders.items():
            record = record_keys.get((group_period, merchant_id))
            if record is None:
                # 不在返佣范围内的月份/商家（超有效月数、未绑定推荐关系）不展示。
                continue
            rate = Decimal(str(record.rate or "0"))
            order_details.append(
                {
                    "period": group_period,
                    "referee": {
                        "id": str(record.referral.referee.public_id),
                        "name": record.referral.referee.display_name,
                    },
                    "commission_id": str(record.public_id),
                    "state": record.state,
                    "state_label": commission_state_label(record.state),
                    "rate": rate_text(rate),
                    "order_count": len(orders),
                    "items_total": money_str(record.shipped_amount),
                    "amount": money_str(record.amount),
                    "orders": [order_detail_row(order, rate) for order in orders],
                }
            )
        order_details.sort(key=lambda row: (row["period"], row["referee"]["name"]), reverse=True)

        # M3（2026-12-04）：历史返佣记录弹窗数据——只含 PAID，按 period(YYYY-MM)
        # 汇总成一行（邀请新商家本月累计发货金额 + 返佣金额），月份倒序最多 12 行。
        # 聚合复用上面已经取到的 commissions（一次查询），不额外发 SQL。
        paid_history: dict[str, dict] = {}
        for commission in commissions:
            if commission.state != ReferralCommission.State.PAID:
                continue
            bucket = paid_history.setdefault(
                commission.period,
                {"period": commission.period, "amount": Decimal("0"), "commission": Decimal("0")},
            )
            bucket["amount"] += commission.shipped_amount or Decimal("0")
            bucket["commission"] += commission.amount or Decimal("0")
        history = [
            {
                "period": bucket["period"],
                "amount": money_str(bucket["amount"]),
                "commission": money_str(bucket["commission"]),
            }
            for bucket in sorted(
                paid_history.values(), key=lambda row: row["period"], reverse=True
            )[:12]
        ]

        return Response(
            {
                "referral_code": code,
                "valid_months": program.valid_months,
                "tiers": list(program.tiers or []),
                "current_month": current_month,
                "history": history,
                "stats": {
                    "referred_count": len(referrals),
                    "paid_amount": money_str(
                        sum(
                            c.amount
                            for c in commissions
                            if c.state == ReferralCommission.State.PAID
                        )
                    ),
                    "pending_amount": money_str(
                        sum(
                            c.amount
                            for c in commissions
                            if c.state == ReferralCommission.State.PENDING_PAY
                        )
                    ),
                    "accruing_amount": money_str(
                        sum(
                            c.amount
                            for c in commissions
                            if c.state == ReferralCommission.State.ACCRUING
                        )
                    ),
                },
                "referrals": [
                    {
                        "merchant_id": str(item.referee.public_id),
                        "name": item.referee.display_name,
                        "joined_at": iso(item.created_at),
                        "code_used": item.code_used,
                    }
                    for item in referrals[:50]
                ],
                "commissions": [
                    {
                        "id": str(commission.public_id),
                        "period": commission.period,
                        "referee": commission.referral.referee.display_name,
                        "referee_id": str(commission.referral.referee.public_id),
                        # 2026-12-04 口径：当月已完成订单的订单金额合计（items_total）。
                        "shipped_amount": money_str(commission.shipped_amount),
                        "rate": rate_text(commission.rate),
                        "tier_label": commission_tier_label(
                            commission, program, locale=ui_language
                        ),
                        "order_count": counts.get(
                            (commission.period, commission.referral.referee_id), 0
                        ),
                        "amount": money_str(commission.amount),
                        "state": commission.state,
                        "state_label": commission_state_label(commission.state),
                        "calculated_at": iso(commission.calculated_at),
                        "paid_at": iso(commission.paid_at),
                    }
                    for commission in commissions[:100]
                ],
                "order_details": order_details,
            }
        )
