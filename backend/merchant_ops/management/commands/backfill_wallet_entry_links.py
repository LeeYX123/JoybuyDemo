"""回填资金流水的上游关联（2026-12-03）.

背景：管理端「资金流水」的状态必须显示**上游业务对象自己的状态词**（提现走
``MerchantWithdrawal.state``、订单回款/发货成本走 ``MerchantOrder.status``、
返佣走 ``ReferralCommission.state``）。历史上有一批流水在写入时没带 FK
（``order`` / ``withdrawal``），只能靠 ``idempotency_key`` 里的 public_id
反查上游，否则这一行只能显示「—」。

本命令只补 FK，不改金额、不改余额、不写新流水：

* ``ship:<MerchantOrder.public_id>`` / ``settle:<...>`` → 填 ``order``；
* ``withdrawal-reserve:<MerchantWithdrawal.public_id>`` /
  ``withdrawal-return:<...>`` → 填 ``withdrawal``；
* 其余（如 ``demo:referral:*``）无法确定上游，保持不动，统计里单列。

用法::

    python manage.py backfill_wallet_entry_links            # dry-run（默认）
    python manage.py backfill_wallet_entry_links --apply    # 写库
"""

from collections import Counter

from django.core.management.base import BaseCommand

from merchant_ops.models import MerchantWalletEntry, MerchantWithdrawal
from orders.models import MerchantOrder


class Command(BaseCommand):
    help = "按 idempotency_key 回填资金流水的 order / withdrawal 上游关联（默认 dry-run）"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="真正写库")

    def handle(self, *args, **options):
        apply_changes = bool(options["apply"])
        plans = []
        unresolved = []

        for entry in MerchantWalletEntry.objects.order_by("pk"):
            key = entry.idempotency_key or ""
            prefix, _, token = key.partition(":")
            if entry.kind in {
                MerchantWalletEntry.Kind.ORDER_SHIPPING,
                MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            }:
                if entry.order_id is not None or not token:
                    continue
                order = MerchantOrder.objects.filter(public_id=token).first()
                if order is None:
                    unresolved.append((entry, "order 不存在"))
                else:
                    plans.append((entry, "order", order))
            elif entry.kind == MerchantWalletEntry.Kind.WITHDRAWAL:
                if entry.withdrawal_id is not None or not token:
                    continue
                withdrawal = MerchantWithdrawal.objects.filter(public_id=token).first()
                if withdrawal is None:
                    unresolved.append((entry, "withdrawal 不存在"))
                else:
                    plans.append((entry, "withdrawal", withdrawal))
            elif prefix.startswith("demo"):
                unresolved.append((entry, "演示数据，无上游单据"))

        for entry, field, target in plans:
            self.stdout.write(
                f"WILL-LINK entry={entry.pk} kind={entry.kind} key={entry.idempotency_key} "
                f"-> {field}={target.public_id}"
            )
        for entry, reason in unresolved:
            self.stdout.write(
                self.style.WARNING(
                    f"SKIP entry={entry.pk} kind={entry.kind} key={entry.idempotency_key} ({reason})"
                )
            )

        if apply_changes and plans:
            for entry, field, target in plans:
                # 流水没有 updated_at（只有 occurred_at / created_at），只改 FK。
                MerchantWalletEntry.objects.filter(pk=entry.pk).update(**{field: target})
        self.stdout.write(
            self.style.SUCCESS(
                f"{'回填' if apply_changes else '待回填'} {len(plans)} 条，"
                f"跳过 {len(unresolved)} 条（无上游单据）"
                + ("" if apply_changes else "（dry-run，未写库）")
            )
        )
        # 回填后按上游状态分布（给汇报用的真实分布）
        distribution = Counter()
        for entry in MerchantWalletEntry.objects.select_related(
            "order", "withdrawal"
        ).prefetch_related("referral_commissions"):
            from merchant_ops.views_finance import _ledger_status

            code, label, _tone, source = _ledger_status(entry)
            distribution[f"{entry.kind}/{source}/{label}"] += 1
        for key, count in sorted(distribution.items()):
            self.stdout.write(f"  {key}: {count}")
