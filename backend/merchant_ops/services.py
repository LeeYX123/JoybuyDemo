"""商家经营域服务层：资金、履约、保证金、返佣。

所有涉及余额的动作都必须走这里，保证「余额 + 流水」在同一事务里落库，
且同一业务重复提交不会二次入账（幂等键 / settled 标记）。
"""

import logging
from datetime import datetime, time
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Count, Min, Q, Sum
from django.utils import timezone

from common.platform_time import iso_platform
from merchant_ops.models import (
    AfterSale,
    AfterSaleEvent,
    MerchantDepositEntry,
    MerchantReferral,
    MerchantWalletEntry,
    MerchantWithdrawal,
    ReferralCommission,
    ReferralProgram,
)
from merchants.models import Merchant
from orders.models import MerchantOrder

logger = logging.getLogger(__name__)

MONEY = Decimal("0.0001")
CENT = Decimal("0.01")


def _discount_rate(merchant, *, is_activity: bool) -> Decimal:
    """商家折扣（减免百分比）：活动商品优先用活动折扣，否则普通折扣。

    与 ``compute_listing_cost`` 的历史口径一致（2026-11-10 拍板）：未设置折扣
    视为减免 0%。
    """

    if is_activity and merchant.activity_discount_rate is not None:
        return Decimal(str(merchant.activity_discount_rate))
    if merchant.discount_rate is not None:
        return Decimal(str(merchant.discount_rate))
    return Decimal("0")


def compute_listing_cost_for_base(merchant, base_price, *, is_activity: bool = False):
    """按商家折扣对**规格级基价**折算上架成本价（2026-12-01 规格级口径）。

    成本价 = 基价 × (1 - 折扣%)，向上取整到分（ROUND_CEILING）。折扣语义与
    ``compute_listing_cost`` 完全一致（管理端设置的减免百分比，活动商品优先用
    活动折扣）；唯一区别是基数从 ``Spu.retail_price`` 换成调用方给的
    ``base_price``（= ``spec_base_price`` 的规格级基价），多规格商品不再被
    SPU 整体基数抹成同价。``base_price`` 为 None（算不出基价）返回 None；
    折扣超过 100% 时钳到 0，不允许出现负成本。
    """

    if base_price is None:
        return None
    rate = _discount_rate(merchant, is_activity=is_activity)
    factor = Decimal("1") - rate / Decimal("100")
    value = Decimal(str(base_price)) * factor
    if value < 0:
        value = Decimal("0")
    return value.quantize(CENT, rounding=ROUND_CEILING)


def compute_listing_cost(merchant, spu):
    """按商家折扣计算上架成本价（2026-11-10 最终口径，2026-12-01 起为规格级口径的 SPU 入口）。

    成本价 = 零售价 × (1 - 折扣%)，向上取整到分（ROUND_CEILING）。
    管理端设置的折扣是「减免百分比」：折扣 20% → 成本价 = 零售价 × 80%
    （零售 200、折扣 20% → 160.00；零售 25.99、折扣 20% → ceil(20.792) = 20.80）。
    商家未设置折扣视为减免 0%，即成本价 = 零售价。

    口径沿革：
    - 2026-12-01：新增规格级口径 ``compute_listing_cost_for_base`` + ``spec_base_price``，
      多规格商品的上架/改价管线改为逐规格取基价；本函数保留为「SPU 兜底基价」入口
      （恢复路径、商家端卡片成本等仍在用），公式语义不变；
    - 2026-11-10 定稿：基数 = ``Spu.retail_price``（爬虫抓取价已入库为零售价），
      取代 2026-11-08 的「平台成本价 × (1 - 折扣%)」——只是基数换了，减免语义不变；
    - 2026-11-08：成本价 = 平台成本价 × (1 - 折扣%)——已作废；
    - 2026-11-08 之前：向上取整(零售价 × 折扣)——已作废。
    ``Spu.cost_price`` 不参与本公式：爬虫商品成本价为 NULL 也能算出成本并上架；
    ``retail_price`` 为 NULL 时返回 None（商家端 can_list=False 行为保持不变）。
    """

    return compute_listing_cost_for_base(merchant, spu.retail_price, is_activity=spu.is_activity)


def spec_base_price(sku, spu=None):
    """单个规格（SKU）的**规格级基价**（2026-12-01 多规格同价修复）。

    取值优先级（2026-12-04 起按 AGENTS.md「定价铁律」）：

    1. 该 SKU 的 ``variant_price``（源站变体价 = 该规格自己的报价价）；
    2. 该 SKU 的**自营**（``SELF_OPERATED_MERCHANT_ID``）ACTIVE Offer 最低
       ``current_price``；
    3. 该 SKU 全部 ACTIVE Offer 最低 ``current_price``；
    4. ``catalog.pricing.resolve_listing_price`` 兜底（=SPU 零售价）。

    全部缺失（无变体价、无报价且 SPU 无零售价）返回 None。批量场景用
    ``spec_base_prices``（一条 SQL）。
    """

    return spec_base_prices([sku], spu=spu)[sku.pk]


def spec_base_prices(skus, spu=None) -> dict:
    """批量规格级基价：``{sku_id: Decimal | None}``（一条聚合 SQL）。

    ``skus`` 的每个元素需要带 ``pk``；``spu`` 用于无报价 SKU 的兜底（缺省时用
    ``sku.spu``，调用方需保证已取到该关系）。自营价 / 最低价都取 ACTIVE Offer。
    优先级见 ``spec_base_price``：``variant_price`` → 自营 ACTIVE → 最低 ACTIVE
    → ``catalog.pricing.resolve_listing_price``（AGENTS.md 定价铁律，=SPU 零售价）。
    """

    from catalog.pricing import resolve_listing_price
    from merchants.services import SELF_OPERATED_MERCHANT_ID
    from offers.models import Offer

    skus = list(skus)
    aggregates: dict = {}
    sku_ids = [sku.pk for sku in skus]
    if sku_ids:
        rows = (
            Offer.objects.filter(sku_id__in=sku_ids, status=Offer.Status.ACTIVE)
            .values("sku_id")
            .annotate(
                self_operated_price=Min(
                    "current_price", filter=Q(merchant_id=SELF_OPERATED_MERCHANT_ID)
                ),
                lowest_active_price=Min("current_price"),
            )
        )
        for row in rows:
            aggregates[row["sku_id"]] = row

    result: dict = {}
    for sku in skus:
        # 1) 源站规格价优先（避免为了 SPU 兜底去取 sku.spu → N+1）。
        base = sku.variant_price
        if base is None:
            row = aggregates.get(sku.pk)
            if row is not None:
                base = row["self_operated_price"]
                if base is None:
                    base = row["lowest_active_price"]
        if base is None:
            # 定价铁律的唯一兜底出口（变体价为空 → SPU 零售价）。
            base = resolve_listing_price(sku, spu=spu)
        result[sku.pk] = base
    return result


def reprice_listed_offers(*, merchant=None, spu=None) -> int:
    """按当前折扣与**规格级基价**重算报价的成本价（ACTIVE + 已下架的 INACTIVE）。

    折扣、活动折扣或规格级基价变化后必须调用，否则已上架商品的成本价还停在
    上架时的快照（商家端显示的成本与预估盈利都会错）。2026-12-01 起：
    基数从 ``Spu.retail_price`` 改为逐 SKU 的 ``spec_base_price``——多规格商品
    各规格成本按自己的基价折算，不再被 SPU 价抹平。SPU 零售价变化只影响
    「没有任何报价兜底到 SPU 价」的规格。
    2026-12-04 成本铁律：成本走 ``catalog.pricing.resolve_listing_cost``——
    **自营（平台）报价的成本恒为 NULL**（这里会把历史公式成本一并清掉）；
    商家报价 = ``ceil(该规格价 × (1−折扣))``。
    DRAFT 不参与；INACTIVE 也重算（商家端/商品池会展示这些行的成本快照）。
    返回实际被更新的 Offer 行数。
    """

    from catalog.pricing import resolve_listing_cost
    from merchants.services import SELF_OPERATED_MERCHANT_ID
    from offers.models import Offer

    # 2026-12-03（用户实测）：原来只重算 ACTIVE 报价，但商家端【商品上架中心】和
    # 商品池对「有报价但当前不在售」的规格同样展示 `cost_price` 快照 —— 折扣一改，
    # 这些行还挂着旧折扣算出来的成本（例如活动折扣 30%→50% 后仍显示按 30% 的成本）。
    # 成本价是派生值，对已下架/平台下架的历史报价一并重算，保持展示口径一致；
    # DRAFT（还没上架过）不参与。
    queryset = Offer.objects.filter(
        status__in=[Offer.Status.ACTIVE, Offer.Status.INACTIVE]
    ).select_related("merchant", "sku", "sku__spu")
    if merchant is not None:
        queryset = queryset.filter(merchant=merchant)
    if spu is not None:
        queryset = queryset.filter(sku__spu=spu)
    offers = list(queryset)
    if not offers:
        return 0
    bases = spec_base_prices({offer.sku for offer in offers})
    updated = 0
    for offer in offers:
        base = bases.get(offer.sku_id)
        if offer.merchant_id == SELF_OPERATED_MERCHANT_ID:
            # 平台成本不入系统：自营报价成本必须为 NULL（清掉历史公式成本）。
            if offer.cost_price is None:
                continue
            Offer.objects.filter(pk=offer.pk).update(cost_price=None, updated_at=timezone.now())
            updated += 1
            continue
        cost = resolve_listing_cost(offer.merchant, offer.sku, base, spu=offer.sku.spu)
        # 成本价缺失时保留原快照，避免把已上架商品变成「算不出成本」。
        if cost is None or money(offer.cost_price) == money(cost):
            continue
        Offer.objects.filter(pk=offer.pk).update(cost_price=cost, updated_at=timezone.now())
        updated += 1
    return updated


def sync_spu_offer_prices(spu, *, previous_retail_price=None) -> dict:
    """管理端改「零售价」后，把新价同步到**跟随 SPU 价**的在架报价。

    2026-12-03 用户反馈：商品池改零售价后，列表与商家端仍是旧价。
    根因：保存只写了 ``Spu.retail_price``，而展示的「零售价」取自
    ``Offer.current_price``（自营优先 → 最低在售价 → SPU 兜底），
    ``reprice_listed_offers`` 又只重算 ``cost_price``，售价没人写。

    **绝不抹平多规格**（用户明确要求）。是否跟随按「这个 SPU 有没有多档价」判定：

    * 该 SPU 的 ACTIVE 报价只有**一档价**（单规格，或多规格但同价）→ 整品就是
      这个价，全部跟新零售价（否则改价永远看不到效果）；
    * 有**多档价**（逐规格定价 / 商家自主定价）→ 只让「售价 == 旧零售价」的报价
      跟随（这类报价上架时就是跟着 SPU 价定的），其余保持原价，`kept` 计数回报。

    2026-12-04 规格价：``Sku.variant_price`` 是源站规格价，优先于 SPU 零售价。
    「跟随旧零售价」的规格价一并跟随到新零售价（否则平台改价对这些规格永远
    无效）；已有**独立变体价**（≠ 旧零售价）的规格保持不动。

    最后统一 ``reprice_listed_offers`` 按新基价重算成本价。

    返回 ``{"priced", "kept", "cost_updated", "mode"}``。
    """

    from catalog.models import Sku  # noqa: PLC0415
    from offers.models import Offer  # noqa: PLC0415

    result = {"priced": 0, "kept": 0, "cost_updated": 0, "mode": "NO_OFFERS"}
    if spu is None or spu.retail_price is None:
        return result

    new_price = money(spu.retail_price)
    offers = list(
        Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).select_related("sku")
    )
    if not offers:
        return result

    distinct_prices = {money(offer.current_price) for offer in offers}
    single_price_point = len(distinct_prices) <= 1
    old_price = money(previous_retail_price) if previous_retail_price is not None else None
    result["mode"] = "SINGLE_PRICE" if single_price_point else "PER_SPEC_PRICE"

    # 规格价跟随：variant_price == 旧零售价的规格 = 上架时跟着 SPU 价定的，
    # 平台改零售价后同步；独立变体价（≠ 旧价）保持不动。
    # 用 dict 承接（select_related 会给每条 offer 造独立的 sku 实例，直接改
    # 一个实例其它实例读到的仍是旧值）。
    variant_price_by_sku = {offer.sku_id: offer.sku.variant_price for offer in offers}
    if old_price is not None and money(old_price) != new_price:
        for sku_id, variant_price in variant_price_by_sku.items():
            if variant_price is None or money(variant_price) != old_price:
                continue
            variant_price_by_sku[sku_id] = new_price
            Sku.objects.filter(pk=sku_id).update(
                variant_price=new_price, updated_at=timezone.now()
            )

    for offer in offers:
        follows = single_price_point or (
            old_price is not None and money(offer.current_price) == old_price
        )
        if not follows:
            result["kept"] += 1
            continue
        variant_price = variant_price_by_sku.get(offer.sku_id)
        target = money(variant_price) if variant_price is not None else new_price
        if money(offer.current_price) == target and money(offer.list_price) == target:
            continue
        Offer.objects.filter(pk=offer.pk).update(
            current_price=target, list_price=target, updated_at=timezone.now()
        )
        result["priced"] += 1

    result["cost_updated"] = reprice_listed_offers(spu=spu)
    return result


class MerchantOpsError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(MONEY)


def _lock_merchant(merchant_id: int) -> Merchant:
    return Merchant.objects.select_for_update().get(pk=merchant_id)


def record_wallet_entry(
    *,
    merchant_id: int,
    kind: str,
    amount: Decimal,
    occurred_at=None,
    note: str = "",
    order=None,
    withdrawal=None,
    idempotency_key: str | None = None,
    actor=None,
    state: str = MerchantWalletEntry.State.COMPLETED,
    serial: str | None = None,
) -> MerchantWalletEntry:
    """写入一条资金流水并同步余额（收入正、支出负）。

    ``idempotency_key`` 已存在时直接返回旧流水，不再改余额——这是回款、
    返佣到账、充值重复提交的唯一防线。
    """

    amount = money(amount)
    if amount == 0:
        raise MerchantOpsError("AMOUNT_REQUIRED", "金额不能为 0。")

    with transaction.atomic():
        if idempotency_key:
            existing = MerchantWalletEntry.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing

        merchant = _lock_merchant(merchant_id)
        before = merchant.wallet_balance
        after = money(before + amount)
        if after < 0:
            # 迭代02 文案拍板：商家端看到的余额不足提示统一为这句。
            raise MerchantOpsError(
                "INSUFFICIENT_WALLET_BALANCE",
                "您当前可使用余额不足",
            )

        entry = MerchantWalletEntry.objects.create(
            merchant=merchant,
            kind=kind,
            state=state,
            currency=merchant.currency,
            amount=amount,
            balance_before=before,
            balance_after=after,
            order=order,
            withdrawal=withdrawal,
            note=note,
            serial=serial,
            idempotency_key=idempotency_key,
            occurred_at=occurred_at or timezone.now(),
            created_by=actor,
        )
        merchant.wallet_balance = after
        merchant.save(update_fields=["wallet_balance", "updated_at"])
        return entry


def reserve_withdrawal(merchant: Merchant, *, withdrawal: MerchantWithdrawal, actor=None):
    """提现申请占用可用余额（记一笔负向流水，代表资金已从可用余额划出）。

    2026-12-01：``note`` 改为用户能看懂的白话，**不含任何单号 / ID**
    （历史流水仍是旧文案，前端做兜底清洗；新写入一律用新文案）。
    """

    return record_wallet_entry(
        merchant_id=merchant.pk,
        kind=MerchantWalletEntry.Kind.WITHDRAWAL,
        amount=-money(withdrawal.amount),
        note="提现申请，暂时冻结该金额",
        withdrawal=withdrawal,
        idempotency_key=f"withdrawal-reserve:{withdrawal.public_id}",
        actor=actor,
        state=MerchantWalletEntry.State.PENDING,
    )


def return_withdrawal(withdrawal: MerchantWithdrawal, *, actor=None, reason: str = ""):
    """打回 / 转账失败退回一次；已退回过的直接返回。

    2026-12-01：``note`` 只留白话（不含单号，也不再拼接原因）——打回 / 失败原因
    由提现单自己的 ``reason`` 字段对外展示，``note`` 不再兼任「原因」。
    """

    if withdrawal.returned:
        return None
    with transaction.atomic():
        locked = MerchantWithdrawal.objects.select_for_update().get(pk=withdrawal.pk)
        if locked.returned:
            return None
        entry = record_wallet_entry(
            merchant_id=locked.merchant_id,
            kind=MerchantWalletEntry.Kind.WITHDRAWAL,
            amount=money(locked.amount),
            note="提现未成功，金额已退回可用余额",
            withdrawal=locked,
            idempotency_key=f"withdrawal-return:{locked.public_id}",
            actor=actor,
        )
        locked.returned = True
        # 迭代04 M03 断点修复：调用方可能先把状态写成 REJECTED 再退回（打回路径），
        # 旧写法只认 PENDING，导致「打回」实际落成 FAILED（转账失败）。打回/退回
        # 两类入口分别保留 REJECTED / FAILED。
        locked.state = (
            MerchantWithdrawal.State.REJECTED
            if locked.state in {MerchantWithdrawal.State.PENDING, MerchantWithdrawal.State.REJECTED}
            else MerchantWithdrawal.State.FAILED
        )
        locked.reason = reason or locked.reason
        locked.save(update_fields=["returned", "state", "reason", "updated_at"])
        return entry


def next_recharge_serial(occurred_on=None) -> str:
    """充值单号：``RC + 日期(YYYYMMDD) + 3 位当日序号``（如 RC20261129001）。

    S08（2026-11-29）：单号全站唯一、不可编辑，管理端资金流水与商家端资金明细
    显示同一个号。序号按当天已有单号取最大值 +1，并发下由唯一约束兜底重试。
    """

    occurred_on = occurred_on or timezone.localdate()
    prefix = f"RC{occurred_on:%Y%m%d}"
    last = (
        MerchantWalletEntry.objects.filter(serial__startswith=prefix)
        .order_by("-serial")
        .values_list("serial", flat=True)
        .first()
    )
    tail = last[len(prefix) :] if last else ""
    seq = int(tail) + 1 if tail.isdigit() else 1
    return f"{prefix}{seq:03d}"


def recharge_wallet(merchant: Merchant, *, amount, actor=None, note: str = ""):
    amount = money(amount)
    if amount <= 0:
        raise MerchantOpsError("AMOUNT_INVALID", "充值金额必须大于 0。")
    return record_wallet_entry(
        merchant_id=merchant.pk,
        kind=MerchantWalletEntry.Kind.RECHARGE,
        amount=amount,
        serial=next_recharge_serial(),
        note=note or "平台充值",
        idempotency_key=f"recharge:{merchant.pk}:{timezone.now().timestamp()}",
        actor=actor,
    )


def adjust_wallet(merchant: Merchant, *, target_balance, actor=None, note: str = ""):
    """按「调整后余额」记差额，管理端改余额只用这个入口。"""

    target = money(target_balance)
    if target < 0:
        raise MerchantOpsError("BALANCE_NEGATIVE", "钱包余额不能为负。")
    delta = money(target - merchant.wallet_balance)
    if delta == 0:
        raise MerchantOpsError("NO_CHANGE", "余额未发生变化。")
    return record_wallet_entry(
        merchant_id=merchant.pk,
        kind=MerchantWalletEntry.Kind.ADJUSTMENT,
        amount=delta,
        note=note or "平台调整余额",
        actor=actor,
    )


# --------------------------------------------------------------------------
# 保证金
# --------------------------------------------------------------------------


def _deposit_entry(
    merchant: Merchant,
    *,
    kind: str,
    delta: Decimal,
    actor=None,
    note: str = "",
    related_id: str = "",
) -> MerchantDepositEntry:
    before = merchant.deposit_balance
    after = money(before + delta)
    entry = MerchantDepositEntry.objects.create(
        merchant=merchant,
        kind=kind,
        amount=money(delta),
        balance_before=before,
        balance_after=after,
        currency=merchant.currency,
        related_id=related_id,
        note=note,
        created_by=actor,
        occurred_at=timezone.now(),
    )
    merchant.deposit_balance = after
    fields = ["deposit_balance", "updated_at"]
    # 首次累计达到应缴额即视为已缴足：待缴保证金 → 接单中。
    if (
        merchant.deposit_enabled
        and not merchant.deposit_initial_paid
        and merchant.deposit_required is not None
        and after >= merchant.deposit_required
    ):
        merchant.deposit_initial_paid = True
        fields.append("deposit_initial_paid")
        if merchant.onboarding_status == Merchant.OnboardingStatus.PENDING_DEPOSIT:
            merchant.onboarding_status = Merchant.OnboardingStatus.ACTIVE
            fields.append("onboarding_status")
    merchant.save(update_fields=fields)
    return entry


def recharge_deposit(merchant: Merchant, *, amount, actor=None, note: str = ""):
    amount = money(amount)
    if amount <= 0:
        raise MerchantOpsError("AMOUNT_INVALID", "保证金充值金额必须大于 0。")
    if not merchant.deposit_enabled:
        raise MerchantOpsError("DEPOSIT_NOT_ENABLED", "该商家未启用保证金，无需缴纳。")
    with transaction.atomic():
        locked = _lock_merchant(merchant.pk)
        return _deposit_entry(
            locked,
            kind=MerchantDepositEntry.Kind.INITIAL
            if not locked.deposit_initial_paid
            else MerchantDepositEntry.Kind.RECHARGE,
            delta=amount,
            actor=actor,
            note=note or "平台充值保证金",
        )


def adjust_deposit(merchant: Merchant, *, target_balance, actor=None, note: str = ""):
    """按「调整后余额」记差额；允许 0 或负数，且不触发封店。"""

    target = money(target_balance)
    with transaction.atomic():
        locked = _lock_merchant(merchant.pk)
        delta = money(target - locked.deposit_balance)
        if delta == 0:
            raise MerchantOpsError("NO_CHANGE", "保证金余额未发生变化。")
        return _deposit_entry(
            locked,
            kind=MerchantDepositEntry.Kind.ADJUSTMENT,
            delta=delta,
            actor=actor,
            note=note or "平台调整保证金余额",
        )


# --------------------------------------------------------------------------
# 履约：发货 / 节点推进 / 回款
# --------------------------------------------------------------------------


def _ensure_node_times(merchant_order: MerchantOrder) -> list:
    times = list(merchant_order.node_times or [])
    while len(times) < 8:
        times.append(None)
    return times[:8]


# --------------------------------------------------------------------------
# 物流进度自动扭转（WP-42 文档 M04 §3/§4）
# 区间值按拍板口径写死在代码里，不做后台可配置。
# 下标 i 的区间控制「节点 i → 节点 i+1」的流转时长（小时，含端点）。
# --------------------------------------------------------------------------
PROGRESS_INTERVAL_HOURS = (
    (4, 8),  # 待出库 → 已出库
    (6, 12),  # 已出库 → 已揽收
    (3, 6),  # 已揽收 → 运输中
    (48, 120),  # 运输中 → 到达网点
    (10, 18),  # 到达网点 → 派送中
    (6, 16),  # 派送中 → 已签收
)
AUTO_CONFIRM_DAYS = 14  # 已签收 → 用户确认收货：手动更新，或最长 14 天自动收货


def build_progress_schedule(shipped_at) -> list:
    """从发货时间起，每段在区间内随机取一个时长，累进生成计划扭转时刻。

    返回长度 7 的列表：下标 0..5 是到达节点 1..6（已出库..已签收）的计划时刻，
    下标 6 是 14 天自动确认收货的截止时刻（从已签收时刻起算）。
    """

    import random
    from datetime import timedelta

    cursor = shipped_at
    planned = []
    for low, high in PROGRESS_INTERVAL_HOURS:
        cursor = cursor + timedelta(hours=random.uniform(low, high))
        planned.append(cursor)
    planned.append(cursor + timedelta(days=AUTO_CONFIRM_DAYS))
    return planned


def ship_merchant_order(merchant_order: MerchantOrder, *, actor=None, reference: str = ""):
    """确认发货（两段式第一段）：先扣成本（写 −成本 流水），再推进到「已发货」。

    05 S2-01/S2-02 口径（P0，取代 2026-11-29「发货不扣钱包」）：
    发货**扣成本**——校验通过后用幂等键 ``ship:<子单号>`` 写一条负向流水，
    订单完成时再按零售价回款（``_settle_locked``），两者净额 = 订单利润。

    前置校验顺序（多条件同时不满足时的提示优先级，05 S2-01 第 7 条）：
    ① 订单状态不可发货（已发货 / 已完成）→ ② 商家已封店（S2-02）→
    ③ 钱包余额 < 本单成本合计（S2-01）。任一不满足都**不发货、不写流水、
    状态不变**，异常向上冒泡到接口层（视图把它翻成带 business_code 的业务错误）。

    校验通过后「扣成本 + 推进状态 + 生成物流记录」在同一事务里；任一步失败整笔
    回滚，不会出现「状态变了但没扣钱」这种半截状态。
    """

    with transaction.atomic():
        locked = (
            MerchantOrder.objects.select_for_update()
            .select_related("merchant")
            .get(pk=merchant_order.pk)
        )
        # ① 订单状态：只有待处理可发货（已发货 / 已完成都不行）。
        if locked.status == MerchantOrder.Status.COMPLETED:
            raise MerchantOpsError("ORDER_ALREADY_COMPLETED", "该订单已完成，不能发货。")
        if locked.status != MerchantOrder.Status.PENDING:
            raise MerchantOpsError("ORDER_ALREADY_SHIPPED", "该订单已发货，不能重复发货。")

        # ② 商家封店（05 S2-02，推翻 04 M06-2）：后端强校验，不靠前端隐藏按钮。
        merchant = _lock_merchant(locked.merchant_id)
        if merchant.onboarding_status == Merchant.OnboardingStatus.SUSPENDED:
            raise MerchantOpsError(
                "MERCHANT_SUSPENDED",
                "您当前店铺状态是已封店，无法发货，如需发货请联系客服。",
            )

        # ③ 余额必须 ≥ 本单成本合计（不足则拒绝，不允许负余额发货）。
        cost = money(locked.cost_total)
        if cost > 0 and money(merchant.wallet_balance) < cost:
            raise MerchantOpsError(
                "INSUFFICIENT_WALLET_BALANCE",
                "余额不足，无法发货",
            )

        now = timezone.now()
        # 第一段：先扣成本（负向流水，幂等键 ``ship:<子单号>``，连点两次只一条）。
        _ensure_shipping_cost(locked, actor=actor, at=now, merchant=merchant)

        # 再推进状态与物流进度：已发货 → 进度「待出库」。
        times = _ensure_node_times(locked)
        if not times[0]:
            times[0] = now.isoformat()
        locked.node_times = times
        locked.planned_node_times = [moment.isoformat() for moment in build_progress_schedule(now)]
        locked.progress = max(locked.progress, 0)
        locked.status = MerchantOrder.Status.SHIPPED
        locked.shipped_at = now
        if reference:
            locked.tracking_reference = reference
        locked.save(
            update_fields=[
                "node_times",
                "planned_node_times",
                "progress",
                "status",
                "shipped_at",
                "tracking_reference",
                "updated_at",
            ]
        )
        # 阶段 2：发货动作顺手记一条物流记录（tracking_no 取商家填的运单号）。
        from orders.payment_services import record_shipment_for_merchant_order

        record_shipment_for_merchant_order(locked, reference=reference, at=now)
        return locked


def _ensure_shipping_cost(
    merchant_order: MerchantOrder, *, actor=None, at=None, allow_negative=False, merchant=None
):
    """两段式第一段：确保「发货扣成本」这条流水已存在（幂等）。

    商家点【发货】的正常路径由 :func:`ship_merchant_order` 调用，且调用前已做
    「余额 ≥ 本单成本」前置校验（05 S2-01）；这里仍走 ``record_wallet_entry``
    的余额校验兜底，异常会整笔回滚发货事务。
    「一键完成 / 买家确认收货」等跳过发货的动作在结算前也会调用一次，此时
    ``allow_negative=True``：**不做余额校验**，直接记账（余额可为负，等于商家
    欠平台成本），保证账目算术恒为「−成本 +零售价」，也不会因为商家余额为 0
    而把买家侧的确认收货卡死。
    """

    if not merchant_order.cost_total or merchant_order.cost_total <= 0:
        return None
    key = f"ship:{merchant_order.public_id}"
    existing = MerchantWalletEntry.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    occurred_at = at or merchant_order.shipped_at or timezone.now()
    amount = -money(merchant_order.cost_total)
    if not allow_negative:
        return record_wallet_entry(
            merchant_id=merchant_order.merchant_id,
            kind=MerchantWalletEntry.Kind.ORDER_SHIPPING,
            amount=amount,
            note="订单发货，扣减商品成本",
            order=merchant_order,
            idempotency_key=key,
            actor=actor,
            occurred_at=occurred_at,
        )
    merchant = merchant or _lock_merchant(merchant_order.merchant_id)
    after = money(merchant.wallet_balance + amount)
    if after < 0:
        # 库里有 `merchant_wallet_nonnegative` 约束（余额不允许为负），而这条路径是
        # 「买家确认收货 / 一键完成」的旁路，不该把买家挡在余额不足上：这里不扣成本，
        # 回款仍按零售价入账，并在结算 note 标注「未扣发货成本」留痕。
        return None
    entry = MerchantWalletEntry.objects.create(
        merchant=merchant,
        kind=MerchantWalletEntry.Kind.ORDER_SHIPPING,
        state=MerchantWalletEntry.State.COMPLETED,
        currency=merchant.currency,
        amount=amount,
        balance_before=merchant.wallet_balance,
        balance_after=after,
        order=merchant_order,
        note="订单发货，扣减商品成本",
        idempotency_key=key,
        occurred_at=occurred_at,
        created_by=actor,
    )
    merchant.wallet_balance = after
    merchant.save(update_fields=["wallet_balance", "updated_at"])
    return entry


def advance_progress(
    merchant_order: MerchantOrder, *, node_index: int, actor=None, reference: str = ""
):
    """管理端手动推进物流节点：**只允许单步正向推进**（05 A2-14）。

    规则（前后端都要拦，这里是唯一的服务端实现）：
    - 订单状态必须是【已发货】（待发货 → 入口本就不可用；已完成/已取消不可操作）；
    - 新节点必须 = 当前节点 + 1：既不能跳节点（``node_index > progress + 1``），
      也不能回退或重复（``node_index <= progress``）；
    - 行锁保证并发/连点只生效一次：后到者拿到的是已推进的进度，返回
      ``ORDER_PROGRESS_CHANGED``（409）「订单进度已变更，请刷新后重试」——
      与视图层 ``_advance_one_step`` 用同一个码，同一语义不留两个错误码；
    - 推进自动写该节点时间（沿用既有 ``node_times`` 口径，不改时序校验逻辑）。
    """

    newly_completed = False
    with transaction.atomic():
        locked = MerchantOrder.objects.select_for_update().get(pk=merchant_order.pk)
        if locked.status == MerchantOrder.Status.PENDING:
            raise MerchantOpsError("ORDER_NOT_SHIPPED", "仅已发货订单可更新进度")
        if locked.status == MerchantOrder.Status.COMPLETED:
            raise MerchantOpsError("ORDER_ALREADY_COMPLETED", "已完成订单不可再更新进度。")
        if node_index < 0 or node_index > 7:
            raise MerchantOpsError("NODE_INVALID", "节点索引必须在 0 到 7 之间。")
        if node_index <= locked.progress:
            # 已推进到的节点不可能再退回；同一目标重复提交（含并发后到者）
            # 一律按「进度已变更」处理，让前端刷新后重新取下一个节点。
            if node_index == locked.progress:
                raise MerchantOpsError(
                    "ORDER_PROGRESS_CHANGED",
                    "订单进度已变更，请刷新后重试",
                    status_code=409,
                )
            raise MerchantOpsError("NODE_NOT_FORWARD", "已推进的节点不能回退。")
        if node_index > locked.progress + 1:
            raise MerchantOpsError("NODE_SKIP", "一次只能推进一个节点，不能跳节点。")

        times = _ensure_node_times(locked)
        now = timezone.now()
        for index in range(locked.progress + 1, node_index + 1):
            if not times[index]:
                times[index] = now.isoformat()
        locked.node_times = times
        locked.progress = node_index
        if reference:
            locked.tracking_reference = reference
        if node_index == 7:
            newly_completed = locked.status != MerchantOrder.Status.COMPLETED
            locked = _settle_locked(locked, actor=actor)
        locked.save(
            update_fields=[
                "node_times",
                "progress",
                "status",
                "settled",
                "settled_at",
                "tracking_reference",
                "updated_at",
            ]
        )
        # 阶段 2：到「已签收」(node 6) 后物流记录转为已送达（消息只增不改业务）。
        if node_index >= 6:
            from orders.payment_services import sync_shipments_delivered

            sync_shipments_delivered(locked, at=now)
    # 推荐返佣：订单完成后实时补入 A 的当月累计（事务外，失败不影响结算）。
    if newly_completed:
        _safe_refresh_referral(locked)
    return locked


def complete_all_nodes(merchant_order: MerchantOrder, *, actor=None):
    """一键完成：补齐空时间并推进到「用户确认收货」，触发一次回款。

    迭代02：待处理订单也允许一键完成（跳过发货直接完成）——所有节点时间
    统一记当前时刻，不扣发货成本（没发货），只生成回款。
    """

    completed = False
    with transaction.atomic():
        locked = MerchantOrder.objects.select_for_update().get(pk=merchant_order.pk)
        if locked.progress >= 7:
            return locked
        now = timezone.now()
        times = _ensure_node_times(locked)
        for index in range(8):
            if not times[index]:
                times[index] = now.isoformat()
        locked.node_times = times
        locked.progress = 7
        completed = locked.status != MerchantOrder.Status.COMPLETED
        locked = _settle_locked(locked, actor=actor)
        locked.save(
            update_fields=[
                "node_times",
                "progress",
                "status",
                "settled",
                "settled_at",
                "updated_at",
            ]
        )
        # 阶段 2：一键完成也把已存在的物流记录标记为已送达。
        from orders.payment_services import sync_shipments_delivered

        sync_shipments_delivered(locked, at=now)
    if completed:
        _safe_refresh_referral(locked)
    return locked


def auto_advance_progress(*, now=None) -> dict:
    """按发货时生成的随机计划时刻，自动推进物流节点（WP-42 文档 M04 §3）。

    - 起算点是发货时间，下一段从上一段的实际扭转时刻累进（计划生成时已累进）；
    - 到点的节点一次性推进到最新应达节点，``node_times`` 记录计划扭转时刻；
    - 已签收后最长 14 天自动确认收货（走 node 7，触发一次回款）；
    - 没有计划时刻表的历史子单（功能上线前发货）跳过，仍走人工推进。
    """

    from django.utils.dateparse import parse_datetime

    now = now or timezone.now()
    advanced = 0
    confirmed = 0
    rows = MerchantOrder.objects.filter(status=MerchantOrder.Status.SHIPPED).exclude(
        planned_node_times=[]
    )
    for row in rows:
        planned_raw = list(row.planned_node_times or [])
        if len(planned_raw) < 7:
            continue
        planned = [parse_datetime(value) for value in planned_raw[:7]]
        if any(moment is None for moment in planned):
            continue
        # 已签收（进度 6）后看 14 天自动确认截止（planned[6]）。
        if row.progress >= 6:
            if planned[6] <= now:
                completed_order = None
                with transaction.atomic():
                    locked = MerchantOrder.objects.select_for_update().get(pk=row.pk)
                    if locked.status == MerchantOrder.Status.SHIPPED and locked.progress == 6:
                        times = _ensure_node_times(locked)
                        if not times[7]:
                            times[7] = planned[6].isoformat()
                        locked.node_times = times
                        locked.progress = 7
                        locked = _settle_locked(locked)
                        locked.save(
                            update_fields=[
                                "node_times",
                                "progress",
                                "status",
                                "settled",
                                "settled_at",
                                "updated_at",
                            ]
                        )
                        from orders.payment_services import sync_shipments_delivered

                        sync_shipments_delivered(locked, at=now)
                        completed_order = locked
                        confirmed += 1
                # 事务提交后再补推荐返佣累计（失败不影响结算）。
                if completed_order is not None:
                    _safe_refresh_referral(completed_order)
            continue
        # 计算当前应达的最新节点：最大的 i（1..6）使 planned[i-1] <= now。
        target = 0
        for index in range(1, 7):
            if planned[index - 1] <= now:
                target = index
        if target <= row.progress:
            continue
        with transaction.atomic():
            locked = MerchantOrder.objects.select_for_update().get(pk=row.pk)
            if locked.status != MerchantOrder.Status.SHIPPED:
                continue
            times = _ensure_node_times(locked)
            for index in range(locked.progress + 1, target + 1):
                if not times[index]:
                    times[index] = planned[index - 1].isoformat()
            locked.node_times = times
            locked.progress = target
            locked.save(update_fields=["node_times", "progress", "updated_at"])
            if target >= 6:
                from orders.payment_services import sync_shipments_delivered

                sync_shipments_delivered(locked, at=now)
            advanced += 1
    return {"advanced": advanced, "confirmed": confirmed}


def _settle_locked(merchant_order: MerchantOrder, *, actor=None) -> MerchantOrder:
    """结算：按**零售价合计**回款（两段式第二段），以订单号幂等，只入账一次。

    2026-11-29 钱包口径拍板（文档 04 / S07）：改回两段式——
    发货写 ``ORDER_SHIPPING``（−成本价），完成写 ``ORDER_SETTLEMENT``（+零售价），
    两者净额 = 订单利润。成本快照来自 ``MerchantOrder.cost_total``（生成时锁定），
    后续改商家折扣不追溯已生成订单。

    「一键完成」等跳过发货的动作会先补一条发货成本（见 ``_ensure_shipping_cost``），
    保证余额算术恒为「−成本 +零售价」。
    """

    if merchant_order.settled:
        return merchant_order
    merchant = _lock_merchant(merchant_order.merchant_id)
    shipping_entry = _ensure_shipping_cost(
        merchant_order, actor=actor, allow_negative=True, merchant=merchant
    )
    amount = money(merchant_order.items_total)
    # 2026-12-01：回款说明白话化，不含单号（单号在前端「关联订单」列单独展示）。
    note = "订单完成，货款到账"
    if shipping_entry is None and money(merchant_order.cost_total) > 0:
        # 余额不足导致发货成本未扣：留一句人话说明，对账时一眼能看出异常单。
        note += "（钱包余额不足，发货成本未扣减）"
    if amount > 0:
        record_wallet_entry(
            merchant_id=merchant_order.merchant_id,
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            amount=amount,
            note=note,
            order=merchant_order,
            idempotency_key=f"settle:{merchant_order.public_id}",
            actor=actor,
        )
    else:
        # 0 元订单仍写一条 0 金额流水：资金明细里能看出「这笔单已结算」。
        # 走直接建行是因为 record_wallet_entry 拒绝 0 金额（防止误调用）。
        MerchantWalletEntry.objects.create(
            merchant_id=merchant_order.merchant_id,
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            state=MerchantWalletEntry.State.COMPLETED,
            currency=merchant.currency,
            amount=money(0),
            balance_before=merchant.wallet_balance,
            balance_after=merchant.wallet_balance,
            order=merchant_order,
            note=note,
            idempotency_key=f"settle:{merchant_order.public_id}",
            occurred_at=timezone.now(),
            created_by=actor,
        )
    merchant_order.settled = True
    merchant_order.settled_at = timezone.now()
    merchant_order.status = MerchantOrder.Status.COMPLETED
    return merchant_order


# --------------------------------------------------------------------------
# 推荐返佣
# --------------------------------------------------------------------------


def resolve_tier(program: ReferralProgram, amount: Decimal) -> dict | None:
    """按整月金额匹配唯一档位（左闭右开 [min, next_min)，不累进）。"""

    matched = None
    for tier in _sorted_tiers(program):
        if Decimal(amount) >= Decimal(str(tier["min"])):
            matched = tier
    return matched


def resolve_tier_rate(program: ReferralProgram, shipped_amount: Decimal) -> Decimal:
    """按整月金额匹配单一档位费率（不累进）。"""

    tier = resolve_tier(program, shipped_amount)
    return Decimal(str(tier.get("rate") or 0)) if tier is not None else Decimal("0")


def _sorted_tiers(program: ReferralProgram) -> list:
    return sorted(
        (tier for tier in (program.tiers or []) if "min" in tier),
        key=lambda tier: Decimal(str(tier["min"])),
    )


def _tier_amount_text(value: Decimal) -> str:
    value = Decimal(value)
    if value == value.to_integral_value():
        return f"{value:,.0f}"
    return f"{value:,.2f}"


def rate_text(rate) -> str:
    """费率文本：``1.000`` → ``1``（接口里前端会自行拼 ``%``）。"""

    normalized = Decimal(str(rate or "0")).normalize()
    return f"{normalized:f}"


def tier_label_locale(locale) -> str:
    """界面语言只有中/英：``zh*`` → ``zh``，其余 → ``en``（与商家端 i18n 同口径）。"""

    return "zh" if str(locale or "zh").strip().lower().startswith("zh") else "en"


def tier_label_for_amount(
    program: ReferralProgram, amount: Decimal, *, rate=None, locale: str = "zh"
) -> str:
    """档位标签（中/英两种）：
    ``低于 10,000 · 1%`` / ``10,000–49,999 · 2%`` / ``50,000 以上 · 3%``
    英文 locale：``Below 10,000 · 1%`` / ``10,000–49,999 · 2%`` / ``50,000 and above · 3%``。

    档位为左闭右开 ``[min, next_min)``，所以中间档上界展示为 ``next_min - 1``
    （整数档位）或 ``next_min``（带小数档位，避免编造 ``.99`` 之类边界）。
    第一档（无下界含义）用「低于 next_min」，最高档用「min 以上」——2026-12-04
    用户口径：规则表去掉「$0 起」，最高档不再用 ``50,000+``。
    """

    ui = tier_label_locale(locale)
    tiers = _sorted_tiers(program)
    if not tiers:
        return "—"
    matched_index = None
    for index, tier in enumerate(tiers):
        if Decimal(amount) >= Decimal(str(tier["min"])):
            matched_index = index
    if matched_index is None:
        return "—"
    matched = tiers[matched_index]
    rate_value = Decimal(str(matched.get("rate") or 0)) if rate is None else Decimal(str(rate))
    minimum = Decimal(str(matched["min"]))
    if matched_index == 0 and len(tiers) > 1:
        next_min = _tier_amount_text(Decimal(str(tiers[1]["min"])))
        interval = f"Below {next_min}" if ui == "en" else f"低于 {next_min}"
    elif matched_index + 1 >= len(tiers):
        interval = (
            f"{_tier_amount_text(minimum)} and above"
            if ui == "en"
            else f"{_tier_amount_text(minimum)} 以上"
        )
    else:
        next_min = Decimal(str(tiers[matched_index + 1]["min"]))
        upper = next_min - Decimal("1") if next_min == next_min.to_integral_value() else next_min
        interval = f"{_tier_amount_text(minimum)}–{_tier_amount_text(upper)}"
    return f"{interval} · {rate_text(rate_value)}%"


def commission_state_label(state: str) -> str:
    """三端统一状态文案（模型里 PAID 是「已到账」，返佣页按业务叫「已发放」）。"""

    return {
        ReferralCommission.State.ACCRUING: "累计中",
        ReferralCommission.State.PENDING_CALC: "待核算",
        ReferralCommission.State.PENDING_PAY: "待发放",
        ReferralCommission.State.PAID: "已发放",
    }.get(state, state)


def _month_bounds(period: str) -> tuple:
    year, month = (int(part) for part in period.split("-"))
    start = timezone.make_aware(datetime(year, month, 1))
    if month == 12:
        end = timezone.make_aware(datetime(year + 1, 1, 1))
    else:
        end = timezone.make_aware(datetime(year, month + 1, 1))
    return start, end


def previous_period(now=None) -> str:
    now = now or timezone.localtime()
    year, month = now.year, now.month
    if month == 1:
        return f"{year - 1}-12"
    return f"{year}-{month - 1:02d}"


def current_period(now=None) -> str:
    now = now or timezone.localtime()
    return f"{now.year}-{now.month:02d}"


def _cents(value) -> Decimal:
    """金额统一 2 位小数（四舍五入，不用 float）。"""

    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _referral_valid_in_period(referral, period: str, program: ReferralProgram) -> bool:
    """有效月数：自被邀请商家入驻月起算，超过 ``valid_months`` 不再计佣。"""

    _, end = _month_bounds(period)
    if referral.referee.created_at >= end:
        return False
    joined = timezone.localtime(referral.referee.created_at)
    months = (int(period[:4]) - joined.year) * 12 + (int(period[5:7]) - joined.month)
    return months < program.valid_months


def _completed_orders_queryset(merchant_ids, start, end):
    """计佣口径：被邀请商家已【完成】且 ``settled_at`` 落在目标月的订单。"""

    return MerchantOrder.objects.filter(
        merchant_id__in=list(merchant_ids),
        status=MerchantOrder.Status.COMPLETED,
        settled_at__isnull=False,
        settled_at__gte=start,
        settled_at__lt=end,
    )


def _accrual_payload(period: str, total, order_count: int, program: ReferralProgram) -> dict:
    total = _cents(total)
    rate = resolve_tier_rate(program, total) if total > 0 else Decimal("0")
    amount = _cents(total * rate / Decimal("100")) if rate > 0 else Decimal("0.00")
    return {
        "period": period,
        "total": total,
        "rate": rate,
        "amount": amount,
        "order_count": order_count or 0,
        "tier_label": tier_label_for_amount(program, total, rate=rate) if total > 0 else "—",
    }


def compute_referral_accrual(
    referral, period: str | None = None, *, program: ReferralProgram | None = None, now=None
) -> dict:
    """单个 (被邀请商家, 月份) 的累计口径 —— 实时累计与月末核算共用。"""

    period = period or current_period(now)
    program = program or ReferralProgram.load()
    start, end = _month_bounds(period)
    aggregate = _completed_orders_queryset([referral.referee_id], start, end).aggregate(
        total=Sum("items_total"), count=Count("pk")
    )
    return _accrual_payload(period, aggregate["total"], aggregate["count"], program)


def _apply_accrual(referral, accrual: dict, *, close: bool = False) -> ReferralCommission | None:
    """把一份累计口径落到唯一一条 (referral, period) 记录上。

    - ``close=False``（实时累计）：只维护 ACCRUING，绝不动 PENDING_PAY / PAID；
    - ``close=True``（月末核算）：未发放记录统一置 PENDING_PAY 并刷新金额，已 PAID 原样返回；
    - 金额为 0 不建新记录；已存在的 0 元未发放记录直接删掉（没有累计金额就没有返佣，
      避免管理端出现「待发放 ¥0」却点不动【发放】）；已 PAID 永远不动。
    """

    now = timezone.now()
    with transaction.atomic():
        MerchantReferral.objects.select_for_update().get(pk=referral.pk)
        row = (
            ReferralCommission.objects.select_for_update()
            .filter(referral=referral, period=accrual["period"])
            .first()
        )
        if row is not None and row.state == ReferralCommission.State.PAID:
            return row
        if row is not None and row.state == ReferralCommission.State.PENDING_PAY and not close:
            return row
        if accrual["order_count"] <= 0 or accrual["amount"] <= 0:
            if row is not None:
                # 0 元不可发放：未发放记录直接清理（保留 PAID 历史）。
                row.delete()
            return None
        if row is None:
            row = ReferralCommission(
                referral=referral,
                period=accrual["period"],
                state=ReferralCommission.State.ACCRUING,
            )
        row.shipped_amount = accrual["total"]
        row.rate = accrual["rate"]
        row.amount = accrual["amount"]
        if close:
            row.state = ReferralCommission.State.PENDING_PAY
            row.calculated_at = now
        row.save()
        return row


def refresh_referral_accrual(
    referral, period: str | None = None, *, program: ReferralProgram | None = None, now=None
):
    """刷新单个 (referral, period) 的 ACCRUING 记录（月末/已发放记录不动）。"""

    period = period or current_period(now)
    program = program or ReferralProgram.load()
    if not _referral_valid_in_period(referral, period, program):
        return None
    accrual = compute_referral_accrual(referral, period, program=program)
    return _apply_accrual(referral, accrual, close=False)


def refresh_current_accruals(*, referrer=None, referee=None, now=None) -> list:
    """实时累计入口：一次性聚合所有被邀请商家当月订单，再逐个 upsert。

    供订单完成、商家端/管理端读路径与定时任务调用；无 N+1。
    """

    period = current_period(now)
    program = ReferralProgram.load()
    start, end = _month_bounds(period)
    queryset = MerchantReferral.objects.select_related("referrer", "referee")
    if referrer is not None:
        queryset = queryset.filter(referrer=referrer)
    if referee is not None:
        queryset = queryset.filter(referee=referee)
    referrals = [row for row in queryset if _referral_valid_in_period(row, period, program)]
    if not referrals:
        return []
    totals = {
        row["merchant_id"]: row
        for row in _completed_orders_queryset(
            [referral.referee_id for referral in referrals], start, end
        )
        .values("merchant_id")
        .annotate(total=Sum("items_total"), count=Count("pk"))
    }
    rows = []
    for referral in referrals:
        data = totals.get(referral.referee_id) or {"total": 0, "count": 0}
        accrual = _accrual_payload(period, data["total"], data["count"], program)
        row = _apply_accrual(referral, accrual, close=False)
        if row is not None:
            rows.append(row)
    return rows


def sync_referral_accrual_for_order(merchant_order, *, now=None):
    """订单完成后的实时补入（best-effort：返佣失败不回滚订单结算）。"""

    referral = MerchantReferral.objects.filter(referee_id=merchant_order.merchant_id).first()
    if referral is None:
        return None
    return refresh_referral_accrual(referral, now=now)


def _safe_refresh_referral(merchant_order) -> None:
    """结算事务提交后再刷新 A 的当月累计；失败只记日志，不污染订单。"""

    try:
        sync_referral_accrual_for_order(merchant_order)
    except Exception:  # 返佣是附加账务，绝不能把已完成订单回滚
        logger.exception("referral accrual refresh failed: %s", merchant_order.public_id)


def recalculate_commission(commission: ReferralCommission, *, apply: bool = False) -> dict:
    """存量记录按新口径就地重算（保留记录与 public_id，状态不动）。

    只给一次性迁移脚本用：不校验有效月数（历史记录已经存在就重算），
    也不改 state / paid_at / wallet_entry。
    """

    accrual = compute_referral_accrual(commission.referral, commission.period)
    before = {
        "shipped_amount": str(commission.shipped_amount),
        "rate": str(commission.rate),
        "amount": str(commission.amount),
    }
    after = {
        "shipped_amount": str(accrual["total"]),
        "rate": str(accrual["rate"]),
        "amount": str(accrual["amount"]),
        "order_count": accrual["order_count"],
        "tier_label": accrual["tier_label"],
    }
    if apply:
        commission.shipped_amount = accrual["total"]
        commission.rate = accrual["rate"]
        commission.amount = accrual["amount"]
        commission.save(update_fields=["shipped_amount", "rate", "amount", "updated_at"])
    return {"before": before, "after": after}


def preview_commissions(period: str, *, merchant_filter=None) -> list:
    """核算预演（不写库）：返回目标月每笔应生成的返佣口径。"""

    program = ReferralProgram.load()
    start, end = _month_bounds(period)
    queryset = MerchantReferral.objects.select_related("referrer", "referee")
    if merchant_filter is not None:
        queryset = queryset.filter(referee=merchant_filter)
    referrals = [row for row in queryset if _referral_valid_in_period(row, period, program)]
    if not referrals:
        return []
    totals = {
        row["merchant_id"]: row
        for row in _completed_orders_queryset(
            [referral.referee_id for referral in referrals], start, end
        )
        .values("merchant_id")
        .annotate(total=Sum("items_total"), count=Count("pk"))
    }
    preview = []
    for referral in referrals:
        data = totals.get(referral.referee_id) or {"total": 0, "count": 0}
        accrual = _accrual_payload(period, data["total"], data["count"], program)
        if accrual["amount"] <= 0 or accrual["order_count"] <= 0:
            continue
        preview.append(
            {
                "referral_id": referral.pk,
                "referrer": referral.referrer.display_name,
                "referee": referral.referee.display_name,
                "period": period,
                "shipped_amount": str(accrual["total"]),
                "rate": str(accrual["rate"]),
                "amount": str(accrual["amount"]),
                "order_count": accrual["order_count"],
                "tier_label": accrual["tier_label"],
            }
        )
    return preview


def calculate_commissions(period: str, *, merchant_filter=None) -> list:
    """核算某月返佣：把未发放记录置「待发放」，绝不直接入钱包。

    2026-12-04 推荐返佣细则（docs/25-推荐返佣活动细则.md）：
    基数 = 被邀请商家当月【已完成】订单的 ``items_total`` 合计（归月按
    ``settled_at``），不是成本价、不是发货时间。幂等；已 PAID 的记录不动。
    """

    program = ReferralProgram.load()
    start, end = _month_bounds(period)
    queryset = MerchantReferral.objects.select_related("referrer", "referee")
    if merchant_filter is not None:
        queryset = queryset.filter(referee=merchant_filter)
    referrals = [row for row in queryset if _referral_valid_in_period(row, period, program)]
    if not referrals:
        return []
    totals = {
        row["merchant_id"]: row
        for row in _completed_orders_queryset(
            [referral.referee_id for referral in referrals], start, end
        )
        .values("merchant_id")
        .annotate(total=Sum("items_total"), count=Count("pk"))
    }
    created = []
    for referral in referrals:
        data = totals.get(referral.referee_id) or {"total": 0, "count": 0}
        accrual = _accrual_payload(period, data["total"], data["count"], program)
        commission = _apply_accrual(referral, accrual, close=True)
        if commission is not None and commission.state == ReferralCommission.State.PENDING_PAY:
            created.append(commission)
    return created


def commission_tier_label(
    commission: ReferralCommission, program: ReferralProgram | None = None, *, locale: str = "zh"
) -> str:
    """记录展示用档位标签：按发放快照 ``rate`` + 当前规则区间。

    规则已改过（命中档位比例与快照不一致）时只展示比例，避免把旧快照说错。
    ``locale`` 只影响档位区间文案（中文 / 英文），默认中文（管理端口径）。
    """

    program = program or ReferralProgram.load()
    rate = Decimal(str(commission.rate or "0"))
    amount = Decimal(str(commission.shipped_amount or "0"))
    if rate <= 0:
        return "—"
    tier = resolve_tier(program, amount)
    if tier is not None and Decimal(str(tier.get("rate") or 0)) == rate:
        return tier_label_for_amount(program, amount, rate=rate, locale=locale)
    return f"{rate_text(rate)}%"


def order_detail_row(order: MerchantOrder, rate: Decimal) -> dict:
    """订单级明细一行：贡献金额 = 该笔订单金额 × 记录当前费率。"""

    items_total = _cents(order.items_total)
    rate = Decimal(str(rate or "0"))
    contribution = _cents(items_total * rate / Decimal("100")) if rate > 0 else Decimal("0.00")
    return {
        "order_public_id": order.public_id,
        "settled_at": iso_platform(order.settled_at),
        "items_total": str(items_total),
        "rate": rate_text(rate),
        "contribution": str(contribution),
        "status": order.status,
    }


def completed_orders_by_period(merchant_ids, periods) -> dict:
    """一次查询取回多个商家、多个月份的已完成订单，按 (period, merchant_id) 分组。"""

    periods = sorted({period for period in periods if period})
    if not periods or not merchant_ids:
        return {}
    condition = Q()
    for period in periods:
        start, end = _month_bounds(period)
        condition |= Q(settled_at__gte=start, settled_at__lt=end)
    rows = (
        MerchantOrder.objects.filter(
            merchant_id__in=list(set(merchant_ids)),
            status=MerchantOrder.Status.COMPLETED,
            settled_at__isnull=False,
        )
        .filter(condition)
        .order_by("settled_at", "pk")
    )
    grouped: dict = {}
    for order in rows:
        period = timezone.localtime(order.settled_at).strftime("%Y-%m")
        grouped.setdefault((period, order.merchant_id), []).append(order)
    return grouped


def completed_order_counts_by_period(merchant_ids, periods) -> dict:
    """按月聚合已完成订单数：``{(period, merchant_id): count}``，按月份批量查。"""

    counts: dict = {}
    merchant_ids = list(set(merchant_ids))
    if not merchant_ids:
        return counts
    for period in sorted({period for period in periods if period}):
        start, end = _month_bounds(period)
        rows = (
            _completed_orders_queryset(merchant_ids, start, end)
            .values("merchant_id")
            .annotate(count=Count("pk"))
        )
        for row in rows:
            counts[(period, row["merchant_id"])] = row["count"]
    return counts


def pay_commission(commission: ReferralCommission, *, actor=None):
    """客服确认发放：加推荐商家钱包 + 生成推荐返佣明细，幂等。"""

    with transaction.atomic():
        locked = (
            ReferralCommission.objects.select_for_update()
            .select_related("referral__referrer")
            .get(pk=commission.pk)
        )
        if locked.state == ReferralCommission.State.PAID:
            return locked
        if locked.state != ReferralCommission.State.PENDING_PAY:
            raise MerchantOpsError("COMMISSION_NOT_PAYABLE", "该返佣尚未核算完成。")

        entry = record_wallet_entry(
            merchant_id=locked.referral.referrer_id,
            kind=MerchantWalletEntry.Kind.REFERRAL_COMMISSION,
            amount=money(locked.amount),
            note=f"推荐返佣 {locked.period}",
            idempotency_key=f"commission:{locked.public_id}",
            actor=actor,
        )
        locked.state = ReferralCommission.State.PAID
        locked.paid_at = timezone.now()
        locked.paid_by = actor
        locked.wallet_entry = entry
        locked.save(update_fields=["state", "paid_at", "paid_by", "wallet_entry", "updated_at"])
        return locked


# --------------------------------------------------------------------------
# 售后
# --------------------------------------------------------------------------


def append_after_sale_event(
    after_sale: AfterSale, *, actor_type, action, content="", actor_label=""
):
    return AfterSaleEvent.objects.create(
        after_sale=after_sale,
        actor=actor_type,
        actor_label=actor_label,
        action=action,
        content=content,
    )


def touch_merchant_online(merchant: Merchant) -> None:
    Merchant.objects.filter(pk=merchant.pk).update(last_online_at=timezone.now())


def _day_start(value) -> datetime:
    return timezone.make_aware(datetime.combine(value, time.min))


# --------------------------------------------------------------------------
# 钱包密码与提现申请（商家端 M05）
# --------------------------------------------------------------------------

WITHDRAWAL_CHAIN_ADDRESS_MAX = 1000
WALLET_PASSWORD_MAX_FAILURES = 5
WALLET_PASSWORD_LOCK_MINUTES = 15


def _validate_wallet_password_format(raw) -> str:
    value = str(raw or "").strip()
    if len(value) != 6 or not value.isdigit():
        raise MerchantOpsError("WALLET_PASSWORD_FORMAT", "钱包密码必须是 6 位数字。")
    return value


def set_wallet_password(
    merchant: Merchant, *, new_password, confirm_password, old_password=None
) -> Merchant:
    """设置/修改 6 位数字钱包密码。已设置过时必须校验旧密码。"""

    from django.contrib.auth.hashers import check_password, make_password

    new_value = _validate_wallet_password_format(new_password)
    if str(confirm_password or "").strip() != new_value:
        raise MerchantOpsError("WALLET_PASSWORD_MISMATCH", "两次输入的钱包密码不一致。")

    with transaction.atomic():
        locked = _lock_merchant(merchant.pk)
        if locked.wallet_password_hash:
            if not old_password or not check_password(
                str(old_password).strip(), locked.wallet_password_hash
            ):
                raise MerchantOpsError("WALLET_PASSWORD_OLD_INVALID", "当前钱包密码不正确。")
        locked.wallet_password_hash = make_password(new_value)
        locked.wallet_password_failures = 0
        locked.wallet_password_locked_until = None
        locked.save(
            update_fields=[
                "wallet_password_hash",
                "wallet_password_failures",
                "wallet_password_locked_until",
                "updated_at",
            ]
        )
        return locked


def verify_wallet_password(merchant: Merchant, raw) -> None:
    """校验钱包密码。连续 5 次错误锁定 15 分钟。

    失败计数必须先提交再抛错：如果把 raise 放在 atomic 块里，异常会把
    「+1 次失败」一起回滚，锁定逻辑永远不生效（这个坑踩过一次）。
    """

    from datetime import timedelta

    from django.contrib.auth.hashers import check_password

    value = str(raw or "").strip()
    now = timezone.now()

    outcome = None
    remaining = 0
    lock_minutes = 0

    with transaction.atomic():
        locked = _lock_merchant(merchant.pk)
        # 未设置密码优先提示「去设置」，比空输入提示更有指引性。
        if not locked.wallet_password_hash:
            raise MerchantOpsError(
                "WALLET_PASSWORD_NOT_SET", "尚未设置钱包密码，请先设置后再提现。"
            )
        if not value:
            raise MerchantOpsError("WALLET_PASSWORD_REQUIRED", "请输入钱包密码。")
        if locked.wallet_password_locked_until and locked.wallet_password_locked_until > now:
            raise MerchantOpsError(
                "WALLET_PASSWORD_LOCKED",
                "密码错误次数过多，请稍后再试。",
            )
        if not check_password(value, locked.wallet_password_hash):
            failures = locked.wallet_password_failures + 1
            if failures >= WALLET_PASSWORD_MAX_FAILURES:
                locked.wallet_password_failures = 0
                locked.wallet_password_locked_until = now + timedelta(
                    minutes=WALLET_PASSWORD_LOCK_MINUTES
                )
                outcome = "LOCKED"
                lock_minutes = WALLET_PASSWORD_LOCK_MINUTES
            else:
                locked.wallet_password_failures = failures
                outcome = "INVALID"
                remaining = WALLET_PASSWORD_MAX_FAILURES - failures
            locked.save(
                update_fields=[
                    "wallet_password_failures",
                    "wallet_password_locked_until",
                    "updated_at",
                ]
            )
        elif locked.wallet_password_failures or locked.wallet_password_locked_until:
            locked.wallet_password_failures = 0
            locked.wallet_password_locked_until = None
            locked.save(
                update_fields=[
                    "wallet_password_failures",
                    "wallet_password_locked_until",
                    "updated_at",
                ]
            )

    if outcome == "LOCKED":
        raise MerchantOpsError(
            "WALLET_PASSWORD_LOCKED",
            f"密码错误次数过多，已锁定 {lock_minutes} 分钟。",
        )
    if outcome == "INVALID":
        raise MerchantOpsError(
            "WALLET_PASSWORD_INVALID", f"钱包密码不正确，还可尝试 {remaining} 次。"
        )
    merchant.wallet_password_failures = 0
    merchant.wallet_password_locked_until = None


def request_withdrawal(
    merchant: Merchant,
    *,
    method: str,
    amount,
    wallet_password,
    bank: dict | None = None,
    chain: dict | None = None,
    actor=None,
) -> MerchantWithdrawal:
    """创建提现申请：校验店铺状态 → 校验银行卡号 → 校验密码 → 占用可用余额 → 待审核。

    05 A2-02 / S-18：商家处于封店状态（``onboarding_status=SUSPENDED``）时拒绝
    申请（后端强校验，不能只靠前端禁用按钮；入口处 + 事务内加锁后各核一次）；
    封店前已提交的提现不受影响（其审核 / 转账 / 打回流程照常走完）。

    S-19（2026-12-02）：银行卡号只要求「纯数字 + 1–30 位」，提交前去掉空格。
    """

    # 先按原始输入判断小数位：money() 会先把金额量化到 4 位，
    # 之后再看 exponent 永远是 -4，会把所有合法金额都判成精度超限。
    from decimal import Decimal, InvalidOperation

    if merchant.onboarding_status == Merchant.OnboardingStatus.SUSPENDED:
        # 放在钱包密码校验之前：避免商家先被密码错误计数牵连。
        raise MerchantOpsError(
            "MERCHANT_SUSPENDED",
            "您当前店铺状态是已封店，无法提现！",
        )

    try:
        parsed = Decimal(str(amount).strip())
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise MerchantOpsError("WITHDRAWAL_AMOUNT_INVALID", "提现金额格式不正确。") from exc
    if parsed <= 0:
        raise MerchantOpsError("WITHDRAWAL_AMOUNT_INVALID", "提现金额必须大于 0。")
    if -parsed.as_tuple().exponent > 2:
        raise MerchantOpsError("WITHDRAWAL_AMOUNT_PRECISION", "提现金额最多保留 2 位小数。")
    value = money(parsed)

    if method == MerchantWithdrawal.Method.BANK:
        # S-19（2026-12-02 拍板）：银行卡号只校验「纯数字 + 长度 1–30」。
        # 提交前**去掉所有空格**（含全角空格与分组空格），用户可任意分组输入；
        # 原「必须 16–19 位 / 空格分组」一类限制一律去掉（此前前端写死 12–22 位）。
        # 其余字段（银行名称、姓名、支行名称、支行编号）沿用迭代02 口径：
        # 不做格式校验，原样存档。
        bank = dict(bank or {})
        account = str(bank.get("account") or "")
        account = account.replace(" ", "").replace("\u3000", "").replace("\t", "").strip()
        if not account:
            raise MerchantOpsError("WITHDRAWAL_BANK_ACCOUNT_REQUIRED", "请填写银行卡号。")
        if not (account.isascii() and account.isdigit()):
            raise MerchantOpsError(
                "WITHDRAWAL_BANK_ACCOUNT_INVALID", "银行卡号只能包含数字，请勿输入字母或符号。"
            )
        if len(account) > 30:
            raise MerchantOpsError("WITHDRAWAL_BANK_ACCOUNT_INVALID", "银行卡号最多 30 位数字。")
        bank["account"] = account
        chain = {}
    elif method == MerchantWithdrawal.Method.CHAIN:
        # 2026-12-02（用户拍板）：链上转账地址**不校验格式**（不认 BTC/ETH/TRC/ERC 形态），
        # 允许任意文本，只做「非空 + 不超过 1000 字符」两件事；内部空格原样保留。
        chain = dict(chain or {})
        chain["coin"] = str(chain.get("coin") or "").strip()
        chain["network"] = str(chain.get("network") or "").strip()
        address = str(chain.get("address") or "").strip()
        if not address:
            raise MerchantOpsError("WITHDRAWAL_CHAIN_ADDRESS_REQUIRED", "请填写收款钱包地址。")
        if len(address) > WITHDRAWAL_CHAIN_ADDRESS_MAX:
            raise MerchantOpsError(
                "WITHDRAWAL_CHAIN_ADDRESS_TOO_LONG",
                f"钱包地址最多 {WITHDRAWAL_CHAIN_ADDRESS_MAX} 个字符。",
            )
        chain["address"] = address
        bank = {}
    else:
        raise MerchantOpsError("WITHDRAWAL_METHOD_INVALID", "请选择提现方式。")

    verify_wallet_password(merchant, wallet_password)

    with transaction.atomic():
        locked = _lock_merchant(merchant.pk)
        # S-18（2026-12-02）：封店商家不得提现——除了函数入口那次判断，
        # 事务内用**加锁后的最新状态**再核一次，堵住「前端放开按钮 + 审核期间
        # 被封店」的时间差，避免资金漏洞（后端强校验，不依赖前端置灰）。
        if locked.onboarding_status == Merchant.OnboardingStatus.SUSPENDED:
            raise MerchantOpsError(
                "MERCHANT_SUSPENDED",
                "您当前店铺状态是已封店，无法提现！",
            )
        if value > locked.wallet_balance:
            raise MerchantOpsError("INSUFFICIENT_WALLET_BALANCE", "提现金额超过可用余额。")
        withdrawal = MerchantWithdrawal.objects.create(
            merchant=locked,
            method=method,
            currency=locked.currency,
            amount=value,
            bank_name=str((bank or {}).get("name", "")).strip()[:120],
            bank_account=str((bank or {}).get("account", "")).replace(" ", "")[:64],
            bank_holder=str((bank or {}).get("holder", "")).strip()[:120],
            bank_branch=str((bank or {}).get("branch", "")).strip()[:160],
            bank_code=str((bank or {}).get("code", "")).strip()[:40],
            coin=str((chain or {}).get("coin", "")).strip()[:8],
            network=str((chain or {}).get("network", "")).strip()[:16],
            chain_address=str((chain or {}).get("address", "")).strip()[
                :WITHDRAWAL_CHAIN_ADDRESS_MAX
            ],
        )
        reserve_withdrawal(locked, withdrawal=withdrawal, actor=actor)
        return withdrawal
