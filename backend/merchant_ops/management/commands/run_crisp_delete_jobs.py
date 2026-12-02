"""执行 Crisp 删除事件队列（迭代07 第九章 S-32/S-33 P0）。

webhook 只入队（``CrispDeleteJob``），本命令负责延迟窗口到期后的**物理删除**：

- 取 ``status in (PENDING, FAILED)`` 且 ``scheduled_at <= now`` 且 ``attempts < 3`` 的
  job，按 ``scheduled_at`` 升序，``--limit`` 条（默认 50）；
- 执行前再查一次熔断（文档 9.8）：某类事件在本轮到期量超阈值（会话 3 / 消息 20）→
  整批标 ``HELD`` 转人工，**一条都不删**（积压时一次性删爆是不可逆事故）；
- 每条调 ``crisp_delete_sync.handle_event``：成功 → ``DONE`` + ``result_action``；
  失败 → ``FAILED`` + ``attempts+1`` + ``last_error``（满 3 次不再重试）；
- 末尾输出 JSON 汇总（``processed`` / ``done`` / ``failed`` / ``held`` / ``skipped``）。

用法::

    python manage.py run_crisp_delete_jobs [--limit 50] [--event session:removed]
                                          [--dry-run]

建议常驻循环每 5 秒跑一次（``--quiet``）：``systemd`` 里
``while true; do python manage.py run_crisp_delete_jobs --quiet; sleep 5; done``。
单次 cron（``* * * * *``）也幂等，但最坏要给删除多等 60 秒。
"""

import json
import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from merchant_ops import crisp_delete_sync
from merchant_ops.models import CrispDeleteJob

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "执行到期的 Crisp 删除事件队列（webhook 只入队，删除在这里发生）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit", type=int, default=50, help="本次最多处理多少条 job（默认 50）"
        )
        parser.add_argument(
            "--event", default="", help="只处理指定事件（session:removed / message:removed）"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="只列出到期 job，不执行、不改状态"
        )
        parser.add_argument(
            "--quiet",
            action="store_true",
            help="没有到期任务时什么都不输出（给常驻循环用，避免每 5 秒刷一行日志）",
        )

    # ------------------------------------------------------------------
    def handle(self, *args, **options):
        limit = max(int(options["limit"]), 1)
        self.quiet = bool(options.get("quiet"))
        event_filter = str(options["event"] or "").strip()
        dry_run = bool(options["dry_run"])
        now = timezone.now()

        jobs = list(self._due_queryset(now, event_filter)[:limit])
        summary = {
            "processed": 0,
            "done": 0,
            "failed": 0,
            "held": 0,
            "skipped": 0,
            "dry_run": dry_run,
            "jobs": [],
        }
        if not jobs:
            self._write(summary)
            return

        if dry_run:
            summary["jobs"] = [self._row(job) for job in jobs]
            self._write(summary)
            return

        if not crisp_delete_sync.delete_sync_enabled():
            # 总开关关闭：不执行、不删除，只把到期 job 标 SKIPPED（保持「只记录不删除」）。
            for job in jobs:
                job.status = CrispDeleteJob.Status.SKIPPED
                job.last_error = "delete sync disabled"
                job.save(update_fields=["status", "last_error"])
                summary["skipped"] += 1
                summary["jobs"].append(self._row(job))
            self._write(summary)
            return

        # ---- 执行前熔断复查（防积压一次性删爆） ----
        held_events = {}
        for event in sorted({job.event for job in jobs}):
            due = self._due_queryset(now, event).count()
            if due > crisp_delete_sync.circuit_limit(event):
                held_events[event] = due

        if held_events:
            for event, due in held_events.items():
                self.stderr.write(
                    f"circuit open for {event}: {due} due jobs "
                    f"(limit {crisp_delete_sync.circuit_limit(event)}) → held"
                )
                crisp_delete_sync.bump_metric(crisp_delete_sync.METRIC_CIRCUIT_OPEN)
                logger.error(
                    "crisp delete circuit open",
                    extra={
                        "event": "crisp_delete_circuit_open",
                        "crisp_event": event,
                        "due": due,
                        "limit": crisp_delete_sync.circuit_limit(event),
                    },
                )
                for job in self._due_queryset(now, event):
                    job.status = CrispDeleteJob.Status.HELD
                    job.last_error = f"circuit open: {due} due jobs in window"
                    job.result_action = "circuit_open"
                    job.save(update_fields=["status", "last_error", "result_action"])
                    summary["held"] += 1
                    summary["jobs"].append(self._row(job))

        for job in jobs:
            if job.event in held_events:
                continue
            summary["processed"] += 1
            result = crisp_delete_sync.execute_job(job)
            if job.status == CrispDeleteJob.Status.DONE:
                summary["done"] += 1
            else:
                summary["failed"] += 1
            summary["jobs"].append(self._row(job, result=result))

        self._write(summary)

    # ------------------------------------------------------------------
    @staticmethod
    def _due_queryset(now, event_filter: str):
        queryset = CrispDeleteJob.objects.filter(
            status__in=[CrispDeleteJob.Status.PENDING, CrispDeleteJob.Status.FAILED],
            attempts__lt=crisp_delete_sync.MAX_JOB_ATTEMPTS,
            scheduled_at__lte=now,
        ).order_by("scheduled_at", "pk")
        if event_filter:
            queryset = queryset.filter(event=event_filter)
        return queryset

    @staticmethod
    def _row(job: CrispDeleteJob, result: dict | None = None) -> dict:
        row = {
            "id": job.pk,
            "event": job.event,
            "status": job.status,
            "attempts": job.attempts,
            "action": job.result_action,
        }
        if result is not None:
            row["deleted"] = bool(result.get("deleted"))
            row["reason"] = str(result.get("reason") or "")
        return row

    def _write(self, summary: dict) -> None:
        # --quiet：真的什么都没发生（无到期、无失败、无熔断、无跳过）就不写，
        # 否则常驻循环每 5 秒一行会淹掉真正的删除记录。
        if (
            getattr(self, "quiet", False)
            and not summary.get("processed")
            and not summary.get("failed")
            and not summary.get("held")
            and not summary.get("skipped")
        ):
            return
        self.stdout.write(json.dumps(summary, ensure_ascii=False))
