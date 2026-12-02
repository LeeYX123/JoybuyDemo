"""迭代07 S-32 / S-33：Crisp 删除同步测试（删除对话 / 删除单条消息）。

全部 HTTP 一律 mock（``crisp_mirror._http_*``），**绝不真连 Crisp**；webhook 通过
真实路由 ``POST /api/v1/webhooks/crisp`` 打进来（带 HMAC 签名），再同步跑一次
``manage.py run_crisp_delete_jobs`` 冲掉队列 —— 等价于线上「端点只入队 + cron 删除」。

覆盖（对应团队任务书的 8 条）：
1. ``session:removed`` → 消息 / 线程 / 映射 / 日志全部从库里消失；
2. 重复投递 3 次 → 不报错、结果一致（幂等）；
3. 在途消息：删除后 on_commit 镜像回调被调用 → 不新建会话、不重建映射；
4. ``message:removed`` 命中纯 fingerprint → 删该条；命中 ``:img:1`` → 只删第 2 张图；
5. 删的是最后一条 → 预览 / ``last_message_at`` 回退到上一条；
6. 被删消息未读 → 未读数 −1 且不为负；
7. fingerprint 对不上 → warning 跳过、不误删；
8. ``website_id`` 不匹配 → 200 且不入队（缺字段同样 200 丢弃）。
"""

import hashlib
import hmac
import json
import time
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from merchant_ops import chat_events, crisp_delete_sync, crisp_mirror, views_merchant_chat
from merchant_ops.consumers import MerchantChatConsumer
from merchant_ops.models import (
    CrispDeleteJob,
    CrispMirrorLog,
    CrispMirrorSession,
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatMessage,
    SupportChatThread,
    SupportConversation,
    SupportMessage,
)
from merchants.models import Merchant

WEBHOOK_URL = "/api/v1/webhooks/crisp"
WEBSITE_ID = "website-123"
WEBHOOK_SECRET = "test-signing-secret"

CRISP_SETTINGS = {
    "CRISP_WEBSITE_ID": WEBSITE_ID,
    "CRISP_WEBSITE_TOKEN": "website-token",
    "CRISP_PLUGIN_ID": "",
    "CRISP_PLUGIN_TOKEN": "",
    "CRISP_API_TOKEN_ID": "",
    "CRISP_API_TOKEN_KEY": "",
    "CRISP_API_TIER": "website",
    "CHAT_WS_ENABLED": False,
    # 迭代07 P0：端点必须验签，且只入队；测试里把延迟压到 0 再立刻冲队列。
    "CRISP_WEBHOOK_SECRET": WEBHOOK_SECRET,
    "CRISP_DELETE_SYNC_ENABLED": True,
    "CRISP_DELETE_DELAY_SECONDS": 0,
}


def signed_headers(raw: bytes, *, secret: str = WEBHOOK_SECRET, timestamp_ms=None):
    """按文档 9.4 生成签名头（``msg = f"[{ts};{body}]"``，方括号是字面量）。"""

    stamp = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    message = f"[{stamp};{raw.decode('utf-8')}]"
    digest = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
    return {"HTTP_X_CRISP_REQUEST_TIMESTAMP": stamp, "HTTP_X_CRISP_SIGNATURE": digest}


def session_removed(session_id):
    return {
        "website_id": WEBSITE_ID,
        "event": "session:removed",
        "data": {"website_id": WEBSITE_ID, "session_id": session_id, "inbox_id": None},
        "timestamp": 1796186443970,
    }


def message_removed(session_id, fingerprint):
    return {
        "website_id": WEBSITE_ID,
        "event": "message:removed",
        "data": {
            "fingerprint": fingerprint,
            "website_id": WEBSITE_ID,
            "session_id": session_id,
        },
        "timestamp": 1796186443970,
    }


class CrispDeleteSyncBase(TestCase):
    def setUp(self):
        # 镜像 / 元数据补写一律 mock：测试绝不真连 Crisp。
        patch = mock.patch.object(crisp_mirror, "_http_patch", return_value={})
        self.patch_http = patch.start()
        self.addCleanup(patch.stop)
        get = mock.patch.object(crisp_mirror, "_http_get", return_value={"data": {}})
        self.get_http = get.start()
        self.addCleanup(get.stop)

        self.merchant = Merchant.objects.create(
            slug="delete-shop",
            display_name="删除同步测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCDEL00001",
        )
        self.buyer = BuyerAccount(email="delete-buyer@joybuy.test", display_name="小明")
        self.buyer.set_password("Buyer#2026pass")
        self.buyer.save()
        self.thread = MerchantChatThread.objects.create(
            buyer=self.buyer, merchant=self.merchant
        )
        self.thread_key = crisp_mirror.thread_key_for_merchant_chat(self.thread)
        self.session_id = "session-bm-1"
        CrispMirrorSession.objects.create(
            thread_key=self.thread_key, session_id=self.session_id
        )

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def add_message(self, body, *, sender_kind=MerchantChatMessage.SenderKind.BUYER,
                    images=None, read_at=None, crisp_status=None):
        message = MerchantChatMessage.objects.create(
            thread=self.thread,
            sender_kind=sender_kind,
            body=body,
            image_url=(images or [""])[0],
            image_urls=list(images or []),
            read_at=read_at,
            crisp_status=crisp_status,
        )
        # 真实环境里每条投递单元都有一条 CrispMirrorLog（正文 + 每张图）。
        CrispMirrorLog.objects.create(
            thread_key=self.thread_key,
            message_id=str(message.pk),
            sender_kind=sender_kind,
            status=CrispMirrorLog.Status.SENT,
        )
        for index in range(len(images or [])):
            CrispMirrorLog.objects.create(
                thread_key=self.thread_key,
                message_id=f"{message.pk}:img:{index}",
                sender_kind=sender_kind,
                status=CrispMirrorLog.Status.SENT,
            )
        MerchantChatThread.objects.filter(pk=self.thread.pk).update(
            last_message_at=message.created_at
        )
        return message

    def fingerprint(self, message_id, suffix=""):
        return crisp_mirror._numeric_fingerprint(self.thread_key, f"{message_id}{suffix}")

    def post_webhook(self, payload, *, flush=True):
        """打真实端点（带签名）→ 冲一次删除队列 → 返回「响应 + 删除结果」合并体。

        P0 契约：端点只入队（< 1 秒返回 200），删除由 ``run_crisp_delete_jobs`` 执行。
        测试里同步 flush，等价于线上 cron 到点跑一次；``result_detail`` 只含计数与
        原因，所以这里能把 ``deleted`` / ``counts`` / ``reason`` 平铺回响应体，
        让断言与改造前保持同一口径。
        """

        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        response = self.client.post(
            WEBHOOK_URL,
            data=raw,
            content_type="application/json",
            **signed_headers(raw),
        )
        body = response.json()
        body.setdefault("deleted", False)
        body.setdefault("counts", {"messages": 0, "threads": 0, "sessions": 0, "logs": 0})
        if flush and body.get("queued") and body.get("job_id"):
            call_command("run_crisp_delete_jobs", stdout=StringIO())
            job = CrispDeleteJob.objects.filter(pk=body["job_id"]).first()
            if job is not None and job.status == CrispDeleteJob.Status.DONE:
                body.update(job.result_detail or {})
                body["job_status"] = job.status
        return SimpleNamespace(status_code=response.status_code, json=lambda: body)

    def thread_counts(self):
        return {
            "messages": MerchantChatMessage.objects.filter(thread_id=self.thread.pk).count(),
            "threads": MerchantChatThread.objects.filter(pk=self.thread.pk).count(),
            "sessions": CrispMirrorSession.objects.filter(thread_key=self.thread_key).count(),
            "logs": CrispMirrorLog.objects.filter(thread_key=self.thread_key).count(),
        }


class SessionRemovedTests(CrispDeleteSyncBase):
    @override_settings(**CRISP_SETTINGS)
    def test_session_removed_clears_all_rows_and_returns_200(self):
        self.add_message("A")
        self.add_message("B", images=["/media/chat/1.jpg"])

        response = self.post_webhook(session_removed(self.session_id))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["deleted"])
        self.assertEqual(
            body["counts"],
            # 2 条消息 + 3 条投递记录（正文 2 + 图片 1）+ 1 条映射 + 1 条线程
            {"messages": 2, "threads": 1, "sessions": 1, "logs": 3},
        )
        self.assertFalse(MerchantChatMessage.objects.exists())
        self.assertFalse(MerchantChatThread.objects.exists())
        self.assertFalse(CrispMirrorSession.objects.filter(thread_key=self.thread_key).exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=self.thread_key).exists())

    @override_settings(**CRISP_SETTINGS)
    def test_repeat_delivery_three_times_is_idempotent(self):
        self.add_message("A")
        self.add_message("B")

        bodies = []
        for _ in range(3):
            response = self.post_webhook(session_removed(self.session_id))
            self.assertEqual(response.status_code, 200)
            bodies.append(response.json())

        self.assertTrue(bodies[0]["deleted"])
        self.assertEqual(bodies[0]["counts"]["messages"], 2)
        # 第二、三次：无可删对象，空操作且仍然 200（Crisp 不会因为非 2xx 暂停投递）。
        for body in bodies[1:]:
            self.assertTrue(body["ok"])
            self.assertFalse(body["deleted"])
            self.assertEqual(body["counts"]["messages"], 0)
        self.assertFalse(MerchantChatMessage.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_unknown_session_is_noop(self):
        self.add_message("A")

        response = self.post_webhook(session_removed("session-not-mapped"))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["deleted"])
        self.assertTrue(MerchantChatMessage.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_in_flight_mirror_does_not_resurrect_conversation(self):
        """删除后 on_commit 的镜像回调被调用 → 不建会话、不重建映射、不发 HTTP。"""

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            message = MerchantChatMessage.objects.create(
                thread=self.thread,
                sender_kind=MerchantChatMessage.SenderKind.BUYER,
                body="在途消息",
            )
            crisp_mirror.queue_merchant_chat_mirror(message)
        self.assertEqual(len(callbacks), 1)

        # 删除事件先到：消息/线程/映射全被物理删除。
        self.assertEqual(self.post_webhook(session_removed(self.session_id)).status_code, 200)
        self.assertFalse(MerchantChatMessage.objects.exists())
        self.assertFalse(CrispMirrorSession.objects.exists())

        # 提交后的镜像回调才被执行（模拟 on_commit 触发），必须整体跳过。
        with mock.patch.object(crisp_mirror, "_http_post") as http:
            for callback in callbacks:
                callback()
        http.assert_not_called()
        self.assertFalse(CrispMirrorSession.objects.exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=self.thread_key).exists())
        self.assertFalse(MerchantChatThread.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_session_removed_clears_merchant_platform_thread(self):
        """``merchant:`` 线程：SupportConversation + SupportMessage 一并清空。"""

        conversation = SupportConversation.objects.create(
            merchant=self.merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="平台客服",
        )
        key = crisp_mirror.thread_key_for_conversation(conversation)
        CrispMirrorSession.objects.create(thread_key=key, session_id="session-mch-1")
        SupportMessage.objects.create(
            conversation=conversation,
            sender=SupportMessage.Sender.PLATFORM,
            text="客服回复",
            source="crisp",
        )
        CrispMirrorLog.objects.create(
            thread_key=key, message_id="1", sender_kind="platform",
            status=CrispMirrorLog.Status.SENT,
        )

        response = self.post_webhook(session_removed("session-mch-1"))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["deleted"])
        self.assertFalse(SupportConversation.objects.filter(pk=conversation.pk).exists())
        self.assertFalse(SupportMessage.objects.filter(conversation_id=conversation.pk).exists())
        self.assertFalse(CrispMirrorSession.objects.filter(thread_key=key).exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=key).exists())


class MessageRemovedTests(CrispDeleteSyncBase):
    @override_settings(**CRISP_SETTINGS)
    def test_plain_fingerprint_deletes_the_message(self):
        first = self.add_message("A")
        second = self.add_message("B")

        response = self.post_webhook(message_removed(self.session_id, self.fingerprint(second.pk)))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["deleted"])
        self.assertTrue(body["message_removed"])
        self.assertFalse(MerchantChatMessage.objects.filter(pk=second.pk).exists())
        self.assertTrue(MerchantChatMessage.objects.filter(pk=first.pk).exists())
        # 该消息的投递日志（含 :img: 变体）也要清掉，避免对账补发。
        self.assertFalse(
            CrispMirrorLog.objects.filter(
                thread_key=self.thread_key, message_id__startswith=f"{second.pk}"
            ).exists()
        )

    @override_settings(**CRISP_SETTINGS)
    def test_image_part_fingerprint_only_removes_that_image(self):
        message = self.add_message(
            "带图消息", images=["/media/chat/a.jpg", "/media/chat/b.jpg"]
        )

        response = self.post_webhook(
            message_removed(self.session_id, self.fingerprint(message.pk, ":img:1"))
        )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["deleted"])
        self.assertFalse(body["message_removed"])  # 只删了一张图，消息还在
        message.refresh_from_db()
        self.assertEqual(message.body, "带图消息")
        self.assertEqual(message.image_urls, ["/media/chat/a.jpg"])
        self.assertEqual(message.image_url, "/media/chat/a.jpg")

    @override_settings(**CRISP_SETTINGS)
    def test_image_part_of_pure_image_message_removes_row_when_last_image(self):
        message = self.add_message("", images=["/media/chat/only.jpg"])

        response = self.post_webhook(
            message_removed(self.session_id, self.fingerprint(message.pk, ":img:0"))
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["message_removed"])
        self.assertFalse(MerchantChatMessage.objects.filter(pk=message.pk).exists())

    @override_settings(**CRISP_SETTINGS)
    def test_last_message_removed_rolls_back_preview_and_timestamp(self):
        first = self.add_message("第一条")
        second = self.add_message("第二条")
        MerchantChatThread.objects.filter(pk=self.thread.pk).update(
            last_message_at=second.created_at
        )

        self.post_webhook(message_removed(self.session_id, self.fingerprint(second.pk)))

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.last_message_at, first.created_at)
        payload = views_merchant_chat._merchant_thread_payload(self.thread)
        self.assertEqual(payload["last_message"], "第一条")
        self.assertEqual(payload["last_message_at"], views_merchant_chat.iso(first.created_at))

    @override_settings(**CRISP_SETTINGS)
    def test_removed_last_message_falls_back_to_empty_preview(self):
        only = self.add_message("唯一一条")

        self.post_webhook(message_removed(self.session_id, self.fingerprint(only.pk)))

        self.thread.refresh_from_db()
        self.assertIsNone(self.thread.last_message_at)
        payload = views_merchant_chat._merchant_thread_payload(self.thread)
        self.assertEqual(payload["last_message"], "")

    @override_settings(**CRISP_SETTINGS)
    def test_unread_message_decrements_counter(self):
        MerchantChatThread.objects.filter(pk=self.thread.pk).update(merchant_unread=2)
        message = self.add_message("未读消息")  # 买家发来 → 商家未读

        self.post_webhook(message_removed(self.session_id, self.fingerprint(message.pk)))

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.merchant_unread, 1)

    @override_settings(**CRISP_SETTINGS)
    def test_unread_counter_never_goes_negative(self):
        MerchantChatThread.objects.filter(pk=self.thread.pk).update(merchant_unread=0)
        message = self.add_message("未读消息")

        self.post_webhook(message_removed(self.session_id, self.fingerprint(message.pk)))

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.merchant_unread, 0)

    @override_settings(**CRISP_SETTINGS)
    def test_read_message_does_not_touch_unread(self):
        MerchantChatThread.objects.filter(pk=self.thread.pk).update(merchant_unread=2)
        message = self.add_message("已读消息", read_at=timezone.now())

        self.post_webhook(message_removed(self.session_id, self.fingerprint(message.pk)))

        self.thread.refresh_from_db()
        self.assertEqual(self.thread.merchant_unread, 2)

    @override_settings(**CRISP_SETTINGS)
    def test_unknown_fingerprint_is_skipped_without_deleting(self):
        first = self.add_message("A")
        second = self.add_message("B")

        response = self.post_webhook(message_removed(self.session_id, 123456789012345))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["deleted"])
        self.assertEqual(body["reason"], "fingerprint_unresolved")
        self.assertEqual(MerchantChatMessage.objects.count(), 2)
        self.assertTrue(MerchantChatMessage.objects.filter(pk=first.pk).exists())
        self.assertTrue(MerchantChatMessage.objects.filter(pk=second.pk).exists())

    @override_settings(**CRISP_SETTINGS)
    def test_repeat_message_removed_is_idempotent(self):
        message = self.add_message("A")
        fingerprint = self.fingerprint(message.pk)

        first = self.post_webhook(message_removed(self.session_id, fingerprint))
        second = self.post_webhook(message_removed(self.session_id, fingerprint))

        self.assertTrue(first.json()["deleted"])
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()["deleted"])
        self.assertFalse(MerchantChatMessage.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_resolution_falls_back_to_message_rows_without_logs(self):
        """投递日志被清掉时，仍能按「消息主键 × 图片张数」反算命中。"""

        message = self.add_message("A")
        CrispMirrorLog.objects.filter(thread_key=self.thread_key).delete()

        result = crisp_delete_sync.delete_message_by_fingerprint(
            self.thread_key, self.fingerprint(message.pk)
        )

        self.assertTrue(result["deleted"])
        self.assertFalse(MerchantChatMessage.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_failed_message_is_removed_without_retry_residue(self):
        """``crisp_status=failed`` 的待重试记录也要删掉，并清空投递日志。"""

        message = self.add_message(
            "待重试", crisp_status=MerchantChatMessage.CrispStatus.FAILED
        )

        self.post_webhook(message_removed(self.session_id, self.fingerprint(message.pk)))

        self.assertFalse(MerchantChatMessage.objects.filter(pk=message.pk).exists())
        self.assertFalse(CrispMirrorLog.objects.filter(thread_key=self.thread_key).exists())

    @override_settings(**CRISP_SETTINGS)
    def test_support_chat_thread_message_removed_and_unread(self):
        """``bp:`` 线程：删客服消息 → 买家未读 −1。"""

        bp_thread = SupportChatThread.objects.create(buyer=self.buyer)
        key = crisp_mirror.thread_key_for_support_chat(bp_thread)
        CrispMirrorSession.objects.create(thread_key=key, session_id="session-bp-1")
        SupportChatThread.objects.filter(pk=bp_thread.pk).update(buyer_unread=1)
        message = SupportChatMessage.objects.create(
            thread=bp_thread,
            sender_kind=SupportChatMessage.SenderKind.SUPPORT,
            body="客服回复",
            source="crisp",
        )
        fingerprint = crisp_mirror._numeric_fingerprint(key, str(message.pk))

        response = self.post_webhook(message_removed("session-bp-1", fingerprint))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["deleted"])
        self.assertFalse(SupportChatMessage.objects.filter(pk=message.pk).exists())
        bp_thread.refresh_from_db()
        self.assertEqual(bp_thread.buyer_unread, 0)


class WebhookContractTests(CrispDeleteSyncBase):
    @override_settings(**CRISP_SETTINGS)
    def test_website_id_mismatch_is_rejected_and_nothing_is_deleted(self):
        self.add_message("A")

        payload = session_removed(self.session_id)
        payload["website_id"] = "someone-else"
        payload["data"]["website_id"] = "someone-else"
        response = self.post_webhook(payload)

        # 必须 200（非 2xx 会让 Crisp 反复重投），但不入队、不删任何数据。
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["reason"], "website_id_mismatch")
        self.assertFalse(body.get("queued", False))
        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(MerchantChatMessage.objects.exists())
        self.assertTrue(CrispMirrorSession.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_other_events_are_ignored_with_200(self):
        response = self.post_webhook(
            {
                "website_id": WEBSITE_ID,
                "event": "message:received",
                "data": {"website_id": WEBSITE_ID, "session_id": self.session_id},
            }
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ignored"])

    @override_settings(**CRISP_SETTINGS)
    def test_missing_fingerprint_is_dropped_with_200(self):
        payload = message_removed(self.session_id, None)
        response = self.post_webhook(payload)

        # 缺指纹无法定位（禁止按正文猜删）→ 200 丢弃 + 不入队。
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body.get("queued", False))
        self.assertEqual(body["action"], "invalid")
        self.assertEqual(body["reason"], "missing_fingerprint")
        self.assertFalse(CrispDeleteJob.objects.exists())

    @override_settings(**{**CRISP_SETTINGS, "CRISP_WEBSITE_ID": ""})
    def test_unconfigured_website_id_refuses_to_delete(self):
        self.add_message("A")

        response = self.post_webhook(session_removed(self.session_id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reason"], "no_website_id")
        self.assertFalse(CrispDeleteJob.objects.exists())
        self.assertTrue(MerchantChatMessage.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_deleted_conversation_is_recreated_on_next_message(self):
        """删除后再发消息 = 新建对话（thread 行由接口 get_or_create 重建）。"""

        self.add_message("A")
        self.post_webhook(session_removed(self.session_id))

        new_thread, created = MerchantChatThread.objects.get_or_create(
            buyer=self.buyer, merchant=self.merchant
        )
        self.assertTrue(created)
        self.assertNotEqual(new_thread.pk, self.thread.pk)
        self.assertFalse(CrispMirrorSession.objects.exists())

    @override_settings(**CRISP_SETTINGS)
    def test_ws_publish_is_noop_when_disabled(self):
        """WS 未上线：publish_* 不碰 channel layer（不报错、不发事件）。"""

        with mock.patch("channels.layers.get_channel_layer") as layer:
            crisp_delete_sync.publish_conversation_removed(self.thread_key)
            crisp_delete_sync.publish_message_removed(self.thread_key, 1)
        layer.assert_not_called()


class WsRemovalPublishTests(CrispDeleteSyncBase):
    """WS 打开时的删除事件形状（商家端 ``chat-ws.js`` 按此接上直删）。"""

    def _capture_layer(self):
        sent = []

        async def group_send(group, event):
            sent.append((group, event))

        return sent, mock.patch(
            "channels.layers.get_channel_layer",
            return_value=SimpleNamespace(group_send=group_send),
        )

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_conversation_removed_event_carries_thread_identity(self):
        self.add_message("A")
        thread_id = self.thread.pk
        sent, patcher = self._capture_layer()

        with patcher:
            self.post_webhook(session_removed(self.session_id))

        self.assertEqual(len(sent), 1)
        group, event = sent[0]
        self.assertEqual(group, f"merchant_chat_{self.merchant.pk}")
        self.assertEqual(event["event"], "conversation:removed")
        self.assertEqual(event["thread"], "merchant")
        # thread_id 是内部 int 主键；thread_public_id 才是前端能匹配的 UUID。
        self.assertEqual(event["thread_id"], thread_id)
        self.assertEqual(event["thread_public_id"], str(self.thread.public_id))
        self.assertEqual(event["payload"], {})

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_message_removed_event_carries_message_id_and_image_index(self):
        message = self.add_message("带图", images=["/media/chat/a.jpg", "/media/chat/b.jpg"])
        sent, patcher = self._capture_layer()

        with patcher:
            self.post_webhook(
                message_removed(self.session_id, self.fingerprint(message.pk, ":img:1"))
            )

        self.assertEqual(len(sent), 1)
        _group, event = sent[0]
        self.assertEqual(event["event"], "message:removed")
        self.assertEqual(event["thread_id"], self.thread.pk)
        self.assertEqual(event["thread_public_id"], str(self.thread.public_id))
        self.assertEqual(event["payload"], {"message_id": str(message.pk), "image_index": 1})


class WsThreadPublicIdTests(CrispDeleteSyncBase):
    """``chat.message`` 也必须带 ``thread_public_id``（S-09 实时插入路径的匹配键）。"""

    def _capture_layer(self):
        sent = []

        async def group_send(group, event):
            sent.append((group, event))

        return sent, mock.patch(
            "channels.layers.get_channel_layer",
            return_value=SimpleNamespace(group_send=group_send),
        )

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_chat_message_event_has_thread_public_id(self):
        sent, patcher = self._capture_layer()

        with patcher:
            chat_events.publish_message(
                self.merchant,
                thread="merchant",
                thread_id=self.thread.pk,
                payload={"id": 1, "body": "你好"},
            )

        self.assertEqual(len(sent), 1)
        event = sent[0][1]
        self.assertEqual(event["type"], "chat.message")
        self.assertEqual(event["thread_id"], self.thread.pk)
        self.assertEqual(event["thread_public_id"], str(self.thread.public_id))
        self.assertEqual(event["message"]["seq"], 1)

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_chat_message_event_has_thread_public_id_for_support_thread(self):
        conversation = SupportConversation.objects.create(
            merchant=self.merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="平台客服",
        )
        sent, patcher = self._capture_layer()

        with patcher:
            chat_events.publish_message(
                self.merchant,
                thread="support",
                thread_id=conversation.pk,
                payload={"id": 2, "body": "客服回复"},
            )

        self.assertEqual(len(sent), 1)
        event = sent[0][1]
        self.assertEqual(event["thread"], "support")
        self.assertEqual(event["thread_public_id"], str(conversation.public_id))

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_explicit_thread_public_id_skips_lookup(self):
        """调用方显式传入时不再查库（少一次 SQL）。"""

        with mock.patch.object(chat_events, "thread_public_id_for") as lookup:
            sent, patcher = self._capture_layer()
            with patcher:
                chat_events.publish_message(
                    self.merchant,
                    thread="merchant",
                    thread_id=999999,
                    payload={"id": 3},
                    thread_public_id="uuid-explicit",
                )
        lookup.assert_not_called()
        self.assertEqual(sent[0][1]["thread_public_id"], "uuid-explicit")

    @override_settings(**{**CRISP_SETTINGS, "CHAT_WS_ENABLED": True})
    def test_consumer_forwards_thread_public_id_for_both_event_types(self):
        consumer = MerchantChatConsumer.__new__(MerchantChatConsumer)
        consumer.subscriptions = set()
        sent: list[dict] = []
        consumer.send = lambda text: sent.append(json.loads(text))

        consumer.chat_message(
            {
                "type": "chat.message",
                "thread": "merchant",
                "thread_id": 7,
                "thread_public_id": "uuid-7",
                "message": {"id": 1},
            }
        )
        consumer.chat_removal(
            {
                "type": "chat.removal",
                "event": "message:removed",
                "thread": "merchant",
                "thread_id": 7,
                "thread_public_id": "uuid-7",
                "payload": {"message_id": "1"},
            }
        )

        self.assertEqual([item["type"] for item in sent], ["message", "removed"])
        self.assertEqual([item["thread_public_id"] for item in sent], ["uuid-7", "uuid-7"])
