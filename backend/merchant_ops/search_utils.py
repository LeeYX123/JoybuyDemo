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
import uuid

from django.db import connection
from django.db.models import CharField, Q, UUIDField, Value
from django.db.models.functions import Lower, Replace
from django.db.models.lookups import Lookup

from catalog.models import SpuTranslation

# 归一化时要去掉的连接符：半角空格、全角空格、不换行空格、制表、各种连字符、下划线。
_SEPARATORS = (" ", "\u3000", "\u00a0", "\t", "-", "‐", "‑", "_")
_COMPACT_RE = re.compile(r"[\s\u3000\u00a0\-‐‑_]+")

# A-11（2026-12-02）：UUID 形态判定——去空格后 6~36 位十六进制/连字符。
# 命中形态的查询**只走 ID 分支**，不再拼标题子查询（`public_id__icontains`
# 对 UUID 列做全模糊 cast，无法走索引 → 全表扫描）。
_UUID_LIKE_RE = re.compile(r"^[0-9a-f-]{6,36}$")
_NON_HEX_RE = re.compile(r"[^0-9a-f]")
_LIKE_WILDCARD_RE = re.compile(r"[%_\\]")

# 快照标题 SQL 归一化列的别名（``QuerySet.alias`` 注入，配合 build_snapshot_title_q）。
NORMALISED_ALIAS = "_qsn_norm"


def normalise_search_text(text: str) -> str:
    """去分隔符 + 小写：``iPhone 18`` / ``iPhone-18`` → ``iphone18``。"""

    return _COMPACT_RE.sub("", str(text or "")).strip().lower()


def _normalised_title():
    """SQL 侧把标题也归一化（小写 + 去分隔符），与 :func:`normalise_search_text` 同口径。"""

    return _normalised_text("title")


def _normalised_text(field: str):
    """任意字段的 SQL 归一化表达式（小写 + 去分隔符），用于快照标题。"""

    expression = Lower(field)
    for separator in _SEPARATORS:
        expression = Replace(expression, Value(separator), Value(""))
    return expression


# 2026-12-03：商品名搜索全线加速。InnoDB ngram FULLTEXT 索引的 token 下限为 3
# 字符（迁移 ``catalog.0031``），比它短的查询 MATCH 恒为空，仍走原 LIKE——
# 因此「短词」的结果集与加速前**逐 id 一致**。
FULLTEXT_MIN_QUERY_LEN = 3
# 从查询里抽「可进 BOOLEAN MODE 的片段」：>=3 的英文/数字连续段、>=3 的汉字段。
_FULLTEXT_SEED_RE = re.compile(r"[0-9a-z]{3,}|[\u4e00-\u9fff]{3,}")
_FULLTEXT_STRIP_RE = re.compile(r"[^\w\u4e00-\u9fff]+")


class BooleanFullTextLookup(Lookup):
    """``title__fulltext="..."`` → ``MATCH(title) AGAINST (%s IN BOOLEAN MODE)``。

    只在 MySQL 上生成 SQL（SQLite 没有 ngram 全文索引，调用方已提前回退 LIKE；
    这里再兜一层 ``1 = 0``，防止误用成「全表命中」）。
    """

    lookup_name = "fulltext"
    prepare_rhs = False

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        if connection.vendor != "mysql":
            return "1 = 0", []
        return f"MATCH({lhs}) AGAINST (%s IN BOOLEAN MODE)", [*lhs_params, str(self.rhs)]


CharField.register_lookup(BooleanFullTextLookup)


def _fulltext_seeds(raw: str, compact: str) -> list[str]:
    """查询 → MATCH 种子片段（去重、最多 6 个）。

    词间空格在 ngram 索引里是分隔符（``coffee beans`` 的标题不会产生跨空格的
    bigram），所以**先按空格取原词**；连写词（``iphone18`` / ``coffeebeans``）
    再补紧凑串里的连续段，以及前/后 4 字符——后者保证「紧凑词命中带空格标题」
    （S11）仍然能进候选集，最终由精确 LIKE 条件收敛结果。
    """

    seeds: list[str] = []
    for token in str(raw or "").split():
        cleaned = _FULLTEXT_STRIP_RE.sub("", token)
        if len(cleaned) >= FULLTEXT_MIN_QUERY_LEN:
            seeds.append(cleaned)
    seeds.extend(_FULLTEXT_SEED_RE.findall(compact))
    if len(compact) >= 4:
        seeds.extend((compact[:4], compact[-4:]))
    unique: list[str] = []
    for seed in seeds:
        if seed not in unique:
            unique.append(seed)
    return unique[:6]


def _fulltext_boolean(seeds: list[str]) -> str:
    """多个种子用空格连接 = BOOLEAN MODE 的 OR（精确性由外层 LIKE 条件保证）。"""

    return " ".join(f'"{seed}"' for seed in seeds)


def _like_title_condition(raw: str, compact: str) -> Q:
    """原口径的三路精确匹配：原词 / 紧凑词 / 标题归一化后包含紧凑词。"""

    condition = Q(title__icontains=raw) if raw else Q()
    if compact and compact != raw.lower():
        condition |= Q(title__icontains=compact)
    if compact:
        condition |= Q(_norm__contains=compact)
    return condition


def title_match_spu_ids(query: str):
    """「标题命中」的 spu_id 子查询（全站商品名搜索唯一实现）。

    调用方按自己的字段形态拼外层条件：
      - Spu 级：``Q(pk__in=title_match_spu_ids(q))``
      - Offer 级：``Q(sku__spu_id__in=title_match_spu_ids(q))``

    2026-12-03 加速：查询 >= 3 字符时先走 ngram FULLTEXT 取候选（``MATCH``），
    再用原三路 LIKE 在候选集上精确收敛——结果与纯 LIKE 相同，但只扫命中的
    几千行而不是 79.5k 行。短词（< 3 字符）/ 非 MySQL / 无可用种子时保持原
    LIKE 行为（短词结果与加速前逐 id 一致）。
    """

    raw = str(query or "").strip()
    compact = normalise_search_text(raw)

    def _like_queryset():
        return (
            SpuTranslation.objects.annotate(_norm=_normalised_title())
            .filter(_like_title_condition(raw, compact))
            .values("spu_id")
        )

    if not raw or connection.vendor != "mysql" or len(compact) < FULLTEXT_MIN_QUERY_LEN:
        return _like_queryset()
    seeds = _fulltext_seeds(raw, compact)
    if not seeds:
        return _like_queryset()
    matching = (
        SpuTranslation.objects.annotate(_norm=_normalised_title())
        .filter(title__fulltext=_fulltext_boolean(seeds))
        .filter(_like_title_condition(raw, compact))
        .values("spu_id")
    )
    # 边界：连写词与标题分隔符完全错位（如 ``18gb`` → 「18 GB」）时 MATCH 无
    # 候选，但 LIKE 仍应命中；回退 LIKE 保证不漏结果（这类查询很少，慢一次可接受）。
    return matching if matching.exists() else _like_queryset()


def build_title_search_q(query: str, *, prefix: str = ""):
    """「标题命中」条件（G-05 / A-01）：管理端各处共用本函数，不另写归一化。

    与 :func:`title_match_spu_ids` 同口径（2026-12-03 起内部走 FULLTEXT 候选 +
    精确 LIKE）。``prefix`` 是外层 queryset 到 ``Spu`` 的过滤路径（Spu 级留空，
    Offer 级 ``sku__spu__``，Sku 级 ``spu__``）。

    没有关键词（空串 / 纯空格）时返回 ``None``——调用方据此视为「不筛选」，
    不要把空词拼进 ``__icontains``（``%%`` 会扫全表）。
    """

    raw = str(query or "").strip()
    if not raw:
        return None
    return Q(**{f"{prefix}pk__in": title_match_spu_ids(raw)})


# ---------------------------------------------------------------------------
# A-11（2026-12-02）：商品搜索性能——先判形态，再决定走 ID 分支还是标题分支
# ---------------------------------------------------------------------------
#
# 根因：老代码把「标题子查询 OR public_id = UUID(q) OR public_id__icontains=q」
# 用 OR 拼在一起。``__icontains`` 对 UUID 列做文本 cast + 两侧模糊（``%x%``），
# 用不了唯一索引，整条 SQL 退化为全表扫描（实测 23,329 行 / 1.5s）。
#
# 改法（四处入口共用本文件的实现，禁止各写一套）：
#   1. :func:`is_uuid_like` 判定形态；
#   2. UUID 形态 → 只走 ID 分支（完整 UUID 走 ``=`` 唯一索引，前缀走左锚定
#      ``LIKE 'xxx%'``），**跳过**标题子查询；
#   3. 其他形态 → 只走标题分支（仍是 ``build_title_search_q`` 的归一化口径）。
#
# 注意：本库的 ``public_id`` 在 MySQL 里是 ``char(32)``（Django UUIDField 不存
# 连字符），所以前缀匹配**不能**再加 ``CAST(... AS CHAR)``——加了就变成表达式
# 比较，实测退化为 ``type=index`` 全索引扫（rows=23215）；直接 ``LIKE 'x%'``
# 才能走 ``spu_public_id_xxx_uniq`` 的 range（实测 rows=1）。


def is_uuid_like(query: str) -> bool:
    """去空格（并小写）后是否为 UUID 形态：``^[0-9a-f-]{6,36}$``。

    大写 UUID 先小写再判定——用户从后台别的页面复制过来常是大写，按原文
    匹配 `[0-9a-f]` 会漏判成标题搜索，反而搜不到。
    """

    return bool(_UUID_LIKE_RE.match(str(query or "").strip().lower()))


def parse_uuid(query: str):
    """完整 UUID（带不带连字符都行）→ ``uuid.UUID``；否则 ``None``。"""

    try:
        return uuid.UUID(str(query or "").strip())
    except (ValueError, AttributeError, TypeError, OverflowError):
        return None


def _prefix_text(field, query: str) -> str:
    """把查询转成前缀文本：UUID 列去掉连字符（库里就是 32 位 hex），字符列去掉 LIKE 通配符。"""

    raw = str(query or "").strip().lower()
    if isinstance(field, UUIDField) or field is None:
        return _NON_HEX_RE.sub("", raw)
    return _LIKE_WILDCARD_RE.sub("", raw)


class UuidPrefixLookup(Lookup):
    """前缀匹配 lookup：左锚定 ``<col> LIKE 'xxx%'``（不做 ``%xxx%``）。

    用于 UUID 列（边走 ``char(32)`` 唯一索引）与订单号这类字符列。故意不用
    Django 自带的 ``__startswith``：MySQL 后端会生成
    ``LIKE BINARY CONCAT(REPLACE(...), '%')``，模式不是常量 → 优化器无法
    取前缀范围，实测退化成全索引扫。
    """

    lookup_name = "uuid_prefix"
    prepare_rhs = False  # 保留原始字符串，别让 UUIDField 去校验（前缀不是合法 UUID）

    def as_sql(self, compiler, connection):
        lhs, lhs_params = self.process_lhs(compiler, connection)
        prefix = _prefix_text(self.lhs.output_field, self.rhs)
        if not prefix:
            return "1 = 0", []
        return f"{lhs} LIKE %s", [*lhs_params, f"{prefix}%"]


UUIDField.register_lookup(UuidPrefixLookup)
CharField.register_lookup(UuidPrefixLookup)


def _resolve_field(model, path: str):
    """``public_id`` / ``spu__public_id`` → 末段字段对象（用于判断 UUID 还是字符列）。"""

    current = model
    field = None
    for part in str(path).split("__"):
        try:
            field = current._meta.get_field(part)
        except Exception:  # noqa: BLE001 - 路径写错时退回字符串前缀匹配
            return None
        if field.is_relation and not field.auto_created:
            current = field.related_model
    return field


def id_branch_q(model, id_field: str, query: str) -> Q:
    """ID 分支条件：完整 UUID → 等值（唯一索引）；前缀 → 左锚定 LIKE。"""

    field = _resolve_field(model, id_field)
    if isinstance(field, UUIDField):
        parsed = parse_uuid(query)
        if parsed is not None:
            return Q(**{id_field: parsed})
    return Q(**{f"{id_field}__uuid_prefix": str(query or "").strip()})


def rank_applies(query: str) -> bool:
    """关键词形态（非空、非 UUID）→ 需要标题搜索分支。

    2026-12-03 起命中集**不再做 6 段 CASE 相关度排序**（那会把 FULLTEXT 候选
    退化成 DEPENDENT SUBQUERY + temporary/filesort）；本函数仅保留为形态判定，
    调用方用稳定排序（``-created_at, -pk`` / ``-updated_at, -pk``）。
    """

    raw = str(query or "").strip()
    return bool(raw) and not is_uuid_like(raw)


def build_snapshot_title_q(query: str, *, field: str = "title", normalise_alias: str | None = None):
    """快照标题的归一化匹配（订单行 ``items__title`` / 一键下单 ``product_title``）。

    这两处没有 ``SpuTranslation`` 关联可查，口径为「原词 icontains ∪ 紧凑词
    icontains ∪ SQL 归一化后包含紧凑词」——与 :func:`build_title_search_q` 同一份
    归一化（``iphone18`` 也能命中「iPhone 18」快照）。

    SQL 归一化那一支需要调用方先把字段别名注进去（``QuerySet.alias``），别名由
    :data:`NORMALISED_ALIAS` 约定；不传 ``normalise_alias`` 时退化为前两支。
    空词返回 ``None``。
    """

    raw = str(query or "").strip()
    if not raw:
        return None
    compact = normalise_search_text(raw)
    condition = Q(**{f"{field}__icontains": raw})
    if compact and compact != raw.lower():
        condition |= Q(**{f"{field}__icontains": compact})
    if compact and normalise_alias:
        condition |= Q(**{f"{normalise_alias}__contains": compact})
    return condition


def apply_text_or_id_filter(
    queryset,
    query: str,
    *,
    title_q_builder,
    id_field: str,
    extra_text_q=None,
    normalise_field: str | None = None,
):
    """A-11 形态分流：UUID 形态只走 ID 分支，其他只走标题分支（四个入口共用）。

    :param title_q_builder: ``raw -> Q | None``，标题条件构造器。商品侧传
        ``build_title_search_q``（可用 ``functools.partial`` 绑定 ``prefix``），
        快照标题侧传 ``build_snapshot_title_q``。
    :param id_field: ID 分支的 ORM 路径，如 ``public_id`` / ``spu__public_id``。
    :param extra_text_q: 可选，``raw -> Q`` 或直接 Q。仅**非 UUID 形态**时并入
        条件——商家名称、运单号这类非商品文本分支保持原有能力（UUID 形态下
        这些分支本来也命不中，跳过可省掉整段 OR）。
    :param normalise_field: 可选，快照标题字段路径（``product_title`` /
        ``items__title``）。给了就用 ``QuerySet.alias`` 挂一个 SQL 归一化列，
        使 ``iphone18`` 能命中「iPhone 18」这类快照标题。
    """

    raw = str(query or "").strip()
    if not raw:
        return queryset
    if is_uuid_like(raw):
        return queryset.filter(id_branch_q(queryset.model, id_field, raw))
    if normalise_field:
        queryset = queryset.alias(**{NORMALISED_ALIAS: _normalised_text(normalise_field)})
    condition = title_q_builder(raw) if title_q_builder is not None else None
    if extra_text_q is not None:
        extra = extra_text_q(raw) if callable(extra_text_q) else extra_text_q
        if extra is not None:
            condition = extra if condition is None else condition | extra
    if condition is None:
        return queryset
    return queryset.filter(condition)
