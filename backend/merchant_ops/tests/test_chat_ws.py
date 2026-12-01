"""S-09 商家端聊天 WebSocket 测试（channels.testing.WebsocketCommunicator）。

覆盖范围（不测前端，不连真 Redis）：

1. 鉴权：无 cookie / 过期会话 → accept 后立即 close(4401)；开关关闭 → close(4403)；
2. 握手 hello：``shop_id`` 是店铺 public_id、``last_seq`` 为已有消息主键或 null；
3. 推送：channel layer ``group_send`` → 客户端收到 ``{"type":"message",...}``；
4. 心跳：``ping`` → ``pong`` 带服务端毫秒时间戳；
5. ``subscribe`` 收敛推送范围（切 tab 不发无关线程的消息，且不重建连接）；
6. 发送侧：``chat_events.publish_message`` 的组名/事件字段/seq 自动补全，
   以及**推送异常绝不影响 HTTP 结果**（HTTP 仍 201）。

用 ``TransactionTestCase``：consumer 跑在另一个线程/连接里，只有已提交的数据
它才看得见（``TestCase`` 的未提交事务会导致鉴权永远失败）。
"""

import asyncio
import json
import time
from unittest import mock

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.test import TransactionTestCase, override_settings

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session
from merchant_ops import chat_events
from merchant_ops.chat_events import group_name_for, publish_message
from merchant_ops.consumers import MerchantChatConsumer
from merchant_ops.models import MerchantChatMessage, MerchantChatThread
from merchants.models import Merchant, MerchantMembership, MerchantRole

WS_PATH = "/api/v1/ws/merchant/chat"
IN_MEMORY_LAYER = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}


class _FakeLayer:
    """替身 channel layer：同步记录 group_send 的 (组名, 事件)。"""

    def __init__(self, fail: bool = False):
        self.events: list[tuple[str, dict]] = []
        self.fail = fail

    async def group_send(self, group, event):
        if self.fail:
            raise RuntimeError("redis down")
        self.events.append((group, event))


@override_settings(
    CHAT_WS_ENABLED=True,
    CHANNEL_LAYERS=IN_MEMORY_LAYER,
)
class MerchantChatWebsocketTests(TransactionTestCase):
    def setUp(self):
        # 自建角色：TransactionTestCase 会 flush 整库（含数据迁移种下的系统角色），
        # 所以这里不依赖任何种子数据，测试顺序无关。
        self.role, _ = MerchantRole.objects.get_or_create(
            code="ws_test_merchant_owner", defaults={"name": "WS 测试店主角色"}
        )
        self.shop = Merchant.objects.create(
            slug="ws-chat-shop",
            display_name="WS 测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MWS0000001",
        )
        self.staff = StaffAccount.objects.create(
            email="ws-seller@joybuy.test", display_name="WS 店长", status="ACTIVE"
        )
        self.staff.set_password("Staff#2026pass")
        self.staff.save()
        MerchantMembership.objects.create(
            merchant=self.shop, staff=self.staff, role=self.role, status="ACTIVE"
        )
        self.token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _communicator(self, cookie: str | None = None, query: str = ""):
        headers = [(b"host", b"testserver")]
        if cookie is not None:
            headers.append((b"cookie", f"joybuy_staff_session={cookie}".encode()))
        return WebsocketCommunicator(
            MerchantChatConsumer.as_asgi(), f"{WS_PATH}{query}", headers=headers
        )

    def _login_cookie(self) -> str:
        return self.token

    # ------------------------------------------------------------------
    # 鉴权
    # ------------------------------------------------------------------
    def test_unauthenticated_closes_4401(self):
        async def flow():
            communicator = self._communicator()
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            output = await communicator.receive_output()
            self.assertEqual(output["type"], "websocket.close")
            self.assertEqual(output["code"], 4401)
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_expired_session_closes_4401(self):
        async def flow():
            communicator = self._communicator("not-a-real-token")
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            output = await communicator.receive_output()
            self.assertEqual(output["code"], 4401)
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_disabled_switch_closes_4403(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            output = await communicator.receive_output()
            self.assertEqual(output["code"], 4403)
            await communicator.disconnect()

        with override_settings(CHAT_WS_ENABLED=False):
            async_to_sync(flow)()

    # ------------------------------------------------------------------
    # 握手 / 心跳 / 推送
    # ------------------------------------------------------------------
    def test_hello_carries_shop_id_and_empty_seq(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            connected, _ = await communicator.connect()
            self.assertTrue(connected)
            hello = await communicator.receive_json_from()
            self.assertEqual(hello["type"], "hello")
            self.assertEqual(hello["shop_id"], str(self.shop.public_id))
            self.assertIsNone(hello["last_seq"])
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_hello_last_seq_is_latest_message_id(self):
        buyer = BuyerAccount.objects.create(
            email="ws-buyer@joybuy.test", display_name="买家", purchase_whitelisted=True
        )
        thread = MerchantChatThread.objects.create(buyer=buyer, merchant=self.shop)
        message = MerchantChatMessage.objects.create(
            thread=thread, sender_kind=MerchantChatMessage.SenderKind.BUYER, body="历史消息"
        )

        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            hello = await communicator.receive_json_from()
            self.assertEqual(hello["last_seq"], message.pk)
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_ping_returns_pong(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            await communicator.receive_json_from()  # hello
            before = int(time.time() * 1000)
            await communicator.send_json_to({"type": "ping"})
            pong = await communicator.receive_json_from()
            self.assertEqual(pong["type"], "pong")
            self.assertIsInstance(pong["t"], int)
            self.assertGreaterEqual(pong["t"], before)
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_group_send_delivers_message(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            await communicator.receive_json_from()  # hello
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                group_name_for(self.shop),
                {
                    "type": "chat.message",
                    "thread": "merchant",
                    "thread_id": 42,
                    "message": {"id": 7, "seq": 7, "body": "实时到货"},
                },
            )
            data = await communicator.receive_json_from()
            self.assertEqual(data["type"], "message")
            self.assertEqual(data["thread"], "merchant")
            self.assertEqual(data["thread_id"], 42)
            self.assertEqual(data["message"]["seq"], 7)
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_subscribe_limits_push_scope(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            await communicator.receive_json_from()  # hello
            await communicator.send_json_to({"type": "subscribe", "thread": "support"})
            # 客户端输入与 channel layer 事件是两条独立队列，顺序不保证：
            # 等 consumer 真正处理完 subscribe，再触发 group_send，否则会偶发误判。
            await asyncio.sleep(0.15)
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                group_name_for(self.shop),
                {"type": "chat.message", "thread": "merchant", "thread_id": 1, "message": {}},
            )
            self.assertTrue(await communicator.receive_nothing(timeout=0.3))
            await channel_layer.group_send(
                group_name_for(self.shop),
                {"type": "chat.message", "thread": "support", "thread_id": 2, "message": {}},
            )
            data = await communicator.receive_json_from()
            self.assertEqual(data["thread"], "support")
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_bad_payload_returns_error(self):
        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            await communicator.receive_json_from()  # hello
            await communicator.send_to(text_data="not json")
            data = await communicator.receive_json_from()
            self.assertEqual(data["type"], "error")
            self.assertEqual(data["code"], "BAD_PAYLOAD")
            await communicator.disconnect()

        async_to_sync(flow)()

    def test_other_shop_group_is_isolated(self):
        other_shop = Merchant.objects.create(
            slug="ws-chat-other",
            display_name="别家 WS 店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MWS0000002",
        )

        async def flow():
            communicator = self._communicator(self._login_cookie())
            await communicator.connect()
            await communicator.receive_json_from()
            channel_layer = get_channel_layer()
            await channel_layer.group_send(
                group_name_for(other_shop),
                {"type": "chat.message", "thread": "merchant", "thread_id": 9, "message": {}},
            )
            # 只推本店：别家组里的事件绝不能漏到本连接。
            self.assertTrue(await communicator.receive_nothing(timeout=0.3))
            await communicator.disconnect()

        async_to_sync(flow)()


@override_settings(CHAT_WS_ENABLED=True, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class ChatEventsPublishTests(TransactionTestCase):
    """发送侧单测：组名、事件结构、seq 补全、异常吞掉。"""

    def setUp(self):
        self.shop = Merchant.objects.create(
            slug="ws-publish-shop",
            display_name="推送测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MWS0000003",
        )

    def test_group_name_uses_shop_pk(self):
        self.assertEqual(group_name_for(self.shop), f"merchant_chat_{self.shop.pk}")

    @override_settings(CHAT_WS_ENABLED=True)
    def test_publish_builds_event_and_fills_seq(self):
        layer = _FakeLayer()
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            publish_message(
                self.shop, thread="merchant", thread_id=11, payload={"id": 99, "body": "hi"}
            )
        self.assertEqual(len(layer.events), 1)
        group, event = layer.events[0]
        self.assertEqual(group, f"merchant_chat_{self.shop.pk}")
        self.assertEqual(event["type"], "chat.message")
        self.assertEqual(event["thread"], "merchant")
        self.assertEqual(event["thread_id"], 11)
        self.assertEqual(event["message"]["seq"], 99)

    @override_settings(CHAT_WS_ENABLED=True)
    def test_publish_swallows_channel_layer_failure(self):
        layer = _FakeLayer(fail=True)
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            # 不抛异常就是通过：WS 挂了不能影响消息落库与 HTTP 返回。
            publish_message(self.shop, thread="support", thread_id=1, payload={"id": 1})

    @override_settings(CHAT_WS_ENABLED=False)
    def test_publish_is_noop_when_disabled(self):
        layer = _FakeLayer()
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            publish_message(self.shop, thread="merchant", thread_id=1, payload={"id": 1})
        self.assertEqual(layer.events, [])


@override_settings(CHAT_WS_ENABLED=True, CHANNEL_LAYERS=IN_MEMORY_LAYER)
class BuyerMessagePublishesOverHttpTests(TransactionTestCase):
    """HTTP 侧接线：买家发消息 201，且推送了正确事件；推送炸了也仍然 201。"""

    def setUp(self):
        # 自建角色：TransactionTestCase 会 flush 整库（含数据迁移种下的系统角色），
        # 所以这里不依赖任何种子数据，测试顺序无关。
        self.role, _ = MerchantRole.objects.get_or_create(
            code="ws_test_merchant_owner", defaults={"name": "WS 测试店主角色"}
        )
        self.shop = Merchant.objects.create(
            slug="ws-http-shop",
            display_name="HTTP 推送测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MWS0000004",
        )
        self.staff = StaffAccount.objects.create(
            email="ws-http-seller@joybuy.test", display_name="店长", status="ACTIVE"
        )
        self.buyer = BuyerAccount(email="ws-http-buyer@joybuy.test", display_name="买家")
        self.buyer.set_password("Buyer#2026pass")
        self.buyer.purchase_whitelisted = True
        self.buyer.save()
        self.thread = MerchantChatThread.objects.create(buyer=self.buyer, merchant=self.shop)

    def _login_buyer(self):
        token, _session = create_buyer_session(
            account=self.buyer, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies["joybuy_buyer_session"] = token

    def _send(self, body="你好"):
        self._login_buyer()
        return self.client.post(
            f"/api/v1/account/merchant-chat/threads/{self.thread.public_id}/messages",
            data=json.dumps({"body": body}),
            content_type="application/json",
        )

    def test_buyer_message_publishes_to_shop_group(self):
        layer = _FakeLayer()
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            response = self._send()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(layer.events), 1)
        group, event = layer.events[0]
        self.assertEqual(group, f"merchant_chat_{self.shop.pk}")
        self.assertEqual(event["thread"], "merchant")
        self.assertEqual(event["thread_id"], self.thread.pk)
        self.assertEqual(event["message"]["seq"], response.json()["message"]["id"])

    def test_push_failure_does_not_break_http(self):
        layer = _FakeLayer(fail=True)
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            response = self._send("推送失败也不能影响落库")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(
            MerchantChatMessage.objects.filter(
                thread=self.thread, body="推送失败也不能影响落库"
            ).exists()
        )

    def test_publish_helper_respects_global_switch(self):
        # 兜底：确认测试用的开关变量确实生效（避免上面几个用例「假通过」）。
        self.assertTrue(chat_events.ws_enabled())
