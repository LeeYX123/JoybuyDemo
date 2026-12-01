"""``crisp_mirror_status`` 只读诊断命令的输出契约测试（2026-12-01）。

只锁两件事：命令在 sent / failed 两种样例数据下都不抛错，且输出末尾的
``--- JSON ---`` 段可被 ``json.loads`` 解析、结论提示对号入座。命令本身只读，
测试也只建数据不调 HTTP。
"""

import io
import json
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from merchant_ops import crisp_mirror
from merchant_ops.models import (
    CrispMirrorLog,
    CrispMirrorSession,
    SupportConversation,
    SupportMessage,
)
from merchants.models import Merchant

CONFIGURED = {
    "CRISP_WEBSITE_ID": "website-123",
    "CRISP_WEBSITE_TOKEN": "website-token",
    "CRISP_PLUGIN_ID": "",
    "CRISP_PLUGIN_TOKEN": "",
    "CRISP_API_TOKEN_ID": "",
    "CRISP_API_TOKEN_KEY": "",
    "CRISP_API_TIER": "website",
    "CRISP_MEDIA_PUBLIC_BASE_URL": "",
    "CRISP_MEDIA_ALLOW_LOCAL": False,
}


def parse_json_section(stdout_text: str) -> dict:
    """取 ``--- JSON ---`` 之后的机器可读段。"""

    marker = "--- JSON ---"
    assert marker in stdout_text, "输出缺少 --- JSON --- 分隔段"
    return json.loads(stdout_text[stdout_text.index(marker) + len(marker):])


class CrispMirrorStatusCommandTests(TestCase):
    def _setup(self):
        self.merchant = Merchant.objects.create(
            slug="crisp-status-shop",
            display_name="诊断测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCRSTAT01",
        )
        self.conversation = SupportConversation.objects.create(
            merchant=self.merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="客服中心",
        )
        self.message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="产线反馈看不到这条消息",
            images=["/media/uploads/photo.jpg"],
        )
        self.thread_key = f"merchant:{self.merchant.public_id}"
        self.session = CrispMirrorSession.objects.create(
            thread_key=self.thread_key, session_id="session-diag-1"
        )

    @override_settings(**CONFIGURED)
    def test_sent_sample_outputs_parseable_json_and_inbox_hint(self):
        self._setup()
        # 一条 text 单元 + 一条 img 单元，全部 sent（file 消息可带降级 note）。
        CrispMirrorLog.objects.create(
            thread_key=self.thread_key,
            message_id=str(self.message.pk),
            sender_kind=crisp_mirror.SENDER_MERCHANT_VISITOR,
            status=CrispMirrorLog.Status.SENT,
            attempts=1,
        )
        CrispMirrorLog.objects.create(
            thread_key=self.thread_key,
            message_id=f"{self.message.pk}:img:0",
            sender_kind=crisp_mirror.SENDER_MERCHANT_VISITOR,
            status=CrispMirrorLog.Status.SENT,
            attempts=1,
            error="",  # 公网可达时不降级，error 为空
        )

        out, _err = self._run()

        data = parse_json_section(out)
        self.assertTrue(data["crisp"]["is_configured"])
        self.assertEqual(data["merchant"]["public_id"], self.merchant.public_id)
        self.assertEqual(data["conversations"][0]["crisp_session_id"], "session-diag-1")
        self.assertEqual(len(data["messages"]), 1)
        row = data["messages"][0]
        self.assertEqual(row["mirror_status"], "sent")
        self.assertEqual(len(row["parts"]), 2)
        # 全部 sent + 有文字消息 → 结论指向 Inbox 展示/筛选，不指向镜像失败。
        conclusions = " ".join(data["conclusions"])
        self.assertIn("全部 sent", conclusions)
        self.assertIn("Crisp Inbox", conclusions)
        # 凭据绝不外泄：完整 token 值不能出现在输出里。
        self.assertNotIn("website-token", out)

    @override_settings(**CONFIGURED)
    def test_failed_sample_surfaces_error_and_hint(self):
        self._setup()
        CrispMirrorLog.objects.create(
            thread_key=self.thread_key,
            message_id=f"{self.message.pk}:img:0",
            sender_kind=crisp_mirror.SENDER_MERCHANT_VISITOR,
            status=CrispMirrorLog.Status.FAILED,
            attempts=2,
            error="POST /website/website-123/conversation/session-diag-1/message "
            "-> HTTP 403 body=quota exceeded",
            updated_at=timezone.now() + timedelta(seconds=1),
        )

        out, _err = self._run()

        data = parse_json_section(out)
        row = data["messages"][0]
        self.assertEqual(row["mirror_status"], "failed")
        self.assertIn("HTTP 403", row["parts"][0]["error"])
        self.assertIn("failed", data["mirror_log_status_totals"])
        conclusions = " ".join(data["conclusions"])
        self.assertIn("failed：", conclusions)
        self.assertIn("HTTP 403", out)  # error 原文必须出现在人类可读段
        self.assertIn("403 token", conclusions)

    def _run(self) -> tuple[str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0):
            call_command("crisp_mirror_status", "--merchant", self.merchant.public_id, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()
