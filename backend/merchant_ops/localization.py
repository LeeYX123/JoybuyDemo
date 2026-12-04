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

性能纪律：所有列表都必须**批量**取译文（一次 IN 查询），不允许在循环里
逐行查 ``spu.translations``——商家端列表刚做过去 DISTINCT / 轻列 / 服务端
分页优化，不能再把 N+1 加回来。
"""

from django.core.exceptions import ValidationError

from catalog.models import Spu, SpuTranslation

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


# 商家端 11 个固定品类的英文名 —— **必须与购物端一级品类口径一致**，
# 英文名照抄 ``catalog/management/commands/seed_standard_categories.py``
# 的 ``STANDARD_CATEGORIES``（购物端 header/品类面板同源）。
MERCHANT_CATEGORY_LABELS_EN = {
    "HOME": "Home & Living",
    "ELECTRONICS": "Electronics",
    "BEAUTY": "Beauty",
    "SMALL_APPLIANCE": "Home Appliances",
    "HEALTH": "Health & Wellness",
    "COMPUTER": "Computers & Accessories",
    "APPAREL": "Clothing & Accessories",
    "OUTDOOR": "Outdoor & Sports",
    "PET": "Pets",
    "BABY": "Toys, Baby and Kids",
    "GAMES": "Gaming & Accessories",
    # 「活动商品」是筛选标记，不是品类（base-3 的 platformCategories 里同样作为一项）。
    "ACTIVITY": "Activity",
    "未分类": "Uncategorized",
}


def merchant_category_label(value: str, locale: str) -> str:
    """商家端固定品类 label 的本地化（只影响商家端；管理端仍用中文）。

    - 默认/中文：**原样返回** ``Spu.merchant_category_label(value)``（零行为变化）；
    - 英文：返回与购物端一级品类一致的英文名；
    - 其它语言（de/fr/nl/ja/ko）：暂回退英文。

    ``ACTIVITY``（「活动商品」筛选标记）不在 ``Spu.MerchantCategory`` 枚举里，
    单独给中英文名，不能落到 ``Spu.merchant_category_label``（会 ValueError）。
    """

    label_locale = normalize_locale(locale) or DEFAULT_LOCALE
    is_en = label_locale.lower().startswith("en")
    key = str(value or "").strip()
    if key == "ACTIVITY":
        return MERCHANT_CATEGORY_LABELS_EN["ACTIVITY"] if is_en else "活动商品"
    if not is_en:
        return Spu.merchant_category_label(value)
    if not key:
        return MERCHANT_CATEGORY_LABELS_EN["未分类"]
    return MERCHANT_CATEGORY_LABELS_EN.get(key) or Spu.merchant_category_label(value)

