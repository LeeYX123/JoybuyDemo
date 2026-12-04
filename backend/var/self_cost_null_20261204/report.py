"""自营（平台）Offer 成本置空——DRY_RUN 只读报告（2026-12-04）。

用户口径（2026-12-04）：
- 零售价 = 平台统一售价；商家 Offer 成本 = ``ceil(该 SKU 零售价 × (1−折扣率))``；
- **自营（``merchant_id == SELF_OPERATED_MERCHANT_ID``）Offer 的成本必须为 NULL**
  ——平台实际成本内部核算，不进系统。

本脚本只读，统计 `merchant_id=1` 的 Offer（含非 ACTIVE）里
``cost_price IS NOT NULL`` 的条数，并按状态 / 是否 ACTIVE 拆分，抽 5 条打样。

用法（backend/ 目录下）::

    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/report.py
"""

import json
import os
import sys
from decimal import ROUND_CEILING, Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db.models import Count  # noqa: E402

from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def _db_banner() -> str:
    db = settings.DATABASES["default"]
    return f"DB name={db.get('NAME')} host={db.get('HOST')} port={db.get('PORT')}"


def main() -> int:
    self_qs = Offer.objects.filter(merchant_id=SELF_OPERATED_MERCHANT_ID)
    total = self_qs.count()
    with_cost = self_qs.filter(cost_price__isnull=False)
    with_cost_count = with_cost.count()

    by_status = {
        row["status"]: row["n"]
        for row in with_cost.values("status").annotate(n=Count("id")).order_by("status")
    }
    by_source = {
        (row["source_availability"] or ""): row["n"]
        for row in with_cost.values("source_availability").annotate(n=Count("id"))
    }

    samples = []
    for offer in (
        with_cost.select_related("sku", "sku__spu")
        .order_by("-updated_at", "-pk")[:5]
    ):
        samples.append(
            {
                "offer_id": offer.pk,
                "offer_public_id": str(offer.public_id),
                "status": offer.status,
                "sku_public_id": str(offer.sku.public_id),
                "spu_public_id": str(offer.sku.spu.public_id),
                "current_price": str(offer.current_price),
                "cost_price": str(offer.cost_price),
                "sku_variant_price": (
                    None if offer.sku.variant_price is None else str(offer.sku.variant_price)
                ),
                "spu_retail_price": (
                    None
                    if offer.sku.spu.retail_price is None
                    else str(offer.sku.spu.retail_price)
                ),
            }
        )

    # 公式拟合率：cost == ceil(price × (1 − rate)) 的行占比（rate 来自商家折扣，
    # 自营商家通常无折扣 → 0%）。只作解释用，不写库。
    merchant = self_qs.first().merchant if total else None
    rate = None
    if merchant is not None:
        rate = merchant.discount_rate
    formula_match = 0
    if rate is not None:
        rate_d = Decimal(str(rate))
        factor = Decimal("1") - rate_d / Decimal("100")
        for price, cost in with_cost.values_list("current_price", "cost_price")[:2000]:
            if price is None or cost is None:
                continue
            expected = (Decimal(str(price)) * factor).quantize(
                Decimal("0.01"), rounding=ROUND_CEILING
            )
            if expected == Decimal(str(cost)):
                formula_match += 1

    non_self_with_cost = Offer.objects.exclude(
        merchant_id=SELF_OPERATED_MERCHANT_ID
    ).filter(cost_price__isnull=False).count()

    report = {
        "db": _db_banner(),
        "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
        "self_total_offers": total,
        "self_with_cost": with_cost_count,
        "self_without_cost": total - with_cost_count,
        "self_with_cost_active": with_cost.filter(status=Offer.Status.ACTIVE).count(),
        "self_with_cost_by_status": by_status,
        "self_with_cost_by_source_availability": by_source,
        "self_merchant_discount_rate": None if rate is None else str(rate),
        "formula_match_sampled_2000": formula_match,
        "non_self_with_cost": non_self_with_cost,
        "samples": samples,
    }
    out = os.path.join(HERE, "report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    print(_db_banner())
    print(f"自营 Offer 总数（含非 ACTIVE）: {total}")
    print(f"自营 Offer cost_price IS NOT NULL: {with_cost_count}")
    print(f"  其中 ACTIVE: {report['self_with_cost_active']}")
    print(f"  按状态: {by_status}")
    print(f"  折扣率: {report['self_merchant_discount_rate']}；抽样 2000 条中公式吻合: {formula_match}")
    print(f"非自营 Offer 有成本: {non_self_with_cost}（本次不动）")
    print("抽样 5 条（current_price -> cost_price）:")
    for row in samples:
        print(
            f"  offer={row['offer_id']} status={row['status']} "
            f"price={row['current_price']} cost={row['cost_price']} "
            f"variant={row['sku_variant_price']} spu_retail={row['spu_retail_price']}"
        )
    print(f"报告 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
