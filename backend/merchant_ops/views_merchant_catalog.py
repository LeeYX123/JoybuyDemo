"""商家端 M03 商品上架中心。

商品池复用 ``catalog.Spu``（全平台商品），店铺商品关系复用 ``offers.Offer``
（merchant × sku × market × currency）。「上架」只是在本店创建或复活一条 Offer，
并把折扣折算后的成本价/零售价快照过去，不复制商品主档。

WP-42（文档 M03 §2，2026-11-10 最终口径）：零售价 = 抓取到的价格原样保留；
成本价按**商家级统一折扣**计算 = 零售价 × (1 - 折扣%)，向上取整到分——折扣是
管理端设置的减免百分比，不改变顾客价；未设置折扣视为减免 0%（成本价 = 零售价）；
活动商品优先用活动折扣。折扣由管理端按商家设置（取代 2026-11-08 的
「平台成本价 × (1 - 折扣%)」口径）。
"""

from django.db import transaction
from django.db.models import Count, Exists, Max, Min, OuterRef, Prefetch, Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from audit.services import record_audit
from catalog.detail_views import _spec_options_payload
from catalog.models import Sku, Spu, SpuTranslation
from merchant_ops.api_utils import money_str, paginate, require
from merchant_ops.localization import pick_title, request_locale
from merchant_ops.merchant_context import MerchantAPIView
from merchant_ops.services import compute_listing_cost
from merchant_ops.views_catalog import (
    _category_payload,
    _detail_summary,
    _primary_images,
    _spu_payload,
    _title_for,
)
from offers.models import Market, Offer

__all__ = ["compute_listing_cost"]

# 文档里的「活动商品」不是真实类目，是商品池上的 is_activity 标记。
ACTIVITY_CATEGORY = "ACTIVITY"
# 与商城详情/搜索保持一致：默认市场 GB。
DEFAULT_MARKET_CODE = "GB"


def merchant_category_items() -> list:
    """12 个固定品类 +「活动商品」筛选（活动商品是标记，不改原品类）。"""
    items = [
        {"id": value, "name": label, "name_en": value}
        for value, label in Spu.MerchantCategory.choices
    ]
    items.append({"id": ACTIVITY_CATEGORY, "name": "活动商品", "name_en": "Activity"})
    return items


def _default_market() -> Market:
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


def _listed_spu_ids(merchant) -> set:
    return set(
        Offer.objects.filter(merchant=merchant, status=Offer.Status.ACTIVE).values_list(
            "sku__spu_id", flat=True
        )
    )


def _listing_payload(offer: Offer, *, image: str = "", locale: str | None = None) -> dict:
    spu = offer.sku.spu
    image_url = image or (spu.image_urls[0] if spu.image_urls else "")
    return {
        "offer_id": str(offer.public_id),
        "product_id": str(spu.public_id),
        "name": _spu_title(spu, locale),
        "category": _category_payload(spu.local_category),
        "merchant_category": spu.merchant_category,
        "merchant_category_label": Spu.merchant_category_label(spu.merchant_category),
        "description": spu.description,
        "image": image_url,
        # 商品卡片真实图（优先 card 派生图，无图空串）；旧 `image` 字段保留兼容。
        "image_url": image_url,
        "cost": money_str(offer.cost_price) if offer.cost_price is not None else None,
        "price": money_str(offer.current_price),
        "status": offer.status,
        "listed_at": offer.listed_at.isoformat() if offer.listed_at else None,
        "removed_at": offer.removed_at.isoformat() if offer.removed_at else None,
        "removed_by_platform": offer.removed_by_platform,
        "activity": spu.is_activity,
    }


def _spu_title(spu: Spu, locale: str | None = None) -> str:
    translations = list(spu.translations.all())
    if locale:
        title = pick_title(translations, locale)
        if title:
            return title
    for code in ("zh-CN", "zh", "en-GB", "en"):
        for translation in translations:
            if translation.locale == code and translation.title:
                return translation.title
    return translations[0].title if translations else f"SPU {str(spu.public_id)[:8]}"


# ---------------------------------------------------------------------------
# 2026-11-29（用户口径）：商家端「商品管理」按商品（SPU）一行展示。
#
# 与购物端店铺页同口径：一套商品一行，规格收进详情抽屉，不再每个 Offer 一行
# （电子星星 iPad Air 7 个规格 = 7 行 → 1 行）。``GET /merchant/listings?group=spu``
# 打开聚合模式；不带 ``group`` 时保持原逐 Offer 行为，旧前端/旧书签不受影响。
#
# 聚合在 SQL 里做（values + annotate），每页查询数与页大小无关：
#   1) COUNT 聚合子查询（分页 total = SPU 数）
#   2) 本页 SPU 聚合
#   3) 本页 SPU 主档（含分类）
#   4) 本页 SPU 翻译标题（prefetch）
#   5) 主图 + 6) card 派生图（_primary_images 内部最多 2 条）
#   7) 本页 SPU 的 ACTIVE SKU 数
#   8) 本页 SPU 在本店的全部 Offer（规格抽屉 + 代表 offer）
# ---------------------------------------------------------------------------
SPU_LISTING_STATUS_LISTED = "LISTED"
SPU_LISTING_STATUS_PARTIAL = "PARTIAL"
SPU_LISTING_STATUS_UNLISTED = "UNLISTED"

VARIANT_STATUS_LISTED = "LISTED"
VARIANT_STATUS_UNLISTED = "UNLISTED"
VARIANT_STATUS_PLATFORM_REMOVED = "PLATFORM_REMOVED"


def _grouped_listing_queryset(request):
    """本店 offer 按 SPU 聚合的 queryset（筛选/搜索语义与逐 Offer 口径一致）。"""

    status = (request.query_params.get("status") or "ACTIVE").upper()
    queryset = Offer.objects.filter(merchant=request.merchant)
    # 迭代02：平台下架整品（SPU INACTIVE）后商家商品中心不可见——与逐 Offer 口径相同。
    if status == "ACTIVE":
        queryset = queryset.filter(sku__spu__status=Spu.Status.ACTIVE)
    query = (request.query_params.get("q") or "").strip()
    if query:
        condition = Q(
            sku__spu_id__in=SpuTranslation.objects.filter(title__icontains=query).values("spu_id")
        )
        try:
            import uuid as uuid_module

            condition |= Q(sku__spu__public_id=uuid_module.UUID(query))
        except ValueError:
            pass
        queryset = queryset.filter(condition)
    category = (request.query_params.get("category") or "").strip()
    if category and category.upper() != "ALL":
        if category.upper() == ACTIVITY_CATEGORY:
            queryset = queryset.filter(sku__spu__is_activity=True)
        else:
            queryset = queryset.filter(sku__spu__merchant_category=category)

    grouped = queryset.values("sku__spu_id").annotate(
        active_count=Count("id", filter=Q(status=Offer.Status.ACTIVE)),
        offer_total=Count("id"),
        price_min=Min("current_price", filter=Q(status=Offer.Status.ACTIVE)),
        price_max=Max("current_price", filter=Q(status=Offer.Status.ACTIVE)),
        any_price_min=Min("current_price"),
        any_price_max=Max("current_price"),
        cost_min=Min("cost_price", filter=Q(status=Offer.Status.ACTIVE)),
        cost_max=Max("cost_price", filter=Q(status=Offer.Status.ACTIVE)),
        first_listed_at=Min("listed_at", filter=Q(status=Offer.Status.ACTIVE)),
    )
    # status 语义按 SPU：ACTIVE=本店至少一个规格在售；INACTIVE=本店全部规格已下架。
    if status == "ACTIVE":
        grouped = grouped.filter(active_count__gt=0)
    elif status == "INACTIVE":
        grouped = grouped.filter(active_count=0)
    return grouped.order_by("-first_listed_at", "-sku__spu_id")


def _spu_offer_variants(merchant, spu_ids: list) -> dict:
    """一次查询取本店在这些 SPU 上的全部 Offer（含已下架/平台下架），按 SPU 分组。"""

    grouped: dict = {}
    if not spu_ids:
        return grouped
    offers = (
        Offer.objects.filter(merchant=merchant, sku__spu_id__in=spu_ids)
        .select_related("sku")
        .only(
            "public_id",
            "status",
            "current_price",
            "cost_price",
            "listed_at",
            "removed_at",
            "removed_by_platform",
            "sku_id",
            "sku__public_id",
            "sku__spu_id",
            "sku__specification",
            "sku__status",
        )
        .order_by("sku__pk")
    )
    for offer in offers:
        grouped.setdefault(offer.sku.spu_id, []).append(offer)
    return grouped


def _variant_payload(offer: Offer) -> dict:
    """规格（SKU）在本店的状态：在售 / 商家已下架 / 平台已下架（不可复活）。"""

    if offer.status == Offer.Status.ACTIVE:
        variant_status = VARIANT_STATUS_LISTED
    elif offer.removed_by_platform:
        variant_status = VARIANT_STATUS_PLATFORM_REMOVED
    else:
        variant_status = VARIANT_STATUS_UNLISTED
    return {
        "offer_id": str(offer.public_id),
        "sku_id": str(offer.sku.public_id),
        "specification": offer.sku.specification or {},
        "price": money_str(offer.current_price),
        "cost": money_str(offer.cost_price) if offer.cost_price is not None else None,
        "status": variant_status,
        "removed_by_platform": offer.removed_by_platform,
        "listed_at": offer.listed_at.isoformat() if offer.listed_at else None,
    }


def _spu_listing_payload(request) -> dict:
    """``?group=spu``：每个商品（SPU）一行，规格收进 ``variants``。"""

    rows, meta = paginate(_grouped_listing_queryset(request), request)
    spu_ids = [row["sku__spu_id"] for row in rows]
    if not spu_ids:
        return {"items": [], **meta}

    spus = {
        spu.pk: spu
        for spu in (
            Spu.objects.filter(pk__in=spu_ids)
            .select_related("local_category")
            .prefetch_related(
                Prefetch(
                    "translations",
                    queryset=SpuTranslation.objects.only("spu_id", "locale", "title"),
                    to_attr="list_translations",
                )
            )
            .only(
                "id",
                "public_id",
                "local_category_id",
                "merchant_category",
                "is_activity",
                "description",
                "image_urls",
                "status",
                "local_category__public_id",
                "local_category__name",
                "local_category__name_zh",
                "local_category__name_en",
                "local_category__path",
            )
        )
    }
    images = _primary_images(spu_ids, prefer_variant=True)
    total_sku_counts = dict(
        Sku.objects.filter(spu_id__in=spu_ids, status=Sku.Status.ACTIVE)
        .values_list("spu_id")
        .annotate(total=Count("id"))
    )
    variants_by_spu = _spu_offer_variants(request.merchant, spu_ids)
    locale = request_locale(request)

    items = []
    for row in rows:
        spu_id = row["sku__spu_id"]
        spu = spus.get(spu_id)
        if spu is None:  # 并发删除的防御：跳过而不是 500
            continue
        offers = variants_by_spu.get(spu_id, [])
        active_offers = [offer for offer in offers if offer.status == Offer.Status.ACTIVE]
        sku_count = row["active_count"]
        total_sku_count = total_sku_counts.get(spu_id, 0)
        if sku_count <= 0:
            listing_status = SPU_LISTING_STATUS_UNLISTED
        elif sku_count >= total_sku_count:
            listing_status = SPU_LISTING_STATUS_LISTED
        else:
            # 平台下架的规格仍算 SPU 的 ACTIVE SKU，故「部分上架」也包括「有规格不可售」。
            listing_status = SPU_LISTING_STATUS_PARTIAL
        representative = active_offers[0] if active_offers else (offers[0] if offers else None)
        price_min = row["price_min"] if row["price_min"] is not None else row["any_price_min"]
        price_max = row["price_max"] if row["price_max"] is not None else row["any_price_max"]
        image = images.get(spu_id, "")
        title = _title_for(spu, locale)
        items.append(
            {
                "product_id": str(spu.public_id),
                "name": title,
                "title": title,
                "category": _category_payload(spu.local_category),
                "merchant_category": spu.merchant_category,
                "merchant_category_label": Spu.merchant_category_label(spu.merchant_category),
                "description": spu.description,
                "image": image,
                "image_url": image,
                "sku_count": sku_count,
                "total_sku_count": total_sku_count,
                "price_min": money_str(price_min) if price_min is not None else None,
                "price_max": money_str(price_max) if price_max is not None else None,
                "cost_min": money_str(row["cost_min"]) if row["cost_min"] is not None else None,
                "cost_max": money_str(row["cost_max"]) if row["cost_max"] is not None else None,
                "status": listing_status,
                "listed_at": row["first_listed_at"].isoformat()
                if row["first_listed_at"]
                else None,
                "representative_offer_id": str(representative.public_id)
                if representative is not None
                else None,
                "variants": [_variant_payload(offer) for offer in offers],
                "activity": spu.is_activity,
                "listed": listing_status != SPU_LISTING_STATUS_UNLISTED,
            }
        )
    return {"items": items, **meta}


class MerchantCatalogCategoriesView(MerchantAPIView):
    """品类按钮数据源：12 个固定品类 +「活动商品」（WP-42 文档 M03 §3）。"""

    permission_any = ("merchant.listings.manage",)

    def get(self, request):
        return Response({"items": merchant_category_items()})


class MerchantCatalogProductsView(MerchantAPIView):
    """平台商品池（只读）：按品类/关键词筛选，标注本店是否已上架。"""

    permission_any = ("merchant.listings.manage",)

    # 列表只取页面真正用到的列（2026-11-28 性能优化）：不再整行 SELECT spu，
    # 也不 preload 翻译的 description 长文本。
    list_fields = (
        "id",
        "public_id",
        "local_category_id",
        "status",
        "cost_price",
        "retail_price",
        "is_activity",
        "merchant_category",
        "description",
        "image_urls",
        "specs",
        "created_at",
        "local_category__public_id",
        "local_category__name",
        "local_category__name_zh",
        "local_category__name_en",
        "local_category__path",
    )

    def get(self, request):
        merchant = request.merchant
        listed_exists = Offer.objects.filter(
            merchant=merchant,
            sku__spu=OuterRef("pk"),
            status=Offer.Status.ACTIVE,
        )
        queryset = (
            Spu.objects.filter(status=Spu.Status.ACTIVE)
            .select_related("local_category")
            .prefetch_related(
                Prefetch(
                    "translations",
                    queryset=SpuTranslation.objects.only("spu_id", "locale", "title"),
                    to_attr="list_translations",
                ),
                "skus",
            )
            .only(*self.list_fields)
            .annotate(listed=Exists(listed_exists))
        )

        category = (request.query_params.get("category") or "").strip()
        if category and category.upper() != "ALL":
            if category.upper() == ACTIVITY_CATEGORY:
                queryset = queryset.filter(is_activity=True)
            else:
                queryset = queryset.filter(merchant_category=category)

        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28：标题匹配改子查询，不再 JOIN translations + DISTINCT。
            # 原写法要无条件 ``.distinct()`` 去重，COUNT 变成
            # ``SELECT COUNT(*) FROM (SELECT DISTINCT 全列 … JOIN …)``——prod 实测
            # q=coffee 353ms、q=co 492ms（8,151 命中）。子查询不产生重复行。
            condition = Q(
                pk__in=SpuTranslation.objects.filter(title__icontains=query).values("spu_id")
            ) | Q(model_number__icontains=query)
            try:
                import uuid as uuid_module

                condition |= Q(public_id=uuid_module.UUID(query))
            except ValueError:
                pass
            queryset = queryset.filter(condition)

        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request, default_size=8)
        # prefer_variant：卡片优先 card 640px 派生图；整页只多 1 条批量查询。
        images = _primary_images([spu.pk for spu in rows], prefer_variant=True)
        locale = request_locale(request)
        items = []
        for spu in rows:
            skus = list(spu.skus.all())
            primary_image = images.get(spu.pk)
            payload = _spu_payload(
                spu, images=[primary_image] if primary_image else [], locale=locale
            )
            # 商品卡片的成本价按当前商家折扣折算（文档 M03 §2），与上架快照一致。
            discount_cost = compute_listing_cost(merchant, spu)
            payload["cost"] = money_str(discount_cost) if discount_cost is not None else None
            payload["merchant_category"] = spu.merchant_category
            payload["merchant_category_label"] = Spu.merchant_category_label(spu.merchant_category)
            # 卡片真实图：优先 card 派生图，无则原图，再无则空串（前端回退 SVG）。
            payload["image_url"] = primary_image or ""
            payload["listed"] = bool(getattr(spu, "listed", False))
            payload["sku_id"] = str(skus[0].public_id) if skus else None
            # 有 SKU 且成本/零售价齐全才允许上架，前端按钮据此置灰；
            # 真正的校验仍在 POST 里做，不能只靠前端禁用。
            payload["can_list"] = bool(
                skus and payload["cost"] is not None and payload["price"] is not None
            )
            items.append(payload)
        return Response({"items": items, **meta})


class MerchantCatalogProductDetailView(MerchantAPIView):
    """商品池单品详情（只读），供商家端「查看详情」抽屉渲染。

    列表接口 ``MerchantCatalogProductsView`` 只带轻量字段（``description`` /
    ``specs`` 是历史兜底字段，爬虫商品通常为空）。图文详情与规格真数据在
    ``SpuDetail``（content_sections / specification_tables / specifications /
    spec_options）以及 SKU 的 ``specification`` 上，这里增量带上，**不改既有字段**，
    旧消费方可忽略新字段。
    """

    permission_any = ("merchant.listings.manage",)

    def get(self, request, public_id):
        spu = (
            Spu.objects.select_related("local_category", "detail")
            .prefetch_related("translations", "skus")
            .filter(public_id=public_id, status=Spu.Status.ACTIVE)
            .first()
        )
        if spu is None:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND",
                message="商品不存在或已下架。",
                status_code=404,
            )
        detail = getattr(spu, "detail", None)
        images = _primary_images([spu.pk], prefer_variant=True)
        payload = _spu_payload(
            spu,
            images=[images[spu.pk]] if spu.pk in images else [],
            detail_summary=_detail_summary(detail),
            locale=request_locale(request),
        )
        payload["image_url"] = images.get(spu.pk, "")
        # 成本价与列表口径一致：按本店当前折扣折算（上架时快照同一公式）。
        discount_cost = compute_listing_cost(request.merchant, spu)
        payload["cost"] = money_str(discount_cost) if discount_cost is not None else None
        payload["listed"] = Offer.objects.filter(
            merchant=request.merchant,
            sku__spu=spu,
            status=Offer.Status.ACTIVE,
        ).exists()
        skus = list(spu.skus.all())
        payload["sku_count"] = len(skus)
        payload["skus"] = [
            {
                "id": str(sku.public_id),
                "specification": sku.specification or {},
                "status": sku.status,
            }
            for sku in skus[:50]
        ]

        # --- 爬虫详情增量字段（与平台管理端池子详情同名，只读展示）---
        payload["content_sections"] = detail.content_sections if detail else []
        payload["content_source"] = detail.content_source if detail else None
        payload["specification_tables"] = detail.specification_tables if detail else []
        payload["specifications"] = detail.specifications if detail else []
        payload["spec_options"] = _spec_options_payload(spu, detail.spec_options if detail else [])
        payload["ai_summary"] = detail.ai_summary if detail else ""
        payload["ai_summary_title"] = detail.ai_summary_title if detail else ""
        payload["ai_summary_tags"] = detail.ai_summary_tags if detail else []
        return Response({"product": payload})


class MerchantListingsView(MerchantAPIView):
    """本店已上架商品（GET）与上架动作（POST）。"""

    permission_any = ("merchant.listings.manage",)

    def get(self, request):
        # 2026-11-29（用户口径）：?group=spu 按商品（SPU）一行返回，与购物端店铺页
        # 同口径；不带 group 时保持原逐 Offer 行为（向后兼容）。
        if (request.query_params.get("group") or "").strip().lower() == "spu":
            return Response(_spu_listing_payload(request))
        queryset = (
            Offer.objects.select_related("sku__spu__local_category")
            .prefetch_related("sku__spu__translations")
            .filter(merchant=request.merchant)
        )
        status = (request.query_params.get("status") or "ACTIVE").upper()
        if status != "ALL":
            queryset = queryset.filter(status=status)
        # 迭代02：平台下架（SPU INACTIVE）后，商家商品中心里也不可见（历史行保留）。
        if status == "ACTIVE":
            queryset = queryset.filter(sku__spu__status=Spu.Status.ACTIVE)
        # M02：支持商品名称与商品 ID 搜索；品类只显示本店已上架商品所属品类。
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28：改子查询，不再 JOIN sku__spu__translations + DISTINCT。
            # 原写法 COUNT 退化成 ``SELECT COUNT(*) FROM (SELECT DISTINCT offer 全列 …)``。
            condition = Q(
                sku__spu_id__in=SpuTranslation.objects.filter(title__icontains=query).values(
                    "spu_id"
                )
            )
            try:
                import uuid as uuid_module

                condition |= Q(sku__spu__public_id=uuid_module.UUID(query))
            except ValueError:
                pass
            queryset = queryset.filter(condition)
        category = (request.query_params.get("category") or "").strip()
        if category and category.upper() != "ALL":
            if category.upper() == ACTIVITY_CATEGORY:
                queryset = queryset.filter(sku__spu__is_activity=True)
            else:
                queryset = queryset.filter(sku__spu__merchant_category=category)
        rows, meta = paginate(queryset.order_by("-listed_at", "-pk"), request)
        # 批量取主图，避免逐行查 MediaUsage；prefer_variant 再批量取 card 派生图。
        images = _primary_images([offer.sku.spu_id for offer in rows], prefer_variant=True)
        locale = request_locale(request)
        return Response(
            {
                "items": [
                    _listing_payload(offer, image=images.get(offer.sku.spu_id, ""), locale=locale)
                    for offer in rows
                ],
                **meta,
            }
        )

    def post(self, request):
        merchant = request.merchant
        payload = request.data or {}
        product_id = require(payload, "product_id", label="商品ID")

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

        try:
            spu = (
                Spu.objects.select_related("local_category")
                .prefetch_related("skus", "translations")
                .get(public_id=product_id)
            )
        except (Spu.DoesNotExist, ValueError, TypeError) as exc:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND",
                message="商品不存在。",
                status_code=404,
            ) from exc

        if spu.status != Spu.Status.ACTIVE:
            raise StaffApiError(
                business_code="PRODUCT_NOT_AVAILABLE",
                message="该商品已下架，不能上架到店铺。",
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
        # 成本价 = 向上取整(零售价 × (1 − 商家折扣%))；未设置折扣 = 零售价。
        # 商品池 cost_price 不参与公式，retail_price 为 None 时才返回 None
        # （上面已拦截），此分支只是防御。
        listing_cost = compute_listing_cost(merchant, spu)
        if listing_cost is None:
            raise StaffApiError(
                business_code="PRODUCT_PRICE_MISSING",
                message="商品缺少零售价，暂不能上架。",
                status_code=400,
            )
        # 2026-11-29（用户口径）：上架 = 该商品**全部在售规格**一起上，不再只上
        # 第一个 SKU。只上 1 个规格会让买家在 PDP 切到别的规格时静默回落到自营
        # （真实案例：电子星星只上 Starlight 128GB，买家买 Purple 256GB 归自营）。
        active_skus = list(spu.skus.filter(status="ACTIVE").order_by("pk"))
        if not active_skus:
            raise StaffApiError(
                business_code="PRODUCT_SKU_MISSING",
                message="该商品没有可售规格，不能上架。",
                status_code=400,
            )

        market = _default_market()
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
                if existing is not None and existing.removed_by_platform:
                    # 平台下架的规格商家不能自行复活，只回报原因，不中断整批上架。
                    skipped.append({"sku_id": str(sku.public_id), "reason": "REMOVED_BY_PLATFORM"})
                    continue
                if existing is not None and existing.status == Offer.Status.ACTIVE:
                    # 幂等：重复上架只跳过已在本店在售的规格，不再 409 整个请求。
                    skipped.append({"sku_id": str(sku.public_id), "reason": "ALREADY_LISTED"})
                    continue
                if existing is not None:
                    # 商家自己下架后再上架：复用原关系，保留历史流水，不新建一行。
                    existing.status = Offer.Status.ACTIVE
                    existing.removed_at = None
                    existing.removed_by_platform = False
                    existing.listed_at = timezone.now()
                    existing.cost_price = listing_cost
                    existing.current_price = spu.retail_price
                    existing.list_price = spu.retail_price
                    existing.save(
                        update_fields=[
                            "status",
                            "removed_at",
                            "removed_by_platform",
                            "listed_at",
                            "cost_price",
                            "current_price",
                            "list_price",
                            "updated_at",
                        ]
                    )
                    offer = existing
                else:
                    offer = Offer.objects.create(
                        merchant=merchant,
                        sku=sku,
                        market=market,
                        currency=market.default_currency,
                        current_price=spu.retail_price,
                        list_price=spu.retail_price,
                        cost_price=listing_cost,
                        local_inventory=999,
                        source_availability=Offer.SourceAvailability.IN_STOCK,
                        status=Offer.Status.ACTIVE,
                        listed_at=timezone.now(),
                    )
                listed_offers.append(offer)
                record_audit(
                    request=request,
                    actor=request.staff_account,
                    action="MERCHANT_PRODUCT_LISTED",
                    target_type="offer",
                    target_id=str(offer.public_id),
                    reason="",
                    before_state={},
                    after_state={
                        "merchant": str(merchant.public_id),
                        "product": str(spu.public_id),
                        "sku": str(sku.public_id),
                        "cost": str(listing_cost),
                        "price": str(spu.retail_price),
                    },
                    tenant_type="MERCHANT",
                    tenant_id=str(merchant.public_id),
                )
        # 上架（含平台下架后重新上架）必须刷新搜索文档：商品池新建的商品
        # 在上架前没有任何文档，不刷新就永远搜不到、类目页也不显示。
        from catalog.search_services import refresh_spu_search_documents

        refresh_spu_search_documents(spu)
        images = _primary_images([spu.pk], prefer_variant=True)
        image = images.get(spu.pk, "")
        payloads = [_listing_payload(offer, image=image) for offer in listed_offers]
        # 兼容旧前端：``listing`` / ``offer`` 仍指向第一个 SKU（原先的返回结构），
        # 新增 ``listed``（本次真正新建/复活的数量）、``skipped``、``offers`` 全量。
        first = payloads[0] if payloads else None
        return Response(
            {
                "listed": len(listed_offers),
                "skipped": skipped,
                "offers": payloads,
                "listing": first,
                "offer": first,
            },
            status=201 if listed_offers else 200,
        )


class MerchantListingsUnpublishView(MerchantAPIView):
    """按 SPU 一次性下架本店该商品的全部在售 Offer（2026-11-29 用户口径）。

    「上架」是全部规格一起上（见 ``MerchantListingsView.post``），「下架」对称地
    全部规格一起下——商家商品中心一套商品一行，没有「只下某个规格」的入口。
    平台下架（``removed_by_platform``）的关系本来就非 ACTIVE，不会被改动，也不会
    被复活。权限与留痕沿用上架：``merchant.listings.manage`` + 每条 offer 一条
    ``MERCHANT_PRODUCT_UNLISTED`` 审计。允许下架不受 ``can_operate`` 限制——
    收缩动作（停止销售）不应因保证金/店铺状态被卡住。
    """

    permission_any = ("merchant.listings.manage",)

    def post(self, request):
        merchant = request.merchant
        product_id = require(request.data or {}, "product_id", label="商品ID")
        try:
            spu = Spu.objects.get(public_id=product_id)
        except (Spu.DoesNotExist, ValueError, TypeError) as exc:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND",
                message="商品不存在。",
                status_code=404,
            ) from exc

        removed: list[dict] = []
        with transaction.atomic():
            # 锁住本店该 SPU 的既有关系，避免与并发的上架请求交错。
            offers = list(
                Offer.objects.select_for_update()
                .select_related("sku")
                .filter(merchant=merchant, sku__spu=spu, status=Offer.Status.ACTIVE)
                .order_by("pk")
            )
            now = timezone.now()
            for offer in offers:
                offer.status = Offer.Status.INACTIVE
                offer.removed_at = now
                offer.save(update_fields=["status", "removed_at", "updated_at"])
                removed.append({"offer_id": str(offer.public_id), "sku_id": str(offer.sku.public_id)})
                record_audit(
                    request=request,
                    actor=request.staff_account,
                    action="MERCHANT_PRODUCT_UNLISTED",
                    target_type="offer",
                    target_id=str(offer.public_id),
                    reason="",
                    before_state={"status": "LISTED"},
                    after_state={
                        "status": "REMOVED",
                        "merchant": str(merchant.public_id),
                        "product": str(spu.public_id),
                        "sku": str(offer.sku.public_id),
                    },
                    tenant_type="MERCHANT",
                    tenant_id=str(merchant.public_id),
                )
        if removed:
            # 下架后购物端该商家此商品不再展示：即时刷新搜索文档（与平台下架同口径）。
            from catalog.search_services import refresh_spu_search_documents

            refresh_spu_search_documents(spu)
        remaining = Offer.objects.filter(
            merchant=merchant, sku__spu=spu, status=Offer.Status.ACTIVE
        ).count()
        return Response(
            {
                "product_id": str(spu.public_id),
                "unlisted": len(removed),
                "remaining_active": remaining,
                "offers": removed,
            }
        )
