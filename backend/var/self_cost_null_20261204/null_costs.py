"""自营（平台）Offer 成本置空执行脚本（2026-12-04；默认 DRY_RUN）。

用户口径（2026-12-04）：零售价 = 平台统一售价；商家 Offer 成本 =
``ceil(该 SKU 零售价 × (1 − 商家折扣率))``；**自营（平台）报价的成本恒为 NULL**
——平台实际成本内部核算，不进系统。

本脚本把 ``merchant_id == SELF_OPERATED_MERCHANT_ID`` 的 Offer（含非 ACTIVE）
里 ``cost_price IS NOT NULL`` 的行置 NULL。**只动这批行**：非自营 Offer 一条不改
（apply 前把它们算成基线写进 ``backup_before.json``，供 ``verify_after.py`` 复核）。

安全设计：
- 默认 DRY_RUN，只统计/打印，不写库；``--apply`` 才写。
- ``--apply`` 前把**所有将被置空的行**（id, public_id, cost_price）与**非自营
  成本基线**（条数 / 金额合计 / ``id:cost`` 的 sha256）写进 ``backup_before.json``；
  ``--rollback`` 按它还原自营成本。
- 每 500 行一个事务；只更新 ``cost_price IS NOT NULL`` 的行（幂等，第二轮 0 行）。
- 打印连接的数据库（name/host/port），**只用于 dev**。

用法（backend/ 目录下）::

    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/null_costs.py            # DRY_RUN
    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/null_costs.py --apply    # 写库
    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/null_costs.py --rollback # 还原
"""

import argparse
import hashlib
import json
import os
import sys
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402
from django.utils import timezone  # noqa: E402

from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BACKUP_PATH = os.path.join(HERE, "backup_before.json")
BATCH_SIZE = 500


def _db_banner() -> str:
    db = settings.DATABASES["default"]
    return f"DB name={db.get('NAME')} host={db.get('HOST')} port={db.get('PORT')}"


def _self_targets():
    return Offer.objects.filter(
        merchant_id=SELF_OPERATED_MERCHANT_ID, cost_price__isnull=False
    ).order_by("pk")


def _non_self_baseline() -> dict:
    """非自营 Offer 成本基线：条数 + 金额合计 + ``id:cost`` 的 sha256。

    成本置空只应影响自营行；基线一致即证明非自营一条未变。
    """

    digest = hashlib.sha256()
    count = 0
    total = Decimal("0")
    for pk, cost in (
        Offer.objects.exclude(merchant_id=SELF_OPERATED_MERCHANT_ID)
        .filter(cost_price__isnull=False)
        .order_by("pk")
        .values_list("pk", "cost_price")
        .iterator(chunk_size=2000)
    ):
        count += 1
        total += Decimal(str(cost))
        digest.update(f"{pk}:{cost}\n".encode("utf-8"))
    return {"count": count, "sum": str(total), "sha256": digest.hexdigest()}


def _write_backup(rows, baseline) -> str:
    payload = {
        "generated_at": timezone.now().isoformat(),
        "db": _db_banner(),
        "self_operated_merchant_id": SELF_OPERATED_MERCHANT_ID,
        "affected_count": len(rows),
        "rows": rows,
        "non_self_baseline": baseline,
    }
    with open(BACKUP_PATH, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    return BACKUP_PATH


def do_apply(rows, baseline) -> int:
    path = _write_backup(rows, baseline)
    print(f"已备份 {len(rows)} 行待置空的自营成本 -> {path}")

    updated = 0
    for start in range(0, len(rows), BATCH_SIZE):
        batch = rows[start : start + BATCH_SIZE]
        ids = [row["id"] for row in batch]
        with transaction.atomic():
            updated += Offer.objects.filter(
                pk__in=ids, cost_price__isnull=False
            ).update(cost_price=None, updated_at=timezone.now())
        print(f"  batch {start // BATCH_SIZE + 1}: {len(ids)} 行 -> 已置空 {updated} 行")
    remaining = _self_targets().count()
    print(f"写入完成：更新 {updated} 行；剩余自营有成本行 {remaining}（应为 0）")
    return updated


def do_rollback(rows) -> int:
    restored = 0
    for start in range(0, len(rows), BATCH_SIZE):
        batch = rows[start : start + BATCH_SIZE]
        with transaction.atomic():
            for row in batch:
                restored += Offer.objects.filter(pk=row["id"], cost_price__isnull=True).update(
                    cost_price=Decimal(row["cost_price"]), updated_at=timezone.now()
                )
    print(f"回滚完成：还原 {restored} 行自营成本（只填回仍为 NULL 的行）")
    return restored


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写库（置 NULL）")
    parser.add_argument("--rollback", action="store_true", help="按 backup_before.json 还原")
    options = parser.parse_args()

    print(_db_banner())

    if options.rollback:
        if not os.path.exists(BACKUP_PATH):
            print(f"找不到备份 {BACKUP_PATH}，无法回滚。")
            return 2
        with open(BACKUP_PATH, encoding="utf-8") as fh:
            payload = json.load(fh)
        do_rollback(payload["rows"])
        return 0

    rows = [
        {"id": pk, "offer_public_id": str(public_id), "cost_price": str(cost)}
        for pk, public_id, cost in _self_targets().values_list("pk", "public_id", "cost_price")
    ]
    print(f"自营 Offer cost_price IS NOT NULL: {len(rows)} 行")

    if not options.apply:
        for row in rows[:5]:
            print(f"  WILL-NULL id={row['id']} cost={row['cost_price']}")
        print("DRY_RUN：未写库（加 --apply 执行）")
        return 0

    baseline = _non_self_baseline()
    print(
        "非自营成本基线: count={count} sum={sum} sha256={sha256}".format(**baseline)
    )
    do_apply(rows, baseline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
