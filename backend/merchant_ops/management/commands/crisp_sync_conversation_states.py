"""把 Crisp Inbox 里「已有人回复但仍处于 pending」的会话推到 unresolved。

2026-12-03（用户实测）：Crisp 的 pending 会话在列表里是**浅蓝底**（官方文档原文
“Pending conversations use a light blue background”），含义是「访客还没收到过客服回复」。
我们的会话都由 API 建、消息也由 API 发，Crisp 不会自动推进状态，于是整列全是浅蓝。

镜像侧已改为「出站 operator 消息成功后即时 PATCH unresolved」，本命令负责**存量**收口：
- 只看 `state == pending` 的会话；
- 拉该会话的消息，**至少有一条 `from == operator`** 才推进（真没回过的不动，保持浅蓝=待回复）；
- 已 resolved / unresolved 的一律不碰。

用法::

    python manage.py crisp_sync_conversation_states            # 预演（只统计）
    python manage.py crisp_sync_conversation_states --apply     # 真正 PATCH
    python manage.py crisp_sync_conversation_states --apply --pages 5
"""

import json
import logging
import time

from django.core.management.base import BaseCommand

from merchant_ops import crisp_mirror

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "把已有人回复的 pending Crisp 会话推进到 unresolved（去掉列表浅蓝底）"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="真正 PATCH（默认只预演）")
        parser.add_argument("--pages", type=int, default=10, help="最多翻多少页会话（默认 10）")
        parser.add_argument("--sleep", type=float, default=0.05, help="每次请求间隔秒数（限流保护）")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        max_pages = max(int(options["pages"]), 1)
        gap = max(float(options["sleep"]), 0.0)

        if not crisp_mirror.is_configured():
            self.stdout.write("Crisp 未配置，跳过。")
            return

        website_id = crisp_mirror.crisp_config()["website_id"]
        summary = {
            "scanned": 0,
            "pending": 0,
            "has_operator_reply": 0,
            "patched": 0,
            "skipped_no_reply": 0,
            "failed": 0,
            "dry_run": not apply,
        }

        for page in range(1, max_pages + 1):
            try:
                payload = crisp_mirror._http_request(
                    "GET", f"/website/{website_id}/conversations/{page}", None
                )
            except Exception as exc:  # noqa: BLE001 - 拉列表失败就停，避免死循环
                self.stderr.write(f"list page {page} failed: {str(exc)[:160]}")
                break
            rows = payload.get("data") or []
            if not rows:
                break
            for row in rows:
                summary["scanned"] += 1
                if row.get("state") != "pending":
                    continue
                summary["pending"] += 1
                session_id = row.get("session_id") or ""
                if not session_id:
                    continue
                if gap:
                    time.sleep(gap)
                try:
                    messages = crisp_mirror._http_request(
                        "GET", f"/website/{website_id}/conversation/{session_id}/messages", None
                    ).get("data") or []
                except Exception:  # noqa: BLE001
                    summary["failed"] += 1
                    continue
                if not any((m or {}).get("from") == "operator" for m in messages):
                    summary["skipped_no_reply"] += 1
                    continue
                summary["has_operator_reply"] += 1
                if not apply:
                    continue
                if gap:
                    time.sleep(gap)
                try:
                    crisp_mirror._http_request(
                        "PATCH",
                        f"/website/{website_id}/conversation/{session_id}/state",
                        {"state": "unresolved"},
                    )
                    summary["patched"] += 1
                    logger.info(
                        "crisp conversation state synced",
                        extra={"event": "crisp_state_synced", "session_id": session_id},
                    )
                except Exception as exc:  # noqa: BLE001
                    summary["failed"] += 1
                    self.stderr.write(f"patch {session_id[:14]} failed: {str(exc)[:120]}")

        self.stdout.write(json.dumps(summary, ensure_ascii=False))
