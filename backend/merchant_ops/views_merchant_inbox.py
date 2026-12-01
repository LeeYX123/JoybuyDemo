"""商家端 M09 消息中心 / M10 平台通知中心。

两套业务刻意分开，不共享列表：
- 会话走 ``support_conversation``（买家咨询 + 每个商家一条平台客服会话）；
- 通知走 ``notifications.MerchantNotification``（普通通知 + 商品好评推送，可多轮回复）。
"""

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from merchant_ops.api_utils import iso, money_str, paginate
from merchant_ops.crisp_inbound import pull_conversation
from merchant_ops.crisp_mirror import queue_support_message_mirror
from merchant_ops.localization import request_locale, title_map_by_public_id
from merchant_ops.merchant_context import MerchantAPIView
from merchant_ops.models import SupportConversation, SupportMessage
from merchant_ops.reply_images import validated_reply_images
from merchant_ops.views_merchant_chat import _validated_image_urls
from merchant_ops.views_support import _spu_title
from notifications.models import MerchantNotification, MerchantNotificationReply

SUPPORT_PEER_NAME = "客服中心"


def _merchant_unread(conversation: SupportConversation) -> int:
    """商家侧未读：客服/买家发来、且晚于商家上次已读时间的消息。

    商家从未读过（``merchant_last_read_at`` 为空）时，以**会话创建时间**为兜底起点：
    否则所有历史消息都会被算成未读，前端红标会出现一个巨大的假数字。用会话创建时间
    兜底后，未读数只统计「会话创建之后的新消息」，量级正常且仍然能亮红点。
    """

    queryset = conversation.messages.exclude(sender=SupportMessage.Sender.MERCHANT)
    since = conversation.merchant_last_read_at or conversation.created_at
    if since:
        queryset = queryset.filter(created_at__gt=since)
    return queryset.count()


def _conversation_payload(
    conversation: SupportConversation, *, detail=False, locale=None
) -> dict:
    last = conversation.messages.last()
    unread = _merchant_unread(conversation)
    last_images = list(last.images or []) if last else []
    payload = {
        "id": str(conversation.public_id),
        "kind": conversation.kind,
        "state": conversation.state,
        "peer_name": (
            SUPPORT_PEER_NAME
            if conversation.kind == SupportConversation.Kind.PLATFORM_SUPPORT
            else (conversation.peer_name or "买家")
        ),
        # 商家端未读数：``unread`` 是渲染红标的字段，``merchant_unread`` 是同一口径的
        # 显式别名（2026-12-01：Crisp 回复后必须能亮红点，两个名字都给前端用）。
        "unread": unread,
        "merchant_unread": unread,
        # 纯图片消息没有正文：``last_message`` 给「[图片]」占位，避免预览空白；
        # 图片给三个口径（完整数组 / 数组别名 / 首图），前端任取其一即可。
        "last_message": (last.text if last else "") or ("[图片]" if last_images else ""),
        "last_message_images": last_images,
        "last_message_image_urls": last_images,
        "last_message_image": last_images[0] if last_images else "",
        "last_message_at": iso(conversation.last_message_at or conversation.created_at),
        "product": _product_payload(conversation, locale),
    }
    if detail:
        payload["messages"] = [
            {
                "id": message.pk,
                "sender": message.sender,
                "author": message.author_label
                or dict(SupportMessage.Sender.choices).get(message.sender, ""),
                "text": message.text,
                # X2-06 6.4：一条消息可带多图（≤9 张），image_url 继续给首图。
                "images": list(message.images or []),
                "image_urls": list(message.images or []),
                "image_url": (message.images or [""])[0],
                "created_at": iso(message.created_at),
            }
            for message in conversation.messages.all()
        ]
    return payload


def _product_payload(conversation: SupportConversation, locale=None) -> dict | None:
    """买家从哪个商品发起咨询——商家必须知道，否则没法回答。"""

    if not conversation.spu_id:
        return None
    spu = conversation.spu
    # 爬虫导入的商品没有 image_urls，主图在 MediaUsage 里，必须走同一套取图逻辑。
    from merchant_ops.views_catalog import _primary_images

    image = (spu.image_urls or [""])[0] or _primary_images([spu.pk]).get(spu.pk, "")
    return {
        "id": str(spu.public_id),
        "name": _spu_title(spu, locale),
        "category": (
            spu.local_category.name_zh or spu.local_category.name if spu.local_category_id else ""
        ),
        "price": money_str(spu.retail_price) if spu.retail_price is not None else None,
        "image": image or "",
    }


def _ensure_support_conversation(merchant) -> SupportConversation:
    conversation, _ = SupportConversation.objects.get_or_create(
        merchant=merchant,
        kind=SupportConversation.Kind.PLATFORM_SUPPORT,
        defaults={"peer_name": SUPPORT_PEER_NAME},
    )
    return conversation


class MerchantConversationsView(MerchantAPIView):
    permission_any = ("merchant.messages.use",)

    def get(self, request):
        support = _ensure_support_conversation(request.merchant)
        # 2026-12-01：列表页也要拉一次 Crisp 人工回复。之前只有「打开会话详情」才拉，
        # 于是客服在 Crisp 的回复要等商家点进会话才可见（且点进去就立刻标记已读），
        # 消息中心永远不亮红标。这里沿用同一套节流（5s）+ 限时（2s）、失败静默。
        pull_conversation(support)
        queryset = (
            SupportConversation.objects.select_related("spu__local_category", "buyer")
            .prefetch_related("spu__translations")
            .filter(merchant=request.merchant)
            .exclude(kind=SupportConversation.Kind.PLATFORM_SUPPORT)
            .order_by("-last_message_at", "-pk")
        )
        rows, meta = paginate(queryset, request, default_size=30)
        locale = request_locale(request)
        items = [_conversation_payload(support, locale=locale)]
        items.extend(_conversation_payload(row, locale=locale) for row in rows)
        return Response(
            {
                "items": items,
                "support_unread": _merchant_unread(support),
                "total": meta["total"] + 1,
            }
        )


class MerchantConversationDetailView(MerchantAPIView):
    permission_any = ("merchant.messages.use",)

    def get(self, request, public_id):
        conversation = _resolve_conversation(request, public_id)
        # 批次 AA（Q7(a)）：商家打开客服会话时顺带拉取 Crisp 里的人工回复（节流 20s、
        # 限时 2s、失败静默），商家端 5s 轮询即可看到。
        pull_conversation(conversation)
        # 打开会话即标记已读，未读数归零。
        conversation.merchant_last_read_at = timezone.now()
        conversation.save(update_fields=["merchant_last_read_at", "updated_at"])
        return Response(
            {"conversation": _conversation_payload(
                conversation, detail=True, locale=request_locale(request)
            )}
        )


class MerchantConversationReplyView(MerchantAPIView):
    permission_any = ("merchant.messages.use",)

    def post(self, request, public_id):
        conversation = _resolve_conversation(request, public_id)
        payload = dict(request.data or {})
        # X2-06 6.4：商家端一条消息可带多图；前端可能传 images / image_urls / image_url。
        if not payload.get("image_urls") and payload.get("images"):
            payload["image_urls"] = payload.get("images")
        images = _validated_image_urls(payload, StaffApiError)
        text = str(payload.get("text") or payload.get("body") or "").strip()
        if not text and not images:
            raise StaffApiError(
                business_code="MESSAGE_EMPTY", message="消息内容不能为空。", status_code=400
            )
        if len(text) > 2000:
            raise StaffApiError(
                business_code="MESSAGE_TOO_LONG", message="消息不能超过 2000 字。", status_code=400
            )
        message = SupportMessage.objects.create(
            conversation=conversation,
            sender=SupportMessage.Sender.MERCHANT,
            author_label=request.merchant.display_name,
            text=text,
            images=images,
        )
        # 批次 V：落库后镜像到 Crisp（事务提交后才发，失败不影响本接口）。
        queue_support_message_mirror(message)
        conversation.last_message_at = message.created_at
        if conversation.kind == SupportConversation.Kind.PLATFORM_SUPPORT:
            conversation.state = SupportConversation.State.PROCESSING
        conversation.save(update_fields=["last_message_at", "state", "updated_at"])
        return Response(
            {
                "message": {
                    "id": message.pk,
                    "sender": message.sender,
                    "author": message.author_label,
                    "text": message.text,
                    "images": list(message.images or []),
                    "image_urls": list(message.images or []),
                    "image_url": (message.images or [""])[0],
                    "created_at": iso(message.created_at),
                }
            },
            status=201,
        )


def _resolve_conversation(request, public_id) -> SupportConversation:
    conversation = (
        SupportConversation.objects.select_related("spu__local_category", "buyer")
        .filter(merchant=request.merchant, public_id=public_id)
        .first()
    )
    if conversation is None:
        raise StaffApiError(
            business_code="CONVERSATION_NOT_FOUND",
            message="会话不存在或不属于当前店铺。",
            status_code=404,
        )
    return conversation


# --------------------------------------------------------------------------
# M10 平台通知中心
# --------------------------------------------------------------------------


def _notification_payload(
    record: MerchantNotification, *, detail=False, product_names=None
) -> dict:
    product = record.product_snapshot or None
    if product and product_names:
        # 好评通知的商品快照是下单时的中文快照；按请求语言覆盖 name（id 命中才覆盖）。
        product = {
            **product,
            "name": product_names.get(str(product.get("id") or "")) or product.get("name"),
        }
    payload = {
        "id": str(record.public_id),
        "kind": record.kind,
        "title": record.title,
        "content": record.content,
        "rating": record.rating,
        "images": list(record.images or []),
        "product": product,
        # 迭代02：好评通知展示关联订单。
        "order": (
            {
                "id": str(record.order.public_id),
                "order_no": str(record.order.public_id)[:8].upper(),
                "amount": str(record.order.items_total),
                "completed_at": iso(record.order.settled_at),
            }
            if record.order_id
            else None
        ),
        "read": record.read_at is not None,
        "read_at": iso(record.read_at),
        "reply_count": record.replies.count(),
        "created_at": iso(record.created_at),
    }
    if detail:
        payload["replies"] = [
            {
                "id": reply.pk,
                "role": reply.role,
                "author": reply.author_label,
                "content": reply.content,
                # S-24：商家/平台回复的图片（URL 数组），与平台侧回复同结构。
                "images": list(reply.images or []),
                "created_at": iso(reply.created_at),
            }
            for reply in record.replies.all()
        ]
        # 好评详情按「星级 → 评论文字 → 图片 → 时间」展示，图片不能排到时间后面。
        payload["layout"] = "review" if record.kind == MerchantNotification.Kind.REVIEW else "plain"
    return payload


def _notification_queryset(request):
    queryset = MerchantNotification.objects.filter(merchant=request.merchant)
    state = (request.query_params.get("state") or "ALL").strip().upper()
    if state == "UNREAD":
        queryset = queryset.filter(read_at__isnull=True)
    elif state == "READ":
        queryset = queryset.filter(read_at__isnull=False)
    query = (request.query_params.get("q") or "").strip()
    if query:
        queryset = queryset.filter(Q(title__icontains=query) | Q(content__icontains=query))
    return queryset.order_by("-created_at", "-pk")


class MerchantNotificationsView(MerchantAPIView):
    permission_any = ("merchant.notifications.view",)

    def get(self, request):
        rows, meta = paginate(_notification_queryset(request), request)
        base = MerchantNotification.objects.filter(merchant=request.merchant)
        counts = {
            "ALL": base.count(),
            "UNREAD": base.filter(read_at__isnull=True).count(),
            "READ": base.filter(read_at__isnull=False).count(),
        }
        # 好评通知的商品快照名按请求语言本地化：一次批量查询，逐行只读映射。
        product_names = title_map_by_public_id(
            [
                (record.product_snapshot or {}).get("id")
                for record in rows
                if record.product_snapshot
            ],
            request_locale(request),
        )
        return Response(
            {
                "items": [
                    _notification_payload(record, product_names=product_names)
                    for record in rows
                ],
                "counts": counts,
                **meta,
            }
        )


class MerchantNotificationDetailView(MerchantAPIView):
    permission_any = ("merchant.notifications.view",)

    def get(self, request, public_id):
        record = _resolve_notification(request, public_id)
        if record.read_at is None:
            record.read_at = timezone.now()
            record.save(update_fields=["read_at", "updated_at"])
        snapshot = record.product_snapshot or {}
        product_names = title_map_by_public_id(
            [snapshot.get("id")] if snapshot.get("id") else [],
            request_locale(request),
        )
        return Response(
            {
                "notification": _notification_payload(
                    record, detail=True, product_names=product_names
                )
            }
        )


class MerchantNotificationReplyView(MerchantAPIView):
    permission_any = ("merchant.notifications.view",)

    def post(self, request, public_id):
        record = _resolve_notification(request, public_id)
        payload = request.data or {}
        content = str(payload.get("content") or "").strip()
        # S-24（迭代文档07，2026-12-02）：商家回复支持图片，与平台侧同一份校验
        # （``merchant_ops.reply_images.validated_reply_images``：≤9 张、站内 /
        # http(s) URL、拒绝 data: Base64）。``images`` 可缺省；纯图片回复也允许，
        # 与平台回复接口的「文字或图片至少一个」口径一致。
        images = validated_reply_images(payload.get("images"))
        if not content and not images:
            raise StaffApiError(
                business_code="REPLY_EMPTY", message="回复内容不能为空。", status_code=400
            )
        if len(content) > 1000:
            raise StaffApiError(
                business_code="REPLY_TOO_LONG", message="回复不能超过 1000 字。", status_code=400
            )
        reply = MerchantNotificationReply.objects.create(
            notification=record,
            role=MerchantNotificationReply.Role.MERCHANT,
            author_label=request.merchant.display_name,
            content=content,
            images=images,
        )
        return Response(
            {
                "reply": {
                    "id": reply.pk,
                    "role": reply.role,
                    "author": reply.author_label,
                    "content": reply.content,
                    # A2-08 同结构：文字与图片同一条消息。
                    "images": list(reply.images or []),
                    "created_at": iso(reply.created_at),
                }
            },
            status=201,
        )


class MerchantNotificationsMarkAllReadView(MerchantAPIView):
    permission_any = ("merchant.notifications.view",)

    def post(self, request):
        updated = MerchantNotification.objects.filter(
            merchant=request.merchant, read_at__isnull=True
        ).update(read_at=timezone.now())
        return Response({"updated": updated})


def _resolve_notification(request, public_id) -> MerchantNotification:
    record = MerchantNotification.objects.filter(
        merchant=request.merchant, public_id=public_id
    ).first()
    if record is None:
        raise StaffApiError(
            business_code="NOTIFICATION_NOT_FOUND",
            message="通知不存在或不属于当前店铺。",
            status_code=404,
        )
    return record
