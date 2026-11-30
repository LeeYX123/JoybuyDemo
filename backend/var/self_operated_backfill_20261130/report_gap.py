"""自营报价缺口盘点（DRY_RUN，只读，2026-11-30）。

业务口径（用户 2026-11-30 拍板）：全平台商品都是**平台自营直售**，商家只是
把商品挂到自己的店铺卖；「Joybuy自营」= ``merchants.Merchant`` pk=1
（slug ``joybuy-self-operated-import``）。因此**每个在售 SPU 都必须有自营
Offer**；没有自营报价的 SPU 购物端无法按自营口径下单。

本脚本只盘点，**不写库**：

- 缺口 SPU = ``Spu.status=ACTIVE`` 且有任意 ACTIVE Offer、但没有
  ``merchant_id=1`` 的 ACTIVE Offer；
- 缺口 SKU = 缺口 SPU 下 ``Sku.status=ACTIVE`` 且至少有一条 ACTIVE Offer 的
  SKU（补齐脚本逐个建自营 Offer）；
- 每个缺口 SKU 选一个「目标 market/currency」：该 SKU 现有 ACTIVE Offer 里
  优先市场默认币种（GB→GBP），其次价格升序、pk 升序——补齐脚本按这个
  (market, currency) 建自营 Offer；
- 同时统计缺口 SKU 上已存在、但非 ACTIVE 的自营 Offer（补齐脚本**不重复建**，
  也不复活既有行，只在 summary 里列出）。

产物（本目录）：
- ``report_summary.json``  盘点数字 + 分布
- ``gap_skus.csv``         每个缺口 SKU 一行明细

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/report_gap.py
"""

import argparse
import csv
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db.models import Exists, OuterRef  # noqa: E402
from django.utils import timezone  # noqa: E402

from catalog.models import Sku, Spu  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Market, Offer  # noqa: E402

SUMMARY_PATH = OUT_DIR / "report_summary.json"
CSV_PATH = OUT_DIR / "gap_skus.csv"

DEFAULT_MARKET_CODE = "GB"


def _market_default_currency() -> dict[str, str]:
    return dict(Market.objects.values_list("code", "default_currency__code"))


def _gap_spu_queryset():
    active_offer = Offer.objects.filter(sku__spu=OuterRef("pk"), status=Offer.Status.ACTIVE)
    self_operated = Offer.objects.filter(
        sku__spu=OuterRef("pk"),
        status=Offer.Status.ACTIVE,
        merchant_id=SELF_OPERATED_MERCHANT_ID,
    )
    return (
        Spu.objects.filter(status=Spu.Status.ACTIVE)
        .annotate(
            has_active_offer=Exists(active_offer),
            has_self_operated_offer=Exists(self_operated),
        )
        .filter(has_active_offer=True, has_self_operated_offer=False)
        .order_by("pk")
    )


def _target_key(offer: dict, default_currency: str) -> tuple:
    """缺口 SKU 的目标 (market, currency) 排序键：默认币种 > 价格 > pk。"""

    return (
        offer["currency__code"] != default_currency,
        offer["current_price"] if offer["current_price"] is not None else Decimal("0"),
        offer["pk"],
    )


def collect_gap() -> dict:
    """采集缺口明细（只读）。返回 ``{summary, rows}``，rows 每个缺口 SKU 一条。"""

    spus = list(_gap_spu_queryset().only("pk", "public_id", "retail_price", "cost_price"))
    spu_ids = [spu.pk for spu in spus]
    spu_by_id = {spu.pk: spu for spu in spus}
    default_currency = _market_default_currency()

    # 缺口 SPU 上所有 Offer（含非 ACTIVE：判断「已存在的自营 Offer」用）。
    offer_rows = list(
        Offer.objects.filter(sku__spu_id__in=spu_ids)
        .values(
            "pk",
            "sku_id",
            "merchant_id",
            "market__code",
            "currency__code",
            "status",
            "current_price",
            "list_price",
            "cost_price",
        )
        .order_by("sku_id", "current_price", "pk")
    )
    offers_by_sku: dict[int, list[dict]] = {}
    for row in offer_rows:
        offers_by_sku.setdefault(row["sku_id"], []).append(row)

    skus = list(
        Sku.objects.filter(spu_id__in=spu_ids, status=Sku.Status.ACTIVE)
        .values("pk", "public_id", "spu_id")
        .order_by("spu_id", "pk")
    )

    rows = []
    no_offer_skus = 0
    no_retail = 0
    existing_self_offer_skus = 0
    for sku in skus:
        offers = offers_by_sku.get(sku["pk"], [])
        active = [offer for offer in offers if offer["status"] == Offer.Status.ACTIVE]
        if not active:
            no_offer_skus += 1
            continue
        existing_self = [offer for offer in offers if offer["merchant_id"] == SELF_OPERATED_MERCHANT_ID]
        if existing_self:
            existing_self_offer_skus += 1
        spu = spu_by_id[sku["spu_id"]]
        target = min(active, key=lambda offer: _target_key(offer, default_currency))
        if spu.retail_price is None:
            no_retail += 1
        rows.append(
            {
                "spu_id": spu.pk,
                "spu_public_id": str(spu.public_id),
                "sku_id": sku["pk"],
                "sku_public_id": str(sku["public_id"]),
                "retail_price": str(spu.retail_price) if spu.retail_price is not None else None,
                "cost_price": str(spu.cost_price) if spu.cost_price is not None else None,
                "market_code": target["market__code"],
                "currency_code": target["currency__code"],
                "active_offer_count": len(active),
                "min_price": str(min(offer["current_price"] for offer in active)),
                "max_price": str(max(offer["current_price"] for offer in active)),
                "merchant_ids": ",".join(
                    str(merchant_id) for merchant_id in sorted({offer["merchant_id"] for offer in active})
                ),
                "existing_self_offer_statuses": ",".join(
                    sorted({offer["status"] for offer in existing_self})
                ),
            }
        )

    active_spu_total = Spu.objects.filter(status=Spu.Status.ACTIVE).count()
    covered_spu_total = (
        Spu.objects.filter(status=Spu.Status.ACTIVE)
        .filter(
            skus__offers__status=Offer.Status.ACTIVE,
            skus__offers__merchant_id=SELF_OPERATED_MERCHANT_ID,
        )
        .distinct()
        .count()
    )
    summary = {
        "generated_at": timezone.now().isoformat(),
        "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
        "active_spu_total": active_spu_total,
        "covered_spu_total": covered_spu_total,
        "gap_spu_total": len(spus),
        "gap_sku_total": len(rows),
        "gap_sku_without_active_offer": no_offer_skus,
        "gap_sku_without_retail_price": no_retail,
        "gap_sku_with_existing_self_offer": existing_self_offer_skus,
        "gap_sku_by_market_currency": {
            f"{market}/{currency}": count
            for (market, currency), count in _count_by(rows, "market_code", "currency_code").items()
        },
    }
    return {"summary": summary, "rows": rows}


def _count_by(rows: list[dict], *keys: str) -> dict:
    result = {}
    for row in rows:
        key = tuple(row[key] for key in keys)
        result[key] = result.get(key, 0) + 1
    return result


def write_outputs(collection: dict) -> tuple[Path, Path]:
    summary = collection["summary"]
    rows = collection["rows"]
    SUMMARY_PATH.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with CSV_PATH.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "spu_id",
                "spu_public_id",
                "sku_id",
                "sku_public_id",
                "retail_price",
                "cost_price",
                "market_code",
                "currency_code",
                "active_offer_count",
                "min_price",
                "max_price",
                "merchant_ids",
                "existing_self_offer_statuses",
            ],
        )
        writer.writeheader()
        writer.writerows(rows)
    return SUMMARY_PATH, CSV_PATH


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="只打印 summary，不落盘（默认写 report_summary.json / gap_skus.csv）",
    )
    args = parser.parse_args()

    collection = collect_gap()
    print(json.dumps(collection["summary"], ensure_ascii=False, indent=2))
    if args.no_write:
        return
    summary_path, csv_path = write_outputs(collection)
    print(f"\n产物：{summary_path}\n      {csv_path}")
    print("下一步：backfill_self_offers.py（默认 DRY_RUN）")


if __name__ == "__main__":
    main()
