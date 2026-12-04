"""自营 Offer 成本置空后的复核（2026-12-04，只读）。

复核两件事：

1. ``merchant_id == SELF_OPERATED_MERCHANT_ID AND cost_price IS NOT NULL`` == 0；
2. **非自营 Offer 的成本一条未变**——与 ``backup_before.json`` 里 apply 前记下的
   基线（条数 / 金额合计 / ``id:cost`` 的 sha256）逐项比对。

用法（backend/ 目录下）::

    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/verify_after.py
"""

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

from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
BACKUP_PATH = os.path.join(HERE, "backup_before.json")


def main() -> int:
    db = settings.DATABASES["default"]
    print(f"DB name={db.get('NAME')} host={db.get('HOST')} port={db.get('PORT')}")

    self_with_cost = Offer.objects.filter(
        merchant_id=SELF_OPERATED_MERCHANT_ID, cost_price__isnull=False
    ).count()
    self_total = Offer.objects.filter(merchant_id=SELF_OPERATED_MERCHANT_ID).count()
    print(f"自营 Offer 总数 {self_total}；cost_price IS NOT NULL = {self_with_cost}")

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
    now = {"count": count, "sum": str(total), "sha256": digest.hexdigest()}

    result = {"self_with_cost": self_with_cost, "non_self_now": now, "checks": []}
    ok = True

    check1 = self_with_cost == 0
    ok = ok and check1
    result["checks"].append({"name": "self_cost_all_null", "pass": check1})

    if os.path.exists(BACKUP_PATH):
        with open(BACKUP_PATH, encoding="utf-8") as fh:
            payload = json.load(fh)
        baseline = payload.get("non_self_baseline") or {}
        check2 = (
            baseline.get("count") == now["count"]
            and baseline.get("sum") == now["sum"]
            and baseline.get("sha256") == now["sha256"]
        )
        result["backup_affected_count"] = payload.get("affected_count")
        result["non_self_baseline"] = baseline
        print(
            "非自营基线（apply 前）: count={count} sum={sum} sha256={sha256}".format(**baseline)
            if baseline
            else "备份里没有 non_self_baseline"
        )
        print(f"非自营现状        : count={now['count']} sum={now['sum']} sha256={now['sha256']}")
        ok = ok and check2
        result["checks"].append({"name": "non_self_cost_unchanged", "pass": check2})
    else:
        print(f"警告：没有 {BACKUP_PATH}，跳过「非自营成本未变」的比对")
        result["checks"].append({"name": "non_self_cost_unchanged", "pass": None})

    result["ok"] = ok
    out = os.path.join(HERE, "verify_after.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print(("VERIFY OK" if ok else "VERIFY FAILED") + f" -> {out}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
