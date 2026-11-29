"""检索归一化与相关度打分（需求 04 C13 / S11 共用同一口径）。

为什么单独成模块：购物端商品搜索（C13）、商家端商品搜索（S11）和顶部
搜商家（C06）都要「归一化 + 排序」同一套规则。前端只调接口，不另写一份
JS 规则，避免前后端口径漂移。

归一化 ``normalize_query()``：
- 小写；
- 标点 / 运算符 → 空格（保留 Unicode 字母数字，中文词不受影响）；
  BOOLEAN MODE 的 ``+ - < > ( ) ~ * " @`` 一并去掉，避免语法或语义注入；
- 连续空白压成一个空格；
- 简单单复数归一：``iphones → iphone``、``cables → cable``、
  ``watches → watch``、``boxes → box``、``stories → story``。
  规则刻意保守（只处理常见英文复数），改的是**检索词**这一侧；
  商品标题侧也按同样规则归一后比较，所以「iphone」能命中标题里的
  「iPhones」，「iPhones」也能命中「iPhone」。

空格差异兜底 ``compact_text()``：
- 去掉空白与少量连接符（``- _ . / , & ' ( ) +``）后再比较，
  ``iphone case`` 与 ``iphonecase``、``USB-C`` 与 ``usbc`` 视为同一串。
- 数据库侧的 compact 过滤用 ``catalog.search_services._compact_expression``，
  字符集必须与本函数的 ``COMPACT_DROP_CHARS`` 保持一致。

相关度 ``relevance_score()``（商品，值越大越相关）：
- 100 标题整串相等；
- 80  标题整词命中（每个检索词都是标题里的完整单词）；
- 70  标题前缀命中（标题以检索串开头）；
- 60  标题词前缀命中（每个检索词都是标题某个单词的前缀，如 ``wire`` → ``wireless``）；
- 50  标题包含（含去空格后的包含）；
- 20  品牌名 / 类目名命中；
- 0   无关 —— 调用方必须把 0 分商品从结果与 total 中排除。

``merchant_relevance_score()``（商家，C06）：
- 100 名称整串相等 → 80 名称前缀 → 60 名称整词/词前缀/包含
  → 50 商家 ID 完全相等 → 40 商家 ID 包含 → 20 店铺 slug 命中 → 0 无关。
"""

import re

__all__ = [
    "COMPACT_DROP_CHARS",
    "LEVEL_NONE",
    "compact_text",
    "merchant_relevance_score",
    "normalize_query",
    "normalize_text",
    "query_terms",
    "relevance_score",
    "singularize",
    "split_variants",
    "text_match_level",
]

#: ``compact_text`` 丢弃的字符（与 search_services 的 SQL REPLACE 链一一对应）。
COMPACT_DROP_CHARS = (" ", "-", "_", ".", "/", ",", "&", "'", "(", ")", "+")

#: 命中档位（越大越好），0 = 不命中。
LEVEL_NONE = 0
LEVEL_SPLIT = 1
LEVEL_CONTAINS = 2
LEVEL_WORD_PREFIX = 3
LEVEL_PREFIX = 4
LEVEL_WHOLE_WORD = 5
LEVEL_EXACT = 6

# 连写检索词拆词的每段最短长度（太短会误伤，如 「17」）。
MIN_SPLIT_PART = 3

# 非字母数字 → 空格（保留 Unicode 词字符；下划线也算词字符，稍后单独处理）。
_NON_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)
_UNDERSCORE_RE = re.compile(r"_+")

# 标题侧档位 → 分数。顺序即需求口径：整词 > 前缀 > 包含 > 品牌/类目。
_TITLE_SCORES = {
    LEVEL_EXACT: 100,
    LEVEL_WHOLE_WORD: 80,
    LEVEL_PREFIX: 70,
    LEVEL_WORD_PREFIX: 60,
    LEVEL_CONTAINS: 50,
    LEVEL_SPLIT: 45,
}
_BRAND_CATEGORY_SCORE = 20


def normalize_text(text: str) -> str:
    """小写 + 标点转空格 + 压缩空白（不拆词、不做单复数）。"""

    lowered = (text or "").lower()
    spaced = _NON_WORD_RE.sub(" ", lowered)
    spaced = _UNDERSCORE_RE.sub(" ", spaced)
    return " ".join(spaced.split())


def singularize(token: str) -> str:
    """保守英文单复数归一：只剥常见复数后缀，不做词干提取。

    只对检索词与标题词做「同形」判断，不写回数据库，也不影响原词展示。
    """

    if len(token) <= 3 or token.isdigit():
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith(("sses", "shes", "ches", "xes", "zes")):
        return token[:-2]
    if token.endswith("s") and not token.endswith(("ss", "us", "is")):
        return token[:-1]
    return token


def query_terms(text: str) -> list[str]:
    """归一化检索词：小写、去标点、单复数归一、保序去重。"""

    terms: list[str] = []
    for token in normalize_text(text).split():
        term = singularize(token)
        if term and term not in terms:
            terms.append(term)
    return terms


def normalize_query(text: str) -> str:
    """对外口径：归一化后的完整检索串（空格分隔的检索词）。"""

    return " ".join(query_terms(text))


def compact_text(text: str) -> str:
    """去空白/连接符后的紧凑串，用于「空格差异不降低质量」的兜底比较。"""

    lowered = (text or "").lower()
    for char in COMPACT_DROP_CHARS:
        lowered = lowered.replace(char, "")
    return lowered


def _words(value: str) -> list[str]:
    return [singularize(token) for token in normalize_text(value).split()]


def split_variants(term: str, *, min_part: int = MIN_SPLIT_PART) -> list[tuple[str, str]]:
    """连写检索词的两段拆法：``iphonecase`` → ``[('iph','onecase'), …, ('iphone','case')]``。

    用户在「iPhone 18」和「iPhone18」之间来回写是常态，单段 LIKE / FULLTEXT
    都命中不了连写词；两段拆法覆盖「词 + 词」「词 + 数字」两种粘连。
    """

    variants = []
    for index in range(min_part, len(term) - min_part + 1):
        variants.append((term[:index], term[index:]))
    return variants


def _single_level(term: str, value: str) -> int:
    """单个检索词在一个字段里的命中档位。"""

    if not term or not value:
        return LEVEL_NONE
    words = _words(value)
    compact_value = compact_text(value)
    if normalize_text(value) == term:
        return LEVEL_EXACT
    if term in words:
        return LEVEL_WHOLE_WORD
    if compact_value.startswith(compact_text(term)):
        return LEVEL_PREFIX
    if any(word.startswith(term) for word in words):
        return LEVEL_WORD_PREFIX
    compact_term = compact_text(term)
    if compact_term and compact_term in compact_value:
        return LEVEL_CONTAINS
    # 连写词兜底：拆成两段且两段都出现在该字段里（顺序与位置不限）。
    if len(term) >= MIN_SPLIT_PART * 2:
        for left, right in split_variants(term):
            if compact_text(left) in compact_value and compact_text(right) in compact_value:
                return LEVEL_SPLIT
    return LEVEL_NONE


def text_match_level(query: str, value: str) -> int:
    """整个检索串在一个字段里的命中档位（多词时要求每个词都命中）。"""

    normalized = normalize_query(query)
    if not normalized or not value:
        return LEVEL_NONE
    if normalize_text(value) == normalized:
        return LEVEL_EXACT
    terms = normalized.split()
    levels = [_single_level(term, value) for term in terms]
    if not all(levels):
        return LEVEL_NONE
    return min(levels)


def relevance_score(*, query: str, title: str, brand_name: str = "", category_name: str = "") -> int:
    """商品文档相关度。返回 0 表示与检索词无关，调用方必须排除。"""

    terms = query_terms(query)
    if not terms:
        return LEVEL_NONE
    # 标题整串相等优先（不受单复数归一影响）。
    if normalize_text(title) == normalize_query(query):
        return _TITLE_SCORES[LEVEL_EXACT]

    title_levels = [_single_level(term, title) for term in terms]
    if all(title_levels):
        return _TITLE_SCORES[min(title_levels)]

    # 标题没全中时，每个检索词仍要在标题/品牌/类目里各自命中，否则算无关。
    for term, title_level in zip(terms, title_levels):
        if title_level:
            continue
        best_other = max(
            _single_level(term, brand_name),
            _single_level(term, category_name),
        )
        if best_other == LEVEL_NONE:
            return LEVEL_NONE
    return _BRAND_CATEGORY_SCORE


def merchant_relevance_score(
    *, query: str, display_name: str, public_id: str = "", slug: str = ""
) -> int:
    """商家相关度（C06）：名称档位 > 商家 ID > slug；0 = 无关。"""

    normalized = normalize_query(query)
    if not normalized:
        return 0

    name_level = text_match_level(normalized, display_name)
    if name_level == LEVEL_EXACT:
        return 100
    if name_level == LEVEL_PREFIX:
        return 80
    if name_level:
        return 60

    compact_query = compact_text(normalized)
    compact_id = compact_text(public_id)
    if compact_query and compact_id:
        if compact_id == compact_query:
            return 50
        if compact_query in compact_id:
            return 40

    if text_match_level(normalized, slug):
        return 20
    return 0
