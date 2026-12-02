"""A02 商家管理：入驻审核、资金与信誉调整、封店解封。"""

from django.db.models import Count, Q, Sum
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import (
    OpsAPIView,
    csv_response,
    date_str,
    iso,
    money_str,
    paginate,
    parse_amount,
    parse_positive_int,
    require,
)
from merchants.models import Merchant
from merchants.services import (
    add_exposure,
    add_followers,
    create_merchant,
    deduct_credit,
    discount_missing,
    parse_discount_rate,
    review_admission,
    set_merchant_suspension,
    suspend_merchant_if_overdue,
    unsuspend_cooldown,
    update_merchant_profile,
)
from orders.models import MerchantOrder, Order

STATUS_TABS = {
    "PENDING_REVIEW",
    "PENDING_DEPOSIT",
    "ACTIVE",
    "SUSPENDED",
    "REJECTED",
    "DRAFT",
}


def _plain_number(value) -> str:
    """信誉分这类小数按需显示 100 / 98.5，不强制两位小数。"""
    number = float(value or 0)
    return str(int(number)) if number == int(number) else f"{number:.2f}"


def _merchant_payload(merchant: Merchant, *, pending=None) -> dict:
    pending = pending or {}
    return {
        "id": str(merchant.public_id),
        "name": merchant.display_name,
        "legal_name": merchant.legal_name,
        "avatar": merchant.avatar_url,
        "status": merchant.onboarding_status,
        "admission_approved": merchant.admission_approved,
        "admission_reviewed_at": iso(merchant.admission_reviewed_at),
        "deposit_enabled": merchant.deposit_enabled,
        "deposit_required": money_str(merchant.deposit_required)
        if merchant.deposit_required is not None
        else None,
        "deposit_balance": money_str(merchant.deposit_balance),
        "deposit_initial_paid": merchant.deposit_initial_paid,
        "wallet_balance": money_str(merchant.wallet_balance),
        "credit_score": _plain_number(merchant.credit_score),
        "ban_after_days": merchant.ban_after_days,
        "discount_rate": money_str(merchant.discount_rate)
        if merchant.discount_rate is not None
        else None,
        "activity_discount_rate": money_str(merchant.activity_discount_rate)
        if merchant.activity_discount_rate is not None
        else None,
        # 文档 04 M05：任一折扣未补录（NULL / ≤ 0）→ 列表标【待补折扣】。
        "discount_pending": discount_missing(merchant),
        "suspend_reason": merchant.suspend_reason,
        # C-14：展示总量（真实关注 + 人工调整），人工部分单独给字段。
        "followers": merchant.followers_total,
        "followers_manual": merchant.followers,
        "follow_delta": merchant.follow_delta,
        "follow_day": date_str(merchant.follow_day),
        "exposure": merchant.exposure,
        # 今日曝光度 = 当日累计新增，每天自动清零（WP-42 文档 M01 §4）。
        "exposure_delta": merchant.exposure_delta
        if merchant.exposure_day == timezone.localdate()
        else 0,
        "exposure_day": date_str(merchant.exposure_day),
        "referral_code": merchant.referral_code,
        "joined": iso(merchant.created_at),
        "last_online_at": iso(merchant.last_online_at),
        "currency": merchant.currency,
        "pending_order_count": pending.get("count", 0),
        "pending_order_amount": money_str(pending.get("amount") or 0),
    }


def _overdue_pending_info(merchant, days: int) -> dict:
    """按新天数检查是否存在超时未处理订单（封店天数二次确认用）。"""

    from datetime import timedelta

    from django.utils import timezone as tz

    cutoff = tz.now() - timedelta(days=days)
    earliest = (
        MerchantOrder.objects.filter(
            merchant=merchant,
            status=MerchantOrder.Status.PENDING,
            created_at__lt=cutoff,
        )
        # 2026-11-29：父单已取消的子单不算商家超时（与商家端订单列表/待处理同口径）。
        .exclude(order__status=Order.Status.CANCELED)
        .order_by("created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    overdue_days = None
    if earliest:
        overdue_days = int((tz.now() - earliest).total_seconds() // 86400)
    return {
        "overdue": earliest is not None,
        "earliest_pending_created_at": iso(earliest) if earliest else None,
        "overdue_days": overdue_days,
        "days": days,
    }


class AdminMerchantBanCheckView(OpsAPIView):
    """自动封店天数预检：改小天数时前端据此弹二次确认（迭代02）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.manage"]
    view_permissions = ["merchants.view"]

    def get(self, request, public_id):
        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            from accounts_staff.api_exceptions import StaffApiError

            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        days = parse_positive_int(request.query_params.get("days"), field="天数")
        return Response({"ban_check": _overdue_pending_info(merchant, days)})


def _pending_aggregate(merchant_ids) -> dict:
    rows = (
        MerchantOrder.objects.filter(
            merchant_id__in=merchant_ids,
            status=MerchantOrder.Status.PENDING,
        )
        # 2026-11-29：父单已取消的子单不算「待处理」（与商家端订单列表/看板同口径）。
        .exclude(order__status=Order.Status.CANCELED)
        .values("merchant_id")
        .annotate(count=Count("id"), amount=Sum("cost_total"))
    )
    # 迭代02：待发货总金额 = 这些订单的成本价合计（不是零售成交额）。
    return {
        row["merchant_id"]: {"count": row["count"], "amount": row["amount"] or 0} for row in rows
    }


def _filtered_queryset(request):
    # 「全部商家」只排除技术性的导入兜底商家（爬虫没有卖家信息时的收纳桶），
    # 爬虫识别出的来源店铺仍然算真实店铺，否则列表在全新库上会一片空白。
    queryset = Merchant.objects.exclude(merchant_type=Merchant.Type.IMPORT_FALLBACK)
    status = (request.query_params.get("status") or "").strip().upper()
    if status and status != "ALL" and status in STATUS_TABS:
        queryset = queryset.filter(onboarding_status=status)
    # 文档 04 M05：discount=missing → 只看未补录折扣（NULL / ≤ 0）的商家。
    if (request.query_params.get("discount") or "").strip().lower() == "missing":
        queryset = queryset.filter(
            Q(discount_rate__isnull=True)
            | Q(activity_discount_rate__isnull=True)
            | Q(discount_rate__lte=0)
            | Q(activity_discount_rate__lte=0)
        )
    query = (request.query_params.get("q") or "").strip()
    if query:
        condition = Q(display_name__icontains=query) | Q(slug__icontains=query)
        # 2026-11-27 全站编号改造：商家编号 JYM+10 位字符串。
        # 2026-11-28 可搜索下拉框：编号改为 icontains，完整号/部分号都能命中。
        condition |= Q(public_id__icontains=query)
        queryset = queryset.filter(condition)
    return queryset.order_by("-created_at", "-pk")


class AdminMerchantsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.manage"]
    view_permissions = ["merchants.view"]

    def get(self, request):
        rows, meta = paginate(_filtered_queryset(request), request)
        aggregates = _pending_aggregate([merchant.pk for merchant in rows])
        return Response(
            {
                "items": [
                    _merchant_payload(merchant, pending=aggregates.get(merchant.pk))
                    for merchant in rows
                ],
                **meta,
            }
        )

    def post(self, request):
        payload = request.data or {}
        merchant = create_merchant(
            display_name=require(payload, "name", label="店铺名称"),
            legal_name=payload.get("legal_name") or "",
            avatar_url=payload.get("avatar") or "",
            admission_approved=bool(payload.get("admission_approved")),
            require_deposit=bool(payload.get("require_deposit")),
            deposit_required=parse_amount(payload["deposit_required"], field="应缴保证金")
            if payload.get("deposit_required")
            else None,
            ban_after_days=parse_positive_int(
                payload.get("ban_after_days", 4), field="未发货封店天数"
            ),
            # 迭代02：填了推荐码即为邀请入驻，与邀请者建立返佣绑定。
            referrer_code=payload.get("referrer_code") or "",
        )
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_CREATED",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state={},
            after_state={"name": merchant.display_name, "status": merchant.onboarding_status},
        )
        return Response({"merchant": _merchant_payload(merchant)}, status=201)


class AdminMerchantDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.manage"]
    view_permissions = ["merchants.view"]

    def _get(self, public_id):
        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            from accounts_staff.api_exceptions import StaffApiError

            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND",
                message="商家不存在。",
                status_code=404,
            )
        return merchant

    def get(self, request, public_id):
        merchant = self._get(public_id)
        aggregates = _pending_aggregate([merchant.pk])
        payload = _merchant_payload(merchant, pending=aggregates.get(merchant.pk))

        from audit.models import AuditLog

        credit_logs = AuditLog.objects.filter(
            target_type="merchant",
            target_id=str(merchant.public_id),
            action="MERCHANT_CREDIT_DEDUCTED",
        )[:10]
        payload["credit_records"] = [
            {
                "id": str(log.pk),
                "occurred_at": iso(log.created_at),
                "operator": log.actor.display_name if log.actor else "系统",
                "before": log.before_state.get("credit_score"),
                "after": log.after_state.get("credit_score"),
            }
            for log in credit_logs
        ]
        # 2026-12-01：解封冷却三字段（**只在详情返回**，列表不展示）。
        # 口径与自动封店任务共用 merchants.services.UNSUSPEND_COOLDOWN_HOURS（24h）。
        cooldown = unsuspend_cooldown(merchant)
        payload["unsuspended_at"] = iso(cooldown["unsuspended_at"])
        payload["cooldown_until"] = iso(cooldown["cooldown_until"])
        payload["in_cooldown"] = cooldown["in_cooldown"]
        return Response({"merchant": payload})

    def patch(self, request, public_id):
        merchant = self._get(public_id)
        payload = request.data or {}
        before = {
            "name": merchant.display_name,
            "avatar": merchant.avatar_url,
            "wallet_balance": money_str(merchant.wallet_balance),
            "credit_score": str(merchant.credit_score),
            "ban_after_days": merchant.ban_after_days,
        }
        merchant = update_merchant_profile(
            merchant,
            display_name=payload.get("name"),
            avatar_url=payload.get("avatar"),
            legal_name=payload.get("legal_name"),
        )

        wallet_entry = None
        if payload.get("wallet_balance") not in (None, ""):
            from merchant_ops.services import adjust_wallet

            target = parse_amount(payload["wallet_balance"], field="钱包余额")
            wallet_entry = adjust_wallet(
                merchant, target_balance=target, actor=request.staff_account
            )
            merchant.refresh_from_db()

        auto_suspended = False
        suspended_count = 0
        if payload.get("ban_after_days") not in (None, ""):
            days = parse_positive_int(payload["ban_after_days"], field="未发货封店天数")
            confirm_suspend = bool(payload.get("confirm_suspend"))
            # 迭代02：把天数改小且该店存在超过新天数的未处理订单时，
            # 必须带 confirm_suspend=true 二次确认（前端预检弹框）。
            shrank = merchant.ban_after_days is None or days < merchant.ban_after_days
            overdue_info = _overdue_pending_info(merchant, days)
            if shrank and overdue_info["overdue"] and not confirm_suspend:
                from accounts_staff.api_exceptions import StaffApiError

                error = StaffApiError(
                    business_code="BAN_CONFIRM_REQUIRED",
                    message="该店铺有超过设定天数未处理的订单，需要二次确认。",
                    status_code=409,
                )
                error.overdue_info = overdue_info
                raise error
            merchant.ban_after_days = days
            merchant.save(update_fields=["ban_after_days", "updated_at"])
            # 文档 04 M06-1：保存天数即同步触发一次自动封店判定（不等定时任务）。
            # 与 run_order_sweeps 共用 suspend_merchant_if_overdue，命中即当场封店；
            # 已封店/未命中返回 None（幂等，不重复计数）。
            suspended_merchant = suspend_merchant_if_overdue(merchant)
            if suspended_merchant is not None:
                merchant = suspended_merchant
                auto_suspended = True
                suspended_count = 1

        # 折扣设置（WP-42 文档管理端 §1 / 文档 04 M05）：成本价减免百分比。
        # 2026-11-29 v1.1 口径：必填且 0 < 值 ≤ 100，不再允许留空写回 NULL；
        # 校验函数与入驻审核共用 merchants.services.parse_discount_rate。
        discount_changed = False
        for field, label in (
            ("discount_rate", "折扣"),
            ("activity_discount_rate", "活动商品折扣"),
        ):
            if field not in payload:
                continue
            rate = parse_discount_rate(payload.get(field), label=label)
            setattr(merchant, field, rate)
            discount_changed = True
        repriced_offers = 0
        if discount_changed:
            merchant.save(update_fields=["discount_rate", "activity_discount_rate", "updated_at"])
            # 改折扣后，本店已上架商品的成本价要跟着重算（不能停在上架时的快照）。
            from merchant_ops.services import reprice_listed_offers

            repriced_offers = reprice_listed_offers(merchant=merchant)

        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_UPDATED",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state=before,
            after_state={
                "name": merchant.display_name,
                "avatar": merchant.avatar_url,
                "wallet_balance": money_str(merchant.wallet_balance),
                "credit_score": str(merchant.credit_score),
                "ban_after_days": merchant.ban_after_days,
                "discount_rate": str(merchant.discount_rate),
                "activity_discount_rate": str(merchant.activity_discount_rate),
            },
        )
        payload_out = _merchant_payload(merchant)
        payload_out["repriced_offers"] = repriced_offers
        # 文档 04 M06-1：保存封店天数后同步判定的结果（前端提示「已封店 X 家」）。
        payload_out["auto_suspended"] = auto_suspended
        payload_out["suspended_count"] = suspended_count
        if wallet_entry is not None:
            payload_out["wallet_entry"] = {
                "id": str(wallet_entry.public_id),
                "amount": money_str(wallet_entry.amount),
                "balance_after": money_str(wallet_entry.balance_after),
            }
        return Response({"merchant": payload_out})


class AdminMerchantActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.manage"]
    view_permissions = ["merchants.view"]

    def post(self, request, public_id):
        from accounts_staff.api_exceptions import StaffApiError

        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        before = {
            "status": merchant.onboarding_status,
            "credit_score": str(merchant.credit_score),
            "followers": merchant.followers,
            "exposure": merchant.exposure,
        }

        if action == "review":
            approved = bool(payload.get("approved"))
            merchant = review_admission(
                merchant,
                approved=approved,
                require_deposit=bool(payload.get("require_deposit")),
                deposit_required=parse_amount(payload["deposit_required"], field="应缴保证金")
                if payload.get("deposit_required")
                else None,
                ban_after_days=parse_positive_int(
                    payload.get("ban_after_days") or merchant.ban_after_days or 4,
                    field="未发货封店天数",
                ),
                # 文档 04 M05：审核通过必须同时补齐折扣（0 < 值 ≤ 100），
                # 原始值交给 review_admission 在「已审核锁定」判定之后统一校验。
                discount_rate=payload.get("discount_rate") if approved else None,
                activity_discount_rate=payload.get("activity_discount_rate") if approved else None,
            )
            audit_action = (
                "MERCHANT_ADMISSION_APPROVED" if approved else "MERCHANT_ADMISSION_REJECTED"
            )
        elif action in {"suspend", "unsuspend"}:
            merchant = set_merchant_suspension(
                merchant,
                suspended=action == "suspend",
                reason=(payload.get("reason") or "").strip(),
            )
            audit_action = "MERCHANT_SUSPENDED" if action == "suspend" else "MERCHANT_UNSUSPENDED"
        elif action == "deduct_credit":
            points = parse_amount(payload.get("points"), field="扣分数")
            merchant = deduct_credit(merchant, points=points)
            audit_action = "MERCHANT_CREDIT_DEDUCTED"
        elif action == "add_followers":
            count = parse_positive_int(payload.get("count"), field="新增关注")
            merchant = add_followers(merchant, count=count)
            audit_action = "MERCHANT_FOLLOWERS_ADDED"
        elif action == "add_exposure":
            count = parse_positive_int(payload.get("count"), field="新增曝光")
            merchant = add_exposure(merchant, count=count)
            audit_action = "MERCHANT_EXPOSURE_ADDED"
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED",
                message="不支持的操作。",
                status_code=400,
            )

        record_audit(
            request=request,
            actor=request.staff_account,
            action=audit_action,
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason=(payload.get("reason") or "").strip(),
            before_state=before,
            after_state={
                "status": merchant.onboarding_status,
                "credit_score": str(merchant.credit_score),
                "followers": merchant.followers,
                "exposure": merchant.exposure,
            },
        )
        return Response({"merchant": _merchant_payload(merchant)})


class AdminMerchantsExportView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["merchants.manage"]
    view_permissions = ["merchants.view"]

    def get(self, request):
        merchants = list(_filtered_queryset(request)[:2000])
        aggregates = _pending_aggregate([merchant.pk for merchant in merchants])
        rows = []
        for merchant in merchants:
            payload = _merchant_payload(merchant, pending=aggregates.get(merchant.pk))
            rows.append(
                [
                    payload["id"],
                    payload["name"],
                    payload["status"],
                    payload["pending_order_count"],
                    payload["pending_order_amount"],
                    payload["wallet_balance"],
                    payload["deposit_balance"],
                    payload["credit_score"],
                    payload["joined"],
                ]
            )
        return csv_response(
            "merchants.csv",
            [
                "店铺ID",
                "店铺名称",
                "状态",
                "待发货订单数",
                "待发货金额",
                "钱包余额",
                "保证金余额",
                "信誉分",
                "入驻时间",
            ],
            rows,
        )
