"""S08 历史充值流水批量补单号（默认只报告，加 --apply 才写库）。

规则（本稿推荐口径，文档 04 §S08「若需要，需单独确认补号规则」）：
  - 只处理 ``kind = RECHARGE`` 且 ``serial`` 为空的行；
  - 按发生时间升序、按天分组编号：``RC + YYYYMMDD + 3 位当日序号``；
  - 已存在的单号不重编（唯一约束兜底）。

用法：
    python manage.py wallet_backfill_serials            # 只列出将要写入的单号
    python manage.py wallet_backfill_serials --apply    # 执行
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from merchant_ops.models import MerchantWalletEntry
from merchant_ops.services import next_recharge_serial


class Command(BaseCommand):
    help = "给历史充值流水补 RC 单号（默认 dry-run）。"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="真正写库")

    def handle(self, *args, **options):
        rows = list(
            MerchantWalletEntry.objects.filter(
                kind=MerchantWalletEntry.Kind.RECHARGE, serial__isnull=True
            ).order_by("occurred_at", "pk")
        )
        rows += list(
            MerchantWalletEntry.objects.filter(
                kind=MerchantWalletEntry.Kind.RECHARGE, serial=""
            ).order_by("occurred_at", "pk")
        )
        self.stdout.write(f"待补号充值流水 {len(rows)} 条")
        if not rows:
            return
        assignments = []
        for entry in rows:
            serial = next_recharge_serial(entry.occurred_at.date())
            # next_recharge_serial 只看库里的已有单号，同一批内要顺推一次。
            while any(serial == item[1] for item in assignments):
                prefix, tail = serial[:-3], serial[-3:]
                serial = f"{prefix}{int(tail) + 1:03d}"
            assignments.append((entry.pk, serial))
            self.stdout.write(
                f"  #{entry.pk} merchant={entry.merchant_id} "
                f"{entry.occurred_at:%Y-%m-%d %H:%M} → {serial}"
            )
        if not options["apply"]:
            self.stdout.write(self.style.WARNING("dry-run：未写库，确认后加 --apply 执行"))
            return
        with transaction.atomic():
            for pk, serial in assignments:
                MerchantWalletEntry.objects.filter(pk=pk).update(serial=serial)
        self.stdout.write(self.style.SUCCESS(f"已补号 {len(assignments)} 条"))
