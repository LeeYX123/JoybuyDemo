"""商家端 M05 钱包管理 / M06 保证金管理。

钱包沿用 ``merchant_wallet_entry`` 统一资金明细（充值、提现、订单成本扣款、
订单回款、推荐返佣、余额调整都在同一张表）。

记账口径（05 S2-01 拍板 5 起，两段式）：发货即扣成本（``ORDER_SHIPPING``，−成本），
订单完成按零售价回款（``ORDER_SETTLEMENT``，+零售价），净额 = 订单收益。

本文件的两个展示层规则：
- 05 S2-05：同一提现单的「申请 −金额」与「退回 +金额」两条流水**只在这里合并成一行**
  （库里仍是两条，审计/对账依赖它们），分页按合并后的行计数；
- 05 S2-06：店铺总收益只算【已完成】订单（零售合计 − 成本合计），在途不计；
  余额 ≠ 累计收益，页面不得做「余额即累计收益」的暗示。

提现不能自己加余额（充值必须联系客服），商家只能提现、改密码、看明细。
"""

from decimal import Decimal

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from audit.services import record_audit
from merchant_ops.api_utils import csv_response, iso, money_str, paginate
from merchant_ops.merchant_context import MerchantAPIView
from merchant_ops.models import (
    MerchantDepositEntry,
    MerchantWalletEntry,
    MerchantWithdrawal,
)
from merchant_ops.services import MerchantOpsError, request_withdrawal, set_wallet_password
from orders.models import MerchantOrder

LEDGER_KINDS = (
    MerchantWalletEntry.Kind.RECHARGE,
    MerchantWalletEntry.Kind.WITHDRAWAL,
    MerchantWalletEntry.Kind.ORDER_SHIPPING,
    MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
    MerchantWalletEntry.Kind.REFERRAL_COMMISSION,
    MerchantWalletEntry.Kind.ADJUSTMENT,
)

# 2026-12-03 第二轮需求（用户口径）：**只有商家端钱包**不展示「订单发货 / 订单回款」，
# 管理端资金流水（``views_finance.py`` 等）照常展示，不做任何过滤。
# 四个收益指标（settlement_today / profit_today / 店铺总收益 / balance）都不是从
# 列表行聚合的，隐藏这两类行不影响它们（见 ``MerchantWalletView.get``）。
MERCHANT_HIDDEN_LEDGER_KINDS = (
    MerchantWalletEntry.Kind.ORDER_SHIPPING,
    MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
)


def _order_snapshot(entry: MerchantWalletEntry) -> dict | None:
    """订单类流水带上商品财务快照，商家能对上「这笔钱怎么算出来的」。"""

    if not entry.order_id:
        return None
    order = entry.order
    item = order.items.first()
    return {
        "order_id": str(order.public_id),
        "title": item.title if item else "",
        "quantity": item.quantity if item else 0,
        "unit_cost": money_str(item.unit_cost) if item and item.unit_cost is not None else None,
        "unit_price": money_str(item.unit_price) if item else None,
        "cost_total": money_str(order.cost_total),
        "items_total": money_str(order.items_total),
        "profit": money_str(order.items_total - order.cost_total),
        # 迭代02：订单完成前显示【预估盈利】，完成后为实际盈利。
        "profit_label": (
            "预估盈利" if entry.kind == MerchantWalletEntry.Kind.ORDER_SHIPPING else "盈利"
        ),
    }


def _withdrawal_serial(withdrawal: MerchantWithdrawal) -> str:
    """可读提现申请单号：``WD + 申请日期 + 6 位序号``。

    资金明细的合并行、提现申请记录、导出必须显示同一个号，所以只保留这一处口径。
    """

    return f"WD{withdrawal.created_at:%Y%m%d}{withdrawal.pk:06d}"


def _ledger_reason(entry: MerchantWalletEntry) -> str:
    """资金流水行的「原因 / 失败说明」：只有提现行有值，其它类型固定空串。

    来源是提现单的 ``MerchantWithdrawal.reason``（审核打回原因 / 转账失败原因），
    与管理端提现详情的 ``review_reason`` 同源（失败态下二者同值）。

    **绝不能回落 ``note``**：note 是内部备注（如「提现申请 8D772880 占用余额」），
    之前被当「原因」渲染给商家，正是本轮缺陷（商家看到的是流水备注而不是打回原因）。
    """

    if entry.kind != MerchantWalletEntry.Kind.WITHDRAWAL or not entry.withdrawal_id:
        return ""
    return str(entry.withdrawal.reason or "").strip()


def _ledger_payload(entry: MerchantWalletEntry) -> dict:
    # X2-01：三端只展示**子订单号**（= MerchantOrder.public_id），父单号仍保留在
    # order_id 里供后台追溯；资金流水一行的 order 外键本来就指向商家子单。
    child_order_no = str(entry.order.public_id) if entry.order_id else None
    return {
        "id": str(entry.public_id),
        "kind": entry.kind,
        "kind_label": entry.get_kind_display(),
        "state": entry.state,
        # 展示层状态别名（前端统一读 status）；非提现行也给 state_label，
        # 让「状态」列在提现行/普通行上用同一套回退链（状态中文 → 原始枚举）。
        "status": entry.state,
        "state_label": entry.get_state_display(),
        "currency": entry.currency,
        "amount": money_str(entry.amount),
        "balance_before": money_str(entry.balance_before),
        "balance_after": money_str(entry.balance_after),
        "order_id": str(entry.order.public_id) if entry.order_id else None,
        "merchant_order_no": child_order_no,
        "merchant_order_id": child_order_no,
        "withdrawal_no": None,
        "withdrawal_id": str(entry.withdrawal.public_id) if entry.withdrawal_id else None,
        # S08：充值单号（RC…），与管理端资金流水同一个号；其它类型为空串。
        "serial": entry.serial or "",
        "note": entry.note,
        # 提现行的打回/失败原因（非提现行空串）；不要拿 note 顶替。
        "reason": _ledger_reason(entry),
        "occurred_at": iso(entry.occurred_at),
        "order_snapshot": _order_snapshot(entry),
        # 05 S2-05：非合并行也要有这几个键，前端不必做缺键判断。
        "merged": False,
        "amount_note": "",
        "details": [],
    }


def _ledger_detail(entry: MerchantWalletEntry, *, label: str) -> dict:
    return {
        "id": str(entry.public_id),
        "type": label,
        "kind": entry.kind,
        "amount": money_str(entry.amount),
        "occurred_at": iso(entry.occurred_at),
        "note": entry.note,
    }


def _merged_row_payload(entries: list) -> dict:
    """把同一提现单的 −/+ 两条流水合成一行（05 S2-05 拍板 2）。

    展示规则：时间取**申请时间**、交易类型「提现申请」、单号 = 提现单号、
    金额变动 = 两条净额（正常为 0.00，并标注「原 −100.00 已退回」）、
    状态取提现单状态（已打回 / 转账失败 / 已到账…）；
    ``details`` 给出两条子明细（原始 −金额、退回 +金额），前端可展开。
    库里的两条流水一行都不动。
    """

    ordered = sorted(entries, key=lambda item: (item.occurred_at, item.pk))
    apply_entry = next((item for item in ordered if item.amount < 0), None)
    return_entry = next((item for item in ordered if item.amount > 0), None)
    base = apply_entry or ordered[0]
    withdrawal = next((item.withdrawal for item in ordered if item.withdrawal_id), None)
    merged = len(ordered) > 1
    net = sum((item.amount for item in ordered), Decimal("0"))
    details = [
        _ledger_detail(
            item,
            label="提现申请" if item.amount < 0 else "提现退回",
        )
        for item in ordered
    ]
    amount_note = ""
    if apply_entry is not None and return_entry is not None:
        amount_note = f"原 −{money_str(abs(apply_entry.amount))} 已退回"
    state = withdrawal.state if withdrawal is not None else base.state
    withdrawal_no = _withdrawal_serial(withdrawal) if withdrawal is not None else ""
    return {
        "id": str(base.public_id),
        "kind": MerchantWalletEntry.Kind.WITHDRAWAL,
        "kind_label": "提现申请",
        "state": state,
        # 展示层状态别名：前端读 status 映射「已打回/转账失败/转账成功」。
        "status": state,
        "state_label": withdrawal.get_state_display() if withdrawal is not None else "",
        "entry_state": base.state,
        "currency": base.currency,
        # 未退回的提现（审核中/转账中/已到账）仍是一行、金额为负；
        # 打回/转账失败合并后净额 0.00，并附「原 −X 已退回」。
        "amount": money_str(net),
        "amount_note": amount_note,
        "balance_before": money_str(base.balance_before),
        "balance_after": money_str(base.balance_after),
        "order_id": None,
        # 提现行不挂订单子单号（一单可多次提现，互不对应）。
        "merchant_order_no": None,
        "merchant_order_id": None,
        "withdrawal_no": withdrawal_no,
        "withdrawal_id": str(withdrawal.public_id) if withdrawal is not None else None,
        "serial": withdrawal_no,
        "note": base.note,
        # 合并行同样是提现行：带上该提现单的打回/失败原因，前端展开明细时退回行也要用
        # （来源 = MerchantWithdrawal.reason，绝不回落 note）。
        "reason": str(withdrawal.reason or "").strip() if withdrawal is not None else "",
        "occurred_at": iso(base.occurred_at),
        "order_snapshot": None,
        "merged": merged,
        "details": details,
    }


def _ledger_rows(queryset) -> list:
    """资金明细展示行：同一提现单的 −/+ 合并成一行，其余原样一行。

    返回的行已按「行时间」倒序（合并行用申请时间），因此分页只需按行切片，
    同一单号不会被拆到两页。
    """

    entries = list(queryset.select_related("order", "withdrawal"))
    buckets: dict = {}
    order_keys = []
    for entry in entries:  # queryset 已按 -occurred_at, -pk 排序
        key = entry.withdrawal_id
        if entry.kind == MerchantWalletEntry.Kind.WITHDRAWAL and key:
            bucket = buckets.get(key)
            if bucket is None:
                bucket = []
                buckets[key] = bucket
                order_keys.append(("withdrawal", key, bucket))
            bucket.append(entry)
        else:
            order_keys.append(("entry", entry.pk, entry))

    rows = []
    for kind, key, value in order_keys:
        if kind == "withdrawal":
            payload = _merged_row_payload(value)
            # 合并行按**申请时间**排（退回流水可能更晚，但那一行代表整笔提现）。
            sort_time = min(item.occurred_at for item in value)
            tie = min(item.pk for item in value)
        else:
            payload = _ledger_payload(value)
            sort_time = value.occurred_at
            tie = value.pk
        rows.append((sort_time, tie, payload))

    rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [payload for _time, _tie, payload in rows]


def _paginate_rows(rows: list, request, *, default_size=20, max_size=100) -> tuple[list, dict]:
    """按**展示行**分页（05 S2-05：分页必须按合并后的行计数）。

    与 ``merchant_ops.api_utils.paginate`` 的 meta 结构保持一致，只是数据源
    由 queryset 换成已合并的列表。
    """

    try:
        page = max(1, int(request.query_params.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        size = int(request.query_params.get("page_size", default_size))
    except (TypeError, ValueError):
        size = default_size
    size = max(1, min(size, max_size))

    total = len(rows)
    start = (page - 1) * size
    return rows[start : start + size], {
        "page": page,
        "page_size": size,
        "total": total,
        "has_next": start + size < total,
    }


def _withdrawal_payload(withdrawal: MerchantWithdrawal) -> dict:
    return {
        "id": str(withdrawal.public_id),
        # 可读申请单号（设计稿「申请单号 / 时间」列展示 WD+日期+序号，避免 36 位 UUID 撑破表格）。
        "serial": _withdrawal_serial(withdrawal),
        "method": withdrawal.method,
        "currency": withdrawal.currency,
        "amount": money_str(withdrawal.amount),
        "fee": money_str(withdrawal.fee),
        "net_amount": money_str(withdrawal.net_amount or (withdrawal.amount - withdrawal.fee)),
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
        "history": _withdrawal_history(withdrawal),
    }


def _withdrawal_history(withdrawal: MerchantWithdrawal) -> list:
    """处理过程：提交 → 审核 → 转账 → 到账，只列已发生的动作。"""

    events = [{"action": "提交申请", "at": iso(withdrawal.created_at), "note": ""}]
    if withdrawal.approved_at:
        events.append({"action": "审核通过", "at": iso(withdrawal.approved_at), "note": ""})
    if withdrawal.state == MerchantWithdrawal.State.TRANSFERRING:
        events.append(
            {"action": "转账中", "at": iso(withdrawal.updated_at), "note": withdrawal.reference}
        )
    if withdrawal.state == MerchantWithdrawal.State.PAID:
        events.append(
            {
                "action": "已到账",
                "at": iso(withdrawal.paid_at or withdrawal.updated_at),
                "note": withdrawal.reference,
            }
        )
    if withdrawal.state in (MerchantWithdrawal.State.REJECTED, MerchantWithdrawal.State.FAILED):
        events.append(
            {
                "action": "已打回"
                if withdrawal.state == MerchantWithdrawal.State.REJECTED
                else "转账失败",
                "at": iso(withdrawal.updated_at),
                "note": withdrawal.reason,
            }
        )
    return events


def _ledger_queryset(request, *, exclude_kinds=MERCHANT_HIDDEN_LEDGER_KINDS):
    queryset = MerchantWalletEntry.objects.select_related("order", "withdrawal").filter(
        merchant=request.merchant
    )
    # 商家端默认隐藏「订单发货 / 订单回款」（仅展示层；库里两条流水照常记账、管理端照常展示）。
    # 显式传这两个 kind 时结果为空——白名单仍保留，但不再放回被隐藏的类型。
    if exclude_kinds:
        queryset = queryset.exclude(kind__in=exclude_kinds)
    kind = (request.query_params.get("kind") or "").strip().upper()
    if kind and kind != "ALL" and kind in LEDGER_KINDS:
        queryset = queryset.filter(kind=kind)
    # S08：按充值单号 / 订单号搜资金明细。
    search_query = (request.query_params.get("q") or "").strip()
    if search_query:
        queryset = queryset.filter(
            Q(serial__icontains=search_query) | Q(order__public_id__icontains=search_query)
        )
    start = (request.query_params.get("start") or "").strip()
    end = (request.query_params.get("end") or "").strip()
    if start:
        queryset = queryset.filter(occurred_at__date__gte=start[:10])
    if end:
        queryset = queryset.filter(occurred_at__date__lte=end[:10])
    return queryset.order_by("-occurred_at", "-pk")


class MerchantWalletView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def get(self, request):
        merchant = request.merchant
        ledger = _ledger_queryset(request)
        # 05 S2-05：明细行（提现 −/+ 合并）按合并后的行分页。
        rows, meta = _paginate_rows(_ledger_rows(ledger), request)
        withdrawals = MerchantWithdrawal.objects.filter(merchant=merchant).order_by("-created_at")[
            :5
        ]
        # 收入/支出合计跟随**可见明细**，因此同样不含被隐藏的订单发货/回款两类。
        totals = ledger.aggregate(
            income=Sum("amount", filter=Q(amount__gt=0)),
            expense=Sum("amount", filter=Q(amount__lt=0)),
        )
        # 设计稿钱包指标卡（05 S2-06 口径，修正 04 S07「已发货也算」）：
        #   今日回款   = 当日完成订单的回款合计（当日 ORDER_SETTLEMENT 合计）
        #   今日新增收益 = 今日回款 − 当日完成订单的成本合计
        #   店铺总收益 = **只算【已完成】订单**的（零售合计 − 成本合计），在途不计
        # 注意：两段式下发货已扣成本但收益不进总收益，因此钱包余额 ≠ 累计收益。
        today = timezone.localdate()
        today_settlements = list(
            MerchantWalletEntry.objects.filter(
                merchant=merchant,
                kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
                occurred_at__date=today,
            ).select_related("order")
        )
        settlement_today = sum((row.amount for row in today_settlements), 0)
        settled_cost_today = sum(
            (row.order.cost_total or 0 for row in today_settlements if row.order_id), 0
        )
        profit_today = settlement_today - settled_cost_today
        completed_orders = MerchantOrder.objects.filter(
            merchant=merchant, status=MerchantOrder.Status.COMPLETED
        ).only("items_total", "cost_total")
        profit_total = sum(
            (order.items_total or 0) - (order.cost_total or 0) for order in completed_orders
        )
        return Response(
            {
                "balance": money_str(merchant.wallet_balance),
                "deposit_balance": money_str(merchant.deposit_balance),
                "currency": merchant.currency,
                "wallet_password_configured": bool(merchant.wallet_password_hash),
                "wallet_password_locked_until": iso(merchant.wallet_password_locked_until),
                "totals": {
                    "income": money_str(totals["income"]),
                    # 支出合计按绝对值展示，符号由明细行的正负表达。
                    "expense": money_str(abs(totals["expense"] or 0)),
                },
                "settlement_today": money_str(settlement_today),
                # 今日新增收益 = 今日回款 − 当日完成订单成本（两段式口径）。
                "profit_today": money_str(profit_today),
                # 店铺总收益（只算已完成）。键名沿用旧契约，另给 completed_profit_total 别名。
                "shipping_profit_total": money_str(profit_total),
                "completed_profit_total": money_str(profit_total),
                "entries": rows,
                "withdrawals": [_withdrawal_payload(item) for item in withdrawals],
                **meta,
            }
        )


class MerchantWalletEntriesView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def get(self, request):
        rows, meta = _paginate_rows(_ledger_rows(_ledger_queryset(request)), request)
        return Response({"items": rows, **meta})


class MerchantWalletExportView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def get(self, request):
        # 导出保留**逐条流水**（05 S2-05：合并只发生在展示层，审计/对账要两条都在）。
        entries = list(_ledger_queryset(request)[:5000])
        rows = [
            [
                str(entry.public_id),
                # G-01（2026-12-02 拍板，见 ``docs/datetime-format.md``）：导出只给
                # ISO 8601 / UTC 原始值，不再 ``strftime`` 成「YYYY-MM-DD HH:mm」。
                iso(entry.occurred_at),
                entry.get_kind_display(),
                money_str(entry.amount),
                money_str(entry.balance_before),
                money_str(entry.balance_after),
                str(entry.order.public_id) if entry.order_id else "",
                entry.note,
            ]
            for entry in entries
        ]
        return csv_response(
            "merchant-wallet.csv",
            [
                "业务单号",
                "发生时间",
                "业务类型",
                "金额",
                "变动前余额",
                "变动后余额",
                "关联订单",
                "说明",
            ],
            rows,
        )


class MerchantWalletPasswordView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def post(self, request):
        payload = request.data or {}
        try:
            merchant = set_wallet_password(
                request.merchant,
                new_password=payload.get("new_password"),
                confirm_password=payload.get("confirm_password"),
                old_password=payload.get("old_password"),
            )
        except MerchantOpsError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_WALLET_PASSWORD_SET",
            target_type="merchant",
            target_id=str(merchant.public_id),
            reason="",
            before_state={},
            after_state={"configured": True},
            tenant_type="MERCHANT",
            tenant_id=str(merchant.public_id),
        )
        return Response({"wallet_password_configured": True})


class MerchantWithdrawalsView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def get(self, request):
        queryset = MerchantWithdrawal.objects.filter(merchant=request.merchant).order_by(
            "-created_at", "-pk"
        )
        rows, meta = paginate(queryset, request)
        return Response({"items": [_withdrawal_payload(item) for item in rows], **meta})

    def post(self, request):
        payload = request.data or {}
        try:
            withdrawal = request_withdrawal(
                request.merchant,
                method=str(payload.get("method") or "").strip().upper(),
                amount=payload.get("amount"),
                wallet_password=payload.get("wallet_password"),
                bank=payload.get("bank") if isinstance(payload.get("bank"), dict) else None,
                chain=payload.get("chain") if isinstance(payload.get("chain"), dict) else None,
                actor=request.staff_account,
            )
        except MerchantOpsError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_WITHDRAWAL_REQUESTED",
            target_type="merchant_withdrawal",
            target_id=str(withdrawal.public_id),
            reason="",
            before_state={},
            after_state={"amount": str(withdrawal.amount), "method": withdrawal.method},
            tenant_type="MERCHANT",
            tenant_id=str(request.merchant.public_id),
        )
        return Response({"withdrawal": _withdrawal_payload(withdrawal)}, status=201)


class MerchantWithdrawalDetailView(MerchantAPIView):
    permission_any = ("merchant.wallet.manage",)

    def get(self, request, public_id):
        withdrawal = MerchantWithdrawal.objects.filter(
            merchant=request.merchant, public_id=public_id
        ).first()
        if withdrawal is None:
            raise StaffApiError(
                business_code="WITHDRAWAL_NOT_FOUND", message="提现申请不存在。", status_code=404
            )
        return Response({"withdrawal": _withdrawal_payload(withdrawal)})


# --------------------------------------------------------------------------
# M06 保证金
# --------------------------------------------------------------------------


def _deposit_payload(merchant) -> dict:
    required = merchant.deposit_required or 0
    balance = merchant.deposit_balance
    pending = max(required - balance, 0) if merchant.deposit_enabled else 0
    return {
        "enabled": merchant.deposit_enabled,
        "required": money_str(required),
        "balance": money_str(balance),
        "pending": money_str(pending),
        "initial_paid": merchant.deposit_initial_paid,
        "status": "PAID" if pending <= 0 else "PENDING",
        "currency": merchant.currency,
    }


class MerchantDepositView(MerchantAPIView):
    permission_any = ("merchant.deposit.view",)

    def get(self, request):
        merchant = request.merchant
        if not merchant.deposit_enabled:
            # 未启用保证金的商家看不到这个模块，直接返回空结构而不是 403，
            # 避免前端菜单刚隐藏时旧页面报错。
            return Response(
                {
                    "deposit": {
                        "enabled": False,
                        "required": "0.00",
                        "balance": "0.00",
                        "pending": "0.00",
                        "initial_paid": True,
                        "status": "EXEMPT",
                        "currency": merchant.currency,
                    },
                    "items": [],
                    "total": 0,
                }
            )
        entries = MerchantDepositEntry.objects.filter(merchant=merchant).order_by(
            "-occurred_at", "-pk"
        )
        rows, meta = paginate(entries, request)
        return Response(
            {
                "deposit": _deposit_payload(merchant),
                "items": [
                    {
                        "id": str(entry.public_id),
                        "kind": entry.kind,
                        "kind_label": entry.get_kind_display(),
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
