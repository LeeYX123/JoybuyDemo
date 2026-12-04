"""2026-12-04 优化批次 S5：已售 / 评分重生成 —— **回滚脚本**。

读 ``backup_before.json``（``reroll_sold_ratings_20261204 --apply`` 写库前生成）把
``SpuDetail`` 的 ``sale_amount / rating_count / rating_average / comment_count_display``
还原成写库前的值；同目录有 ``apply.csv`` 时顺带还原 ``ProductSearchDocument`` 里的
``rating_count / rating_average`` 评分快照。

特性：
- **默认 DRY_RUN**，只打印将要还原多少行、当前值与备份值的差异，不写库；
- ``--apply`` 才写库，单个事务 + ``bulk_update``；
- **幂等**：已经等于备份值的行跳过（第二次 ``--apply`` 应写 0 行）；
- **防误覆盖**：给了 ``apply.csv`` 时，只有「当前值 == apply 写入的新值」的行才还原，
  被其它流程改过的行会被记为 ``drift`` 并跳过，不会把别人的改动冲掉；
- 写库前打印 DB host/port/name，并断言是 dev（127.0.0.1:33060）或产线（*ondigitalocean.com）。

用法（backend/ 下）::

    # dev DRY_RUN（默认读同目录 backup_before.json + apply.csv）
    ../.venv/Scripts/python.exe -I var/sold_rating_reroll_20261204/rollback.py
    # dev 真回滚
    ../.venv/Scripts/python.exe -I var/sold_rating_reroll_20261204/rollback.py --apply
    # 产线（backend 目录下）
    ../venv/bin/python -I var/sold_rating_reroll_20261204/rollback.py --apply
    # 指定路径
    ... rollback.py --backup /path/backup_before.json --csv /path/apply.csv --apply
"""

import argparse
import csv
import json
import os
import sys
from decimal import Decimal, InvalidOperation

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402

from catalog.models import ProductSearchDocument, SpuDetail  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
FIELDS = ["sale_amount", "rating_count", "rating_average", "comment_count_display"]


def _text(value):
    return None if value is None else str(value)


def _same(current, old):
    """比较字段：None/"" 等价；数字串按数值比（Decimal('4.70') == '4.7'）。"""
    if current is None and old is None:
        return True
    left, right = str(current or "").strip(), str(old or "").strip()
    if left == right:
        return True
    try:
        return Decimal(left) == Decimal(right)
    except (InvalidOperation, ValueError):
        return False


def _assert_db(allowed_hosts_any=False):
    db = settings.DATABASES["default"]
    host, port, name = db.get("HOST"), str(db.get("PORT") or ""), db.get("NAME")
    print(f"[db] host={host} port={port} name={name}")
    dev = host in ("127.0.0.1", "localhost") and port == "33060"
    prod = bool(host) and str(host).endswith("ondigitalocean.com")
    if not (dev or prod) and not allowed_hosts_any:
        raise SystemExit(f"拒绝写库：未知 DB host={host!r} port={port!r}（--allow-any-host 可放行）")
    print(f"[db] target={'dev' if dev else 'prod' if prod else 'other'}")


def main():
    parser = argparse.ArgumentParser(description="S5 已售/评分重生成回滚（默认 DRY_RUN）")
    parser.add_argument("--backup", default=os.path.join(HERE, "backup_before.json"))
    parser.add_argument("--csv", default=os.path.join(HERE, "apply.csv"),
                        help="apply.csv（用于识别 apply 写入的新值与搜索文档还原）；缺省自动探测")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只演练）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少行（0 = 不限）")
    parser.add_argument("--allow-any-host", action="store_true", help="跳过 dev/产线 DB host 断言")
    parser.add_argument("--sample", type=int, default=10, help="DRY_RUN 展示多少条差异")
    args = parser.parse_args()

    _assert_db(args.allow_any_host)

    with open(args.backup, encoding="utf-8") as handle:
        entries = json.load(handle)
    if args.limit:
        entries = entries[: args.limit]
    print(f"[backup] {args.backup} → {len(entries)} 行")

    new_by_detail = {}
    csv_path = args.csv if args.csv and os.path.exists(args.csv) else ""
    if csv_path:
        with open(csv_path, encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                new_by_detail[int(row["detail_id"])] = row
        print(f"[csv] {csv_path} → {len(new_by_detail)} 行（用于 drift 保护 / 搜索文档还原）")
    else:
        print("[csv] 没有 apply.csv：只还原 SpuDetail，搜索文档评分快照不还原")

    details = {d.id: d for d in SpuDetail.objects.filter(id__in=[e["detail_id"] for e in entries])}
    stats = {"total": len(entries), "missing": 0, "already_old": 0, "drift": 0, "to_restore": 0}
    pending, diffs = [], []

    for entry in entries:
        detail_id = int(entry["detail_id"])
        detail = details.get(detail_id)
        if detail is None:
            stats["missing"] += 1
            continue
        current = {field: getattr(detail, field) for field in FIELDS}
        old = {field: entry.get(f"old_{field}") for field in FIELDS}
        if all(_same(current[f], old[f]) for f in FIELDS):
            stats["already_old"] += 1
            continue
        # drift 保护：当前值必须等于 apply 写入的新值，否则视为被别的流程改过，跳过。
        new_row = new_by_detail.get(detail_id)
        if new_row:
            expected = {
                "sale_amount": new_row["new_sale_amount"],
                "rating_count": new_row["new_rating_count"],
                "rating_average": new_row["new_rating_average"],
                "comment_count_display": new_row["new_comment_count_display"],
            }
            mismatched = [f for f in FIELDS if not _same(current[f], expected[f])]
            if mismatched:
                stats["drift"] += 1
                if len(diffs) < args.sample:
                    diffs.append({"detail_id": detail_id, "kind": "drift_skip",
                                  "fields": {f: {"now": _text(current[f]), "backup_old": old[f]} for f in mismatched}})
                continue
        stats["to_restore"] += 1
        pending.append((detail, old))
        if len(diffs) < args.sample:
            diffs.append({"detail_id": detail_id, "kind": "restore",
                          "fields": {f: {"now": _text(current[f]), "backup_old": old[f]}
                                     for f in FIELDS if not _same(current[f], old[f])}})

    print(json.dumps({"mode": "APPLY" if args.apply else "DRY_RUN", "stats": stats,
                      "sample": diffs}, ensure_ascii=False, indent=2, default=str))

    if not args.apply:
        print("[dry-run] 未写库；确认后加 --apply")
        return

    if not pending:
        print("[apply] 没有需要还原的行（幂等：已是备份值或被 drift 保护）")
        return

    with transaction.atomic():
        for detail, old in pending:
            detail.sale_amount = old["sale_amount"]
            detail.rating_count = int(old["rating_count"] or 0)
            detail.rating_average = old["rating_average"]
            detail.comment_count_display = old["comment_count_display"]
        SpuDetail.objects.bulk_update([d for d, _ in pending], FIELDS, batch_size=200)

        docs_restored = 0
        if new_by_detail:
            spu_ids = [d.spu_id for d, _ in pending]
            doc_entries = {
                details[int(row["detail_id"])].spu_id: row
                for row in new_by_detail.values()
                if int(row["detail_id"]) in details
            }
            entry_by_spu = {int(e["spu_id"]): e for e in entries}
            for document in ProductSearchDocument.objects.filter(spu_id__in=spu_ids):
                row = doc_entries.get(document.spu_id)
                entry = entry_by_spu.get(document.spu_id)
                if row is None or entry is None:
                    continue
                changed = False
                if _same(document.rating_count, row["new_rating_count"]):
                    document.rating_count = int(entry["old_rating_count"] or 0)
                    changed = True
                if row["new_rating_average"] != "" and _same(document.rating_average, row["new_rating_average"]):
                    document.rating_average = entry["old_rating_average"]
                    changed = True
                if changed:
                    document.save(update_fields=["rating_count", "rating_average", "updated_at"])
                    docs_restored += 1
        else:
            docs_restored = 0

    print(json.dumps({"applied": len(pending), "search_docs_restored": docs_restored},
                     ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
