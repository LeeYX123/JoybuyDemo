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

from django.db.models import (
    Case,
    Count,
    Exists,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    When,
)
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from catalog.detail_views import _spec_options_payload
from catalog.models import Sku, Spu, SpuTranslation
from catalog.pricing import resolve_listing_price
from common.platform_time import iso_platform
from merchant_ops.api_utils import money_str, paginate, require
from merchant_ops.listing_services import list_spu_for_merchant
from merchant_ops.localization import (
    description_map_by_public_id,
    merchant_category_label,
    pick_title,
    request_locale,
    specification_map_by_sku_id,
)
from merchant_ops.merchant_context import MerchantAPIView
from merchant_ops.search_utils import (
    normalise_search_text,
    title_match_spu_ids,
)
from merchant_ops.services import (
    compute_listing_cost,
    compute_listing_cost_for_base,
    spec_base_prices,
)
from merchant_ops.views_catalog import (
    _category_payload,
    _detail_summary,
    _offer_stats_for_skus,
    _primary_images,
    _sku_price_fields,
    _spu_payload,
    _title_for,
)
from offers.models import Offer

__all__ = ["compute_listing_cost"]

# 文档里的「活动商品」不是真实类目，是商品池上的 is_activity 标记。
ACTIVITY_CATEGORY = "ACTIVITY"


def merchant_category_items(locale: str = "") -> list:
    """12 个固定品类 +「活动商品」筛选（活动商品是标记，不改原品类）。

    ``name`` 按请求语言下发（2026-12-04：英文模式筛选按钮/卡片副标题仍是中文）。
    默认 zh 时与原口径完全一致；``name_en`` 字段保持历史值（存的是品类 code），
    不改口径，避免影响旧消费方。
    """

    items = [
        {"id": value, "name": merchant_category_label(value, locale), "name_en": value}
        for value, _label in Spu.MerchantCategory.choices
    ]
    items.append(
        {
            "id": ACTIVITY_CATEGORY,
            "name": merchant_category_label(ACTIVITY_CATEGORY, locale),
            "name_en": "Activity",
        }
    )
    return items


def _listed_spu_ids(merchant) -> set:
    return set(
        Offer.objects.filter(merchant=merchant, status=Offer.Status.ACTIVE).values_list(
            "sku__spu_id", flat=True
        )
    )


def _spu_card_cost(merchant, spu, rep_sku=None, *, base=None):
    """商品卡片/详情的「按本店折扣折算的成本价」：优先用代表规格的基价。

    多规格商品各规格基价可能不同（产线 54 个 SPU），一律拿 SPU 零售价折算会让
    卡片成本与规格实际成本对不上；拿不到基价时退回 SPU 级口径（历史行为）。

    2026-12-03：列表页可传入预先批量取好的 ``base``，避免逐商品查基价
    （`spec_base_prices` 每 SPU 一次 → 查询数随页大小增长）。
    """

    if base is None and rep_sku is not None:
        base = spec_base_prices({rep_sku}).get(rep_sku.pk)
    if base is not None:
        cost = compute_listing_cost_for_base(
            merchant, base, is_activity=bool(getattr(spu, "is_activity", False))
        )
        if cost is not None:
            return cost
    return compute_listing_cost(merchant, spu)


def _listing_payload(
    offer: Offer, *, image: str = "", locale: str | None = None, description: str | None = None
) -> dict:
    spu = offer.sku.spu
    image_url = image or (spu.image_urls[0] if spu.image_urls else "")
    return {
        "offer_id": str(offer.public_id),
        "product_id": str(spu.public_id),
        "name": _spu_title(spu, locale),
        "category": _category_payload(spu.local_category),
        "merchant_category": spu.merchant_category,
        "merchant_category_label": merchant_category_label(spu.merchant_category, locale or ""),
        # 2026-12-04：请求语言有 SpuTranslation.description 时用译文，否则原文。
        "description": description if description is not None else spu.description,
        "image": image_url,
        # 商品卡片真实图（优先 card 派生图，无图空串）；旧 `image` 字段保留兼容。
        "image_url": image_url,
        "cost": money_str(offer.cost_price) if offer.cost_price is not None else None,
        "price": money_str(offer.current_price),
        "status": offer.status,
        "listed_at": iso_platform(offer.listed_at),
        "removed_at": iso_platform(offer.removed_at),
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
        # S11：标题搜索走归一化容错（与平台商品池同口径）。
        condition = Q(sku__spu_id__in=title_match_spu_ids(query))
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
    # 2026-12-03（用户口径）：【全部品类】时把【电子产品】排在前面；选了具体品类就不改顺序。
    if category and category.upper() != "ALL":
        return grouped.order_by("-first_listed_at", "-sku__spu_id")
    grouped = grouped.annotate(
        _category_rank=Case(
            When(sku__spu__merchant_category=Spu.MerchantCategory.ELECTRONICS, then=0),
            default=1,
            output_field=IntegerField(),
        )
    )
    return grouped.order_by("_category_rank", "-first_listed_at", "-sku__spu_id")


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


def _variant_payload(offer: Offer, spec_map: dict | None = None) -> dict:
    """规格（SKU）在本店的状态：在售 / 商家已下架 / 平台已下架（不可复活）。"""

    if offer.status == Offer.Status.ACTIVE:
        variant_status = VARIANT_STATUS_LISTED
    elif offer.removed_by_platform:
        variant_status = VARIANT_STATUS_PLATFORM_REMOVED
    else:
        variant_status = VARIANT_STATUS_UNLISTED
    # 2026-12-04：规格值按请求语言下发（spec_map 由调用方整页批量取，不逐规格查）。
    specification = (spec_map or {}).get(offer.sku_id)
    if specification is None:
        specification = offer.sku.specification or {}
    return {
        "offer_id": str(offer.public_id),
        "sku_id": str(offer.sku.public_id),
        "specification": specification,
        "price": money_str(offer.current_price),
        "cost": money_str(offer.cost_price) if offer.cost_price is not None else None,
        "status": variant_status,
        "removed_by_platform": offer.removed_by_platform,
        "listed_at": iso_platform(offer.listed_at),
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
    # 2026-12-04：整页一次批量取描述与规格译文（固定 +2 条 SQL，不随页大小增长）。
    descriptions = description_map_by_public_id(
        [spu.public_id for spu in spus.values()], locale
    )
    spec_map = specification_map_by_sku_id(
        {
            offer.sku_id: offer.sku.specification
            for offers in variants_by_spu.values()
            for offer in offers
        },
        locale,
    )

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
                "merchant_category_label": merchant_category_label(
                    spu.merchant_category, locale
                ),
                "description": descriptions.get(str(spu.public_id)) or spu.description,
                "image": image,
                "image_url": image,
                "sku_count": sku_count,
                "total_sku_count": total_sku_count,
                # Q9（2026-11-29 用户口径）：已下架/平台下架的规格在商家端**完全
                # 隐藏**，variants 只返回在本店在售的规格；listed_count 与
                # sku_count 同值，单独给出便于前端直接显示「在售规格数」。
                "listed_count": sku_count,
                "price_min": money_str(price_min) if price_min is not None else None,
                "price_max": money_str(price_max) if price_max is not None else None,
                "cost_min": money_str(row["cost_min"]) if row["cost_min"] is not None else None,
                "cost_max": money_str(row["cost_max"]) if row["cost_max"] is not None else None,
                "status": listing_status,
                "listed_at": iso_platform(row["first_listed_at"]),
                "representative_offer_id": str(representative.public_id)
                if representative is not None
                else None,
                "variants": [_variant_payload(offer, spec_map) for offer in active_offers],
                "activity": spu.is_activity,
                "listed": listing_status != SPU_LISTING_STATUS_UNLISTED,
            }
        )
    return {"items": items, **meta}


class MerchantCatalogCategoriesView(MerchantAPIView):
    """品类按钮数据源：12 个固定品类 +「活动商品」（WP-42 文档 M03 §3）。"""

    permission_any = ("merchant.listings.manage",)

    def get(self, request):
        return Response({"items": merchant_category_items(request_locale(request))})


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

        # S09（2026-11-29）：上架中心不展示「未分类」商品（主类目为空的 SPU）。
        # 与 M10 不冲突——管理端商品池仍可见并标【未分类】，只是商家不能上架。
        queryset = queryset.exclude(Q(merchant_category__isnull=True) | Q(merchant_category=""))

        # 2026-12-04（用户口径「下架 ≠ 删除」续）：上架中心不展示「没有任何可上架
        # 规格」的商品。卡片徽标 listable_sku_count = 本店可上架的 ACTIVE 规格数
        # （再扣除本店被平台下架的规格），为 0 时卡片只剩「0 个规格」、点【上架】
        # 也会整批被跳过（REMOVED_BY_PLATFORM），属于无效商品。
        # **在 SQL 里过滤而不是前端按页过滤**：保证 total / 页码与实际行数一致。
        # 判定口径与下面逐行计算的 ``listable_sku_count`` 一致（同一个「平台下架」
        # 定义）：只要存在「ACTIVE 且本店没有平台下架报价」的规格就保留。
        # 本店没有该规格的报价 = 未被平台下架 = 可上架，所以字段缺失不会误伤；
        # 只有「该 SPU 没有 ACTIVE 规格」或「全部 ACTIVE 规格都被平台下架」才排除。
        blocked_offer_exists = Offer.objects.filter(
            merchant=merchant,
            sku=OuterRef("pk"),
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )
        listable_sku_exists = (
            Sku.objects.filter(spu=OuterRef("pk"), status=Sku.Status.ACTIVE)
            .annotate(blocked_by_platform=Exists(blocked_offer_exists))
            .filter(blocked_by_platform=False)
        )
        queryset = queryset.filter(Exists(listable_sku_exists))

        query = (request.query_params.get("q") or "").strip()
        # 2026-12-03（用户口径）：【全部品类】时电子产品排前面（搜索仍按相关度）。
        electronics_first = Case(
            When(merchant_category=Spu.MerchantCategory.ELECTRONICS, then=0),
            default=1,
            output_field=IntegerField(),
        )
        ordering = ("-created_at", "-pk")
        if not (category and category.upper() != "ALL"):
            ordering = (electronics_first, "-created_at", "-pk")
        if query:
            # 2026-11-28：标题匹配改子查询，不再 JOIN translations + DISTINCT。
            # 原写法要无条件 ``.distinct()`` 去重，COUNT 变成
            # ``SELECT COUNT(*) FROM (SELECT DISTINCT 全列 … JOIN …)``——prod 实测
            # q=coffee 353ms、q=co 492ms（8,151 命中）。子查询不产生重复行。
            # S11（2026-11-29）：归一化容错（iPhone18 / iPhone 18 / iPhone-18 同结果）。
            # 2026-12-03：标题过滤已走 search_utils 的 FULLTEXT 候选 + 精确 LIKE；
            # 命中集不再做 6 段 CASE 相关度排序（会退化成 DEPENDENT SUBQUERY），
            # 改按创建时间倒序（spu_created_id_idx 索引友好）。
            compact = normalise_search_text(query)
            condition = Q(pk__in=title_match_spu_ids(query)) | Q(model_number__icontains=query)
            if compact and compact != query.lower():
                condition |= Q(model_number__icontains=compact)
            try:
                import uuid as uuid_module

                condition |= Q(public_id=uuid_module.UUID(query))
            except ValueError:
                pass
            queryset = queryset.filter(condition)
            ordering = ("-created_at", "-pk")

        rows, meta = paginate(queryset.order_by(*ordering), request, default_size=8)
        # prefer_variant：卡片优先 card 640px 派生图；整页只多 1 条批量查询。
        images = _primary_images([spu.pk for spu in rows], prefer_variant=True)
        # 2026-11-29 多规格一致化：卡片徽标要「可上架规格数」。平台已下架的规格
        # 商家端不能复活，必须从可上架数里扣掉；用一次 IN 聚合批量算（整页固定
        # +1 条 SQL），绝不逐商品查。
        blocked_sku_counts = dict(
            Offer.objects.filter(
                merchant=merchant,
                sku__spu_id__in=[spu.pk for spu in rows],
                sku__status=Sku.Status.ACTIVE,
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
            )
            .values("sku__spu_id")
            .annotate(blocked=Count("sku_id", distinct=True))
            .values_list("sku__spu_id", "blocked")
        )
        locale = request_locale(request)
        # 2026-12-04：商品描述按请求语言下发（整页一次批量查询，缺译文回退原文）。
        descriptions = description_map_by_public_id([spu.public_id for spu in rows], locale)
        # 规格级价格（2026-12-01）：每张商品卡片带「代表规格」的 sku_price /
        # sku_cost（自营价 → 最低 ACTIVE 报价 → SPU 兜底），一条 IN 聚合批量取，
        # 不逐商品查。旧 price / cost 字段（SPU 建议价）原样保留。
        representative_skus = {}
        for spu in rows:
            skus = list(spu.skus.all())
            active_skus = [sku for sku in skus if sku.status == Sku.Status.ACTIVE]
            representative_skus[spu.pk] = (active_skus or skus)[0] if skus else None
        offer_stats = _offer_stats_for_skus(
            [sku.pk for sku in representative_skus.values() if sku is not None],
            merchant_id=request.merchant.pk,
        )
        # 代表规格基价批量取一次（2026-12-03：不再逐商品查，查询数与页大小无关）。
        rep_bases = spec_base_prices(
            {sku for sku in representative_skus.values() if sku is not None}
        )
        items = []
        for spu in rows:
            skus = list(spu.skus.all())
            active_skus = [sku for sku in skus if sku.status == Sku.Status.ACTIVE]
            primary_image = images.get(spu.pk)
            rep_sku = representative_skus.get(spu.pk)
            # 商品卡片的成本价按当前商家折扣折算（文档 M03 §2），与上架快照一致。
            # 2026-12-03（产线反馈「部分商品成本价不对」）：多规格商品必须用**代表规格的
            # 基价**折算；原来一律用 SPU 零售价，规格价与 SPU 价不同的商品（产线 54 个）
            # 卡片成本就会和规格实际成本对不上。
            discount_cost = _spu_card_cost(
                merchant,
                spu,
                rep_sku,
                base=rep_bases.get(rep_sku.pk) if rep_sku is not None else None,
            )
            payload = _spu_payload(
                spu,
                images=[primary_image] if primary_image else [],
                locale=locale,
                sku=rep_sku,
                offer_stats=offer_stats.get(rep_sku.pk) if rep_sku is not None else None,
                cost_fallback=discount_cost,
            )
            payload["cost"] = money_str(discount_cost) if discount_cost is not None else None
            payload["merchant_category"] = spu.merchant_category
            # ``_spu_payload``（views_catalog，管理端共用）里的 label 固定中文，
            # 商家端按请求语言覆盖。
            payload["merchant_category_label"] = merchant_category_label(
                spu.merchant_category, locale
            )
            # 2026-12-04：描述按请求语言覆盖（``_spu_payload`` 给的是原文）。
            payload["description"] = descriptions.get(str(spu.public_id)) or spu.description
            # 卡片真实图：优先 card 派生图，无则原图，再无则空串（前端回退 SVG）。
            payload["image_url"] = primary_image or ""
            payload["listed"] = bool(getattr(spu, "listed", False))
            payload["sku_id"] = str(skus[0].public_id) if skus else None
            # 2026-11-29 多规格一致化（增量字段，旧消费方忽略即可）：
            # sku_total = 该 SPU 的 ACTIVE 规格数；listable_sku_count = 其中本店
            # 可上架的数量（再扣除平台已下架的规格）。卡片徽标用后者。
            payload["sku_total"] = len(active_skus)
            payload["listable_sku_count"] = max(
                0, len(active_skus) - blocked_sku_counts.get(spu.pk, 0)
            )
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
        locale = request_locale(request)
        payload = _spu_payload(
            spu,
            images=[images[spu.pk]] if spu.pk in images else [],
            detail_summary=_detail_summary(detail),
            locale=locale,
        )
        # 管理端共用的 ``_spu_payload`` 固定给中文 label，商家端按请求语言覆盖。
        payload["merchant_category_label"] = merchant_category_label(
            spu.merchant_category, locale
        )
        # 2026-12-04：商品描述按请求语言下发（单商品一次查询，缺译文回退原文）。
        payload["description"] = (
            description_map_by_public_id([spu.public_id], locale).get(str(spu.public_id))
            or spu.description
        )
        payload["image_url"] = images.get(spu.pk, "")
        # 成本价与列表口径一致：按本店当前折扣折算（上架时快照同一公式）。
        # 代表规格要先算出来（多规格商品按规格基价折算，见 _spu_card_cost）。
        _all_skus = list(spu.skus.all())
        _active_skus = [sku for sku in _all_skus if sku.status == Sku.Status.ACTIVE]
        rep_sku = (_active_skus or _all_skus)[0] if _all_skus else None
        discount_cost = _spu_card_cost(request.merchant, spu, rep_sku)
        payload["cost"] = money_str(discount_cost) if discount_cost is not None else None
        # 一次批量取本店在该 SPU 上的全部 Offer（规格状态 / 分规格价都从这里来，
        # 不逐规格查）。旧字段 ``listed`` 口径不变：本店该商品至少一个规格在售。
        offers_by_sku = {}
        for offer in (
            Offer.objects.filter(merchant=request.merchant, sku__spu=spu)
            .only(
                "id",
                "sku_id",
                "status",
                "current_price",
                "cost_price",
                "removed_by_platform",
            )
            .order_by("sku__pk", "pk")
        ):
            offers_by_sku.setdefault(offer.sku_id, offer)
        payload["listed"] = any(
            offer.status == Offer.Status.ACTIVE for offer in offers_by_sku.values()
        )
        skus = list(spu.skus.all())
        active_skus = [sku for sku in skus if sku.status == Sku.Status.ACTIVE]
        # 规格级价格（2026-12-01）：一条 IN 聚合批量取每个规格的
        # sku_price / sku_cost（自营价 → 最低 ACTIVE 报价 → SPU 兜底），
        # 顶部字段 = 代表规格（第一个在售规格），skus[] 每条也带自己的值。
        offer_stats = _offer_stats_for_skus(
            [sku.pk for sku in skus[:50]], merchant_id=request.merchant.pk
        )
        rep_sku = (active_skus or skus)[0] if skus else None
        if rep_sku is not None:
            payload.update(
                _sku_price_fields(
                    offer_stats.get(rep_sku.pk),
                    spu,
                    sku=rep_sku,
                    cost_fallback=discount_cost,
                )
            )
        sku_payloads = []
        # 2026-12-04：规格值按请求语言下发（一次 IN 查询覆盖本页最多 50 个规格）。
        spec_map = specification_map_by_sku_id(
            {sku.pk: sku.specification for sku in skus[:50]}, locale
        )
        for sku in skus[:50]:
            offer = offers_by_sku.get(sku.pk)
            removed_by_platform = bool(offer.removed_by_platform) if offer else False
            is_listable = sku.status == Sku.Status.ACTIVE and not removed_by_platform
            # 2026-12-04 规格价（AGENTS.md 定价铁律）：没有报价时走公共函数
            # （变体价优先，为空回退 SPU 零售价），禁止在这里裸写 retail_price。
            price = (
                offer.current_price if offer is not None else resolve_listing_price(sku, spu=spu)
            )
            cost = offer.cost_price if offer is not None else discount_cost
            sku_entry = {
                "id": str(sku.public_id),
                "specification": spec_map.get(sku.pk, sku.specification or {}),
                "status": sku.status,
                "price": money_str(price) if price is not None else None,
                "cost": money_str(cost) if cost is not None else None,
                "listed": bool(offer is not None and offer.status == Offer.Status.ACTIVE),
                "removed_by_platform": removed_by_platform,
                "listable": is_listable,
            }
            # 规格级价/成本 + 来源标记（与商品池 ``sku_price`` 口径一致）。
            sku_entry.update(_sku_price_fields(offer_stats.get(sku.pk), spu, sku=sku))
            sku_payloads.append(sku_entry)
        # 计数覆盖全部规格（不受上面 skus 截断 50 条影响），与列表徽标同口径。
        listable = sum(
            1
            for sku in active_skus
            if not (
                offers_by_sku.get(sku.pk) is not None and offers_by_sku[sku.pk].removed_by_platform
            )
        )
        payload["sku_count"] = len(skus)
        payload["sku_total"] = len(active_skus)
        payload["listable_sku_count"] = listable
        payload["skus"] = sku_payloads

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
            # S11：标题搜索走归一化容错（与平台商品池同口径）。
            condition = Q(sku__spu_id__in=title_match_spu_ids(query))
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
        # 2026-12-04：描述按请求语言下发（整页一次批量查询，缺译文回退原文）。
        descriptions = description_map_by_public_id(
            [offer.sku.spu.public_id for offer in rows], locale
        )
        return Response(
            {
                "items": [
                    _listing_payload(
                        offer,
                        image=images.get(offer.sku.spu_id, ""),
                        locale=locale,
                        description=descriptions.get(str(offer.sku.spu.public_id)),
                    )
                    for offer in rows
                ],
                **meta,
            }
        )

    def post(self, request):
        merchant = request.merchant
        payload = request.data or {}
        product_id = require(payload, "product_id", label="商品ID")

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

        # 2026-11-29（用户口径）：上架 = 该商品**全部在售规格**一起上，不再只上
        # 第一个 SKU。只上 1 个规格会让买家在 PDP 切到别的规格时静默回落到自营
        # （真实案例：电子星星只上 Starlight 128GB，买家买 Purple 256GB 归自营）。
        # 整批实现的唯一副本在 ``listing_services.list_spu_for_merchant``，管理端
        # 「代上架」走同一函数，价格/跳过口径不会分叉。
        listed_offers, skipped = list_spu_for_merchant(
            merchant, spu, request=request, actor=request.staff_account
        )
        # 上架（含平台下架后重新上架）必须刷新搜索文档：商品池新建的商品
        # 在上架前没有任何文档，不刷新就永远搜不到、类目页也不显示。
        from catalog.search_services import refresh_spu_search_documents

        refresh_spu_search_documents(spu)
        images = _primary_images([spu.pk], prefer_variant=True)
        image = images.get(spu.pk, "")
        locale = request_locale(request)
        description = (
            description_map_by_public_id([spu.public_id], locale).get(str(spu.public_id))
            or spu.description
        )
        payloads = [
            _listing_payload(offer, image=image, locale=locale, description=description)
            for offer in listed_offers
        ]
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
    """商家自助下架入口已关闭（2026-11-29 用户口径）：一律拒绝。

    用户口径：「商家端不允许下架商品，他上架之后，要是想下架，只能找系统客服。」
    因此这里不再是「按 SPU 下架本店全部在售 Offer」的动作，而是固定返回
    ``UNLIST_VIA_SUPPORT``（403 + 「下架商品需联系平台客服处理。」）。保留路由
    与视图，是为了让旧页面缓存、书签和直接接口调用同样下不掉东西；商家端前端
    已移除全部「下架商品 / 下架该商品」入口，详情里给出「联系平台客服」提示。

    校验顺序：``MerchantAPIView.initial`` 先做员工会话 → 店铺上下文 →
    ``merchant.listings.manage`` 权限判定（未登录 / 无权仍是各自的既有错误码），
    全部通过后才走到这里的固定拒绝。管理端的下架能力（商品池 unpublish、
    单商家报价 remove）不受影响。
    """

    permission_any = ("merchant.listings.manage",)

    def post(self, request):
        raise StaffApiError(
            business_code="UNLIST_VIA_SUPPORT",
            message="下架商品需联系平台客服处理。",
            status_code=403,
        )
