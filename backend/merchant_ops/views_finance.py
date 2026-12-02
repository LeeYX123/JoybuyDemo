"""A06 资金审核 / A07 保证金管理。"""

from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import (
    OpsAPIView,
    csv_response,
    iso,
    money_str,
    paginate,
    parse_amount,
    require,
)
from merchant_ops.finance_nodes import (
    ordered_nodes,
    parse_client_datetime,
    provision_entry_nodes,
    serialize_node,
    sync_bound_fields,
    withdrawal_status_nodes,
)
from merchant_ops.models import (
    MerchantDepositEntry,
    MerchantFinanceNode,
    MerchantWalletEntry,
    MerchantWithdrawal,
)
from merchant_ops.services import (
    adjust_deposit,
    pay_commission,  # noqa: F401  (返佣发放与资金审核共用钱包口径)
    recharge_deposit,
    recharge_wallet,
    return_withdrawal,
)
from merchants.models import Merchant

# 提现原因（打回/转账失败）长度口径：迭代04 M03「必填 1–100 字」。
WITHDRAWAL_REASON_MAX = 100


def _clean_withdrawal_reason(raw, *, label: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise StaffApiError(
            business_code="REASON_REQUIRED",
            message=f"请填写{label}。",
            status_code=400,
        )
    if len(text) > WITHDRAWAL_REASON_MAX:
        raise StaffApiError(
            business_code="REASON_TOO_LONG",
            message=f"{label}不能超过 {WITHDRAWAL_REASON_MAX} 个字。",
            status_code=400,
        )
    return text


def _withdrawal_reserve_entry(withdrawal: MerchantWithdrawal):
    """提现申请时占用余额的那条负向流水（状态节点的宿主行）。"""

    return (
        MerchantWalletEntry.objects.filter(
            withdrawal=withdrawal,
            kind=MerchantWalletEntry.Kind.WITHDRAWAL,
            amount__lt=0,
        )
        .order_by("pk")
        .first()
    )


def _provision_withdrawal_nodes(withdrawal: MerchantWithdrawal, *, operator=None) -> None:
    entry = _withdrawal_reserve_entry(withdrawal)
    if entry is not None:
        provision_entry_nodes(entry, operator=operator)


# S2-09（迭代05，拍板 4）：资金类通知**全部关闭**——提现审核通过 / 打回 / 转账成功 /
# 转账失败一律不发站内信（旧 04 M03 的「打回、失败必发通知」作废）。
# 因此这里不再有 ``_notify_withdrawal_merchant``：状态变化只落节点表与审计，
# 商家在【资金明细】里自行查看结果与原因，通知中心保持干净。


TRANSITIONS = {
    "PENDING": {"approve", "reject"},
    "APPROVED": {"start_transfer"},
    "TRANSFERRING": {"mark_paid", "mark_failed"},
}


def _withdrawal_review_fields(withdrawal: MerchantWithdrawal) -> dict:
    """A2-06：审核 / 转账两段状态（前端靠 review_status 区分「被拒」与「转账失败」）。

    - ``review_status``：PENDING 待审核 / PASSED 审核通过 / REJECTED 已打回；
    - ``transfer_status``：PENDING 未发起 / IN_PROGRESS 转账中 / PASSED 已到账 /
      FAILED 转账失败。**转账失败时 review_status 恒为 PASSED**（审核是过的）。
    """

    state = withdrawal.state
    if state == MerchantWithdrawal.State.REJECTED:
        review_status = "REJECTED"
        reviewed_at = withdrawal.updated_at
    elif withdrawal.approved_at is not None:
        review_status = "PASSED"
        reviewed_at = withdrawal.approved_at
    else:
        review_status = "PENDING"
        reviewed_at = None
    transfer_status = {
        MerchantWithdrawal.State.TRANSFERRING: "IN_PROGRESS",
        MerchantWithdrawal.State.PAID: "PASSED",
        MerchantWithdrawal.State.FAILED: "FAILED",
    }.get(state, "PENDING")
    return {
        "applied_at": iso(withdrawal.created_at),
        "reviewed_at": iso(reviewed_at),
        # ``paid_at`` 在下面 payload 里已有一份（同名），这里不重复。
        "review_status": review_status,
        "transfer_status": transfer_status,
        "review_reason": withdrawal.reason
        if state in {MerchantWithdrawal.State.REJECTED, MerchantWithdrawal.State.FAILED}
        else "",
    }


def _withdrawal_payload(withdrawal: MerchantWithdrawal) -> dict:
    return {
        "id": str(withdrawal.public_id),
        # A2-06：提现审核详情三节点（商家申请 / 审核通过或失败 / 转账成功已到账），
        # 缺失节点 time 为 null（前端显示「—」），打回的单不返回第 3 个节点。
        "nodes": withdrawal_status_nodes(withdrawal),
        # A2-06：新旧两套时间字段并存（applied_at/reviewed_at/paid_at + 下面既有的
        # created_at/approved_at/paid_at），前端按需取，语义见 ``_withdrawal_review_fields``。
        **_withdrawal_review_fields(withdrawal),
        "merchant": {
            "id": str(withdrawal.merchant.public_id),
            "name": withdrawal.merchant.display_name,
        },
        "method": withdrawal.method,
        "currency": withdrawal.currency,
        "amount": money_str(withdrawal.amount),
        "fee": money_str(withdrawal.fee),
        "net_amount": money_str(withdrawal.net_amount),
        "state": withdrawal.state,
        "bank": {
            "name": withdrawal.bank_name,
            "account": withdrawal.bank_account,
            "holder": withdrawal.bank_holder,
            "branch": withdrawal.bank_branch,
            "code": withdrawal.bank_code,
        }
        if withdrawal.method == MerchantWithdrawal.Method.BANK
        else None,
        "chain": {
            "coin": withdrawal.coin,
            "network": withdrawal.network,
            "address": withdrawal.chain_address,
        }
        if withdrawal.method == MerchantWithdrawal.Method.CHAIN
        else None,
        "reference": withdrawal.reference,
        "reason": withdrawal.reason,
        "returned": withdrawal.returned,
        "approved_at": iso(withdrawal.approved_at),
        "paid_at": iso(withdrawal.paid_at),
        "created_at": iso(withdrawal.created_at),
    }


# ---------------------------------------------------------------------------
# 资金流水【状态】（2026-12-03 用户口径）
#
# 每一行显示**来源业务对象自己的状态词**，禁止把流水自己的 COMPLETED/PENDING/
# FAILED 直接搬到界面（用户反例：提现完成后写成「已完成」，正确是「转账成功」）。
# 文案一律取业务模型自己的 `get_state_display()`，不另造一套枚举：
#   提现   → MerchantWithdrawal.get_state_display()
#   子单   → MerchantOrder.get_status_display()（订单回款 / 订单发货成本两类流水）
#   返佣   → ReferralCommission.get_state_display()
#   充值   → 充值没有独立单据（流水行本身就是充值单），取它自己的 get_state_display()
#   调整   → 没有上游单据 ⇒ 「—」
# 色调只负责配色（warn/info/ok/danger），不参与状态语义。
WITHDRAWAL_STATUS_TONES = {
    "PENDING": "warn",
    "APPROVED": "info",
    "TRANSFERRING": "info",
    "PAID": "ok",
    "REJECTED": "danger",
    "FAILED": "danger",
}
ORDER_STATUS_TONES = {
    "PENDING": "warn",
    "SHIPPED": "info",
    "COMPLETED": "ok",
}
REFERRAL_STATUS_TONES = {
    "PENDING_CALC": "warn",
    "PENDING_PAY": "warn",
    "PAID": "ok",
}
RECHARGE_STATUS_TONES = {
    "COMPLETED": "ok",
    "PENDING": "warn",
    "FAILED": "danger",
}
# 用户原话：「提现申请的，完成后，状态是【转账成功】，然后你给我记录成【已完成】」。
# 模型 choices 里 PAID 的文案是「已到账」，管理端提现审核页统一写「转账成功」，
# 这里按用户口径对齐，避免同一个状态两个页面两种说法。
WITHDRAWAL_STATUS_LABEL_OVERRIDES = {"PAID": "转账成功"}

LEDGER_STATUS_MISSING = ("", "—", "", "NONE")


def _has_posted_node(entry: MerchantWalletEntry) -> bool:
    """充值流水是否有「入账」节点（有预取用缓存，没有就查一次）。"""

    cached = getattr(entry, "_prefetched_objects_cache", {}).get("finance_nodes")
    if cached is not None:
        return any(node.node_code == "POSTED" for node in cached)
    return entry.finance_nodes.filter(node_code="POSTED").exists()


def _ledger_status(entry: MerchantWalletEntry) -> tuple[str, str, str, str]:
    """返回 (status_code, status_label, status_tone, status_source)。

    找不到上游单据时返回「—」+ source=NONE（不猜测）：ADJUSTMENT 这类本来
    就没有上游单据；历史流水也可能没写回关联（见 backfill_wallet_entry_links）。
    """

    kind = entry.kind
    if kind == MerchantWalletEntry.Kind.WITHDRAWAL:
        withdrawal = entry.withdrawal
        if withdrawal is None:
            return LEDGER_STATUS_MISSING
        label = WITHDRAWAL_STATUS_LABEL_OVERRIDES.get(
            withdrawal.state, withdrawal.get_state_display()
        )
        tone = WITHDRAWAL_STATUS_TONES.get(withdrawal.state, "")
        return (withdrawal.state, label, tone, "WITHDRAWAL")
    if kind in {
        MerchantWalletEntry.Kind.ORDER_SHIPPING,
        MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
    }:
        order = entry.order
        if order is None:
            return LEDGER_STATUS_MISSING
        return (
            order.status,
            order.get_status_display(),
            ORDER_STATUS_TONES.get(order.status, ""),
            "MERCHANT_ORDER",
        )
    if kind == MerchantWalletEntry.Kind.REFERRAL_COMMISSION:
        commission = next(iter(entry.referral_commissions.all()), None)
        if commission is None:
            return LEDGER_STATUS_MISSING
        return (
            commission.state,
            commission.get_state_display(),
            REFERRAL_STATUS_TONES.get(commission.state, ""),
            "REFERRAL_COMMISSION",
        )
    if kind == MerchantWalletEntry.Kind.RECHARGE:
        # 充值没有独立主档：这一行流水本身就是充值单（带 RC 单号），
        # 状态按它自己的状态节点取词（节点模板见 finance_nodes：申请 → 入账），
        # 不用 COMPLETED 的「已完成」兜底。
        has_posted = _has_posted_node(entry)
        if entry.state == MerchantWalletEntry.State.FAILED:
            label = entry.get_state_display()
        else:
            label = "已入账" if has_posted else "待入账"
        return (
            entry.state,
            label,
            RECHARGE_STATUS_TONES.get(entry.state, ""),
            "WALLET_ENTRY",
        )
    return LEDGER_STATUS_MISSING


def _ledger_payload(entry: MerchantWalletEntry) -> dict:
    status_code, status_label, status_tone, status_source = _ledger_status(entry)
    return {
        "id": str(entry.public_id),
        "merchant": {
            "id": str(entry.merchant.public_id),
            "name": entry.merchant.display_name,
        },
        "kind": entry.kind,
        "state": entry.state,
        "currency": entry.currency,
        "amount": money_str(entry.amount),
        "balance_before": money_str(entry.balance_before),
        "balance_after": money_str(entry.balance_after),
        "order_id": str(entry.order.public_id) if entry.order_id else None,
        # X2-01：``MerchantWalletEntry.order`` 指向的就是**商家子单**（MerchantOrder），
        # 对外展示用子单号；字段名与商家端 ``_ledger_payload`` 保持一致。
        "merchant_order_no": str(entry.order.public_id) if entry.order_id else None,
        "merchant_order_id": str(entry.order.public_id) if entry.order_id else None,
        # S08：充值单号（RC…）；非充值流水为空串。
        "serial": entry.serial or "",
        "note": entry.note,
        # 2026-12-03：列表/详情展示的【状态】= 上游业务对象自己的状态词。
        # status_source 说明取的是谁（WITHDRAWAL / MERCHANT_ORDER /
        # REFERRAL_COMMISSION / WALLET_ENTRY / NONE），NONE 时 label 为「—」。
        "status": status_code,
        "status_label": status_label,
        "status_tone": status_tone,
        "status_source": status_source,
        "occurred_at": iso(entry.occurred_at),
    }


class AdminFinanceSummaryView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        pending = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.PENDING
        ).aggregate(count=Sum("amount", default=0))
        pending_count = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.PENDING
        ).count()
        recharge_total = MerchantWalletEntry.objects.filter(
            kind=MerchantWalletEntry.Kind.RECHARGE,
            state=MerchantWalletEntry.State.COMPLETED,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        withdrawn_total = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.PAID
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
        return Response(
            {
                "summary": {
                    "pending_withdrawal_count": pending_count,
                    "pending_withdrawal_amount": money_str(pending["count"]),
                    "recharge_total": money_str(recharge_total),
                    "withdrawal_paid_total": money_str(withdrawn_total),
                }
            }
        )


class AdminWithdrawalCountsView(OpsAPIView):
    """侧边导航【资金审核】徽标的轻量计数（2026-11-28）。

    只做两条 COUNT（PENDING 待审核 / TRANSFERRING 转账中），不取明细、不做聚合，
    供前端 30–60s 低频轮询，避免为个位数徽标去拉整页列表。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        pending = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.PENDING
        ).count()
        transferring = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.TRANSFERRING
        ).count()
        return Response({"pending": pending, "transferring": transferring})


class AdminWithdrawalsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        queryset = MerchantWithdrawal.objects.select_related("merchant")
        # A2-05：默认【全部状态】（不是「待审核」）；只在前端显式传具体状态时过滤，
        # 传 ALL / 空值 / 非法值一律回到全部。待审核待办数走 /withdrawals/counts。
        state = (request.query_params.get("state") or "").strip().upper()
        if state and state != "ALL" and state in MerchantWithdrawal.State.values:
            queryset = queryset.filter(state=state)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：商家编号 JYM 整号/部分号也能搜。
            queryset = queryset.filter(
                Q(merchant__display_name__icontains=query)
                | Q(merchant__public_id__icontains=query)
                | Q(bank_holder__icontains=query)
                | Q(bank_account__icontains=query)
            )
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        # 列表页同时返回待审核待办数：默认全量后，前端仍能显示待办徽标（A2-05）。
        pending = MerchantWithdrawal.objects.filter(
            state=MerchantWithdrawal.State.PENDING
        ).count()
        return Response(
            {
                "items": [_withdrawal_payload(row) for row in rows],
                "state": state or "ALL",
                "counts": {"pending": pending},
                **meta,
            }
        )


class AdminWithdrawalActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def post(self, request, public_id):
        withdrawal = (
            MerchantWithdrawal.objects.select_related("merchant")
            .filter(public_id=public_id)
            .first()
        )
        if withdrawal is None:
            raise StaffApiError(
                business_code="WITHDRAWAL_NOT_FOUND", message="提现申请不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        allowed = TRANSITIONS.get(withdrawal.state, set())
        if action not in allowed:
            raise StaffApiError(
                business_code="WITHDRAWAL_STATE_INVALID",
                message="当前提现状态不支持该操作。",
                status_code=409,
            )

        before = {"state": withdrawal.state, "fee": str(withdrawal.fee)}
        now = timezone.now()

        if action == "approve":
            fee = parse_amount(payload.get("fee") or 0, field="手续费")
            if fee < 0:
                raise StaffApiError(
                    business_code="FEE_INVALID", message="手续费不能为负。", status_code=400
                )
            if fee >= withdrawal.amount:
                raise StaffApiError(
                    business_code="FEE_TOO_LARGE",
                    message="手续费必须小于申请金额。",
                    status_code=400,
                )
            # 迭代02：审核通过后状态直接是【转账中】，手续费此时填写并展示。
            withdrawal.state = MerchantWithdrawal.State.TRANSFERRING
            withdrawal.fee = fee
            withdrawal.net_amount = withdrawal.amount - fee
            withdrawal.approved_at = now
            withdrawal.reviewed_by = request.staff_account
            withdrawal.save(
                update_fields=[
                    "state",
                    "fee",
                    "net_amount",
                    "approved_at",
                    "reviewed_by",
                    "updated_at",
                ]
            )
        elif action == "reject":
            # 迭代04 M03：打回必须填写原因（1–100 字），否则直接 REJECTED 并退回余额。
            withdraw_reason = _clean_withdrawal_reason(payload.get("reason"), label="打回原因")
            withdrawal.state = MerchantWithdrawal.State.REJECTED
            withdrawal.reason = withdraw_reason
            withdrawal.reviewed_by = request.staff_account
            withdrawal.save(update_fields=["state", "reason", "reviewed_by", "updated_at"])
            return_withdrawal(withdrawal, actor=request.staff_account, reason=withdrawal.reason)
        elif action == "start_transfer":
            # 兼容旧调用：出款凭证改为选填（迭代02 去掉银行凭证/链上编号必填）。
            withdrawal.state = MerchantWithdrawal.State.TRANSFERRING
            withdrawal.reference = str(payload.get("reference") or "").strip()
            withdrawal.save(update_fields=["state", "reference", "updated_at"])
        elif action == "mark_paid":
            withdrawal.state = MerchantWithdrawal.State.PAID
            withdrawal.paid_at = now
            if payload.get("reference"):
                withdrawal.reference = payload["reference"].strip()
            withdrawal.save(update_fields=["state", "paid_at", "reference", "updated_at"])
        elif action == "mark_failed":
            withdrawal.state = MerchantWithdrawal.State.FAILED
            # 迭代04 M03：转账失败必填原因（1–100 字），商家端资金明细状态格要能看全。
            failure_reason = _clean_withdrawal_reason(payload.get("reason"), label="转账失败原因")
            withdrawal.reason = failure_reason
            withdrawal.save(update_fields=["state", "reason", "updated_at"])
            return_withdrawal(withdrawal, actor=request.staff_account, reason=withdrawal.reason)

        withdrawal.refresh_from_db()
        # 状态时间节点：审核/转账/到账/打回/失败事件即时入节点表（M09）。
        _provision_withdrawal_nodes(withdrawal, operator=request.staff_account)
        # S2-09：不再写资金类站内信（打回/转账失败的**原因**只在提现单 reason、
        # 节点 note 与商家端资金明细里体现）。
        record_audit(
            request=request,
            actor=request.staff_account,
            action=f"WITHDRAWAL_{action.upper()}",
            target_type="merchant_withdrawal",
            target_id=str(withdrawal.public_id),
            reason=(payload.get("reason") or "").strip(),
            before_state=before,
            after_state={"state": withdrawal.state, "fee": str(withdrawal.fee)},
            tenant_type="merchant",
            tenant_id=str(withdrawal.merchant.public_id),
        )
        return Response({"withdrawal": _withdrawal_payload(withdrawal)})


class AdminWalletRechargeView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def post(self, request):
        payload = request.data or {}
        merchant = _resolve_merchant(require(payload, "merchant_id", label="商家"))
        amount = parse_amount(require(payload, "amount", label="充值金额"), field="充值金额")
        entry = recharge_wallet(
            merchant,
            amount=amount,
            actor=request.staff_account,
            note=(payload.get("note") or "").strip() or "平台充值",
        )
        # M09：充值流水落地即生成「申请 / 入账」两个节点，时间可后续编辑。
        provision_entry_nodes(entry, operator=request.staff_account)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="WALLET_RECHARGED",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state={"wallet_balance": money_str(entry.balance_before)},
            after_state={"wallet_balance": money_str(entry.balance_after)},
            tenant_type="merchant",
            tenant_id=str(merchant.public_id),
        )
        return Response({"entry": _ledger_payload(entry)}, status=201)


class AdminWalletLedgerView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        queryset = MerchantWalletEntry.objects.select_related(
            "merchant", "order", "withdrawal"
        ).prefetch_related("referral_commissions", "finance_nodes")
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind and kind != "ALL":
            queryset = queryset.filter(kind=kind)
        # 迭代04 M08：商家搜索框支持「商家 ID / 商家名称」模糊匹配，与类型筛选取交集。
        # 关系字段是单条外键（非多对多），直接 LIKE 过滤不会放大行数，无需 distinct。
        merchant_query = (
            request.query_params.get("merchant") or request.query_params.get("merchant_q") or ""
        ).strip()
        if merchant_query:
            queryset = queryset.filter(
                Q(merchant__public_id__icontains=merchant_query)
                | Q(merchant__display_name__icontains=merchant_query)
                | Q(merchant__slug__icontains=merchant_query)
            )
        # S08：按充值单号搜（管理端「资金流水」搜索框直接粘单号即可命中）。
        serial_query = (request.query_params.get("q") or "").strip()
        if serial_query:
            queryset = queryset.filter(
                Q(serial__icontains=serial_query)
                | Q(note__icontains=serial_query)
                | Q(order__public_id__icontains=serial_query)
            )
        rows, meta = paginate(queryset.order_by("-occurred_at", "-pk"), request)
        return Response({"items": [_ledger_payload(row) for row in rows], **meta})


class AdminWalletLedgerNodesView(OpsAPIView):
    """资金流水详情抽屉：状态时间节点（迭代04 M09）。

    读取时对历史流水做一次幂等补齐（数据迁移已回填，这里兜底新代码路径）。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request, public_id):
        # 注意：这里**不能** prefetch finance_nodes —— 下面 provision_entry_nodes
        # 会补建节点，预取缓存不会刷新，/nodes 会返回空列表。
        entry = (
            MerchantWalletEntry.objects.select_related("merchant", "withdrawal", "order")
            .prefetch_related("referral_commissions")
            .filter(public_id=public_id)
            .first()
        )
        if entry is None:
            raise StaffApiError(
                business_code="LEDGER_ENTRY_NOT_FOUND",
                message="资金流水不存在。",
                status_code=404,
            )
        nodes = provision_entry_nodes(entry)
        return Response(
            {
                "entry": _ledger_payload(entry),
                "nodes": [serialize_node(node) for node in nodes],
            }
        )


class AdminWalletLedgerNodeUpdateView(OpsAPIView):
    """修改单个状态节点时间：写审计 + 禁止时序倒挂 + 同步业务时间字段。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def patch(self, request, public_id, node_code):
        entry = (
            MerchantWalletEntry.objects.select_related("merchant", "withdrawal")
            .filter(public_id=public_id)
            .first()
        )
        if entry is None:
            raise StaffApiError(
                business_code="LEDGER_ENTRY_NOT_FOUND",
                message="资金流水不存在。",
                status_code=404,
            )
        provision_entry_nodes(entry)
        node = entry.finance_nodes.filter(node_code=str(node_code).strip().upper()).first()
        if node is None:
            raise StaffApiError(
                business_code="FINANCE_NODE_NOT_FOUND",
                message="该资金流水没有这个时间节点。",
                status_code=404,
            )

        payload = request.data or {}
        new_time = parse_client_datetime(payload.get("occurred_at"), field="节点时间")
        if new_time is None:
            raise StaffApiError(
                business_code="DATETIME_REQUIRED",
                message="节点时间不能为空。",
                status_code=400,
            )

        # 时序倒挂拦截：与排序后的前后节点比较（比不了就说明节点顺序本身异常）。
        siblings = ordered_nodes(entry)
        codes = [item.node_code for item in siblings]
        index = codes.index(node.node_code)
        previous = siblings[index - 1] if index > 0 else None
        following = siblings[index + 1] if index + 1 < len(siblings) else None
        if previous is not None and new_time < previous.occurred_at:
            raise StaffApiError(
                business_code="NODE_OUT_OF_ORDER",
                message="时间不能早于上一节点",
                status_code=400,
            )
        if following is not None and new_time > following.occurred_at:
            raise StaffApiError(
                business_code="NODE_OUT_OF_ORDER",
                message="时间不能晚于下一节点",
                status_code=400,
            )

        old_time = node.occurred_at
        before_state = {
            "field": node.node_code,
            "label": node.label,
            "occurred_at": iso(old_time),
            "entry_occurred_at": iso(entry.occurred_at),
        }
        node.occurred_at = new_time
        node.operator = request.staff_account
        node.source = MerchantFinanceNode.Source.EDITED
        node.save(update_fields=["occurred_at", "operator", "source", "updated_at"])
        field_changes = sync_bound_fields(entry, node, new_time, old_time=old_time)

        record_audit(
            request=request,
            actor=request.staff_account,
            action="FINANCE_NODE_TIME_UPDATED",
            target_type="merchant_wallet_entry",
            target_id=str(entry.public_id),
            reason="",
            before_state=before_state,
            after_state={
                "field": node.node_code,
                "label": node.label,
                "occurred_at": iso(new_time),
                "entry_occurred_at": iso(entry.occurred_at),
                "synced_fields": field_changes,
            },
            tenant_type="merchant",
            tenant_id=str(entry.merchant.public_id),
        )
        entry.refresh_from_db()
        return Response(
            {
                "node": serialize_node(node),
                "nodes": [serialize_node(item) for item in ordered_nodes(entry)],
                "entry": _ledger_payload(entry),
            }
        )


class AdminWalletLedgerExportView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        queryset = (
            MerchantWalletEntry.objects.select_related(
                "merchant", "order", "withdrawal"
            )
            .prefetch_related("referral_commissions", "finance_nodes")
            .order_by("-occurred_at", "-pk")[:2000]
        )
        rows = [
            [
                payload["id"],
                payload["merchant"]["name"],
                payload["kind"],
                payload["amount"],
                payload["balance_before"],
                payload["balance_after"],
                # 2026-12-03：与页面口径一致——导出也用上游业务状态，不再导出内部备注。
                payload["status_label"],
                payload["occurred_at"],
            ]
            for payload in (_ledger_payload(entry) for entry in queryset)
        ]
        return csv_response(
            "wallet-ledger.csv",
            ["业务单号", "商家", "类型", "金额", "变动前", "变动后", "状态", "发生时间"],
            rows,
        )


class AdminMerchantPickerView(OpsAPIView):
    """充值/保证金表单的搜索选择框数据源。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["finance.manage"]
    view_permissions = ["finance.view"]

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()
        queryset = Merchant.objects.exclude(onboarding_status=Merchant.OnboardingStatus.DRAFT)
        if query:
            # 2026-11-28 可搜索下拉框：店铺编号 JYM 整号/部分号都能搜。
            queryset = queryset.filter(
                Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(public_id__icontains=query)
            )
        rows = queryset.order_by("-created_at")[:20]
        return Response(
            {
                "items": [
                    {
                        "id": str(merchant.public_id),
                        "name": merchant.display_name,
                        "status": merchant.onboarding_status,
                        "wallet_balance": money_str(merchant.wallet_balance),
                        "deposit_enabled": merchant.deposit_enabled,
                        "deposit_balance": money_str(merchant.deposit_balance),
                    }
                    for merchant in rows
                ]
            }
        )


# --------------------------------------------------------------------------
# A07 保证金
# --------------------------------------------------------------------------


def _deposit_payload(merchant: Merchant) -> dict:
    required = merchant.deposit_required or Decimal("0")
    pending = max(Decimal("0"), required - merchant.deposit_balance)
    return {
        "id": str(merchant.public_id),
        "name": merchant.display_name,
        "status": merchant.onboarding_status,
        "deposit_enabled": merchant.deposit_enabled,
        "required_amount": money_str(required) if merchant.deposit_enabled else None,
        "balance": money_str(merchant.deposit_balance),
        "pending_amount": money_str(pending) if merchant.deposit_enabled else None,
        "initial_paid": merchant.deposit_initial_paid,
    }


class AdminDepositsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["deposits.manage"]
    view_permissions = ["deposits.view"]

    def get(self, request):
        queryset = Merchant.objects.filter(deposit_enabled=True)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：占位提示「店铺 ID」此前实际不生效，补上编号搜索。
            queryset = queryset.filter(
                Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(public_id__icontains=query)
            )
        rows, meta = paginate(queryset.order_by("-created_at"), request)
        return Response({"items": [_deposit_payload(row) for row in rows], **meta})


class AdminDepositActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["deposits.manage"]
    view_permissions = ["deposits.view"]

    def post(self, request, public_id):
        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        before = {"deposit_balance": money_str(merchant.deposit_balance)}

        if action == "recharge":
            amount = parse_amount(require(payload, "amount", label="充值金额"), field="充值金额")
            entry = recharge_deposit(merchant, amount=amount, actor=request.staff_account)
        elif action == "adjust":
            target = parse_amount(
                require(payload, "balance", label="调整后保证金余额"), field="保证金余额"
            )
            entry = adjust_deposit(merchant, target_balance=target, actor=request.staff_account)
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )

        merchant.refresh_from_db()
        record_audit(
            request=request,
            actor=request.staff_account,
            action=f"DEPOSIT_{action.upper()}",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state=before,
            after_state={"deposit_balance": money_str(merchant.deposit_balance)},
            tenant_type="merchant",
            tenant_id=str(merchant.public_id),
        )
        return Response(
            {
                "deposit": _deposit_payload(merchant),
                "entry": {
                    "id": str(entry.public_id),
                    "kind": entry.kind,
                    "amount": money_str(entry.amount),
                    "balance_after": money_str(entry.balance_after),
                },
            }
        )


class AdminDepositEntriesView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["deposits.manage"]
    view_permissions = ["deposits.view"]

    def get(self, request, public_id):
        merchant = Merchant.objects.filter(public_id=public_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        rows, meta = paginate(
            MerchantDepositEntry.objects.filter(merchant=merchant).order_by("-occurred_at", "-pk"),
            request,
        )
        return Response(
            {
                "items": [
                    {
                        "id": str(entry.public_id),
                        "kind": entry.kind,
                        "amount": money_str(entry.amount),
                        "balance_before": money_str(entry.balance_before),
                        "balance_after": money_str(entry.balance_after),
                        "related_id": entry.related_id,
                        "note": entry.note,
                        "occurred_at": iso(entry.occurred_at),
                    }
                    for entry in rows
                ],
                **meta,
            }
        )


def _resolve_merchant(value) -> Merchant:
    merchant = Merchant.objects.filter(public_id=value).first() if value else None
    if merchant is None:
        raise StaffApiError(
            business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
        )
    return merchant
