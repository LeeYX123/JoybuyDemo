"""回滚 ``backfill_self_offers.py --apply`` 新建的自营 Offer（默认 DRY_RUN）。

只删 ``created_offers.json`` 里记录的、**本次**新建的 Offer（merchant_id=1）。
既有 Offer（包括本来就有/商家自己的）一律不动。

安全：
- 若某条 Offer 已被订单/库存预留引用（OrderItem / InventoryReservation 是
  PROTECT），删除会抛 ProtectedError → 该条改成 INACTIVE + removed_at，
  并在 summary 里列出（绝不强行改外键）。
- 回滚完成后同样刷新受影响 SPU 的搜索文档。
- 先 DRY_RUN 看数量；``--apply`` 才写库。

用法（在 backend/ 目录下）：
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/rollback_self_offers.py
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/rollback_self_offers.py --apply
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

from django.db import transaction  # noqa: E402
from django.db.models import ProtectedError  # noqa: E402
from django.utils import timezone  # noqa: E402
from django.utils.dateparse import parse_datetime  # noqa: E402

from catalog.models import Spu  # noqa: E402
from catalog.search_services import refresh_spu_search_documents  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

CREATED_PATH = OUT_DIR / "created_offers.json"
SUMMARY_PATH = OUT_DIR / "rollback_summary.json"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="真正写库（默认 DRY_RUN）")
    args = parser.parse_args()

    if not CREATED_PATH.exists():
        raise SystemExit(f"缺少 {CREATED_PATH}（先跑 backfill_self_offers.py --apply）")
    payload = json.loads(CREATED_PATH.read_text(encoding="utf-8"))
    created = payload.get("created", [])
    offer_ids = [row["offer_id"] for row in created]
    spu_ids = sorted({row["spu_id"] for row in created})

    rows = Offer.objects.filter(
        pk__in=offer_ids, merchant_id=SELF_OPERATED_MERCHANT_ID
    ).select_related("sku")
    print(
        json.dumps(
            {
                "mode": "APPLY" if args.apply else "DRY_RUN",
                "recorded_offers": len(offer_ids),
                "found_self_operated_offers": rows.count(),
                "affected_spus": len(spu_ids),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not args.apply:
        print("\nDRY_RUN：未写库。加 --apply 才删除。")
        return

    deleted = []
    deactivated = []
    restored = []
    revival_ids = {
        row["offer_id"] for row in created if row.get("action") == "REVIVED"
    }
    prestate_by_offer = {
        row["offer_id"]: row.get("prestate") or {}
        for row in created
        if row.get("action") == "REVIVED"
    }
    for offer in rows:
        if offer.pk in revival_ids:
            # 本次只是把既有行重新上架：还原 prestate，不删除。
            pre = prestate_by_offer.get(offer.pk, {})
            with transaction.atomic():
                Offer.objects.filter(pk=offer.pk).update(
                    status=pre.get("status", Offer.Status.INACTIVE),
                    removed_at=(
                        parse_datetime(pre["removed_at"]) if pre.get("removed_at") else None
                    ),
                    removed_by_platform=bool(pre.get("removed_by_platform", False)),
                    listed_at=(parse_datetime(pre["listed_at"]) if pre.get("listed_at") else None),
                    current_price=pre.get("current_price"),
                    list_price=pre.get("list_price"),
                    cost_price=pre.get("cost_price"),
                )
            restored.append(offer.pk)
            continue
        try:
            with transaction.atomic():
                offer_id = offer.pk
                offer.delete()
            deleted.append(offer_id)
        except ProtectedError:
            with transaction.atomic():
                Offer.objects.filter(pk=offer.pk).update(
                    status=Offer.Status.INACTIVE,
                    removed_at=timezone.now(),
                    removed_by_platform=False,
                )
            deactivated.append(offer.pk)

    refreshed = 0
    for spu in Spu.objects.filter(pk__in=spu_ids):
        refresh_spu_search_documents(spu)
        refreshed += 1

    summary = {
        "generated_at": timezone.now().isoformat(),
        "deleted": len(deleted),
        "restored_existing_offers": restored,
        "deactivated_due_to_references": deactivated,
        "spus_refreshed": refreshed,
    }
    SUMMARY_PATH.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"\n产物：{SUMMARY_PATH}")


if __name__ == "__main__":
    main()
