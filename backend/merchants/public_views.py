"""购物端公开商家接口（WP-42，文档「三、购物端 → 搜索结果页（搜商家）」）。

原站 joybuy.co.uk 不支持搜商家，这是本项目新增页面：
- ``GET /api/v1/merchants/search?q=``  按商家名称 / 商家 ID（JYM…）/ slug 检索；
- ``GET /api/v1/merchants/search?browse=1``  商家目录页（无 q 的 /merchants）取全量；
- ``GET /api/v1/merchants/<slug>/``    商家主页头 + 该店当前上架的全部商品。

两个接口都只读、无需登录；总关注/总曝光度为**总数**（不是今日）。

2026-11-29（需求 04 C06 缺陷修复）：
- 空 ``q`` **不再**返回全量商家，返回空列表由前端显示空态提示；
- 支持商家 ID（``public_id``，``JYM…``）模糊匹配；
- 按相关度排序（名称整串 > 名称前缀 > 名称包含 > 商家 ID > slug），同档按关注数降序。
"""

from django.db import connection
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Exists,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Concat
from django.http import JsonResponse

from catalog.merchant_category_labels import merchant_category_label
from catalog.models import LocalCategory, Sku, Spu
from catalog.search_normalize import merchant_relevance_score, normalize_query
from merchants.services import follow_merchant, is_following, unfollow_merchant
from offers.market_services import resolve_market_context
from offers.models import Offer

# 搜商家结果条数上限（结果页无分页，与旧行为一致）。
MERCHANT_SEARCH_LIMIT = 20
# 商家目录页（/merchants 无 q）取多少家：可搜商家有数百家，不一次性全渲染。
MERCHANT_BROWSE_LIMIT = 100

# 商家页商品卡兜底图（本地资源，storefront/public/images/categories/）。
# 需求 20.2：不得返回空字符串，否则前端 <img v-if> 不渲染形成白块。
PRODUCT_PLACEHOLDER_IMAGE = "/images/categories/_placeholder.svg"

# 商家店铺页分页（2026-12-03）：默认 10 款，最多 50；总数/分页按「同款族」去重口径。
MERCHANT_PAGE_SIZE_DEFAULT = 10
MERCHANT_PAGE_SIZE_MAX = 50
# 活动商品不是一级品类，单独一项（与商家端上架中心的「活动商品」筛选同义）。
MERCHANT_ACTIVITY_KEY = "merchant-activity"


def _merchant_header(merchant, *, following: bool = False) -> dict:
    total = merchant.followers_total
    return {
        "id": str(merchant.public_id),
        "slug": merchant.slug,
        "name": merchant.display_name,
        "avatar": merchant.avatar_url,
        # followers_total 保留旧字段（总值）；C-14 前端读 follower_count（同一个总量）。
        "followers_total": total,
        "follower_count": total,
        "is_following": bool(following),
        "exposure_total": merchant.exposure,
        "status": merchant.onboarding_status,
    }


def _media_file_exists(relative_path: str) -> bool:
    """本地后端必须校验磁盘文件真实存在（S3 时代迁移遗留的 DB 行会指向缺失文件）。

    S3 后端对象存在性以 DB 记录为准，不做逐对象 HEAD（会变成 50 次网络请求）。
    """

    from media.domain import MediaPathInvalid
    from media.storage import resolve_media_path, s3_enabled

    if s3_enabled():
        return True
    try:
        return resolve_media_path(relative_path).is_file()
    except MediaPathInvalid:
        return False


def _gallery_paths(spu_ids) -> dict[int, str]:
    """批量取 SPU 的第一张本地画廊图（role=gallery），一次查询取完。

    商家页一次最多 50 个商品，逐商品查 MediaUsage 会 N+1（需求 20.2）。
    DB 里的 usage 可能指向本地已缺失的文件（S3 时代遗留），必须按磁盘存在性
    过滤，否则会返回 404 路径形成白块；同 SPU 按 sort_order 找下一张存在的。
    """

    if not spu_ids:
        return {}

    from django.contrib.contenttypes.models import ContentType

    from media.models import MediaUsage
    from media.storage import media_url

    spu_type = ContentType.objects.get_for_model(Spu)
    usages = (
        MediaUsage.objects.filter(
            content_type=spu_type,
            object_id__in=set(spu_ids),
            role="gallery",
        )
        .select_related("asset")
        .order_by("object_id", "sort_order", "pk")
    )
    result = {}
    for usage in usages:
        if usage.object_id in result:
            continue
        if not _media_file_exists(usage.asset.relative_path):
            continue
        result[usage.object_id] = media_url(usage.asset.relative_path)
    return result


def _product_image(spu, gallery_paths: dict[int, str]) -> str:
    """封面回退链：spu.image_urls[0] → 本地画廊首图 → 本地占位图。"""

    image_urls = spu.image_urls if isinstance(spu.image_urls, list) else []
    if image_urls and image_urls[0]:
        return str(image_urls[0])
    return gallery_paths.get(spu.pk) or PRODUCT_PLACEHOLDER_IMAGE


def _localized_spu_title(translations, locale) -> str:
    """店铺页商品卡标题：请求语言 → 历史口径（zh-CN/zh/en-GB/en 首个）。

    2026-12-04 用户口径 10：店铺名保持原样，其它商家数据按请求语言展示。
    译文列表由调用方 prefetch（``spu.translations.all()``），这里只做内存挑选，
    不额外查库；``locale`` 为空时保持改动前的历史行为（零行为变化）。
    """

    codes = []
    for code in (getattr(locale, "code", ""), getattr(locale, "language_code", "")):
        if code and code not in codes:
            codes.append(code)
    for code in codes:
        for item in translations:
            if item.locale == code and item.title:
                return item.title
    translation = next(
        (item for item in translations if item.locale in {"zh-CN", "zh", "en-GB", "en"}),
        translations[0] if translations else None,
    )
    return translation.title if translation else ""


def _product_payload(
    offer: Offer,
    *,
    image: str,
    family=None,
    stats=None,
    local_category=None,
    is_activity=None,
    locale=None,
) -> dict:
    spu = offer.sku.spu
    # 用已 prefetch 的译文列表挑语言，避免 ``spu.translations.filter(...)`` 每张卡
    # 重跑一次 SQL（商家页 50 张卡曾因此多 100 条查询）。
    translations = sorted(spu.translations.all(), key=lambda item: item.pk)
    stats = stats or {}
    return {
        "product_id": str(spu.public_id),
        "offer_id": str(offer.public_id),
        "name": _localized_spu_title(translations, locale),
        "image": image,
        "price": str(offer.current_price),
        "currency": offer.currency.code,
        "merchant_category": spu.merchant_category,
        "merchant_category_label": merchant_category_label(
            spu.merchant_category, getattr(locale, "code", "") or ""
        ),
        # 2026-12-03（商店页分页/品类）：一级品类根（与购物端类目树同 key=slug），
        # 以及活动商品标记；前端按 categories 的 key 过滤后直接高亮卡片。
        "local_category": local_category,
        "is_activity": bool(spu.is_activity) if is_activity is None else bool(is_activity),
        # 评分/已售快照（ADR-0003）：商家页显示评分已售行，但无自营徽标。
        "rating_average": stats.get("rating_average"),
        "rating_count": stats.get("rating_count", 0),
        "sold_amount": stats.get("sold_amount"),
        # 批次 DB（2026-11-27）：族信息只做增量字段，老前端忽略也不影响。
        "family_key": family["family_key"] if family else "",
        "family_representative_public_id": str(family["representative_public_id"])
        if family
        else "",
    }


def _family_map(spu_ids):
    """SPU → {family_key, family_id, representative_spu_id/public_id}（一次查询）。"""

    from catalog.models import VariantFamilyMember

    rows = (
        VariantFamilyMember.objects.filter(spu_id__in=set(spu_ids))
        .values(
            "spu_id",
            "family_id",
            "family__family_key",
            "family__representative_spu_id",
            "family__representative_spu__public_id",
        )
        .distinct()
        # 2026-12-03 修复（商家页多一页）：一个 SPU 可能有多条族成员行（每 SKU 一条，
        # 甚至跨族）。族键必须按 SPU 唯一：取最小 family_id，与 SQL 侧 Subquery 同口径。
        .order_by("family_id")
    )
    result = {}
    for row in rows:
        result.setdefault(
            row["spu_id"],
            {
                "family_id": row["family_id"],
                "family_key": row["family__family_key"],
                "representative_spu_id": row["family__representative_spu_id"],
                "representative_public_id": row["family__representative_spu__public_id"],
            },
        )
    return result


def _dedupe_by_family(offers, family_by_spu, *, limit=50):
    """同款族只留一张卡（Q7）：优先保留「代表 SPU 的 offer」，否则取最便宜的一张。

    商家页是「这个商家卖什么」，所以卡片的 ``product_id``/``offer_id`` 指向真实
    在售的那个 offer（可能落在族内非代表 SPU 上）；点击进 PDP 时带 ``?offer=``，
    PDP 会默认选中该商家的 offer（Q10）。

    单遍扫描全部 offer（按 ``-listed_at`` 顺序 = 最新上架在前），族首次出现即占位，
    后续同族 offer 只做「代表优先 / 更便宜」的替换；攒够 ``limit`` 个族就提前结束。
    """

    picks = {}  # key -> (offer, family)
    order = []
    for offer in offers:
        spu_id = offer.sku.spu_id
        family = family_by_spu.get(spu_id)
        key = ("family", family["family_id"]) if family else ("spu", spu_id)
        current = picks.get(key)
        if current is None:
            picks[key] = (offer, family)
            order.append(key)
            if len(order) >= limit:
                break
            continue
        existing_offer, _family = current
        existing_rep = (
            family is not None and existing_offer.sku.spu_id == family["representative_spu_id"]
        )
        candidate_rep = family is not None and spu_id == family["representative_spu_id"]
        if candidate_rep and not existing_rep:
            picks[key] = (offer, family)
        elif candidate_rep == existing_rep and offer.current_price < existing_offer.current_price:
            picks[key] = (offer, family)
    return [picks[key] for key in order]


def _listed_offers(merchant):
    """商家页可售商品：Offer ACTIVE + SKU ACTIVE + SPU ACTIVE（与 PDP 可点入口径一致）。"""

    return (
        Offer.objects.filter(
            merchant=merchant,
            status=Offer.Status.ACTIVE,
            sku__status=Sku.Status.ACTIVE,
            sku__spu__status=Spu.Status.ACTIVE,
        )
        .select_related("sku__spu", "currency")
        .prefetch_related("sku__spu__translations")
        .order_by("-listed_at", "-pk")
    )


def merchant_search(request):
    """搜商家（C06）：按内容过滤 + 相关度排序；空输入返回空列表（不返回全量）。

    ``browse=1`` 是商家目录页（``/merchants`` 无 q）专用的全量入口——目录页与
    搜索语义分开，搜索接口本身的空 q 恒为空，符合「空输入不返回全部商家」。
    """

    raw_query = (request.GET.get("q") or "").strip()
    normalized = normalize_query(raw_query)
    browse = (request.GET.get("browse") or "").strip().lower() in {"1", "true", "yes"}
    merchants = _searchable_merchants()

    if not normalized:
        if not browse:
            # 空输入 / 只有标点：空态（前端显示「输入商家名称或 ID」提示）。
            return JsonResponse({"items": []})
        directory = merchants.order_by(
            "-followers", "-follower_count", "display_name", "pk"
        )[:MERCHANT_BROWSE_LIMIT]
        return JsonResponse({"items": [_merchant_header(merchant) for merchant in directory]})

    candidates = merchants.filter(
        Q(display_name__icontains=normalized)
        | Q(public_id__icontains=normalized)
        | Q(slug__icontains=normalized)
    )
    ranked = []
    for merchant in candidates:
        score = merchant_relevance_score(
            query=normalized,
            display_name=merchant.display_name,
            public_id=merchant.public_id,
            slug=merchant.slug,
        )
        if score:
            ranked.append((score, merchant))
    ranked.sort(
        key=lambda item: (
            -item[0],
            -item[1].followers_total,
            item[1].display_name.casefold(),
            item[1].pk,
        )
    )
    return JsonResponse(
        {
            "items": [
                _merchant_header(merchant) for _score, merchant in ranked[:MERCHANT_SEARCH_LIMIT]
            ]
        }
    )


def merchant_detail(request, identifier):
    """商家页数据（C-14 起路径参数允许 ``public_id``（JYM…）或 ``slug``）。

    前端既有路由用 slug，新契约用商家编号；两者都指向同一家店，先按编号
    精确匹配，再按 slug 匹配（编号形如 ``JYM`` + 10 位，与 slug 不会冲突）。

    2026-12-03（用户口径）：
    - ``page`` / ``page_size``（默认 10、上限 50）真分页，``total`` = 同款族
      去重后的款数；不再「第 50 个族静默截断」；
    - ``categories`` = 该店在售商品的一级品类（``local_category`` 的根级，
      key=slug），活动商品单独一项 ``merchant-activity``；根域缺失归「未分类」
      且不展示；
    - ``category`` 参数按上面的 key 过滤，与 total/分页联动。
    """

    merchant = _resolve_public_merchant(identifier)
    if merchant is None:
        return JsonResponse(
            {"error": {"code": "MERCHANT_NOT_FOUND", "message": "商家不存在。"}}, status=404
        )
    following = is_following(buyer=getattr(request, "buyer_account", None), merchant=merchant)
    payload = _merchant_header(merchant, following=following)
    page, page_size = _page_params(request)

    # 族级基座：一行 = 一个族键（同族变体只算一款）。所有筛选/计数都基于它，
    # 保证 total、分页、品类分布是同一去重口径。
    family_queryset = _family_page_queryset(merchant)
    context = resolve_market_context(request)
    locale = context.locale if context else None

    # 品类分布：一次 GROUP BY 聚合（不受 category 过滤影响，供前端切换）。
    activity_count = 0
    counts_by_root: dict[int, int] = {}
    for root_id, is_activity, count in _category_facets(family_queryset):
        if is_activity:
            # 活动商品优先归「商家活动」，即使根类目缺失也不剔出。
            activity_count += count
        elif root_id is not None:
            counts_by_root[root_id] = counts_by_root.get(root_id, 0) + count
        # 根域缺失且非活动 → 未分类：商品仍在列表里，但不进 categories。

    from catalog.search_views import serialize_category

    roots = list(
        LocalCategory.objects.filter(pk__in=counts_by_root)
        .prefetch_related("translations__locale")
        .order_by("sort_order", "path", "pk")
    )
    root_labels = {root.pk: serialize_category(root, locale)["name"] for root in roots}
    root_payloads = {
        root.pk: {
            "key": root.slug,
            "label": root_labels[root.pk],
            "id": str(root.public_id),
        }
        for root in roots
    }
    categories = [
        {
            "key": root.slug,
            "label": root_labels[root.pk],
            "count": counts_by_root[root.pk],
        }
        for root in roots
        if root.pk in counts_by_root
    ]
    if activity_count:
        categories.append(
            {
                "key": MERCHANT_ACTIVITY_KEY,
                "label": _activity_category_label(locale),
                "count": activity_count,
            }
        )

    # ---- category 过滤（与分页/总数联动） ----
    category_key = (request.GET.get("category") or "").strip()
    filtered = family_queryset
    if category_key:
        if category_key == MERCHANT_ACTIVITY_KEY:
            filtered = filtered.filter(is_activity=True)
        else:
            root = (
                LocalCategory.objects.filter(slug=category_key, parent__isnull=True)
                .only("pk")
                .first()
            )
            filtered = filtered.filter(root_id=root.pk) if root is not None else filtered.none()

    total = filtered.count()
    start = (page - 1) * page_size
    page_rows = list(filtered.order_by("-last_listed", "-last_pk")[start : start + page_size])
    page_keys = [row["_family_key"] for row in page_rows]

    picks = _page_family_picks(merchant, page_keys, page_size)

    gallery_paths = _gallery_paths(offer.sku.spu_id for offer, _family in picks)
    # 评分/已售（ADR-0003）：一次批量取 SpuDetail 快照。
    # 2026-12-03（批次5）：评分改走全平台统一口径（本地 ACTIVE 评价优先、快照
    # 兜底），与 PDP 的 review_summary 同一条规则；已售仍取 SpuDetail.sale_amount。
    from catalog.models import SpuDetail
    from catalog.review_stats import review_summaries_for_spus

    spu_ids = {offer.sku.spu_id for offer, _family in picks}
    reviews = review_summaries_for_spus(spu_ids)
    detail_stats = {}
    for row in SpuDetail.objects.filter(spu_id__in=spu_ids).only("spu_id", "sale_amount"):
        summary = reviews.get(row.spu_id) or {}
        detail_stats[row.spu_id] = {
            "rating_average": summary.get("average"),
            "rating_count": summary.get("count", 0),
            "sold_amount": row.sale_amount or None,
        }
    for spu_id, summary in reviews.items():
        # 没有 SpuDetail 行的 SPU 也要给出统一口径的评分（sold 才是 null）。
        detail_stats.setdefault(
            spu_id,
            {
                "rating_average": summary.get("average"),
                "rating_count": summary.get("count", 0),
                "sold_amount": None,
            },
        )
    local_categories = _root_category_payloads(page_rows, root_payloads)
    key_activity = {row["_family_key"]: bool(row["is_activity"]) for row in page_rows}
    products = []
    for offer, family in picks:
        key = f"f{family['family_id']}" if family else f"s{offer.sku.spu_id}"
        products.append(
            _product_payload(
                offer,
                image=_product_image(offer.sku.spu, gallery_paths),
                family=family,
                stats=detail_stats.get(offer.sku.spu_id) or {},
                local_category=local_categories.get(key),
                is_activity=key_activity.get(key),
                locale=locale,
            )
        )
    payload["products"] = products
    payload["total"] = total
    payload["page"] = page
    payload["page_size"] = page_size
    payload["has_next"] = start + page_size < total
    payload["categories"] = categories
    return JsonResponse({"merchant": payload})


def _page_params(request) -> tuple[int, int]:
    try:
        page = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.GET.get("page_size", MERCHANT_PAGE_SIZE_DEFAULT))
    except (TypeError, ValueError):
        page_size = MERCHANT_PAGE_SIZE_DEFAULT
    return page, max(1, min(page_size, MERCHANT_PAGE_SIZE_MAX))


def _eligible_offers(merchant):
    return Offer.objects.filter(
        merchant=merchant,
        status=Offer.Status.ACTIVE,
        sku__status=Sku.Status.ACTIVE,
        sku__spu__status=Spu.Status.ACTIVE,
    )


def _spu_family_value():
    """``sku__spu_id`` → 该 SPU **最小 family_id**（相关子查询）。

    2026-12-03 修复（商家页多一页）：原实现直接 join
    ``sku__spu__variant_family_memberships``，一个 SPU 有多条成员行（每 SKU 一条，
    甚至跨族）时会产生多行/多个族键，total 比实际卡片多。这里按 SPU 取
    ``MIN(family_id)`` 的唯一族，SQL 与 ``_family_map`` 的 Python 口径完全一致。
    """

    from catalog.models import VariantFamilyMember

    return Subquery(
        VariantFamilyMember.objects.filter(spu_id=OuterRef("sku__spu_id"))
        .values("spu_id")
        .annotate(_min_family=Min("family_id"))
        .values("_min_family")[:1]
    )


def _family_key_case():
    """族键：``f<family_id>``；未成族的 SPU 用 ``s<spu_id>``（两个 ID 空间不混）。"""

    return Case(
        When(
            _family_id__isnull=False,
            then=Concat(Value("f"), Cast(F("_family_id"), CharField())),
        ),
        default=Concat(Value("s"), Cast(F("sku__spu_id"), CharField())),
        output_field=CharField(),
    )


def _family_root_case():
    """一级品类根：直接取**该 SPU 自己**的类目根（父类目为空则用类目本身）。

    2026-12-03：族键已按 SPU 唯一（最小 family_id），品类不再从族代表 SPU 反查——
    逐行相关子查询会让 927 Offer 的店从 ~110ms 掉到 150ms+；而且商店页展示的是
    「本店实际在售的那张卡」，用卡自己的类目更准确。同一族内多类目时聚合取
    ``Max(root_id)``，确定性且与卡片展示、品类筛选/计数同口径。
    """

    return Case(
        When(
            sku__spu__local_category__parent_id__isnull=False,
            then=F("sku__spu__local_category__parent_id"),
        ),
        default=F("sku__spu__local_category_id"),
        output_field=IntegerField(),
    )


def _family_page_queryset(merchant):
    """整店在售商品的族级基座：一行 = 一个族键，带一级品类根与活动标记。

    族键按 SPU 唯一（最小 family_id，Subquery）；品类根/活动直接用该 SPU 的字段，
    聚合时取 ``Max``——不再逐行 join / 反查族代表，避免 927 Offer 的店退化到 150ms+。
    """

    queryset = _eligible_offers(merchant).annotate(
        _family_id=_spu_family_value(),
        _family_key=_family_key_case(),
        _family_root_id=_family_root_case(),
        _family_activity=Case(
            When(sku__spu__is_activity=True, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
    )
    return queryset.values("_family_key").annotate(
        root_id=Max("_family_root_id"),
        is_activity=Max("_family_activity"),
        last_listed=Max("listed_at"),
        last_pk=Max("pk"),
    )


def _category_facets(family_queryset):
    """一次聚合查询：族键按 (root_id, is_activity) 分组计数。

    Django 的 ``values().annotate()`` 会在原始 queryset 上重设 GROUP BY，无法
    在已聚合的族结果上再分组，因此把它包成派生表交给 MySQL/SQLite 聚合——
    SQL 仍由 Django 生成（参数化），整店只多 1 条 SQL。
    """

    sql, params = family_queryset.query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT root_id, is_activity, COUNT(*) AS total "
            f"FROM ({sql}) AS _merchant_families "
            "GROUP BY root_id, is_activity",
            params,
        )
        return cursor.fetchall()


def _page_family_picks(merchant, page_keys, page_size):
    """取本页族键对应的商品卡（代表 SPU 优先 / 同层取更便宜，沿用 Q7 规则）。

    只查本页涉及的族，与页大小有关、与整店 SKU 数无关；返回顺序与 ``page_keys`` 一致。
    """

    if not page_keys:
        return []
    family_ids = [int(key[1:]) for key in page_keys if key.startswith("f")]
    spu_ids = {int(key[1:]) for key in page_keys if key.startswith("s")}
    if family_ids:
        # 按 **SPU** 的族归属取本店 offer（不是 offer 自己的族成员行——成员行的
        # offer_id 往往指向自营/其它商家的报价，本店同一 SPU 的 offer 取不到）。
        # 先单独取一次族内 SPU 集合再走 ``sku__spu_id__in``：直接 JOIN
        # ``sku__spu__variant_family_memberships`` 在 MySQL 上会退化成 335ms。
        from catalog.models import VariantFamilyMember

        spu_ids.update(
            VariantFamilyMember.objects.filter(family_id__in=family_ids).values_list(
                "spu_id", flat=True
            )
        )
    offers = list(_listed_offers(merchant).filter(sku__spu_id__in=spu_ids))
    family_by_spu = _family_map({offer.sku.spu_id for offer in offers})
    picks = _dedupe_by_family(offers, family_by_spu, limit=page_size)
    by_key = {}
    for offer, family in picks:
        key = f"f{family['family_id']}" if family else f"s{offer.sku.spu_id}"
        by_key.setdefault(key, (offer, family))
    return [by_key[key] for key in page_keys if key in by_key]


def _root_category_payloads(page_rows, root_payloads) -> dict[str, dict]:
    """本页族键 → 一级品类根 ``{key, label, id}``（直接复用聚合行的 root_id）。

    品类过滤、品类计数、卡片上的 ``local_category`` 必须是同一口径，否则会
    出现「按 home-living 筛出来、卡片却没有类目」的不一致。
    """

    payloads = {}
    for row in page_rows:
        root = root_payloads.get(row["root_id"])
        if root is not None:
            payloads[row["_family_key"]] = root
    return payloads


def _activity_category_label(locale) -> str:
    """「商家活动」项标签：中文站用中文，其余语言用英文（前端也可按 key 本地化）。"""

    language = (getattr(locale, "language_code", "") or "").lower()
    return "商家活动" if language == "zh" else "Merchant activity"


def _resolve_public_merchant(identifier: str):
    """商家页 / 关注接口的路径参数解析：优先商家编号（JYM…），再按 slug。"""

    key = (identifier or "").strip()
    if not key:
        return None
    merchants = _searchable_merchants()
    merchant = merchants.filter(public_id=key).first() or merchants.filter(slug=key).first()
    if merchant is not None:
        return merchant
    # 编号大小写不敏感兜底（前端复制粘贴时偶有大小写变化）。
    return merchants.filter(public_id__iexact=key).first()


def _auth_required():
    return JsonResponse(
        {
            "error": {"code": "AUTH_REQUIRED", "message": "Sign in required."},
            "request_id": None,
        },
        status=401,
    )


def _follow_payload(merchant, *, following: bool) -> dict:
    return {"follower_count": merchant.followers_total, "is_following": bool(following)}


def merchant_follow(request, identifier):
    """C-14 关注 / 取消关注商家。

    - ``POST``   → ``{"follower_count": N, "is_following": true}``（已关注再调幂等）；
    - ``DELETE`` → ``{"follower_count": N, "is_following": false}``（未关注再调幂等）；
    - 未登录 → 401（前端负责跳登录并带回跳地址）。
    """

    if request.method not in {"POST", "DELETE"}:
        return JsonResponse(
            {"error": {"code": "METHOD_NOT_ALLOWED", "message": "Unsupported method."}},
            status=405,
        )
    buyer = getattr(request, "buyer_account", None)
    if buyer is None:
        return _auth_required()

    merchant = _resolve_public_merchant(identifier)
    if merchant is None:
        return JsonResponse(
            {"error": {"code": "MERCHANT_NOT_FOUND", "message": "商家不存在。"}}, status=404
        )

    if request.method == "POST":
        merchant, _created = follow_merchant(buyer=buyer, merchant=merchant)
        return JsonResponse(_follow_payload(merchant, following=True))
    merchant, _removed = unfollow_merchant(buyer=buyer, merchant=merchant)
    return JsonResponse(_follow_payload(merchant, following=False))


def merchant_followed_list(request):
    """C-15 关注的商家列表：按关注时间倒序，需登录。

    真实关注数（``Merchant.follower_count``）与人工调整（``Merchant.followers``）
    分账，列表里的 ``follower_count`` 给的是两者相加的展示总量。
    """

    buyer = getattr(request, "buyer_account", None)
    if buyer is None:
        return _auth_required()
    if request.method != "GET":
        return JsonResponse(
            {"error": {"code": "METHOD_NOT_ALLOWED", "message": "Unsupported method."}},
            status=405,
        )

    from merchants.models import MerchantFollower

    rows = (
        MerchantFollower.objects.filter(buyer=buyer)
        .select_related("merchant")
        .order_by("-created_at", "-pk")
    )
    return JsonResponse(
        {
            "items": [
                {
                    "public_id": str(row.merchant.public_id),
                    "slug": row.merchant.slug,
                    "name": row.merchant.display_name,
                    "avatar": row.merchant.avatar_url,
                    "followed_at": row.created_at.isoformat(),
                    "follower_count": row.merchant.followers_total,
                }
                for row in rows
            ]
        }
    )


def _searchable_merchants():
    """购物端可见商家：排除技术收纳桶，且必须在售至少一件商品。

    状态口径（文档 04 M06-3）：封店商家**仍可被买家浏览与购买**——不得因
    ``SUSPENDED`` 隐藏店铺页或拦截下单（封店只限制新增上架，见
    ``listing_services``）。因此这里放行 ACTIVE + SUSPENDED；未接单
    （DRAFT/PENDING_*/REJECTED）仍不可见。
    """

    from merchants.models import Merchant

    has_active_offer = Offer.objects.filter(merchant=OuterRef("pk"), status=Offer.Status.ACTIVE)
    return (
        Merchant.objects.annotate(listed=Exists(has_active_offer))
        .filter(
            listed=True,
            onboarding_status__in=(
                Merchant.OnboardingStatus.ACTIVE,
                Merchant.OnboardingStatus.SUSPENDED,
            ),
        )
        .exclude(merchant_type=Merchant.Type.IMPORT_FALLBACK)
    )
