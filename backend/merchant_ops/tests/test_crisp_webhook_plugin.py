"""迭代07 第九章（P0）：Crisp Plugin Hooks 验签 + 入队 + 后台删除。

与 ``test_crisp_delete_sync`` 的分工：那个文件验证「删除逻辑本身」是否正确，
这个文件验证 2026-12-02 新契约：

- ``POST /api/v1/webhooks/crisp`` 必须 **HMAC 验签**（``"[{ts};{body}]"``）且
  **只入队、绝不删除**（文档 9.3/9.4/9.11-2）；
- 错签 / 缺签 / 重放 / website 不匹配 → 一律 200（非 2xx 会让 Crisp 停投）；
- 去重（同一事件只入队一次）、总开关、熔断（60 秒内第 4 个会话删除 → HELD）；
- ``manage.py run_crisp_delete_jobs`` 到点执行 → 数据被删 + job DONE；
- ``message:removed`` 未映射会话时靠 ``crisp_fingerprint`` 兜底；都不中则不删 + 计数；
- 孤儿映射（有映射、无本地线程）删除时被顺手清掉且不报错。

全部 HTTP mock（``crisp_mirror._http_*``），绝不真连 Crisp。
"""

import hashlib
import hmac
import json
import time
import uuid
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from accounts_buyers.models import BuyerAccount
from merchant_ops import crisp_delete_sync, crisp_mirror
from merchant_ops.models import (
    CrispDeleteJob,
    CrispMirrorLog,
    CrispMirrorSession,
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatThread,
)
from merchants.models import Merchant

WEBHOOK_URL = "/api/v1/webhooks/crisp"
WEBSITE_ID = "4c57c1c5-7246-46d3-b9db-b925c93eee3b"
SECRET = "webhook-signing-secret-for-tests"

WEBHOOK_SETTINGS = {
    "CRISP_WEBSITE_ID": WEBSITE_ID,
    "CRISP_WEBSITE_TOKEN": "website-token",
    "CRISP_PLUGIN_ID": "",
    "CRISP_PLUGIN_TOKEN": "",
    "CRISP_API_TOKEN_ID": "",
    "CRISP_API_TOKEN_KEY": "",
    "CRISP_API_TIER": "website",
    "CHAT_WS_ENABLED": False,
    "CRISP_WEBHOOK_SECRET": SECRET,
    "CRISP_DELETE_SYNC_ENABLED": True,
    "CRISP_DELETE_DELAY_SECONDS": 0,
    "CRISP_DELETE_CIRCUIT_SESSION_PER_MIN": 3,
    "CRISP_DELETE_CIRCUIT_MESSAGE_PER_MIN": 20,
}


def _sign(raw: bytes, *, secret: str = SECRET, timestamp_ms=None) -> dict:
    stamp = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    message = f"[{stamp};{raw.decode('utf-8')}]"
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {"HTTP_X_CRISP_REQUEST_TIMESTAMP": stamp, "HTTP_X_CRISP_SIGNATURE": digest}


def session_removed(session_id: str) -> dict:
    return {
        "website_id": WEBSITE_ID,
        "event": "session:removed",
        "data": {"website_id": WEBSITE_ID, "session_id": session_id, "inbox_id": None},
        "timestamp": 1796218141211,
    }


def message_removed(session_id: str, fingerprint: int) -> dict:
    return {
        "website_id": WEBSITE_ID,
        "event": "message:removed",
        "data": {
            "fingerprint": fingerprint,
            "website_id": WEBSITE_ID,
            "session_id": session_id,
        },
        "timestamp": 1796218132948,
    }


@override_settings(**WEBHOOK_SETTINGS)
class CrispWebhookPluginTests(TestCase):
    def setUp(self):
        # 镜像 / meta 补写一律 mock：测试绝不真连 Crisp。
        for name, value in (
            ("_http_patch", {}),
            ("_http_get", {"data": {}}),
            ("_http_post", {}),
        ):
            patcher = mock.patch.object(crisp_mirror, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.merchant = Merchant.objects.create(
            slug="webhook-shop",
            display_name="验签测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCWH000001",
        )
        self.buyer = BuyerAccount(email="webhook-buyer@joybuy.test", display_name="小红")
        self.buyer.set_password("Buyer#2026pass")
        self.buyer.save()
        self.thread = MerchantChatThread.objects.create(
            buyer=self.buyer, merchant=self.merchant
        )
        self.thread_key = crisp_mirror.thread_key_for_merchant_chat(self.thread)
        self.session_id = "session_webhook_1"
        CrispMirrorSession.objects.create(
            thread_key=self.thread_key, session_id=self.session_id
        )

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def add_message(self, body: str = "hello", *, fingerprint=None):
        message = MerchantChatMessage.objects.create(
            thread=self.thread,
            sender_kind=MerchantChatMessage.SenderKind.BUYER,
            body=body,
            crisp_fingerprint=fingerprint,
        )
        CrispMirrorLog.objects.create(
            thread_key=self.thread_key,
            message_id=str(message.pk),
            sender_kind=MerchantChatMessage.SenderKind.BUYER,
            status=CrispMirrorLog.Status.SENT,
        )
        return message

    def post(self, payload: dict, *, secret: str = SECRET, timestamp_ms=None):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self.client.post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/json",
            **_sign(raw, secret=secret, timestamp_ms=timestamp_ms),
        )

    def run_jobs(self) -> dict:
        out = StringIO()
        call_command("run_crisp_delete_jobs", stdout=out)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def metric(self, name: str) -> int:
        return crisp_delete_sync.crisp_delete_metrics()[name]

    # ------------------------------------------------------------------
    # 1. 正确签名 → 200 且只入队
    # ------------------------------------------------------------------
    def test_valid_signature_returns_200_and_only_enqueues(self):
        self.add_message("A")

        response = self.post(session_removed(self.session_id))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["queued"])
        self.assertEqual(body["action"], "queued")

        job = CrispDeleteJob.objects.get()
        self.assertEqual(job.status, CrispDeleteJob.Status.PENDING)
        self.assertEqual(job.event, "session:removed")
        self.assertEqual(job.session_id, self.session_id)
        self.assertIsNone(job.fingerprint)
        self.assertEqual(job.dedupe_key, f"session:removed:{self.session_id}:")
        # 端点绝不删数据：消息 / 线程 / 映射都还在。
        self.assertTrue(MerchantChatMessage.objects.filter(thread=self.thread).exists())
        self.assertTrue(MerchantChatThread.objects.filter(pk=self.thread.pk).exists())
        self.assertTrue(CrispMirrorSession.objects.filter(thread_key=self.thread_key).exists())

    # ------------------------------------------------------------------
    # 2. 错签 / 缺签 → 200 + bad_signature，数据未动
    # ------------------------------------------------------------------
    def test_bad_or_missing_signature_is_dropped_with_200(self):
        message = self.add_message("A")

        wrong = self.post(session_removed(self.session_id), secret="not-the-secret")
        self.assertEqual(wrong.status_code, 200)
        self.assertEqual(wrong.json()["reason"], "bad_signature")

        raw = json.dumps(session_removed(self.session_id)).encode("utf-8")
        unsigned = self.client.post(
            WEBHOOK_URL, data=raw, content_type="application/json"
        )
        self.assertEqual(unsigned.status_code, 200)
        self.assertEqual(unsigned.json()["reason"], "missing_signature")

        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(MerchantChatMessage.objects.filter(pk=message.pk).exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    # ------------------------------------------------------------------
    # 2b. 过渡开关：无签名接受（Website Hooks 尚未切到 Plugin Hooks）
    # ------------------------------------------------------------------
    @override_settings(CRISP_ALLOW_UNSIGNED=True)
    def test_unsigned_is_accepted_when_transition_switch_on(self):
        self.add_message("A")
        raw = json.dumps(session_removed(self.session_id)).encode("utf-8")

        response = self.client.post(
            WEBHOOK_URL, data=raw, content_type="application/json"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["queued"])
        self.assertEqual(CrispDeleteJob.objects.count(), 1)
        # 只是「暂时接受未验签」：仍然只入队，不在请求里删数据。
        self.assertTrue(MerchantChatMessage.objects.filter(thread=self.thread).exists())

    @override_settings(CRISP_ALLOW_UNSIGNED=True)
    def test_transition_switch_never_accepts_bad_signature(self):
        self.add_message("A")

        response = self.post(session_removed(self.session_id), secret="wrong-secret")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "bad_signature")
        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    # ------------------------------------------------------------------
    # 3. 时间戳偏差 10 分钟 → stale_timestamp
    # ------------------------------------------------------------------
    def test_skewed_timestamp_is_stale(self):
        self.add_message("A")
        ten_minutes_ago = int((time.time() - 10 * 60) * 1000)

        response = self.post(session_removed(self.session_id), timestamp_ms=ten_minutes_ago)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "stale_timestamp")
        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    # ------------------------------------------------------------------
    # 4. website_id 不匹配 → 200 且不入队
    # ------------------------------------------------------------------
    def test_website_id_mismatch_is_not_enqueued(self):
        payload = session_removed(self.session_id)
        payload["website_id"] = "another-website"
        payload["data"]["website_id"] = "another-website"

        response = self.post(payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "website_id_mismatch")
        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    # ------------------------------------------------------------------
    # 5. 同一事件投递 3 次 → 只有 1 个 job
    # ------------------------------------------------------------------
    def test_repeat_delivery_queues_only_once(self):
        self.add_message("A")
        payload = session_removed(self.session_id)

        bodies = [self.post(payload).json() for _ in range(3)]

        self.assertTrue(bodies[0]["queued"])
        for body in bodies[1:]:
            self.assertEqual(body["action"], "duplicate")
            self.assertTrue(body.get("duplicate"))
            self.assertFalse(body["queued"])
        self.assertEqual(CrispDeleteJob.objects.count(), 1)

    # ------------------------------------------------------------------
    # 6. 熔断：60 秒内第 4 个 session:removed → HELD
    # ------------------------------------------------------------------
    def test_circuit_breaker_holds_fourth_session_delete(self):
        sessions = [f"session_bulk_{index}" for index in range(4)]
        for session_id in sessions:
            CrispMirrorSession.objects.create(
                thread_key=f"bp:{uuid.uuid4()}", session_id=session_id
            )

        bodies = [self.post(session_removed(session_id)).json() for session_id in sessions]

        self.assertEqual([body["action"] for body in bodies[:3]], ["queued"] * 3)
        self.assertEqual(bodies[3]["action"], "circuit_open")
        self.assertEqual(
            CrispDeleteJob.objects.filter(status=CrispDeleteJob.Status.HELD).count(), 1
        )
        # HELD 的 job 不会被命令执行（不删任何数据）。
        summary = self.run_jobs()
        self.assertEqual(summary["done"], 3)
        self.assertEqual(summary["held"], 0)
        self.assertEqual(
            CrispDeleteJob.objects.filter(status=CrispDeleteJob.Status.HELD).count(), 1
        )

    # ------------------------------------------------------------------
    # 7. 总开关关闭 → SKIPPED，且命令不删
    # ------------------------------------------------------------------
    @override_settings(CRISP_DELETE_SYNC_ENABLED=False)
    def test_disabled_switch_marks_job_skipped(self):
        message = self.add_message("A")

        response = self.post(session_removed(self.session_id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "skipped")
        self.assertEqual(
            CrispDeleteJob.objects.get().status, CrispDeleteJob.Status.SKIPPED
        )

        self.run_jobs()
        self.assertTrue(MerchantChatMessage.objects.filter(pk=message.pk).exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    # ------------------------------------------------------------------
    # 8. 执行命令：到点后数据被删、job DONE
    # ------------------------------------------------------------------
    def test_command_executes_due_job(self):
        self.add_message("A")
        self.add_message("B")
        self.assertTrue(self.post(session_removed(self.session_id)).json()["queued"])

        summary = self.run_jobs()

        self.assertEqual(summary["processed"], 1)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["failed"], 0)
        job = CrispDeleteJob.objects.get()
        self.assertEqual(job.status, CrispDeleteJob.Status.DONE)
        self.assertEqual(job.result_action, "deleted_session")
        self.assertIsNotNone(job.executed_at)
        self.assertFalse(MerchantChatMessage.objects.filter(thread_id=self.thread.pk).exists())
        self.assertFalse(MerchantChatThread.objects.filter(pk=self.thread.pk).exists())
        self.assertFalse(CrispMirrorSession.objects.filter(thread_key=self.thread_key).exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=self.thread_key).exists())

    # ------------------------------------------------------------------
    # 9. message:removed 未映射会话 → 靠 crisp_fingerprint 命中；都不中则不删 + 计数
    # ------------------------------------------------------------------
    def test_message_removed_falls_back_to_stored_fingerprint(self):
        fingerprint = 257528977407078
        message = self.add_message("回写命中", fingerprint=fingerprint)
        # 会话未知：本地没有这条 session 的映射（实测确有此类事件）。
        CrispMirrorSession.objects.all().delete()

        response = self.post(message_removed("session_unknown_9", fingerprint))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["queued"])

        summary = self.run_jobs()

        self.assertEqual(summary["done"], 1)
        self.assertFalse(MerchantChatMessage.objects.filter(pk=message.pk).exists())
        self.assertEqual(
            CrispDeleteJob.objects.get().result_action, "deleted_message"
        )

    def test_message_removed_unknown_fingerprint_is_not_deleted(self):
        message = self.add_message("不该被删")
        before = self.metric(crisp_delete_sync.METRIC_UNMAPPED_FINGERPRINT)
        CrispMirrorSession.objects.all().delete()

        self.post(message_removed("session_unknown_9", 123456789012345))
        summary = self.run_jobs()

        self.assertEqual(summary["done"], 1)
        self.assertEqual(CrispDeleteJob.objects.get().result_action, "unmapped_fingerprint")
        self.assertTrue(MerchantChatMessage.objects.filter(pk=message.pk).exists())
        self.assertEqual(
            self.metric(crisp_delete_sync.METRIC_UNMAPPED_FINGERPRINT), before + 1
        )

    # ------------------------------------------------------------------
    # 10. 孤儿映射（有映射、无本地线程）→ 清映射不报错
    # ------------------------------------------------------------------
    def test_orphan_mapping_is_purged_without_error(self):
        orphan_key = f"bp:{uuid.uuid4()}"
        CrispMirrorSession.objects.create(thread_key=orphan_key, session_id="session_orphan_1")
        CrispMirrorLog.objects.create(
            thread_key=orphan_key, message_id="1", sender_kind="buyer",
            status=CrispMirrorLog.Status.SENT,
        )

        self.assertTrue(self.post(session_removed("session_orphan_1")).json()["queued"])
        summary = self.run_jobs()

        self.assertEqual(summary["done"], 1)
        job = CrispDeleteJob.objects.get()
        self.assertEqual(job.status, CrispDeleteJob.Status.DONE)
        self.assertFalse(CrispMirrorSession.objects.filter(thread_key=orphan_key).exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=orphan_key).exists())

    # ------------------------------------------------------------------
    # 附加：报文形态（>32KB / 非 JSON / 非 POST）
    # ------------------------------------------------------------------
    def test_payload_too_large_is_dropped_with_200(self):
        payload = session_removed(self.session_id)
        payload["pad"] = "a" * (33 * 1024)
        raw = json.dumps(payload).encode("utf-8")

        response = self.client.post(
            WEBHOOK_URL, data=raw, content_type="application/json", **_sign(raw)
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "payload_too_large")
        self.assertFalse(CrispDeleteJob.objects.exists())

    def test_non_json_and_non_post_are_rejected(self):
        self.assertEqual(self.client.get(WEBHOOK_URL).status_code, 405)
        response = self.client.post(
            WEBHOOK_URL, data="not-json", content_type="text/plain"
        )
        self.assertEqual(response.status_code, 415)
        self.assertFalse(CrispDeleteJob.objects.exists())

    # ------------------------------------------------------------------
    # 附加：未知会话的 session:removed 不入队（没有数据可删，省一次空跑）
    # ------------------------------------------------------------------
    def test_unknown_session_is_not_enqueued(self):
        response = self.post(session_removed("session_not_mapped_anywhere"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["action"], "unknown_session")
        self.assertFalse(CrispDeleteJob.objects.exists())

    # ------------------------------------------------------------------
    # 附加：SupportChatThread（bp:）线程也能被 session:removed 清空
    # ------------------------------------------------------------------
    def test_support_chat_thread_removed_by_command(self):
        support_thread = SupportChatThread.objects.create(buyer=self.buyer)
        key = crisp_mirror.thread_key_for_support_chat(support_thread)
        CrispMirrorSession.objects.create(thread_key=key, session_id="session_bp_wp")

        self.post(session_removed("session_bp_wp"))
        self.run_jobs()

        self.assertFalse(SupportChatThread.objects.filter(pk=support_thread.pk).exists())
        self.assertFalse(CrispMirrorSession.objects.filter(thread_key=key).exists())
