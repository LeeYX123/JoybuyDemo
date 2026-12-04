"""Storefront search and category listing (WP-22).

Reads only the flattened ``ProductSearchDocument`` table so every list
query is fully indexed (docs/03 §5). Text search uses MySQL FULLTEXT with
a fallback to prefix LIKE for short queries; sorting and pagination are
stable (price/rating tiebreak on spu id) and depth-capped.

2026-11-29（需求 04 C13）：检索词先过 ``catalog.search_normalize`` 统一
归一化（小写 / 去标点 / 单复数 / 空格差异），再用 ``relevance_score``
给候选行打分；0 分（与检索词无关）的商品不进结果、不进 total，
``sort=relevance`` 按分数排序（同分再按评分、spu id 兜底）。
"""

import hashlib
import re
from decimal import Decimal, InvalidOperation

from django.db.models import Q, TextField, Value
from django.db.models.functions import Coalesce, Lower, Replace
from django.utils import timezone

from catalog.models import ProductSearchDocument
from catalog.search_normalize import (
    COMPACT_DROP_CHARS,
    MIN_SPLIT_PART,
    compact_text,
    normalize_query,
    query_terms,
    relevance_score,
    split_variants,
)

SORT_CHOICES = (
    "relevance",
    "price_asc",
    "price_desc",
    "rating_desc",
    "newest",
)

MAX_PAGE = 50
PAGE_SIZE = 24

# 首页【为您推荐】池上限（需求文档03 11.6：10 页 × 24 = 240 件）。
RECOMMENDATION_POOL_SIZE = 240
RECOMMENDATION_PAGE_SIZE = 24

# InnoDB FULLTEXT 的最小索引词长（innodb_ft_min_token_size，默认 3）。
# 比它短的词（如「17」「4L」）在 BOOLEAN MODE 里带 + 号会让整条 MATCH 命中 0，
# 所以这些词走 LIKE 兜底，其余词仍用全文索引。
MIN_FULLTEXT_TOKEN = 3


def _term_filter(terms: list[str]) -> Q:
    """逐词 LIKE（AND）：标题或品牌包含每个词。用于短词与全文检索的兜底。

    ``terms`` 是 ``catalog.search_normalize.query_terms`` 归一化后的检索词
    （已小写、去标点、单复数归一），所以「iPhones」也能命中标题里的「iPhone」。
    """

    combined = Q()
    for term in terms:
        combined &= Q(title__icontains=term) | Q(brand_name__icontains=term)
    return combined


def _compact_expression(field: str):
    """SQL 侧等价于 ``search_normalize.compact_text``：LOWER + 逐个 REPLACE。

    字符集必须与 ``COMPACT_DROP_CHARS`` 完全一致，否则「SQL 过滤命中但打分
    0 分」会被误删（打分在 Python 侧用同一份常量）。

    ``output_field=TextField()``：``search_text`` 是 longtext，若不显式声明，
    ``Replace(longtext, Value(""), Value(""))`` 会因 TextField/CharField 混合
    类型抛 ``FieldError``（``title`` 走 varchar 时不会触发，但同一表达式要
    两列共用）。
    """

    expression = Lower(field)
    for char in COMPACT_DROP_CHARS:
        expression = Replace(
            expression,
            Value(char),
            Value(""),
            output_field=TextField(),
        )
    return expression


def _split_filter(terms: list[str]) -> Q:
    """连写检索词的 SQL 兜底：单段长词的两段拆法各要求两段都命中。

    ``iphonecase`` → 只要标题/品牌里同时有 ``iphone`` 与 ``case`` 即进候选，
    打分阶段再由 ``relevance_score`` 归到 LEVEL_SPLIT（45 分，低于整串包含）。
    """

    combined = Q()
    if len(terms) != 1 or len(terms[0]) < MIN_SPLIT_PART * 2:
        return combined
    for left, right in split_variants(terms[0]):
        combined |= Q(title__icontains=left) & Q(title__icontains=right)
        combined |= Q(brand_name__icontains=left) & Q(brand_name__icontains=right)
    return combined


class SearchParamsInvalid(Exception):
    pass


#: 中文（CJK 统一表意文字）判定：查询串含任一字符即走「单文档双语」中文分支。
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def query_has_cjk(text: str) -> bool:
    """检索串是否含中文。含中文时不能走英文 ``MATCH(title) +term*`` 分支。"""

    return bool(_CJK_RE.search(text or ""))


def _search_text_filter(terms: list[str], normalized_query: str) -> Q:
    """中文分支的候选过滤：``search_text`` 逐词 ``icontains``（AND）+ 连写兜底。

    ``search_text`` = 英文 title + 中文标题 + 品牌（见 ``build_search_text``），
    所以「冰箱」「iPhone 手机」这类中英混写都查同一列。刻意**不用** MATCH：
    ngram 解析器下 ``+term*`` 前缀通配不可靠，2 字中文词也贴着
    ``ngram_token_size`` 的边界；``LIKE '%词%'`` 在 1.8 万行规模下足够快
    （实测与英文关键词同量级）。

    调用方须先 ``annotate(compact_search_text=_compact_expression("search_text"))``。
    """

    combined = Q()
    for term in terms:
        combined &= Q(search_text__icontains=term) | Q(brand_name__icontains=term)
    compact = compact_text(normalized_query)
    if compact:
        # 空格/连接符差异兜底，与英文分支的 compact_title 同口径。
        combined |= Q(compact_search_text__contains=compact)
    return combined


def exclude_hidden_categories(queryset):
    """排除隐藏类目（status=HIDDEN）及其直接子类目下的搜索文档。

    2026-12-01 品类治理的第二道防线：正常情况下平台下架会删掉文档，但若
    商家侧重新上架导致文档复建，全局搜索 / 推荐位也不得回渗隐藏品类商品。
    类目树只有 depth 0/1（docs/15），「自身 HIDDEN 或父级 HIDDEN」即等价于
    「隐藏子树」，用纯 SQL 条件表达——不引入额外查询（列表页有查询预算）。
    ``local_category`` 为空的文档不受影响（NULL 比较恒假）。
    """

    from catalog.models import LocalCategory

    return queryset.exclude(
        Q(local_category__status=LocalCategory.Status.HIDDEN)
        | Q(local_category__parent__status=LocalCategory.Status.HIDDEN)
    )


def _parse_decimal(value):
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite() or parsed < 0:
        return None
    return parsed


def refresh_spu_search_documents(spu) -> int:
    """平台下架/单 Offer 下架后即时刷新一个 SPU 的全部搜索文档（迭代02）。

    - SPU 非 ACTIVE 或没有任何 ACTIVE Offer → 删除该 SPU 全部文档（搜索立刻搜不到）；
    - 否则按现有口径重建每个有 ACTIVE Offer 的市场文档。
    返回删除的文档数（重建返回 0，方便调用方记日志）。
    """

    from catalog.models import Spu
    from offers.models import Market, Offer

    has_active_offer = Offer.objects.filter(
        sku__spu=spu, status=Offer.Status.ACTIVE
    ).exists()
    if spu.status != Spu.Status.ACTIVE or not has_active_offer:
        deleted, _ = ProductSearchDocument.objects.filter(spu=spu).delete()
        return deleted
    markets = Market.objects.filter(
        pk__in=Offer.objects.filter(sku__spu=spu, status=Offer.Status.ACTIVE).values_list(
            "market_id", flat=True
        )
    )
    # 中文标题只批量查 1 次（多个市场复用同一份 map）。
    chinese_titles = chinese_titles_for_spus([spu.pk])
    for market in markets:
        rebuild_search_document(spu, market=market, chinese_titles=chinese_titles)
    return 0


def rebuild_search_documents(*, market, locale_code: str | None = None, full: bool = True) -> int:
    """Rebuild search documents for one market from live catalog data.

    Full rebuild: refresh every SPU with an ACTIVE offer. Returns the
    number of documents written. Incremental per-SPU refresh is done by
    ``rebuild_search_document(spu, market)`` called by import flows.
    """

    from catalog.models import Spu
    from offers.models import Offer

    del full
    spu_ids = set(
        Offer.objects.filter(
            market=market, status=Offer.Status.ACTIVE, sku__spu__status=Spu.Status.ACTIVE
        ).values_list("sku__spu_id", flat=True)
    )
    # 中文标题一次批量取（禁止 per-SPU 查库，见 HANDOFF 2026-12-04）。
    chinese_titles = chinese_titles_for_spus(spu_ids)
    for spu in Spu.objects.filter(pk__in=spu_ids):
        rebuild_search_document(
            spu, market=market, locale_code=locale_code, chinese_titles=chinese_titles
        )
    return len(spu_ids)


def chinese_titles_for_spus(spu_ids) -> dict[int, str]:
    """批量取多个 SPU 的中文标题（搜索文档 ``search_text`` 用，固定 1 条查询）。

    口径（2026-12-04）：``SpuTranslation`` 里 locale 以 ``zh`` 开头的行，取第一条
    非空标题；精确 ``zh-CN`` 优先于其它 ``zh*``（与 ``localized_titles_for_spus``
    的「精确码优先」一致，但这里**只用于检索索引**，不参与展示、也不跨语言回退）。
    """

    from catalog.models import SpuTranslation

    ids = {int(pk) for pk in spu_ids}
    if not ids:
        return {}
    rows = (
        SpuTranslation.objects.filter(spu_id__in=ids, locale__startswith="zh")
        .exclude(title="")
        .order_by("spu_id", "locale", "pk")
        .values_list("spu_id", "locale", "title")
    )
    best: dict[int, tuple[int, str]] = {}
    for spu_id, locale, title in rows:
        precedence = 0 if (locale or "").lower() == "zh-cn" else 1
        current = best.get(spu_id)
        if current is None or precedence < current[0]:
            best[spu_id] = (precedence, title)
    return {spu_id: title for spu_id, (_precedence, title) in best.items()}


def build_search_text(title: str, chinese_title: str = "", brand_name: str = "") -> str:
    """单文档双语检索文本：英文 title + 中文标题 + 品牌名（空格拼接、保序去重）。

    ``search_text`` 的**唯一**构造口径——重建流程与一次性回填脚本都调用本函数，
    避免两处格式漂移。没有中文标题的 SPU（全库 20 条）只拼 title + brand。
    """

    parts: list[str] = []
    for value in (title, chinese_title, brand_name):
        piece = (value or "").strip()
        if piece and piece not in parts:
            parts.append(piece)
    return " ".join(parts)


def rebuild_search_document(
    spu,
    *,
    market,
    locale_code: str | None = None,
    chinese_titles: dict[int, str] | None = None,
) -> ProductSearchDocument:
    """Refresh the search document of one SPU from its ACTIVE offers.

    ``chinese_titles`` 是 ``chinese_titles_for_spus`` 的批量结果；不传时按单 SPU
    查 1 次（单商品导入/刷新的常规路径）。
    """

    from django.db.models import Avg, Count

    from catalog.localization_services import resolve_product_content
    from catalog.models import Spu
    from offers.models import Locale, Offer
    from reviews.models import Review

    active_offers = list(
        Offer.objects.filter(
            sku__spu=spu, market=market, status=Offer.Status.ACTIVE
        ).select_related("currency")
    )
    locale_code = locale_code or market.default_locale
    locale = Locale.objects.filter(code=locale_code, is_active=True).first()
    if locale is None:
        raise ValueError(f"Unknown or inactive locale: {locale_code}")
    content = resolve_product_content(spu, market, locale)
    review_stats = Review.objects.filter(spu=spu, status=Review.Status.ACTIVE).aggregate(
        average=Avg("rating"), count=Count("pk")
    )
    rating_average = review_stats["average"]
    rating_count = review_stats["count"] or 0
    # 评分回退：本地没有 ACTIVE 评价时用源站快照（SpuDetail.rating_*），与
    # catalog/detail_views.py 的 review_summary 同口径（2026-11-23）。
    if not rating_count:
        detail = getattr(spu, "detail", None)
        if detail is not None and detail.rating_count:
            rating_average = detail.rating_average
            rating_count = detail.rating_count
    has_offer = bool(active_offers)
    prices = [offer.current_price for offer in active_offers] or [None]
    # 批次 DB：族去重字段随文档一起刷新（否则爬虫重导会把代表标记/族键冲掉）。
    from catalog.variant_family_services import family_fields_for_spu

    family_fields = family_fields_for_spu(spu.pk, market)
    if chinese_titles is None:
        chinese_titles = chinese_titles_for_spus([spu.pk])
    title = content.title[:500]
    brand_name = spu.brand.name if spu.brand else ""
    document, _ = ProductSearchDocument.objects.update_or_create(
        spu=spu,
        market=market,
        locale_code=locale.code,
        defaults={
            "title": title,
            # 单文档双语检索文本（2026-12-04）：中文关键词只查这一列。
            "search_text": build_search_text(
                title, chinese_titles.get(spu.pk, ""), brand_name
            ),
            "brand_name": brand_name,
            "local_category": spu.local_category,
            "min_price": min(prices),
            "max_price": max(prices),
            "currency_code": active_offers[0].currency.code if active_offers else "",
            "rating_average": rating_average,
            "rating_count": rating_count,
            "is_searchable": has_offer and spu.status == Spu.Status.ACTIVE,
            "family_key": family_fields["family_key"],
            "is_family_representative": family_fields["is_family_representative"],
            "family_max_price": family_fields["family_max_price"],
            "published_at": timezone.now() if has_offer else None,
        },
    )
    return document


def _localized_item_titles(
    rows: list[ProductSearchDocument],
    *,
    market,
    locale_code: str | None,
    localize_locale,
    localize_market=None,
) -> dict[int, str]:
    """本页卡片的本地化标题（一次批量，固定 ≤2 条查询）。

    ``localize_locale`` 是请求 locale（不是文档快照的 locale）：文档只有
    en-GB 时，请求 zh-CN 仍要按 zh-CN 换标题。请求 locale 与文档 locale
    相同就不查库，保持英文（en-GB）响应逐字节不变。``localize_market`` 是
    请求市场（文档可能来自回退市场，市场内容要按请求市场的链找，与 PDP 同口径）。
    """

    if localize_locale is None or not rows:
        return {}
    if locale_code and localize_locale.code == locale_code:
        return {}
    from catalog.localization_services import localized_titles_for_spus

    return localized_titles_for_spus(
        [row.spu_id for row in rows], localize_market or market, localize_locale
    )


def _ranked_pks(
    queryset, normalized_query: str, *, text_field: str = "title"
) -> list[int]:
    """给候选行打分并排出「相关度排序」的 pk 列表（0 分直接丢弃）。

    打分用 ``search_normalize.relevance_score``（与 S11 / 搜商家同一口径）；
    只取轻量列（不 select_related spu），排序完再按 pk 回表，避免把整页
    关联对象拉进内存。同分兜底：评分高 → 评分条数多 → pk 升序（确定性）。

    ``text_field``：英文分支打 ``title``；中文分支打 ``search_text``（单文档
    双语文本，含中文标题），保证「命中中文词但只命中英文标题」的商品 0 分
    剔除、不进 total。
    """

    rows = queryset.values_list(
        "pk", text_field, "brand_name", "local_category__name", "rating_average", "rating_count"
    )
    scored = []
    for pk, text, brand_name, category_name, rating_average, rating_count in rows.iterator(
        chunk_size=2000
    ):
        score = relevance_score(
            query=normalized_query,
            title=text or "",
            brand_name=brand_name or "",
            category_name=category_name or "",
        )
        if score:
            scored.append((pk, score, rating_average or 0, rating_count or 0))
    scored.sort(key=lambda item: (-item[1], -item[2], -item[3], item[0]))
    return [item[0] for item in scored]


def _rows_in_order(queryset, pks: list[int]) -> list[ProductSearchDocument]:
    """按给定 pk 顺序回表取整行（select_related 仍生效，固定 1 条查询）。"""

    if not pks:
        return []
    rows = list(queryset.filter(pk__in=pks))
    position = {pk: index for index, pk in enumerate(pks)}
    rows.sort(key=lambda row: position[row.pk])
    return rows


def search_documents(
    *,
    market,
    locale_code: str | None = None,
    query: str = "",
    category=None,
    brand: str = "",
    min_price=None,
    max_price=None,
    sort: str = "relevance",
    page: int = 1,
    localize_locale=None,
    localize_market=None,
) -> dict:
    """Query search documents; returns a serializable result envelope.

    ``localize_locale``（请求 locale）传入时，本页 ``items[].title`` 在读取时
    按该 locale 批量替换（``spu_market_content`` → ``spu_translation``），
    搜索索引本身不变；没有译文的商品保留英文原值。

    ``query`` 非空时：归一化检索词 → 候选过滤（FULLTEXT / LIKE / 去空格 /
    连写拆词）→ ``relevance_score`` 打分（0 分剔除，不进 ``total``）。

    **单文档双语（2026-12-04）**：检索串含中文（CJK）时走中文分支——只对
    ``search_text``（英文 title + 中文标题 + 品牌）做逐词 ``icontains`` 并用
    ``search_text`` 打分；不含中文时保持原 ``MATCH(title)`` + brand 逻辑不变，
    英文零回归。
    ``sort=relevance`` 按分数排序，其余排序仍在数据库里做。
    """

    if sort not in SORT_CHOICES:
        raise SearchParamsInvalid(f"Unknown sort: {sort}.")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise SearchParamsInvalid("page must be a positive integer.")
    page = min(page, MAX_PAGE)

    locale_code = locale_code or market.default_locale
    # 批次 DB：列表/搜索按同款族去重，只出代表卡（文档已过滤，total/分页自动是
    # 去重后的真实值，不需要窗口函数）。
    queryset = ProductSearchDocument.objects.filter(
        market=market,
        locale_code=locale_code,
        is_searchable=True,
        is_family_representative=True,
    ).select_related("spu", "spu__detail", "local_category")
    queryset = exclude_hidden_categories(queryset)
    query = (query or "").strip()
    # 边界：原串截断到 100 字符（防超长输入打爆 LIKE / MATCH），归一化在
    # search_normalize 里做（小写 / 去标点 / 单复数 / 压空格）。
    cleaned = " ".join(query.split())[:100]
    normalized = normalize_query(cleaned)
    ranked_pks = None
    # 打分用的文本列：中文分支打 ``search_text``（含中文标题），英文分支打
    # ``title``（与改动前完全一致）。
    ranked_text_field = "title"
    if query:
        terms = query_terms(normalized)
        from django.db import connection
        from django.db.models.expressions import RawSQL

        if terms:
            if query_has_cjk(cleaned):
                # 中文分支（2026-12-04 单文档双语）：中文关键词只查 search_text，
                # 英文关键词仍走下面的 MATCH(title) 分支（零回归）。
                queryset = queryset.annotate(
                    compact_search_text=_compact_expression("search_text")
                )
                queryset = queryset.filter(_search_text_filter(terms, normalized))
                ranked_text_field = "search_text"
            else:
                # 空格差异兜底：compact_text 口径的 SQL 等价（LOWER + REPLACE），
                # 「iPhone18」「iphonecase」这类连写词靠它命中「iPhone 18」「iPhone Case」。
                queryset = queryset.annotate(compact_title=_compact_expression("title"))
                compact_q = Q(compact_title__contains=compact_text(normalized))
                like_filter = _term_filter(terms) | compact_q | _split_filter(terms)
                if connection.vendor == "mysql":
                    # 短词（< innodb_ft_min_token_size）不能进 BOOLEAN MODE：带 + 号会让
                    # 整条 MATCH 返回空（「iPhone 17」曾因此搜不到任何商品）。它们改用
                    # LIKE；长词仍走全文索引，索引结果为空时再整体 LIKE/compact 兜底。
                    long_terms = [term for term in terms if len(term) >= MIN_FULLTEXT_TOKEN]
                    if long_terms:
                        boolean = " ".join(f"+{term}*" for term in long_terms)
                        relevance = RawSQL(
                            "(MATCH(title) AGAINST (%s IN BOOLEAN MODE)"
                            " + MATCH(brand_name) AGAINST (%s IN BOOLEAN MODE))",
                            (boolean, boolean),
                        )
                        matched = queryset.alias(relevance=relevance).filter(relevance__gt=0)
                        queryset = matched if matched.exists() else queryset.filter(like_filter)
                    else:
                        queryset = queryset.filter(like_filter)
                else:
                    # Non-MySQL backends (local SQLite checks) fall back to contains.
                    queryset = queryset.filter(like_filter)
        else:
            # 输入只有运算符（如 "+"）：没有任何有效检索词，返回空结果而不是全部商品。
            queryset = queryset.none()
    if category is not None:
        from catalog.services import local_category_descendants

        category_ids = {
            category.pk,
            *local_category_descendants(category).values_list("pk", flat=True),
        }
        queryset = queryset.filter(local_category_id__in=category_ids)
    if brand.strip():
        queryset = queryset.filter(brand_name__iexact=brand.strip())
    parsed_min = _parse_decimal(min_price)
    parsed_max = _parse_decimal(max_price)
    if parsed_min is not None:
        queryset = queryset.filter(max_price__gte=parsed_min)
    if parsed_max is not None:
        queryset = queryset.filter(min_price__lte=parsed_max)

    if normalized:
        # 相关度打分必须在类目 / 品牌 / 价格筛选之后：0 分商品既不进结果，
        # 也不进 total（需求 04 C13「无关商品不得进入首屏」）。
        ranked_pks = _ranked_pks(queryset, normalized, text_field=ranked_text_field)

    # 价格排序口径与卡片价一致（Q4）：族内最高价优先，缺失回退 min_price。
    price_order = Coalesce("family_max_price", "min_price")
    orderings = {
        "relevance": ("title", "pk"),
        "price_asc": (price_order, "pk"),
        "price_desc": (price_order.desc(), "pk"),
        "rating_desc": ("-rating_average", "-rating_count", "pk"),
        "newest": ("-published_at", "-pk"),
    }

    offset = (page - 1) * PAGE_SIZE
    if ranked_pks is not None:
        # 有检索词：候选集已被相关度过滤，total 是「相关商品数」而不是候选数。
        total = len(ranked_pks)
        if sort == "relevance":
            page_pks = ranked_pks[offset : offset + PAGE_SIZE]
            rows = _rows_in_order(queryset, page_pks)
        else:
            # 价格/评分/最新排序仍在数据库里做（NULL 位置与旧行为一致），
            # 只是先把无关商品从候选集里剔除。
            page_qs = queryset.filter(pk__in=ranked_pks).order_by(*orderings[sort])
            rows = list(page_qs[offset : offset + PAGE_SIZE])
    else:
        queryset = queryset.order_by(*orderings[sort])
        total = queryset.count()
        rows = list(queryset[offset : offset + PAGE_SIZE])
    image_paths = _first_gallery_images(rows)
    localized_titles = _localized_item_titles(
        rows,
        market=market,
        locale_code=locale_code,
        localize_locale=localize_locale,
        localize_market=localize_market,
    )
    # 卡片【+】要加购与卡片显示价一致的 Offer（每页固定 1–2 条查询，见函数注释）。
    cart_offer_ids = _cart_offer_public_ids(rows, market=market)
    return {
        "market": market.code,
        "locale": locale_code,
        "display_currency_symbol": market.display_currency_symbol,
        "query": query,
        "page": page,
        "page_size": PAGE_SIZE,
        "total": total,
        "total_pages": (total + PAGE_SIZE - 1) // PAGE_SIZE,
        "sort": sort,
        "items": [
            serialize_search_row(
                row,
                image_path=image_paths.get(row.spu_id, ""),
                title=localized_titles.get(row.spu_id),
                cart_offer_public_id=cart_offer_ids.get(row.spu_id, ""),
            )
            for row in rows
        ],
    }


def _first_gallery_images(rows: list[ProductSearchDocument]) -> dict[int, str]:
    """Resolve the first local gallery image for a search page in one query."""

    if not rows:
        return {}
    from django.contrib.contenttypes.models import ContentType

    from catalog.models import Spu
    from media.models import MediaUsage
    from media.storage import media_url

    spu_type = ContentType.objects.get_for_model(Spu)
    usages = (
        MediaUsage.objects.filter(
            content_type=spu_type,
            object_id__in={row.spu_id for row in rows},
            role="gallery",
        )
        .select_related("asset")
        .order_by("object_id", "sort_order", "pk")
    )
    result = {}
    for usage in usages:
        result.setdefault(usage.object_id, media_url(usage.asset.relative_path))
    return result


def _cart_offer_public_ids(rows: list[ProductSearchDocument], *, market) -> dict[int, str]:
    """本页每张卡【+】应加购的 Offer（2026-11-30 自营口径）。

    业务口径（用户 2026-11-30 拍板）：全平台商品平台自营直售。PDP 默认
    offer/成交价必须是自营（``merchant_id=1``）Offer 的零售价，所以【+】直接
    加自营的「ACTIVE + 有库存」Offer——卡上价格与购物车/订单价格同源，不会出现
    「卡上商家折扣价、成交按自营零售价」的错位。

    2026-12-04 规格价：卡片显示价改为**最低规格价**（``ProductCard`` 优先
    ``price_min`` = 全部 ACTIVE Offer 的最低价），所以「显示价对应 Offer」的
    匹配价也从族内最高价改为 ``min_price``，保证卡上价 = 加购价。

    * 本 SPU 有 ``retail_price`` 且自营有可购买 Offer → 用它（正常态）；
    * 否则退回显示价口径（``min_price`` 对应 Offer → 族内同价 Offer），
      保证没有自营报价的存量商品仍能加购
      （PDP 响应会带 ``self_operated_unavailable``，不静默变成商家单）。

    性能：全页固定 1 条 Offer 查询；只有存在「显示价不在本 SPU」的族卡时
    再加 1 条族内 Offer 查询（JOIN family_key，与页大小无关，绝无 per-item 查）。
    """

    if not rows or market is None:
        return {}
    from merchants.services import SELF_OPERATED_MERCHANT_ID
    from offers.models import Offer

    spu_ids = {row.spu_id for row in rows}
    own_offers: dict[int, list[dict]] = {}
    for offer in Offer.objects.filter(
        sku__spu_id__in=spu_ids, market=market, status=Offer.Status.ACTIVE
    ).values(
        "pk",
        "public_id",
        "current_price",
        "local_inventory",
        "source_availability",
        "merchant_id",
        "sku__spu_id",
    ):
        own_offers.setdefault(offer["sku__spu_id"], []).append(offer)

    def purchasable(offer) -> bool:
        return (
            offer["local_inventory"] >= 1
            and offer["source_availability"] != Offer.SourceAvailability.UNAVAILABLE
        )

    def best(offers: list[dict]) -> dict:
        return min(offers, key=lambda offer: (offer["current_price"], offer["pk"]))

    resolved: dict[int, str] = {}
    # family_key -> 该族卡的显示价（族内最高价）与所属 SPU。
    pending_families: dict[str, tuple] = {}
    for row in rows:
        own = own_offers.get(row.spu_id, [])
        # 2026-11-30：卡片显示零售价时，【+】锁自营 Offer（价格同源）。
        if row.spu is not None and row.spu.retail_price is not None:
            self_operated = [
                offer
                for offer in own
                if offer["merchant_id"] == SELF_OPERATED_MERCHANT_ID and purchasable(offer)
            ]
            if self_operated:
                resolved[row.spu_id] = str(best(self_operated)["public_id"])
                continue
        # 2026-12-04：卡片显示最低规格价（price_min），【+】匹配同一价格。
        display_price = row.min_price
        matched = [
            offer
            for offer in own
            if display_price is not None
            and offer["current_price"] == display_price
            and purchasable(offer)
        ]
        if matched:
            resolved[row.spu_id] = str(min(matched, key=lambda offer: offer["pk"])["public_id"])
        elif row.family_key:
            pending_families[row.family_key] = (display_price, row.spu_id)

    if pending_families:
        family_offers: dict[tuple, list[dict]] = {}
        offers = Offer.objects.filter(
            sku__spu__variant_family_memberships__family__family_key__in=set(pending_families),
            market=market,
            status=Offer.Status.ACTIVE,
            current_price__in={
                price for price, _spu_id in pending_families.values() if price is not None
            },
        ).values(
            "pk",
            "public_id",
            "current_price",
            "local_inventory",
            "source_availability",
            "sku__spu_id",
            "sku__spu__variant_family_memberships__family__family_key",
        )
        for offer in offers:
            key = (
                offer["sku__spu__variant_family_memberships__family__family_key"],
                offer["current_price"],
            )
            family_offers.setdefault(key, []).append(offer)
        for family_key, (display_price, spu_id) in pending_families.items():
            candidates = [
                offer
                for offer in family_offers.get((family_key, display_price), [])
                if purchasable(offer)
            ]
            if not candidates:
                continue
            own_candidates = [offer for offer in candidates if offer["sku__spu_id"] == spu_id]
            chosen = min(own_candidates or candidates, key=lambda offer: offer["pk"])
            resolved[spu_id] = str(chosen["public_id"])

    for row in rows:
        if row.spu_id in resolved:
            continue
        # 回退：本 SPU 最低价的可购买 Offer（price_min / cart._offer_for_spu 同口径）。
        fallback = [offer for offer in own_offers.get(row.spu_id, []) if purchasable(offer)]
        if fallback:
            resolved[row.spu_id] = str(best(fallback)["public_id"])
    return resolved


def retail_price_text(spu) -> str | None:
    """后台零售价（``Spu.retail_price``）的字符串口径：与 ``price_min`` 一致。

    ``str(Decimal)`` 保留字段的 4 位小数（``19.9900``），null 输出 null。
    ``serialize_search_row`` 只读已 ``select_related`` 的 ``row.spu``，不额外查库。
    """

    if spu is None or spu.retail_price is None:
        return None
    return str(spu.retail_price)


def serialize_search_row(
    row: ProductSearchDocument,
    *,
    image_path: str = "",
    title: str | None = None,
    cart_offer_public_id: str = "",
) -> dict:
    detail = None
    try:
        detail = row.spu.detail  # select_related("spu__detail") 时零额外查询
    except Exception:  # noqa: BLE001 - detail 缺失时 SpuDetail.DoesNotExist
        detail = None
    return {
        "spu_public_id": str(row.spu.public_id),
        # 读取时本地化：调用方按请求 locale 批量查出译文标题时覆盖，否则用
        # 搜索文档快照（英文）。
        "title": title or row.title,
        "brand": row.brand_name,
        "category_slug": row.local_category.slug if row.local_category else None,
        "price_min": str(row.min_price) if row.min_price is not None else None,
        "price_max": str(row.max_price) if row.max_price is not None else None,
        "retail_price": retail_price_text(row.spu),
        "currency": row.currency_code,
        "rating_average": str(row.rating_average) if row.rating_average is not None else None,
        "rating_count": row.rating_count,
        "sold_amount": (detail.sale_amount or None) if detail is not None else None,
        "image_path": image_path,
        # 批次 DB：族去重字段。卡片价格优先 ``family_max_price``（族内最高价），
        # 缺失（不在族里/无价）时前端回退 ``price_min``。
        "family_key": row.family_key,
        "is_family_representative": row.is_family_representative,
        "family_max_price": (
            str(row.family_max_price) if row.family_max_price is not None else None
        ),
        # 卡片【+】应加购的 Offer（2026-11-29）：与上面卡片显示价同口径。
        # 空串 = 本页没解析到可购买 Offer，前端回退传 ``spu_public_id``。
        "cart_offer_public_id": cart_offer_public_id,
    }


def recommendation_documents(
    *,
    market,
    locale_code: str | None = None,
    page: int = 1,
    category=None,
    cycle: bool = False,
    localize_locale=None,
    localize_market=None,
) -> dict:
    """首页【为您推荐】池：全站 ACTIVE 商品跨品类混合，顺序确定性（需求文档03 11.6）。

    排序用 ``md5(spu_public_id)`` 十六进制串做稳定伪随机键——同一个商品每次请求
    都在同一个位置（刷新不乱序），又不像纯主键序那样一眼假。池子上限
    ``RECOMMENDATION_POOL_SIZE``（240 = 10 页 × 24），不足 240 时有多少给多少。

    频道页【精选好物】扩展（需求文档03 13.4）：

    * ``category`` 传入一级/二级 ``LocalCategory`` 时只取该类目子树的 ACTIVE 商品；
    * ``cycle=True`` 时页号超过池子总页数就取模循环（从头再来），响应结构不变，
      ``page`` 返回取模后的真实页号，``total``/``total_pages`` 仍是池子真实大小，
      前端据此自行判断「池子已耗尽、当前内容是循环批次」。
    """

    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise SearchParamsInvalid("page must be a positive integer.")

    locale_code = locale_code or market.default_locale
    # is_searchable 是 rebuild_search_document 写入的快照：商品导入/下架流程
    # 中 SPU 状态和 Offer 活性可能已经变化（并发爬虫导入时尤其如此），只信
    # 快照会让「精选好物/为您推荐」混入 PDP 已 404 的商品（验收 FAIL-A）。
    # 池子构建时对 SPU ACTIVE + 该市场 ACTIVE Offer 做实时校验。
    from django.db.models import Exists, OuterRef

    from catalog.models import Spu
    from offers.models import Offer

    active_offer = Offer.objects.filter(
        sku__spu=OuterRef("spu_id"),
        market=market,
        status=Offer.Status.ACTIVE,
    )
    base = ProductSearchDocument.objects.filter(
        market=market,
        locale_code=locale_code,
        is_searchable=True,
        is_family_representative=True,
        spu__status=Spu.Status.ACTIVE,
    ).annotate(has_active_offer=Exists(active_offer)).filter(has_active_offer=True)
    base = exclude_hidden_categories(base)
    if category is not None:
        # 与 search_documents 同口径：类目 + 全部后代（树只有 depth 0/1）。
        from catalog.services import local_category_descendants

        category_ids = {
            category.pk,
            *local_category_descendants(category).values_list("pk", flat=True),
        }
        base = base.filter(local_category_id__in=category_ids)
    pool_rows = list(base.values_list("spu_id", "spu__public_id"))
    pool_rows.sort(key=lambda row: (hashlib.md5(str(row[1]).encode("utf-8")).hexdigest(), row[0]))
    pool_rows = pool_rows[:RECOMMENDATION_POOL_SIZE]

    total = len(pool_rows)
    total_pages = max((total + RECOMMENDATION_PAGE_SIZE - 1) // RECOMMENDATION_PAGE_SIZE, 1)
    if cycle and total > 0:
        # 池子耗尽后循环：页号取模回到第 1 页重新开始（13.4 第 4 步）。
        page = ((page - 1) % total_pages) + 1
    else:
        page = min(page, total_pages)
    offset = (page - 1) * RECOMMENDATION_PAGE_SIZE
    page_slice = pool_rows[offset : offset + RECOMMENDATION_PAGE_SIZE]

    order = {spu_id: index for index, (spu_id, _) in enumerate(page_slice)}
    rows = list(
        ProductSearchDocument.objects.filter(spu_id__in=order)
        .select_related("spu", "spu__detail", "local_category")
    )
    rows.sort(key=lambda row: order[row.spu_id])
    image_paths = _first_gallery_images(rows)
    localized_titles = _localized_item_titles(
        rows,
        market=market,
        locale_code=locale_code,
        localize_locale=localize_locale,
        localize_market=localize_market,
    )
    # 卡片【+】要加购与卡片显示价一致的 Offer（每页固定 1–2 条查询，见函数注释）。
    cart_offer_ids = _cart_offer_public_ids(rows, market=market)
    return {
        "market": market.code,
        "locale": locale_code,
        "display_currency_symbol": market.display_currency_symbol,
        "page": page,
        "page_size": RECOMMENDATION_PAGE_SIZE,
        "total": total,
        "total_pages": total_pages,
        "items": [
            serialize_search_row(
                row,
                image_path=image_paths.get(row.spu_id, ""),
                title=localized_titles.get(row.spu_id),
                cart_offer_public_id=cart_offer_ids.get(row.spu_id, ""),
            )
            for row in rows
        ],
    }
