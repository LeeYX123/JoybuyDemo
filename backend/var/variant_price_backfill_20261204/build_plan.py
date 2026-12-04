"""规格价回写清单（2026-12-04，**只读**：仅 SELECT，不写库、不改代码）。

口径与 ``var/variant_price_probe_20261204/scope_analysis.py`` 完全一致，
只多导出一层 SKU 级明细，供用户逐条核对后再决定是否回写。

三层价格：
1. 当前展示价 = ``Spu.retail_price``（购物端卡片/PDP 的 SPU 级建议价）；
2. 当前规格报价 = 该 SKU 现 ACTIVE Offer 的 ``current_price``（优先自营
   ``merchant_id=1``；无自营取最低价并在备注注明）；
3. 快照变体价 = 该 SKU 的变体页补抓 Offer 在 ``PriceSnapshot`` 里**最早一条**
   的 ``current_price``（= 导入时源站变体页真实价；全部 5,250 条都来自
   source_id 含 ``#`` 的变体 Offer，非主商品页价）。

目标集合 = probe 报告的「A 桶里被拉平的 1,014 个 SPU」：
  同 SPU 多规格 ACTIVE、按商家比较「首条快照价」存在差异（orig_diff）
  且「当前报价」已无差异（not cur_diff）。

产物（本目录，均不入库）：
- ``plan_sku_level.csv``    一行一个 ACTIVE SKU
- ``plan_spu_summary.csv``  一行一个 SPU
- ``plan_stats.json``       计数（README 的数字来源）
- ``README.md``             生成口径 / 字段含义 / 动作计数 / 成本对比

用法（backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/variant_price_backfill_20261204/build_plan.py
"""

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

from django.db.models import Count, Q  # noqa: E402

from catalog.models import (  # noqa: E402
    Sku,
    SkuSourceIdentity,
    Spu,
    SpuSourceIdentity,
    SpuTranslation,
)
from crawler_control.models import StagingProduct  # noqa: E402
from offers.models import Offer, PriceSnapshot  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
SKU_CSV = os.path.join(HERE, "plan_sku_level.csv")
SPU_CSV = os.path.join(HERE, "plan_spu_summary.csv")
STATS_JSON = os.path.join(HERE, "plan_stats.json")
README = os.path.join(HERE, "README.md")

SELF_OPERATED_MERCHANT_ID = 1
SNAPSHOT_NOTE = "快照价非今日实时价"
RATIO_LIMIT = Decimal("5")
CENT = Decimal("0.01")


def money(value):
    if value is None:
        return None
    return Decimal(value).quantize(CENT)


def fmt(value):
    value = money(value)
    return "" if value is None else f"{value:.2f}"


def pct(diff, base):
    if diff is None or base in (None, 0):
        return None
    return (Decimal(diff) / Decimal(base) * 100).quantize(CENT)


def spec_text(spec):
    parts = []
    for name, value in (spec or {}).items():
        if value is None or value == "":
            continue
        parts.append(f"{name}: {value}")
    return "; ".join(parts)


def ratio_over(a, b):
    """a/b 的倍数（两者都 >0 时才有意义）。"""
    if a is None or b is None:
        return None
    a, b = Decimal(a), Decimal(b)
    if a <= 0 or b <= 0:
        return None
    hi, lo = max(a, b), min(a, b)
    return hi / lo


def main():
    # ---------- 1. 总体与分类（复刻 probe/scope_analysis.py） ----------
    ids = list(
        Spu.objects.filter(status=Spu.Status.ACTIVE)
        .annotate(n=Count("skus", filter=Q(skus__status=Spu.Status.ACTIVE)))
        .filter(n__gte=2)
        .values_list("id", flat=True)
    )
    sku_rows = list(
        Sku.objects.filter(spu_id__in=ids, status=Sku.Status.ACTIVE).values_list("id", "spu_id")
    )
    sku_spu = dict(sku_rows)
    spu_skus = collections.defaultdict(list)
    for sku_id, spu_id in sku_rows:
        spu_skus[spu_id].append(sku_id)
    sku_count = {spu: len(v) for spu, v in spu_skus.items()}

    offers = list(
        Offer.objects.filter(
            sku__spu_id__in=ids, market__code="GB", status=Offer.Status.ACTIVE
        ).values_list("id", "sku_id", "merchant_id", "current_price")
    )

    first_snapshot = {}
    for offer_id, price, observed_at in (
        PriceSnapshot.objects.filter(offer_id__in=[o[0] for o in offers])
        .order_by("observed_at", "pk")
        .values_list("offer_id", "current_price", "observed_at")
    ):
        first_snapshot.setdefault(offer_id, (price, observed_at))

    current = collections.defaultdict(lambda: collections.defaultdict(dict))
    original = collections.defaultdict(lambda: collections.defaultdict(dict))
    for offer_id, sku_id, merchant_id, price in offers:
        spu_id = sku_spu[sku_id]
        current[spu_id][merchant_id][sku_id] = price
        original[spu_id][merchant_id][sku_id] = first_snapshot.get(
            offer_id, (price, None)
        )[0]

    def differs(per_merchant):
        return any(len({str(v) for v in prices.values()}) >= 2 for prices in per_merchant.values())

    bucket_a, already_ok, need = [], [], []
    for spu_id in ids:
        cur_diff = differs(current.get(spu_id, {}))
        orig_diff = differs(original.get(spu_id, {}))
        if cur_diff or orig_diff:
            bucket_a.append(spu_id)
        if cur_diff:
            already_ok.append(spu_id)
        if orig_diff and not cur_diff:
            need.append(spu_id)

    # ---------- 2. 目标 SPU 的展示字段（批量取，避免 N+1） ----------
    need_spus = list(
        Spu.objects.filter(id__in=need).select_related("local_category").order_by("public_id")
    )
    spu_titles = collections.defaultdict(dict)
    for spu_id, locale, title in SpuTranslation.objects.filter(
        spu_id__in=need, locale__in=["zh-CN", "en-GB"]
    ).values_list("spu_id", "locale", "title"):
        spu_titles[spu_id][locale] = title
    sku_public_ids = dict(
        Sku.objects.filter(spu_id__in=need).values_list("id", "public_id")
    )

    # StagingProduct 变体价（仅用于「无 PriceSnapshot」时的补充说明与交叉核对）
    staging_variant_price = {}
    src_ids = dict(
        SpuSourceIdentity.objects.filter(
            spu_id__in=need, source_system="joybuy_uk"
        ).values_list("spu_id", "source_id")
    )
    sku_src = dict(
        SkuSourceIdentity.objects.filter(
            sku_id__in=[s for spu in need for s in spu_skus[spu]], source_system="joybuy_uk"
        ).values_list("sku_id", "source_id")
    )
    staging_by_source = {}
    for source_id, payload in (
        StagingProduct.objects.filter(source_id__in=list(set(src_ids.values())))
        .order_by("source_id", "-id")
        .values_list("source_id", "payload")
    ):
        variants = {}
        for variant in (payload or {}).get("variants") or []:
            sid = str(variant.get("source_sku_id") or "")
            if not sid:
                continue
            price = variant.get("price")
            if price in (None, ""):
                continue
            try:
                variants[sid] = (Decimal(str(price)), str(variant.get("price_source") or ""))
            except Exception:
                continue
        if variants:
            staging_by_source.setdefault(source_id, variants)
    for spu_id in need:
        source_id = src_ids.get(spu_id)
        variants = staging_by_source.get(source_id) or {}
        if not variants:
            continue
        for sku_id in spu_skus[spu_id]:
            hit = variants.get(sku_src.get(sku_id) or "")
            if hit:
                staging_variant_price[sku_id] = hit

    # ---------- 3. SKU 级明细 ----------
    offers_by_sku = collections.defaultdict(list)  # sku -> [(merchant, price)]
    snapshot_by_sku = collections.defaultdict(list)  # sku -> [(price, observed_at)]
    for offer_id, sku_id, merchant_id, price in offers:
        offers_by_sku[sku_id].append((merchant_id, price))
        hit = first_snapshot.get(offer_id)
        if hit:
            snapshot_by_sku[sku_id].append(hit)

    sku_rows_out = []
    spu_rows_out = []
    action_spu = collections.Counter()
    action_sku = collections.Counter()
    stats = {k: 0 for k in (
        "sku_no_offer", "sku_no_snapshot", "sku_no_snapshot_with_staging",
        "sku_zero_snapshot", "sku_ratio_over5", "sku_no_offer_multi_merchant",
        "sku_no_offer_min_used", "sku_snapshot_equals_current", "sku_snapshot_equals_retail",
        "sku_staging_mismatch_ge_1pct", "sku_staging_matched", "spu_partial_snapshot",
    )}

    for spu in need_spus:
        specs = dict(Sku.objects.filter(id__in=spu_skus[spu.id]).values_list("id", "specification"))
        sku_ids = sorted(spu_skus[spu.id], key=lambda s: (spec_text(specs.get(s)), str(s)))

        titles = spu_titles.get(spu.id, {})
        title_zh = titles.get("zh-CN") or titles.get("en-GB") or ""
        title_en = titles.get("en-GB") or ""
        local_cat = (
            spu.local_category.display_name("zh") if spu.local_category else "未分类"
        )
        merchant_cat = Spu.merchant_category_label(spu.merchant_category) if spu.merchant_category else "未分类"

        snap_prices = []
        max_abs_pct = None
        all_have_snapshot = True
        spu_sku_actions = collections.Counter()
        for sku_id in sku_ids:
            spec = specs.get(sku_id) or {}
            cur_list = offers_by_sku.get(sku_id) or []
            self_op = [p for m, p in cur_list if m == SELF_OPERATED_MERCHANT_ID]
            cur_price = None
            cur_source = ""
            notes = []
            if self_op:
                cur_price = self_op[0]
                cur_source = "自营"
            elif cur_list:
                cur_price = min(p for _m, p in cur_list)
                stats["sku_no_offer_min_used"] += 1
                notes.append("无自营报价，当前规格报价取最低商家价")
                if len(cur_list) > 1:
                    stats["sku_no_offer_multi_merchant"] += 1
                    notes.append(f"该规格有 {len(cur_list)} 个商家报价")
            else:
                stats["sku_no_offer"] += 1

            snaps = snapshot_by_sku.get(sku_id) or []
            snap_price, snap_at = (None, None)
            if snaps:
                snap_price, snap_at = min(snaps, key=lambda x: x[1])
            else:
                all_have_snapshot = False
                stats["sku_no_snapshot"] += 1

            diff = None
            diff_pct = None
            action = "待确认"
            if cur_price is None:
                action = "待确认"
                notes.append("该规格无 ACTIVE 报价，无法比对")
            elif snap_price is None:
                action = "待确认"
                note = "无 PriceSnapshot，需重抓或人工确认"
                hit = staging_variant_price.get(sku_id)
                if hit:
                    stats["sku_no_snapshot_with_staging"] += 1
                    note += f"；StagingProduct 变体价 {hit[0]}（price_source={hit[1] or '空'}）"
                notes.append(note)
            else:
                diff = money(snap_price - cur_price)
                diff_pct = pct(diff, cur_price)
                if snap_price == 0:
                    stats["sku_zero_snapshot"] += 1
                    action = "待确认"
                    notes.append("快照价格为 0，疑似抓取异常")
                elif ratio_over(snap_price, spu.retail_price) and ratio_over(
                    snap_price, spu.retail_price
                ) > RATIO_LIMIT:
                    stats["sku_ratio_over5"] += 1
                    action = "待确认"
                    notes.append(
                        f"快照价与零售价相差 {ratio_over(snap_price, spu.retail_price):.2f} 倍，需人工确认"
                    )
                elif money(snap_price) == money(cur_price):
                    stats["sku_snapshot_equals_current"] += 1
                    action = "跳过"
                    notes.append("当前规格报价已等于快照价")
                elif spu.retail_price is not None and money(snap_price) == money(spu.retail_price):
                    stats["sku_snapshot_equals_retail"] += 1
                    action = "跳过"
                    notes.append("快照价与零售价一致，本来就同价")
                else:
                    action = "回写"
                    if spu.retail_price is not None:
                        notes.append(f"较零售价差 {money(snap_price - spu.retail_price):+.2f}")
                # 交叉核对 StagingProduct（仅统计，不改动作）
                hit = staging_variant_price.get(sku_id)
                if hit and cur_price:
                    stats["sku_staging_matched"] += 1
                    if abs(hit[0] - snap_price) > max(Decimal("0.01"), snap_price * Decimal("0.01")):
                        stats["sku_staging_mismatch_ge_1pct"] += 1

            if snap_at:
                notes.insert(0, f"{SNAPSHOT_NOTE}（快照时间 {snap_at.astimezone().strftime('%Y-%m-%d %H:%M')} UTC+8）")
            if snap_price is not None:
                snap_prices.append(Decimal(snap_price))
            if diff_pct is not None and (max_abs_pct is None or abs(diff_pct) > abs(max_abs_pct)):
                max_abs_pct = diff_pct

            action_sku[action] += 1
            spu_sku_actions[action] += 1
            sku_rows_out.append(
                {
                    "spu_public_id": str(spu.public_id),
                    "spu_title_zh": title_zh,
                    "spu_title_en": title_en,
                    "local_category": local_cat,
                    "merchant_category": merchant_cat,
                    "sku_public_id": str(sku_public_ids.get(sku_id) or ""),
                    "spec_values": spec_text(spec),
                    "当前展示价": fmt(spu.retail_price),
                    "当前规格报价": fmt(cur_price),
                    "快照变体价": fmt(snap_price),
                    "差额": fmt(diff),
                    "差额百分比": f"{diff_pct:.2f}" if diff_pct is not None else "",
                    "建议动作": action,
                    "备注": "；".join(notes),
                    "_cur_source": cur_source,
                }
            )

        if not all_have_snapshot:
            stats["spu_partial_snapshot"] += 1
        if spu_sku_actions["回写"]:
            spu_action = "回写"
        elif spu_sku_actions["待确认"]:
            spu_action = "待确认"
        else:
            spu_action = "跳过"
        action_spu[spu_action] += 1
        spu_rows_out.append(
            {
                "spu_public_id": str(spu.public_id),
                "标题": title_zh or title_en,
                "规格数": len(sku_ids),
                "当前统一价": fmt(spu.retail_price),
                "快照最低价": fmt(min(snap_prices)) if snap_prices else "",
                "快照最高价": fmt(max(snap_prices)) if snap_prices else "",
                "是否全部规格都有快照": "是" if all_have_snapshot else "否",
                "建议动作": spu_action,
                "差额最大百分比": f"{max_abs_pct:.2f}" if max_abs_pct is not None else "",
            }
        )

    # ---------- 4. 落盘 ----------
    sku_fields = [
        "spu_public_id", "spu_title_zh", "spu_title_en", "local_category", "merchant_category",
        "sku_public_id", "spec_values", "当前展示价", "当前规格报价", "快照变体价", "差额",
        "差额百分比", "建议动作", "备注",
    ]
    with io.open(SKU_CSV, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=sku_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(sku_rows_out)

    spu_fields = [
        "spu_public_id", "标题", "规格数", "当前统一价", "快照最低价", "快照最高价",
        "是否全部规格都有快照", "建议动作", "差额最大百分比",
    ]
    with io.open(SPU_CSV, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=spu_fields)
        writer.writeheader()
        writer.writerows(spu_rows_out)

    stats.update(
        {
            "generated_at": datetime.now().astimezone().isoformat(),
            "population_active_multi_sku_spus": len(ids),
            "population_active_skus": len(sku_rows),
            "bucket_a_spus": len(bucket_a),
            "bucket_a_already_ok": len(already_ok),
            "bucket_a_need_restore": len(need),
            "target_spus": len(spu_rows_out),
            "target_skus": len(sku_rows_out),
            "action_sku": dict(action_sku),
            "action_spu": dict(action_spu),
        }
    )
    with io.open(STATS_JSON, "w", encoding="utf-8") as fh:
        json.dump(stats, fh, ensure_ascii=False, indent=2)

    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print("sku csv:", SKU_CSV)
    print("spu csv:", SPU_CSV)


if __name__ == "__main__":
    main()
