"""按当前折扣重算全部商家的报价成本（一次性数据修正 + 之后可复跑）。

背景：`reprice_listed_offers` 之前只重算 ACTIVE 报价，已下架（INACTIVE）行的
`cost_price` 会停在旧折扣上；商家端【商品上架中心】/商品池对「有报价但不在售」
的规格同样展示这个快照，于是出现「活动折扣改成 50%，成本还按 30% 算」。

用法::

    python scripts/ops/reprice_all_merchant_offers.py           # 预演（统计会变多少行）
    python scripts/ops/reprice_all_merchant_offers.py --apply    # 真正写库
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _bootstrap() -> None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "manage.py").exists():
            sys.path.insert(0, str(parent / "backend"))
            break
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django  # noqa: PLC0415

    django.setup()


def main() -> int:
    parser = argparse.ArgumentParser(description="全量重算报价成本")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只统计）")
    parser.add_argument("--merchant", default="", help="只处理指定商家 public_id")
    args = parser.parse_args()

    _bootstrap()

    from decimal import Decimal

    from merchant_ops.services import compute_listing_cost_for_base, reprice_listed_offers, spec_base_prices
    from merchants.models import Merchant
    from offers.models import Offer

    merchants = Merchant.objects.all()
    if args.merchant:
        merchants = merchants.filter(public_id=args.merchant)
    merchants = list(merchants)

    summary = {"merchants": len(merchants), "offers": 0, "would_update": 0, "updated": 0, "dry_run": not args.apply}

    if not args.apply:
        offers = list(
            Offer.objects.exclude(status=Offer.Status.DRAFT)
            .filter(merchant__in=merchants)
            .select_related("merchant", "sku", "sku__spu")
        )
        bases = spec_base_prices({offer.sku for offer in offers})
        summary["offers"] = len(offers)
        for offer in offers:
            expected = compute_listing_cost_for_base(
                offer.merchant, bases.get(offer.sku_id), is_activity=offer.sku.spu.is_activity
            )
            if expected is None or offer.cost_price is None:
                continue
            if abs(Decimal(str(offer.cost_price)) - expected) > Decimal("0.011"):
                summary["would_update"] += 1
    else:
        for merchant in merchants:
            summary["updated"] += reprice_listed_offers(merchant=merchant)

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
