"""多规格商品逐 SKU 规格价对齐清单（2026-12-04，**只读 DRY_RUN**）。

背景：``Sku.variant_price`` 未回填（全库仅 5 行），按 AGENTS.md「定价铁律」报价价
回退 ``Spu.retail_price``；自营报价又多是旧补价留下的零售价，于是同一 SPU 的多个
规格在 PDP 上全部显示同一个价（用户实测 SPU ``4cc62c2c-...``：75 吋 1299、
85 吋商家 12 报 1699，但自营仍是 1299 → 两个规格都显示 1299）。

本脚本只出**待对齐清单**，供用户逐条核验后再决定是否写库：

目标集合 = 每个 ACTIVE 多规格 SPU（ACTIVE SKU ≥ 2）的每个 ACTIVE SKU。

``target_price`` 取值优先级（严格按序，用户 2026-12-04 修订）：

1. 该 SKU 任意 Offer 在 ``PriceSnapshot`` 里**最早一条** ``current_price``
   （源站变体页真实价）——**优先于一切商家/自营现价**，因为 11-30 自营补价与
   12-01 ``reprice_offers_per_spec`` 会把现价拉平成零售价，现价不可信；
2. 无快照 → **非自营**（``merchant_id != 1``）ACTIVE Offer 的价格：
   - 全部一致 → 取该价；
   - 存在多个不同价 → 标记「**待确认**」，本次不写（不再自行取最低/最高）；
3. 仍无 → 该 SKU 当前**自营** ACTIVE Offer 的 ``current_price``；
4. 仍无 → ``Spu.retail_price``；
5. 都没有 → 标记「无法定价」，跳过。

动作（本脚本只**计算**，不执行）：

* ``Sku.variant_price``：现值空 / 与 target 不同 → 记为「写 variant_price」；
* 自营 ACTIVE Offer：``current_price`` / ``list_price`` ≠ target → 记为「自营改价」
  （自营成本恒为 NULL，见 2026-12-04 成本铁律）；
* 非自营 ACTIVE Offer：**价格不动**，成本按新价重算
  ``ceil(target × (1 − 商家折扣率))``（复用
  ``merchant_ops.services.compute_listing_cost_for_base``，``is_activity`` 取 SPU
  标记；未设折扣 = 成本等于价），与现值不同才记「成本重算」；
* 搜索文档聚合价（``ProductSearchDocument.min_price/max_price`` = SPU 全部 ACTIVE
  Offer 的 min/max）会因自营改价变化的 SPU，单独标记（应用时需刷新搜索文档）。

「待确认」SKU（无快照且非自营多价不一致）**整条不写**：不写 ``variant_price``、
不改自营报价、不重算成本，留待用户逐条拍板。target 与零售价 >5 倍的 SKU **不跳过**，
仅在 ``notes`` 标「倍率异常」并单独统计，供用户勾选。

安全：默认 DRY_RUN，只 SELECT，不写任何表。``--apply`` 本任务**未实现**，传入即
``SystemExit``，等用户确认清单后再补。

用法（backend/ 目录下）：

    ../.venv/Scripts/python.exe -I var/variant_price_align_20261204/build_plan.py

产物（本目录）：

- ``plan_sku_level.csv``    一行一个 SKU
- ``plan_spu_summary.csv``  一行一个 SPU
- ``plan_stats.json``       统计（README / 回报数字来源）
- ``samples.md``            20 条中英对照人读抽样
- ``README.md``             口径 / 取数 / 已知局限
"""

import argparse
import collections
import csv
import io
import json
import os
import sys
from datetime import datetime
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import connection  # noqa: E402
from django.db.models import Count, Q  # noqa: E402

from catalog.models import Sku, Spu, SpuTranslation  # noqa: E402
from merchant_ops.services import compute_listing_cost_for_base  # noqa: E402
from merchants.models import Merchant  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer, PriceSnapshot  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
SKU_CSV = os.path.join(HERE, "plan_sku_level.csv")
SPU_CSV = os.path.join(HERE, "plan_spu_summary.csv")
STATS_JSON = os.path.join(HERE, "plan_stats.json")
SAMPLES_MD = os.path.join(HERE, "samples.md")

CENT = Decimal("0.01")
RATIO_LIMIT = Decimal("5")
SAMPLE_SPU_PUBLIC_ID = "4cc62c2c-fc64-4168-aac2-e745fd0840df"
# 产线实测：同规格非自营两条报价相差 10 倍（44.16 vs 443.96/519.96），无快照 → 待确认
SPREAD_SAMPLE_SPU_PUBLIC_ID = "fad46a55-f1aa-4c27-8d96-ff9b227359f3"

SOURCE_LABELS = {
    "snapshot": "快照",
    "merchant": "商家报价",
    "pending": "待确认",
    "self": "自营",
    "retail": "零售",
    "none": "无法定价",
}


def money(value):
    if value is None:
        return None
    return Decimal(value).quantize(CENT)


def fmt(value):
    value = money(value)
    return "" if value is None else f"{value:.2f}"


def money_eq(a, b):
    if a is None or b is None:
        return a is None and b is None
    return money(a) == money(b)


def spec_text(spec):
    parts = []
    for name, value in (spec or {}).items():
        if value is None or value == "":
            continue
        parts.append(f"{name}: {value}")
    return "; ".join(parts)


def ratio_over(a, b):
    """max/min 倍数；任一为空或 ≤0 返回 None。"""
    if a is None or b is None:
        return None
    a, b = Decimal(a), Decimal(b)
    if a <= 0 or b <= 0:
        return None
    return max(a, b) / min(a, b)


def db_banner():
    conf = settings.DATABASES["default"]
    with connection.cursor() as cur:
        cur.execute("SELECT DATABASE()")
        current = (cur.fetchone() or [None])[0]
    return (
        f"DB engine={conf['ENGINE']} name={conf['NAME']} host={conf.get('HOST') or '-'} "
        f"port={conf.get('PORT') or '-'} SELECT DATABASE()={current}"
    )


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="多规格商品逐 SKU 规格价对齐清单（只读 DRY_RUN）")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="写库（本任务未实现，传入会直接退出）",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.apply:
        raise SystemExit("apply not implemented yet")

    print(db_banner())

    # ---------- 1. 目标集合：ACTIVE 多规格 SPU 的全部 ACTIVE SKU ----------
    spu_ids = list(
        Spu.objects.filter(status=Spu.Status.ACTIVE)
        .annotate(n=Count("skus", filter=Q(skus__status=Sku.Status.ACTIVE)))
        .filter(n__gte=2)
        .values_list("id", flat=True)
    )
    spus = {
        row["id"]: row
        for row in Spu.objects.filter(id__in=spu_ids).values(
            "id", "public_id", "retail_price", "is_activity", "status"
        )
    }
    skus = list(
        Sku.objects.filter(spu_id__in=spu_ids, status=Sku.Status.ACTIVE).values(
            "id", "public_id", "spu_id", "specification", "variant_price"
        )
    )
    sku_spu = {row["id"]: row["spu_id"] for row in skus}
    sku_ids = list(sku_spu)

    # ---------- 2. 报价（全部市场都在 GBP/GB，仍按 market=GB 与展示口径对齐） ----------
    all_offers = collections.defaultdict(list)
    offer_ids = []
    for row in Offer.objects.filter(sku_id__in=sku_ids).values(
        "id",
        "sku_id",
        "merchant_id",
        "status",
        "current_price",
        "list_price",
        "cost_price",
        "market__code",
    ):
        all_offers[row["sku_id"]].append(row)
        offer_ids.append(row["id"])

    # ---------- 3. 每个 SKU 最早一条快照（任意 Offer、任意状态） ----------
    earliest_snapshot = {}
    if offer_ids:
        for sku_id, price, observed_at in (
            PriceSnapshot.objects.filter(offer_id__in=offer_ids)
            .order_by("observed_at", "pk")
            .values_list("offer__sku_id", "current_price", "observed_at")
        ):
            earliest_snapshot.setdefault(sku_id, (price, observed_at))

    # ---------- 4. 商家（折扣率）与标题 ----------
    merchant_ids = {row["merchant_id"] for offers in all_offers.values() for row in offers}
    merchants = {m.id: m for m in Merchant.objects.filter(id__in=merchant_ids)}
    titles = collections.defaultdict(dict)
    for spu_id, locale, title in SpuTranslation.objects.filter(
        spu_id__in=spu_ids, locale__in=["zh-CN", "en-GB"]
    ).values_list("spu_id", "locale", "title"):
        titles[spu_id][locale] = title

    # ---------- 5. 逐 SKU 计算 target 与动作 ----------
    sku_rows = []
    spu_summary_rows = []
    stats = collections.Counter()
    source_dist = collections.Counter()
    search_change_spus = set()
    affected_spus = set()

    # 先按 SPU 分组，便于算搜索文档 min/max
    skus_by_spu = collections.defaultdict(list)
    for row in skus:
        skus_by_spu[row["spu_id"]].append(row)

    for spu_id in sorted(spu_ids, key=lambda pk: str(spus[pk]["public_id"])):
        spu = spus[spu_id]
        retail = spu["retail_price"]
        spu_sku_rows = sorted(
            skus_by_spu.get(spu_id, []),
            key=lambda r: (spec_text(r["specification"]), str(r["public_id"])),
        )
        sku_targets = {}
        spu_offer_prices_before = []
        spu_offer_prices_after = []
        spu_self_reprice = 0
        spu_cost_change = 0
        spu_variant_write = 0
        spu_unpriced = 0
        spu_pending = 0
        spu_max_ratio = None

        for sku in spu_sku_rows:
            sid = sku["id"]
            offers = all_offers.get(sid) or []
            active = [o for o in offers if o["status"] == Offer.Status.ACTIVE]
            non_self = [
                o for o in active if o["merchant_id"] != SELF_OPERATED_MERCHANT_ID
            ]
            self_active = [
                o for o in active if o["merchant_id"] == SELF_OPERATED_MERCHANT_ID
            ]
            non_self_prices = sorted({money(o["current_price"]) for o in non_self})
            snap = earliest_snapshot.get(sid)
            snap_price = snap[0] if snap else None
            self_min = min((o["current_price"] for o in self_active), default=None)

            notes = []
            if len(non_self) > 1:
                stats["multi_merchant_offer_skus"] += 1
            if len(non_self_prices) > 1:
                stats["multi_price_non_self_skus"] += 1

            # 现价对照串（只用于 notes，便于人工复核快照/拉平价）
            cur_bits = []
            if non_self_prices:
                if len(non_self_prices) == 1:
                    cur_bits.append(f"非自营 {fmt(non_self_prices[0])}")
                else:
                    cur_bits.append(
                        f"非自营 {fmt(non_self_prices[0])}~{fmt(non_self_prices[-1])}"
                        f"（{len(non_self)}条）"
                    )
            if self_min is not None:
                cur_bits.append(f"自营 {fmt(self_min)}")

            if snap_price is not None:
                target, source = snap_price, "snapshot"
                stats["sku_source_snapshot"] += 1
                when = ""
                if snap[1]:
                    when = snap[1].astimezone().strftime("%Y-%m-%d %H:%M %z")
                    notes.append(f"来源：快照 {when}（源站变体页历史价，非今日实时价）")
                else:
                    notes.append("来源：快照（历史价，非今日实时价）")
                # 快照价与当前所有 ACTIVE 报价都不同 → 说明现价是后来被改写的
                same_as_current = bool(active) and all(
                    money_eq(o["current_price"], snap_price) for o in active
                )
                if cur_bits and not same_as_current:
                    stats["sku_snapshot_differs_from_current"] += 1
                    notes.append("快照≠现价（" + "；".join(cur_bits) + "），按快照取价")
            elif len(non_self_prices) > 1:
                target, source = None, "pending"
                stats["sku_pending_multi_price"] += 1
                spread = ratio_over(non_self_prices[-1], non_self_prices[0])
                reason = (
                    f"待确认：无快照，{len(non_self)} 个商家报价不一致"
                    f"（{fmt(non_self_prices[0])}~{fmt(non_self_prices[-1])}"
                )
                if spread is not None:
                    reason += f"，相差 {spread:.2f} 倍"
                    if spread > RATIO_LIMIT:
                        stats["sku_merchant_spread_over5"] += 1
                reason += "），本次不写"
                notes.append(reason)
            elif non_self_prices:
                target, source = non_self_prices[0], "merchant"
                stats["sku_source_merchant"] += 1
                if len(non_self) > 1:
                    notes.append(f"来源：商家报价（{len(non_self)} 条一致）")
                else:
                    notes.append("来源：商家报价")
            elif self_min is not None:
                target, source = self_min, "self"
                stats["sku_source_self_only"] += 1
                notes.append("来源：自营报价（无快照/无商家报价）")
            elif retail is not None:
                target, source = retail, "retail"
                stats["sku_source_retail_fallback"] += 1
                notes.append("来源：零售兜底（无任何报价/快照）")
            else:
                target, source = None, "none"

            if not offers:
                stats["sku_no_offer_at_all"] += 1
                notes.append("该 SKU 没有任何 Offer")
            elif not active:
                stats["sku_no_active_offer"] += 1
                notes.append("该 SKU 没有 ACTIVE Offer（下架/草稿）")

            # 异常：0 价 / >5 倍
            if target is not None and money(target) <= 0:
                stats["sku_target_zero_or_negative"] += 1
                notes.append(f"目标价异常（{fmt(target)}），需人工确认")
            ratio = ratio_over(target, retail)
            if ratio is not None:
                if spu_max_ratio is None or ratio > spu_max_ratio:
                    spu_max_ratio = ratio
                if ratio > RATIO_LIMIT:
                    stats["sku_ratio_over5"] += 1
                    notes.append(
                        f"倍率异常：目标价与零售价相差 {ratio:.2f} 倍（不跳过，供勾选）"
                    )

            # variant_price 动作
            vp = sku["variant_price"]
            variant_action = False
            if target is None:
                pass
            elif vp is None:
                variant_action = True
            elif money(vp) != money(target):
                variant_action = True
                stats["sku_variant_overwrite_existing"] += 1
                notes.append(f"variant_price 已有值 {fmt(vp)}，将被覆盖")
            if variant_action:
                stats["sku_variant_price_writes"] += 1
                spu_variant_write += 1

            # 自营报价改价（current_price 必须等于 target；list_price 原非空时同步，
            # 原本为空不新建划线价——见 README「已知局限」）
            self_changes = []
            if target is not None:
                for o in self_active:
                    if not money_eq(o["current_price"], target) or (
                        o["list_price"] is not None
                        and not money_eq(o["list_price"], target)
                    ):
                        self_changes.append(o)
            self_change_ids = {o["id"] for o in self_changes}
            if self_changes:
                stats["self_offer_reprices"] += len(self_changes)
                stats["sku_with_self_reprice"] += 1
                spu_self_reprice += len(self_changes)

            # 非自营成本重算（价格不动）
            cost_changes = []
            for o in non_self:
                if target is None:
                    continue
                merchant = merchants.get(o["merchant_id"])
                new_cost = (
                    compute_listing_cost_for_base(
                        merchant, target, is_activity=bool(spu["is_activity"])
                    )
                    if merchant is not None
                    else o["cost_price"]
                )
                if not money_eq(o["cost_price"], new_cost):
                    cost_changes.append((o, new_cost))
            if cost_changes:
                stats["merchant_cost_changes"] += len(cost_changes)
                stats["sku_with_cost_change"] += 1
                spu_cost_change += len(cost_changes)

            if source == "pending":
                spu_pending += 1
                action = "待确认"
            elif target is None:
                stats["sku_unpriced"] += 1
                spu_unpriced += 1
                action = "无法定价"
            else:
                acts = []
                if variant_action:
                    acts.append("写variant_price")
                if self_changes:
                    acts.append(f"自营改价×{len(self_changes)}")
                if cost_changes:
                    acts.append(f"商家成本重算×{len(cost_changes)}")
                action = "+".join(acts) if acts else "无动作"
            if action not in ("无动作", "无法定价", "待确认"):
                affected_spus.add(spu_id)
            source_dist[SOURCE_LABELS[source]] += 1

            # 搜索文档聚合：改前 / 改后（自营 ACTIVE Offer 用 target 替换）
            for o in active:
                spu_offer_prices_before.append(o["current_price"])
                if o["id"] in self_change_ids:
                    spu_offer_prices_after.append(target)
                else:
                    spu_offer_prices_after.append(o["current_price"])
            sku_targets[sid] = target

            # 列文本
            if self_active:
                before = "/".join(fmt(o["current_price"]) for o in self_active)
                after = "/".join(fmt(target) for _ in self_active) if target is not None else ""
                self_text = f"{before}→{after}" if self_changes else before
                if len(self_active) > 1:
                    self_text = f"[{len(self_active)}条] " + self_text
            else:
                self_text = "无"
            if non_self:
                prices = sorted(o["current_price"] for o in non_self)
                if len(prices) == 1:
                    non_self_text = fmt(prices[0])
                else:
                    non_self_text = f"{fmt(prices[0])}~{fmt(prices[-1])}（{len(prices)}条）"
            else:
                non_self_text = "无"
            if cost_changes:
                parts = []
                for o, new_cost in cost_changes:
                    parts.append(
                        f"m{o['merchant_id']}:{fmt(o['cost_price']) or 'NULL'}→{fmt(new_cost)}"
                    )
                cost_text = "；".join(parts)
            elif source == "pending":
                cost_text = "待确认，本次不改"
            else:
                cost_text = "无变化" if non_self else "无"

            sku_rows.append(
                {
                    "spu_public_id": str(spu["public_id"]),
                    "spu_title": titles.get(spu_id, {}).get("zh-CN")
                    or titles.get(spu_id, {}).get("en-GB")
                    or "",
                    "retail_price": fmt(retail),
                    "sku_public_id": str(sku["public_id"]),
                    "spec_values": spec_text(sku["specification"]),
                    "variant_price_before": fmt(vp),
                    "target_price": fmt(target),
                    "price_source": SOURCE_LABELS[source],
                    "self_price_before_after": self_text,
                    "non_self_price": non_self_text,
                    "cost_before_after": cost_text,
                    "action": action,
                    "notes": "；".join(notes),
                }
            )

        # 搜索文档聚合价变化（仅自查营改价可能引起）
        search_change = None
        if spu_offer_prices_before and spu_self_reprice:
            before_min, before_max = min(spu_offer_prices_before), max(spu_offer_prices_before)
            after_min, after_max = min(spu_offer_prices_after), max(spu_offer_prices_after)
            if not money_eq(before_min, after_min) or not money_eq(before_max, after_max):
                search_change = (before_min, after_min, before_max, after_max)
                search_change_spus.add(spu_id)
        spu_targets = [v for v in sku_targets.values() if v is not None]
        has_action = bool(spu_variant_write or spu_self_reprice or spu_cost_change)
        if has_action:
            spu_action = "有动作+待确认" if spu_pending else "有动作"
        elif spu_pending:
            spu_action = "待确认"
        elif spu_unpriced:
            spu_action = "无法定价"
        else:
            spu_action = "无动作"
        spu_rows_out = {
            "spu_public_id": str(spu["public_id"]),
            "title": titles.get(spu_id, {}).get("zh-CN")
            or titles.get(spu_id, {}).get("en-GB")
            or "",
            "retail_price": fmt(retail),
            "sku_count": len(spu_sku_rows),
            "target_min": fmt(min(spu_targets)) if spu_targets else "",
            "target_max": fmt(max(spu_targets)) if spu_targets else "",
            "variant_price_writes": spu_variant_write,
            "self_offer_reprices": spu_self_reprice,
            "merchant_cost_changes": spu_cost_change,
            "pending_skus": spu_pending,
            "unpriced_skus": spu_unpriced,
            "max_ratio_vs_retail": f"{spu_max_ratio:.2f}" if spu_max_ratio else "",
            "search_price_change": (
                f"min {fmt(search_change[0])}→{fmt(search_change[1])}; "
                f"max {fmt(search_change[2])}→{fmt(search_change[3])}"
                if search_change
                else ""
            ),
            "action": spu_action,
            "_spu_id": spu_id,
        }
        spu_summary_rows.append(spu_rows_out)

    # ---------- 6. 落盘 CSV ----------
    sku_fields = [
        "spu_public_id",
        "spu_title",
        "retail_price",
        "sku_public_id",
        "spec_values",
        "variant_price_before",
        "target_price",
        "price_source",
        "self_price_before_after",
        "non_self_price",
        "cost_before_after",
        "action",
        "notes",
    ]
    with io.open(SKU_CSV, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=sku_fields)
        writer.writeheader()
        writer.writerows(sku_rows)

    spu_fields = [
        "spu_public_id",
        "title",
        "retail_price",
        "sku_count",
        "target_min",
        "target_max",
        "variant_price_writes",
        "self_offer_reprices",
        "merchant_cost_changes",
        "pending_skus",
        "unpriced_skus",
        "max_ratio_vs_retail",
        "search_price_change",
        "action",
    ]
    with io.open(SPU_CSV, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=spu_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(spu_summary_rows)

    # ---------- 7. 统计 ----------
    stats_out = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "database": db_banner(),
        "pricing_rule": (
            "1) 该 SKU 最早 PriceSnapshot；2) 无快照→非自营 ACTIVE 报价（多价不一致=待确认，本次不写）；"
            "3) 自营 ACTIVE 报价；4) Spu.retail_price；5) 无法定价"
        ),
        "population_active_multi_sku_spus": len(spu_ids),
        "population_active_skus": len(sku_ids),
        "target_spus": len(spu_summary_rows),
        "target_skus": len(sku_rows),
        "variant_price_writes": stats["sku_variant_price_writes"],
        "variant_price_overwrite_existing": stats["sku_variant_overwrite_existing"],
        "self_offer_reprices": stats["self_offer_reprices"],
        "skus_with_self_reprice": stats["sku_with_self_reprice"],
        "merchant_cost_changes": stats["merchant_cost_changes"],
        "skus_with_cost_change": stats["sku_with_cost_change"],
        "pending_skus": stats["sku_pending_multi_price"],
        "pending_spus": sum(1 for row in spu_summary_rows if row["pending_skus"]),
        "unpriced_skus": stats["sku_unpriced"],
        "ratio_over5_skus": stats["sku_ratio_over5"],
        "zero_or_negative_target_skus": stats["sku_target_zero_or_negative"],
        "snapshot_differs_from_current_skus": stats["sku_snapshot_differs_from_current"],
        "merchant_spread_over5_skus": stats["sku_merchant_spread_over5"],
        "multi_merchant_offer_skus": stats["multi_merchant_offer_skus"],
        "multi_price_non_self_skus": stats["multi_price_non_self_skus"],
        "skus_without_any_offer": stats["sku_no_offer_at_all"],
        "skus_without_active_offer": stats["sku_no_active_offer"],
        "affected_spus": len(affected_spus),
        "spus_with_search_price_change": len(search_change_spus),
        "source_distribution": dict(source_dist),
        "spu_action_distribution": dict(
            collections.Counter(row["action"] for row in spu_summary_rows)
        ),
        "sku_action_distribution": dict(
            collections.Counter(row["action"] for row in sku_rows)
        ),
        "with_actions_skus": sum(
            1
            for row in sku_rows
            if row["action"] not in ("无动作", "无法定价", "待确认")
        ),
        "no_action_skus": sum(1 for row in sku_rows if row["action"] == "无动作"),
    }
    with io.open(STATS_JSON, "w", encoding="utf-8") as fh:
        json.dump(stats_out, fh, ensure_ascii=False, indent=2)

    write_samples(sku_rows, spu_summary_rows, titles, spus)

    print(json.dumps(stats_out, ensure_ascii=False, indent=2))
    print("sku csv:", SKU_CSV)
    print("spu csv:", SPU_CSV)
    print("stats:", STATS_JSON)
    print("samples:", SAMPLES_MD)


def write_samples(sku_rows, spu_summary_rows, titles, spus):
    """20 条中英对照人读抽样：优先用户报的单 + 各类异常/动作代表。"""

    by_spu = collections.defaultdict(list)
    for row in sku_rows:
        by_spu[row["spu_public_id"]].append(row)

    picks = []
    seen = set()
    seen_spu = set()

    def add(rows, cap, *, one_per_spu=True):
        added = 0
        for row in rows:
            if added >= cap:
                return
            key = row["sku_public_id"]
            if key in seen:
                continue
            if one_per_spu and row["spu_public_id"] in seen_spu:
                continue
            seen.add(key)
            seen_spu.add(row["spu_public_id"])
            picks.append(row)
            added += 1

    # 1. 用户实测那单（全部规格，允许同 SPU 两条）
    add(by_spu.get(SAMPLE_SPU_PUBLIC_ID, []), 2, one_per_spu=False)
    # 2. 快照与现价不同（新规则的核心：现价被拉平，按快照取价）
    add([r for r in sku_rows if "快照≠现价" in (r["notes"] or "")], 3)
    # 3. 待确认（无快照 + 非自营多价不一致）；优先 10 倍价差那单
    add(by_spu.get(SPREAD_SAMPLE_SPU_PUBLIC_ID, []), 2, one_per_spu=False)
    add([r for r in sku_rows if r["action"] == "待确认"], 3)
    # 4. 倍率异常（不跳过，供勾选）
    add([r for r in sku_rows if "倍率异常" in (r["notes"] or "")], 2)
    # 5. 自营改价
    add([r for r in sku_rows if "自营改价" in r["action"]], 2)
    # 6. 商家成本重算（无自营改价）
    add([r for r in sku_rows if "成本重算" in r["action"] and "自营改价" not in r["action"]], 2)
    # 7. 只写 variant_price
    add([r for r in sku_rows if r["action"] == "写variant_price"], 2)
    # 8. 无法定价
    add([r for r in sku_rows if r["action"] == "无法定价"], 1)
    # 9. 兜底补齐：先每个 SPU 一条，再不限 SPU 补满 20
    add([r for r in sku_rows if r["action"] not in ("无动作",)], 20)
    add([r for r in sku_rows if r["action"] not in ("无动作",)], 20, one_per_spu=False)

    lines = [
        "# 规格价对齐抽样（20 条，中英对照，DEV/PROD 由生成环境决定）",
        "",
        "选样：用户实测那单 → 快照≠现价 → 待确认（含 10 倍价差单）→ 倍率异常 → 自营改价 → 成本重算 → 只写 variant_price → 无法定价 → 兜底",
        "",
        f"生成时间：{datetime.now().astimezone().isoformat()}",
        "",
        "| # | SPU public_id | 标题（zh / en） | 规格 | 零售价 | variant_price | 目标价 | 来源 | 自营 before→after | 非自营 | 成本 before→after | 动作 | 备注 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for idx, row in enumerate(picks[:20], 1):
        spu_id = row["spu_public_id"]
        spu = None
        for pk, data in spus.items():
            if str(data["public_id"]) == spu_id:
                spu = data
                break
        t = titles.get(spu["id"], {}) if spu else {}
        title = f"{t.get('zh-CN') or '—'} / {t.get('en-GB') or '—'}"
        lines.append(
            "| {idx} | `{spu}` | {title} | {spec} | {retail} | {vp} | {target} | {src} | {self} | {non} | {cost} | {action} | {notes} |".format(
                idx=idx,
                spu=spu_id,
                title=title.replace("|", "\\|"),
                spec=(row["spec_values"] or "—").replace("|", "\\|"),
                retail=row["retail_price"] or "—",
                vp=row["variant_price_before"] or "空",
                target=row["target_price"] or "—",
                src=row["price_source"],
                self=row["self_price_before_after"],
                non=row["non_self_price"],
                cost=row["cost_before_after"],
                action=row["action"],
                notes=(row["notes"] or "").replace("|", "\\|"),
            )
        )
    with io.open(SAMPLES_MD, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
