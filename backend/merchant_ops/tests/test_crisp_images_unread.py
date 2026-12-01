"""商家 ↔ Crisp 图文消息闭环测试（2026-12-01）。

用户实测三个缺陷，本文件逐一锁死（**HTTP 全部 mock，绝不真连 Crisp**）：

1. 商家在消息中心发「图片 + 文字」→ Crisp 只能收到文字：
   现在必须产生 1 条 ``type=text`` + N 条 ``type=file``（每张图一条），
   ``fingerprint`` 唯一、``CrispMirrorLog`` 一图一行、重复调用不重复投递；
   图片地址不是公网可达（dev 的 ``/media/...``、localhost）时**降级**成
   ``[图片] <地址>`` 文本消息并写 warning 日志，绝不静默丢弃。
2. Crisp 客服回复带图片 → 三端（``bp:`` / ``bm:`` / ``merchant:``）都要落库到
   各自的图片字段（``image_urls`` / ``images``），纯图片回复也要入库。
3. Crisp 回复后商家端消息中心要有未读红标（``merchant_unread`` / ``unread``），
   商家打开会话后归零；``merchant_last_read_at`` 为空时不许把历史全算未读。
"""

import os
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session
from merchant_ops import crisp_inbound, crisp_mirror
from merchant_ops.crisp_inbound import pull_conversation, pull_merchant_chat, pull_support_chat
from merchant_ops.crisp_mirror import (
    queue_merchant_chat_mirror,
    queue_support_message_mirror,
)
from merchant_ops.models import (
    CrispMirrorLog,
    CrispMirrorSession,
    MerchantChatMessage,
    MerchantChatThread,
    SupportChatMessage,
    SupportChatThread,
    SupportConversation,
    SupportMessage,
)
from merchants.models import Merchant, MerchantMembership, MerchantRole

CONFIGURED = {
    "CRISP_WEBSITE_ID": "website-123",
    "CRISP_WEBSITE_TOKEN": "website-token",
    "CRISP_PLUGIN_ID": "",
    "CRISP_PLUGIN_TOKEN": "",
    "CRISP_API_TOKEN_ID": "",
    "CRISP_API_TOKEN_KEY": "",
    "CRISP_API_TIER": "website",
    # 默认不给公网站点根：``/media/...`` 相对地址必须走降级分支。
    "CRISP_MEDIA_PUBLIC_BASE_URL": "",
    # 显式关掉 dev 的回环放行开关（默认 dev=True），锁住「降级」这条老分支；
    # 放行行为由 CrispMediaLocalUrlTests 单独覆盖。
    "CRISP_MEDIA_ALLOW_LOCAL": False,
}
NOT_CONFIGURED = {**CONFIGURED, "CRISP_WEBSITE_ID": "", "CRISP_WEBSITE_TOKEN": ""}

SESSION_ID = "session-abc"
OPERATOR_UUID = "61b9b8df-41b1-43c1-bf89-84966f49a745"
CRISP_IMAGE_URL = "https://storage.crisp.chat/users/upload/operator/x/photo.jpg"


def file_reply(fingerprint=9001, url=CRISP_IMAGE_URL, when=1795425803438):
    """Crisp 文件（图片）消息的真实形态：``content`` 是 ``{name,url,type}`` 对象。"""

    return {
        "type": "file",
        "from": "operator",
        "origin": "chat",
        "timestamp": when,
        "fingerprint": fingerprint,
        "content": {"name": "photo.jpg", "url": url, "type": "image/jpeg"},
        "session_id": SESSION_ID,
        "user": {"user_id": OPERATOR_UUID, "nickname": "Joy"},
    }


def text_reply(fingerprint=9002, content="人工回复", when=1795425803439):
    return {
        "type": "text",
        "from": "operator",
        "origin": "chat",
        "timestamp": when,
        "fingerprint": fingerprint,
        "content": content,
        "session_id": SESSION_ID,
        "user": {"user_id": OPERATOR_UUID, "nickname": "Joy"},
    }


# --------------------------------------------------------------------------
# 缺陷 1：商家发图 → Crisp 收不到
# --------------------------------------------------------------------------


class CrispMirrorImageTests(TestCase):
    def setUp(self):
        patcher = mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        patch = mock.patch.object(crisp_mirror, "_http_patch", return_value={})
        patch.start()
        self.addCleanup(patch.stop)
        get = mock.patch.object(
            crisp_mirror, "_http_get", return_value={"data": {"nickname": "已有昵称"}}
        )
        get.start()
        self.addCleanup(get.stop)
        crisp_mirror._META_READY.clear()
        self.addCleanup(crisp_mirror._META_READY.clear)

        self.calls: list[tuple[str, dict]] = []

        def fake_post(path, payload):
            self.calls.append((path, payload))
            if path.endswith("/conversation") and payload is None:
                return {"data": {"session_id": SESSION_ID}}
            return {}

        post = mock.patch.object(crisp_mirror, "_http_post", side_effect=fake_post)
        post.start()
        self.addCleanup(post.stop)

        self.merchant = Merchant.objects.create(
            slug="crisp-image-shop",
            display_name="图文测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCIMG01",
        )
        self.conversation = SupportConversation.objects.create(
            merchant=self.merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="客服中心",
        )
        self.thread_key = crisp_mirror.thread_key_for_conversation(self.conversation)

    def _message_payloads(self):
        """真实消息体（排除新建会话时自动发的那条开场语 ``SESSION_OPENING_MESSAGE``）。"""

        return [
            payload
            for path, payload in self.calls
            if path.endswith("/message")
            and isinstance(payload, dict)
            and payload.get("content") != crisp_mirror.SESSION_OPENING_MESSAGE
        ]

    def _send(self, message):
        with self.captureOnCommitCallbacks(execute=True):
            queue_support_message_mirror(message)

    @override_settings(**CONFIGURED)
    def test_text_and_each_image_become_separate_crisp_messages(self):
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="两个颜色都有货",
            images=[
                "https://cdn.joybuy.test/media/chat/a.jpg",
                "https://cdn.joybuy.test/media/chat/b.png",
            ],
        )

        self._send(message)

        payloads = self._message_payloads()
        self.assertEqual(len(payloads), 3)
        text_payload, first_file, second_file = payloads
        self.assertEqual(text_payload["type"], "text")
        self.assertEqual(text_payload["content"], "两个颜色都有货")

        # 每张图一条 file 消息：Crisp 文件消息的 content 是 {name,url,type} 对象。
        self.assertEqual(first_file["type"], "file")
        self.assertEqual(
            first_file["content"],
            {"name": "a.jpg", "url": "https://cdn.joybuy.test/media/chat/a.jpg", "type": "image/jpeg"},
        )
        self.assertEqual(second_file["content"]["name"], "b.png")
        self.assertEqual(second_file["content"]["type"], "image/png")
        # merchant: 线程的访客是商家 → from=user（批次 AA Q8 口径不变）。
        self.assertEqual(first_file["from"], "user")
        self.assertEqual(first_file["user"], {"type": "website", "nickname": "图文测试店"})

        fingerprints = [payload["fingerprint"] for payload in payloads]
        self.assertEqual(len(set(fingerprints)), 3)
        self.assertEqual(
            fingerprints[1],
            crisp_mirror._numeric_fingerprint(
                self.thread_key, f"{message.pk}:img:0"
            ),
        )

        # 幂等：一个投递单元一行日志（正文 + 每张图），全部 SENT。
        logs = {
            log.message_id: log.status
            for log in CrispMirrorLog.objects.filter(thread_key=self.thread_key)
        }
        self.assertEqual(
            logs,
            {
                str(message.pk): CrispMirrorLog.Status.SENT,
                f"{message.pk}:img:0": CrispMirrorLog.Status.SENT,
                f"{message.pk}:img:1": CrispMirrorLog.Status.SENT,
            },
        )

    @override_settings(**CONFIGURED)
    def test_retry_does_not_resend_images(self):
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="带一张图",
            images=["https://cdn.joybuy.test/media/chat/a.jpg"],
        )

        self._send(message)
        sent_once = len(self.calls)
        self._send(message)

        # 第二次调用：全部单元都已 SENT → 一条 HTTP 都不发。
        self.assertEqual(len(self.calls), sent_once)
        self.assertEqual(CrispMirrorLog.objects.filter(thread_key=self.thread_key).count(), 2)

    @override_settings(**CONFIGURED)
    def test_pure_image_message_adds_preview_text_and_file_messages(self):
        # 2026-12-01 产线实测：纯 type=file 消息在 Crisp 收件箱列表的预览可能为空，
        # 运营看起来像「没有新消息」→ 纯图片消息补一条「[图片]」文字兜底。
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="",
            images=["https://cdn.joybuy.test/media/chat/only.png"],
        )

        self._send(message)

        payloads = self._message_payloads()
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["type"], "text")
        self.assertEqual(payloads[0]["content"], "[图片]")
        self.assertEqual(payloads[1]["type"], "file")
        self.assertEqual(
            list(
                CrispMirrorLog.objects.filter(thread_key=self.thread_key)
                .order_by("id")
                .values_list("message_id", flat=True)
            ),
            [str(message.pk), f"{message.pk}:img:0"],
        )

    @override_settings(**CONFIGURED)
    def test_relative_media_url_is_expanded_with_public_base(self):
        with override_settings(
            **{**CONFIGURED, "CRISP_MEDIA_PUBLIC_BASE_URL": "https://www.joyfumi.com/"}
        ):
            message = SupportMessage.objects.create(
                conversation=self.conversation,
                sender=SupportMessage.Sender.MERCHANT,
                author_label=self.merchant.display_name,
                text="图里颜色",
                images=["/media/chat/2026/12/01/abc.jpg"],
            )
            self._send(message)

        files = [payload for payload in self._message_payloads() if payload["type"] == "file"]
        self.assertEqual(len(files), 1)
        self.assertEqual(
            files[0]["content"]["url"], "https://www.joyfumi.com/media/chat/2026/12/01/abc.jpg"
        )
        self.assertEqual(files[0]["content"]["name"], "abc.jpg")

    @override_settings(**CONFIGURED)
    def test_local_url_degrades_to_text_message_with_warning(self):
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="看这张",
            images=["http://localhost:8000/media/chat/a.jpg"],
        )

        with self.assertLogs("merchant_ops.crisp_mirror", level="WARNING") as captured:
            self._send(message)

        payloads = self._message_payloads()
        self.assertEqual([payload["type"] for payload in payloads], ["text", "text"])
        self.assertEqual(payloads[1]["content"], "[图片] http://localhost:8000/media/chat/a.jpg")
        self.assertTrue(
            any("degraded to text message" in line for line in captured.output),
            captured.output,
        )
        log = CrispMirrorLog.objects.get(message_id=f"{message.pk}:img:0")
        self.assertEqual(log.status, CrispMirrorLog.Status.SENT)
        self.assertIn("not publicly reachable", log.error)

    @override_settings(**CONFIGURED)
    def test_dev_relative_media_url_without_public_base_degrades(self):
        """dev 默认没有公网站点根：``/media/...`` 必须降级，不能发一条打不开的 file 消息。"""

        self.assertEqual(crisp_mirror.public_file_url("/media/chat/a.jpg"), "")
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="",
            images=["/media/chat/a.jpg"],
        )

        with self.assertLogs("merchant_ops.crisp_mirror", level="WARNING"):
            self._send(message)

        payloads = self._message_payloads()
        # 先是「[图片]」预览兜底（纯图片消息），再是降级文字。
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0]["type"], "text")
        self.assertEqual(payloads[0]["content"], "[图片]")
        self.assertEqual(payloads[1]["type"], "text")
        self.assertEqual(payloads[1]["content"], "[图片] /media/chat/a.jpg")

    @override_settings(**CONFIGURED, APP_ENV="production")
    def test_production_defaults_relative_media_to_public_site(self):
        """生产没有显式配 base 时，``/media/...`` 默认拼站点根（Crisp 能抓到）。"""

        self.assertEqual(
            crisp_mirror.public_file_url("/media/chat/a.jpg"),
            f"{crisp_mirror.DEFAULT_PUBLIC_MEDIA_BASE}/media/chat/a.jpg",
        )

    @override_settings(**CONFIGURED)
    def test_public_url_classification(self):
        self.assertEqual(
            crisp_mirror.public_file_url("https://cdn.joybuy.test/a.jpg"),
            "https://cdn.joybuy.test/a.jpg",
        )
        for url in (
            "http://127.0.0.1:8000/media/a.jpg",
            "http://192.168.1.5/media/a.jpg",
            "/media/a.jpg",
            "data:image/png;base64,AAA",
        ):
            self.assertEqual(crisp_mirror.public_file_url(url), "", url)

    @override_settings(**NOT_CONFIGURED)
    def test_unconfigured_still_records_every_part_as_skipped(self):
        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="没配置",
            images=["https://cdn.joybuy.test/a.jpg"],
        )

        self._send(message)

        self.assertEqual(self.calls, [])
        logs = {
            log.message_id: log.status
            for log in CrispMirrorLog.objects.filter(thread_key=self.thread_key)
        }
        self.assertEqual(
            logs,
            {
                str(message.pk): CrispMirrorLog.Status.SKIPPED,
                f"{message.pk}:img:0": CrispMirrorLog.Status.SKIPPED,
            },
        )

    @override_settings(**CONFIGURED)
    def test_image_failure_marks_failed_and_keeps_text(self):
        """图片投递失败不能吞掉文字：文字成功 → 整体 failed 但文字已发。"""

        message = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=self.merchant.display_name,
            text="文字要先到",
            images=["https://cdn.joybuy.test/a.jpg"],
        )

        def flaky_post(path, payload):
            if isinstance(payload, dict) and payload.get("type") == "file":
                raise crisp_mirror.CrispRequestError("POST file -> HTTP 400")
            self.calls.append((path, payload))
            if path.endswith("/conversation") and payload is None:
                return {"data": {"session_id": SESSION_ID}}
            return {}

        with mock.patch.object(crisp_mirror, "_http_post", side_effect=flaky_post):
            self._send(message)

        self.assertEqual(
            CrispMirrorLog.objects.get(message_id=str(message.pk)).status,
            CrispMirrorLog.Status.SENT,
        )
        self.assertEqual(
            CrispMirrorLog.objects.get(message_id=f"{message.pk}:img:0").status,
            CrispMirrorLog.Status.FAILED,
        )


class CrispMediaLocalUrlTests(TestCase):
    """``CRISP_MEDIA_ALLOW_LOCAL``（2026-12-01）：dev 放行回环地址，生产保持禁止。

    背景：Crisp 的发送接口不校验 url 可达性（实测 202 dispatched），图片是客服浏览器
    渲染时才去取 → 本机 dev 把 ``http://127.0.0.1:8000/media/...`` 直给 Crisp 就能看到图。
    """

    def _clear_allow_local_env(self):
        """env 里可能残留该开关：清掉，保证测的是「默认值」口径。"""

        patcher = mock.patch.dict("os.environ", {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("CRISP_MEDIA_ALLOW_LOCAL", None)

    @override_settings(
        APP_ENV="development",
        CRISP_MEDIA_PUBLIC_BASE_URL="",
        CRISP_MEDIA_ALLOW_LOCAL="",
    )
    def test_dev_default_expands_relative_media_to_local_runserver(self):
        self._clear_allow_local_env()
        self.assertTrue(crisp_mirror.media_allow_local())
        self.assertEqual(
            crisp_mirror.public_file_url("/media/x.png"),
            "http://127.0.0.1:8000/media/x.png",
        )
        # dev 下回环地址的绝对 URL 也放行（浏览器端可达）。
        self.assertEqual(
            crisp_mirror.public_file_url("http://localhost:8000/media/x.png"),
            "http://localhost:8000/media/x.png",
        )

    @override_settings(
        APP_ENV="development",
        CRISP_MEDIA_PUBLIC_BASE_URL="",
        CRISP_MEDIA_ALLOW_LOCAL=False,
    )
    def test_dev_with_allow_local_off_still_degrades(self):
        self.assertFalse(crisp_mirror.media_allow_local())
        self.assertEqual(crisp_mirror.public_file_url("/media/x.png"), "")
        self.assertEqual(crisp_mirror.public_file_url("http://127.0.0.1:8000/media/x.png"), "")

    @override_settings(
        APP_ENV="production",
        CRISP_MEDIA_PUBLIC_BASE_URL="",
        CRISP_MEDIA_ALLOW_LOCAL="",
    )
    def test_production_never_allows_local_media(self):
        self._clear_allow_local_env()
        # 生产默认仍拒绝回环地址（客服浏览器访问不到开发机）。
        self.assertFalse(crisp_mirror.media_allow_local())
        self.assertEqual(crisp_mirror.public_file_url("http://127.0.0.1:8000/media/x.png"), "")
        # 相对路径照旧拼公网站点根。
        self.assertEqual(
            crisp_mirror.public_file_url("/media/x.png"),
            f"{crisp_mirror.DEFAULT_PUBLIC_MEDIA_BASE}/media/x.png",
        )

    @override_settings(
        APP_ENV="production",
        CRISP_MEDIA_PUBLIC_BASE_URL="http://127.0.0.1:8000/",
        CRISP_MEDIA_ALLOW_LOCAL=False,
    )
    def test_base_url_is_loopback_but_allow_local_off_degrades(self):
        """显式把 base 配成回环、但开关关闭 → 仍返回空串（生产不许自欺）。"""

        self.assertEqual(crisp_mirror.public_file_url("/media/x.png"), "")

    @override_settings(
        APP_ENV="development",
        CRISP_MEDIA_PUBLIC_BASE_URL="",
        CRISP_MEDIA_ALLOW_LOCAL=True,
    )
    def test_public_absolute_url_is_untouched(self):
        self.assertEqual(
            crisp_mirror.public_file_url("https://cdn.x/y.png"), "https://cdn.x/y.png"
        )

    @override_settings(
        APP_ENV="development",
        CRISP_MEDIA_PUBLIC_BASE_URL="https://cdn.example.test/",
        CRISP_MEDIA_ALLOW_LOCAL=True,
    )
    def test_explicit_public_base_wins_over_dev_default(self):
        self.assertEqual(
            crisp_mirror.public_file_url("/media/x.png"),
            "https://cdn.example.test/media/x.png",
        )


class CrispMirrorMerchantChatImageTests(TestCase):
    """``bm:`` 线程：商家在买家会话里发的图同样要投递，且回写 ``crisp_status``。"""

    def setUp(self):
        patcher = mock.patch.object(crisp_mirror, "RETRY_DELAY_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (
            ("_http_patch", {}),
            ("_http_get", {"data": {"nickname": "已有昵称"}}),
        ):
            patcher = mock.patch.object(crisp_mirror, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        crisp_mirror._META_READY.clear()
        self.addCleanup(crisp_mirror._META_READY.clear)

    @override_settings(**CONFIGURED)
    def test_legacy_image_url_is_mirrored_as_file_message(self):
        buyer = BuyerAccount.objects.create(email="chat-img@joybuy.test", display_name="小明")
        merchant = Merchant.objects.create(
            slug="chat-img-shop",
            display_name="聊天图店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCCIMG1",
        )
        thread = MerchantChatThread.objects.create(buyer=buyer, merchant=merchant)
        message = MerchantChatMessage.objects.create(
            thread=thread,
            sender_kind=MerchantChatMessage.SenderKind.MERCHANT,
            body="",
            image_url="https://cdn.joybuy.test/media/chat/legacy.jpg",
        )
        payloads: list[dict] = []

        def fake_post(path, payload):
            payloads.append(payload)
            if path.endswith("/conversation") and payload is None:
                return {"data": {"session_id": SESSION_ID}}
            return {}

        with mock.patch.object(crisp_mirror, "_http_post", side_effect=fake_post):
            with self.captureOnCommitCallbacks(execute=True):
                queue_merchant_chat_mirror(message)

        files = [payload for payload in payloads if payload and payload.get("type") == "file"]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["content"]["url"], "https://cdn.joybuy.test/media/chat/legacy.jpg")
        message.refresh_from_db()
        self.assertEqual(message.crisp_status, MerchantChatMessage.CrispStatus.SENT)


# --------------------------------------------------------------------------
# 缺陷 2：Crisp 回复带图 → 三端看不到
# --------------------------------------------------------------------------


class CrispInboundImageBase(TestCase):
    def setUp(self):
        self.buyer = BuyerAccount.objects.create(
            email="inbound-img@joybuy.test", display_name="小明"
        )
        self.buyer_thread = SupportChatThread.objects.create(buyer=self.buyer)
        CrispMirrorSession.objects.create(
            thread_key=crisp_mirror.thread_key_for_support_chat(self.buyer_thread),
            session_id=SESSION_ID,
        )

        self.merchant = Merchant.objects.create(
            slug="inbound-img-shop",
            display_name="入站图店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCINIMG",
        )
        self.conversation = SupportConversation.objects.create(
            merchant=self.merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            peer_name="客服中心",
        )
        CrispMirrorSession.objects.create(
            thread_key=crisp_mirror.thread_key_for_conversation(self.conversation),
            session_id="session-mch",
        )

        self.chat_thread = MerchantChatThread.objects.create(
            buyer=self.buyer, merchant=self.merchant
        )
        CrispMirrorSession.objects.create(
            thread_key=crisp_mirror.thread_key_for_merchant_chat(self.chat_thread),
            session_id="session-bm",
        )

    def _mock_get(self, *batches):
        responses = [{"data": list(batch)} for batch in batches] + [{"data": []}]
        return mock.patch.object(crisp_inbound, "_get_messages", side_effect=responses)


class CrispInboundImageTests(CrispInboundImageBase):
    @override_settings(**CONFIGURED)
    def test_pure_image_reply_lands_in_bp_thread(self):
        with self._mock_get([file_reply(fingerprint=101)]):
            result = pull_support_chat(self.buyer_thread)

        self.assertEqual(result["imported"], 1)
        message = SupportChatMessage.objects.get()
        self.assertEqual(message.sender_kind, SupportChatMessage.SenderKind.SUPPORT)
        self.assertEqual(message.body, "")
        self.assertEqual(message.image_urls, [CRISP_IMAGE_URL])
        self.buyer_thread.refresh_from_db()
        self.assertEqual(self.buyer_thread.buyer_unread, 1)

    @override_settings(**CONFIGURED)
    def test_pure_image_reply_lands_in_bm_thread_for_both_sides(self):
        with self._mock_get([file_reply(fingerprint=102)]):
            result = pull_merchant_chat(self.chat_thread)

        self.assertEqual(result["imported"], 1)
        message = MerchantChatMessage.objects.get(thread=self.chat_thread)
        self.assertEqual(message.sender_kind, MerchantChatMessage.SenderKind.SUPPORT)
        self.assertEqual(message.body, "")
        self.assertEqual(message.image_url, CRISP_IMAGE_URL)
        self.assertEqual(message.image_urls, [CRISP_IMAGE_URL])
        self.chat_thread.refresh_from_db()
        # 买家与商家都该有未读（商家端红标靠 merchant_unread）。
        self.assertEqual(self.chat_thread.buyer_unread, 1)
        self.assertEqual(self.chat_thread.merchant_unread, 1)

    @override_settings(**CONFIGURED)
    def test_pure_image_reply_lands_in_merchant_platform_thread(self):
        with self._mock_get([file_reply(fingerprint=103)]):
            result = pull_conversation(self.conversation)

        self.assertEqual(result["imported"], 1)
        message = SupportMessage.objects.get()
        self.assertEqual(message.sender, SupportMessage.Sender.PLATFORM)
        self.assertEqual(message.text, "")
        self.assertEqual(message.images, [CRISP_IMAGE_URL])
        self.conversation.refresh_from_db()
        self.assertIsNotNone(self.conversation.last_message_at)

    @override_settings(**CONFIGURED)
    def test_text_and_image_replies_both_stored(self):
        with self._mock_get([text_reply(fingerprint=104, content="这是实物图"), file_reply(fingerprint=105)]):
            pull_conversation(self.conversation)

        messages = list(SupportMessage.objects.order_by("pk"))
        self.assertEqual(messages[0].text, "这是实物图")
        self.assertEqual(messages[0].images, [])
        self.assertEqual(messages[1].text, "")
        self.assertEqual(messages[1].images, [CRISP_IMAGE_URL])

    @override_settings(**CONFIGURED)
    def test_file_content_object_is_not_dumped_into_body(self):
        """回归：``content`` 是对象时不能 ``str()`` 成 Python repr 灌进正文。"""

        with self._mock_get([file_reply(fingerprint=106)]):
            pull_support_chat(self.buyer_thread)

        message = SupportChatMessage.objects.get()
        self.assertNotIn("name", message.body)
        self.assertEqual(message.body, "")

    @override_settings(**CONFIGURED)
    def test_text_message_attachments_are_also_images(self):
        item = {
            **text_reply(fingerprint=107, content="见附件"),
            "attachments": [
                {"name": "a.jpg", "type": "image/jpeg", "url": "https://cdn.joybuy.test/a.jpg"}
            ],
        }
        with self._mock_get([item]):
            pull_support_chat(self.buyer_thread)

        message = SupportChatMessage.objects.get()
        self.assertEqual(message.body, "见附件")
        self.assertEqual(message.image_urls, ["https://cdn.joybuy.test/a.jpg"])

    @override_settings(**CONFIGURED)
    def test_repeated_pull_does_not_duplicate_image_message(self):
        with self._mock_get([file_reply(fingerprint=108)]):
            pull_support_chat(self.buyer_thread)
        SupportChatThread.objects.filter(pk=self.buyer_thread.pk).update(
            last_inbound_at=timezone.now() - timedelta(seconds=30), inbound_cursor_ms=None
        )
        with self._mock_get([file_reply(fingerprint=108)]):
            result = pull_support_chat(self.buyer_thread)

        self.assertEqual(result["imported"], 0)
        self.assertEqual(SupportChatMessage.objects.count(), 1)


class CrispInboundTypeFilterTests(TestCase):
    def test_file_message_counts_as_operator_reply(self):
        self.assertTrue(crisp_inbound.is_operator_reply(file_reply()))

    def test_non_user_facing_types_are_ignored(self):
        for kind in ("note", "picker", "field", "carousel", "event"):
            item = {**text_reply(), "type": kind}
            self.assertFalse(crisp_inbound.is_operator_reply(item), kind)

    def test_mirrored_file_message_is_not_replayed(self):
        """我们镜像过去的图片消息（from=operator 但没有 user_id）不能被当成人工回复。"""

        item = {**file_reply(), "user": {"type": "website", "nickname": "演示店铺"}}
        self.assertFalse(crisp_inbound.is_operator_reply(item))

    def test_message_body_handles_object_content(self):
        self.assertEqual(crisp_inbound._message_body(file_reply()), "")
        self.assertEqual(crisp_inbound._message_body(text_reply(content=" 正文 ")), "正文")

    def test_message_images_only_accepts_media_or_absolute_urls(self):
        self.assertEqual(crisp_inbound._message_images(file_reply()), [CRISP_IMAGE_URL])
        self.assertEqual(
            crisp_inbound._message_images({**file_reply(), "content": {"url": "javascript:alert(1)"}}),
            [],
        )
        self.assertEqual(
            crisp_inbound._message_images(
                {**file_reply(), "content": {"url": "https://cdn.joybuy.test/a.png"}}
            ),
            ["https://cdn.joybuy.test/a.png"],
        )


# --------------------------------------------------------------------------
# 缺陷 3：Crisp 回复后商家端没有未读红标
# --------------------------------------------------------------------------


class MerchantUnreadTests(CrispInboundImageBase):
    def _login_merchant(self) -> None:
        staff = StaffAccount.objects.create(
            email="unread-staff@joybuy.test",
            display_name="商家老板",
            status=StaffAccount.Status.ACTIVE,
        )
        staff.set_password("Staff#2026pass")
        staff.save()
        MerchantMembership.objects.create(
            merchant=self.merchant,
            staff=staff,
            role=MerchantRole.objects.get(code="merchant_owner"),
            status="ACTIVE",
        )
        token, _session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token
        self.client.cookies["joybuy_admin_session"] = token

    def test_never_read_conversation_does_not_count_all_history(self):
        """``merchant_last_read_at`` 为空时以会话创建时间兜底，历史旧消息不算未读。"""

        from merchant_ops.views_merchant_inbox import _merchant_unread

        stale = SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.PLATFORM,
            text="很久以前的历史",
        )
        SupportMessage.objects.filter(pk=stale.pk).update(
            created_at=self.conversation.created_at - timedelta(days=3)
        )
        SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.PLATFORM,
            text="客服刚回复",
        )
        self.assertIsNone(self.conversation.merchant_last_read_at)

        self.assertEqual(_merchant_unread(self.conversation), 1)

    @override_settings(**CONFIGURED)
    def test_merchant_conversation_list_shows_unread_after_crisp_reply(self):
        self._login_merchant()
        with self._mock_get([text_reply(fingerprint=201, content="客服在 Crisp 回复")]):
            response = self.client.get(
                "/api/v1/merchant/conversations",
                HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
            )

        self.assertEqual(response.status_code, 200, response.content)
        items = response.json()["items"]
        support_row = next(
            row for row in items if row["kind"] == SupportConversation.Kind.PLATFORM_SUPPORT
        )
        self.assertEqual(support_row["unread"], 1)
        self.assertEqual(support_row["merchant_unread"], 1)
        self.assertEqual(response.json()["support_unread"], 1)
        self.assertEqual(support_row["last_message"], "客服在 Crisp 回复")

    @override_settings(**CONFIGURED)
    def test_opening_conversation_clears_unread(self):
        self._login_merchant()
        SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.PLATFORM,
            text="待读回复",
        )
        with self._mock_get([]):
            response = self.client.get(
                f"/api/v1/merchant/conversations/{self.conversation.public_id}",
                HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
            )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["conversation"]["unread"], 0)
        self.conversation.refresh_from_db()
        self.assertIsNotNone(self.conversation.merchant_last_read_at)

    @override_settings(**CONFIGURED)
    def test_conversation_list_preview_handles_image_only_last_message(self):
        """列表预览：最后一条是纯图片时给「[图片]」+ 三个图片字段（前端任一可用）。"""

        self._login_merchant()
        SupportMessage.objects.create(
            conversation=self.conversation,
            sender=SupportMessage.Sender.PLATFORM,
            text="",
            images=[CRISP_IMAGE_URL],
        )
        with self._mock_get([]):
            response = self.client.get(
                "/api/v1/merchant/conversations",
                HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
            )

        self.assertEqual(response.status_code, 200, response.content)
        row = next(
            item
            for item in response.json()["items"]
            if item["kind"] == SupportConversation.Kind.PLATFORM_SUPPORT
        )
        self.assertEqual(row["last_message"], "[图片]")
        self.assertEqual(row["last_message_images"], [CRISP_IMAGE_URL])
        self.assertEqual(row["last_message_image_urls"], [CRISP_IMAGE_URL])
        self.assertEqual(row["last_message_image"], CRISP_IMAGE_URL)

    @override_settings(**CONFIGURED)
    def test_merchant_chat_list_exposes_merchant_unread_after_crisp_reply(self):
        self._login_merchant()
        with self._mock_get([text_reply(fingerprint=202, content="客服回复买家")]):
            pull_merchant_chat(self.chat_thread)

        response = self.client.get(
            "/api/v1/merchant/chats",
            HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
        )

        self.assertEqual(response.status_code, 200, response.content)
        row = response.json()["items"][0]
        self.assertEqual(row["unread"], 1)
        self.assertEqual(row["merchant_unread"], 1)
        self.assertEqual(row["last_message"], "客服回复买家")

    @override_settings(**CONFIGURED)
    def test_merchant_chat_detail_clears_unread_and_returns_images(self):
        self._login_merchant()
        with self._mock_get([file_reply(fingerprint=203)]):
            pull_merchant_chat(self.chat_thread)

        response = self.client.get(
            f"/api/v1/merchant/chats/{self.chat_thread.public_id}/messages",
            HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
        )

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["thread"]["unread"], 0)
        self.assertEqual(body["messages"][0]["image_urls"], [CRISP_IMAGE_URL])
        self.assertEqual(body["messages"][0]["image_url"], CRISP_IMAGE_URL)

    @override_settings(**CONFIGURED)
    def test_merchant_inbox_detail_renders_crisp_images(self):
        self._login_merchant()
        with self._mock_get([file_reply(fingerprint=204)]):
            response = self.client.get(
                f"/api/v1/merchant/conversations/{self.conversation.public_id}",
                HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
            )

        self.assertEqual(response.status_code, 200, response.content)
        messages = response.json()["conversation"]["messages"]
        self.assertEqual(messages[0]["images"], [CRISP_IMAGE_URL])
        self.assertEqual(messages[0]["image_urls"], [CRISP_IMAGE_URL])
        self.assertEqual(messages[0]["image_url"], CRISP_IMAGE_URL)


class BuyerSupportChatImageReadTests(CrispInboundImageBase):
    @override_settings(**CONFIGURED)
    def test_buyer_support_chat_returns_crisp_image(self):
        with self._mock_get([file_reply(fingerprint=301)]):
            pull_support_chat(self.buyer_thread)

        from accounts_buyers.services import create_buyer_session

        token, _session = create_buyer_session(
            account=self.buyer, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies["joybuy_buyer_session"] = token
        with self._mock_get([]):
            response = self.client.get("/api/v1/account/support-chat/messages")

        self.assertEqual(response.status_code, 200, response.content)
        rows = response.json()["messages"]
        self.assertEqual(rows[0]["image_urls"], [CRISP_IMAGE_URL])
        self.assertEqual(rows[0]["image_url"], CRISP_IMAGE_URL)
        self.assertEqual(rows[0]["body"], "")
