"""A12 客服中心：商家会话列表、回复、标记已解决。

需求 21（批次 X）在此新增「买家 ↔ 平台客服」管理端接口（``/api/v1/admin/support-chat/*``），
与既有商家会话接口并列、互不影响；权限沿用 ``support.view`` / ``support.manage``。
"""

from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import OpsAPIView, iso, paginate, require
from merchant_ops.chat_events import publish_message
from merchant_ops.crisp_mirror import queue_support_chat_mirror, queue_support_message_mirror
from merchant_ops.models import (
    SupportChatMessage,
    SupportChatThread,
    SupportConversation,
    SupportMessage,
)
from merchant_ops.views_merchant_chat import _validated_image_urls, _validated_message
from merchant_ops.views_support_chat import (
    admin_thread_payload,
    mark_read,
    message_payload,
    touch_after_send,
)
from merchants.models import Merchant


def _normalized_payload(payload) -> dict:
    """统一两套字段名：``body``/``text``、``images``/``image_urls``/``image_url``。"""

    data = dict(payload or {})
    if not data.get("body") and data.get("text"):
        data["body"] = data.get("text")
    if not data.get("image_urls") and data.get("images"):
        data["image_urls"] = data.get("images")
    return data


def _support_message_images(payload, error_cls) -> list[str]:
    """商家来信会话的图片数组（X2-06 6.4）：``images`` / ``image_urls`` / ``image_url``。"""

    return _validated_image_urls(_normalized_payload(payload), error_cls)



def _support_message_payload(message: SupportMessage) -> dict:
    images = list(message.images or [])
    return {
        "id": message.pk,
        "sender": message.sender,
        "author": message.author_label,
        "text": message.text,
        # X2-06 6.4：多图数组 + 首图单字段（兼容旧前端）；``image_urls`` 与购物端
        # /商家端同名（Crisp 回复带图时三端字段口径一致）。
        "images": images,
        "image_urls": images,
        "image_url": images[0] if images else "",
        "created_at": iso(message.created_at),
    }


def _unread_count(conversation: SupportConversation) -> int:
    """平台侧未读（商家发来的消息）。从未读过时以会话创建时间为兜底起点。"""

    since = conversation.platform_last_read_at or conversation.created_at
    queryset = conversation.messages.filter(sender=SupportMessage.Sender.MERCHANT)
    if since:
        queryset = queryset.filter(created_at__gt=since)
    return queryset.count()


def _conversation_payload(conversation: SupportConversation) -> dict:
    last = conversation.messages.last()
    return {
        "id": str(conversation.public_id),
        "merchant": {
            "id": str(conversation.merchant.public_id),
            "name": conversation.merchant.display_name,
        },
        "kind": conversation.kind,
        "state": conversation.state,
        "peer_name": conversation.peer_name
        or (
            conversation.buyer.email
            if conversation.buyer_id and conversation.buyer.email
            else "商家"
        ),
        "unread": _unread_count(conversation),
        "last_message": last.text if last else "",
        "last_message_at": iso(conversation.last_message_at or conversation.created_at),
        "product": (
            {
                "id": str(conversation.spu.public_id),
                "name": _spu_title(conversation.spu),
            }
            if conversation.spu_id
            else None
        ),
    }


def _spu_title(spu, locale: str | None = None) -> str:
    from merchant_ops.localization import pick_title

    translations = list(spu.translations.all())
    if locale:
        title = pick_title(translations, locale)
        if title:
            return title
    for translation in translations:
        if translation.title:
            return translation.title
    return f"SPU {str(spu.public_id)[:8]}"


class AdminSupportConversationsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["support.manage"]
    view_permissions = ["support.view"]

    def get(self, request):
        queryset = SupportConversation.objects.select_related(
            "merchant", "buyer", "spu"
        ).prefetch_related("spu__translations")
        state = (request.query_params.get("state") or "").strip().upper()
        if state and state != "ALL":
            queryset = queryset.filter(state=state)
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind in {"BUYER", "PLATFORM_SUPPORT"}:
            queryset = queryset.filter(kind=kind)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：商家编号 JYM 整号/部分号也能搜。
            queryset = queryset.filter(
                Q(merchant__display_name__icontains=query)
                | Q(merchant__public_id__icontains=query)
                | Q(peer_name__icontains=query)
            )
        rows, meta = paginate(queryset, request)
        return Response({"items": [_conversation_payload(row) for row in rows], **meta})

    def post(self, request):
        """管理端主动发起一条客服会话（便于商家侧「客服中心」入口有对象）。"""

        payload = request.data or {}
        merchant = Merchant.objects.filter(
            public_id=require(payload, "merchant_id", label="店铺")
        ).first()
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        existing = SupportConversation.objects.filter(
            merchant=merchant, kind=SupportConversation.Kind.PLATFORM_SUPPORT
        ).first()
        if existing:
            return Response({"conversation": _conversation_payload(existing)})
        conversation = SupportConversation.objects.create(
            merchant=merchant,
            kind=SupportConversation.Kind.PLATFORM_SUPPORT,
            state=SupportConversation.State.PENDING,
            peer_name="平台客服",
        )
        return Response({"conversation": _conversation_payload(conversation)}, status=201)


class AdminSupportConversationDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["support.manage"]
    view_permissions = ["support.view"]

    def _get(self, public_id):
        conversation = (
            SupportConversation.objects.select_related("merchant", "buyer", "order", "spu")
            .prefetch_related("spu__translations")
            .filter(public_id=public_id)
            .first()
        )
        if conversation is None:
            raise StaffApiError(
                business_code="CONVERSATION_NOT_FOUND", message="会话不存在。", status_code=404
            )
        return conversation

    def get(self, request, public_id):
        conversation = self._get(public_id)
        # 打开详情即视为平台侧已读。
        conversation.platform_last_read_at = timezone.now()
        conversation.save(update_fields=["platform_last_read_at", "updated_at"])
        payload = _conversation_payload(conversation)
        payload["messages"] = [
            _support_message_payload(message) for message in conversation.messages.all()
        ]
        payload["order_id"] = str(conversation.order.public_id) if conversation.order_id else None
        payload["product"] = (
            {
                "id": str(conversation.spu.public_id),
                "name": _spu_title(conversation.spu),
                "image": (conversation.spu.image_urls or [None])[0],
            }
            if conversation.spu_id
            else None
        )
        return Response({"conversation": payload})

    def post(self, request, public_id):
        conversation = self._get(public_id)
        payload = request.data or {}
        action = (payload.get("action") or "reply").strip().lower()

        if action == "reply":
            # X2-06 6.4：一条回复可带多图（≤9 张，图片在前文字在后由前端排版）；
            # 纯图片回复允许 text 为空。
            images = _support_message_images(payload, StaffApiError)
            text = str(payload.get("text") or "").strip()
            if not text and not images:
                raise StaffApiError(
                    business_code="FIELD_REQUIRED", message="回复内容不能为空。", status_code=400
                )
            message = SupportMessage.objects.create(
                conversation=conversation,
                sender=SupportMessage.Sender.PLATFORM,
                author_label=request.staff_account.display_name,
                text=text,
                images=images,
            )
            # 批次 V：落库后镜像到 Crisp（事务提交后才发，失败不影响本接口）。
            queue_support_message_mirror(message)
            conversation.last_message_at = message.created_at
            if conversation.state == SupportConversation.State.PENDING:
                conversation.state = SupportConversation.State.PROCESSING
            conversation.save(update_fields=["last_message_at", "state", "updated_at"])
            # S-09：平台客服 → 商家，落库后推给该店铺的 WS 连接（失败只记日志）。
            publish_message(
                conversation.merchant,
                thread="support",
                thread_id=conversation.pk,
                thread_public_id=str(conversation.public_id),
                payload=_support_message_payload(message),
            )
            return Response(
                {
                    "message": _support_message_payload(message),
                },
                status=201,
            )

        if action == "resolve":
            conversation.state = SupportConversation.State.RESOLVED
            conversation.save(update_fields=["state", "updated_at"])
            # 客服标记已解决只改会话状态，不替代充值/解封等资金事务。
            record_audit(
                request=request,
                actor=request.staff_account,
                action="SUPPORT_CONVERSATION_RESOLVED",
                target_type="support_conversation",
                target_id=str(conversation.public_id),
                reason="",
                before_state={},
                after_state={"state": conversation.state},
                tenant_type="merchant",
                tenant_id=str(conversation.merchant.public_id),
            )
            return Response({"conversation": _conversation_payload(conversation)})

        raise StaffApiError(
            business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
        )


# --------------------------------------------------------------------------
# 需求 21 / 批次 X：买家 ↔ 平台客服（与上面的商家会话完全独立）
# --------------------------------------------------------------------------


class AdminSupportChatThreadsView(OpsAPIView):
    """全部买家来信列表（昵称 / 最后消息 / 未读），按最后消息时间倒序。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["support.manage"]
    view_permissions = ["support.view"]

    def get(self, request):
        last = SupportChatMessage.objects.filter(thread=OuterRef("pk")).order_by(
            "-created_at", "-pk"
        )
        queryset = SupportChatThread.objects.select_related("buyer").annotate(
            last_message_body=Subquery(last.values("body")[:1]),
            last_message_kind=Subquery(last.values("sender_kind")[:1]),
        )
        rows, meta = paginate(queryset, request)
        return Response({"items": [admin_thread_payload(row) for row in rows], **meta})


class AdminSupportChatMessagesView(OpsAPIView):
    """单个买家会话：GET 读消息（清零 support_unread）/ POST 客服回复。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["support.manage"]
    view_permissions = ["support.view"]

    def _get(self, public_id):
        thread = (
            SupportChatThread.objects.select_related("buyer").filter(public_id=public_id).first()
        )
        if thread is None:
            raise StaffApiError(
                business_code="THREAD_NOT_FOUND", message="会话不存在。", status_code=404
            )
        return thread

    def get(self, request, public_id):
        thread = self._get(public_id)
        messages = list(thread.messages.all())
        mark_read(thread, side="support")
        return Response(
            {
                "thread": admin_thread_payload(thread),
                "messages": [message_payload(message) for message in messages],
            }
        )

    def post(self, request, public_id):
        thread = self._get(public_id)
        body, image_urls = _validated_message(_normalized_payload(request.data), StaffApiError)
        message = SupportChatMessage.objects.create(
            thread=thread,
            sender_kind=SupportChatMessage.SenderKind.SUPPORT,
            body=body,
            image_urls=image_urls,
        )
        touch_after_send(thread, message, side="support")
        # 落库后镜像到 Crisp（事务提交后才发，失败不影响本接口）。
        queue_support_chat_mirror(message)
        return Response(
            {
                "message": message_payload(message),
                "thread": admin_thread_payload(thread),
            },
            status=201,
        )
