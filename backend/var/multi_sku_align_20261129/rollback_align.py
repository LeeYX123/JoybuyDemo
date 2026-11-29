"""多规格一致化 · 按 apply 前快照回滚（默认 DRY_RUN）。

读取 ``align_partial.py --apply`` 落盘的：
- ``backup_before.json``：apply 前每个缺失规格是「新建」还是「复活旧行」及旧行全字段快照；
- ``created_offers.json``：本次真正新建 / 复活的 Offer 主键（含复活前的 prestate）。

回滚动作：
- 新建的 Offer → 删除（若被订单/库存流水 PROTECT 引用则改为置 INACTIVE 并留痕）；
- 复活的 Offer → 逐字段恢复 prestate（status / removed_at / removed_by_platform /
  current_price / list_price / cost_price / listed_at）。

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/rollback_align.py
    ../.venv/Scripts/python.exe -I var/multi_sku_align_20261129/rollback_align.py --apply
"""

import argparse
import json
import os
import sys
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.db.models import ProtectedError  # noqa: E402
from django.utils import timezone  # noqa: E402
from django.utils.dateparse import parse_datetime  # noqa: E402

from offers.models import Offer  # noqa: E402

LEDGER_PATH = OUT_DIR / "created_offers.json"
SNAPSHOT_PATH = OUT_DIR / "backup_before.json"


def load_ledger(path: Path = LEDGER_PATH, snapshot_path: Path = SNAPSHOT_PATH) -> dict:
    if not path.exists():
        raise SystemExit(f"找不到 apply 台账 {path}，无法回滚（先跑 align_partial.py --apply）。")
    ledger = json.loads(path.read_text(encoding="utf-8"))
    snapshot = {}
    if snapshot_path.exists():
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    return {
        "created": ledger.get("created", []),
        "revived": ledger.get("revived", []),
        "snapshot_entries": len(snapshot.get("entries", [])),
        "snapshot_generated_at": snapshot.get("generated_at"),
    }


def _parse_dt(value):
    if not value:
        return None
    parsed = parse_datetime(value)
    return parsed


def rollback(ledger: dict, *, apply: bool = False) -> dict:
    """按台账/快照恢复。返回统计；``apply=False`` 时只统计不写库。"""

    created_ids = sorted({int(item["offer_id"]) for item in ledger.get("created", [])})
    revived = ledger.get("revived", [])
    existing_created = set(Offer.objects.filter(pk__in=created_ids).values_list("pk", flat=True))
    deleted = 0
    protected = []
    if apply and existing_created:
        now = timezone.now()
        for offer_id in sorted(existing_created):
            try:
                Offer.objects.filter(pk=offer_id).delete()
                deleted += 1
            except ProtectedError:
                # 已被订单/流水引用：不能物理删除，退回「平台下架」并留痕。
                protected.append(offer_id)
                Offer.objects.filter(pk=offer_id).update(
                    status=Offer.Status.INACTIVE,
                    removed_by_platform=True,
                    removed_at=now,
                    updated_at=now,
                )

    restored = 0
    missing_revived = []
    for item in revived:
        prestate = item.get("prestate") or {}
        offer = Offer.objects.filter(pk=item.get("offer_id")).first()
        if offer is None:
            missing_revived.append(item.get("offer_id"))
            continue
        if apply:
            offer.status = prestate.get("status", Offer.Status.INACTIVE)
            offer.removed_at = _parse_dt(prestate.get("removed_at"))
            offer.removed_by_platform = bool(prestate.get("removed_by_platform"))
            offer.current_price = prestate.get("current_price") or offer.current_price
            offer.list_price = (
                prestate.get("list_price") if prestate.get("list_price") is not None else None
            )
            offer.cost_price = prestate.get("cost_price") or None
            offer.listed_at = _parse_dt(prestate.get("listed_at"))
            offer.save(
                update_fields=[
                    "status",
                    "removed_at",
                    "removed_by_platform",
                    "current_price",
                    "list_price",
                    "cost_price",
                    "listed_at",
                    "updated_at",
                ]
            )
        restored += 1

    return {
        "mode": "APPLY" if apply else "DRY_RUN",
        "created_offers": len(created_ids),
        "created_offers_present": len(existing_created),
        "revived_offers": len(revived),
        "deleted": deleted,
        "protected_kept_inactive": protected,
        "restored": restored,
        "missing_revived": missing_revived,
        "snapshot_entries": ledger.get("snapshot_entries", 0),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正回滚（默认 DRY_RUN）")
    args = parser.parse_args()

    ledger = load_ledger()
    summary = rollback(ledger, apply=args.apply)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    print(text)
    if args.apply:
        (OUT_DIR / "rollback_summary.json").write_text(text, encoding="utf-8")
        print(f"\n已回滚：{OUT_DIR / 'rollback_summary.json'}")
    else:
        print("\nDRY_RUN：未写库。确认后加 --apply。")


if __name__ == "__main__":
    main()
