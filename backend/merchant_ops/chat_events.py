"""S-09 商家端聊天实时推送的唯一出口（WebSocket，DC-03 拍板不用轮询）。

各 HTTP 视图在**消息落库成功之后**只调这里一句 ``publish_message(...)``：

- 买家 → 商家（``views_merchant_chat.BuyerMerchantChatMessagesView.post``）
- 平台客服 → 商家（``views_support.AdminSupportConversationDetailView.post``）
- Crisp 客服回复镜像落库（``crisp_inbound._store_platform_reply`` /
  ``_store_merchant_chat_reply``）

三条铁律（改这个文件前先读完）：

1. **绝不影响 HTTP 返回**：所有推送异常在这里 try/except 吞掉并记日志。WS 挂了
   ≠ 消息发不出去，REST 仍然 201。
2. **开关默认关闭**：``CHAT_WS_ENABLED=False`` 时这里第一行就 return，连
   channel layer 都不 import，现有 HTTP 行为逐字节不变（见 settings 里的注释：
   上线顺序必须是先改 Nginx 再开开关）。
3. **按店铺隔离**：组名 ``merchant_chat_<merchant.pk>``，一个店铺一个组，
   只推本店的会话消息，绝不广播给全体在线商家。

``seq`` 用消息自增主键（单调递增），前端按它去重 + 排序；``thread`` 区分两套
业务：``merchant`` = 买家↔商家（``MerchantChatThread``），``support`` = 商家↔
平台客服（``SupportConversation``）。
"""

from __future__ import annotations

import logging

from django.conf import settings

logger = logging.getLogger(__name__)

# 组名前缀 + 店铺主键。用整型 pk 而不是 32 位 public_id，是为了让组名稳定且
# 远短于 channels 的 100 字节上限（public_id 变了也不会「换组丢消息」）。
GROUP_PREFIX = "merchant_chat_"


def ws_enabled() -> bool:
    """WS 推送总开关（env ``CHAT_WS_ENABLED``，默认 False）。"""

    return bool(getattr(settings, "CHAT_WS_ENABLED", False))


def group_name_for(shop) -> str:
    """店铺分组名。``shop`` 是 ``merchants.Merchant`` 实例（也接受主键）。"""

    shop_id = getattr(shop, "pk", shop)
    return f"{GROUP_PREFIX}{shop_id}"


def thread_public_id_for(thread: str, thread_id) -> str:
    """会话主键（int）→ 会话 ``public_id``（UUID 串）；查不到返回空串。

    为什么需要它（2026-12-02 集成发现）：REST 列表里会话的 ``id`` 是
    ``public_id``（UUID），而 WS 事件的 ``thread_id`` 是内部 int 主键 —— 前端按
    ``c.id === thread_id`` 比对**永远匹配不上**，导致所有推送都落到「REST 补拉」
    兜底，S-09 的实时插入路径静默失效。因此事件里额外带一份
    ``thread_public_id``，前端优先用它匹配，``thread_id`` 保留做兜底 / 调试。
    """

    from merchant_ops.models import MerchantChatThread, SupportConversation

    try:
        pk = int(thread_id)
    except (TypeError, ValueError):
        return ""
    if thread == "merchant":
        model = MerchantChatThread
    elif thread == "support":
        model = SupportConversation
    else:
        return ""
    value = model.objects.filter(pk=pk).values_list("public_id", flat=True).first()
    return str(value or "")


def publish_message(
    shop, *, thread: str, thread_id, payload: dict, thread_public_id: str | None = None
) -> None:
    """把一条已落库的消息推给该店铺的所有在线商家端连接。

    参数
    ----
    shop: ``Merchant`` 实例
    thread: ``"merchant"``（买家↔商家）或 ``"support"``（商家↔平台客服）
    thread_id: 会话主键（int）；与 REST 返回的 ``thread.id``（public_id/UUID）
        不是一回事，见 ``docs/merchant-chat-ws.md``。
    thread_public_id: 会话 ``public_id``（UUID）。**前端匹配会话请优先用它**；
        不传时这里按 ``thread_id`` 现查一次（WS 已关闭时不会查，零开销）。
    payload: 与 REST 消息结构一致的 dict；缺 ``seq`` 时用消息主键补。

    任何异常都在这里终结，调用方（HTTP 视图）不需要也不允许 try/except。
    """

    if not ws_enabled():
        return
    if not isinstance(payload, dict):
        logger.warning(
            "chat ws publish skipped: payload not a dict",
            extra={"event": "chat_ws_publish_skipped", "chat_thread": thread},
        )
        return
    if thread not in {"merchant", "support"}:
        logger.warning(
            "chat ws publish skipped: unknown thread",
            extra={"event": "chat_ws_publish_skipped", "chat_thread": thread},
        )
        return

    message = dict(payload)
    if message.get("seq") is None:
        # seq = 消息自增 id；前端按 (thread, seq) 去重 + 排序。
        message["seq"] = message.get("id")

    # 前端按会话匹配请用 UUID；int 主键继续保留（老前端 / 调试用）。
    public_id = thread_public_id
    if public_id is None:
        public_id = thread_public_id_for(thread, thread_id)

    event = {
        # channels 把 ``type`` 里的点转成下划线去找同名方法：
        # "chat.message" → ``MerchantChatConsumer.chat_message``。
        "type": "chat.message",
        "thread": thread,
        "thread_id": int(thread_id),
        "thread_public_id": str(public_id or ""),
        "message": message,
    }

    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer

        channel_layer = get_channel_layer()
        if channel_layer is None:  # 没配 CHANNEL_LAYERS 的极端情况
            return
        async_to_sync(channel_layer.group_send)(group_name_for(shop), event)
    except Exception:  # noqa: BLE001 - 推送失败绝不允许冒泡到 HTTP 响应
        logger.exception(
            "chat ws publish failed",
            extra={
                "event": "chat_ws_publish_failed",
                "chat_thread": thread,
                "thread_id": thread_id,
                "message_id": message.get("id"),
            },
        )
