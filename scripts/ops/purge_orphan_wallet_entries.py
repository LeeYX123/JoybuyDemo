"""清理「无上游单据」的孤儿资金流水（管理端显示「—」的那些）。

判定复用 `merchant_ops.views_finance._ledger_status`：`status_source == "NONE"` 表示
找不到上游单据。**余额调整（ADJUSTMENT）默认不删**——它本来就没有上游单据，
是一条真实的资金调整记录，不是脏数据（需要删时加 `--include-adjustment`）。

用法::

    python scripts/ops/purge_orphan_wallet_entries.py                 # 预演
    python scripts/ops/purge_orphan_wallet_entries.py --apply         # 真删（先写备份）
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
    parser = argparse.ArgumentParser(description="删除无上游单据的孤儿资金流水")
    parser.add_argument("--apply", action="store_true", help="真正删除（默认预演）")
    parser.add_argument("--include-adjustment", action="store_true", help="连余额调整一起删")
    parser.add_argument(
        "--backup",
        default="var/ops_purge_wallet_backup.json",
        help="删除前快照 JSON",
    )
    args = parser.parse_args()

    _bootstrap()

    from django.db import transaction

    from merchant_ops.models import MerchantWalletEntry

    def is_orphan(entry) -> bool:
        """与 views_finance._ledger_status 的判定保持一致（不 import，兼容旧版本代码）。"""

        kind = entry.kind
        if kind == MerchantWalletEntry.Kind.WITHDRAWAL:
            return entry.withdrawal_id is None
        if kind in {
            MerchantWalletEntry.Kind.ORDER_SHIPPING,
            MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
        }:
            return entry.order_id is None
        if kind == MerchantWalletEntry.Kind.REFERRAL_COMMISSION:
            return not list(entry.referral_commissions.all())
        # RECHARGE 本身就是单据；ADJUSTMENT 由 --include-adjustment 控制
        return False

    candidates = []
    for entry in MerchantWalletEntry.objects.select_related(
        "merchant", "order", "withdrawal"
    ).prefetch_related("referral_commissions", "finance_nodes"):
        if not is_orphan(entry):
            continue
        if entry.kind == MerchantWalletEntry.Kind.ADJUSTMENT and not args.include_adjustment:
            continue
        candidates.append(entry)

    snapshot = [
        {
            "id": entry.pk,
            "public_id": str(entry.public_id),
            "merchant": entry.merchant.display_name,
            "kind": entry.kind,
            "amount": str(entry.amount),
            "state": entry.state,
            "note": entry.note,
            "serial": entry.serial,
            "idempotency_key": entry.idempotency_key,
            "occurred_at": entry.occurred_at.isoformat(),
        }
        for entry in candidates
    ]

    backup = Path(args.backup)
    backup.parent.mkdir(parents=True, exist_ok=True)
    backup.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = {
        "candidates": len(candidates),
        "by_kind": {},
        "deleted": 0,
        "backup": str(backup),
        "dry_run": not args.apply,
        "skipped_adjustment": MerchantWalletEntry.objects.filter(
            kind=MerchantWalletEntry.Kind.ADJUSTMENT
        ).count()
        if not args.include_adjustment
        else 0,
    }
    for entry in candidates:
        summary["by_kind"][entry.kind] = summary["by_kind"].get(entry.kind, 0) + 1

    if args.apply and candidates:
        ids = [entry.pk for entry in candidates]
        with transaction.atomic():
            summary["deleted"] = MerchantWalletEntry.objects.filter(pk__in=ids).delete()[0]

    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
