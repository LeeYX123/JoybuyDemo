"""定价口径的**唯一出口**（AGENTS.md「定价铁律 2026-12-04」）。

铁律（用户 2026-12-04 明确要求，**变更只能由用户主动提出**）：

    报价价 = 该 SKU 的变体价（``Sku.variant_price``）；为空才回退
    ``Spu.retail_price``。

适用范围：所有生成/更新报价价的路径——商家上架、整品 publish、
``_activate_offers_on_publish``、自营报价补齐、``reprice_offers_per_spec``，
以及未来新增的任何定价入口。**禁止**各处自行写 ``spu.retail_price`` 当报价价。

背景：2026-11-30 自营补价与 12-01 ``reprice_offers_per_spec`` 曾用
``retail_price`` 当规格基价，把已抓到的真实变体价全部拉平（Sony BRAVIA
五档 649/799/999/1199/1499 被压成统一 999）。

成本口径（2026-12-04 用户口径，**变更同样只能由用户主动提出**）：

    零售价 = 平台全平台统一售价（按 SKU 变体价）；
    商家 Offer 成本（拿货价）= ceil(该 SKU 零售价 × (1 − 商家折扣率))，
    商家卖出后按「零售价 − 他的成本价」拿利润；
    **自营（平台）Offer 成本恒为 NULL**——平台实际成本内部核算，不入系统。
    买家直接走平台下单时，零售价就是成交价，系统不记平台成本。

唯一出口：``resolve_listing_cost``。禁止各处自行对自营写公式成本
（2026-12-04 之前的 30,528 条自营 ACTIVE 报价都挂着公式成本，已由
``var/self_cost_null_20261204`` 一次性置空）。
"""

from decimal import Decimal


def resolve_listing_price(sku, *, spu=None) -> Decimal | None:
    """该 SKU 的报价价：``variant_price`` 优先，为空回退 ``spu.retail_price``。

    见 AGENTS.md「定价铁律（2026-12-04）」——任何人不得擅自改这条逻辑
    （含"简化/统一口径"），变更只能由用户主动提出。

    ``spu`` 可选传入已取到关系的实例，避免 ``sku.spu`` 触发额外查询；
    两者都没有价格时返回 ``None``（调用方按业务报「缺少零售价」）。
    """

    if sku is None:
        return None
    if sku.variant_price is not None:
        return sku.variant_price
    resolved_spu = spu if spu is not None else getattr(sku, "spu", None)
    return resolved_spu.retail_price if resolved_spu is not None else None


def resolve_listing_cost(merchant, sku, price, *, spu=None) -> Decimal | None:
    """该商家该 SKU 的**上架成本价**（拿货价）；自营恒为 ``None``。

    成本铁律（2026-12-04 用户口径）：自营（平台）报价不入系统成本 → ``None``；
    商家报价成本 = ``ceil(该 SKU 零售价 × (1 − 商家折扣率))``。

    - ``price`` 必须是**该 SKU 自己的零售价**（调用方用
      ``resolve_listing_price(sku, spu=spu)`` 或规格级基价算出），不是
      ``spu.retail_price``——多规格商品按 SPU 价折算会把各规格成本抹平。
    - 折扣语义沿用 ``compute_listing_cost_for_base``（管理端减免百分比，活动
      商品用活动折扣，未设置视为 0%），向上取整到分。
    - 商家未设置折扣时成本 = 零售价（WP-42 既有口径），不是 0。
    - ``price`` 为空返回 ``None``（算不出成本）。``merchant`` 为空返回 ``None``。

    ``spu`` 可选传入已取到关系的实例（只为读 ``is_activity``，避免额外查询）。
    """

    if merchant is None:
        return None

    from merchant_ops.services import compute_listing_cost_for_base  # noqa: PLC0415
    from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: PLC0415

    if merchant.pk == SELF_OPERATED_MERCHANT_ID:
        # 平台成本内部核算，不进系统：自营报价的成本快照永远为 NULL。
        return None

    resolved_spu = spu if spu is not None else getattr(sku, "spu", None)
    is_activity = bool(getattr(resolved_spu, "is_activity", False))
    return compute_listing_cost_for_base(merchant, price, is_activity=is_activity)
