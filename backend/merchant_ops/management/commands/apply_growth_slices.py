"""A-05 入账命令：把到点的曝光 / 关注分摊片写进商家指标（幂等）。

入账时刻本身带随机抖动（见 ``_schedule_with_jitter``），所以任务要**每分钟**跑一次，
这样商家端看到的增长才是「不规则的」，而不是固定节拍。用法::

    * * * * * cd /srv/joybuy/backend && ../.venv/bin/python manage.py apply_growth_slices

参数：
- ``--now``：仅测试 / 补算用，指定"当前时间"（ISO 8601，时区按平台时区解析）；
- ``--limit``：本轮每个活动最多处理多少片（默认不限）；
- ``--dry-run``：只统计「本应入账多少片 / 多少量」，不写库。

幂等：``GrowthSlice.applied`` 置位与商家指标累加在同一事务内提交，
且入口用 ``select_for_update`` 重读一次 `applied=False`；重跑不重复加。
"""

import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from merchant_ops.growth_services import apply_due_slices


class Command(BaseCommand):
    help = "把到点的 A-05 曝光/关注分摊片入账（幂等，可被 cron 反复执行）"

    def add_arguments(self, parser):
        parser.add_argument("--now", default="", help="模拟当前时间（ISO 8601），测试用")
        parser.add_argument("--limit", type=int, default=0, help="每个活动本轮最多处理片数")
        parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
        parser.add_argument("--json", action="store_true", help="以 JSON 输出（默认也是 JSON）")

    def handle(self, *args, **options):
        now = timezone.now()
        raw_now = (options.get("now") or "").strip()
        if raw_now:
            parsed = parse_datetime(raw_now)
            if parsed is None:
                raise CommandError("--now 需要 ISO 8601 时间，例如 2026-12-02T10:00:00+00:00")
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed)
            now = parsed
        limit = options.get("limit") or None
        stats = apply_due_slices(now=now, limit=limit, dry_run=bool(options.get("dry_run")))
        # 命令输出可直接被运维日志/测试解析。
        self.stdout.write(json.dumps(stats, ensure_ascii=False))
        return None
