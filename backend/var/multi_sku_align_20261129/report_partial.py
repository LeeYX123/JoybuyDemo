"""多规格一致化 · 存量「部分规格在售」盘点（DRY_RUN，2026-11-29）。

口径（docs/22 第 6 节 / Q13=A / Q19）：把「同一商家同一 SPU 只有部分规格在售」
补齐为**全部可售规格在售**；只补商家侧 Offer，不动商品池 SKU/SPU 状态，也不
覆盖已 ACTIVE 的 Offer 价格（成交价/自定义价一律保留）。

本脚本只盘点，**不写库**：
- 可售规格 ``listable`` = SPU 的 ACTIVE SKU 中，未被本商家平台下架
  （``Offer.removed_by_platform=True``）的部分；
- 已售规格 ``listed`` = 本商家在该 SPU 上、SKU 为 ACTIVE 的 ACTIVE Offer 数；
- 只统计 ``0 < listed < listable`` 的 (merchant, spu) 组合。

范围外但会单独汇总（不静默丢弃）：
- ``Merchant.Type.IMPORT_FALLBACK``（平台兜底账号，不是真实商家）；
- ``onboarding_status != ACTIVE``（封店/关店商家，不应复活其报价）；
- SPU 非 ACTIVE（整品下架，购物端不可售）。

产物（本目录）：
- ``report_summary.json``：总数、缺失规格数分布、商家类型分布、方向统计；
- ``partial_listings.csv``：逐对明细（含缺失/已售 SKU public_id）。

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/report_partial.py
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/report_partial.py --top 50
"""

import argparse
import csv
import json
import os
import sys
from collections import Counter
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db.models import Count  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import Sku, Spu  # noqa: E402
from merchants.models import Merchant  # noqa: E402
from offers.models import Offer  # noqa: E402

FIELDNAMES = [
    "merchant_id",
    "merchant_public_id",
    "merchant_slug",
    "merchant_name",
    "merchant_type",
    "spu_id",
    "spu_public_id",
    "spu_title",
    "retail_price",
    "listable_sku_count",
    "listed_sku_count",
    "missing_sku_count",
    "platform_removed_sku_count",
    "listed_sku_ids",
    "missing_sku_ids",
]


def _title(spu) -> str:
    translation = (
        spu.translations.filter(locale__in=["zh-CN", "zh", "en-GB", "en"]).order_by("pk").first()
        or spu.translations.order_by("pk").first()
    )
    return (translation.title if translation else "").strip()


def _sku_public_ids(sku_ids) -> dict:
    return {
        sku.pk: str(sku.public_id)
        for sku in Sku.objects.filter(pk__in=list(sku_ids)).only("id", "public_id")
    }


def collect_partial_pairs(
    *, include_inactive_spu: bool = False, include_import_fallback: bool = False
) -> dict:
    """返回盘点结果：``{"pairs": [...], "excluded": {...}, "stats": [...]}``。

    ``pairs`` 每项：``(merchant, spu, listable_sku_ids, listed_sku_ids,
    blocked_sku_ids)``，均按 SKU 主键，排序稳定。

    默认排除 ``Merchant.Type.IMPORT_FALLBACK``（Joybuy 自营/兜底账号）：它不是
    真实商家，其规格覆盖由平台兜底逻辑决定（2026-11-29 前一批对齐脚本同口径）。
    需要连自营一起补齐时传 ``include_import_fallback=True``；被排除的组合在
    ``excluded`` 里按商家类型计数，不会静默消失。
    """

    sku_filter = Sku.objects.filter(status=Sku.Status.ACTIVE)
    if not include_inactive_spu:
        sku_filter = sku_filter.filter(spu__status=Spu.Status.ACTIVE)
    active_sku_total = {}
    for row in sku_filter.values("spu_id").annotate(total=Count("id")).order_by():
        active_sku_total[row["spu_id"]] = row["total"]
    if not active_sku_total:
        return {
            "pairs": [],
            "stats": [],
            "excluded": {"pairs": 0, "missing_offers": 0, "by_merchant_type": {}},
            "out_of_scope_merchants": 0,
        }

    merchant_qs = Merchant.objects.filter(onboarding_status=Merchant.OnboardingStatus.ACTIVE).only(
        "id", "public_id", "slug", "display_name", "merchant_type"
    )
    scoped_merchants = {}
    merchant_types = {}
    for merchant in Merchant.objects.only("id", "merchant_type"):
        merchant_types[merchant.pk] = merchant.merchant_type
    for merchant in merchant_qs:
        if merchant.merchant_type == Merchant.Type.IMPORT_FALLBACK and not include_import_fallback:
            continue
        scoped_merchants[merchant.pk] = merchant

    listed: dict = {}
    listed_rows = (
        Offer.objects.filter(
            status=Offer.Status.ACTIVE,
            sku__status=Sku.Status.ACTIVE,
            sku__spu_id__in=list(active_sku_total),
        )
        .values("merchant_id", "sku__spu_id", "sku_id")
        .order_by()
    )
    for row in listed_rows:
        listed.setdefault((row["merchant_id"], row["sku__spu_id"]), set()).add(row["sku_id"])

    blocked: dict = {}
    for row in (
        Offer.objects.filter(removed_by_platform=True, sku__spu_id__in=list(active_sku_total))
        .values("merchant_id", "sku__spu_id", "sku_id")
        .order_by()
    ):
        blocked.setdefault((row["merchant_id"], row["sku__spu_id"]), set()).add(row["sku_id"])

    skus_by_spu: dict = {}
    for sku in sku_filter.only("id", "spu_id").order_by("spu_id", "pk"):
        skus_by_spu.setdefault(sku.spu_id, []).append(sku.pk)

    spus = {
        spu.pk: spu
        for spu in Spu.objects.filter(pk__in=list(active_sku_total))
        .prefetch_related("translations")
        .only("id", "public_id", "retail_price", "status")
    }

    pairs = []
    stats = []
    excluded_pairs = 0
    excluded_missing = 0
    excluded_by_type: dict = {}
    for (merchant_id, spu_id), listed_ids in listed.items():
        all_active = skus_by_spu.get(spu_id, [])
        blocked_ids = blocked.get((merchant_id, spu_id), set())
        listable_ids = [sku_id for sku_id in all_active if sku_id not in blocked_ids]
        merchant = scoped_merchants.get(merchant_id)
        spu = spus.get(spu_id)
        if spu is None:
            continue
        # stats 覆盖全部「有在售规格」的组合，供 verify_after.py 复核
        # 「在售数 == 可售数」（也覆盖 in_scope=False 的范围外商家）。
        stats.append(
            {
                "merchant_id": merchant_id,
                "merchant_type": merchant_types.get(merchant_id, ""),
                "spu": spu.public_id,
                "in_scope": merchant is not None,
                "listed_count": len(listed_ids),
                "listable_count": len(listable_ids),
            }
        )
        if not (0 < len(listed_ids) < len(listable_ids)):
            continue
        if merchant is None:
            excluded_pairs += 1
            excluded_missing += len(listable_ids) - len(listed_ids)
            merchant_type = merchant_types.get(merchant_id, "")
            excluded_by_type[merchant_type] = excluded_by_type.get(merchant_type, 0) + 1
            continue
        pairs.append((merchant, spu, listable_ids, sorted(listed_ids), sorted(blocked_ids)))
    pairs.sort(key=lambda item: (-(len(item[2]) - len(item[3])), item[0].pk, item[1].pk))
    return {
        "pairs": pairs,
        "stats": stats,
        "excluded": {
            "pairs": excluded_pairs,
            "missing_offers": excluded_missing,
            "by_merchant_type": dict(sorted(excluded_by_type.items())),
        },
        "out_of_scope_merchants": len(merchant_types) - len(scoped_merchants),
    }


def pair_row(merchant, spu, listable_ids, listed_ids, blocked_ids) -> dict:
    listed_set = set(listed_ids)
    missing = [sku_id for sku_id in listable_ids if sku_id not in listed_set]
    public = _sku_public_ids(listable_ids + listed_ids)
    return {
        "merchant_id": merchant.pk,
        "merchant_public_id": str(merchant.public_id),
        "merchant_slug": merchant.slug,
        "merchant_name": merchant.display_name,
        "merchant_type": merchant.merchant_type,
        "spu_id": spu.pk,
        "spu_public_id": str(spu.public_id),
        "spu_title": _title(spu),
        "retail_price": "" if spu.retail_price is None else str(spu.retail_price),
        "listable_sku_count": len(listable_ids),
        "listed_sku_count": len(listed_ids),
        "missing_sku_count": len(missing),
        "platform_removed_sku_count": sum(1 for sku_id in missing if sku_id in set(blocked_ids)),
        "listed_sku_ids": ",".join(public.get(sku_id, "") for sku_id in listed_ids),
        "missing_sku_ids": ",".join(public.get(sku_id, "") for sku_id in missing),
    }


def build_rows(collection) -> list:
    return [pair_row(*pair) for pair in collection["pairs"]]


def build_summary(collection, rows, *, mode="DRY_RUN") -> dict:
    missing_dist = Counter(row["missing_sku_count"] for row in rows)
    type_dist = Counter(row["merchant_type"] for row in rows)
    return {
        "generated_at": timezone.now().isoformat(),
        "mode": mode,
        "partial_pairs": len(rows),
        "merchants_involved": len({row["merchant_id"] for row in rows}),
        "spus_involved": len({row["spu_id"] for row in rows}),
        "merchant_type_distribution": dict(sorted(type_dist.items())),
        "missing_offers_total": sum(row["missing_sku_count"] for row in rows),
        "missing_sku_count_distribution": dict(sorted(missing_dist.items())),
        "pairs_with_platform_removed_skus": sum(
            1 for row in rows if row["platform_removed_sku_count"]
        ),
        "pairs_without_retail_price": sum(1 for row in rows if not row["retail_price"]),
        "excluded_out_of_scope": collection["excluded"],
        "direction": {
            # Q13=A：只有「补齐」一个方向；这里是可售规格数的缺口合计。
            "backfill_missing_offers": sum(row["missing_sku_count"] for row in rows),
            "shrink_listed_offers": 0,
        },
    }


def write_outputs(collection, rows, summary) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "report_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with (OUT_DIR / "partial_listings.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--top", type=int, default=20, help="控制台打印前 N 条明细")
    parser.add_argument(
        "--include-import-fallback",
        action="store_true",
        help="连 IMPORT_FALLBACK（自营兜底账号）一起盘点/补齐（默认排除）",
    )
    args = parser.parse_args()

    collection = collect_partial_pairs(include_import_fallback=args.include_import_fallback)
    rows = build_rows(collection)
    rows.sort(key=lambda row: (-row["missing_sku_count"], row["merchant_id"], row["spu_id"]))
    summary = build_summary(collection, rows)
    write_outputs(collection, rows, summary)

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n前 {min(args.top, len(rows))} 条：")
    for row in rows[: args.top]:
        print(
            f"- merchant={row['merchant_slug']}({row['merchant_id']}) "
            f"spu={row['spu_public_id']} 「{row['spu_title'][:36]}」 "
            f"listed={row['listed_sku_count']}/{row['listable_sku_count']} "
            f"missing={row['missing_sku_count']}"
        )
    print(f"\n产物：{OUT_DIR / 'report_summary.json'} / {OUT_DIR / 'partial_listings.csv'}")
    print("\nDRY_RUN：未写库。补齐用 align_partial.py --apply（先备份快照）。")


if __name__ == "__main__":
    main()
