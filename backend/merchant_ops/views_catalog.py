"""A03 商品池管理 / A04 商家商品管理。

商品池复用 ``catalog.Spu``（爬虫导入、商城详情、搜索都基于它），
店铺商品关系复用 ``offers.Offer``（merchant × sku × market），
两边都不新建并行表，避免同一件商品有两套主档。
"""

import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    F,
    Func,
    IntegerField,
    Max,
    Min,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from catalog.detail_views import _spec_options_payload, _video_payload
from catalog.models import (
    LOCAL_PARENT_MERCHANT_CATEGORY,
    LocalCategory,
    Sku,
    Spu,
    SpuDetail,
    SpuTranslation,
    SpuVideo,
)
from catalog.product_services import merchant_category_from_local
from media.models import MediaUsage, MediaVariant
from media.storage import media_url
from merchant_ops.api_utils import (
    OpsAPIView,
    iso,
    money_str,
    paginate,
    parse_amount,
    require,
)
from merchant_ops.localization import pick_title
from merchant_ops.search_utils import (
    apply_text_or_id_filter,
    build_title_search_q,
    parse_uuid,
)
from merchants.services import SELF_OPERATED_MERCHANT_ID
from offers.models import Offer

MAX_IMAGES = 5

# --- 商品池规格级价格口径（2026-12-01 修复「多规格同价」） ---
# 商品池列表自 2026-11-29 起是**一行一个 SKU**，但 ``price`` / ``cost`` 一直是
# SPU 级字段（``spu.retail_price`` / ``spu.cost_price``），同一个 SPU 的每个规格行
# 都拿到同一个数字 → 运营看到「256G/512G/1TB/2TB 全部同价」。
# 新增的 ``sku_price`` / ``sku_cost`` 才是规格级价格，``price`` / ``cost`` 保留
# 原语义（SPU 建议价，商品选择器、活动商品页等消费方继续可用）。
SKU_PRICE_SOURCE_VARIANT = "SKU_VARIANT_PRICE"  # 本规格的源站变体价（2026-12-04）
SKU_PRICE_SOURCE_SELF_OPERATED = "SELF_OPERATED"  # 本规格的自营 ACTIVE 报价
SKU_PRICE_SOURCE_LOWEST_OFFER = "LOWEST_ACTIVE_OFFER"  # 本规格全部 ACTIVE 报价最低价
SKU_PRICE_SOURCE_SPU = "SPU_FALLBACK"  # 本规格没有任何 ACTIVE 报价 → SPU 兜底
SKU_COST_SOURCE_OFFER = "OFFER"  # 只在自营/SPU 都没成本价时才用商家报价快照

_EMPTY_OFFER_STATS = {
    "active_offers": 0,
    "merchants": 0,
    "platform_removed": 0,
    "self_operated_price": None,
    "self_operated_cost": None,
    "lowest_active_price": None,
    "lowest_active_cost": None,
}


def _category_payload(category: LocalCategory | None) -> dict | None:
    if category is None:
        return None
    return {
        "id": str(category.public_id),
        "name": category.name,
        "name_zh": category.name_zh,
        "name_en": category.name_en,
        "path": category.path,
    }


# 规格标签截断长度：列表一行放得下的上限（含省略号）。
SKU_SPEC_LABEL_MAX_LEN = 120

# 文档 04 M10：商品池「未分类」筛选的保留值（不是 UUID、也不是类目 slug）。
# 口径唯一：SPU 主类目（``Spu.local_category``，即平台类目树节点）为空。
POOL_CATEGORY_UNCATEGORIZED = "__uncategorized__"


def _sku_spec_label(specification) -> str:
    """把 ``sku.specification`` 拼成一行可读标签（2026-11-29）。

    管理端商家商品列表原本只回 SPU 标题，同一商品的多个规格（一个规格一条
    offer）在列表里看起来一模一样，运营会误判成重复上架。这里按 JSON 键顺序
    输出 ``Type: Wi-Fi · Colour: Starlight · ...``；空值跳过，过长截断。
    """
    if not isinstance(specification, dict):
        return ""
    parts = []
    for key, value in specification.items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        parts.append(f"{key}: {text}")
    label = " · ".join(parts)
    if len(label) > SKU_SPEC_LABEL_MAX_LEN:
        label = label[: SKU_SPEC_LABEL_MAX_LEN - 1] + "…"
    return label


def _sku_payload(sku: Sku) -> dict:
    specification = sku.specification if isinstance(sku.specification, dict) else {}
    return {
        "id": str(sku.public_id),
        "specification": specification,
        "label": _sku_spec_label(specification),
    }


# 派生图偏好顺序：卡片用 card/WebP（640px），其次 card/AVIF、thumb/WebP、thumb/AVIF。
# 数据由 media.variants 生成（全部 READY）；取不到再回退原图。
_CARD_VARIANT_RANK = {
    ("card", "WEBP"): 0,
    ("card", "AVIF"): 1,
    ("thumb", "WEBP"): 2,
    ("thumb", "AVIF"): 3,
}


def _primary_images(spu_ids, *, prefer_variant: bool = False) -> dict:
    """批量取商品主图：优先主图角色，其次任意排序最小的图片。

    ``prefer_variant=True`` 时优先返回 ``media_variant`` 里的小图
    （card 640px → thumb 320px，WebP 优先），没有派生图再回退原图。
    派生图用一次 ``IN`` 批量取，整页只多 1 条 SQL，绝不逐商品查。
    """

    if not spu_ids:
        return {}
    from django.contrib.contenttypes.models import ContentType

    content_type = ContentType.objects.get_for_model(Spu)
    usages = (
        MediaUsage.objects.select_related("asset")
        .filter(content_type=content_type, object_id__in=spu_ids)
        .order_by("object_id", "sort_order", "pk")
    )
    result = {}
    assets = {}
    for usage in usages:
        if usage.object_id in result:
            continue
        result[usage.object_id] = media_url(usage.asset.relative_path)
        assets[usage.object_id] = usage.asset

    if prefer_variant and assets:
        # 单页固定 1 条查询；按 (preset, format) 偏好取每张主图的最佳派生图。
        variants = MediaVariant.objects.filter(
            asset_id__in=[asset.pk for asset in assets.values()],
            status=MediaVariant.Status.READY,
            preset__in=("card", "thumb"),
            format__in=(MediaVariant.Format.WEBP, MediaVariant.Format.AVIF),
        ).values_list("asset_id", "preset", "format", "relative_path")
        best = {}
        for asset_id, preset, fmt, relative_path in variants:
            rank = _CARD_VARIANT_RANK.get((preset, fmt))
            if rank is None:
                continue
            current = best.get(asset_id)
            if current is None or rank < current[0]:
                best[asset_id] = (rank, relative_path)
        for spu_id, asset in assets.items():
            hit = best.get(asset.pk)
            if hit is not None:
                result[spu_id] = media_url(hit[1])
    return result


def _title_for(spu: Spu, locale: str | None = None) -> str:
    # 列表视图用 Prefetch(to_attr="list_translations") 只取标题列，避免把
    # spu_translation.description 长文本也拉回来；详情视图仍用 translations.all()。
    translations = getattr(spu, "list_translations", None)
    if translations is None:
        translations = list(spu.translations.all())
    # 商家端按请求语言取标题（缺失回退原文语言）；管理端不传 locale，走原口径。
    if locale:
        title = pick_title(translations, locale)
        if title:
            return title
    for code in ("zh-CN", "zh", "en-GB", "en"):
        for translation in translations:
            if translation.locale == code and translation.title:
                return translation.title
    return translations[0].title if translations else f"SPU {str(spu.public_id)[:8]}"


AI_SUMMARY_PREVIEW_LEN = 80


def _preview_ai_summary(ai_summary) -> str:
    text = (ai_summary or "").strip()
    if len(text) > AI_SUMMARY_PREVIEW_LEN:
        text = text[:AI_SUMMARY_PREVIEW_LEN] + "…"
    return text


def _detail_summary(detail, *, video_count=0) -> dict:
    """商品池列表用的爬虫详情摘要（不携带完整 JSON 块，保持列表轻量）。"""

    if detail is None:
        return {
            "has_detail": False,
            "video_count": video_count,
            "section_count": 0,
            "spec_table_count": 0,
            "ai_summary": "",
            "source_updated_at": None,
        }
    return {
        "has_detail": True,
        "video_count": video_count,
        "section_count": len(detail.content_sections or []),
        "spec_table_count": len(detail.specification_tables or []),
        "ai_summary": _preview_ai_summary(detail.ai_summary),
        "source_updated_at": iso(detail.source_observed_at or detail.updated_at),
    }


def _detail_summaries(spu_ids) -> dict:
    """批量取列表页的详情摘要（2026-11-28 性能优化）。

    列表只需要「区块数 / 规格表数 / AI 摘要预览 / 来源时间」，不需要
    ``content_sections`` / ``specification_tables`` 的整块 JSON。之前列表
    用 ``select_related("detail")`` 会把这两个大字段连同规格选项一起
    SELECT 出来，这里改成只算 ``JSON_LENGTH``，单页只传 ai_summary 文本。
    """

    if not spu_ids:
        return {}
    rows = (
        SpuDetail.objects.filter(spu_id__in=spu_ids)
        .annotate(
            section_count=Coalesce(
                Func(F("content_sections"), function="JSON_LENGTH"),
                Value(0),
                output_field=IntegerField(),
            ),
            spec_table_count=Coalesce(
                Func(F("specification_tables"), function="JSON_LENGTH"),
                Value(0),
                output_field=IntegerField(),
            ),
        )
        .values(
            "spu_id",
            "ai_summary",
            "source_observed_at",
            "updated_at",
            "section_count",
            "spec_table_count",
        )
    )
    return {row["spu_id"]: row for row in rows}


def _detail_summary_from_row(row, *, video_count=0) -> dict:
    if row is None:
        return _detail_summary(None, video_count=video_count)
    return {
        "has_detail": True,
        "video_count": video_count,
        "section_count": row["section_count"] or 0,
        "spec_table_count": row["spec_table_count"] or 0,
        "ai_summary": _preview_ai_summary(row["ai_summary"]),
        "source_updated_at": iso(row["source_observed_at"] or row["updated_at"]),
    }


def _spu_payload(
    spu: Spu,
    *,
    images=None,
    stores=0,
    detail_summary=None,
    locale=None,
    sku: Sku | None = None,
    offer_stats: dict | None = None,
    cost_fallback=None,
) -> dict:
    images = images or []
    summary = detail_summary or _detail_summary(None)
    payload = {
        "id": str(spu.public_id),
        "name": _title_for(spu, locale),
        "category": _category_payload(spu.local_category),
        "cost": money_str(spu.cost_price) if spu.cost_price is not None else None,
        "price": money_str(spu.retail_price) if spu.retail_price is not None else None,
        "images": list(spu.image_urls or []) or images,
        "specs": list(spu.specs or []),
        "description": spu.description,
        "status": spu.status,
        "stores": stores,
        "activity": spu.is_activity,
        "merchant_category": spu.merchant_category,
        "merchant_category_label": Spu.merchant_category_label(spu.merchant_category),
        "sku_count": getattr(spu, "sku_total", None),
        "created_at": iso(spu.created_at),
        # 爬虫详情摘要（增量字段，旧消费方可忽略）。
        "has_detail": summary["has_detail"],
        "video_count": summary["video_count"],
        "section_count": summary["section_count"],
        "spec_table_count": summary["spec_table_count"],
        "ai_summary": summary["ai_summary"],
        "source_updated_at": summary["source_updated_at"],
    }
    # 规格级价格（2026-12-01，增量字段，旧消费方可忽略）：调用方传入 ``sku``
    # 时按该规格自己的报价带 ``sku_price`` / ``sku_cost``（含来源标记）。
    # ``price`` / ``cost`` 保持 SPU 建议价语义不变。商家端商品池卡片/详情
    # 用这两个字段展示「每个规格自己的价」。
    if sku is not None:
        payload.update(
            _sku_price_fields(offer_stats, spu, sku=sku, cost_fallback=cost_fallback)
        )
    return payload


def _sku_price_fields(
    stats: dict | None, spu: Spu, *, sku: Sku | None = None, cost_fallback=None
) -> dict:
    """算出某一行（某规格）的规格级零售价 / 成本价。

    取值优先级（2026-12-01，用户口径「自营 → 最低 ACTIVE 报价 → SPU 兜底」；
    2026-12-04 规格价：`sku.variant_price` 在自营报价之前）：

    * ``sku_price``：本 SKU 的 ``variant_price``（源站规格价，AGENTS.md 定价铁律
      最高优先）→ 本 SKU 的**自营**（``SELF_OPERATED_MERCHANT_ID``）ACTIVE Offer
      成交价 → 本 SKU 全部 ACTIVE Offer 最低成交价 → ``resolve_listing_price``
      兜底（=SPU 零售价）；
    * ``sku_cost``：本 SKU 自营 ACTIVE Offer 的成本快照 → ``spu.cost_price``
      （平台建议成本）→ 本 SKU 全部 ACTIVE Offer 的最低成本快照（商家自主录入，
      所以只在前面都没有时才用，并如实标出来源）。

    ``sku_price_source`` / ``sku_cost_source`` 让前端与排障能看出这个数字是
    「哪个商家、哪一层」给的，避免再把 SPU 兜底价误当成规格真实售价。
    """

    stats = stats or _EMPTY_OFFER_STATS

    from catalog.pricing import resolve_listing_price

    price = None
    price_source = SKU_PRICE_SOURCE_SPU
    if sku is not None and sku.variant_price is not None:
        price = sku.variant_price
        price_source = SKU_PRICE_SOURCE_VARIANT
    if price is None:
        price = stats["self_operated_price"]
        price_source = SKU_PRICE_SOURCE_SELF_OPERATED
    if price is None:
        price = stats["lowest_active_price"]
        price_source = SKU_PRICE_SOURCE_LOWEST_OFFER
    if price is None:
        if sku is not None:
            # AGENTS.md 定价铁律：兜底价只走公共函数（变体价为空 → SPU 零售价）。
            price = resolve_listing_price(sku, spu=spu)
        else:
            # 无规格占位行（sku_id=null）没有 SKU 可定价，只能显示 SPU 建议价。
            price = spu.retail_price
        price_source = SKU_PRICE_SOURCE_SPU

    # 商家端视角（scope=merchant）不能拿自营店的成本当本店成本，直接从本店快照开始取。
    merchant_scope = stats.get("scope") == "merchant"
    cost = None if merchant_scope else stats["self_operated_cost"]
    cost_source = SKU_PRICE_SOURCE_SELF_OPERATED
    # 2026-12-03（用户实测）：商家端【商品上架中心】活动商品卡片显示的是**自营店**
    # 的成本（202.30），而本店自己的成本是 144.50，店铺管理里显示才是对的。
    # 商家端传了 merchant_id 时，成本优先用「本店」的报价快照（ACTIVE → 含已下架），
    # 不能再落到自营/平台建议成本上；售价口径保持原样（自营 → 最低 → SPU）。
    if stats.get("scope_cost_active") is not None:
        cost = stats["scope_cost_active"]
        cost_source = SKU_COST_SOURCE_OFFER
    elif stats.get("scope_cost_any") is not None:
        cost = stats["scope_cost_any"]
        cost_source = SKU_COST_SOURCE_OFFER
    if cost is None and cost_fallback is not None:
        # 本店还没上架过这个规格：按**本店折扣**折算出来的成本才是商家关心的数字
        # （2026-12-03 用户实测：活动折扣 50% 应得 17.50，却显示别家 30% 的 24.50）。
        cost = cost_fallback
        cost_source = SKU_COST_SOURCE_OFFER
    if cost is None:
        cost = spu.cost_price
        cost_source = SKU_PRICE_SOURCE_SPU
    if cost is None:
        cost = stats["lowest_active_cost"]
        cost_source = SKU_COST_SOURCE_OFFER

    return {
        "sku_price": money_str(price) if price is not None else None,
        "sku_price_source": price_source if price is not None else "",
        "sku_cost": money_str(cost) if cost is not None else None,
        "sku_cost_source": cost_source if cost is not None else "",
    }


def _offer_stats_for_skus(sku_pks, merchant_id=None) -> dict:
    """批量算一组 SKU 的在售统计 + 规格级价格（一条聚合 SQL）。

    返回 ``{sku_id: stats}``，``stats`` 的键与 ``_EMPTY_OFFER_STATS`` 一致：
    ``active_offers`` / ``merchants`` / ``platform_removed`` /
    ``self_operated_price`` / ``self_operated_cost`` / ``lowest_active_price`` /
    ``lowest_active_cost``。商品池列表与商家端商品池卡片/详情共用，价格不会
    为每行多查一次库。
    """

    sku_pks = [pk for pk in sku_pks if pk is not None]
    if not sku_pks:
        return {}
    stats: dict = {}
    for (
        sku_id,
        active_offers,
        merchants,
        platform_removed,
        self_operated_price,
        self_operated_cost,
        lowest_active_price,
        lowest_active_cost,
        scope_cost_active,
        scope_cost_any,
    ) in (
        Offer.objects.filter(sku_id__in=sku_pks)
        .values("sku_id")
        .annotate(
            active_offers=Count("id", filter=Q(status=Offer.Status.ACTIVE)),
            merchants=Count("merchant_id", filter=Q(status=Offer.Status.ACTIVE), distinct=True),
            platform_removed=Count(
                "id",
                filter=Q(status=Offer.Status.INACTIVE, removed_by_platform=True),
            ),
            self_operated_price=Min(
                "current_price",
                filter=Q(
                    status=Offer.Status.ACTIVE,
                    merchant_id=SELF_OPERATED_MERCHANT_ID,
                ),
            ),
            self_operated_cost=Min(
                "cost_price",
                filter=Q(
                    status=Offer.Status.ACTIVE,
                    merchant_id=SELF_OPERATED_MERCHANT_ID,
                ),
            ),
            lowest_active_price=Min("current_price", filter=Q(status=Offer.Status.ACTIVE)),
            lowest_active_cost=Min("cost_price", filter=Q(status=Offer.Status.ACTIVE)),
            # 本店（merchant_id）的成本：ACTIVE 的与任意状态（含已下架）的最低值。
            # 只有商家端传了 merchant_id 才用；管理端不传 → 下面置 None，行为不变。
            scope_cost_active=Min(
                "cost_price",
                filter=Q(status=Offer.Status.ACTIVE, merchant_id=merchant_id),
            )
            if merchant_id
            else Min("cost_price", filter=Q(pk__in=[])),
            scope_cost_any=Min("cost_price", filter=Q(merchant_id=merchant_id))
            if merchant_id
            else Min("cost_price", filter=Q(pk__in=[])),
        )
        .values_list(
            "sku_id",
            "active_offers",
            "merchants",
            "platform_removed",
            "self_operated_price",
            "self_operated_cost",
            "lowest_active_price",
            "lowest_active_cost",
            "scope_cost_active",
            "scope_cost_any",
        )
    ):
        stats[sku_id] = {
            "active_offers": active_offers,
            "merchants": merchants,
            "platform_removed": platform_removed,
            "self_operated_price": self_operated_price,
            "self_operated_cost": self_operated_cost,
            "lowest_active_price": lowest_active_price,
            "lowest_active_cost": lowest_active_cost,
            "scope": "merchant" if merchant_id else "platform",
            "scope_cost_active": scope_cost_active if merchant_id else None,
            "scope_cost_any": scope_cost_any if merchant_id else None,
        }
    return stats


def _product_category_breadcrumb(spu: Spu) -> list[dict]:
    """爬到的商品类目（最多两级），与购物端 category_breadcrumb 同构。"""

    breadcrumb = []
    node = spu.product_category
    while node is not None and len(breadcrumb) < 2:
        breadcrumb.append({"id": node.source_id, "name": node.name, "depth": node.depth})
        node = node.parent
    breadcrumb.reverse()
    return breadcrumb


def _gallery_urls(spu: Spu) -> list[str]:
    """商品全部图片：媒体库画廊（爬虫导入）在前，手工 image_urls 去重补后。"""

    from django.contrib.contenttypes.models import ContentType

    content_type = ContentType.objects.get_for_model(Spu)
    urls = [
        media_url(usage.asset.relative_path)
        for usage in MediaUsage.objects.select_related("asset")
        .filter(content_type=content_type, object_id=spu.pk, role="gallery")
        .order_by("sort_order", "pk")
    ]
    for url in spu.image_urls or []:
        if url and url not in urls:
            urls.append(url)
    return urls


class _PoolRowQueryset:
    """商品池规格行分页适配器（SKU 行 + 无规格 SPU 占位行的 UNION ALL）。

    只实现 ``paginate()`` 用到的 ``count()`` 与切片。计数分别对两个来源做
    ``COUNT``，避免 MySQL 先把 3.7 万行 UNION 结果整体物化再数
    （dev 实测 90ms → 30ms）；取页时才走 UNION + ORDER BY + LIMIT。

    2026-12-03：命中集不再带 ``row_search_rank`` 相关度列（6 段 CASE 会把
    标题子查询退化成 DEPENDENT SUBQUERY）；带关键词时同样用稳定排序
    ``row_no_category, -row_spu_pk, row_sku_pk``（主键索引友好）。
    """

    def __init__(self, sku_rows, orphan_rows, union):
        self._sku_rows = sku_rows
        self._orphan_rows = orphan_rows
        self._union = union

    def count(self):
        return self._sku_rows.count() + self._orphan_rows.count()

    def __getitem__(self, key):
        # row_no_category: 0=有主类目、1=未分类 → 未分类整体排到最后（M10）。
        return list(
            self._union.order_by("row_no_category", "-row_spu_pk", "row_sku_pk")[key]
        )


class AdminProductPoolView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.pool.manage"]
    view_permissions = ["catalog.pool.view"]

    # 列表只取页面真正用到的列（编辑弹窗也从行数据回填 description/images/specs）。
    # 不包含 SpuDetail 的 JSON 大字段——详情摘要由 ``_detail_summaries`` 用
    # JSON_LENGTH 单独算，见 2026-11-28 性能优化。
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

    # 2026-11-29 多规格一致化（R4 / Q6）：列表改为**一行一个规格（SKU）**。
    # 每行带 SKU 主键与规格标签，SPU 只作为同行的商品主档信息。
    #
    # 没有 SKU 的 SPU（管理端手工新建、爬虫尚未补规格）不会凭空产生规格行，
    # 但也不能从商品池里消失——否则新建商品后「保存即不见」。用一个
    # ``sku_id = NULL`` 的占位行把它带出来，前端按「无规格」渲染即可。
    # 两种行用 UNION ALL 合成一个可分页的结果集（外层只做 ORDER BY / COUNT /
    # LIMIT，Django 对 union queryset 支持这三种操作）。
    pool_status_listed = "LISTED"
    pool_status_platform_removed = "PLATFORM_REMOVED"
    pool_status_unlisted = "UNLISTED"
    pool_status_all = (
        pool_status_listed,
        pool_status_platform_removed,
        pool_status_unlisted,
    )

    row_fields = ("row_sku_pk", "row_spu_pk", "row_no_category")

    @staticmethod
    def _listed_sku_ids_subquery():
        """有 ACTIVE Offer 的 SKU id 集合（= 池状态 LISTED）。"""

        return Offer.objects.filter(status=Offer.Status.ACTIVE).values("sku_id")

    @classmethod
    def _platform_removed_sku_ids_subquery(cls):
        """平台下架且已无在售的 SKU id 集合（= 池状态 PLATFORM_REMOVED）。

        「有 ``removed_by_platform=True`` 的 INACTIVE Offer」且「没有 ACTIVE
        Offer」——与 ``get()`` 里 ``active_offers`` 为空但 ``platform_removed``
        非空的判法完全一致。写成可一次性物化的集合（而不是逐行 EXISTS）是
        实测选择：dev 库 3.6 万 SKU 下，逐行 EXISTS 的 COUNT 约 80ms，集合版
        约 55ms（MySQL 8 对物化子查询做半连接，避免 3 万次索引下潜）。
        """

        return (
            Offer.objects.filter(status=Offer.Status.INACTIVE, removed_by_platform=True)
            .exclude(sku_id__in=cls._listed_sku_ids_subquery())
            .values("sku_id")
        )

    def _pool_status_q(self, statuses, *, sku_level: bool):
        """把「行级池状态」翻译成可下推 SQL 的条件（2026-12-04）。

        语义与 ``get()`` 里写进每行 payload 的 ``pool_status`` **完全一致**，
        只是改成在数据库里判（对 Offer 的物化子查询），这样分页、LIMIT 与 COUNT
        都走同一份条件，不会出现「先取一页再在 Python 里筛掉」导致的行数/总数
        对不上：

        * ``LISTED``：该 SKU 有 ACTIVE Offer；
        * ``PLATFORM_REMOVED``：没有 ACTIVE Offer，但有
          ``removed_by_platform=True`` 的 INACTIVE Offer（可【恢复此规格】）；
        * ``UNLISTED``：两者都没有（或该 SPU 还没有 SKU 的占位行）。

        没传 / 全是未知值时返回 ``None``（= 不加条件，旧行为不变）。
        """

        wanted = {value for value in statuses if value in self.pool_status_all}
        if not wanted:
            return None
        if not sku_level:
            # 无规格占位行没有任何 Offer，池状态恒为 UNLISTED。
            if self.pool_status_unlisted in wanted:
                return Q(pk__isnull=False)
            return Q(pk__in=[])
        if wanted == {self.pool_status_listed, self.pool_status_unlisted}:
            # 「在售 + 未上架」= 排除平台已下架。用补集（NOT IN 平台下架集合）
            # 表达，比三项 OR 快一倍以上（这是「全部商品/草稿」tab 的热路径）。
            return ~Q(pk__in=Subquery(self._platform_removed_sku_ids_subquery()))
        clauses = []
        if self.pool_status_listed in wanted:
            clauses.append(Q(pk__in=Subquery(self._listed_sku_ids_subquery())))
        if self.pool_status_platform_removed in wanted:
            clauses.append(Q(pk__in=Subquery(self._platform_removed_sku_ids_subquery())))
        if self.pool_status_unlisted in wanted:
            clauses.append(
                ~Q(pk__in=Subquery(self._listed_sku_ids_subquery()))
                & ~Q(pk__in=Subquery(self._platform_removed_sku_ids_subquery()))
            )
        combined = clauses[0]
        for clause in clauses[1:]:
            combined |= clause
        return combined

    def _apply_pool_filters(self, queryset, request, *, sku_level: bool):
        """q / category / status / pool_status / activity 筛选，规格行与占位行同口径。

        ``sku_level=True`` 时 queryset 是 ``Sku``（字段要经 ``spu__``）；否则是
        ``Spu``。两种查询都只用于 UNION 的身份列，筛选逻辑保持与旧版完全一致：
        标题走子查询（避免 JOIN + DISTINCT 的 filesort）、类目按整棵子树匹配。

        G-05 / A-01（2026-12-02）：标题匹配不再用裸 ``title__icontains``，改走
        ``search_utils.build_title_search_q``——原词 / 紧凑词 / 标题归一化三路
        并集，与商家端同一份归一化（``iphone18`` 能搜到 ``iPhone 18``）。

        A-11（2026-12-02）：先判形态再分流（``search_utils.apply_text_or_id_filter``）。
        UUID 形态的查询（完整 36 位或前缀）**只走 ID 分支**：完整 UUID 走唯一索引
        等值匹配，前缀走左锚定 ``LIKE 'xxx%'``；不再拼
        ``public_id__icontains``（那是 UUID 列全模糊 cast → 全表扫，实测 1.5s）。

        2026-12-04：新增 ``pool_status``（逗号分隔，行级池状态）——
        【下架此规格】只把该 SKU 的 ACTIVE Offer 置 ``removed_by_platform=True``，
        **不改 SPU 状态**（2026-11-29 Q13=A），所以只按 ``status`` 过滤时
        「平台已下架」的规格行仍会留在「全部商品/可售」里。前端因此把
        ``pool_status`` 作为 tab 条件之一上送；不传时行为与旧版完全一致。
        默认 ``pool_status`` 与 ``status`` 是 **AND**；``status_match=any`` 时
        两者改为 **OR**（「已下架」tab 要同时看到整品下架和规格下架两类行）。
        """

        prefix = "spu__" if sku_level else ""
        query = (request.query_params.get("q") or "").strip()
        queryset = apply_text_or_id_filter(
            queryset,
            query,
            title_q_builder=lambda raw: build_title_search_q(raw, prefix=prefix),
            id_field=f"{prefix}public_id",
        )

        category = (request.query_params.get("category") or "").strip()
        if category == POOL_CATEGORY_UNCATEGORIZED:
            # 文档 04 M10：未分类 = SPU 主类目（平台类目树节点）为空。
            queryset = queryset.filter(**{f"{prefix}local_category__isnull": True})
        elif category:
            # 按整棵子树匹配：管理端筛选只展示父类目，而商品大量挂在二级类目上，
            # 只按父类目精确匹配会漏掉子类目商品。
            node = (
                LocalCategory.objects.filter(public_id=category).only("path").first()
                if _is_uuid(category)
                else LocalCategory.objects.filter(slug=category).only("path").first()
            )
            if node is None:
                return queryset.none()
            queryset = queryset.filter(**{f"{prefix}local_category__path__startswith": node.path})

        # 2026-12-03：status 支持逗号分隔多值（「全部商品」tab = ACTIVE,DRAFT，
        # 已下架只在「已下架」tab）。单值与 ALL 的旧语义保持不变。
        raw_status = (request.query_params.get("status") or "").strip().upper()
        statuses = [item for item in raw_status.split(",") if item and item != "ALL"]
        status_q = None
        if statuses:
            status_q = Q(**{f"{prefix}status": statuses[0]})
            for value in statuses[1:]:
                status_q |= Q(**{f"{prefix}status": value})

        raw_pool_status = (request.query_params.get("pool_status") or "").strip().upper()
        pool_statuses = [item for item in raw_pool_status.split(",") if item]
        pool_q = self._pool_status_q(pool_statuses, sku_level=sku_level)

        match_any = (request.query_params.get("status_match") or "").strip().lower() == "any"
        if status_q is not None and pool_q is not None and match_any:
            queryset = queryset.filter(status_q | pool_q)
        else:
            if status_q is not None:
                queryset = queryset.filter(status_q)
            if pool_q is not None:
                queryset = queryset.filter(pool_q)
        if request.query_params.get("activity") in {"1", "true"}:
            queryset = queryset.filter(**{f"{prefix}is_activity": True})
        return queryset

    def _row_queryset(self, request):
        # 文档 04 M10：默认排序把「未分类」整体排到最后（有类目的在前），
        # 两个来源都带同一个排序键，外层 UNION 才能统一 ORDER BY。
        # 2026-12-03：带关键词时也走同一稳定排序（不再带相关度列；FULLTEXT
        # 已在子查询里完成过滤，外层只按主键倒序，避免临时表 + filesort 叠加）。
        row_fields = self.row_fields
        sku_annotations = {
            "row_sku_pk": F("id"),
            "row_spu_pk": F("spu_id"),
            "row_no_category": Case(
                When(spu__local_category__isnull=True, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            ),
        }
        orphan_annotations = {
            "row_sku_pk": Value(None, output_field=IntegerField()),
            "row_spu_pk": F("id"),
            "row_no_category": Case(
                When(local_category__isnull=True, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            ),
        }
        sku_rows = (
            self._apply_pool_filters(Sku.objects.all(), request, sku_level=True)
            .annotate(**sku_annotations)
            .values(*row_fields)
            .order_by()
        )
        orphan_spu_rows = (
            self._apply_pool_filters(
                Spu.objects.filter(skus__isnull=True), request, sku_level=False
            )
            .annotate(**orphan_annotations)
            .values(*row_fields)
            .order_by()
        )
        # all=True → UNION ALL，规格行与占位行互不重复，MySQL 无需去重排序。
        # 排序：未分类标记升序（0 有类目 → 1 未分类）→ SPU 主键倒序（= 最近导入
        # 的商品在前，与旧版 -created_at 等价，爬虫导入时两列同序）→ 规格主键。
        # 同 SPU 的所有行共享 (row_no_category, row_spu_pk)，因此在结果里连续成块
        # （2026-12-01 起前端不再合并单元格，只用这层连续性画分组分隔线）。
        union = sku_rows.union(orphan_spu_rows, all=True)
        return _PoolRowQueryset(sku_rows, orphan_spu_rows, union)

    def get(self, request):
        rows, meta = paginate(self._row_queryset(request), request)
        sku_pks = [row["row_sku_pk"] for row in rows if row["row_sku_pk"] is not None]
        spu_pks = [row["row_spu_pk"] for row in rows]
        spus = {
            spu.pk: spu
            for spu in (
                Spu.objects.filter(pk__in=spu_pks)
                .select_related("local_category")
                .prefetch_related(
                    Prefetch(
                        "translations",
                        queryset=SpuTranslation.objects.only("spu_id", "locale", "title"),
                        to_attr="list_translations",
                    )
                )
                .only(*self.list_fields)
            )
        }
        skus = {
            sku.pk: sku
            for sku in Sku.objects.filter(pk__in=sku_pks).only(
                "id", "public_id", "specification", "status", "spu_id", "variant_price"
            )
        }
        images = _primary_images(spu_pks)
        # 一条 SQL 批量算每个规格的在售 Offer 数 / 商家数 / 平台下架 Offer 数，
        # 以及规格级价格（自营价 / 全部 ACTIVE 最低价 / 各自成本）。整页仍然只有
        # 这一条 Offer 聚合查询，价格不会为每行多查一次库。
        offer_stats = _offer_stats_for_skus(sku_pks)
        sku_counts = dict(
            Sku.objects.filter(spu_id__in=spu_pks)
            .values("spu_id")
            .annotate(total=Count("pk"))
            .values_list("spu_id", "total")
        )
        video_counts = dict(
            SpuVideo.objects.filter(spu_id__in=spu_pks)
            .values("spu_id")
            .annotate(total=Count("pk"))
            .values_list("spu_id", "total")
        )
        detail_summaries = _detail_summaries(spu_pks)
        items = []
        for row in rows:
            spu = spus.get(row["row_spu_pk"])
            if spu is None:
                continue
            sku = skus.get(row["row_sku_pk"]) if row["row_sku_pk"] is not None else None
            stats = offer_stats.get(row["row_sku_pk"])
            active_offers = (stats or _EMPTY_OFFER_STATS)["active_offers"]
            merchants = (stats or _EMPTY_OFFER_STATS)["merchants"]
            platform_removed = (stats or _EMPTY_OFFER_STATS)["platform_removed"]
            if active_offers:
                pool_status = self.pool_status_listed
            elif platform_removed:
                pool_status = self.pool_status_platform_removed
            else:
                pool_status = self.pool_status_unlisted
            spu.sku_total = sku_counts.get(spu.pk, 0)
            payload = _spu_payload(
                spu,
                images=[images[spu.pk]] if spu.pk in images else [],
                stores=merchants,
                detail_summary=_detail_summary_from_row(
                    detail_summaries.get(spu.pk),
                    video_count=video_counts.get(spu.pk, 0),
                ),
            )
            specification = (
                sku.specification if sku is not None and isinstance(sku.specification, dict) else {}
            )
            payload["sku_id"] = str(sku.public_id) if sku is not None else None
            payload["spec_label"] = _sku_spec_label(specification)
            payload["sku"] = (
                {
                    "id": str(sku.public_id),
                    "specification": specification,
                    "label": payload["spec_label"],
                    "status": sku.status,
                }
                if sku is not None
                else None
            )
            # 池状态（规格级）：LISTED=至少一个商家在售；PLATFORM_REMOVED=
            # 无在售且存在平台下架 Offer（可【恢复】）；UNLISTED=无人上架
            # （或该 SPU 还没有规格）。``Sku.status`` 恒为 ACTIVE，不表达下架。
            payload["pool_status"] = pool_status
            payload["sku_status"] = sku.status if sku is not None else None
            payload["active_offer_count"] = active_offers
            payload["platform_removed_offer_count"] = platform_removed
            # 规格级价格（2026-12-01）：一行一个 SKU，价格必须来自该规格自己的
            # Offer，否则同一 SPU 的每个规格行都会显示 SPU 建议价（多规格同价）。
            # 无规格占位行（sku_id=null）没有 Offer，自然回落到 SPU 价格。
            payload.update(_sku_price_fields(stats, spu, sku=sku))
            items.append(payload)
        return Response({"items": items, **meta})

    def post(self, request):
        payload = request.data or {}
        name = require(payload, "name", label="商品名称").strip()
        if len(name) > 80:
            raise StaffApiError(
                business_code="NAME_TOO_LONG", message="商品名称不能超过 80 个字。", status_code=400
            )
        # 成本价可选（2026-11-10）：爬虫商品没有成本价，留空 = NULL；
        # 填了则必须大于 0。零售价仍必填。
        cost = (
            parse_amount(payload["cost"], field="成本价")
            if payload.get("cost") not in (None, "")
            else None
        )
        if cost is not None and cost <= 0:
            raise StaffApiError(
                business_code="PRICE_INVALID", message="成本价必须大于 0。", status_code=400
            )
        price = parse_amount(payload.get("price"), field="零售价")
        if price <= 0:
            raise StaffApiError(
                business_code="PRICE_INVALID", message="零售价必须大于 0。", status_code=400
            )
        # A-07（2026-12-02 用户拍板）：不再拦截「零售价 < 成本价」，允许保存。
        # 负毛利由商家端按「零售价 × (1-折扣)」自行呈现，平台侧只做非阻断提示 + 审计。
        images, specs = _validated_media_payload(payload)
        category = _resolve_category(payload.get("category"))
        merchant_category = _consistent_merchant_category(
            category, _validated_merchant_category(payload.get("merchant_category"))
        )

        spu = Spu.objects.create(
            local_category=category,
            merchant_category=merchant_category,
            status=payload.get("status")
            if payload.get("status") in dict(Spu.Status.choices)
            else Spu.Status.ACTIVE,
            cost_price=cost,
            retail_price=price,
            is_activity=bool(payload.get("activity")),
            description=(payload.get("description") or "").strip(),
            image_urls=images,
            specs=specs,
        )
        SpuTranslation.objects.create(
            spu=spu,
            locale="zh-CN",
            title=name,
            description=spu.description,
        )
        record_audit(
            request=request,
            actor=request.staff_account,
            action="PRODUCT_CREATED",
            target_type="spu",
            target_id=str(spu.public_id),
            reason="",
            before_state={},
            after_state={
                "name": name,
                "cost": str(cost) if cost is not None else "",
                "price": str(price),
            },
        )
        _refresh_search_documents(spu)
        return Response({"product": _spu_payload(spu, images=images)}, status=201)


class AdminProductPoolDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.pool.manage"]
    view_permissions = ["catalog.pool.view"]

    def _get(self, public_id):
        spu = (
            Spu.objects.select_related("local_category", "detail", "product_category__parent")
            .prefetch_related("translations", "videos__video", "videos__poster")
            .filter(public_id=public_id)
            .first()
        )
        if spu is None:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND", message="商品不存在。", status_code=404
            )
        return spu

    def get(self, request, public_id):
        spu = self._get(public_id)
        spu.sku_total = spu.skus.count()
        images = _primary_images([spu.pk])
        stores = (
            Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE)
            .values("merchant_id")
            .distinct()
            .count()
        )
        detail = getattr(spu, "detail", None)
        videos = list(spu.videos.all())
        payload = _spu_payload(
            spu,
            images=[images[spu.pk]] if spu.pk in images else [],
            stores=stores,
            detail_summary=_detail_summary(detail, video_count=len(videos)),
        )
        payload["skus"] = [
            {
                "id": str(sku.public_id),
                "specification": sku.specification,
                "merchant_sku": sku.merchant_sku,
                "status": sku.status,
            }
            for sku in spu.skus.all()[:50]
        ]
        # --- 爬虫详情增量字段（只读展示，旧字段全部保留）---
        payload["gallery"] = _gallery_urls(spu)
        payload["content_sections"] = detail.content_sections if detail else []
        # content_sections 的来源（crawler/manual）：manual 表示管理端人工编辑过，
        # 爬虫重导入不会覆盖图文区块。
        payload["content_source"] = detail.content_source if detail else None
        payload["specification_tables"] = detail.specification_tables if detail else []
        payload["specifications"] = detail.specifications if detail else []
        # spec_options 的 sku_ids 与购物端一样映射为 Sku.public_id。
        payload["spec_options"] = _spec_options_payload(spu, detail.spec_options if detail else [])
        payload["ai_summary"] = detail.ai_summary if detail else ""
        payload["ai_summary_title"] = detail.ai_summary_title if detail else ""
        payload["ai_summary_tags"] = detail.ai_summary_tags if detail else []
        payload["videos"] = _video_payload(spu)
        # 爬到的商品类目（最多两级），只读参考。
        payload["product_category"] = _product_category_breadcrumb(spu)
        return Response({"product": payload})

    def patch(self, request, public_id):
        spu = self._get(public_id)
        payload = request.data or {}
        before = {
            "name": _title_for(spu),
            "cost": str(spu.cost_price),
            "price": str(spu.retail_price),
            "status": spu.status,
            "activity": spu.is_activity,
        }

        if "name" in payload:
            name = (payload.get("name") or "").strip()
            if not name:
                raise StaffApiError(
                    business_code="NAME_REQUIRED", message="商品名称不能为空。", status_code=400
                )
            translation = (
                spu.translations.filter(locale="zh-CN").first() or spu.translations.first()
            )
            if translation is None:
                SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=name)
            else:
                translation.title = name
                translation.save(update_fields=["title", "updated_at"])

        # 成本价可选（2026-11-10）：不带 cost 键 = 保持不变；带键且为空 = 清空
        # （爬虫商品本来就没有成本价）；带键且有值 = 必须是大于 0 的数字。
        if "cost" in payload:
            if payload.get("cost") in (None, ""):
                cost = None
            else:
                cost = parse_amount(payload["cost"], field="成本价")
                if cost <= 0:
                    raise StaffApiError(
                        business_code="PRICE_INVALID", message="成本价必须大于 0。", status_code=400
                    )
        else:
            cost = spu.cost_price
        price = (
            parse_amount(payload["price"], field="零售价")
            if payload.get("price") not in (None, "")
            else spu.retail_price
        )
        # A-07（2026-12-02）：零售价低于成本价**不再拦截**，只记一条审计供事后追溯。
        price_below_cost = cost is not None and price is not None and price < cost
        before_price = spu.retail_price
        before_cost = spu.cost_price
        if "cost" in payload:
            spu.cost_price = cost
        if "price" in payload:
            spu.retail_price = price
        if "category" in payload:
            spu.local_category = _resolve_category(payload.get("category"))
        if "merchant_category" in payload:
            spu.merchant_category = _consistent_merchant_category(
                spu.local_category,
                _validated_merchant_category(payload.get("merchant_category")),
            )
        elif "category" in payload:
            # 只改本地类目时同步重算商家端品类，避免留下「按旧类目推导」的过期值
            # （2026-11-29 商家端商品品类错配的根因）。根域无映射时置空 = 未分类，
            # 不用旧的父品类继续误导。
            spu.merchant_category = merchant_category_from_local(spu.local_category)
        if "description" in payload:
            spu.description = (payload.get("description") or "").strip()
        if "activity" in payload:
            spu.is_activity = bool(payload.get("activity"))
        if "status" in payload and payload.get("status") in dict(Spu.Status.choices):
            spu.status = payload["status"]
        # 2026-12-04：管理端编辑商品直接把状态改成 ACTIVE，也按整品上架口径
        # 处理报价（自营恢复、商家只清平台下架标记），与商品池【整品上架】一致。
        edit_publish_result = {
            "restored_self_offers": 0,
            "unblocked_merchant_offers": 0,
            "unblocked_merchants": 0,
        }
        if spu.status == Spu.Status.ACTIVE and before["status"] != Spu.Status.ACTIVE:
            edit_publish_result = _publish_spu_offers(spu)
        if "images" in payload or "specs" in payload:
            images, specs = _validated_media_payload(payload)
            spu.image_urls = images
            spu.specs = specs
        spu.save()
        # 品类/名称/价格/状态变化都要同步搜索文档，否则购物端类目页与搜索还是旧数据。
        _refresh_search_documents(spu)
        if "cost" in payload or "price" in payload:
            # 2026-12-03：改价必须同时落到**报价**上。商品池列表/商家端展示的
            # 零售价取自 Offer.current_price（自营优先 → 最低在售价 → SPU 兜底），
            # 以前这里只重算 cost_price，售价没人写 ⇒ 列表与商家端一直是旧价。
            # 只同步「跟随旧零售价」的报价（自营 + 售价 == 旧价的商家报价），
            # 商家自己定过不同价的规格保持不动，最后统一重算成本。
            from merchant_ops.services import sync_spu_offer_prices

            price_sync = sync_spu_offer_prices(spu, previous_retail_price=before_price)
            record_audit(
                request=request,
                actor=request.staff_account,
                action="PRODUCT_OFFER_PRICES_SYNCED",
                target_type="spu",
                target_id=str(spu.public_id),
                reason="平台改零售价后同步已上架报价",
                before_state={
                    "price": str(before_price) if before_price is not None else "",
                },
                after_state={
                    "price": str(spu.retail_price) if spu.retail_price is not None else "",
                    # mode=SINGLE_PRICE（整品一档价）/ PER_SPEC_PRICE（逐规格价，
                    # 只同步跟随旧零售价的那部分）；kept=保持不动的报价数。
                    "sync_mode": price_sync["mode"],
                    "priced": price_sync["priced"],
                    "kept": price_sync["kept"],
                    "cost_updated": price_sync["cost_updated"],
                },
            )

        if price_below_cost:
            record_audit(
                request=request,
                actor=request.staff_account,
                action="PRODUCT_PRICE_BELOW_COST",
                target_type="spu",
                target_id=str(spu.public_id),
                reason="零售价低于成本价（已允许保存，仅记录）",
                before_state={
                    "price": str(before_price) if before_price is not None else "",
                    "cost": str(before_cost) if before_cost is not None else "",
                },
                after_state={
                    "price": str(spu.retail_price) if spu.retail_price is not None else "",
                    "cost": str(spu.cost_price) if spu.cost_price is not None else "",
                },
            )

        # 图文详情（content_sections）人工编辑：保存进 SpuDetail 并标记
        # content_source=manual，此后爬虫重导入不再覆盖图文区块（docs/14 §9.9）。
        saved_sections = None
        if "content_sections" in payload:
            sections = _validated_content_sections(payload.get("content_sections"))
            existing_detail = SpuDetail.objects.filter(spu=spu).first()
            sections_before = len(existing_detail.content_sections or []) if existing_detail else 0
            detail, _created = SpuDetail.objects.get_or_create(spu=spu)
            detail.content_sections = sections
            detail.content_source = SpuDetail.ContentSource.MANUAL
            detail.save(update_fields=["content_sections", "content_source", "updated_at"])
            saved_sections = sections
            record_audit(
                request=request,
                actor=request.staff_account,
                action="PRODUCT_DETAIL_UPDATED",
                target_type="spu",
                target_id=str(spu.public_id),
                reason="",
                before_state={"section_count": sections_before},
                after_state={
                    "section_count": len(sections),
                    "content_source": SpuDetail.ContentSource.MANUAL,
                },
            )

        record_audit(
            request=request,
            actor=request.staff_account,
            action="PRODUCT_UPDATED",
            target_type="spu",
            target_id=str(spu.public_id),
            reason="",
            before_state=before,
            after_state={
                "name": _title_for(spu),
                "cost": str(spu.cost_price),
                "price": str(spu.retail_price),
                "status": spu.status,
                "activity": spu.is_activity,
                **edit_publish_result,
            },
        )
        response_payload = _spu_payload(spu, images=list(spu.image_urls or []))
        if (
            edit_publish_result["restored_self_offers"]
            or edit_publish_result["unblocked_merchant_offers"]
        ):
            response_payload.update(edit_publish_result)
        if saved_sections is not None:
            # 本次请求改过图文详情：回包带上保存后的区块，前端据此刷新抽屉。
            response_payload["content_sections"] = saved_sections
            response_payload["content_source"] = SpuDetail.ContentSource.MANUAL
        return Response({"product": response_payload})


def _restored_offer_values(offer, spu, *, now) -> dict:
    """把一条「平台下架」报价恢复在售时写回的字段（2026-12-04 最终口径）。

    **废止 2026-12-01 的「恢复不改价」旧口径（C4）**：用户 2026-12-04 拍板，
    平台重新上架 / 恢复规格时，恢复的报价一律按**当前规格零售价**重算——
    ``current_price`` / ``list_price`` = ``resolve_listing_price(sku)``
    （变体价优先、为空回退 SPU 零售价，见 AGENTS.md 定价铁律）；
    ``cost_price`` = ``ceil(价 × (1−商家折扣))``，**自营（merchant 1）恒为 None**
    （2026-12-04 成本铁律：平台成本不入系统）。

    ``listed_at`` 记为恢复时间，``removed_at`` / ``removed_by_platform`` 清空。
    价格完全缺失（无变体价且 SPU 无零售价）抛 400，调用方整笔回滚。
    """

    from catalog.pricing import resolve_listing_cost, resolve_listing_price
    from merchants.services import SELF_OPERATED_MERCHANT_ID

    price = resolve_listing_price(offer.sku, spu=spu)
    if price is None:
        raise StaffApiError(
            business_code="PRODUCT_PRICE_MISSING",
            message="商品缺少零售价，不能上架到购物端。",
            status_code=400,
        )
    values = {
        "status": Offer.Status.ACTIVE,
        "current_price": price,
        "list_price": price,
        "listed_at": now,
        "removed_at": None,
        "removed_by_platform": False,
        "updated_at": now,
    }
    values["cost_price"] = (
        None
        if offer.merchant_id == SELF_OPERATED_MERCHANT_ID
        else resolve_listing_cost(offer.merchant, offer.sku, price, spu=spu)
    )
    return values


def _apply_offer_updates(updates: list[tuple]) -> None:
    for offer, values in updates:
        Offer.objects.filter(pk=offer.pk).update(**values)


def _restore_self_operated_offers(spu, *, sku=None) -> int:
    """恢复自营（merchant 1）被平台下架的报价，返回恢复条数。

    2026-12-04 口径：整品上架 / 规格恢复时自营报价自动回到在售，价格取当前规格
    零售价、成本恒 NULL。自营是平台自己，不受商家「封店/接单中」限制。
    """

    queryset = Offer.objects.filter(
        merchant_id=SELF_OPERATED_MERCHANT_ID, removed_by_platform=True
    ).exclude(status=Offer.Status.ACTIVE)
    queryset = queryset.filter(sku=sku) if sku is not None else queryset.filter(sku__spu=spu)
    offers = list(queryset.select_related("merchant", "sku"))
    now = timezone.now()
    # 先全部算好（含价格缺失 400），再统一写库。
    updates = [(offer, _restored_offer_values(offer, spu, now=now)) for offer in offers]
    _apply_offer_updates(updates)
    return len(updates)


def _unblock_merchant_offers(spu, *, sku=None) -> tuple[int, int]:
    """整品上架时「解除封锁」商家报价：只清 ``removed_by_platform``。

    2026-12-04 用户口径：平台整品上架**不再代商家上架**——商家报价保持
    ``INACTIVE``，只把平台下架标记清掉，等商家到【商品上架中心】自行上架。
    返回 ``(解除封锁的报价数, 涉及商家数)``。
    """

    queryset = (
        Offer.objects.filter(removed_by_platform=True)
        .exclude(merchant_id=SELF_OPERATED_MERCHANT_ID)
        .exclude(status=Offer.Status.ACTIVE)
    )
    queryset = queryset.filter(sku=sku) if sku is not None else queryset.filter(sku__spu=spu)
    merchant_count = queryset.values("merchant_id").distinct().count()
    unblocked = queryset.update(removed_by_platform=False, updated_at=timezone.now())
    return unblocked, merchant_count


def _publish_spu_offers(spu) -> dict:
    """整品上架口径的报价处理（整品上架 / 单规格规格恢复 / SPU 非 ACTIVE 时恢复规格）。

    - 自营（merchant 1）：被平台下架的报价自动恢复 ACTIVE，价格=当前规格零售价，
      成本 NULL；
    - 商家：不自动上架，只清 ``removed_by_platform``、保持 ``INACTIVE``；
    - ``DRAFT``：不再自动开售（平台上架不再代商家上架）；
    - 商家自己下架（``removed_by_platform=False``）不动。
    """

    restored_self = _restore_self_operated_offers(spu)
    unblocked, merchants = _unblock_merchant_offers(spu)
    return {
        "restored_self_offers": restored_self,
        "unblocked_merchant_offers": unblocked,
        "unblocked_merchants": merchants,
    }


def _restore_sku_offers(sku) -> dict:
    """多规格商品「恢复此规格」：自动恢复该规格被平台下架的报价。

    2026-12-04 口径：自营 + 接单中的商家一律自动恢复 ACTIVE，并按当前规格零售价
    重算价格、成本按折扣重算（自营 NULL）；封店/关店商家的报价不动（计入 skipped）。
    商家自己下架、DRAFT 不处理。
    """

    from merchants.models import Merchant

    spu = sku.spu
    offers = list(
        Offer.objects.filter(sku=sku, removed_by_platform=True)
        .exclude(status=Offer.Status.ACTIVE)
        .select_related("merchant", "sku")
    )
    now = timezone.now()
    updates = []
    skipped = 0
    for offer in offers:
        if (
            offer.merchant_id != SELF_OPERATED_MERCHANT_ID
            and offer.merchant.onboarding_status != Merchant.OnboardingStatus.ACTIVE
        ):
            skipped += 1
            continue
        updates.append((offer, _restored_offer_values(offer, spu, now=now)))
    _apply_offer_updates(updates)
    return {"activated": len(updates), "skipped": skipped}


def _activate_offers_on_publish(spu) -> int:
    """兼容旧调用（同步脚本）：整品上架时自动恢复的自营报价条数。"""

    return _publish_spu_offers(spu)["restored_self_offers"]


class AdminProductPoolActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.pool.manage"]
    view_permissions = ["catalog.pool.view"]

    def post(self, request, public_id):
        spu = Spu.objects.filter(public_id=public_id).first()
        if spu is None:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND", message="商品不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        before = {"status": spu.status, "activity": spu.is_activity}
        publish_result = {
            "restored_self_offers": 0,
            "unblocked_merchant_offers": 0,
            "unblocked_merchants": 0,
        }
        with transaction.atomic():
            if action == "publish":
                # 2026-12-04 用户口径：整品上架不再代商家上架。自营报价自动恢复
                # （价格=当前规格零售价、成本 NULL）；商家报价只清平台下架标记、
                # 保持 INACTIVE，等商家到【商品上架中心】自行上架；DRAFT 不开售。
                publish_result = _publish_spu_offers(spu)
                spu.status = Spu.Status.ACTIVE
            elif action == "unpublish":
                spu.status = Spu.Status.INACTIVE
            elif action in {"mark_activity", "unmark_activity"}:
                # 活动商品管理（WP-42）：只打/去标记，不改变原品类。
                spu.is_activity = action == "mark_activity"
            else:
                raise StaffApiError(
                    business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
                )
            spu.save(
                update_fields=(
                    ["status", "updated_at"]
                    if action in {"publish", "unpublish"}
                    else ["is_activity", "updated_at"]
                )
            )
        # 迭代02：平台下架 → 商家端和购物端统一下掉——把该商品所有商家 ACTIVE
        # Offer 一并下架（removed_by_platform 留痕，历史行保留），并即时刷新搜索文档。
        cascade_offers = 0
        if action == "unpublish":
            cascade_offers = Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).update(
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
                removed_at=timezone.now(),
                updated_at=timezone.now(),
            )
        if action in {"publish", "unpublish"}:
            from catalog.search_services import refresh_spu_search_documents

            removed_docs = refresh_spu_search_documents(spu)
        else:
            removed_docs = 0
        if action in {"mark_activity", "unmark_activity"}:
            # 活动商品用活动折扣，标记变化后已上架商品的成本价要按新折扣重算。
            from merchant_ops.services import reprice_listed_offers

            reprice_listed_offers(spu=spu)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="PRODUCT_STATUS_CHANGED"
            if action in {"publish", "unpublish"}
            else "PRODUCT_ACTIVITY_MARKED",
            target_type="spu",
            target_id=str(spu.public_id),
            reason="",
            before_state=before,
            after_state={
                "status": spu.status,
                "activity": spu.is_activity,
                **publish_result,
                "cascade_removed_offers": cascade_offers,
                "removed_search_documents": removed_docs,
            },
        )
        payload = _spu_payload(spu, images=list(spu.image_urls or []))
        if action == "publish":
            # 2026-12-04：自营恢复条数 / 商家解锁条数与商家数（管理端确认文案用）。
            payload.update(publish_result)
        if action == "unpublish":
            payload["cascade_removed_offers"] = cascade_offers
        return Response({"product": payload})


class AdminSkuActionsView(OpsAPIView):
    """商品池「规格级」下架 / 恢复（2026-11-29 多规格一致化 R4；2026-12-04 重定口径）。

    - ``unpublish``：该 SKU 在**所有商家**的 ACTIVE Offer → INACTIVE +
      ``removed_by_platform=True`` + ``removed_at=now``；若该 SPU 还有其它规格在售
      则只下架本规格；**最后一个在售规格被下架（0 可售规格）时自动升格整品下架**
      （SPU→INACTIVE）。**单规格商品的规格级下架直接等同整品下架**（SPU→INACTIVE，
      级联该商品全部在售报价）。
    - ``publish``：多规格且 SPU 在售时，恢复**本规格**被平台下架的报价（自营 +
      接单中商家），价格=当前规格零售价、成本按折扣重算（自营 NULL）；若 SPU
      不是 ACTIVE（含被自动升格整品下架、单规格商品），按**整品上架口径**处理：
      自营报价自动恢复，商家报价只清平台下架标记、保持 INACTIVE 等商家自行上架。
    ``Sku.status`` 两种动作都**不变**（不可售由 Offer 表达，Q16）。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.pool.manage"]
    view_permissions = ["catalog.pool.view"]

    def post(self, request, sku_public_id):
        sku = Sku.objects.select_related("spu").filter(public_id=sku_public_id).first()
        if sku is None:
            raise StaffApiError(
                business_code="SKU_NOT_FOUND", message="规格不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        if action not in {"publish", "unpublish"}:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )

        spu = sku.spu
        before = {
            "sku_status": sku.status,
            "spu_status": spu.status,
            "active_offers": Offer.objects.filter(sku=sku, status=Offer.Status.ACTIVE).count(),
            "platform_removed_offers": Offer.objects.filter(
                sku=sku, removed_by_platform=True
            ).count(),
        }
        # 单规格商品：规格级动作 = 整品动作（2026-12-04 Q7/Q8）。
        single_spec = spu.skus.count() == 1
        changed_offers = 0
        skipped_offers = 0
        unblocked_offers = 0
        unblocked_merchants = 0
        auto_unpublished = False
        whole_publish = False
        with transaction.atomic():
            if action == "unpublish":
                if single_spec:
                    changed_offers = Offer.objects.filter(
                        sku__spu=spu, status=Offer.Status.ACTIVE
                    ).update(
                        status=Offer.Status.INACTIVE,
                        removed_by_platform=True,
                        removed_at=timezone.now(),
                        updated_at=timezone.now(),
                    )
                    spu.status = Spu.Status.INACTIVE
                    spu.save(update_fields=["status", "updated_at"])
                else:
                    changed_offers = Offer.objects.filter(
                        sku=sku, status=Offer.Status.ACTIVE
                    ).update(
                        status=Offer.Status.INACTIVE,
                        removed_by_platform=True,
                        removed_at=timezone.now(),
                        updated_at=timezone.now(),
                    )
                    # 最后一个在售规格被下架（0 可售规格）→ 自动升格整品下架。
                    if (
                        spu.status == Spu.Status.ACTIVE
                        and not Offer.objects.filter(
                            sku__spu=spu, status=Offer.Status.ACTIVE
                        ).exists()
                    ):
                        spu.status = Spu.Status.INACTIVE
                        spu.save(update_fields=["status", "updated_at"])
                        auto_unpublished = True
            elif single_spec or spu.status != Spu.Status.ACTIVE:
                # 单规格商品 / 整品已下架（含自动升格）→ 整品上架口径：
                # 自营自动恢复，商家只清平台下架标记后自行上架。
                whole_publish = True
                result = _publish_spu_offers(spu)
                changed_offers = result["restored_self_offers"]
                unblocked_offers = result["unblocked_merchant_offers"]
                unblocked_merchants = result["unblocked_merchants"]
                spu.status = Spu.Status.ACTIVE
                spu.save(update_fields=["status", "updated_at"])
            else:
                # 多规格且 SPU 在售：恢复本规格被平台下架的报价（自营+接单中商家）。
                result = _restore_sku_offers(sku)
                changed_offers = result["activated"]
                skipped_offers = result["skipped"]
        # 规格级下架/恢复会改变该 SPU 的可售规格集合，购物端文档必须即时重建
        # （全部规格不可售时 refresh 会删除该 SPU 文档，PDP 仍可 200 打开）。
        from catalog.search_services import refresh_spu_search_documents

        removed_docs = refresh_spu_search_documents(spu)
        sku.refresh_from_db(fields=["status"])
        spu.refresh_from_db(fields=["status"])
        record_audit(
            request=request,
            actor=request.staff_account,
            action="SKU_STATUS_CHANGED",
            target_type="sku",
            target_id=str(sku.public_id),
            reason=(request.data or {}).get("reason") or "",
            before_state=before,
            after_state={
                "action": action,
                "sku_status": sku.status,
                "spu_status": spu.status,
                "changed_offers": changed_offers,
                "skipped_offers": skipped_offers,
                "unblocked_merchant_offers": unblocked_offers,
                "auto_unpublished": auto_unpublished,
                "whole_publish": whole_publish,
                "removed_search_documents": removed_docs,
            },
            tenant_type="spu",
            tenant_id=str(spu.public_id),
        )
        payload = _sku_payload(sku)
        payload["status"] = sku.status
        payload["product"] = {"id": str(spu.public_id)}
        payload["product_status"] = spu.status
        payload["action"] = action
        payload["changed_offers"] = changed_offers
        payload["skipped_offers"] = skipped_offers
        payload["restored_self_offers"] = changed_offers if whole_publish else 0
        payload["unblocked_merchant_offers"] = unblocked_offers
        payload["unblocked_merchants"] = unblocked_merchants
        payload["whole_publish"] = whole_publish
        payload["auto_unpublished"] = auto_unpublished
        payload["removed_search_documents"] = removed_docs
        return Response({"sku": payload})


# --------------------------------------------------------------------------
# A04 商家商品管理
# --------------------------------------------------------------------------


def _admin_listing_item(offer: Offer) -> dict:
    sku_payload = _sku_payload(offer.sku)
    return {
        "id": str(offer.public_id),
        "merchant": {
            "id": str(offer.merchant.public_id),
            "name": offer.merchant.display_name,
        },
        "product": {
            "id": str(offer.sku.spu.public_id),
            "name": _title_for(offer.sku.spu),
            "category": _category_payload(offer.sku.spu.local_category),
            "images": list(offer.sku.spu.image_urls or []),
            "description": offer.sku.spu.description,
            "specs": list(offer.sku.spu.specs or []),
        },
        "status": "LISTED" if offer.status == Offer.Status.ACTIVE else "REMOVED",
        # 2026-11-29：一个规格一条记录，必须带出 SKU 规格否则同名多行不可区分。
        "sku": sku_payload,
        "spec_label": sku_payload["label"],
        "cost": money_str(offer.cost_price) if offer.cost_price is not None else None,
        "price": money_str(offer.current_price),
        "currency": offer.currency.code,
        "listed_at": iso(offer.listed_at),
        "removed_at": iso(offer.removed_at),
        "removed_by_platform": offer.removed_by_platform,
    }


# --------------------------------------------------------------------------
# 2026-11-29 多规格一致化（R3 / Q10）：管理端「商家商品管理」按 SPU 聚合
#
# ``GET /admin/merchant-listings?group=spu`` 一行 = 商家 × SPU；不带 group 时
# 保持原「一行一个 Offer」行为（旧前端/旧书签不受影响）。聚合在 SQL 里做
# （values + annotate），每页查询数与页大小无关：
#   1) COUNT 聚合（分页 total = 商家×SPU 组合数）
#   2) 本页聚合行
#   3) 商家（IN 批量）
#   4) SPU 主档 + 分类 + 翻译标题（prefetch）
#   5) 主图 / 6) card 派生图（_primary_images 内部最多 2 条）
#   7) 本页 SPU 的 ACTIVE 规格（详情 variants 的全集）
#   8) 本页商家在这些 SPU 上的全部 Offer（映射规格状态）
# --------------------------------------------------------------------------
ADMIN_SPU_STATUS_LISTED = "LISTED"
ADMIN_SPU_STATUS_PARTIAL = "PARTIAL"
ADMIN_SPU_STATUS_REMOVED = "REMOVED"

ADMIN_VARIANT_LISTED = "LISTED"
ADMIN_VARIANT_PLATFORM_REMOVED = "PLATFORM_REMOVED"
ADMIN_VARIANT_UNLISTED = "UNLISTED"


def _admin_grouped_listing_queryset(request):
    """商家 × SPU 聚合 queryset（筛选语义与逐 Offer 口径一致）。"""

    queryset = Offer.objects.all()
    merchant_query = (request.query_params.get("merchant") or "").strip()
    if merchant_query:
        queryset = queryset.filter(
            Q(merchant__public_id__iexact=merchant_query)
            | Q(merchant__display_name__icontains=merchant_query)
        )
    # ``q``：商家编号/店名 + 商品标题/商品 UUID，保持可搜索下拉框的旧体验。
    # 标题走 ``build_title_search_q``（A-01/G-05 归一化口径），UUID 分支不变。
    query = (request.query_params.get("q") or "").strip()
    if query:
        condition = Q(merchant__display_name__icontains=query) | Q(
            merchant__public_id__icontains=query
        )
        title_condition = build_title_search_q(query, prefix="sku__spu__")
        if title_condition is not None:
            condition |= title_condition
        try:
            condition |= Q(sku__spu__public_id=uuid.UUID(query))
        except ValueError:
            condition |= Q(sku__spu__public_id__icontains=query)
        queryset = queryset.filter(condition)
    product_query = (request.query_params.get("product") or "").strip()
    if product_query:
        # 2026-12-03（用户口径）：能解析为 UUID → 精确匹配；否则当作商品名搜索，
        # 不再抛 PRODUCT_ID_INVALID（前端下拉允许直接输入名称）。
        parsed_product = parse_uuid(product_query)
        if parsed_product is not None:
            queryset = queryset.filter(sku__spu__public_id=parsed_product)
        else:
            title_condition = build_title_search_q(product_query, prefix="sku__spu__")
            if title_condition is not None:
                queryset = queryset.filter(title_condition)
    grouped = queryset.values("merchant_id", "sku__spu_id").annotate(
        active_count=Count("id", filter=Q(status=Offer.Status.ACTIVE)),
        offer_total=Count("id"),
        price_min=Min("current_price", filter=Q(status=Offer.Status.ACTIVE)),
        price_max=Max("current_price", filter=Q(status=Offer.Status.ACTIVE)),
        any_price_min=Min("current_price"),
        any_price_max=Max("current_price"),
        cost_min=Min("cost_price", filter=Q(status=Offer.Status.ACTIVE)),
        cost_max=Max("cost_price", filter=Q(status=Offer.Status.ACTIVE)),
        last_updated=Max("updated_at"),
        last_listed_at=Max("listed_at", filter=Q(status=Offer.Status.ACTIVE)),
    )
    # 现有前端只有「在售 / 已下架」两个 tab，语义与旧逐 Offer 行为保持一致。
    status = (request.query_params.get("status") or "").strip().upper()
    if status == "LISTED":
        grouped = grouped.filter(active_count__gt=0)
    elif status == "REMOVED":
        grouped = grouped.filter(active_count=0)
    return grouped.order_by("-last_updated", "-merchant_id", "-sku__spu_id")


def _admin_spu_listing_payload(request) -> dict:
    rows, meta = paginate(_admin_grouped_listing_queryset(request), request, default_size=12)
    if not rows:
        return {"items": [], **meta}

    from merchants.models import Merchant

    merchant_ids = {row["merchant_id"] for row in rows}
    spu_ids = {row["sku__spu_id"] for row in rows}
    merchants = {
        merchant.pk: merchant
        for merchant in Merchant.objects.filter(pk__in=merchant_ids).only(
            "id", "public_id", "display_name"
        )
    }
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
                "specs",
                "status",
                "local_category__public_id",
                "local_category__name",
                "local_category__name_zh",
                "local_category__name_en",
                "local_category__path",
            )
        )
    }
    images = _primary_images(list(spu_ids), prefer_variant=True)
    # 可售规格总数 = 该 SPU 的 ACTIVE SKU 数（与商家端 total_sku_count 同口径）。
    total_sku_counts = dict(
        Sku.objects.filter(spu_id__in=spu_ids, status=Sku.Status.ACTIVE)
        .values_list("spu_id")
        .annotate(total=Count("id"))
    )
    # 详情要列出**全部**在售规格，未上架的标 UNLISTED、平台下架的标
    # PLATFORM_REMOVED（R3.2：这里也是唯一展示已下架规格的地方）。
    skus_by_spu: dict = {}
    for sku in (
        Sku.objects.filter(spu_id__in=spu_ids, status=Sku.Status.ACTIVE)
        .only("id", "public_id", "spu_id", "specification")
        .order_by("spu_id", "pk")
    ):
        skus_by_spu.setdefault(sku.spu_id, []).append(sku)
    offers_by_pair: dict = {}
    for offer in (
        Offer.objects.filter(merchant_id__in=merchant_ids, sku__spu_id__in=spu_ids)
        .select_related("sku")
        .only(
            "id",
            "public_id",
            "status",
            "current_price",
            "cost_price",
            "listed_at",
            "removed_at",
            "removed_by_platform",
            "merchant_id",
            "sku_id",
            "sku__id",
            "sku__spu_id",
        )
        .order_by("sku__pk", "pk")
    ):
        pair_offers = offers_by_pair.setdefault((offer.merchant_id, offer.sku.spu_id), {})
        # 同一规格理论上只有一条 GB Offer；多市场历史数据取第一条即可。
        pair_offers.setdefault(offer.sku_id, offer)

    items = []
    for row in rows:
        merchant = merchants.get(row["merchant_id"])
        spu = spus.get(row["sku__spu_id"])
        if merchant is None or spu is None:  # 并发删除的防御：跳过而不是 500
            continue
        pair_offers = offers_by_pair.get((merchant.pk, spu.pk), {})
        variants = []
        listed_count = 0
        for sku in skus_by_spu.get(spu.pk, []):
            offer = pair_offers.get(sku.id)
            if offer is None:
                variant_status = ADMIN_VARIANT_UNLISTED
            elif offer.status == Offer.Status.ACTIVE:
                variant_status = ADMIN_VARIANT_LISTED
                listed_count += 1
            elif offer.removed_by_platform:
                variant_status = ADMIN_VARIANT_PLATFORM_REMOVED
            else:
                variant_status = ADMIN_VARIANT_UNLISTED
            variants.append(
                {
                    "offer_id": str(offer.public_id) if offer is not None else None,
                    "sku_id": str(sku.public_id),
                    "spec_label": _sku_spec_label(
                        sku.specification if isinstance(sku.specification, dict) else {}
                    ),
                    "specification": sku.specification or {},
                    "status": variant_status,
                    "price": money_str(offer.current_price) if offer is not None else None,
                    "cost": money_str(offer.cost_price)
                    if offer is not None and offer.cost_price is not None
                    else None,
                    "removed_by_platform": bool(offer.removed_by_platform)
                    if offer is not None
                    else False,
                    "listed_at": iso(offer.listed_at) if offer is not None else None,
                    "removed_at": iso(offer.removed_at) if offer is not None else None,
                }
            )
        total_spec_count = total_sku_counts.get(spu.pk, 0)
        listed_spec_count = row["active_count"]
        if listed_spec_count <= 0:
            row_status = ADMIN_SPU_STATUS_REMOVED
        elif listed_spec_count >= total_spec_count:
            row_status = ADMIN_SPU_STATUS_LISTED
        else:
            row_status = ADMIN_SPU_STATUS_PARTIAL
        price_min = row["price_min"] if row["price_min"] is not None else row["any_price_min"]
        price_max = row["price_max"] if row["price_max"] is not None else row["any_price_max"]
        image = images.get(spu.pk, "")
        title = _title_for(spu)
        items.append(
            {
                "id": f"{merchant.pk}:{spu.pk}",
                "merchant": {"id": str(merchant.public_id), "name": merchant.display_name},
                "product": {
                    "id": str(spu.public_id),
                    "public_id": str(spu.public_id),
                    "name": title,
                    "image": image,
                    "category": _category_payload(spu.local_category),
                    "images": list(spu.image_urls or []),
                },
                "listed_spec_count": listed_spec_count,
                "total_spec_count": total_spec_count,
                "status": row_status,
                "price_min": money_str(price_min) if price_min is not None else None,
                "price_max": money_str(price_max) if price_max is not None else None,
                "cost_min": money_str(row["cost_min"]) if row["cost_min"] is not None else None,
                "cost_max": money_str(row["cost_max"]) if row["cost_max"] is not None else None,
                "listed_at": iso(row["last_listed_at"]),
                "updated_at": iso(row["last_updated"]),
                "variants": variants,
            }
        )
    return {"items": items, **meta}


class AdminMerchantListingsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.listings.manage"]
    view_permissions = ["catalog.listings.view"]
    # 2026-11-29 性能：列表按 updated_at DESC 排序，必须让 MySQL 走
    # ``offer_updated_id_idx`` 反向扫描。实测「一次 SELECT 六张表全部列」时优化器
    # 放弃该索引改走全表 filesort（dev 单条 SQL 443ms，占接口 439ms 的 98%）；
    # 只取页面真正用到的列后同一 SQL 走索引 5ms。
    list_fields = (
        "id",
        "public_id",
        "status",
        "cost_price",
        "current_price",
        "listed_at",
        "removed_at",
        "removed_by_platform",
        "currency_id",
        "merchant_id",
        "sku_id",
        # 2026-11-29 规格可辨识：列表要显示 SKU 规格标签，public_id/specification
        # 必须进 .only()，否则每行再回查一次 SKU（查询数会增加）。
        "sku__public_id",
        "sku__specification",
        "merchant__public_id",
        "merchant__display_name",
        "sku__spu_id",
        "sku__spu__public_id",
        "sku__spu__description",
        "sku__spu__image_urls",
        "sku__spu__specs",
        "sku__spu__local_category_id",
        "sku__spu__local_category__public_id",
        "sku__spu__local_category__name",
        "sku__spu__local_category__name_zh",
        "sku__spu__local_category__name_en",
        "sku__spu__local_category__path",
        "currency__code",
    )

    def _queryset(self, request):
        queryset = (
            Offer.objects.select_related("merchant", "sku__spu__local_category", "currency")
            .only(*self.list_fields)
            .prefetch_related("sku__spu__translations")
        )
        merchant_query = (request.query_params.get("merchant") or "").strip()
        if merchant_query:
            # 商家 ID 已改为 MER+6 位数字，不再是 UUID：ID 精确匹配或店名模糊匹配。
            queryset = queryset.filter(
                Q(merchant__public_id__iexact=merchant_query)
                | Q(merchant__display_name__icontains=merchant_query)
            )
        product_query = (request.query_params.get("product") or "").strip()
        if product_query:
            # 2026-12-03（用户口径）：UUID → 精确匹配；否则按商品名搜索
            # （与 ?group=spu 分支同一口径，不再抛 PRODUCT_ID_INVALID）。
            parsed_product = parse_uuid(product_query)
            if parsed_product is not None:
                queryset = queryset.filter(sku__spu__public_id=parsed_product)
            else:
                title_condition = build_title_search_q(product_query, prefix="sku__spu__")
                if title_condition is not None:
                    queryset = queryset.filter(title_condition)
        status = (request.query_params.get("status") or "").strip().upper()
        if status == "LISTED":
            queryset = queryset.filter(status=Offer.Status.ACTIVE)
        elif status == "REMOVED":
            queryset = queryset.filter(status=Offer.Status.INACTIVE)
        return queryset.order_by("-updated_at", "-pk")

    def get(self, request):
        # 2026-11-29 多规格一致化：?group=spu 一行 = 商家 × SPU（R3/Q10）。
        # 不带 group 时保持原逐 Offer 行为，旧前端/旧书签不受影响。
        if (request.query_params.get("group") or "").strip().lower() == "spu":
            return Response(_admin_spu_listing_payload(request))
        rows, meta = paginate(self._queryset(request), request, default_size=12)
        return Response(
            {
                "items": [_admin_listing_item(offer) for offer in rows],
                **meta,
            }
        )


class AdminMerchantListingActionsView(OpsAPIView):
    """管理端商家商品动作。

    - ``action=remove``：按 Offer public_id 单条下架（2026-11-29 之前的既有行为，
      保留不动）；
    - ``action=list|unlist``：按 **SPU public_id** 的整批动作（2026-11-29 多规格
      一致化 R3/Q18），body 需要 ``merchant_id``。两条路由共用同一个 path，
      因为两者都是 UUID 且语义由 ``action`` 完全区分，前端契约保持
      ``POST /admin/merchant-listings/<spu_public_id>/actions`` 不变。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.listings.manage"]
    view_permissions = ["catalog.listings.view"]

    def post(self, request, public_id):
        from django.utils import timezone

        action = ((request.data or {}).get("action") or "").strip().lower()
        if action in {"list", "unlist"}:
            return self._batch_spu_action(request, public_id, action)

        offer = (
            Offer.objects.select_related("merchant", "sku__spu").filter(public_id=public_id).first()
        )
        if offer is None:
            raise StaffApiError(
                business_code="LISTING_NOT_FOUND", message="店铺商品关系不存在。", status_code=404
            )
        if action != "remove":
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )
        if offer.status != Offer.Status.ACTIVE:
            # 幂等：重复下架不重复写时间与日志。
            return Response({"listing": {"id": str(offer.public_id), "status": "REMOVED"}})

        before = {"status": "LISTED"}
        offer.status = Offer.Status.INACTIVE
        offer.removed_at = timezone.now()
        # 与整批 unlist 同一语义：管理端「商家商品管理」的下架是**商家侧下架**
        # （removed_by_platform=False），可由同一入口的整批【上架】恢复。
        # 商品池（整品/规格级）的**平台下架**才置 True，两者互不干扰。
        offer.removed_by_platform = False
        offer.save(update_fields=["status", "removed_at", "removed_by_platform", "updated_at"])
        # 迭代02：单商家下架后购物端该商家此商品不再展示——即时刷新搜索文档。
        from catalog.search_services import refresh_spu_search_documents

        removed_docs = refresh_spu_search_documents(offer.sku.spu)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="LISTING_REMOVED",
            target_type="offer",
            target_id=str(offer.public_id),
            reason=(request.data or {}).get("reason") or "",
            before_state=before,
            after_state={"status": "REMOVED", "removed_search_documents": removed_docs},
            tenant_type="merchant",
            tenant_id=str(offer.merchant.public_id),
        )
        return Response({"listing": {"id": str(offer.public_id), "status": "REMOVED"}})

    def _batch_spu_action(self, request, spu_public_id, action):
        """商家 × SPU 的整批上架 / 整批平台下架（记录保留，可恢复）。"""

        from merchants.models import Merchant

        spu = (
            Spu.objects.select_related("local_category")
            .prefetch_related("skus", "translations")
            .filter(public_id=spu_public_id)
            .first()
        )
        if spu is None:
            raise StaffApiError(
                business_code="PRODUCT_NOT_FOUND", message="商品不存在。", status_code=404
            )
        merchant_id = str((request.data or {}).get("merchant_id") or "").strip()
        if not merchant_id:
            raise StaffApiError(
                business_code="FIELD_REQUIRED", message="merchant_id 不能为空。", status_code=400
            )
        merchant = Merchant.objects.filter(public_id__iexact=merchant_id).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        merchant_payload = {"id": str(merchant.public_id), "name": merchant.display_name}
        product_payload = {"id": str(spu.public_id), "name": _title_for(spu)}
        reason = (request.data or {}).get("reason") or ""

        if action == "list":
            # 与商家端 POST /merchant/listings 共用同一实现（价格/跳过口径不分叉）。
            from merchant_ops.listing_services import list_spu_for_merchant

            listed_offers, skipped = list_spu_for_merchant(
                merchant, spu, request=request, actor=request.staff_account
            )
            from catalog.search_services import refresh_spu_search_documents

            refresh_spu_search_documents(spu)
            record_audit(
                request=request,
                actor=request.staff_account,
                action="LISTING_BATCH_LISTED",
                target_type="spu",
                target_id=str(spu.public_id),
                reason=reason,
                before_state={},
                after_state={
                    "merchant": str(merchant.public_id),
                    "listed": len(listed_offers),
                    "skipped": len(skipped),
                },
                tenant_type="merchant",
                tenant_id=str(merchant.public_id),
            )
            return Response(
                {
                    "action": "list",
                    "merchant": merchant_payload,
                    "product": product_payload,
                    "listed": len(listed_offers),
                    "skipped": skipped,
                }
            )

        # action == "unlist"：该商家该 SPU 的全部在售 Offer 一起下架。
        # Q4 用户口径：整批下架 = **商家侧下架**（记录保留、状态标记），不是平台
        # 下架；因此 ``removed_by_platform=False``。否则同一入口的【上架】会把它
        # 当成「商家不能复活的平台下架」跳过，造成「整批下架后上架不回来」(C4)。
        # 平台下架只由商品池（整品/规格级）负责，两套语义互不混淆。
        now = timezone.now()
        removed = Offer.objects.filter(
            merchant=merchant, sku__spu=spu, status=Offer.Status.ACTIVE
        ).update(
            status=Offer.Status.INACTIVE,
            removed_by_platform=False,
            removed_at=now,
            updated_at=now,
        )
        from catalog.search_services import refresh_spu_search_documents

        removed_docs = refresh_spu_search_documents(spu)
        record_audit(
            request=request,
            actor=request.staff_account,
            action="LISTING_BATCH_REMOVED",
            target_type="spu",
            target_id=str(spu.public_id),
            reason=reason,
            before_state={},
            after_state={
                "merchant": str(merchant.public_id),
                "removed_offers": removed,
                "removed_search_documents": removed_docs,
            },
            tenant_type="merchant",
            tenant_id=str(merchant.public_id),
        )
        return Response(
            {
                "action": "unlist",
                "merchant": merchant_payload,
                "product": product_payload,
                "removed_offers": removed,
                "removed_search_documents": removed_docs,
            }
        )


# --------------------------------------------------------------------------
# 共用校验
# --------------------------------------------------------------------------


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def _resolve_category(value) -> LocalCategory | None:
    if not value:
        return None
    queryset = LocalCategory.objects.all()
    if _is_uuid(str(value)):
        return queryset.filter(public_id=value).first()
    return queryset.filter(slug=str(value)).first()


def _validated_merchant_category(value) -> str:
    raw = (value or "").strip().upper()
    if raw and raw not in Spu.MerchantCategory.values:
        raise StaffApiError(
            business_code="MERCHANT_CATEGORY_INVALID",
            message="无效的商家端品类。",
            status_code=400,
        )
    return raw


def _consistent_merchant_category(category: LocalCategory | None, provided: str) -> str:
    """商家端品类必须等于本地类目根域的显式映射（2026-11-29）。

    根域有映射时以映射为准并校验人工传入值；根域没有映射（如历史食品根
    ``world-foods``）时保留人工值，不臆测兜底。
    """

    expected = merchant_category_from_local(category)
    if expected:
        if provided and provided != expected:
            raise StaffApiError(
                business_code="MERCHANT_CATEGORY_MISMATCH",
                message="商家端品类必须与所选本地类目的根类目一致。",
                status_code=400,
            )
        return expected
    return provided


def _refresh_search_documents(spu) -> None:
    """商品池改动后同步购物端搜索/类目文档（失败不影响商品本身保存）。"""

    from catalog.search_services import refresh_spu_search_documents

    try:
        refresh_spu_search_documents(spu)
    except ValueError:
        # 市场默认语言缺失等历史数据问题不应阻断后台保存。
        return


# --- 图文详情（content_sections）人工编辑的校验上限（2026-11-10）---
# 2026-11-27 上限放宽：子标题 200→1000，段落 5000→50000（管理端编辑商品实测反馈原上限太紧）。
# 2026-12-02：单区块图片 20→100（运营反馈多图详情被卡在 20 张）。
MAX_CONTENT_SECTIONS = 50
MAX_CONTENT_BLOCKS = 100
MAX_SECTION_IMAGES = 100
MAX_SECTION_TITLE_LEN = 120
MAX_HEADING_LEN = 1000
MAX_PARAGRAPH_LEN = 50000
CONTENT_BLOCK_TYPES = ("heading", "paragraph")


def _validated_content_sections(value) -> list:
    """校验管理端提交的图文详情，结构与爬虫 payload 一致（docs/14 §7.7）。

    ``[{title, blocks: [{type: "heading"|"paragraph", text}], images: [...]}]``；
    图片必须是本地上传返回的 ``/media/...`` URL（不允许第三方 CDN），
    空文本块被静默丢弃，其余不合结构/超长/非法 URL 一律 400。
    """

    if not isinstance(value, list):
        raise StaffApiError(
            business_code="CONTENT_SECTIONS_INVALID",
            message="图文详情必须是数组。",
            status_code=400,
        )
    if len(value) > MAX_CONTENT_SECTIONS:
        raise StaffApiError(
            business_code="CONTENT_SECTIONS_TOO_MANY",
            message=f"图文详情最多 {MAX_CONTENT_SECTIONS} 个区块。",
            status_code=400,
        )
    media_prefix = settings.MEDIA_URL
    sections = []
    for raw_section in value:
        if not isinstance(raw_section, dict):
            raise StaffApiError(
                business_code="CONTENT_SECTIONS_INVALID",
                message="图文详情区块格式不正确。",
                status_code=400,
            )
        title = str(raw_section.get("title") or "").strip()
        if len(title) > MAX_SECTION_TITLE_LEN:
            raise StaffApiError(
                business_code="CONTENT_TEXT_TOO_LONG",
                message=f"区块标题最多 {MAX_SECTION_TITLE_LEN} 字。",
                status_code=400,
            )
        raw_blocks = raw_section.get("blocks")
        if not isinstance(raw_blocks, list):
            raise StaffApiError(
                business_code="CONTENT_SECTIONS_INVALID",
                message="图文详情缺少内容块列表。",
                status_code=400,
            )
        if len(raw_blocks) > MAX_CONTENT_BLOCKS:
            raise StaffApiError(
                business_code="CONTENT_SECTIONS_TOO_MANY",
                message=f"单个区块最多 {MAX_CONTENT_BLOCKS} 个内容块。",
                status_code=400,
            )
        blocks = []
        for raw_block in raw_blocks:
            if not isinstance(raw_block, dict):
                raise StaffApiError(
                    business_code="CONTENT_SECTIONS_INVALID",
                    message="内容块格式不正确。",
                    status_code=400,
                )
            block_type = str(raw_block.get("type") or "").strip()
            if block_type not in CONTENT_BLOCK_TYPES:
                raise StaffApiError(
                    business_code="CONTENT_BLOCK_TYPE_INVALID",
                    message="内容块类型只支持子标题（heading）与段落（paragraph）。",
                    status_code=400,
                )
            text = str(raw_block.get("text") or "").strip()
            cap = MAX_HEADING_LEN if block_type == "heading" else MAX_PARAGRAPH_LEN
            if len(text) > cap:
                raise StaffApiError(
                    business_code="CONTENT_TEXT_TOO_LONG",
                    message=f"子标题最多 {MAX_HEADING_LEN} 字，段落最多 {MAX_PARAGRAPH_LEN} 字。",
                    status_code=400,
                )
            if text:
                blocks.append({"type": block_type, "text": text})
        raw_images = raw_section.get("images")
        if raw_images is None:
            raw_images = []
        if not isinstance(raw_images, list):
            raise StaffApiError(
                business_code="CONTENT_SECTIONS_INVALID",
                message="区块图片必须是数组。",
                status_code=400,
            )
        if len(raw_images) > MAX_SECTION_IMAGES:
            raise StaffApiError(
                business_code="CONTENT_SECTIONS_TOO_MANY",
                message=f"单个区块最多 {MAX_SECTION_IMAGES} 张图片。",
                status_code=400,
            )
        images = []
        for image in raw_images:
            url = str(image or "").strip()
            if not url:
                continue
            # 只接受本地上传接口返回的 /media/ URL，运行时不允许请求第三方 CDN。
            if not url.startswith(media_prefix) or ".." in url:
                raise StaffApiError(
                    business_code="CONTENT_IMAGE_INVALID",
                    message="区块图片必须是本地上传的图片（/media/…），不接受外部链接。",
                    status_code=400,
                )
            images.append(url)
        sections.append({"title": title, "blocks": blocks, "images": images})
    return sections


def _validated_media_payload(payload) -> tuple[list, list]:
    images = payload.get("images")
    if images is not None:
        if not isinstance(images, list):
            raise StaffApiError(
                business_code="IMAGES_INVALID", message="商品图片必须是数组。", status_code=400
            )
        if len(images) > MAX_IMAGES:
            raise StaffApiError(
                business_code="TOO_MANY_IMAGES",
                message=f"商品图片最多 {MAX_IMAGES} 张。",
                status_code=400,
            )
        images = [str(url).strip() for url in images if str(url).strip()]
    else:
        images = []

    specs = payload.get("specs")
    if specs is not None:
        if not isinstance(specs, list):
            raise StaffApiError(
                business_code="SPECS_INVALID", message="规格必须是数组。", status_code=400
            )
        seen = set()
        cleaned = []
        for entry in specs:
            if not isinstance(entry, dict):
                raise StaffApiError(
                    business_code="SPECS_INVALID", message="规格格式不正确。", status_code=400
                )
            name = str(entry.get("name") or "").strip()
            value = str(entry.get("value") or "").strip()
            if not name or not value:
                raise StaffApiError(
                    business_code="SPECS_INCOMPLETE",
                    message="规格名称和规格值都不能为空。",
                    status_code=400,
                )
            if len(name) > 30 or len(value) > 200:
                raise StaffApiError(
                    business_code="SPECS_TOO_LONG",
                    message="规格名称最多 30 字，规格值最多 200 字。",
                    status_code=400,
                )
            if name in seen:
                raise StaffApiError(
                    business_code="SPECS_DUPLICATED",
                    message="同一商品的规格名称不能重复。",
                    status_code=400,
                )
            seen.add(name)
            cleaned.append({"name": name, "value": value})
        specs = cleaned
    else:
        specs = []
    return images, specs


class AdminCategoriesView(OpsAPIView):
    """商品池表单与筛选用的本地类目选项（扁平列表，带中英名）。

    编辑表单先选「商家端品类（父品类）」，再选它下面的二级类目（子品类），
    所以这里额外返回 ``parent_id`` 与一级类目的 ``merchant_category`` 映射，
    前端据此做联动；筛选下拉只用 ``depth=0`` 的父类目。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.pool.manage"]
    view_permissions = ["catalog.pool.view"]

    def get(self, request):
        rows = (
            LocalCategory.objects.filter(status=LocalCategory.Status.ACTIVE)
            .select_related("parent")
            .order_by("path", "sort_order")[:500]
        )
        return Response(
            {
                "items": [
                    {
                        "id": str(category.public_id),
                        "name": category.name,
                        "name_zh": category.name_zh,
                        "name_en": category.name_en,
                        "path": category.path,
                        "depth": category.depth,
                        "sort_order": category.sort_order,
                        "parent_id": str(category.parent.public_id) if category.parent_id else None,
                        "merchant_category": (
                            LOCAL_PARENT_MERCHANT_CATEGORY.get(category.slug, "")
                            if category.depth == 0
                            else ""
                        ),
                    }
                    for category in rows
                ]
            }
        )


class AdminMerchantOptionsView(OpsAPIView):
    """商家商品模块的商家搜索框数据源（不依赖商家管理权限）。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["catalog.listings.manage"]
    view_permissions = ["catalog.listings.view"]

    def get(self, request):
        from merchants.models import Merchant

        query = (request.query_params.get("q") or "").strip()
        queryset = Merchant.objects.exclude(onboarding_status=Merchant.OnboardingStatus.DRAFT)
        if query:
            # 2026-11-28 可搜索下拉框：店铺编号 JYM 整号/部分号都能搜。
            queryset = queryset.filter(
                Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(public_id__icontains=query)
            )
        return Response(
            {
                "items": [
                    {
                        "id": str(merchant.public_id),
                        "name": merchant.display_name,
                        "status": merchant.onboarding_status,
                    }
                    for merchant in queryset.order_by("-created_at")[:20]
                ]
            }
        )
