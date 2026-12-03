"""下架「缺主图」商品（管理端 unpublish 的等价动作，可在 dev / 产线直接跑）。

用法::

    python scripts/ops/unpublish_missing_image_spus.py --file var/storefront_batch4/missing_main_image_prod.csv            # 预演
    python scripts/ops/unpublish_missing_image_spus.py --file ... --apply                                                # 真正下架

动作与 `views_catalog.ProductActionView` 的 `unpublish` 完全一致：
1. `Spu.status = INACTIVE`；
2. 该 SPU 所有 ACTIVE 报价 → `INACTIVE` + `removed_by_platform=True` + `removed_at`；
3. 刷新搜索文档（购物端搜索不再命中）；
4. 写 `PRODUCT_STATUS_CHANGED` 审计（actor 为空 = 运维脚本）。

预演阶段会把「改前快照」写到 `--backup` 指定的 JSON，便于回滚。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import uuid
from pathlib import Path


def _bootstrap() -> None:
    # 脚本可能被拷到 /tmp 里跑（产线），所以按「向上找含 backend/manage.py 的目录」定位。
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "manage.py").exists():
            sys.path.insert(0, str(parent / "backend"))
            break
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django  # noqa: PLC0415

    django.setup()


def _read_ids(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames and "spu_public_id" in reader.fieldnames:
            return [str(row["spu_public_id"]).strip() for row in reader if row.get("spu_public_id")]
        handle.seek(0)
        return [line.strip().split(",")[0] for line in handle if line.strip()][1:]


def main() -> int:
    parser = argparse.ArgumentParser(description="批量下架缺主图商品")
    parser.add_argument("--file", required=True, help="CSV/文本清单（首列或 spu_public_id 列）")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只预演）")
    parser.add_argument("--backup", default="", help="改前快照 JSON 路径（默认 var/unpublish_missing_image_backup.json）")
    args = parser.parse_args()

    _bootstrap()

    from django.db import transaction
    from django.utils import timezone

    from audit.services import record_audit_entry
    from catalog.models import Spu
    from catalog.search_services import refresh_spu_search_documents
    from offers.models import Offer

    ids = [value for value in _read_ids(Path(args.file)) if value]
    if not ids:
        print(json.dumps({"error": "empty list"}, ensure_ascii=False))
        return 2

    spus = list(Spu.objects.filter(public_id__in=ids))
    found = {str(spu.public_id) for spu in spus}
    missing = [value for value in ids if value not in found]

    backup_path = Path(args.backup or "var/unpublish_missing_image_backup.json")
    backup_path.parent.mkdir(parents=True, exist_ok=True)

    snapshot = []
    changed = 0
    cascaded = 0
    skipped = 0
    now = timezone.now()

    for spu in spus:
        offers = [
            {
                "id": row["id"],
                "sku_public_id": str(row["sku__public_id"]),
                "status": row["status"],
                "current_price": str(row["current_price"]),
                "cost_price": str(row["cost_price"]),
                "removed_by_platform": row["removed_by_platform"],
            }
            for row in Offer.objects.filter(sku__spu=spu)
            .values("id", "sku__public_id", "status", "current_price", "cost_price", "removed_by_platform")
        ]
        active = [row for row in offers if row["status"] == Offer.Status.ACTIVE]
        snapshot.append(
            {
                "spu_public_id": str(spu.public_id),
                "status": spu.status,
                "offers": offers,
            }
        )
        if spu.status == Spu.Status.INACTIVE and not active:
            skipped += 1
            continue
        if not args.apply:
            changed += 1
            cascaded += len(active)
            continue
        with transaction.atomic():
            spu.status = Spu.Status.INACTIVE
            spu.save(update_fields=["status", "updated_at"])
            removed = 0
            if active:
                removed = Offer.objects.filter(
                    sku__spu=spu, status=Offer.Status.ACTIVE
                ).update(
                    status=Offer.Status.INACTIVE,
                    removed_by_platform=True,
                    removed_at=now,
                    updated_at=now,
                )
            refresh_spu_search_documents(spu)
            record_audit_entry(
                actor=None,
                action="PRODUCT_STATUS_CHANGED",
                target_type="spu",
                target_id=str(spu.public_id),
                reason="缺主图，批量下架（运维脚本）",
                before_state={"status": snapshot[-1]["status"], "active_offers": len(active)},
                after_state={
                    "status": Spu.Status.INACTIVE,
                    "cascade_removed_offers": removed,
                },
                request_id=str(uuid.uuid4()),
            )
        changed += 1
        cascaded += len(active)

    if not args.apply:
        backup_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        json.dumps(
            {
                "requested": len(ids),
                "found": len(spus),
                "not_found": missing[:10],
                "not_found_count": len(missing),
                "would_unpublish" if not args.apply else "unpublished": changed,
                "cascade_offers": cascaded,
                "already_inactive": skipped,
                "backup": str(backup_path) if not args.apply else "",
                "dry_run": not args.apply,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
