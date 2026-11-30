"""资金流水状态时间节点（迭代04 M09）。

管理端「资金流水 → 详情」抽屉按资金类型展示状态节点：

- 提现：申请 / 审核 / 转账 / 到账（打回、转账失败为终态节点）；
- 充值：申请 / 入账；
- 订单回款 / 订单发货 / 推荐返佣 / 余额调整：发生时间；
- 提现退回流水：退回时间。

节点挂在 ``MerchantWalletEntry`` 上（一行流水 = 一个抽屉），提现类节点额外
记录 ``withdrawal``。历史单据由数据迁移按 ``created_at / approved_at /
paid_at / occurred_at`` 回填，``provision_entry_nodes`` 也在每次读取/写入时
做幂等补齐（新代码路径、迁移遗漏都能自愈）。

时间允许人工修改（拍板：多角色可改），但：
1. 必须写 ``AuditLog``（字段、原值、新值、操作人、IP、时间）；
2. 禁止时序倒挂（后一节点不得早于前一节点）；
3. 改完同步回业务字段（``entry.occurred_at`` / ``withdrawal.approved_at`` 等），
   列表时间列与对账口径随即使用新值；已生成的对账记录不追溯。
"""

from django.utils import timezone

from merchant_ops.models import MerchantFinanceNode, MerchantWalletEntry, MerchantWithdrawal

# 每种资金类型页面上出现的节点顺序（node_code, label）。
SEQUENCE_BY_KIND = {
    MerchantWalletEntry.Kind.RECHARGE: (("APPLIED", "申请"), ("POSTED", "入账")),
    MerchantWalletEntry.Kind.ORDER_SHIPPING: (("OCCURRED", "发生时间"),),
    MerchantWalletEntry.Kind.ORDER_SETTLEMENT: (("OCCURRED", "发生时间"),),
    MerchantWalletEntry.Kind.REFERRAL_COMMISSION: (("OCCURRED", "发生时间"),),
    MerchantWalletEntry.Kind.ADJUSTMENT: (("OCCURRED", "发生时间"),),
}

WITHDRAWAL_SEQUENCE = (
    ("APPLIED", "申请"),
    ("APPROVED", "审核"),
    ("TRANSFERRING", "转账"),
    ("PAID", "到账"),
    ("REJECTED", "打回"),
    ("FAILED", "转账失败"),
)

WITHDRAWAL_RETURN_SEQUENCE = (("OCCURRED", "退回时间"),)

_WITHDRAWAL_ORDER = {code: index for index, (code, _label) in enumerate(WITHDRAWAL_SEQUENCE)}
_RECHARGE_ORDER = {code: index for index, (code, _label) in enumerate(SEQUENCE_BY_KIND["RECHARGE"])}


def _sequence_for(entry: MerchantWalletEntry):
    if entry.kind == MerchantWalletEntry.Kind.WITHDRAWAL:
        if entry.amount is not None and entry.amount > 0:
            return WITHDRAWAL_RETURN_SEQUENCE
        return WITHDRAWAL_SEQUENCE
    return SEQUENCE_BY_KIND.get(entry.kind, (("OCCURRED", "发生时间"),))


def _order_index(entry: MerchantWalletEntry, node_code: str) -> int:
    if entry.kind == MerchantWalletEntry.Kind.WITHDRAWAL and entry.amount <= 0:
        return _WITHDRAWAL_ORDER.get(node_code, 99)
    if entry.kind == MerchantWalletEntry.Kind.RECHARGE:
        return _RECHARGE_ORDER.get(node_code, 99)
    return 0


def ordered_nodes(entry: MerchantWalletEntry) -> list[MerchantFinanceNode]:
    """按时间正序返回节点；同一时刻（如审核与转账）按业务顺序兜底排序。"""

    nodes = list(entry.finance_nodes.all())
    return sorted(
        nodes,
        key=lambda node: (node.occurred_at, _order_index(entry, node.node_code), node.pk or 0),
    )


def build_node_specs(entry: MerchantWalletEntry):
    """该流水当前应有节点的 ``[(code, label, occurred_at, operator)]``（按业务顺序）。"""

    withdrawal = entry.withdrawal
    if entry.kind == MerchantWalletEntry.Kind.WITHDRAWAL:
        if entry.amount is not None and entry.amount > 0:
            # 打回/转账失败退回的流水：只有一个「退回时间」。
            return [
                (
                    "OCCURRED",
                    "退回时间",
                    entry.occurred_at,
                    entry.created_by,
                )
            ]
        specs = [
            (
                "APPLIED",
                "申请",
                withdrawal.created_at if withdrawal else entry.occurred_at,
                entry.created_by,
            )
        ]
        if withdrawal is None:
            return specs
        if withdrawal.approved_at:
            # 两步流转：审核通过即进入【转账中】，审核与发起转账是同一个动作。
            specs.append(("APPROVED", "审核", withdrawal.approved_at, withdrawal.reviewed_by))
            if withdrawal.state in {
                MerchantWithdrawal.State.TRANSFERRING,
                MerchantWithdrawal.State.PAID,
                MerchantWithdrawal.State.FAILED,
            }:
                specs.append(
                    ("TRANSFERRING", "转账", withdrawal.approved_at, withdrawal.reviewed_by)
                )
        if withdrawal.state == MerchantWithdrawal.State.PAID:
            specs.append(
                (
                    "PAID",
                    "到账",
                    withdrawal.paid_at or withdrawal.updated_at,
                    withdrawal.reviewed_by,
                )
            )
        elif withdrawal.state == MerchantWithdrawal.State.REJECTED:
            specs.append(("REJECTED", "打回", withdrawal.updated_at, withdrawal.reviewed_by))
        elif withdrawal.state == MerchantWithdrawal.State.FAILED:
            specs.append(("FAILED", "转账失败", withdrawal.updated_at, withdrawal.reviewed_by))
        return specs

    if entry.kind == MerchantWalletEntry.Kind.RECHARGE:
        # created_at 是落库时刻，occurred_at 是先取的系统时间，两者可能差几微秒；
        # 「申请」必须不晚于「入账」，否则界面顺序会倒过来。
        applied_at = min(entry.created_at, entry.occurred_at)
        return [
            ("APPLIED", "申请", applied_at, entry.created_by),
            ("POSTED", "入账", entry.occurred_at, entry.created_by),
        ]

    return [("OCCURRED", "发生时间", entry.occurred_at, entry.created_by)]


def provision_entry_nodes(
    entry: MerchantWalletEntry, *, operator=None
) -> list[MerchantFinanceNode]:
    """幂等补齐该流水应有节点；已存在的节点（含人工改过的）一律不覆盖。"""

    existing = {node.node_code: node for node in entry.finance_nodes.all()}
    to_create = []
    for code, label, occurred_at, node_operator in build_node_specs(entry):
        if code in existing or occurred_at is None:
            continue
        to_create.append(
            MerchantFinanceNode(
                wallet_entry=entry,
                withdrawal=entry.withdrawal,
                node_code=code,
                label=label,
                occurred_at=occurred_at,
                operator=node_operator or operator,
            )
        )
    if to_create:
        MerchantFinanceNode.objects.bulk_create(to_create, ignore_conflicts=True)
    return ordered_nodes(entry)


def _iso(value):
    from merchant_ops.api_utils import iso

    return iso(value)


def serialize_node(node: MerchantFinanceNode) -> dict:
    return {
        "code": node.node_code,
        "label": node.label,
        "occurred_at": _iso(node.occurred_at),
        "operator": (
            {
                "id": str(node.operator.public_id),
                "name": node.operator.display_name or node.operator.email,
            }
            if node.operator_id
            else None
        ),
        "source": node.source,
        "edited": node.source == MerchantFinanceNode.Source.EDITED,
    }


def sync_bound_fields(
    entry: MerchantWalletEntry,
    node: MerchantFinanceNode,
    new_time,
    *,
    old_time=None,
) -> dict:
    """把节点新时间同步回业务字段，返回 ``{字段: [原值, 新值]}`` 供审计记录。

    - 流水主节点（发生时间/入账/申请的充值）→ ``entry.occurred_at``；
    - 提现申请 → ``withdrawal.created_at``（auto_now_add 用 update 绕过）；
    - 提现审核 → ``withdrawal.approved_at``，到账 → ``withdrawal.paid_at``；
    - 审核节点改动且「转账」节点与旧审核时刻相同（两步流转同一动作）→ 一并平移。
    """

    changes: dict = {}
    withdrawal = entry.withdrawal

    if node.node_code == "APPROVED" and withdrawal is not None:
        changes["approved_at"] = [_iso(withdrawal.approved_at), _iso(new_time)]
        MerchantWithdrawal.objects.filter(pk=withdrawal.pk).update(approved_at=new_time)
        withdrawal.approved_at = new_time
        if old_time is not None:
            transfer = entry.finance_nodes.filter(node_code="TRANSFERRING").first()
            if transfer is not None and transfer.occurred_at == old_time:
                changes["transferring_at"] = [_iso(transfer.occurred_at), _iso(new_time)]
                transfer.occurred_at = new_time
                transfer.save(update_fields=["occurred_at", "updated_at"])
        return changes

    if node.node_code == "PAID" and withdrawal is not None:
        changes["paid_at"] = [_iso(withdrawal.paid_at), _iso(new_time)]
        MerchantWithdrawal.objects.filter(pk=withdrawal.pk).update(paid_at=new_time)
        withdrawal.paid_at = new_time
        return changes

    if node.node_code == "APPLIED" and withdrawal is not None:
        changes["withdrawal_created_at"] = [_iso(withdrawal.created_at), _iso(new_time)]
        MerchantWithdrawal.objects.filter(pk=withdrawal.pk).update(created_at=new_time)
        withdrawal.created_at = new_time
        # 「申请」同时是提现流水在列表里的「发生时间」，两处一起改，避免列表与详情打架。
        changes["occurred_at"] = [_iso(entry.occurred_at), _iso(new_time)]
        MerchantWalletEntry.objects.filter(pk=entry.pk).update(occurred_at=new_time)
        entry.occurred_at = new_time
        return changes

    if node.node_code == "APPLIED" and entry.kind == MerchantWalletEntry.Kind.RECHARGE:
        changes["created_at"] = [_iso(entry.created_at), _iso(new_time)]
        MerchantWalletEntry.objects.filter(pk=entry.pk).update(created_at=new_time)
        entry.created_at = new_time
        return changes

    # 主节点：列表「发生时间」列与对账口径都以 entry.occurred_at 为准。
    changes["occurred_at"] = [_iso(entry.occurred_at), _iso(new_time)]
    MerchantWalletEntry.objects.filter(pk=entry.pk).update(occurred_at=new_time)
    entry.occurred_at = new_time
    return changes


def parse_client_datetime(raw, *, field="时间"):
    """解析前端日期时间选择器的值；无时区的按浏览器时区解释。

    管理端 ``iso()`` 已把时间转成浏览器当地时间展示，日期时间选择器回传的
    也是当地时间（``YYYY-MM-DDTHH:mm``），因此 naive 值必须按客户端时区补 tz，
    否则会整体偏移。
    """

    from django.utils.dateparse import parse_datetime

    from accounts_staff.api_exceptions import StaffApiError
    from common.client_timezone import get_client_timezone

    if raw in (None, ""):
        return None
    value = parse_datetime(str(raw).strip().replace(" ", "T"))
    if value is None:
        raise StaffApiError(
            business_code="DATETIME_INVALID",
            message=f"{field}格式不正确。",
            status_code=400,
        )
    if timezone.is_naive(value):
        tz_name = get_client_timezone()
        if tz_name:
            try:
                from zoneinfo import ZoneInfo

                value = value.replace(tzinfo=ZoneInfo(tz_name))
            except Exception:
                value = timezone.make_aware(value)
        else:
            value = timezone.make_aware(value)
    return value


# --------------------------------------------------------------------------
# 迭代05 A2-06：提现审核详情的三个状态时间（复用 04 M09 的节点口径）
# --------------------------------------------------------------------------
#
# 与资金流水抽屉（``build_node_specs``）同源同措辞，但对象是**提现单**：
#   1. 商家申请   → ``withdrawal.created_at``（商家端提交申请的时间）；
#   2. 审核通过 / 审核失败 → 管理端审核动作时间（打回显示失败态 + 原因）；
#   3. 转账成功（已到账）  → 到账动作时间；打回的单**不返回**该节点。
# 缺失的节点保留槽位、``time`` 为 ``None``（前端显示「—」，不得出现 1970）。

WITHDRAWAL_STATUS_STEPS = (
    ("APPLIED", "商家申请"),
    ("APPROVED", "审核通过"),
    ("PAID", "转账成功（已到账）"),
)


def _step(code: str, label: str, occurred_at, *, state: str = "pending", note=None) -> dict:
    return {
        "code": code,
        "label": label,
        "time": _iso(occurred_at),
        "state": state,
        "note": note,
    }


def withdrawal_status_nodes(withdrawal: MerchantWithdrawal) -> list[dict]:
    """提现审核详情三节点（A2-06）。

    ``state`` 取值：``done``（已完成）/``failed``（失败或打回）/``pending``（未发生）。
    """

    nodes = [
        _step("APPLIED", "商家申请", withdrawal.created_at, state="done"),
    ]
    if withdrawal.state == MerchantWithdrawal.State.REJECTED:
        # 打回：第 2 个节点显示「已打回 + 原因」，不展示第 3 个节点。
        nodes.append(
            _step(
                "REJECTED",
                "已打回",
                withdrawal.updated_at,
                state="failed",
                note=withdrawal.reason or "",
            )
        )
        return nodes

    approved_at = withdrawal.approved_at
    nodes.append(
        _step(
            "APPROVED",
            "审核通过",
            approved_at,
            state="done" if approved_at else "pending",
        )
    )
    if withdrawal.state == MerchantWithdrawal.State.PAID:
        nodes.append(_step("PAID", "转账成功（已到账）", withdrawal.paid_at, state="done"))
    elif withdrawal.state == MerchantWithdrawal.State.FAILED:
        nodes.append(
            _step(
                "PAID",
                "转账成功（已到账）",
                withdrawal.updated_at,
                state="failed",
                note=withdrawal.reason or "",
            )
        )
    else:
        # 待审核 / 审核通过 / 转账中：节点缺失，槽位保留（前端显示「—」）。
        nodes.append(_step("PAID", "转账成功（已到账）", None))
    return nodes

