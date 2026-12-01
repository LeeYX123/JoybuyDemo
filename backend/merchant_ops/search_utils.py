"""商家端商品搜索的归一化与相关度（需求 S11，2026-11-29）。

背景：商家搜「iPhone18」时，库里标题是「Apple iPhone 18 256G」，朴素的
``title__icontains`` 命中不到；反过来搜「iPhone 18」也命中不到
「iPhone-18」。这里统一做三件事：

1. **查询归一化**：去掉内部空格 / 连字符 / 下划线 / 全角空格并小写
   （只用于比对，不改用户输入的原样展示）。
2. **多形态匹配**：原词 icontains、紧凑词 icontains、以及「标题也归一化后
   包含紧凑词」三个条件取并集 —— ``iPhone18`` / ``iphone 18`` / ``iPhone-18``
   命中同一批商品。
3. **相关度排序**：整词命中 > 前缀命中 > 子串命中（> 仅归一化命中）。

服务商家端商品池（``/merchant/catalog/products``）、本店商品
（``/merchant/listings``），以及 2026-12-02 起的**管理端**按标题检索
（G-05 / A-01：商品池、销售报价下拉、活动选品、一键下单选品共用
:func:`build_title_search_q`，口径只有这一份）；购物端搜索有自己的排序策略，
这里不动。
"""

from __future__ import annotations

import re

from django.db.models import Case, IntegerField, Q, Value, When
from django.db.models.functions import Lower, Replace

from catalog.models import SpuTranslation

# 归一化时要去掉的连接符：半角空格、全角空格、不换行空格、制表、各种连字符、下划线。
_SEPARATORS = (" ", "\u3000", "\u00a0", "\t", "-", "‐", "‑", "_")
_COMPACT_RE = re.compile(r"[\s\u3000\u00a0\-‐‑_]+")


def normalise_search_text(text: str) -> str:
    """去分隔符 + 小写：``iPhone 18`` / ``iPhone-18`` → ``iphone18``。"""

    return _COMPACT_RE.sub("", str(text or "")).strip().lower()


def _normalised_title():
    """SQL 侧把标题也归一化（小写 + 去分隔符），与 :func:`normalise_search_text` 同口径。"""

    expression = Lower("title")
    for separator in _SEPARATORS:
        expression = Replace(expression, Value(separator), Value(""))
    return expression


def title_match_spu_ids(query: str):
    """「标题命中」的 spu_id 子查询：原词 / 紧凑词 / 归一化标题 三路并集。

    调用方按自己的字段形态拼外层条件：
      - Spu 级：``Q(pk__in=title_match_spu_ids(q))``
      - Offer 级：``Q(sku__spu_id__in=title_match_spu_ids(q))``
    """

    raw = str(query or "").strip()
    compact = normalise_search_text(raw)
    condition = Q(title__icontains=raw) if raw else Q()
    if compact and compact != raw.lower():
        condition |= Q(title__icontains=compact)
    if compact:
        condition |= Q(_norm__contains=compact)
    return SpuTranslation.objects.annotate(_norm=_normalised_title()).filter(condition).values(
        "spu_id"
    )


def build_title_search_q(query: str, *, prefix: str = ""):
    """「标题命中」条件（G-05 / A-01）：管理端各处共用本函数，不另写归一化。

    与 :func:`title_match_spu_ids` 同口径——原词 icontains ∪ 紧凑词 icontains ∪
    标题归一化后包含紧凑词，三路并集。``prefix`` 是外层 queryset 到 ``Spu`` 的
    过滤路径（Spu 级留空，Offer 级 ``sku__spu__``，Sku 级 ``spu__``）。

    没有关键词（空串 / 纯空格）时返回 ``None``——调用方据此视为「不筛选」，
    不要把空词拼进 ``__icontains``（``%%`` 会扫全表）。
    """

    raw = str(query or "").strip()
    if not raw:
        return None
    return Q(**{f"{prefix}pk__in": title_match_spu_ids(raw)})


def title_search_rank(query: str, *, prefix: str = ""):
    """相关度：0 整词/前缀命中，1 原文子串命中，2 仅归一化后命中，3 未命中标题。

    ``prefix`` 同 :func:`build_title_search_q`：外层 queryset 不是 ``Spu`` 时
    传 ``spu__`` / ``sku__spu__``，``When`` 的比较键跟着换。
    """

    raw = str(query or "").strip()
    compact = normalise_search_text(raw)
    ids = lambda **filters: (  # noqa: E731 - 局部小工具，避免重复三段 annotate
        SpuTranslation.objects.annotate(_norm=_normalised_title())
        .filter(**filters)
        .values("spu_id")
    )
    key = f"{prefix}pk__in"
    whens = []
    if raw:
        whens.append(When(**{key: ids(title__iexact=raw)}, then=Value(0)))
        whens.append(When(**{key: ids(title__istartswith=raw)}, then=Value(0)))
        whens.append(When(**{key: ids(title__icontains=raw)}, then=Value(1)))
    if compact:
        whens.append(When(**{key: ids(_norm__iexact=compact)}, then=Value(0)))
        whens.append(When(**{key: ids(_norm__startswith=compact)}, then=Value(0)))
        whens.append(When(**{key: ids(_norm__contains=compact)}, then=Value(2)))
    if not whens:
        return Value(0)
    return Case(*whens, default=Value(3), output_field=IntegerField())
