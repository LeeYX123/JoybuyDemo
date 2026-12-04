"""商家端商品数据的语言（locale）解析与批量标题本地化。

语言链路：购物端【切换商家端】在 handoff 链接上带 ``?lang=<locale>``，
商家端 boot 落 localStorage 后，每个 API 请求带 ``Accept-Language: <locale>``
（``?lang=`` query 也接受，便于 curl / 手工验证）。这里负责：

1. ``request_locale``：从请求解析商品数据 locale（``?lang=`` 优先，其次
   ``Accept-Language``），并收敛别名（en→en-GB、zh→zh-CN …）；
2. ``pick_title`` / ``title_map_by_spu_id`` / ``title_map_by_public_id``：
   按 locale 取 ``SpuTranslation.title``，缺失回退原文语言（中文优先仍与
   历史口径一致）；
3. ``category_map_by_public_id`` / ``merchant_category_label``：**品类名称**
   的本地化（聊天商品上下文条的 ``LocalCategory`` 名 + 商家端 11 个固定品类
   label）。2026-12-04 用户实测：英文模式消息中心商品条的品类仍是中文。
4. ``description_map_by_public_id`` / ``specification_map_by_sku_id``：商品
   描述与 SKU 规格值的本地化（2026-12-04 用户口径 1-3：商品名 / 描述 / 规格值
   都按请求语言取译文，缺失回退原文；不补数据、不触发翻译管线）。

性能纪律：所有列表都必须**批量**取译文（一次 IN 查询），不允许在循环里
逐行查 ``spu.translations``——商家端列表刚做过去 DISTINCT / 轻列 / 服务端
分页优化，不能再把 N+1 加回来。
"""

from dataclasses import dataclass

from django.core.exceptions import ValidationError

from catalog.merchant_category_labels import (  # noqa: F401 —— 对外保留原导出名
    MERCHANT_CATEGORY_LABELS_EN,
    merchant_category_label,
)
from catalog.models import SkuSpecificationTranslation, Spu, SpuTranslation

# 商家端默认仍按中文标题展示（历史口径），只有请求显式带 locale 时才切换。
DEFAULT_LOCALE = "zh-CN"

LOCALE_ALIASES = {
    "en": "en-GB",
    "en-gb": "en-GB",
    "en-us": "en-GB",
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-tw": "zh-CN",
    "de": "de-DE",
    "fr": "fr-FR",
    "nl": "nl-NL",
    "lb": "lb-LU",
    "ja": "ja-JP",
    "ko": "ko-KR",
}


def normalize_locale(raw) -> str:
    """把请求里的语言值收敛成 ``xx-YY``；无法识别返回空串。"""

    value = str(raw or "").strip()
    if not value:
        return ""
    # Accept-Language 可能是 "en-GB,en;q=0.9" —— 只取第一项。
    value = value.split(",")[0].split(";")[0].strip()
    if not value:
        return ""
    return (
        LOCALE_ALIASES.get(value.lower())
        or LOCALE_ALIASES.get(value.split("-")[0].lower())
        or value
    )


def request_locale(request) -> str:
    """当前请求的商品数据 locale；没带语言时回退默认（中文）。"""

    query = request.query_params.get("lang") if hasattr(request, "query_params") else None
    locale = normalize_locale(query)
    if not locale:
        locale = normalize_locale(request.headers.get("Accept-Language"))
    return locale or DEFAULT_LOCALE


def request_ui_language(request) -> str:
    """界面语言（``zh`` / ``en``）：与商家端 i18n 同口径。

    ``zh*`` → ``zh``，其余（含未带语言时的默认 ``zh-CN``）→ ``zh``；
    只有显式 ``en*`` 才是 ``en``。用于后端生成的中/英双语文案（如返佣档位标签）。
    """

    return "zh" if request_locale(request).lower().startswith("zh") else "en"


def locale_priority(locale: str) -> tuple[str, ...]:
    """标题回退链：请求语言 → 对应原文语言 → 另一语言 → 兜底。"""

    primary = normalize_locale(locale) or DEFAULT_LOCALE
    if primary.startswith("zh"):
        return ("zh-CN", "zh", "en-GB", "en")
    if primary.startswith("en"):
        return ("en-GB", "en", "zh-CN", "zh")
    return (primary, "en-GB", "en", "zh-CN", "zh")


def pick_title(translations, locale: str) -> str | None:
    """从已 prefetch 的译文列表里按 locale 优先级取标题（零额外查询）。"""

    rank = {code: index for index, code in enumerate(locale_priority(locale))}
    best: tuple[int, str] | None = None
    fallback: str | None = None
    for translation in translations:
        title = translation.title
        if not title:
            continue
        if fallback is None:
            fallback = title
        index = rank.get(translation.locale)
        if index is not None and (best is None or index < best[0]):
            best = (index, title)
    if best is not None:
        return best[1]
    return fallback


def title_map_by_spu_id(spu_ids, locale: str) -> dict[int, str]:
    """spu pk → 本地化标题。最多 2 条查询（主链 + 「任何译文」兜底）。"""

    ids = sorted({int(value) for value in spu_ids if value})
    if not ids:
        return {}
    priority = locale_priority(locale)
    rank = {code: index for index, code in enumerate(priority)}
    rows = SpuTranslation.objects.filter(spu_id__in=ids, locale__in=priority).values_list(
        "spu_id", "locale", "title"
    )
    best: dict[int, tuple[int, str]] = {}
    for spu_id, code, title in rows:
        if not title:
            continue
        index = rank.get(code)
        if index is None:
            continue
        current = best.get(spu_id)
        if current is None or index < current[0]:
            best[spu_id] = (index, title)
    missing = [spu_id for spu_id in ids if spu_id not in best]
    if missing:
        for spu_id, title in (
            SpuTranslation.objects.filter(spu_id__in=missing)
            .exclude(title="")
            .order_by("pk")
            .values_list("spu_id", "title")
        ):
            best.setdefault(spu_id, (len(priority), title))
    return {spu_id: value[1] for spu_id, value in best.items()}


def title_map_by_public_id(public_ids, locale: str) -> dict[str, str]:
    """spu public_id（字符串）→ 本地化标题。最多 2 条查询，无 N+1。"""

    ids = sorted({str(value).strip() for value in public_ids if value})
    if not ids:
        return {}
    priority = locale_priority(locale)
    rank = {code: index for index, code in enumerate(priority)}
    try:
        rows = list(
            SpuTranslation.objects.filter(spu__public_id__in=ids, locale__in=priority).values_list(
                "spu__public_id", "locale", "title"
            )
        )
    except (ValueError, ValidationError):
        # 历史脏数据（spu_public_id 不是合法 UUID）时宁可回退原文，不 500。
        return {}
    best: dict[str, tuple[int, str]] = {}
    for public_id, code, title in rows:
        if not title:
            continue
        index = rank.get(code)
        if index is None:
            continue
        key = str(public_id)
        current = best.get(key)
        if current is None or index < current[0]:
            best[key] = (index, title)
    missing = [public_id for public_id in ids if public_id not in best]
    if missing:
        for public_id, title in (
            SpuTranslation.objects.filter(spu__public_id__in=missing)
            .exclude(title="")
            .order_by("pk")
            .values_list("spu__public_id", "title")
        ):
            best.setdefault(str(public_id), (len(priority), title))
    return {key: value[1] for key, value in best.items()}


# --------------------------------------------------------------------------
# 品类名称本地化（2026-12-04：英文模式消息中心商品条的品类仍是中文）
# --------------------------------------------------------------------------

# locale 语言前缀 → ``LocalCategory`` 的列名（列名不随 locale 走，映射必须写死）。
LOCAL_CATEGORY_FIELD_BY_LANG = {
    "zh": "name_zh",
    "en": "name_en",
    "ja": "name_ja",
    "ko": "name_ko",
    "de": "name_de",
    "fr": "name_fr",
    "nl": "name_nl",
}


def category_map_by_public_id(public_ids, locale: str) -> dict[str, str]:
    """spu public_id（字符串）→ 本地化品类名。一次 IN 查询，无 N+1。

    取值链：请求语言对应列 → ``name_en`` → ``name_zh`` → ``name``。
    没有 ``local_category`` 的 SPU 不进结果（调用方回退快照原文）。
    """

    ids = sorted({str(value).strip() for value in public_ids if value})
    if not ids:
        return {}
    primary = normalize_locale(locale) or DEFAULT_LOCALE
    field = LOCAL_CATEGORY_FIELD_BY_LANG.get(primary.split("-")[0].lower(), "name_en")
    fields = [
        "public_id",
        f"local_category__{field}",
        "local_category__name_en",
        "local_category__name_zh",
        "local_category__name",
    ]
    try:
        rows = list(
            Spu.objects.filter(public_id__in=ids, local_category__isnull=False).values_list(
                *fields
            )
        )
    except (ValueError, ValidationError):
        # 历史脏数据（public_id 不是合法 UUID）时宁可回退快照，不 500。
        return {}
    result: dict[str, str] = {}
    for public_id, *names in rows:
        for name in names:
            if name:
                result[str(public_id)] = str(name)
                break
    return result


def local_category_name(category, locale: str) -> str:
    """单个 ``LocalCategory`` 的本地化显示名（单对象场景，如会话商品卡）。

    取值链与 ``category_map_by_public_id`` 一致：请求语言列 → ``name_en``
    → ``name_zh`` → ``name``。
    """

    if category is None:
        return ""
    primary = normalize_locale(locale) or DEFAULT_LOCALE
    field = LOCAL_CATEGORY_FIELD_BY_LANG.get(primary.split("-")[0].lower(), "name_en")
    for value in (
        getattr(category, field, ""),
        category.name_en,
        category.name_zh,
        category.name,
    ):
        if value:
            return str(value)
    return ""


# 品类 label 的英文映射与 ``merchant_category_label`` 已下沉到
# ``catalog.merchant_category_labels``（购物端店铺页接口也要用同一份），
# 这里继续从模块顶部导入并对外保留原来的名字，调用方无需改动。


# --------------------------------------------------------------------------
# 商品描述 / SKU 规格值本地化（2026-12-04 用户口径 1-3）
# --------------------------------------------------------------------------
#
# 口径：按请求语言取译文，缺失时回退链为 请求语言 → en-GB/en → 原文（zh）。
# **不写库、不触发翻译管线**，只做读取时的展示本地化。
#
# 现状（2026-12-04 只读统计）：``SpuTranslation.description`` 全库为空、
# ``SkuSpecificationTranslation`` 只有 zh-CN/ja/ko/de/fr/nl/lb（没有 en-GB），
# 所以英文请求目前会回退到原始英文规格值（爬虫源数据本身是英文）——这是
# 「缺译文后续补数据」的部分，展示逻辑先按回退链实现。


def description_map_by_public_id(public_ids, locale: str) -> dict[str, str]:
    """spu public_id → 本地化描述（``SpuTranslation.description``）。一次 IN 查询。

    取值链与标题同优先级（``locale_priority``：请求语言 → en-GB/en → zh-CN/zh），
    只返回**有非空描述**的行；调用方用 ``spu.description`` 兜底。
    """

    ids = sorted({str(value).strip() for value in public_ids if value})
    if not ids:
        return {}
    priority = locale_priority(locale)
    rank = {code: index for index, code in enumerate(priority)}
    try:
        rows = (
            SpuTranslation.objects.filter(spu__public_id__in=ids, locale__in=priority)
            .exclude(description="")
            .values_list("spu__public_id", "locale", "description")
        )
    except (ValueError, ValidationError):
        # 历史脏数据（spu_public_id 不是合法 UUID）时宁可回退原文，不 500。
        return {}
    best: dict[str, tuple[int, str]] = {}
    for public_id, code, description in rows:
        index = rank.get(code)
        text = str(description or "").strip()
        if index is None or not text:
            continue
        key = str(public_id)
        current = best.get(key)
        if current is None or index < current[0]:
            best[key] = (index, text)
    return {key: value[1] for key, value in best.items()}


@dataclass(frozen=True)
class _UnitLocale:
    """``localize_display_units`` 只读 ``language_code``，给个轻量适配对象。"""

    language_code: str


def _unit_locale(locale: str) -> _UnitLocale:
    primary = normalize_locale(locale) or DEFAULT_LOCALE
    return _UnitLocale(language_code=primary.split("-")[0].lower())


def localize_specification_units(specification, locale: str):
    """规格展示单位口径（复用商城端 ``localize_display_units``）。

    只有中文把 ``inch`` / ``inches`` 换成「英寸」，其它语言原样；非 dict 原样。
    """

    if not isinstance(specification, dict) or not specification:
        return specification
    from catalog.localization_services import localize_display_units

    return localize_display_units(specification, _unit_locale(locale))


def _spec_locale_codes(locale: str) -> tuple[str, ...]:
    """规格译文只认同语言：``en-GB`` → (``en-GB``, ``en``)，不跨语言乱回退。

    与商城端 ``localized_specification`` 同口径：缺译文就用原文，不能拿德语
    规格去填英文界面。
    """

    primary = normalize_locale(locale) or DEFAULT_LOCALE
    codes = [primary]
    language = primary.split("-")[0].lower()
    if language and language != primary.lower():
        codes.append(language)
    return tuple(codes)


def specification_map_by_sku_id(specs_by_sku_id: dict, locale: str) -> dict[int, dict]:
    """``{sku_id: 原始规格 dict}`` → ``{sku_id: 展示用规格 dict}``。一次 IN 查询。

    - 有请求语言的 ``SkuSpecificationTranslation`` 就用译文；
    - 没有就用原文（爬虫源规格通常是英文，本地商品可能是中文）；
    - 两种情况都套用 ``localize_specification_units``（中文 inch → 英寸）。

    返回的 key 覆盖所有传入的 sku_id（值为空 dict 也返回），调用方无需判空。
    """

    raw_specs: dict[int, dict] = {}
    for sku_id, specification in (specs_by_sku_id or {}).items():
        try:
            key = int(sku_id)
        except (TypeError, ValueError):
            continue
        raw_specs[key] = specification if isinstance(specification, dict) else {}
    if not raw_specs:
        return {}

    codes = _spec_locale_codes(locale)
    rank = {code: index for index, code in enumerate(codes)}
    translated: dict[int, tuple[int, dict]] = {}
    rows = SkuSpecificationTranslation.objects.filter(
        sku_id__in=list(raw_specs), locale__code__in=codes
    ).values_list("sku_id", "locale__code", "specification")
    for sku_id, code, specification in rows:
        index = rank.get(code)
        if index is None or not isinstance(specification, dict) or not specification:
            continue
        current = translated.get(sku_id)
        if current is None or index < current[0]:
            translated[sku_id] = (index, specification)

    result: dict[int, dict] = {}
    for sku_id, raw in raw_specs.items():
        entry = translated.get(sku_id)
        value = entry[1] if entry is not None else raw
        result[sku_id] = localize_specification_units(value, locale)
    return result


# --------------------------------------------------------------------------
# 好评通知标题（用户口径 4-5：只有 REVIEW 通知要翻译，评论正文保持原样）
# --------------------------------------------------------------------------

# 管理端默认标题（``admin-web/src/views/NotificationsView.vue`` 的 compose.title）
# 与商家端英文文案一一对应；运营自定义的标题一律原样展示（不做机器翻译）。
REVIEW_NOTIFICATION_TITLE_ZH = "您收到一个商品好评"
REVIEW_NOTIFICATION_TITLE_EN = "You received a product review"
_REVIEW_NOTIFICATION_TITLES = {
    REVIEW_NOTIFICATION_TITLE_ZH,
    REVIEW_NOTIFICATION_TITLE_EN,
}


def localize_review_notification_title(title, locale: str) -> str:
    """好评通知标题按语言映射；非默认（运营自定义）标题原样返回。"""

    value = str(title or "").strip()
    if not value:
        return str(title or "")
    if value not in _REVIEW_NOTIFICATION_TITLES:
        return title
    primary = normalize_locale(locale) or DEFAULT_LOCALE
    is_en = primary.lower().startswith("en")
    return REVIEW_NOTIFICATION_TITLE_EN if is_en else REVIEW_NOTIFICATION_TITLE_ZH

