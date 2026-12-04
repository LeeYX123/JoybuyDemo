"""商家端「整批上架」的可复用实现（2026-11-29 多规格一致化）。

商家端 ``POST /api/v1/merchant/listings`` 与管理端
``POST /api/v1/admin/merchant-listings/<spu>/actions``（action=list）必须是同一套
口径：一个 SPU 的全部 ACTIVE 规格一起建/复活 Offer、平台已下架的规格跳过并回报
原因、成本价按 ``compute_listing_cost`` 快照。把实现放在服务层，两边都调用它，
避免「管理端代上架」和「商家自己上架」出现两套价格/跳过规则。

这里不做权限判定（商家端由 ``MerchantAPIView`` 负责，管理端由
``StaffRbacPermission`` 负责），只做业务校验 + 落库。

定价：逐 SKU 走 ``spec_base_prices``（内部最终兜底为 AGENTS.md「定价铁律」的
``catalog.pricing.resolve_listing_price``，即 ``variant_price`` 优先、为空才用
``retail_price``），成交价/划线价 = 该规格基价；成本走 ``catalog.pricing.
resolve_listing_cost``——商家 = ``ceil(基价 × (1 − 折扣))``，**自营恒为 None**
（2026-12-04 成本铁律：平台成本不入系统）。
"""

from django.db import transaction
from django.utils import timezone

from accounts_staff.api_exceptions import StaffApiError
from audit.services import record_audit
from catalog.models import Spu
from catalog.pricing import resolve_listing_cost
from merchant_ops.services import spec_base_prices
from merchants.models import Merchant
from merchants.services import discount_missing
from offers.models import Market, Offer

DEFAULT_MARKET_CODE = "GB"


def default_market() -> Market:
    market = (
        Market.objects.select_related("default_currency")
        .filter(code=DEFAULT_MARKET_CODE, is_active=True)
        .first()
    )
    if market is None:
        raise StaffApiError(
            business_code="MARKET_UNAVAILABLE",
            message="默认市场未配置，暂时无法上架。",
            status_code=400,
        )
    return market


def list_spu_for_merchant(merchant, spu, *, request=None, actor=None, market=None):
    """为该商家整批上架一个 SPU 的全部可售规格。

    返回 ``(listed_offers, skipped)``：

    - ``listed_offers``：本次真正新建 / 复活的 ``Offer``（已 ACTIVE）；
    - ``skipped``：``[{"sku_id": <Sku.public_id>, "reason": ...}]``，
      ``ALREADY_LISTED`` = 本店该规格已在售（幂等跳过），
      ``REMOVED_BY_PLATFORM`` = 平台已下架（商家/管理端都不能绕过）。

    业务校验与商家端接口完全一致（接单中、SPU 在售、零售价、成本价、有可售规格）。
    审计日志只在传了 ``request`` 与 ``actor`` 时写：脚本/内部调用不需要伪造请求。
    """

    if merchant.onboarding_status == Merchant.OnboardingStatus.SUSPENDED:
        # 文档 04 M06：封店后可继续发货，但新增上架 / 批量上架 / 商品池 publish
        # 一律拒绝。已在售商品保持不动（不强制下架）。
        raise StaffApiError(
            business_code="MERCHANT_SUSPENDED",
            message="店铺已封店，请联系平台。",
            status_code=400,
        )

    if not merchant.can_operate:
        # 迭代02：未缴保证金给出明确提示，卡在上架流程直到缴纳完成。
        if merchant.deposit_enabled and not merchant.deposit_initial_paid:
            raise StaffApiError(
                business_code="DEPOSIT_NOT_PAID",
                message="您当前未缴纳保证金，缴纳完成后才能上架商品。",
                status_code=400,
            )
        raise StaffApiError(
            business_code="MERCHANT_NOT_OPERABLE",
            message="当前店铺不是接单中，不能上架商品。",
            status_code=400,
        )

    # 文档 04 M05：存量折扣为 NULL（或 ≤ 0）的商家先补录折扣才允许新增上架。
    # 只拦新增上架，在售商品不动；补录入口 = 管理端「商家管理 → 编辑商家」。
    if discount_missing(merchant):
        raise StaffApiError(
            business_code="MERCHANT_DISCOUNT_REQUIRED",
            message="该商家尚未补录折扣，请先在编辑商家页补充折扣后再上架。",
            status_code=400,
        )

    if spu.status != Spu.Status.ACTIVE:
        raise StaffApiError(
            business_code="PRODUCT_NOT_AVAILABLE",
            message="该商品已下架，不能上架到店铺。",
            status_code=400,
        )
    # S09 + S12（2026-11-29）：未分类商品不能在商家端上架（前端已过滤，这里兜底拦截）。
    # 类目唯一来源是 `Spu.merchant_category`（平台类目树根），空值即未分类，
    # 不允许「映射不到就归到默认类目」的隐式兜底。
    if not (spu.merchant_category or "").strip():
        raise StaffApiError(
            business_code="PRODUCT_UNCATEGORIZED",
            message="该商品尚未归类，暂不能上架，请联系平台客服处理。",
            status_code=400,
        )
    if spu.retail_price is None:
        raise StaffApiError(
            business_code="PRODUCT_PRICE_MISSING",
            message="商品缺少零售价，暂不能上架。",
            status_code=400,
        )
    if spu.cost_price is not None and spu.retail_price < spu.cost_price:
        raise StaffApiError(
            business_code="PRODUCT_PRICE_INVALID",
            message="商品零售价低于成本价，不能上架。",
            status_code=400,
        )
    # 成本价 = 向上取整(该规格零售价 × (1 − 商家折扣%))；未设置折扣 = 零售价。
    # 2026-12-01 规格级口径：基价不再是 SPU 零售价，而是逐 SKU 的
    # ``spec_base_price``（2026-12-04 起：``sku.variant_price`` 源站规格价 →
    # 自营 ACTIVE 价 → 最低 ACTIVE 价 → SPU 兜底），
    # 多规格商品上架后各规格各价（用户报的「所有规格同价」P0 就出在这里）。
    # 2026-12-04 成本铁律：自营（平台）报价成本恒为 None，不再写公式成本。
    active_skus = list(spu.skus.filter(status="ACTIVE").order_by("pk"))
    if not active_skus:
        raise StaffApiError(
            business_code="PRODUCT_SKU_MISSING",
            message="该商品没有可售规格，不能上架。",
            status_code=400,
        )
    base_prices = spec_base_prices(active_skus, spu=spu)
    listing_costs = {}
    for sku in active_skus:
        base = base_prices.get(sku.pk)
        if base is None:
            # 成本可能合法地为 None（自营），所以「算不算得出价」看基价。
            raise StaffApiError(
                business_code="PRODUCT_PRICE_MISSING",
                message="商品缺少零售价，暂不能上架。",
                status_code=400,
            )
        listing_costs[sku.pk] = (base, resolve_listing_cost(merchant, sku, base, spu=spu))

    market = market or default_market()
    listed_offers: list[Offer] = []
    skipped: list[dict] = []
    with transaction.atomic():
        # 锁住本店该 SPU 的既有关系，避免并发双请求各建一条（唯一约束兜底）。
        existing_by_sku = {
            offer.sku_id: offer
            for offer in Offer.objects.select_for_update().filter(
                merchant=merchant,
                sku_id__in=[sku.pk for sku in active_skus],
                market=market,
                currency=market.default_currency,
            )
        }
        for sku in active_skus:
            existing = existing_by_sku.get(sku.pk)
            base_price, spec_cost = listing_costs[sku.pk]
            if existing is not None and existing.removed_by_platform:
                # 平台下架的规格商家不能自行复活，只回报原因，不中断整批上架。
                skipped.append({"sku_id": str(sku.public_id), "reason": "REMOVED_BY_PLATFORM"})
                continue
            if existing is not None and existing.status == Offer.Status.ACTIVE:
                # 幂等：重复上架只跳过已在本店在售的规格，不再 409 整个请求。
                skipped.append({"sku_id": str(sku.public_id), "reason": "ALREADY_LISTED"})
                continue
            if existing is not None:
                # 商家侧下架后再上架（历史自助下架 / 管理端整批下架 / 平台整品上架
                # 解除封锁）：复用原关系，保留历史流水，不新建一行。
                # **2026-12-04 用户口径（废止 C4「恢复不改价」）**：复活一律按
                # 当前规格零售价重算 ``current_price`` / ``list_price``，成本按
                # ``ceil(价 × (1−折扣))`` 重算（自营恒 NULL），不再沿用旧快照价。
                # **注意**：``removed_by_platform=True``（规格级平台下架）在上面的
                # 分支已拒绝，商家不能绕过规格级封锁；整品上架只会清标记，正常
                # 情况下这里命中不到平台下架的行。
                from catalog.pricing import resolve_listing_price

                current_price = resolve_listing_price(sku, spu=spu)
                if current_price is None:
                    raise StaffApiError(
                        business_code="PRODUCT_PRICE_MISSING",
                        message="商品缺少零售价，暂不能上架。",
                        status_code=400,
                    )
                existing.status = Offer.Status.ACTIVE
                existing.removed_at = None
                existing.removed_by_platform = False
                existing.listed_at = timezone.now()
                existing.current_price = current_price
                existing.list_price = current_price
                existing.cost_price = resolve_listing_cost(merchant, sku, current_price, spu=spu)
                existing.save(
                    update_fields=[
                        "status",
                        "removed_at",
                        "removed_by_platform",
                        "listed_at",
                        "current_price",
                        "list_price",
                        "cost_price",
                        "updated_at",
                    ]
                )
                offer = existing
                base_price, spec_cost = existing.current_price, existing.cost_price
            else:
                # 新建报价：成交价/划线价 = 该规格自己的基价（不打折），成本 =
                # 基价 × (1 − 折扣)。多规格商品各规格各价（2026-12-01 口径）。
                offer = Offer.objects.create(
                    merchant=merchant,
                    sku=sku,
                    market=market,
                    currency=market.default_currency,
                    current_price=base_price,
                    list_price=base_price,
                    cost_price=spec_cost,
                    local_inventory=999,
                    source_availability=Offer.SourceAvailability.IN_STOCK,
                    status=Offer.Status.ACTIVE,
                    listed_at=timezone.now(),
                )
            listed_offers.append(offer)
            if request is not None and actor is not None:
                record_audit(
                    request=request,
                    actor=actor,
                    action="MERCHANT_PRODUCT_LISTED",
                    target_type="offer",
                    target_id=str(offer.public_id),
                    reason="",
                    before_state={},
                    after_state={
                        "merchant": str(merchant.public_id),
                        "product": str(spu.public_id),
                        "sku": str(sku.public_id),
                        "cost": str(spec_cost),
                        "price": str(base_price),
                    },
                    tenant_type="MERCHANT",
                    tenant_id=str(merchant.public_id),
                )
    return listed_offers, skipped
