"""在 dev / 产线之间同步 SpuDetail 的「规格表 + 重要信息表」（按 SPU public_id 对齐）。

- export：导出 dev 侧最近重抓的明细（默认 2026-12-02 之后更新过的），字段只有
  `important_info_tables` 与 `specification_tables`，键是 SPU 的 public_id。
- import：按 public_id 在目标库找同一个商品，**找不到就跳过**（绝不新建/改名），
  只在这两个字段确实不同时写库，逐条留 before/after 计数。

用法::

    python scripts/ops/sync_spec_detail_from_dev.py export --out var/spec_sync.json
    python scripts/ops/sync_spec_detail_from_dev.py import --file var/spec_sync.json --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path


def _bootstrap() -> None:
    for parent in Path(__file__).resolve().parents:
        if (parent / "backend" / "manage.py").exists():
            sys.path.insert(0, str(parent / "backend"))
            break
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django  # noqa: PLC0415

    django.setup()


def _export(args) -> int:
    from django.utils import timezone

    from catalog.models import SpuDetail

    cut = timezone.make_aware(datetime.strptime(args.since, "%Y-%m-%d"))
    rows = []
    queryset = SpuDetail.objects.filter(updated_at__gte=cut).select_related("spu")
    for detail in queryset.iterator():
        important = detail.important_info_tables or []
        specs = detail.specification_tables or []
        if not important and not specs:
            continue
        rows.append(
            {
                "spu_public_id": str(detail.spu.public_id),
                "title": (detail.spu.title if hasattr(detail.spu, "title") else "") or "",
                "important_info_tables": important,
                "specification_tables": specs,
                "dev_updated_at": detail.updated_at.isoformat(),
            }
        )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"exported": len(rows), "since": args.since, "out": str(out)}, ensure_ascii=False))
    return 0


def _import(args) -> int:
    from django.db import transaction

    from catalog.models import SpuDetail

    rows = json.loads(Path(args.file).read_text(encoding="utf-8"))
    stats = {
        "in_file": len(rows),
        "matched": 0,
        "missing_in_target": 0,
        "unchanged": 0,
        "updated": 0,
        "dry_run": not args.apply,
    }
    missing = []
    pending = []
    for row in rows:
        detail = (
            SpuDetail.objects.filter(spu__public_id=row["spu_public_id"])
            .select_related("spu")
            .first()
        )
        if detail is None:
            stats["missing_in_target"] += 1
            if len(missing) < 10:
                missing.append(row["spu_public_id"])
            continue
        stats["matched"] += 1
        want_important = row.get("important_info_tables") or []
        want_specs = row.get("specification_tables") or []
        if (detail.important_info_tables or []) == want_important and (
            detail.specification_tables or []
        ) == want_specs:
            stats["unchanged"] += 1
            continue
        pending.append((detail, want_important, want_specs))

    if args.apply and pending:
        with transaction.atomic():
            for detail, want_important, want_specs in pending:
                detail.important_info_tables = want_important
                detail.specification_tables = want_specs
                detail.save(update_fields=["important_info_tables", "specification_tables"])
        stats["updated"] = len(pending)

    stats["would_update"] = len(pending)
    stats["missing_sample"] = missing
    print(json.dumps(stats, ensure_ascii=False))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="同步规格表/重要信息表")
    sub = parser.add_subparsers(dest="mode", required=True)

    exp = sub.add_parser("export")
    exp.add_argument("--since", default="2026-12-02", help="只导出该日期之后更新的明细")
    exp.add_argument("--out", default="var/spec_sync.json")
    exp.set_defaults(func=_export)

    imp = sub.add_parser("import")
    imp.add_argument("--file", required=True)
    imp.add_argument("--apply", action="store_true")
    imp.set_defaults(func=_import)

    args = parser.parse_args()
    _bootstrap()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
