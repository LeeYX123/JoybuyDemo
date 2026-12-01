"""Crisp 镜像只读诊断（2026-12-01 产线排查）。

产线反馈：商家给 Crisp 系统客服发消息后，Crisp 收件箱（Inbox）会话列表里看不到。
本命令**只读**：只查库、不做任何写入、不发任何 HTTP（本地 dev 也不会真连 Crisp），
把「本地侧镜像链路」的事实摊开，供对号入座：

- Crisp 配置是否齐备（``is_configured()``；只显示标识与布尔位，绝不打印密钥）；
- 商家的 ``SupportConversation(PLATFORM_SUPPORT)`` 数量与 ``thread_key``，
  以及 ``CrispMirrorSession`` 里的 Crisp 会话映射；
- 最近 N 条 ``SupportMessage``（发送方、是否有文字/几张图、创建时间）；
- 每条消息对应的 ``CrispMirrorLog`` 投递记录（``message_id`` 可能是
  ``{pk}`` 或 ``{pk}:img:{n}``，status/attempts/error/updated_at）；
- 结论提示：全部 sent → 问题在 Crisp Inbox 展示/筛选；failed → 看.error；
  skipped → 产线 .env 未配置 Crisp；纯图片消息 → 列表预览可能不显示纯附件。

用法::

    python manage.py crisp_mirror_status --merchant JYMGQMWOWYVK3 [--limit 10]

输出末尾有一段 ``--- JSON ---``，机器可解析，方便产线直接粘贴回传。
"""

import json

from django.core.management.base import BaseCommand, CommandError

from merchant_ops import crisp_mirror
from merchant_ops.models import (
    CrispMirrorLog,
    CrispMirrorSession,
    SupportConversation,
    SupportMessage,
)
from merchants.models import Merchant

# 消息级聚合口径：数值越大越严重（取最差状态作为该消息的整体状态）。
# CrispMirrorLog.Status 没有 ``duplicate``（duplicate 只出现在 mirror_message 的
# 返回值里、不落库），所以这里不需要它。
_STATUS_SEVERITY = {
    CrispMirrorLog.Status.FAILED: 5,
    CrispMirrorLog.Status.PENDING: 4,
    CrispMirrorLog.Status.SKIPPED: 3,
    CrispMirrorLog.Status.SENT: 1,
}
NO_LOG = "no_log"


class Command(BaseCommand):
    help = (
        "只读诊断：商家 ↔ 平台客服消息的 Crisp 镜像状态"
        "（配置 / 会话映射 / 最近消息 / 投递记录 / 结论提示），不发任何请求"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--merchant", required=True, help="商家 public_id（JYM 开头），如 JYMGQMWOWYVK3"
        )
        parser.add_argument(
            "--limit", type=int, default=10, help="展示最近的 SupportMessage 条数（默认 10）"
        )

    def handle(self, *args, **options):
        merchant_id = str(options["merchant"]).strip()
        limit = max(int(options["limit"]), 1)

        merchant = Merchant.objects.filter(public_id=merchant_id).first()
        if merchant is None:
            raise CommandError(f"商家不存在：public_id={merchant_id!r}")

        config = crisp_mirror.crisp_config()
        configured = crisp_mirror.is_configured()

        conversations = list(
            SupportConversation.objects.filter(
                merchant=merchant, kind=SupportConversation.Kind.PLATFORM_SUPPORT
            ).order_by("-last_message_at", "-pk")
        )
        thread_keys = [crisp_mirror.thread_key_for_conversation(c) for c in conversations]
        sessions = {
            s.thread_key: s.session_id
            for s in CrispMirrorSession.objects.filter(thread_key__in=thread_keys)
        }
        # 全量投递记录按状态聚合（不只最近 N 条，便于看整体健康度）。
        all_logs = list(CrispMirrorLog.objects.filter(thread_key__in=thread_keys))
        status_totals: dict[str, int] = {}
        for log in all_logs:
            status_totals[log.status] = status_totals.get(log.status, 0) + 1

        messages = list(
            SupportMessage.objects.filter(conversation__in=conversations)
            .order_by("-created_at", "-pk")[:limit]
        )
        message_rows, pure_image_sent = [], []
        for message in messages:
            prefix = str(message.pk)
            related = [
                log
                for log in all_logs
                if log.message_id == prefix or log.message_id.startswith(f"{prefix}:img:")
            ]
            parts = sorted(related, key=lambda item: item.message_id)
            aggregate = self._aggregate(parts)
            row = {
                "pk": message.pk,
                "conversation_id": str(message.conversation_id),
                "sender": message.sender,
                "text_present": bool((message.text or "").strip()),
                "image_count": len(message.images or []),
                "source": message.source,
                "created_at": message.created_at.isoformat(),
                "mirror_status": aggregate,
                "parts": [
                    {
                        "message_id": log.message_id,
                        "status": log.status,
                        "attempts": log.attempts,
                        # 成功的 file 消息若降级过，降级原因也写在 error 列。
                        "error": log.error or "",
                        "updated_at": log.updated_at.isoformat(),
                    }
                    for log in parts
                ],
            }
            message_rows.append(row)
            # 纯图片（无文字、只有 file 投递单元）且都 sent：Inbox 列表预览可能为空。
            if (
                not row["text_present"]
                and row["image_count"] > 0
                and parts
                and all(log.status == CrispMirrorLog.Status.SENT for log in parts)
            ):
                pure_image_sent.append(row["pk"])

        conclusions = self._conclusions(
            configured, conversations, status_totals, message_rows, pure_image_sent
        )

        report = {
            "merchant": {
                "public_id": merchant.public_id,
                "display_name": merchant.display_name,
            },
            "crisp": {
                "is_configured": configured,
                "website_id_present": bool(config["website_id"]),
                "website_id": config["website_id"] or "",
                "has_website_token": bool(config["website_token"]),
                "has_plugin_token": bool(config["plugin_id"] and config["plugin_token"]),
                "has_api_token": bool(config["api_token_id"] and config["api_token_key"]),
                "api_tier": config["api_tier"],
            },
            "conversations": [
                {
                    "public_id": str(c.public_id),
                    "state": c.state,
                    "thread_key": key,
                    "crisp_session_id": sessions.get(key, ""),
                    "last_message_at": c.last_message_at.isoformat() if c.last_message_at else None,
                }
                for c, key in zip(conversations, thread_keys)
            ],
            "mirror_log_status_totals": status_totals,
            "messages": message_rows,
            "conclusions": conclusions,
        }

        self._write_human(
            merchant, configured, config, conversations, sessions,
            status_totals, message_rows, pure_image_sent, conclusions,
        )
        self.stdout.write("--- JSON ---")
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _aggregate(parts) -> str:
        """一条消息的所有投递单元取最差状态；没有任何记录 → no_log。"""

        if not parts:
            return NO_LOG
        worst = max(parts, key=lambda item: _STATUS_SEVERITY.get(item.status, 0))
        return worst.status

    def _write_human(
        self, merchant, configured, config, conversations, sessions,
        status_totals, message_rows, pure_image_sent, conclusions,
    ) -> None:
        self.stdout.write("== Crisp 镜像只读诊断 ==")
        self.stdout.write(f"商家: {merchant.public_id}（{merchant.display_name}）")

        self.stdout.write("[Crisp 配置]")
        self.stdout.write(f"  is_configured: {configured}")
        self.stdout.write(f"  CRISP_WEBSITE_ID: {config['website_id'] or '(empty)'}")
        self.stdout.write(
            "  凭据: "
            f"api_token={'set' if config['api_token_id'] and config['api_token_key'] else '(empty)'} "
            f"website_token={'set' if config['website_token'] else '(empty)'} "
            f"plugin_token={'set' if config['plugin_id'] and config['plugin_token'] else '(empty)'} "
            f"tier={config['api_tier']}"
        )

        self.stdout.write(f"[平台客服会话 PLATFORM_SUPPORT] 共 {len(conversations)} 条")
        for conversation in conversations:
            key = crisp_mirror.thread_key_for_conversation(conversation)
            session_id = sessions.get(key)
            note = f"Crisp session_id={session_id}" if session_id else "未映射（从未成功建会话）"
            self.stdout.write(f"  thread_key={key} state={conversation.state} → {note}")

        self.stdout.write(f"[最近 {len(message_rows)} 条消息]（全量投递记录状态统计: {status_totals or '无记录'}）")
        for row in message_rows:
            images = f"+{row['image_count']}图" if row["image_count"] else ""
            text = "有文字" if row["text_present"] else "无文字"
            self.stdout.write(
                f"  #{row['pk']} {row['sender']} {text}{images} {row['created_at']} "
                f"镜像={row['mirror_status']}"
            )
            for part in row["parts"]:
                self.stdout.write(
                    f"    ├ {part['message_id']} status={part['status']} "
                    f"attempts={part['attempts']} updated={part['updated_at']}"
                )
                if part["error"]:
                    self.stdout.write(f"    │ error: {part['error']}")

        if pure_image_sent:
            self.stdout.write(
                f"[纯图片消息] {', '.join(f'#{pk}' for pk in pure_image_sent)} "
                "已全部 sent 且无文字（见结论）"
            )

        self.stdout.write("[结论提示]")
        for line in conclusions:
            self.stdout.write(f"  - {line}")

    def _conclusions(
        self, configured, conversations, status_totals, message_rows, pure_image_sent
    ) -> list[str]:
        lines: list[str] = []

        if not configured:
            lines.append(
                "skipped：Crisp 未配置（缺 website_id 或任一凭据）→ 镜像整链路 skipped，"
                "产线 .env 未配置 Crisp。补齐 CRISP_WEBSITE_ID + 凭据后 FAILED/SKIPPED 记录会自动重试。"
            )
        if not conversations:
            lines.append(
                "该商家没有任何 PLATFORM_SUPPORT 会话：消息可能落在了 BUYER 会话（kind 不符）"
                "或根本没落库 → 先核对商家端发送接口与消息表。"
            )
            return lines
        if not message_rows:
            lines.append("PLATFORM_SUPPORT 会话存在但没有任何消息 → 核对发送接口是否真的写库成功。")
            return lines

        totals = status_totals or {}
        has_failed = totals.get(CrispMirrorLog.Status.FAILED, 0) > 0 or any(
            row["mirror_status"] == CrispMirrorLog.Status.FAILED for row in message_rows
        )
        has_skipped = totals.get(CrispMirrorLog.Status.SKIPPED, 0) > 0 or any(
            row["mirror_status"] == CrispMirrorLog.Status.SKIPPED for row in message_rows
        )
        has_pending = totals.get(CrispMirrorLog.Status.PENDING, 0) > 0
        has_no_log = any(row["mirror_status"] == NO_LOG for row in message_rows)
        only_sent = totals and set(totals) == {CrispMirrorLog.Status.SENT}

        if has_failed:
            lines.append(
                "failed：存在投递失败记录，看上方 error 原文。常见原因："
                "① HTTP 429/配额用尽（website tier 每日 10,000 次、plugin tier 每日 5,000 次）；"
                "② 401/403 token 失效或 scope 权限不足（error body 会带 reason）；"
                "③ Crisp 会话被 blocked/删除导致 404；④ 网络出口不通。"
                "FAILED 记录在故障恢复后可由重试补发。"
            )
        if has_skipped:
            lines.append(
                "skipped：存在 skipped 投递记录 → 产线 .env 未配置 Crisp（当时），"
                "配置补齐后下次发送会自动重试这些消息。"
            )
        if has_pending:
            lines.append("pending：存在从未投递过的记录（进程在投递前中断？）→ 检查应用日志 crisp_mirror_*。")
        if has_no_log:
            lines.append(
                "no_log：部分消息完全没有投递记录 → 消息可能为空内容（无文字也无图，"
                "mirror_message 静默跳过且不落日志），或发送时 sender/kind 不满足镜像条件。"
            )
        if only_sent:
            lines.append(
                "全部 sent：Crisp 侧已收到本商家全部消息 → 问题不在镜像链路，"
                "而在 Crisp Inbox 的展示/筛选（如会话被标记 Resolved、未分配过滤器、"
                "segments/标签筛选、或客服账号的收件箱视图），请产线在 Crisp 后台直接搜会话标题。"
            )
        if pure_image_sent:
            lines.append(
                f"纯图片消息（{', '.join(f'#{pk}' for pk in pure_image_sent)}）只投了 type=file、无 text 兜底："
                "Crisp 列表预览可能不显示纯附件，会话看起来像没有新消息，属产品行为；"
                "如需列表可读预览，应给纯图片消息补一条 text 兜底。"
            )
        if not lines:
            lines.append("未发现明确异常，请结合上方 JSON 与 Crisp 后台实际会话比对。")
        return lines
