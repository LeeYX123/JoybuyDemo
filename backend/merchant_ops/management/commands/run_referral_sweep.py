"""每月 1 日核算上月推荐返佣（docs/25-推荐返佣活动细则.md §4）。

状态机：ACCRUING（当月实时累计）→ PENDING_PAY（月末核算）→ PAID（发放）。
本命令只做第二步：把目标月的未发放记录按最新订单重算并置 PENDING_PAY，
**绝不直接入钱包**，也不改已 PAID 记录。重复执行幂等。

生产挂 cron（服务器时区，每月 1 日 00:00）::

    0 0 1 * * cd /srv/joybuy/backend && ../venv/bin/python manage.py run_referral_sweep

开发/补算可指定月份::

    manage.py run_referral_sweep --period 2026-11 --dry-run
"""

import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from merchant_ops.services import calculate_commissions, preview_commissions, previous_period


class Command(BaseCommand):
    help = "核算上一个自然月的推荐返佣（ACCRUING → PENDING_PAY，幂等，已发放不动）"

    def add_arguments(self, parser):
        parser.add_argument("--period", default="", help="核算月份 YYYY-MM（默认上月）")
        parser.add_argument("--now", default="", help="模拟当前时间（ISO 8601），测试用")
        parser.add_argument("--dry-run", action="store_true", help="只输出将核算的记录，不写库")

    def handle(self, *args, **options):
        now = timezone.now()
        raw_now = (options.get("now") or "").strip()
        if raw_now:
            parsed = parse_datetime(raw_now)
            if parsed is None:
                raise CommandError("--now 需要 ISO 8601 时间，例如 2026-12-01T00:00:00+00:00")
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed)
            now = parsed
        period = (options.get("period") or "").strip() or previous_period(now)
        if len(period) != 7 or period[4] != "-":
            raise CommandError("--period 格式必须为 YYYY-MM")

        if options.get("dry_run"):
            rows = preview_commissions(period)
            self.stdout.write(
                json.dumps(
                    {"period": period, "dry_run": True, "count": len(rows), "items": rows},
                    ensure_ascii=False,
                    default=str,
                )
            )
            return None

        commissions = calculate_commissions(period)
        self.stdout.write(
            json.dumps(
                {
                    "period": period,
                    "count": len(commissions),
                    "items": [
                        {
                            "id": str(row.public_id),
                            "referee": row.referral.referee.display_name,
                            "shipped_amount": str(row.shipped_amount),
                            "rate": str(row.rate),
                            "amount": str(row.amount),
                            "state": row.state,
                        }
                        for row in commissions
                    ],
                },
                ensure_ascii=False,
            )
        )
        return None
