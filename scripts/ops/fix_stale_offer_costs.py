"""按当前折扣修正全部非草稿报价的 cost_price（一次性数据修正，可复跑）。

与 `reprice_listed_offers` 的区别：**不受 ACTIVE 限制**，已下架（INACTIVE）也一起重算，
因为商家端上架中心/商品池对这些行同样展示成本快照。

用法::

    python scripts/ops/fix_stale_offer_costs.py --backup var/cost_backup.json          # 预演
    python scripts/ops/fix_stale_offer_costs.py --backup ... --apply                  # 写库
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

TOLERANCE = Decimal("0.011")


def _bootstrap() -> None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "manage.py").exists():
            sys.path.insert(0, str(parent / "backend"))
            break
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django  # noqa: PLC0415

    django.setup()


def main() -> int:
    parser = argparse.ArgumentParser(description="修正与当前折扣不一致的报价成本")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认预演）")
    parser.add_argument("--backup", default="var/ops_cost_fix_backup.json", help="改前快照 JSON")
    parser.add_argument("--merchant", default="", help="只处理指定商家 public_id")
    args = parser.parse_args()

    _bootstrap()

    from django.db import transaction

    from merchant_ops.services import compute_listing_cost_for_base, spec_base_prices
    from offers.models import Offer

    queryset = Offer.objects.exclude(status=Offer.Status.DRAFT).select_related(
        "merchant", "sku", "sku__spu"
    )
    if args.merchant:
        queryset = queryset.filter(merchant__public_id=args.merchant)
    offers = list(queryset)
    bases = spec_base_prices({offer.sku for offer in offers})

    changes = []
    for offer in offers:
        expected = compute_listing_cost_for_base(
            offer.merchant, bases.get(offer.sku_id), is_activity=offer.sku.spu.is_activity
        )
        if expected is None or offer.cost_price is None:
            continue
        if abs(Decimal(str(offer.cost_price)) - expected) > TOLERANCE:
            changes.append(
                {
                    "offer_id": offer.pk,
                    "merchant": offer.merchant.display_name,
                    "status": offer.status,
                    "is_activity": bool(offer.sku.spu.is_activity),
                    "current_price": str(offer.current_price),
                    "cost_before": str(offer.cost_price),
                    "cost_after": str(expected),
                }
            )

    backup = Path(args.backup)
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(json.dumps(changes, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "scanned": len(offers),
        "mismatch": len(changes),
        "updated": 0,
        "backup": str(backup),
        "dry_run": not args.apply,
    }
    if args.apply and changes:
        with transaction.atomic():
            for row in changes:
                Offer.objects.filter(pk=row["offer_id"]).update(
                    cost_price=Decimal(row["cost_after"])
                )
            summary["updated"] = len(changes)

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
