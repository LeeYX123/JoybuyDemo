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
