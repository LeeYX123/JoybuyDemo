"""类目清理 + 一级名统一上产线的幂等管理命令（2026-12-02）。

2026-12-02 dev 上已完成「类目清理 + 商品移动 + 一级名统一」一批数据操作
（HANDOFF 0e9/0ec 等），本命令把同一口径以**幂等、可回滚**的形式落到产线：

1. **商品移动**：按「源本地类目 slug + zh-CN 标题关键词」把误归类商品搬到
   目标类目，同时改 ``Spu.local_category`` 与 ``Spu.merchant_category``；
   每个商品只归第一条命中的规则（规则按固定优先级排序）。命中后逐市场
   重建搜索文档（存在文档或有 ACTIVE 报价的市场）。
2. **类目删除**：7 个本地二级（含各自 ``category_mapping``）与源站商品类目
   树的 3 个节点（167/192/8425）。删除前把仍挂在被删类目/节点上的引用
   处理干净（商品挪走、``product_category.local_category`` 置 NULL、源节点
   商品重挂父节点）；**任何类目删除时仍有引用 → 跳过删除并在报告列出残留**
   （绝不级联删业务数据）。
3. **一级名统一**：6 个一级类目 ``name_zh`` 旧名 → 新名，仅当当前值仍是
   旧名才改（已是新名跳过），并记入回滚 SQL。
4. **第二轮收尾（方案 D，``--residual-map``）**：A 轮后 6 个残留类目里还剩
   414 个商品（规则不命中）。按「dev 现归类」映射（``residual_dev_mapping_fresh.json``，
   public_id → dev 当前 ``local_category`` slug）把它们搬走：改
   ``local_category`` + ``merchant_category`` 按**目标类目根域**重算 + 逐市场
   重建搜索文档；搬完后这 6 个类目走与 A 轮相同的删除流程（含先清
   ``product_category.local_category`` 指向）。dev 目标 slug 在本库解析不到、
   商品不在源类目、根域无对应商家品类 → 一律跳过并列明细，绝不猜。

定位一律用 slug / source_id / 外键，**不写死 dev 库主键**（dev 与产线
主键可能不同）。

用法::

    # 看计划（不写库）：每类目删否+原因、每规则命中数+样例、残留、缺失
    python manage.py apply_category_cleanup_20261202 --dry-run \
        --report var/category_cleanup_20261202/prod_dryrun.json

    # 真正执行（全程 transaction.atomic + 回滚 SQL）
    python manage.py apply_category_cleanup_20261202 --apply \
        --rollback-file /srv/backups/category_cleanup_rollback_20261202.sql

    # 第二轮（方案 D）：按 dev 现归类搬空 6 个残留类目后删除它们
    python manage.py apply_category_cleanup_20261202 --dry-run \
        --residual-map var/category_cleanup_20261202/residual_dev_mapping_fresh.json \
        --report var/category_cleanup_20261202/prod_round2_dryrun.json
    python manage.py apply_category_cleanup_20261202 --apply \
        --residual-map var/category_cleanup_20261202/residual_dev_mapping_fresh.json \
        --rollback-file /srv/backups/category_cleanup_round2_20261202.sql

幂等：类目已不存在 → 跳过；商品已在目标类目 → 不再是候选；重复 ``--apply``
第二次应为 0 变更。``--residual-map`` 的执行同样幂等：6 个类目删完后重跑，
所有映射条目按 ``source_absent`` 跳过，计划为 0 变更。
"""

import json
from dataclasses import dataclass
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import transaction

from catalog.models import (
    CategoryMapping,
    LocalCategory,
    ProductCategory,
    ProductSearchDocument,
    Spu,
    SpuTranslation,
)

SOURCE_SYSTEM = "joybuy_uk"
ZH_LOCALE = "zh-CN"

#: 要删除的 7 个本地二级（按 slug 定位；dev 主键 64/67/94/107/112/70/191 不通用）。
DELETE_LOCAL_SLUGS = (
    "sexual-wellbeing-family-planning",
    "period-products-intimate-care",
    "hair-styling-tools",
    "toothbrushes-flossers",
    "male-grooming",
    "pet-health",
    "pc-gaming",
)

#: 要删除的源站商品类目节点（ProductCategory.source_id，catalog=joybuy_uk）。
DELETE_PRODUCT_CATEGORY_SOURCE_IDS = ("167", "192", "8425")

#: 方案 D 第二轮（HANDOFF 0ee）：A 轮后仍残留商品的 6 个本地二级。
#: 这些类目的商品按 ``--residual-map``（dev 现归类）搬空后再删除；
#: DELETE_LOCAL_SLUGS 已包含它们（pet-health 在 A 轮已删，重跑报 already_absent）。
RESIDUAL_SOURCE_SLUGS = (
    "sexual-wellbeing-family-planning",
    "period-products-intimate-care",
    "hair-styling-tools",
    "toothbrushes-flossers",
    "male-grooming",
    "pc-gaming",
)

#: 第二轮 merchant_category 按**目标类目根域**重算（用户 2026-12-02 口径）。
#: key 是目标类目沿 parent 链走到的一级 slug。未收录的根域 → 该商品跳过
#: 列明细（不猜商家品类）。
ROOT_MERCHANT_CATEGORY = {
    "home-living": "HOME",
    "electronics": "ELECTRONICS",
    "beauty-personal-care": "BEAUTY",
    "small-home-appliances": "SMALL_APPLIANCE",
    "computers-accessories": "COMPUTER",
    "games-accessories": "GAMES",
    "pet-supplies": "PET",
    "clothing-accessories": "APPAREL",
    "health-wellness": "HEALTH",
    "outdoor-sports": "OUTDOOR",
    "baby-toddler": "BABY",
}

#: 第三阶段（--full-map）分批事务大小（每批 500 SPU，可断点续跑、幂等）。
FULL_ALIGN_BATCH_SIZE = 500

#: 一级类目 name_zh 统一：仅当当前值 == 旧名才改成新名（别的一律不动并报告）。
ROOT_NAME_RENAMES = (
    # (slug, 旧名, 新名)
    ("beauty-personal-care", "美妆个人护理", "美妆"),
    ("small-home-appliances", "小家电", "家用电器"),
    ("health-wellness", "健康与保健", "健康保健"),
    ("pet-supplies", "宠物用品", "宠物"),
    ("baby-toddler", "婴幼儿用品", "母婴童玩"),
    ("games-accessories", "游戏及配件", "游戏与配件"),
)


@dataclass(frozen=True)
class MoveRule:
    """一条商品移动规则（HANDOFF 0e9/0ec 口径）。

    ``include`` 任一关键词命中（大小写不敏感的子串匹配，与 dev 执行时的
    MySQL ``LIKE`` ci 行为一致）即算命中；``exclude`` 任一排除词命中则不算。
    ``include`` 为空表示「源类目下全部商品」（宠物医疗专用）。
    ``target_slug`` 为空表示目标 = 源类目的父类目（按 parent 外键）。
    """

    key: str
    source_slug: str
    target_slug: str
    merchant_category: str
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    @property
    def to_parent(self) -> bool:
        return self.target_slug == ""


#: 商品移动规则，按优先级排序；一个商品只归第一条命中的规则。
MOVE_RULES = (
    # 电视机（0ec）：家用电器根下含「电视/TV」的整机；排除壁挂支架/电视柜等
    # 配件词。0ec 执行时还人工排除了 7 个非电视（电视音箱/音条/扬声器/清洁
    # 吸尘器），这里把它们归纳成设备词排除，避免产线把同样的误命中搬进电视机。
    MoveRule(
        key="tv-sets",
        source_slug="small-home-appliances",
        target_slug="tvs",
        merchant_category="ELECTRONICS",
        include=("电视", "tv"),
        exclude=("支架", "挂架", "柜", "底座", "架", "音箱", "音条", "扬声器", "吸尘器"),
    ),
    # 笔记本电脑 → 家具（0e9 任务二/补漏）：先「电脑桌」，再「电脑床/床/桌/抽屉」。
    MoveRule(
        key="laptop-desks",
        source_slug="laptops",
        target_slug="furniture",
        merchant_category="HOME",
        include=("电脑桌",),
    ),
    MoveRule(
        key="laptop-beds",
        source_slug="laptops",
        target_slug="furniture",
        merchant_category="HOME",
        include=("电脑床", "床", "桌", "抽屉"),
    ),
    # 显示器 → 电子配件（0e9 任务三）：车载/便携/扩展器。
    MoveRule(
        key="monitor-portable",
        source_slug="monitors",
        target_slug="electronics-accessories",
        merchant_category="ELECTRONICS",
        include=("车", "便携", "扩展器"),
    ),
    # 零件与替换配件 → 键鼠（0e9 任务四）。
    MoveRule(
        key="component-keyboards",
        source_slug="gaming-pc-components",
        target_slug="peripherals",
        merchant_category="COMPUTER",
        include=("键盘",),
    ),
    # 男装 → 时尚鞋靴（0e9 任务五）。
    MoveRule(
        key="mens-shoes",
        source_slug="mens-clothing",
        target_slug="shoes-boots",
        merchant_category="APPAREL",
        include=("鞋", "人字拖", "履"),
    ),
    # 服装配件 → 电子配件（0e9 任务六）。
    MoveRule(
        key="fashion-accessories-auto",
        source_slug="fashion-accessories",
        target_slug="electronics-accessories",
        merchant_category="ELECTRONICS",
        include=("适配器", "汽车", "支架", "大众高尔夫"),
    ),
    # 女装 → 时尚鞋靴（A 组）/ 户外（B 组 ml 水壶）（0e9 任务七）。
    MoveRule(
        key="womens-shoes",
        source_slug="womens-clothing",
        target_slug="shoes-boots",
        merchant_category="APPAREL",
        include=("鞋子", "靴", "拖鞋", "大众高尔夫"),
    ),
    MoveRule(
        key="womens-ml",
        source_slug="womens-clothing",
        target_slug="outdoor-gear",
        merchant_category="OUTDOOR",
        include=("ml",),
    ),
    # 手柄 → 电子配件（0e9 任务九）：误进来的汽车配件。
    MoveRule(
        key="controllers-auto",
        source_slug="controllers",
        target_slug="electronics-accessories",
        merchant_category="ELECTRONICS",
        include=("车", "大众"),
    ),
    # 电脑游戏五级优先链（0e9 任务十）：套装/台式 → 显示器 → 笔记本 →
    # 仅「屏幕」→ 耳机（GAMES）→ 鼠标/键盘。顺序即优先级，勿调整。
    MoveRule(
        key="pc-gaming-desktops",
        source_slug="pc-gaming",
        target_slug="desktop-pcs",
        merchant_category="COMPUTER",
        include=("游戏功能电脑套装", "台式机", "台式电脑", "cyberpowerpc", "stormforce recoil amd ryzen"),
    ),
    MoveRule(
        key="pc-gaming-monitors",
        source_slug="pc-gaming",
        target_slug="monitors",
        merchant_category="COMPUTER",
        include=("显示器", "曲面屏"),
    ),
    MoveRule(
        key="pc-gaming-laptops",
        source_slug="pc-gaming",
        target_slug="laptops",
        merchant_category="COMPUTER",
        include=("笔记本电脑", "笔记本", "msi stealth 18", "acer"),
    ),
    MoveRule(
        key="pc-gaming-screens",
        source_slug="pc-gaming",
        target_slug="monitors",
        merchant_category="COMPUTER",
        include=("屏幕",),
    ),
    MoveRule(
        key="pc-gaming-headsets",
        source_slug="pc-gaming",
        target_slug="gaming-headsets",
        merchant_category="GAMES",
        include=("耳机",),
    ),
    MoveRule(
        key="pc-gaming-peripherals",
        source_slug="pc-gaming",
        target_slug="peripherals",
        merchant_category="COMPUTER",
        include=("鼠标", "键盘"),
    ),
    # 电脑游戏尾批（0e9 任务十一）：NVMe SSD。
    MoveRule(
        key="pc-gaming-storage",
        source_slug="pc-gaming",
        target_slug="gaming-memory-storage",
        merchant_category="COMPUTER",
        include=("samsung", "kingston"),
    ),
    # 宠物医疗 → 父类目（宠物根）（0e9 任务八）。必须先于删除执行——
    # 本列表在移动阶段整体先于删除阶段，天然满足。
    MoveRule(
        key="pet-health-to-parent",
        source_slug="pet-health",
        target_slug="",
        merchant_category="PET",
    ),
)


def normalize_title(title: str | None) -> str:
    """小写化（关键词里的拉丁词按 ci 口径匹配，与 dev 的 MySQL LIKE 一致）。"""

    return (title or "").lower()


def rule_matches(rule: MoveRule, title: str | None) -> bool:
    """判断一条规则是否命中给定 zh-CN 标题（纯函数，测试用）。"""

    if not rule.include:
        return True  # 无关键词 = 全部命中（宠物医疗整类搬父类目）
    lowered = normalize_title(title)
    if not lowered:
        return False  # 无标题不参与关键词匹配（报告为 no-title 残留）
    if any(word.lower() in lowered for word in rule.exclude):
        return False
    return any(word.lower() in lowered for word in rule.include)


def first_matching_rule(
    titles_by_spu: dict[int, str | None], rules: tuple[MoveRule, ...] = MOVE_RULES
) -> dict[int, MoveRule]:
    """每个 SPU 只归第一条命中的规则（按给定规则的顺序）。

    调用方必须按源类目把 ``rules`` 圈定在该类目的规则子集内——
    规则只在自己的源类目里生效，不能跨类目抢商品。
    """

    assigned: dict[int, MoveRule] = {}
    for spu_id, title in titles_by_spu.items():
        for rule in rules:
            if rule_matches(rule, title):
                assigned[spu_id] = rule
                break
    return assigned


def load_residual_map(path: str) -> list[dict]:
    """读 ``--residual-map`` JSON（``residual_dev_mapping_fresh.json`` 格式）。

    只取 ``details`` 里每商品的 public_id + dev 当前 local_category slug；
    其余字段（prod_spu_id、name_zh 等）仅报告用，不参与执行。
    """

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    details = data.get("details") or {}
    items: list[dict] = []
    for source_slug, entries in details.items():
        for entry in entries:
            items.append(
                {
                    "source_slug": source_slug,
                    "public_id": entry.get("public_id"),
                    "target_slug": (entry.get("dev_local_category") or {}).get("slug"),
                }
            )
    return items


def load_full_map(path: str) -> tuple[dict[str, str], dict[str, str]]:
    """读 ``--full-map`` JSON（``full_align_map_fresh.json`` 格式）。

    支持两种格式：
    - 结构化：``{"moves": {public_id: dev_slug}, "dev_category_status": {slug: status}}``
    - 扁平映射：``{public_id: dev_slug}``
    """

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, dict) and "moves" in data:
        moves = {
            str(pid).replace("-", ""): slug
            for pid, slug in (data.get("moves") or {}).items()
        }
        dev_cat_status = dict(data.get("dev_category_status") or {})
        return moves, dev_cat_status
    moves = {str(pid).replace("-", ""): slug for pid, slug in data.items()}
    return moves, {}


def sql_str(value) -> str:
    """把值写成 MySQL 字面量（None→NULL；转义反斜杠/单引号/换行）。"""

    if value is None:
        return "NULL"
    text = str(value)
    text = (
        text.replace("\\", "\\\\")
        .replace("'", "''")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )
    return f"'{text}'"


class Command(BaseCommand):
    help = "类目清理 + 商品移动 + 一级名统一（2026-12-02 口径，幂等，可回滚）"

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--dry-run", action="store_true", help="只打印/保存计划，不写库")
        group.add_argument("--apply", action="store_true", help="真正执行（全程 transaction.atomic）")
        parser.add_argument("--report", default="", help="JSON 报告输出路径（UTF-8）")
        parser.add_argument(
            "--rollback-file",
            default="",
            help="回滚 SQL 输出路径（仅 --apply 且实际发生变更时生成）",
        )
        parser.add_argument(
            "--residual-map",
            default="",
            help="第二轮（方案 D）：按 dev 现归类 JSON 搬空 6 个残留类目后删除（路径）",
        )
        parser.add_argument(
            "--full-map",
            default="",
            help="第三轮（方案一）：全量对齐 SPU 归类 + 同步 dev HIDDEN 类目（不删类目，分批 500 SPU 事务）",
        )

    # ------------------------------------------------------------------ utils

    def _local_category(self, slug: str) -> LocalCategory | None:
        return LocalCategory.objects.filter(slug=slug).first()

    def _titles_for(self, spu_ids: list[int]) -> dict[int, str | None]:
        rows = SpuTranslation.objects.filter(spu_id__in=spu_ids, locale=ZH_LOCALE)
        found = {row.spu_id: row.title for row in rows}
        return {spu_id: found.get(spu_id) for spu_id in spu_ids}

    # ------------------------------------------------------------------ moves

    def plan_moves(self) -> dict:
        """移动阶段计划（读库，不写库）。"""

        sources = {}
        missing_sources = []
        for rule in MOVE_RULES:
            if rule.source_slug not in sources:
                cat = self._local_category(rule.source_slug)
                sources[rule.source_slug] = cat
                if cat is None:
                    missing_sources.append(rule.source_slug)

        targets = {}
        missing_targets = []
        for rule in MOVE_RULES:
            if rule.to_parent:
                continue
            if rule.target_slug not in targets:
                cat = self._local_category(rule.target_slug)
                targets[rule.target_slug] = cat
                if cat is None:
                    missing_targets.append(rule.target_slug)

        # 每个源类目的候选商品 + 标题 + 规则归属
        candidates_by_source: dict[str, list[int]] = {slug: [] for slug in sources}
        titles: dict[int, str | None] = {}
        for slug, cat in sources.items():
            if cat is None:
                continue
            ids = list(
                Spu.objects.filter(local_category_id=cat.pk).values_list("id", flat=True)
            )
            candidates_by_source[slug] = ids
            titles.update(self._titles_for(ids))

        assigned: dict[int, MoveRule] = {}
        for slug, cat in sources.items():
            if cat is None:
                continue
            scoped_rules = tuple(r for r in MOVE_RULES if r.source_slug == slug)
            scoped_titles = {sid: titles[sid] for sid in candidates_by_source[slug]}
            assigned.update(first_matching_rule(scoped_titles, scoped_rules))

        rules_report = []
        moves_by_spu: dict[int, dict] = {}
        for rule in MOVE_RULES:
            source_cat = sources.get(rule.source_slug)
            if source_cat is None:
                rules_report.append(
                    {
                        "rule": rule.key,
                        "source_slug": rule.source_slug,
                        "status": "missing_source",
                        "hit_count": 0,
                        "samples": [],
                    }
                )
                continue
            spu_ids = [
                sid
                for sid in candidates_by_source[rule.source_slug]
                if assigned.get(sid) is rule
            ]
            target_cat = (
                source_cat.parent if rule.to_parent else targets.get(rule.target_slug)
            )
            entry = {
                "rule": rule.key,
                "source_slug": rule.source_slug,
                "source_pk": source_cat.pk,
                "target_slug": rule.target_slug or (
                    source_cat.parent.slug if source_cat.parent_id else ""
                ),
                "target_pk": target_cat.pk if target_cat else None,
                "merchant_category": rule.merchant_category,
                "hit_count": len(spu_ids),
                "samples": [],
            }
            if target_cat is None and spu_ids:
                entry["status"] = "missing_target"
                missing_targets.append(entry.get("target_slug") or "(parent is NULL)")
            for spu_id in spu_ids[:5]:
                entry["samples"].append({"spu_id": spu_id, "title": (titles.get(spu_id) or "")[:120]})
            if target_cat is not None:
                for spu_id in spu_ids:
                    moves_by_spu[spu_id] = {
                        "rule": rule.key,
                        "target_pk": target_cat.pk,
                        "target_slug": target_cat.slug,
                        "merchant_category": rule.merchant_category,
                    }
            rules_report.append(entry)

        # 无 zh-CN 标题的候选商品：不参与关键词规则（宠物医疗规则除外）
        no_title = []
        for slug, cat in sources.items():
            if cat is None:
                continue
            for spu_id in candidates_by_source[slug]:
                if titles.get(spu_id) is None and spu_id not in assigned:
                    # 只有关键词规则可用时缺标题才算漏网
                    has_keyword_rule = any(
                        r.source_slug == slug and r.include for r in MOVE_RULES
                    )
                    if has_keyword_rule:
                        no_title.append({"source_slug": slug, "spu_id": spu_id})

        return {
            "rules": rules_report,
            "moves_by_spu": moves_by_spu,
            "titles": titles,
            "missing_sources": sorted(set(missing_sources)),
            "missing_targets": sorted({t for t in missing_targets if t}),
            "no_title_candidates": no_title,
        }

    # ---------------------------------------------------- residual moves (D)

    def _root_slug(self, cat: LocalCategory) -> str | None:
        """沿 parent 链走到一级（防御环：最多走 10 层）。"""

        seen = set()
        while cat.pk not in seen:
            seen.add(cat.pk)
            if cat.parent_id is None:
                return cat.slug
            cat = cat.parent
        return None

    def plan_residual_moves(self, items: list[dict], claimed: set[int]) -> dict:
        """第二轮（方案 D）计划：按 dev 现归类映射搬 6 个残留类目的商品。

        ``claimed`` 是第一阶段规则已认领的 SPU 主键——映射条目若与规则
        撞车，规则优先，映射条目按 ``claimed_by_rule1`` 跳过（不重复搬）。
        """

        sources = {slug: self._local_category(slug) for slug in RESIDUAL_SOURCE_SLUGS}
        missing_sources = sorted(s for s, c in sources.items() if c is None)

        targets: dict[str, LocalCategory | None] = {}
        for slug in sorted({it["target_slug"] for it in items if it.get("target_slug")}):
            targets[slug] = self._local_category(slug)
        missing_targets = sorted(
            slug for slug, cat in targets.items() if cat is None
        )

        moves_by_spu: dict[int, dict] = {}
        detail: list[dict] = []
        samples_by_source: dict[str, list] = {}
        by_status: dict[str, int] = {}
        by_source: dict[str, int] = {}
        by_target: dict[str, int] = {}
        for item in items:
            source_slug = item["source_slug"]
            public_id = item.get("public_id")
            target_slug = item.get("target_slug")
            entry = {
                "source_slug": source_slug,
                "public_id": public_id,
                "target_slug": target_slug,
            }
            status = "planned"

            source_cat = sources.get(source_slug)
            if source_slug not in RESIDUAL_SOURCE_SLUGS:
                # 映射里出现 6 类目之外的源：不属于本命令范围，不搬
                status = "source_not_in_scope"
            elif source_cat is None:
                status = "source_absent"
            else:
                spu = Spu.objects.filter(public_id=public_id).first()
                if spu is None:
                    status = "spu_not_found"
                elif spu.local_category_id != source_cat.pk:
                    status = "not_in_source"
                elif spu.pk in claimed:
                    status = "claimed_by_rule1"
                elif not target_slug:
                    status = "no_target_in_map"
                elif targets.get(target_slug) is None:
                    status = "unresolved_target"
                else:
                    target_cat = targets[target_slug]
                    root_slug = self._root_slug(target_cat)
                    merchant = ROOT_MERCHANT_CATEGORY.get(root_slug) if root_slug else None
                    if not merchant:
                        status = "unknown_root"
                    else:
                        moves_by_spu[spu.pk] = {
                            "rule": f"residual:{source_slug}",
                            "target_pk": target_cat.pk,
                            "target_slug": target_cat.slug,
                            "merchant_category": merchant,
                        }
                        by_target[target_cat.slug] = by_target.get(target_cat.slug, 0) + 1
                        samples = samples_by_source.setdefault(source_slug, [])
                        if len(samples) < 5:
                            samples.append(
                                {"spu_id": spu.pk, "public_id": str(spu.public_id)}
                            )

            entry["status"] = status
            by_status[status] = by_status.get(status, 0) + 1
            if status == "planned":
                by_source[source_slug] = by_source.get(source_slug, 0) + 1
            detail.append(entry)

        return {
            "moves_by_spu": moves_by_spu,
            "detail": detail,
            "samples_by_source": samples_by_source,
            "by_status": by_status,
            "by_source": by_source,
            "by_target": by_target,
            "missing_sources": missing_sources,
            "missing_targets": missing_targets,
        }

    # ---------------------------------------------------- full align (Phase 3)

    def plan_full_align(
        self, moves_map: dict[str, str], dev_category_status: dict[str, str]
    ) -> dict:
        """第三阶段（方案一）计划：全量对齐 SPU 归类 + 同步 dev=HIDDEN 类目。

        不删任何类目；目标 slug 解析不到 / dev=NULLCAT / 未知根域 → 跳过列明细；
        已在目标类目 → already_aligned（幂等）。
        类目状态仅单向同步 dev=HIDDEN 且 prod=ACTIVE → HIDDEN；反向只报告不改。
        """

        unique_targets = sorted(
            {slug for slug in moves_map.values() if slug and slug != "NULLCAT"}
        )
        targets: dict[str, LocalCategory | None] = {
            slug: self._local_category(slug) for slug in unique_targets
        }
        missing_targets = sorted(slug for slug, cat in targets.items() if cat is None)

        # 预计算每个有效目标类目的根域与 merchant_category
        target_merchant: dict[str, str | None] = {}
        for slug, cat in targets.items():
            if cat is None:
                continue
            root_slug = self._root_slug(cat)
            target_merchant[slug] = ROOT_MERCHANT_CATEGORY.get(root_slug) if root_slug else None

        # 批量加载 SPU（分块 1000，避免逐条查询）
        pids = list(moves_map.keys())
        spu_by_pid: dict[str, Spu] = {}
        for i in range(0, len(pids), 1000):
            chunk = pids[i : i + 1000]
            for spu in Spu.objects.filter(public_id__in=chunk).only(
                "id", "public_id", "local_category_id", "merchant_category"
            ):
                spu_by_pid[str(spu.public_id).replace("-", "")] = spu

        moves_by_spu: dict[int, dict] = {}
        by_status: dict[str, int] = {}
        by_target: dict[str, int] = {}
        skips: list[dict] = []
        samples: list[dict] = []

        for pid, target_slug in moves_map.items():
            if not target_slug or target_slug == "NULLCAT":
                status = "nullcat_target"
                skips.append({"public_id": pid, "target_slug": target_slug, "status": status})
            else:
                spu = spu_by_pid.get(pid)
                if spu is None:
                    status = "spu_not_found"
                    skips.append({"public_id": pid, "target_slug": target_slug, "status": status})
                elif targets.get(target_slug) is None:
                    status = "unresolved_target"
                    skips.append({"public_id": pid, "target_slug": target_slug, "status": status})
                else:
                    target_cat = targets[target_slug]
                    merchant = target_merchant.get(target_slug)
                    if spu.local_category_id == target_cat.pk:
                        status = "already_aligned"
                    elif not merchant:
                        status = "unknown_root"
                        skips.append(
                            {"public_id": pid, "target_slug": target_slug, "status": status}
                        )
                    else:
                        status = "planned"
                        moves_by_spu[spu.pk] = {
                            "public_id": pid,
                            "target_pk": target_cat.pk,
                            "target_slug": target_cat.slug,
                            "merchant_category": merchant,
                        }
                        by_target[target_cat.slug] = by_target.get(target_cat.slug, 0) + 1
                        if len(samples) < 20:
                            samples.append(
                                {
                                    "spu_id": spu.pk,
                                    "public_id": pid,
                                    "target_slug": target_cat.slug,
                                    "merchant_category": merchant,
                                }
                            )
            by_status[status] = by_status.get(status, 0) + 1

        # 类目状态同步：仅 dev=HIDDEN & prod=ACTIVE -> HIDDEN；反向只报告不改
        to_hide: list[dict] = []
        reverse_diff: list[dict] = []
        if dev_category_status:
            prod_cats = {
                c.slug: c
                for c in LocalCategory.objects.filter(slug__in=list(dev_category_status.keys()))
            }
            for slug, dev_status in sorted(dev_category_status.items()):
                cat = prod_cats.get(slug)
                if cat is None:
                    continue
                if dev_status == LocalCategory.Status.HIDDEN and cat.status == LocalCategory.Status.ACTIVE:
                    to_hide.append(
                        {
                            "slug": slug,
                            "pk": cat.pk,
                            "old_status": cat.status,
                            "new_status": LocalCategory.Status.HIDDEN,
                        }
                    )
                elif dev_status == LocalCategory.Status.ACTIVE and cat.status == LocalCategory.Status.HIDDEN:
                    reverse_diff.append(
                        {
                            "slug": slug,
                            "pk": cat.pk,
                            "prod_status": cat.status,
                            "dev_status": dev_status,
                        }
                    )

        return {
            "moves_by_spu": moves_by_spu,
            "by_status": by_status,
            "by_target": by_target,
            "skips": skips,
            "samples": samples,
            "missing_targets": missing_targets,
            "to_hide": to_hide,
            "reverse_status_diff": reverse_diff,
        }

    def apply_full_align(self, full_plan: dict) -> dict:
        """第三阶段写库：分批 transaction.atomic（500 SPU/批）+ HIDDEN 同步。"""

        from catalog.search_services import rebuild_search_document
        from offers.models import Market, Offer

        rollback = {
            "spu_local_category": [],
            "spu_product_category": [],
            "product_category_mapping_clear": [],
            "local_category_rows": [],
            "category_mapping_rows": [],
            "product_category_rows": [],
            "root_renames": [],
            "local_category_status": [],
        }

        all_markets = list(Market.objects.filter(is_active=True).order_by("pk"))
        items = list(full_plan["moves_by_spu"].items())
        total_batches = (len(items) + FULL_ALIGN_BATCH_SIZE - 1) // FULL_ALIGN_BATCH_SIZE

        moved = 0
        docs_rebuilt = 0
        markets_by_market: dict[str, int] = {}

        for batch_idx in range(total_batches):
            batch = items[
                batch_idx * FULL_ALIGN_BATCH_SIZE : (batch_idx + 1) * FULL_ALIGN_BATCH_SIZE
            ]
            with transaction.atomic():
                for spu_id, move in batch:
                    spu = Spu.objects.get(pk=spu_id)
                    old_local_id = spu.local_category_id
                    old_mc = spu.merchant_category
                    if (
                        old_local_id == move["target_pk"]
                        and old_mc == move["merchant_category"]
                    ):
                        continue
                    spu.local_category_id = move["target_pk"]
                    spu.merchant_category = move["merchant_category"]
                    spu.save(
                        update_fields=["local_category", "merchant_category", "updated_at"]
                    )
                    rollback["spu_local_category"].append((spu.pk, old_local_id, old_mc))
                    moved += 1
                    for market in all_markets:
                        has_doc = ProductSearchDocument.objects.filter(
                            spu=spu, market=market
                        ).exists()
                        has_offer = Offer.objects.filter(
                            sku__spu=spu, market=market, status=Offer.Status.ACTIVE
                        ).exists()
                        if has_doc or has_offer:
                            rebuild_search_document(spu, market=market)
                            docs_rebuilt += 1
                            markets_by_market[market.code] = (
                                markets_by_market.get(market.code, 0) + 1
                            )
            self.stdout.write(
                f"[full-align] batch {batch_idx + 1}/{total_batches} done "
                f"(moved={moved}, docs_rebuilt={docs_rebuilt})"
            )

        hidden_count = 0
        if full_plan["to_hide"]:
            with transaction.atomic():
                for entry in full_plan["to_hide"]:
                    cat = LocalCategory.objects.get(pk=entry["pk"])
                    if cat.status == LocalCategory.Status.HIDDEN:
                        continue
                    old_status = cat.status
                    cat.status = LocalCategory.Status.HIDDEN
                    cat.save(update_fields=["status", "updated_at"])
                    rollback["local_category_status"].append((cat.pk, old_status))
                    hidden_count += 1

        return {
            "rollback": rollback,
            "moved": moved,
            "docs_rebuilt": docs_rebuilt,
            "markets_by_market": markets_by_market,
            "hidden_count": hidden_count,
            "batches": total_batches,
            "batch_size": FULL_ALIGN_BATCH_SIZE,
        }

    # -------------------------------------------------------------- deletions

    def local_category_refs(self, cat: LocalCategory) -> dict:
        return {
            "spu": Spu.objects.filter(local_category_id=cat.pk).count(),
            "search_document": ProductSearchDocument.objects.filter(
                local_category_id=cat.pk
            ).count(),
            "children": LocalCategory.objects.filter(parent_id=cat.pk).count(),
            "product_category": ProductCategory.objects.filter(
                local_category_id=cat.pk
            ).count(),
        }

    def plan_deletions(
        self,
        moves_by_spu: dict[int, dict],
        residual_moves_by_spu: dict[int, dict] | None = None,
    ) -> dict:
        """删除阶段计划。dry-run 时用「计划将搬走数」修正当前引用数。"""

        planned_moves_by_slug: dict[str, int] = {}
        rule_to_source = {r.key: r.source_slug for r in MOVE_RULES}
        rule_to_source.update(
            {f"residual:{slug}": slug for slug in RESIDUAL_SOURCE_SLUGS}
        )
        all_moves = dict(moves_by_spu)
        if residual_moves_by_spu:
            all_moves.update(residual_moves_by_spu)
        for spu_id, move in all_moves.items():
            slug = rule_to_source[move["rule"]]
            planned_moves_by_slug[slug] = planned_moves_by_slug.get(slug, 0) + 1

        # 被删类目如被 product_category.local_category 引用（如 pc-gaming ← 5287）：
        # 删除前先把指向清空，这些行不算删除阻塞项。
        pc_mapping_clear_by_slug: dict[str, list] = {}
        pc_mapping_clear = []
        for slug in DELETE_LOCAL_SLUGS:
            cat = self._local_category(slug)
            if cat is None:
                continue
            rows = [
                {
                    "product_category_id": node.pk,
                    "source_id": node.source_id,
                    "name": node.name,
                }
                for node in ProductCategory.objects.filter(local_category_id=cat.pk)
            ]
            if rows:
                pc_mapping_clear_by_slug[slug] = rows
                pc_mapping_clear.extend(rows)

        local_report = []
        for slug in DELETE_LOCAL_SLUGS:
            cat = self._local_category(slug)
            if cat is None:
                local_report.append(
                    {"slug": slug, "found": False, "action": "skip", "reason": "already_absent"}
                )
                continue
            refs = self.local_category_refs(cat)
            will_move = planned_moves_by_slug.get(slug, 0)
            refs_after = dict(refs)
            refs_after["spu"] = max(0, refs["spu"] - will_move)
            # 搜索文档随商品移动逐条重建，文档引用同样会被搬走
            refs_after["search_document"] = max(
                0, refs["search_document"] - will_move
            )
            # 指向该类目的 product_category 行会先被清 NULL，不算残留
            refs_after["product_category"] = max(
                0,
                refs_after["product_category"]
                - len(pc_mapping_clear_by_slug.get(slug, [])),
            )
            blocked = {k: v for k, v in refs_after.items() if v > 0}
            entry = {
                "slug": slug,
                "found": True,
                "pk": cat.pk,
                "parent_slug": cat.parent.slug if cat.parent_id else None,
                "refs_now": refs,
                "planned_moves": will_move,
                "refs_after_moves": refs_after,
                "residual_spu_sample": [],
            }
            if blocked:
                entry["action"] = "skip"
                entry["reason"] = "residual_references"
                entry["blocked_refs"] = blocked
                for spu in Spu.objects.filter(local_category_id=cat.pk).order_by("id")[:20]:
                    entry["residual_spu_sample"].append(
                        {"spu_id": spu.pk, "public_id": str(spu.public_id), "status": spu.status}
                    )
            else:
                entry["action"] = "delete"
                entry["reason"] = "no_references_after_moves"
            local_report.append(entry)

        # 源站商品类目节点
        node_report = []
        from catalog.models import SourceCatalog

        catalog = SourceCatalog.objects.filter(source_system=SOURCE_SYSTEM).first()
        for source_id in DELETE_PRODUCT_CATEGORY_SOURCE_IDS:
            node = None
            if catalog is not None:
                node = ProductCategory.objects.filter(
                    catalog=catalog, source_id=source_id
                ).first()
            if node is None:
                node_report.append(
                    {
                        "source_id": source_id,
                        "found": False,
                        "action": "skip",
                        "reason": "already_absent",
                    }
                )
                continue
            spu_count = Spu.objects.filter(product_category_id=node.pk).count()
            child_count = ProductCategory.objects.filter(parent_id=node.pk).count()
            entry = {
                "source_id": source_id,
                "found": True,
                "pk": node.pk,
                "name": node.name,
                "parent_pk": node.parent_id,
                "spu_refs": spu_count,
                "children": child_count,
            }
            if child_count > 0:
                entry["action"] = "skip"
                entry["reason"] = "has_child_nodes"
            else:
                entry["action"] = "delete"
                entry["reason"] = "spu_reassigned_to_parent_before_delete"
            node_report.append(entry)

        return {
            "local_categories": local_report,
            "product_category_mapping_clear": pc_mapping_clear,
            "product_category_mapping_clear_by_slug": pc_mapping_clear_by_slug,
            "product_categories": node_report,
        }

    def plan_root_renames(self) -> list[dict]:
        report = []
        for slug, old_name, new_name in ROOT_NAME_RENAMES:
            cat = self._local_category(slug)
            if cat is None:
                report.append(
                    {"slug": slug, "found": False, "action": "skip", "reason": "missing"}
                )
                continue
            current = cat.name_zh
            if current == new_name:
                action, reason = "skip", "already_new_name"
            elif current == old_name:
                action, reason = "rename", "old_name_found"
            else:
                action, reason = "skip", f"unexpected_name_zh:{current}"
            entry = {
                "slug": slug,
                "pk": cat.pk,
                "current_name_zh": current,
                "old_name_zh": old_name,
                "new_name_zh": new_name,
                "action": action,
                "reason": reason,
                "name": cat.name,
                "name_en": cat.name_en,
            }
            report.append(entry)
        return report

    # ----------------------------------------------------------------- output

    def build_report(self, plan: dict, mode: str) -> dict:
        moves = plan["moves"]
        deletions = plan["deletions"]
        renames = plan["root_renames"]
        residual = plan.get("residual_moves") or {}
        total_hits = sum(r.get("hit_count", 0) for r in moves["rules"])
        deletable_local = [e for e in deletions["local_categories"] if e.get("action") == "delete"]
        skipped_local = [e for e in deletions["local_categories"] if e.get("action") == "skip"]
        deletable_nodes = [e for e in deletions["product_categories"] if e.get("action") == "delete"]
        report = {
            "command": "apply_category_cleanup_20261202",
            "mode": mode,
            "totals": {
                "rule_hits": total_hits,
                "spu_moves_planned": len(moves["moves_by_spu"]),
                "residual_moves_planned": len(residual.get("moves_by_spu", {})),
                "local_categories_to_delete": len(deletable_local),
                "local_categories_skipped": len(skipped_local),
                "product_categories_to_delete": len(deletable_nodes),
                "product_category_mapping_clear": len(deletions["product_category_mapping_clear"]),
                "root_renames": sum(1 for r in renames if r.get("action") == "rename"),
            },
            "moves": moves["rules"],
            "missing_sources": moves["missing_sources"],
            "missing_targets": moves["missing_targets"],
            "no_title_candidates": moves["no_title_candidates"],
            "deletions": deletions,
            "root_renames": renames,
        }
        if residual:
            skips = [
                e for e in residual.get("detail", []) if e.get("status") != "planned"
            ]
            report["residual_moves"] = {
                "planned_total": len(residual.get("moves_by_spu", {})),
                "by_status": residual.get("by_status", {}),
                "by_source_slug": residual.get("by_source", {}),
                "by_target_slug": residual.get("by_target", {}),
                "samples_by_source": residual.get("samples_by_source", {}),
                "skips": skips,
                "missing_sources": residual.get("missing_sources", []),
                "missing_targets": residual.get("missing_targets", []),
            }
        return report

    def write_report(self, report: dict) -> None:
        if not self._report_path:
            return
        path = Path(self._report_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        self.stdout.write(f"[report] written -> {path}")

    # ------------------------------------------------------------------ apply

    def apply_plan(self, plan: dict) -> dict:
        """写库（调用方已包在 transaction.atomic 里），返回回滚记录。"""

        from catalog.search_services import rebuild_search_document
        from offers.models import Market, Offer

        rollback = {
            "spu_local_category": [],  # moved SPU: (spu_id, old_local, old_mc)
            "spu_product_category": [],  # source-node reassign: (spu_id, old_pc_id)
            "product_category_mapping_clear": [],  # (node_pk, old_local_id)
            "local_category_rows": [],  # deleted LocalCategory dicts
            "category_mapping_rows": [],  # deleted CategoryMapping dicts
            "product_category_rows": [],  # deleted ProductCategory dicts
            "root_renames": [],  # (pk, old_name_zh)
        }

        moves = plan["moves"]
        residual_moves = (plan.get("residual_moves") or {}).get("moves_by_spu", {})
        moved = 0
        docs_rebuilt = 0
        markets_by_market: dict[str, int] = {}
        all_markets = list(Market.objects.filter(is_active=True).order_by("pk"))
        for moves_by_spu in (moves["moves_by_spu"], residual_moves):
            for spu_id, move in moves_by_spu.items():
                spu = Spu.objects.get(pk=spu_id)
                old_local_id = spu.local_category_id
                old_mc = spu.merchant_category
                if old_local_id == move["target_pk"] and old_mc == move["merchant_category"]:
                    continue  # 已在目标（幂等保护）
                spu.local_category_id = move["target_pk"]
                spu.merchant_category = move["merchant_category"]
                spu.save(update_fields=["local_category", "merchant_category", "updated_at"])
                rollback["spu_local_category"].append((spu.pk, old_local_id, old_mc))
                moved += 1
                for market in all_markets:
                    has_doc = ProductSearchDocument.objects.filter(spu=spu, market=market).exists()
                    has_offer = Offer.objects.filter(
                        sku__spu=spu, market=market, status=Offer.Status.ACTIVE
                    ).exists()
                    if has_doc or has_offer:
                        rebuild_search_document(spu, market=market)
                        docs_rebuilt += 1
                        markets_by_market[market.code] = markets_by_market.get(market.code, 0) + 1

        # --- 删除：本地二级 ---
        local_deleted = 0
        mapping_deleted = 0
        for entry in plan["deletions"]["local_categories"]:
            if entry.get("action") != "delete":
                continue
            cat = LocalCategory.objects.get(pk=entry["pk"])
            # pc-gaming：先把引用它的 product_category 行 local_category 置 NULL
            for node in ProductCategory.objects.filter(local_category_id=cat.pk):
                rollback["product_category_mapping_clear"].append(
                    (node.pk, node.local_category_id)
                )
                node.local_category_id = None
                node.save(update_fields=["local_category", "updated_at"])
            # 删除前最后校验：仍有 SPU/文档/子类目/商品类目引用 → 跳过（绝不级联）
            refs = self.local_category_refs(cat)
            if any(refs.values()):
                entry["action"] = "skipped_at_execute"
                entry["blocked_refs"] = refs
                continue
            for mapping in CategoryMapping.objects.filter(local_category_id=cat.pk):
                rollback["category_mapping_rows"].append(
                    {
                        "id": mapping.pk,
                        "local_category_id": mapping.local_category_id,
                        "source_category_id": mapping.source_category_id,
                        "is_primary": mapping.is_primary,
                        "confidence": str(mapping.confidence) if mapping.confidence is not None else None,
                        "created_at": mapping.created_at,
                    }
                )
                mapping_deleted += 1
            rollback["local_category_rows"].append(
                {
                    "id": cat.pk,
                    "public_id": str(cat.public_id),
                    "parent_id": cat.parent_id,
                    "name": cat.name,
                    "name_en": cat.name_en,
                    "name_zh": cat.name_zh,
                    "name_ja": cat.name_ja,
                    "name_ko": cat.name_ko,
                    "name_de": cat.name_de,
                    "name_fr": cat.name_fr,
                    "name_nl": cat.name_nl,
                    "slug": cat.slug,
                    "status": cat.status,
                    "sort_order": cat.sort_order,
                    "depth": cat.depth,
                    "path": cat.path,
                    "created_at": cat.created_at,
                    "updated_at": cat.updated_at,
                }
            )
            cat.delete()
            entry["deleted"] = True
            local_deleted += 1

        # --- 删除：源站商品类目节点 ---
        node_deleted = 0
        for entry in plan["deletions"]["product_categories"]:
            if entry.get("action") != "delete":
                continue
            node = ProductCategory.objects.get(pk=entry["pk"])
            parent_id = node.parent_id
            if parent_id is None:
                entry["action"] = "skipped_at_execute"
                entry["reason"] = "parent_is_null"
                continue
            for spu in Spu.objects.filter(product_category_id=node.pk):
                rollback["spu_product_category"].append((spu.pk, node.pk))
                spu.product_category_id = parent_id
                spu.save(update_fields=["product_category", "updated_at"])
            rollback["product_category_rows"].append(
                {
                    "id": node.pk,
                    "catalog_id": node.catalog_id,
                    "source_id": node.source_id,
                    "parent_id": node.parent_id,
                    "name": node.name,
                    "depth": node.depth,
                    "path": node.path,
                    "local_category_id": node.local_category_id,
                    "created_at": node.created_at,
                    "updated_at": node.updated_at,
                }
            )
            node.delete()
            entry["deleted"] = True
            node_deleted += 1

        # --- 一级名统一 ---
        renamed = 0
        for entry in plan["root_renames"]:
            if entry.get("action") != "rename":
                continue
            cat = LocalCategory.objects.get(pk=entry["pk"])
            rollback["root_renames"].append((cat.pk, cat.name_zh))
            cat.name_zh = entry["new_name_zh"]
            cat.save(update_fields=["name_zh", "updated_at"])
            renamed += 1

        return {
            "rollback": rollback,
            "moved": moved,
            "docs_rebuilt": docs_rebuilt,
            "markets_by_market": markets_by_market,
            "local_deleted": local_deleted,
            "mapping_deleted": mapping_deleted,
            "node_deleted": node_deleted,
            "mapping_clear_count": len(rollback["product_category_mapping_clear"]),
            "spu_pc_reassigned": len(rollback["spu_product_category"]),
            "renamed": renamed,
        }

    def render_rollback_sql(self, rb: dict) -> str:
        lines = [
            "-- apply_category_cleanup_20261202 回滚 SQL（从删除/移动前数据生成）",
            "-- 谨慎执行：先核对行数。SET FOREIGN_KEY_CHECKS 仅在重灌被删行时需要。",
            "SET NAMES utf8mb4;",
            "",
            "# 1) 被移动 SPU 的旧 local_category / merchant_category",
        ]
        for spu_id, old_local, old_mc in rb["spu_local_category"]:
            old_local_sql = "NULL" if old_local is None else str(old_local)
            lines.append(
                f"UPDATE spu SET local_category_id={old_local_sql}, "
                f"merchant_category={sql_str(old_mc)} WHERE id={spu_id};"
            )
        lines.append("")
        lines.append("# 2) 源节点删除前被重挂的 SPU.product_category")
        for spu_id, old_pc in rb["spu_product_category"]:
            lines.append(f"UPDATE spu SET product_category_id={old_pc} WHERE id={spu_id};")
        lines.append("")
        lines.append("# 3) 被清空的 product_category.local_category（pc-gaming 引用）")
        for node_pk, old_local in rb["product_category_mapping_clear"]:
            lines.append(
                f"UPDATE product_category SET local_category_id={old_local} WHERE id={node_pk};"
            )
        lines.append("")
        lines.append("# 4) 被删除的 category_mapping 行")
        for row in rb["category_mapping_rows"]:
            lines.append(
                f"INSERT INTO category_mapping (id, local_category_id, source_category_id, "
                f"is_primary, confidence, created_at) VALUES ({row['id']}, {row['local_category_id']}, "
                f"{row['source_category_id']}, {1 if row['is_primary'] else 0}, "
                f"{sql_str(row['confidence'])}, {sql_str(row['created_at'])});"
            )
        lines.append("")
        lines.append("# 5) 被删除的 local_category 行")
        for row in rb["local_category_rows"]:
            cols = (
                "id, public_id, parent_id, name, name_en, name_zh, name_ja, name_ko, "
                "name_de, name_fr, name_nl, slug, status, sort_order, depth, path, "
                "created_at, updated_at"
            )
            vals = ", ".join(
                [
                    str(row["id"]),
                    sql_str(row["public_id"]),
                    str(row["parent_id"]),
                    sql_str(row["name"]),
                    sql_str(row["name_en"]),
                    sql_str(row["name_zh"]),
                    sql_str(row["name_ja"]),
                    sql_str(row["name_ko"]),
                    sql_str(row["name_de"]),
                    sql_str(row["name_fr"]),
                    sql_str(row["name_nl"]),
                    sql_str(row["slug"]),
                    sql_str(row["status"]),
                    str(row["sort_order"]),
                    str(row["depth"]),
                    sql_str(row["path"]),
                    sql_str(row["created_at"]),
                    sql_str(row["updated_at"]),
                ]
            )
            lines.append(f"INSERT INTO local_category ({cols}) VALUES ({vals});")
        lines.append("")
        lines.append("# 6) 被删除的 product_category 行")
        for row in rb["product_category_rows"]:
            cols = (
                "id, catalog_id, source_id, parent_id, name, depth, path, "
                "local_category_id, created_at, updated_at"
            )
            vals = ", ".join(
                [
                    str(row["id"]),
                    str(row["catalog_id"]),
                    sql_str(row["source_id"]),
                    str(row["parent_id"]),
                    sql_str(row["name"]),
                    str(row["depth"]),
                    sql_str(row["path"]),
                    str(row["local_category_id"]),
                    sql_str(row["created_at"]),
                    sql_str(row["updated_at"]),
                ]
            )
            lines.append(f"INSERT INTO product_category ({cols}) VALUES ({vals});")
        lines.append("")
        lines.append("# 7) 一级类目 name_zh 还原")
        for pk, old_name in rb["root_renames"]:
            lines.append(f"UPDATE local_category SET name_zh={sql_str(old_name)} WHERE id={pk};")
        lines.append("")
        if rb.get("local_category_status"):
            lines.append("# 8) local_category.status 还原（第三阶段 HIDDEN 同步）")
            for pk, old_status in rb["local_category_status"]:
                lines.append(
                    f"UPDATE local_category SET status={sql_str(old_status)} WHERE id={pk};"
                )
            lines.append("")
        return "\n".join(lines)

    # ------------------------------------------------------------------ entry

    def _handle_full_align(self, full_map_path: str, dry_run: bool, rollback_file: str) -> None:
        """第三阶段（方案一）：全量对齐 SPU 归类 + 同步 dev HIDDEN（不删类目）。"""

        self.stdout.write("== category cleanup 2026-12-02 (phase 3: full-align) ==")
        moves_map, dev_cat_status = load_full_map(full_map_path)
        self.stdout.write(
            f"[full-map] {full_map_path} (moves={len(moves_map)}, "
            f"dev_cat_status={len(dev_cat_status)})"
        )
        full_plan = self.plan_full_align(moves_map, dev_cat_status)
        report = {
            "command": "apply_category_cleanup_20261202",
            "phase": "full_align",
            "mode": "dry-run" if dry_run else "apply",
            "totals": {
                "input_moves": len(moves_map),
                "spu_moves_planned": len(full_plan["moves_by_spu"]),
                "skipped": len(full_plan["skips"]),
                "already_aligned": full_plan["by_status"].get("already_aligned", 0),
                "categories_to_hide": len(full_plan["to_hide"]),
                "reverse_status_diff": len(full_plan["reverse_status_diff"]),
            },
            "by_status": full_plan["by_status"],
            "by_target_slug": full_plan["by_target"],
            "missing_targets": full_plan["missing_targets"],
            "skips": full_plan["skips"],
            "samples": full_plan["samples"],
            "to_hide": full_plan["to_hide"],
            "reverse_status_diff": full_plan["reverse_status_diff"],
        }

        self.stdout.write(f"[mode] {'dry-run' if dry_run else 'apply'}")
        self.stdout.write(f"[full-align] by_status={full_plan['by_status']}")
        self.stdout.write(f"[full-align] missing_targets={full_plan['missing_targets']}")
        self.stdout.write(
            f"[full-align] to_hide={len(full_plan['to_hide'])} "
            f"reverse_status_diff={len(full_plan['reverse_status_diff'])}"
        )
        for entry in full_plan["to_hide"]:
            self.stdout.write(f"  hide-category {entry['slug']} (pk={entry['pk']})")
        self.stdout.write(f"[totals] {report['totals']}")

        if dry_run:
            self.write_report(report)
            self.stdout.write("[done] dry-run only, nothing written")
            return

        result = self.apply_full_align(full_plan)
        report["result"] = {k: v for k, v in result.items() if k != "rollback"}
        self.stdout.write(f"[apply] {report['result']}")

        rb = result["rollback"]
        has_changes = bool(rb["spu_local_category"] or rb["local_category_status"])
        if rollback_file and has_changes:
            path = Path(rollback_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.render_rollback_sql(rb), encoding="utf-8")
            self.stdout.write(f"[rollback-sql] written -> {path} ({path.stat().st_size} bytes)")
        elif rollback_file:
            self.stdout.write("[rollback-sql] no changes, nothing to write (idempotent run)")
        self.write_report(report)
        self.stdout.write("[done] applied")

    def handle(self, *args, **options):
        self._report_path = options["report"]
        dry_run = bool(options["dry_run"])
        residual_map_path = options["residual_map"]
        full_map_path = options["full_map"]

        if full_map_path:
            self._handle_full_align(full_map_path, dry_run, options["rollback_file"])
            return

        self.stdout.write("== category cleanup 2026-12-02 ==")
        plan_moves = self.plan_moves()
        residual_plan: dict = {}
        if residual_map_path:
            items = load_residual_map(residual_map_path)
            claimed = set(plan_moves["moves_by_spu"])
            residual_plan = self.plan_residual_moves(items, claimed)
            self.stdout.write(f"[residual-map] {residual_map_path} ({len(items)} items)")
        plan_deletions = self.plan_deletions(
            plan_moves["moves_by_spu"], residual_plan.get("moves_by_spu")
        )
        root_renames = self.plan_root_renames()
        plan = {
            "moves": plan_moves,
            "deletions": plan_deletions,
            "root_renames": root_renames,
            "residual_moves": residual_plan,
        }
        report = self.build_report(plan, "dry-run" if dry_run else "apply")

        # 控制台摘要（本地控制台是 GBK，细节以 JSON 报告为准）
        self.stdout.write(f"[mode] {'dry-run' if dry_run else 'apply'}")
        self.stdout.write(f"[rules] hit total = {report['totals']['rule_hits']}")
        for r in plan_moves["rules"]:
            self.stdout.write(
                f"  {r['rule']:<28} source={r.get('source_slug', '-'):<32} "
                f"hits={r.get('hit_count', 0)}"
            )
        if residual_plan:
            self.stdout.write(
                f"[residual] planned={report['totals']['residual_moves_planned']} "
                f"by_status={residual_plan['by_status']}"
            )
            for slug, n in sorted(residual_plan["by_source"].items()):
                self.stdout.write(f"  residual-move source={slug:<40} planned={n}")
            for slug, n in sorted(residual_plan["by_target"].items()):
                self.stdout.write(f"  residual-target {slug:<40} planned={n}")
            for slug, samples in residual_plan["samples_by_source"].items():
                ids = ",".join(str(s["spu_id"]) for s in samples)
                self.stdout.write(f"  residual-sample {slug:<40} spu_ids={ids}")
            for skip in [
                e for e in residual_plan["detail"] if e["status"] != "planned"
            ][:20]:
                self.stdout.write(
                    f"  residual-skip status={skip['status']:<20} "
                    f"source={skip['source_slug']:<40} public_id={skip['public_id']}"
                )
            skip_total = sum(
                n for s, n in residual_plan["by_status"].items() if s != "planned"
            )
            if skip_total:
                self.stdout.write(f"  residual-skip total={skip_total} (details in report JSON)")
        for entry in plan_deletions["local_categories"]:
            self.stdout.write(
                f"  delete-local {entry['slug']:<40} action={entry['action']} "
                f"reason={entry.get('reason', '')}"
            )
        for entry in plan_deletions["product_categories"]:
            self.stdout.write(
                f"  delete-node {entry['source_id']:<8} action={entry['action']} "
                f"reason={entry.get('reason', '')}"
            )
        for entry in root_renames:
            self.stdout.write(f"  rename {entry['slug']:<24} action={entry['action']}")
        if plan_moves["missing_sources"]:
            self.stdout.write(f"[missing-sources] {plan_moves['missing_sources']}")
        if plan_moves["missing_targets"]:
            self.stdout.write(f"[missing-targets] {plan_moves['missing_targets']}")
        if plan_moves["no_title_candidates"]:
            self.stdout.write(f"[no-title-candidates] {len(plan_moves['no_title_candidates'])}")
        self.stdout.write(f"[totals] {report['totals']}")

        if dry_run:
            self.write_report(report)
            self.stdout.write("[done] dry-run only, nothing written")
            return

        with transaction.atomic():
            result = self.apply_plan(plan)
        report["result"] = {
            k: v for k, v in result.items() if k != "rollback"
        }
        self.stdout.write(f"[apply] {report['result']}")

        rollback_file = options["rollback_file"]
        rb = result["rollback"]
        has_changes = (
            rb["spu_local_category"]
            or rb["spu_product_category"]
            or rb["product_category_mapping_clear"]
            or rb["local_category_rows"]
            or rb["category_mapping_rows"]
            or rb["product_category_rows"]
            or rb["root_renames"]
        )
        if rollback_file and has_changes:
            path = Path(rollback_file)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(self.render_rollback_sql(rb), encoding="utf-8")
            self.stdout.write(f"[rollback-sql] written -> {path} ({path.stat().st_size} bytes)")
        elif rollback_file:
            self.stdout.write("[rollback-sql] no changes, nothing to write (idempotent run)")
        self.write_report(report)
        self.stdout.write("[done] applied")
