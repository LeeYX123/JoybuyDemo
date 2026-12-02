"""S-09 商家端聊天 WebSocket 消费端（``/api/v1/ws/merchant/chat``）。

为什么路径一定在 ``/api/v1/`` 下：商家端 staff 会话 cookie（``joybuy_staff_session``）
的 path 是 ``/api/v1/``，浏览器只对 path 前缀匹配的请求带 cookie。如果按习惯把 WS
放在 ``/ws/merchant/chat``，握手请求压根不带 cookie，就只能把 token 塞进 query
串 —— query 串会进 Nginx access log、浏览器历史、Referer，等于把长期会话令牌
明文落盘（需求明令禁止）。所以路径跟着 cookie path 走，鉴权全部靠 Cookie。

协议（与前端已实现的字段名逐字一致，改一个字段都要两边同步）：

服务端 → 客户端::

    {"type": "hello", "shop_id": "<public_id>", "last_seq": <int|null>}
    {"type": "message", "thread": "merchant|support", "thread_id": <int>,
     "thread_public_id": "<UUID>", "message": {..., "seq": <int>}}
    {"type": "removed", "event": "conversation:removed|message:removed",
     "thread": "merchant|support", "thread_id": <int>, "thread_public_id": "<UUID>",
     "payload": {...}}
    {"type": "pong", "t": <server epoch ms>}
    {"type": "error", "code": "AUTH_REQUIRED|BAD_PAYLOAD|INTERNAL", "message": "..."}

客户端 → 服务端::

    {"type": "ping"}
    {"type": "subscribe", "thread": "merchant|support"}

关闭码：
- ``4401`` 未登录 / 会话过期 / 无店铺（前端提示「请重新登录」，不做重试引导）；
- ``4403`` 服务端未启用 WS（``CHAT_WS_ENABLED=0``）或无该店权限（前端退回 10s 轮询）。

连接后按**当前店铺**加入组 ``merchant_chat_<merchant.pk>``，切换会话不重建连接；
``subscribe`` 只是把推送范围收敛到某个 tab，不涉及重连。
"""

from __future__ import annotations

import json
import logging
import time

from asgiref.sync import async_to_sync
from channels.generic.websocket import WebsocketConsumer
from django.conf import settings
from django.db import close_old_connections
from django.http.cookie import parse_cookie

from accounts_staff.services import resolve_staff_session
from merchant_ops.chat_events import group_name_for, ws_enabled
from merchant_ops.models import (
    MerchantChatMessage,
    MerchantChatThread,
    SupportConversation,
    SupportMessage,
)
from merchants.models import Merchant

logger = logging.getLogger(__name__)

# 允许的 thread 取值（与 chat_events.publish_message 的校验同一份口径）。
THREADS = {"merchant", "support"}


class MerchantChatConsumer(WebsocketConsumer):
    """商家端聊天推送。同步 consumer：直接走 ORM，不用到处包 database_sync_to_async。"""

    # 心跳由客户端 25–30s 主动 ping，服务端只回 pong（不主动 ping，省心跳开销）。
    # 空闲连接最终由 Nginx 的 proxy_read_timeout 兜底（文档要求调到 3600s）。
    def connect(self):
        close_old_connections()
        self.shop = None
        self.subscriptions: set[str] = set()

        if not ws_enabled():
            # 开关关闭：前端据此退回 10s 轮询，绝不静默挂着等消息。
            self.accept()
            self.close(code=4403)
            return

        try:
            shop = self._resolve_shop()
        except Exception:  # noqa: BLE001 - 鉴权链路的任何异常都只能是「没登录」
            logger.exception("chat ws connect failed", extra={"event": "chat_ws_connect_error"})
            self.accept()
            self.close(code=4403)
            return

        if shop is None:
            self.accept()
            self.close(code=4401)
            return

        self.shop = shop
        self.group_name = group_name_for(shop)
        async_to_sync(self.channel_layer.group_add)(self.group_name, self.channel_name)
        self.accept()
        self.send(
            json.dumps(
                {
                    "type": "hello",
                    "shop_id": str(shop.public_id),
                    "last_seq": self._last_seq(shop),
                }
            )
        )

    def disconnect(self, code):
        close_old_connections()
        if getattr(self, "shop", None) is not None:
            try:
                async_to_sync(self.channel_layer.group_discard)(self.group_name, self.channel_name)
            except Exception:  # noqa: BLE001 - 断线清理失败不能变成 500 日志噪音
                logger.warning(
                    "chat ws group_discard failed", extra={"event": "chat_ws_discard_error"}
                )

    # ------------------------------------------------------------------
    # 客户端 → 服务端
    # ------------------------------------------------------------------

    def receive(self, text_data=None, bytes_data=None):
        try:
            payload = json.loads(text_data or "{}")
        except (TypeError, ValueError):
            self._error("BAD_PAYLOAD", "消息不是合法 JSON。")
            return
        if not isinstance(payload, dict):
            self._error("BAD_PAYLOAD", "消息必须是 JSON 对象。")
            return

        kind = str(payload.get("type") or "").strip().lower()
        if kind == "ping":
            self.send(json.dumps({"type": "pong", "t": int(time.time() * 1000)}))
            return
        if kind == "subscribe":
            thread = str(payload.get("thread") or "").strip().lower()
            if thread not in THREADS:
                self._error("BAD_PAYLOAD", "subscribe 只接受 merchant 或 support。")
                return
            # 切 tab 只收敛推送范围，不重建连接（切会话/切 tab 都不断线）。
            self.subscriptions = {thread}
            return
        self._error("BAD_PAYLOAD", "不支持的消息类型。")

    # ------------------------------------------------------------------
    # channel layer → 客户端
    # ------------------------------------------------------------------

    def chat_message(self, event):
        """``chat_events.publish_message`` 的落地端（type=chat.message）。"""

        thread = event.get("thread")
        if self.subscriptions and thread not in self.subscriptions:
            return
        try:
            self.send(
                json.dumps(
                    {
                        "type": "message",
                        "thread": thread,
                        "thread_id": event.get("thread_id"),
                        # 前端匹配会话优先用这个（UUID），thread_id（int）仅兜底。
                        "thread_public_id": event.get("thread_public_id") or "",
                        "message": event.get("message") or {},
                    }
                )
            )
        except Exception:  # noqa: BLE001 - 单条推送失败不能拖垮整个连接循环
            logger.exception("chat ws send failed", extra={"event": "chat_ws_send_error"})

    def chat_removal(self, event):
        """``crisp_delete_sync._publish_removed`` 的落地端（type=chat.removal）。

        迭代07 S-32 / S-33：Crisp 侧删了对话/单条消息后，前端要立刻把该会话或该条
        从界面移除（WS 未上线时靠 5s 轮询 diff，走不到这里）。
        """

        thread = event.get("thread")
        if self.subscriptions and thread not in self.subscriptions:
            return
        try:
            self.send(
                json.dumps(
                    {
                        "type": "removed",
                        "event": event.get("event"),
                        "thread": thread,
                        "thread_id": event.get("thread_id"),
                        # 前端匹配会话优先用这个（UUID），thread_id（int）仅兜底。
                        "thread_public_id": event.get("thread_public_id") or "",
                        "payload": event.get("payload") or {},
                    }
                )
            )
        except Exception:  # noqa: BLE001 - 单条推送失败不能拖垮整个连接循环
            logger.exception("chat ws removal send failed", extra={"event": "chat_ws_send_error"})

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _error(self, code: str, message: str) -> None:
        self.send(json.dumps({"type": "error", "code": code, "message": message}))

    def _cookies(self) -> dict:
        """从 ASGI scope 的原始 Cookie 头解析（不走 Django 会话中间件）。"""

        raw = ""
        for key, value in self.scope.get("headers") or []:
            if key.lower() == b"cookie":
                raw = value.decode("latin-1")
                break
        return parse_cookie(raw) if raw else {}

    def _resolve_shop(self) -> Merchant | None:
        """cookie → staff 会话 → 店铺；任一步失败返回 None（外层 close(4401)）。"""

        token = (self._cookies() or {}).get(settings.STAFF_SESSION_COOKIE_NAME)
        if not token:
            return None
        session = resolve_staff_session(str(token))
        if session is None:
            return None
        staff = session.staff

        # 浏览器握手请求**无法**自定义请求头，所以店铺选择走 query 串
        # ``?merchant=<public_id>``（public_id 不是凭据，进日志无风险），
        # 不传则用唯一的那家店（现行「一个账号只能绑一家店」）。
        memberships = list(
            staff.merchant_memberships.select_related("merchant").filter(status="ACTIVE")
        )
        requested = ""
        query = self.scope.get("query_string") or b""
        if query:
            for part in query.decode("latin-1").split("&"):
                key, _, value = part.partition("=")
                if key == "merchant":
                    requested = value.strip()
                    break
        if requested:
            for membership in memberships:
                if str(membership.merchant.public_id) == requested:
                    return membership.merchant
            return None
        if len(memberships) == 1:
            return memberships[0].merchant
        return None

    def _last_seq(self, shop: Merchant) -> int | None:
        """``hello.last_seq``：本店两条业务线里已产生的最大消息主键。

        ``seq`` 是各表的自增主键，跨表不可比 —— 这个值只让前端判断「服务端有没有
        历史消息」，真正的去重与排序一律按 ``(thread, seq)`` 成对做。
        """

        thread_ids = MerchantChatThread.objects.filter(merchant=shop).values_list("pk", flat=True)
        merchant_seq = (
            MerchantChatMessage.objects.filter(thread_id__in=list(thread_ids))
            .order_by("-pk")
            .values_list("pk", flat=True)
            .first()
        )
        conversation_ids = SupportConversation.objects.filter(merchant=shop).values_list(
            "pk", flat=True
        )
        support_seq = (
            SupportMessage.objects.filter(conversation_id__in=list(conversation_ids))
            .order_by("-pk")
            .values_list("pk", flat=True)
            .first()
        )
        candidates = [seq for seq in (merchant_seq, support_seq) if seq]
        return max(candidates) if candidates else None
