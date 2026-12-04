"""商家端 M09 消息中心 / M10 平台通知中心。

两套业务刻意分开，不共享列表：
- 会话走 ``support_conversation``（买家咨询 + 每个商家一条平台客服会话）；
- 通知走 ``notifications.MerchantNotification``（普通通知 + 商品好评推送，可多轮回复）。
"""

from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from catalog.models import Sku
from merchant_ops.api_utils import iso, money_str, paginate
from merchant_ops.crisp_inbound import pull_conversation
from merchant_ops.crisp_mirror import queue_support_message_mirror
from merchant_ops.localization import (
    local_category_name,
    localize_review_notification_title,
    request_locale,
    specification_map_by_sku_id,
    title_map_by_public_id,
)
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
        # 2026-12-04：品类名按请求语言下发（原来固定 name_zh，英文模式是中文）。
        "category": local_category_name(spu.local_category, locale or ""),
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


def _spec_label(specification) -> str:
    """``sku.specification``（dict）→ 一行可读规格文案（``Colour: Camel · Size: M``）。

    S-23（2026-12-02 用户实测）：商家端好评通知原来只回 ``product_snapshot``
    （title/quantity/unit_price），前端 ``p.specification`` 是对象直接渲染成
    「[object Object]」、金额与商品图也都没有，卡片只剩「标题 + 数量」。
    """

    if not isinstance(specification, dict):
        return ""
    parts = []
    for key, value in specification.items():
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        parts.append(f"{key}: {text}")
    return " · ".join(parts)


def _snapshot_spu_id(snapshot) -> str:
    """商品快照里的 SPU 公开 ID：历史数据写的是 ``product_id``，新数据可能写 ``id``。"""

    if not isinstance(snapshot, dict):
        return ""
    return str(snapshot.get("id") or snapshot.get("product_id") or "")


def _notification_image_map(records) -> dict:
    """批量取好评通知商品的展示图（按 SPU pk 索引，card/thumb 派生图优先）。

    商品图不在 ``spu.image_urls``（该字段多数商品为空），权威来源是
    ``media.MediaUsage``（主图角色）+ ``media.MediaVariant``（640/320 派生图），
    与商家端商品列表同一套取法——整页固定 2 条 SQL，不逐条查。
    """

    from merchant_ops.views_catalog import _primary_images

    spu_ids = [record.spu_id for record in records if record.spu_id]
    if not spu_ids:
        return {}
    try:
        return _primary_images(spu_ids, prefer_variant=True)
    except Exception:  # pragma: no cover - 媒体表异常不该拖垮通知列表
        return {}


def _review_spec_map(records, locale: str) -> dict:
    """好评通知 → 本地化规格（按通知 pk 索引）。整页固定 3 条 SQL，不逐条查。

    规格来源与 ``_review_product_payload`` 一致：优先关联订单明细里第一条商品
    的 SKU；历史快照没有 SKU 时不出现在结果里（调用方回退快照原文）。
    """

    order_ids = [
        record.order_id
        for record in records
        if record.kind == MerchantNotification.Kind.REVIEW and record.order_id
    ]
    if not order_ids:
        return {}
    from orders.models import OrderItem

    first_sku_by_order: dict[int, int] = {}
    for order_id, sku_id in (
        OrderItem.objects.filter(merchant_order_id__in=order_ids)
        .order_by("merchant_order_id", "pk")
        .values_list("merchant_order_id", "offer__sku_id")
    ):
        if sku_id and order_id not in first_sku_by_order:
            first_sku_by_order[order_id] = sku_id
    if not first_sku_by_order:
        return {}
    raw_specs = dict(
        Sku.objects.filter(pk__in=set(first_sku_by_order.values())).values_list(
            "pk", "specification"
        )
    )
    localized = specification_map_by_sku_id(raw_specs, locale)
    result = {}
    for record in records:
        if record.kind != MerchantNotification.Kind.REVIEW:
            continue
        sku_id = first_sku_by_order.get(record.order_id)
        if sku_id is not None and sku_id in localized:
            result[record.pk] = localized[sku_id]
    return result


def _review_product_payload(
    record: MerchantNotification,
    product_names=None,
    image_url="",
    localized_spec=None,
) -> dict:
    """好评通知的商品信息：订单明细（图片 / 规格 / 金额）优先，历史快照兜底。

    与平台运营侧 ``merchant_ops.views_notifications._product_payload`` 同一口径，
    这里补上商家端卡片需要的 ``name`` / ``spec`` / ``amount`` / ``image`` 字段。
    ``localized_spec`` 是该通知在请求语言下的规格 dict（列表整页批量取）。
    """

    from merchant_ops.views_notifications import _product_payload as ops_product_payload

    snapshot = record.product_snapshot or {}
    detail = ops_product_payload(record) or {}
    if localized_spec is not None:
        specification = localized_spec
    else:
        specification = (
            detail.get("specification")
            or snapshot.get("specification")
            or snapshot.get("spec")
            or {}
        )
    if not isinstance(specification, dict):
        specification = {}
    # 兼容三代快照字段名：title / name（演示数据）/ 订单明细实付。
    title = detail.get("title") or snapshot.get("title") or snapshot.get("name") or ""
    snapshot_id = _snapshot_spu_id(snapshot)
    localized = (product_names or {}).get(snapshot_id) if snapshot_id and product_names else None
    name = localized or title
    quantity = detail.get("quantity") or snapshot.get("quantity") or 0
    amount = detail.get("amount")
    if not amount:
        # 老快照只有 unit_price / price；金额 = 单价 × 数量，口径与平台运营侧一致。
        try:
            unit_price = snapshot.get("unit_price") or snapshot.get("price")
            amount = (
                money_str(Decimal(str(unit_price)) * Decimal(str(quantity or 1)))
                if unit_price
                else None
            )
        except Exception:  # pragma: no cover - 脏快照不阻塞详情
            amount = None
    image = image_url or detail.get("image") or ""
    return {
        "id": snapshot_id,
        "name": name,
        "title": name,
        "specification": specification,
        "spec": _spec_label(specification),
        "quantity": quantity,
        "amount": amount,
        "price": amount,
        "image": image,
        "images": [image] if image else [],
    }


def _notification_payload(
    record: MerchantNotification,
    *,
    detail=False,
    product_names=None,
    image_url="",
    locale="",
    spec_map=None,
) -> dict:
    # 用户口径（2026-12-04）：普通通知原文照发（中文就中文、英文就英文）；
    # **只有好评通知**除评论正文（``content``）外都要按当前语言展示——标题走
    # 固定话术映射，商品名/规格走上文 batch 映射，正文保持原样。
    if record.kind == MerchantNotification.Kind.REVIEW:
        product = _review_product_payload(
            record,
            product_names,
            image_url,
            (spec_map or {}).get(record.pk),
        )
        title = localize_review_notification_title(record.title, locale)
    else:
        product = record.product_snapshot or None
        title = record.title
    payload = {
        "id": str(record.public_id),
        "kind": record.kind,
        "title": title,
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
        locale = request_locale(request)
        product_names = title_map_by_public_id(
            [
                snapshot_id
                for snapshot_id in (
                    _snapshot_spu_id(record.product_snapshot) for record in rows if record.product_snapshot
                )
                if snapshot_id
            ],
            locale,
        )
        # 好评通知的规格值：整页一次批量取（订单明细第一条 SKU → 规格译文）。
        spec_map = _review_spec_map(rows, locale)
        # 商品展示图：整页批量取一次（MediaUsage 主图 + card/thumb 派生图）。
        images = _notification_image_map(rows)
        return Response(
            {
                "items": [
                    _notification_payload(
                        record,
                        product_names=product_names,
                        image_url=images.get(record.spu_id, ""),
                        locale=locale,
                        spec_map=spec_map,
                    )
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
        snapshot_id = _snapshot_spu_id(snapshot)
        locale = request_locale(request)
        product_names = title_map_by_public_id(
            [snapshot_id] if snapshot_id else [],
            locale,
        )
        spec_map = _review_spec_map([record], locale)
        images = _notification_image_map([record])
        return Response(
            {
                "notification": _notification_payload(
                    record,
                    detail=True,
                    product_names=product_names,
                    image_url=images.get(record.spu_id, ""),
                    locale=locale,
                    spec_map=spec_map,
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
        # 2026-12-03 晚用户口径反转（本日 c9d1707 的相反口径）：**商家回复后保持已读**，
        # 不再把 read_at 清空——商家自己回过的通知不应再回红点/未读计数。
        # 平台侧回复仍置未读（``views_notifications.py``），那是「有新内容给商家看」，
        # 与商家自己回复是两件事；这里若原本未读，顺手补成已读，保证回复后一定是已读。
        if record.read_at is None:
            record.read_at = timezone.now()
            record.save(update_fields=["read_at", "updated_at"])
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
