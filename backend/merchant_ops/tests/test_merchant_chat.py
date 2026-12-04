"""用户 ↔ 商家会话（需求 19 / 批次 V2）测试。

覆盖：
1. 白名单门禁：非白名单建会话/读/发一律 403 ``NOT_WHITELISTED``，未登录 401；
2. 会话幂等：同一买家同一商家重复建会话返回同一条；
3. 消息收发与未读计数、``after`` 增量；
4. 越权：买家 A 看不到 B 的会话/消息，商家 X 看不到 Y 的会话；
5. Crisp 镜像：thread_key ``bm:{buyer}:{merchant}``、sender_kind、body 前缀、
   ``crisp_status`` 回写；镜像抛错不影响消息落库；
6. 买家 session payload 下发 ``purchase_whitelisted``。

Crisp 全部 mock：测试绝不真连外网。
"""

import json
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session
from catalog.models import LocalCategory, Spu
from merchant_ops import crisp_mirror
from merchant_ops.models import MerchantChatMessage, MerchantChatThread
from merchants.models import Merchant, MerchantMembership, MerchantRole

THREADS_URL = "/api/v1/account/merchant-chat/threads"
MERCHANT_CHATS_URL = "/api/v1/merchant/chats"
BUYER_PASSWORD = "Buyer#2026pass"
STAFF_PASSWORD = "Staff#2026pass"


def messages_url(thread_or_id) -> str:
    public_id = getattr(thread_or_id, "public_id", thread_or_id)
    return f"{THREADS_URL}/{public_id}/messages"


def merchant_messages_url(thread_or_id) -> str:
    public_id = getattr(thread_or_id, "public_id", thread_or_id)
    return f"{MERCHANT_CHATS_URL}/{public_id}/messages"


class MerchantChatTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner_role = MerchantRole.objects.get(code="merchant_owner")
        cls.shop = Merchant.objects.create(
            slug="chat-shop",
            display_name="会话测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCHAT00001",
        )
        cls.other_shop = Merchant.objects.create(
            slug="chat-other-shop",
            display_name="别家会话店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MCHAT00002",
        )

        cls.staff = StaffAccount.objects.create(
            email="chat-seller@joybuy.test", display_name="会话店长", status="ACTIVE"
        )
        cls.staff.set_password(STAFF_PASSWORD)
        cls.staff.save()
        MerchantMembership.objects.create(
            merchant=cls.shop, staff=cls.staff, role=cls.owner_role, status="ACTIVE"
        )

        cls.other_staff = StaffAccount.objects.create(
            email="chat-other-seller@joybuy.test", display_name="别家店长", status="ACTIVE"
        )
        cls.other_staff.set_password(STAFF_PASSWORD)
        cls.other_staff.save()
        MerchantMembership.objects.create(
            merchant=cls.other_shop,
            staff=cls.other_staff,
            role=cls.owner_role,
            status="ACTIVE",
        )

    def setUp(self):
        self.client.cookies.clear()
        self.buyer = self._make_buyer("chat-buyer@joybuy.test", display_name="小明")
        self.other_buyer = self._make_buyer("chat-other-buyer@joybuy.test", display_name="小红")

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _make_buyer(self, email, *, display_name="", whitelisted=True):
        buyer = BuyerAccount(email=email, password="x", display_name=display_name)
        buyer.set_password(BUYER_PASSWORD)
        buyer.purchase_whitelisted = whitelisted
        buyer.save()
        return buyer

    def _login_buyer(self, buyer=None):
        token, _session = create_buyer_session(
            account=buyer or self.buyer, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies["joybuy_buyer_session"] = token

    def _login_staff(self, staff=None):
        token, _session = create_staff_session(
            staff=staff or self.staff,
            ip_address="127.0.0.1",
            user_agent="test",
            totp_verified=True,
        )
        self.client.cookies["joybuy_staff_session"] = token

    def _post_json(self, path, payload, *, merchant=None, headers=None):
        kwargs = dict(headers or {})
        if merchant is not None:
            kwargs["HTTP_X_MERCHANT_ID"] = str(merchant.public_id)
        return self.client.post(
            path, data=json.dumps(payload), content_type="application/json", **kwargs
        )

    def _get(self, path, *, merchant=None, headers=None):
        kwargs = dict(headers or {})
        if merchant is not None:
            kwargs["HTTP_X_MERCHANT_ID"] = str(merchant.public_id)
        return self.client.get(path, **kwargs)

    def _create_thread(self, *, buyer=None, merchant=None):
        self._login_buyer(buyer)
        response = self._post_json(THREADS_URL, {"merchant": (merchant or self.shop).slug})
        self.assertEqual(response.status_code, 201, response.content)
        return MerchantChatThread.objects.get(public_id=response.json()["thread"]["id"])

    def _send_buyer_message(self, thread, body):
        self._login_buyer(thread.buyer)
        return self._post_json(messages_url(thread), {"body": body})


class BuyerChatGateTests(MerchantChatTestBase):
    def test_create_thread_requires_login(self):
        response = self._post_json(THREADS_URL, {"merchant": self.shop.slug})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "BUYER_AUTH_REQUIRED")

    def test_non_whitelisted_buyer_is_rejected(self):
        buyer = self._make_buyer("chat-blocked@joybuy.test", whitelisted=False)
        self._login_buyer(buyer)
        response = self._post_json(THREADS_URL, {"merchant": self.shop.slug})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "NOT_WHITELISTED")
        self.assertEqual(MerchantChatThread.objects.count(), 0)

    def test_non_whitelisted_buyer_cannot_read_or_send(self):
        thread = self._create_thread()
        self._login_buyer(self.buyer)
        self._post_json(messages_url(thread), {"body": "先发一条"})
        BuyerAccount.objects.filter(pk=self.buyer.pk).update(purchase_whitelisted=False)

        self._login_buyer(self.buyer)
        read = self._get(messages_url(thread))
        self.assertEqual(read.status_code, 403)
        self.assertEqual(read.json()["error"]["code"], "NOT_WHITELISTED")
        send = self._post_json(messages_url(thread), {"body": "被拦"})
        self.assertEqual(send.status_code, 403)
        self.assertEqual(send.json()["error"]["code"], "NOT_WHITELISTED")
        self.assertEqual(MerchantChatMessage.objects.count(), 1)

    def test_unknown_merchant_returns_404(self):
        self._login_buyer()
        response = self._post_json(THREADS_URL, {"merchant": "no-such-shop"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_NOT_FOUND")

    def test_missing_merchant_returns_400(self):
        self._login_buyer()
        response = self._post_json(THREADS_URL, {})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_REQUIRED")

    def test_create_thread_is_idempotent(self):
        self._login_buyer()
        first = self._post_json(THREADS_URL, {"merchant": self.shop.slug})
        second = self._post_json(THREADS_URL, {"merchant": self.shop.slug})
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(first.json()["thread"]["id"], second.json()["thread"]["id"])
        self.assertEqual(MerchantChatThread.objects.count(), 1)
        payload = first.json()["thread"]
        self.assertEqual(payload["merchant"]["public_id"], self.shop.public_id)
        self.assertEqual(payload["merchant"]["display_name"], "会话测试店")
        self.assertEqual(payload["unread"], 0)
        self.assertIsNone(payload["last_message_at"])


class BuyerChatMessageTests(MerchantChatTestBase):
    def test_send_message_updates_thread_and_merchant_unread(self):
        thread = self._create_thread()
        response = self._send_buyer_message(thread, "这个支持 220V 吗？")
        self.assertEqual(response.status_code, 201, response.content)
        message = MerchantChatMessage.objects.get()
        self.assertEqual(message.sender_kind, MerchantChatMessage.SenderKind.BUYER)
        self.assertEqual(message.body, "这个支持 220V 吗？")
        thread.refresh_from_db()
        self.assertEqual(thread.merchant_unread, 1)
        self.assertEqual(thread.buyer_unread, 0)
        self.assertIsNotNone(thread.last_message_at)
        self.assertEqual(response.json()["message"]["id"], message.pk)

    def test_blank_and_too_long_body_rejected(self):
        thread = self._create_thread()
        blank = self._send_buyer_message(thread, "   ")
        self.assertEqual(blank.status_code, 400)
        self.assertEqual(blank.json()["error"]["code"], "MESSAGE_EMPTY")
        too_long = self._send_buyer_message(thread, "字" * 2001)
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json()["error"]["code"], "MESSAGE_TOO_LONG")
        self.assertEqual(MerchantChatMessage.objects.count(), 0)

    def test_after_returns_only_newer_messages(self):
        thread = self._create_thread()
        first = self._send_buyer_message(thread, "第一条")
        self.assertEqual(first.status_code, 201)
        first_id = first.json()["message"]["id"]
        old_time = timezone.now() - timedelta(minutes=10)
        MerchantChatMessage.objects.filter(pk=first_id).update(created_at=old_time)

        second = self._send_buyer_message(thread, "第二条")
        self.assertEqual(second.status_code, 201)

        self._login_buyer()
        response = self._get(messages_url(thread))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["messages"]), 2)

        incremental = self.client.get(messages_url(thread), {"after": old_time.isoformat()})
        self.assertEqual(incremental.status_code, 200)
        bodies = [row["body"] for row in incremental.json()["messages"]]
        self.assertEqual(bodies, ["第二条"])

    def test_after_rejects_invalid_iso(self):
        thread = self._create_thread()
        self._login_buyer()
        response = self.client.get(messages_url(thread), {"after": "not-a-date"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "AFTER_INVALID")

    def test_list_threads_sorted_by_last_message(self):
        thread_a = self._create_thread(merchant=self.shop)
        thread_b = self._create_thread(merchant=self.other_shop)
        MerchantChatThread.objects.filter(pk=thread_a.pk).update(
            last_message_at=timezone.now() - timedelta(minutes=5)
        )
        MerchantChatThread.objects.filter(pk=thread_b.pk).update(last_message_at=timezone.now())
        self._login_buyer()
        response = self._get(THREADS_URL)
        self.assertEqual(response.status_code, 200)
        ids = [row["id"] for row in response.json()["items"]]
        self.assertEqual(ids, [str(thread_b.public_id), str(thread_a.public_id)])

    def test_other_buyer_cannot_access_thread(self):
        thread = self._create_thread()
        self._login_buyer(self.other_buyer)
        read = self._get(messages_url(thread))
        self.assertEqual(read.status_code, 404)
        self.assertEqual(read.json()["error"]["code"], "THREAD_NOT_FOUND")
        send = self._post_json(messages_url(thread), {"body": "越权消息"})
        self.assertEqual(send.status_code, 404)
        self.assertEqual(MerchantChatMessage.objects.count(), 0)


class MerchantChatSideTests(MerchantChatTestBase):
    def test_merchant_list_only_contains_own_threads(self):
        own = self._create_thread()
        self._send_buyer_message(own, "给本店的消息")
        foreign = self._create_thread(buyer=self.other_buyer, merchant=self.other_shop)
        self._send_buyer_message(foreign, "给别家的消息")

        self._login_staff()
        response = self._get(MERCHANT_CHATS_URL, merchant=self.shop)
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["total"], 1)
        item = payload["items"][0]
        self.assertEqual(item["id"], str(own.public_id))
        self.assertEqual(item["buyer"]["display_name"], "小明")
        self.assertEqual(item["unread"], 1)
        self.assertEqual(item["last_message"], "给本店的消息")

        self._login_staff(self.other_staff)
        other_payload = self._get(MERCHANT_CHATS_URL, merchant=self.other_shop).json()
        self.assertEqual(other_payload["total"], 1)
        self.assertEqual(other_payload["items"][0]["id"], str(foreign.public_id))

    def test_empty_thread_hidden_until_first_message(self):
        """2026-12-03：买家只「打开面板」建的空线程不在商家端列表出现。

        Crisp 删掉整段会话后，买家面板一刷新就会 get_or_create 把空线程建回来；
        不过滤的话商家端会出现「（暂无消息）」的僵尸会话（名称/商品上下文还是旧的）。
        """

        empty = self._create_thread()
        self.assertEqual(MerchantChatMessage.objects.count(), 0)

        self._login_staff()
        payload = self._get(MERCHANT_CHATS_URL, merchant=self.shop).json()
        self.assertEqual(payload["total"], 0, "零消息线程不该出现在商家端列表")

        # 买家真发了第一条消息 → 立刻出现
        self._login_buyer()
        self._send_buyer_message(empty, "在吗")
        self._login_staff()
        payload = self._get(MERCHANT_CHATS_URL, merchant=self.shop).json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["id"], str(empty.public_id))

    def test_other_merchant_cannot_read_thread(self):
        thread = self._create_thread()
        self._send_buyer_message(thread, "只给本店")
        self._login_staff(self.other_staff)
        response = self._get(merchant_messages_url(thread), merchant=self.other_shop)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "THREAD_NOT_FOUND")

    def test_merchant_read_clears_unread_and_marks_messages_read(self):
        thread = self._create_thread()
        self._send_buyer_message(thread, "第一条")
        self._send_buyer_message(thread, "第二条")
        thread.refresh_from_db()
        self.assertEqual(thread.merchant_unread, 2)

        self._login_staff()
        response = self._get(merchant_messages_url(thread), merchant=self.shop)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(len(body["messages"]), 2)
        self.assertEqual(body["thread"]["unread"], 0)
        thread.refresh_from_db()
        self.assertEqual(thread.merchant_unread, 0)
        self.assertEqual(thread.messages.filter(read_at__isnull=True).count(), 0)

    def test_merchant_reply_reaches_buyer(self):
        thread = self._create_thread()
        self._send_buyer_message(thread, "能开专票吗？")

        self._login_staff()
        reply = self._post_json(
            merchant_messages_url(thread), {"body": "可以开专票"}, merchant=self.shop
        )
        self.assertEqual(reply.status_code, 201, reply.content)
        self.assertEqual(
            reply.json()["message"]["sender_kind"],
            MerchantChatMessage.SenderKind.MERCHANT,
        )
        thread.refresh_from_db()
        self.assertEqual(thread.buyer_unread, 1)
        self.assertEqual(thread.merchant_unread, 1)  # 之前没打开过会话

        self._login_buyer(self.buyer)
        response = self._get(messages_url(thread))
        self.assertEqual(response.status_code, 200)
        rows = response.json()["messages"]
        self.assertEqual([row["body"] for row in rows], ["能开专票吗？", "可以开专票"])
        self.assertEqual(rows[1]["sender_kind"], "merchant")
        self.assertEqual(response.json()["thread"]["unread"], 0)
        thread.refresh_from_db()
        self.assertEqual(thread.buyer_unread, 0)
        self.assertIsNotNone(thread.messages.get(sender_kind="merchant").read_at)

    def test_merchant_reply_validation(self):
        thread = self._create_thread()
        self._login_staff()
        blank = self._post_json(merchant_messages_url(thread), {"body": "  "}, merchant=self.shop)
        self.assertEqual(blank.status_code, 400)
        self.assertEqual(blank.json()["error"]["code"], "MESSAGE_EMPTY")
        too_long = self._post_json(
            merchant_messages_url(thread), {"body": "字" * 2001}, merchant=self.shop
        )
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json()["error"]["code"], "MESSAGE_TOO_LONG")


class ChatImageMessageTests(MerchantChatTestBase):
    """需求 2：消息带图片（文字/图片至少一个，图片地址白名单）。"""

    IMAGE = "/media/reviews/original/aa/bb/chat.png"

    def test_merchant_can_send_image_only_message(self):
        thread = self._create_thread()
        self._login_staff()
        response = self._post_json(
            merchant_messages_url(thread), {"image_url": self.IMAGE}, merchant=self.shop
        )
        self.assertEqual(response.status_code, 201, response.content)
        message = MerchantChatMessage.objects.get()
        self.assertEqual(message.body, "")
        self.assertEqual(message.image_url, self.IMAGE)
        self.assertEqual(response.json()["message"]["image_url"], self.IMAGE)

    def test_buyer_text_with_image_is_visible_to_merchant(self):
        thread = self._create_thread()
        response = self._post_json(
            messages_url(thread),
            {"body": "图里这个颜色还有吗", "image_url": "https://cdn.example.com/a.png"},
        )
        self.assertEqual(response.status_code, 201, response.content)

        self._login_staff()
        detail = self._get(merchant_messages_url(thread), merchant=self.shop)
        self.assertEqual(detail.status_code, 200, detail.content)
        row = detail.json()["messages"][0]
        self.assertEqual(row["body"], "图里这个颜色还有吗")
        self.assertEqual(row["image_url"], "https://cdn.example.com/a.png")

    def test_text_and_image_both_empty_rejected(self):
        thread = self._create_thread()
        response = self._send_buyer_message(thread, "")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "MESSAGE_EMPTY")
        self.assertEqual(MerchantChatMessage.objects.count(), 0)

    def test_image_url_scheme_is_whitelisted(self):
        thread = self._create_thread()
        for bad in ("data:image/png;base64,AAAA", "javascript:alert(1)", "/etc/passwd"):
            with_image = self._post_json(messages_url(thread), {"image_url": bad})
            self.assertEqual(with_image.status_code, 400, bad)
            self.assertEqual(with_image.json()["error"]["code"], "IMAGE_URL_INVALID")
        self.assertEqual(MerchantChatMessage.objects.count(), 0)

    def test_image_url_too_long_rejected(self):
        thread = self._create_thread()
        response = self._post_json(
            messages_url(thread), {"image_url": "/media/" + "a" * 600}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "IMAGE_URL_TOO_LONG")

    def test_buyer_can_send_multiple_images_in_one_message(self):
        """X2-06 6.4：一条消息可带多图，图片以数组存/取，image_url 保留首图。"""

        thread = self._create_thread()
        urls = [f"/media/chats/original/aa/bb/{index}.png" for index in range(3)]
        response = self._post_json(
            messages_url(thread), {"body": "三个颜色", "image_urls": urls}
        )
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()["message"]
        self.assertEqual(body["image_urls"], urls)
        self.assertEqual(body["image_url"], urls[0])

        message = MerchantChatMessage.objects.get()
        self.assertEqual(message.image_urls, urls)
        self.assertEqual(message.image_url, urls[0])

        # 商家端读取同样拿到数组（列表预览用 last_message_images）
        self._login_staff()
        detail = self._get(merchant_messages_url(thread), merchant=self.shop)
        self.assertEqual(detail.json()["messages"][0]["image_urls"], urls)
        listing = self._get("/api/v1/merchant/chats", merchant=self.shop)
        self.assertEqual(listing.json()["items"][0]["last_message_images"], urls)

    def test_more_than_nine_images_rejected(self):
        thread = self._create_thread()
        urls = [f"/media/chats/original/aa/bb/{index}.png" for index in range(10)]
        response = self._post_json(messages_url(thread), {"image_urls": urls})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "CHAT_IMAGE_LIMIT_EXCEEDED")
        self.assertEqual(MerchantChatMessage.objects.count(), 0)

    def test_image_urls_must_be_a_list(self):
        thread = self._create_thread()
        response = self._post_json(messages_url(thread), {"image_urls": self.IMAGE})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "IMAGE_URLS_INVALID")

    def test_legacy_single_image_still_returned_as_array(self):
        thread = self._create_thread()
        response = self._post_json(messages_url(thread), {"image_url": self.IMAGE})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["message"]["image_urls"], [self.IMAGE])


class ChatProductContextTests(MerchantChatTestBase):
    """需求 3：买家当前咨询的商品上下文（覆盖式），商家端刷新即切换。"""

    def _spu(self, price="19.99"):
        return Spu.objects.create(retail_price=price)

    def test_buyer_product_is_saved_and_returned_to_merchant(self):
        spu = self._spu()
        self._login_buyer()
        response = self._post_json(
            THREADS_URL, {"merchant": self.shop.slug, "product": str(spu.public_id)}
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            response.json()["thread"]["context_product"]["id"], str(spu.public_id)
        )
        thread = MerchantChatThread.objects.get()
        self.assertEqual(thread.context_spu_public_id, str(spu.public_id))
        self.assertTrue(thread.context_snapshot.get("name", "").startswith("SPU "))

        # 2026-12-03：商家端列表只展示「至少有一条消息」的会话，
        # 所以这里先让买家发一条，再验证商品上下文随行下发。
        self._login_buyer()
        self._post_json(messages_url(thread), {"body": "这个多少钱"})
        self._login_staff()
        listed = self._get(MERCHANT_CHATS_URL, merchant=self.shop)
        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertEqual(
            listed.json()["items"][0]["context_product"]["id"], str(spu.public_id)
        )

    def test_context_switches_when_buyer_changes_product(self):
        spu_a = self._spu("19.99")
        spu_b = self._spu("29.99")
        thread = self._create_thread()
        self._post_json(messages_url(thread), {"body": "问 A", "product": str(spu_a.public_id)})
        thread.refresh_from_db()
        self.assertEqual(thread.context_spu_public_id, str(spu_a.public_id))

        self._post_json(messages_url(thread), {"body": "换成 B", "product": str(spu_b.public_id)})
        thread.refresh_from_db()
        self.assertEqual(thread.context_spu_public_id, str(spu_b.public_id))
        self.assertEqual(thread.context_snapshot.get("price"), "29.99")

        self._login_staff()
        listed = self._get(MERCHANT_CHATS_URL, merchant=self.shop).json()["items"][0]
        self.assertEqual(listed["context_product"]["id"], str(spu_b.public_id))
        self.assertEqual(listed["context_product"]["price"], "29.99")

    def test_context_snapshot_survives_product_deletion(self):
        spu = self._spu()
        thread = self._create_thread()
        self._post_json(messages_url(thread), {"body": "问完就下架", "product": str(spu.public_id)})
        thread.refresh_from_db()
        snapshot_name = thread.context_snapshot["name"]
        spu.delete()

        self._login_staff()
        listed = self._get(MERCHANT_CHATS_URL, merchant=self.shop)
        self.assertEqual(listed.status_code, 200, listed.content)
        context = listed.json()["items"][0]["context_product"]
        self.assertEqual(context["id"], thread.context_spu_public_id)
        self.assertEqual(context["name"], snapshot_name)

    def test_unknown_product_keeps_previous_context(self):
        spu = self._spu()
        thread = self._create_thread()
        self._post_json(messages_url(thread), {"body": "先问 A", "product": str(spu.public_id)})
        response = self._post_json(
            messages_url(thread),
            {"body": "带个不存在的商品", "product": "00000000-0000-0000-0000-000000000000"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        thread.refresh_from_db()
        self.assertEqual(thread.context_spu_public_id, str(spu.public_id))


class ChatProductContextCategoryLocaleTests(MerchantChatTestBase):
    """2026-12-04 用户实测：英文模式消息中心商品条的品类仍是中文。

    聊天上下文快照里只存原文（中文）品类，读的时候必须按请求语言覆盖；
    标题/品类都用一次 IN 查询批量取，不允许逐线程查。
    """

    ZH_CATEGORY = "厨房与餐厅用品"
    EN_CATEGORY = "Kitchen & Dining"

    def setUp(self):
        super().setUp()
        self.category = LocalCategory.objects.create(
            name="Kitchen",
            name_zh=self.ZH_CATEGORY,
            name_en=self.EN_CATEGORY,
            slug="chat-kitchen",
            path="chat-kitchen",
        )
        self.spu = Spu.objects.create(
            retail_price="19.99", local_category=self.category
        )

    def _thread_with_product(self, *, buyer=None):
        """买家带商品建会话并发出第一条消息（商家端列表只显示有消息的线程）。"""

        thread = self._create_thread(buyer=buyer)
        self._post_json(
            messages_url(thread),
            {"body": "这个多少钱", "product": str(self.spu.public_id)},
        )
        thread.refresh_from_db()
        self.assertEqual(thread.context_snapshot.get("category"), self.ZH_CATEGORY)
        return thread

    def _merchant_category(self, thread, *, lang=None, accept_language=None):
        headers = {}
        if accept_language:
            headers["HTTP_ACCEPT_LANGUAGE"] = accept_language
        path = MERCHANT_CHATS_URL + (f"?lang={lang}" if lang else "")
        payload = self._get(path, merchant=self.shop, headers=headers).json()
        row = next(item for item in payload["items"] if item["id"] == str(thread.public_id))
        return row["context_product"]["category"]

    def test_merchant_list_category_follows_lang_query(self):
        thread = self._thread_with_product()
        self._login_staff()
        self.assertEqual(self._merchant_category(thread, lang="en"), self.EN_CATEGORY)
        self.assertEqual(self._merchant_category(thread, lang="zh"), self.ZH_CATEGORY)
        # 不带语言：沿用历史口径（中文）。
        self.assertEqual(self._merchant_category(thread), self.ZH_CATEGORY)

    def test_merchant_list_category_follows_accept_language(self):
        thread = self._thread_with_product()
        self._login_staff()
        self.assertEqual(
            self._merchant_category(thread, accept_language="en-GB"), self.EN_CATEGORY
        )

    def test_merchant_messages_category_follows_locale(self):
        thread = self._thread_with_product()
        self._login_staff()
        en = self._get(
            merchant_messages_url(thread) + "?lang=en",
            merchant=self.shop,
        ).json()
        self.assertEqual(en["thread"]["context_product"]["category"], self.EN_CATEGORY)
        zh = self._get(merchant_messages_url(thread), merchant=self.shop).json()
        self.assertEqual(zh["thread"]["context_product"]["category"], self.ZH_CATEGORY)

    def test_merchant_reply_response_category_is_localized(self):
        """发完消息前端会用响应覆盖 contextProduct，不能跳回中文。"""

        thread = self._thread_with_product()
        self._login_staff()
        reply = self._post_json(
            merchant_messages_url(thread),
            {"body": "19.99"},
            merchant=self.shop,
            headers={"HTTP_ACCEPT_LANGUAGE": "en-GB"},
        )
        self.assertEqual(reply.status_code, 201, reply.content)
        self.assertEqual(
            reply.json()["thread"]["context_product"]["category"], self.EN_CATEGORY
        )

    def test_buyer_side_category_follows_locale(self):
        self._login_buyer()
        created = self._post_json(
            THREADS_URL,
            {"merchant": self.shop.slug, "product": str(self.spu.public_id)},
            headers={"HTTP_ACCEPT_LANGUAGE": "en-GB"},
        )
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(
            created.json()["thread"]["context_product"]["category"], self.EN_CATEGORY
        )

        thread = MerchantChatThread.objects.get()
        self._login_buyer()
        listing = self._get(THREADS_URL + "?lang=en").json()["items"][0]
        self.assertEqual(listing["context_product"]["category"], self.EN_CATEGORY)
        zh_listing = self._get(THREADS_URL).json()["items"][0]
        self.assertEqual(zh_listing["context_product"]["category"], self.ZH_CATEGORY)

        en_messages = self._get(messages_url(thread) + "?lang=en").json()
        self.assertEqual(
            en_messages["thread"]["context_product"]["category"], self.EN_CATEGORY
        )

    def test_category_lookup_is_batched(self):
        """品类是一次 IN 查询：查询数不随线程数增长（标题同口径）。"""

        def category_queries(thread_count):
            while MerchantChatThread.objects.count() > 0:
                MerchantChatThread.objects.all().delete()
            for index in range(thread_count):
                buyer = self._make_buyer(
                    f"chat-bulk-{thread_count}-{index}@joybuy.test"
                )
                self._thread_with_product(buyer=buyer)
            self._login_staff()
            with CaptureQueriesContext(connection) as captured:
                response = self._get(MERCHANT_CHATS_URL + "?lang=en", merchant=self.shop)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["total"], thread_count)
            sql = [row["sql"] for row in captured.captured_queries]
            # 只有一条 JOIN local_category 的批量查询（另外的 spu_translation 是标题）。
            return [
                statement
                for statement in sql
                if "local_category" in statement and "spu_translation" not in statement
            ]

        self.assertEqual(len(category_queries(2)), 1)
        self.assertEqual(len(category_queries(5)), 1)


class BuyerSessionWhitelistTests(MerchantChatTestBase):
    def test_session_payload_exposes_purchase_whitelisted(self):
        self._login_buyer(self.buyer)
        response = self._get("/api/v1/auth/buyer/session")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["account"]["purchase_whitelisted"])

        BuyerAccount.objects.filter(pk=self.buyer.pk).update(purchase_whitelisted=False)
        self._login_buyer(self.buyer)
        response = self._get("/api/v1/auth/buyer/session")
        self.assertFalse(response.json()["account"]["purchase_whitelisted"])
        # 既有字段不能被新增项影响。
        self.assertIn("display_name", response.json()["account"])
        self.assertIn("merchant_application_status", response.json()["account"])


class CrispMirrorWiringTests(MerchantChatTestBase):
    def test_buyer_message_is_mirrored_after_commit(self):
        thread = self._create_thread()
        with mock.patch.object(crisp_mirror, "mirror_message") as mirror:
            mirror.return_value = {"status": "skipped", "session_id": "", "error": ""}
            with self.captureOnCommitCallbacks(execute=True):
                response = self._send_buyer_message(thread, "镜像这条买家消息")
        self.assertEqual(response.status_code, 201, response.content)
        mirror.assert_called_once()
        kwargs = mirror.call_args.kwargs
        self.assertEqual(
            kwargs["thread_key"],
            f"bm:{self.buyer.public_id}:{self.shop.public_id}",
        )
        self.assertEqual(kwargs["sender_kind"], "user")
        self.assertEqual(kwargs["sender_name"], "小明")
        self.assertEqual(kwargs["body"], "镜像这条买家消息")
        # 会话 meta 标题 = 🟢 买家昵称 → 🟠 商家ID（客服端 Inbox 只认这个）+ 邮箱。
        self.assertEqual(kwargs["session_nickname"], f"🟢 小明 → 🟠 {self.shop.public_id}")
        self.assertEqual(kwargs["session_email"], "chat-buyer@joybuy.test")
        # 结构化元数据：bm 线程买家 + 商家都在，双方 public_id 都带上；场景打标签。
        self.assertEqual(
            kwargs["session_data"],
            {
                "thread": "bm",
                "scenario": "买家咨询商家",
                "buyer_id": self.buyer.public_id,
                "merchant_id": self.shop.public_id,
            },
        )
        self.assertEqual(kwargs["session_segments"], ["买家咨询商家"])
        message = MerchantChatMessage.objects.get()
        self.assertEqual(kwargs["message_id"], str(message.pk))
        message.refresh_from_db()
        self.assertEqual(message.crisp_status, MerchantChatMessage.CrispStatus.SKIPPED)

    def test_merchant_reply_is_mirrored_with_merchant_kind(self):
        thread = self._create_thread()
        self._send_buyer_message(thread, "先问一句")
        self._login_staff()
        with mock.patch.object(crisp_mirror, "mirror_message") as mirror:
            mirror.return_value = {"status": "sent", "session_id": "s1", "error": ""}
            with self.captureOnCommitCallbacks(execute=True):
                response = self._post_json(
                    merchant_messages_url(thread),
                    {"body": "商家回复"},
                    merchant=self.shop,
                )
        self.assertEqual(response.status_code, 201, response.content)
        mirror.assert_called_once()
        kwargs = mirror.call_args.kwargs
        self.assertEqual(
            kwargs["thread_key"],
            f"bm:{self.buyer.public_id}:{self.shop.public_id}",
        )
        self.assertEqual(kwargs["sender_kind"], "merchant")
        self.assertEqual(kwargs["sender_name"], self.shop.display_name)
        self.assertEqual(kwargs["body"], "商家回复")
        self.assertEqual(kwargs["session_nickname"], f"🟢 小明 → 🟠 {self.shop.public_id}")
        reply = MerchantChatMessage.objects.get(sender_kind="merchant")
        reply.refresh_from_db()
        self.assertEqual(reply.crisp_status, MerchantChatMessage.CrispStatus.SENT)

    def test_duplicate_mirror_result_is_recorded_as_sent(self):
        thread = self._create_thread()
        with mock.patch.object(crisp_mirror, "mirror_message") as mirror:
            mirror.return_value = {
                "status": crisp_mirror.STATUS_DUPLICATE,
                "session_id": "",
                "error": "",
            }
            with self.captureOnCommitCallbacks(execute=True):
                response = self._send_buyer_message(thread, "重复")
        self.assertEqual(response.status_code, 201, response.content)
        message = MerchantChatMessage.objects.get()
        message.refresh_from_db()
        self.assertEqual(message.crisp_status, MerchantChatMessage.CrispStatus.SENT)

    def test_mirror_crash_does_not_block_message(self):
        thread = self._create_thread()
        with mock.patch.object(crisp_mirror, "mirror_message") as mirror:
            mirror.side_effect = RuntimeError("crisp down")
            with self.captureOnCommitCallbacks(execute=True):
                response = self._send_buyer_message(thread, "镜像炸了也要落库")
        self.assertEqual(response.status_code, 201, response.content)
        message = MerchantChatMessage.objects.get()
        self.assertEqual(message.body, "镜像炸了也要落库")
        self.assertIsNone(message.crisp_status)
