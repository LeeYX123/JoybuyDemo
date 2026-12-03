"""A11 平台通知推送：普通通知 + 指定店铺商品好评 + 多轮回复。"""

from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from catalog.models import Spu
from merchant_ops.api_utils import OpsAPIView, iso, money_str, paginate, require
from merchant_ops.reply_images import validated_reply_images
from merchant_ops.search_utils import build_title_search_q
from merchants.models import Merchant
from notifications.models import MerchantNotification, MerchantNotificationReply
from offers.models import Offer


def _product_title(spu: Spu) -> str:
    for translation in spu.translations.all():
        if translation.title:
            return translation.title
    return f"SPU {str(spu.public_id)[:8]}"


# A2-08 / A2-09 / S2-10：好评通知的商品信息是同一套字段——
# 商品标题、规格、数量、金额、商品图片；**不返回商品 ID**（含 SPU… 内部编号）。
def _spu_image(spu: Spu) -> str:
    if spu is None:
        return ""
    urls = [str(url).strip() for url in (spu.image_urls or []) if str(url).strip()]
    return urls[0] if urls else ""


def _specification(item) -> dict:
    if item is None or item.offer_id is None:
        return {}
    try:
        return item.offer.sku.specification or {}
    except Exception:  # pragma: no cover - 商品/规格被删时历史快照兜底
        return {}


def _product_payload(record: MerchantNotification) -> dict | None:
    """好评通知的商品信息：优先读关联订单明细（含规格/图片），兜底读历史快照。"""

    snapshot = record.product_snapshot or {}
    item = None
    if record.order_id:
        item = record.order.items.select_related("offer__sku__spu").first()
    if item is not None:
        spu = item.offer.sku.spu if item.offer_id and item.offer.sku_id else None
        return {
            "title": item.title,
            "specification": _specification(item),
            "quantity": item.quantity,
            "amount": money_str(item.unit_price * item.quantity),
            "image": _spu_image(spu),
        }
    if not snapshot:
        return None
    # 历史快照（迭代02 造的数据）只有 title/quantity/unit_price，没有规格与图片。
    quantity = snapshot.get("quantity") or 0
    unit_price = snapshot.get("unit_price")
    amount = None
    try:
        amount = money_str(Decimal(str(unit_price)) * Decimal(str(quantity))) if unit_price else None
    except Exception:  # pragma: no cover - 脏快照不阻塞详情
        amount = None
    return {
        "title": snapshot.get("title") or "",
        "specification": snapshot.get("specification") or {},
        "quantity": quantity,
        "amount": amount,
        "image": _spu_image(record.spu) if record.spu_id else "",
    }


def _notification_payload(record: MerchantNotification, *, detail: bool = False) -> dict:
    payload = {
        "id": str(record.public_id),
        "merchant": {
            "id": str(record.merchant.public_id),
            "name": record.merchant.display_name,
        },
        "kind": record.kind,
        "title": record.title,
        "content": record.content,
        "rating": record.rating,
        "images": list(record.images or []),
        # A2-09：商品标题 / 规格 / 数量 / 金额 / 商品图片；不再返回商品 ID。
        "product": _product_payload(record),
        # 好评通知的关联订单（迭代02）：商家端好评详情展示。
        # X2-01：对外展示子订单号，父订单号仅内部关联。
        "order": (
            {
                "id": str(record.order.public_id),
                "order_no": str(record.order.public_id),
                "order_no_display": str(record.order.public_id),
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
                # A2-08：回复图片（URL 数组），文字与图片同一条消息。
                "images": list(reply.images or []),
                "created_at": iso(reply.created_at),
            }
            for reply in record.replies.all()
        ]
    return payload


class AdminNotificationsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]
    view_permissions = ["notifications.view"]

    def get(self, request):
        queryset = MerchantNotification.objects.select_related("merchant")
        kind = (request.query_params.get("kind") or "").strip().upper()
        if kind in {"NORMAL", "REVIEW"}:
            queryset = queryset.filter(kind=kind)
        read = (request.query_params.get("read") or "").strip()
        if read in {"1", "true"}:
            queryset = queryset.filter(read_at__isnull=False)
        elif read in {"0", "false"}:
            queryset = queryset.filter(read_at__isnull=True)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-12-03 用户口径：三个页签的搜索框同时支持「商家 ID」（JYM…）。
            queryset = queryset.filter(
                Q(title__icontains=query)
                | Q(content__icontains=query)
                | Q(merchant__display_name__icontains=query)
                | Q(merchant__public_id__icontains=query)
            )
        rows, meta = paginate(queryset, request)
        return Response({"items": [_notification_payload(row) for row in rows], **meta})

    def post(self, request):
        payload = request.data or {}
        kind = (payload.get("kind") or "NORMAL").strip().upper()
        title = require(payload, "title", label="通知标题").strip()
        content = (payload.get("content") or "").strip()

        if kind == "REVIEW":
            merchant = _resolve_merchant(require(payload, "merchant_id", label="店铺"))
            # 迭代02：好评推送改为关联【店铺订单】——必须选一笔该店
            # 【已完成】且【未评价】（从未推送过好评）的订单。
            order_id = require(payload, "order_id", label="店铺订单")
            from orders.models import MerchantOrder

            suborder = (
                MerchantOrder.objects.select_related("merchant")
                .filter(public_id=str(order_id), merchant=merchant)
                .first()
            )
            if suborder is None:
                raise StaffApiError(
                    business_code="ORDER_NOT_FOUND",
                    message="订单不存在或不属于该店铺。",
                    status_code=404,
                )
            if suborder.status != MerchantOrder.Status.COMPLETED:
                raise StaffApiError(
                    business_code="ORDER_NOT_COMPLETED",
                    message="只能对【已完成】的订单推送商品好评。",
                    status_code=400,
                )
            if MerchantNotification.objects.filter(order=suborder).exists():
                raise StaffApiError(
                    business_code="ORDER_ALREADY_REVIEWED",
                    message="该订单已推送过好评（未评价订单才会展示）。",
                    status_code=409,
                )
            first_item = suborder.items.first()
            spu = first_item.offer.sku.spu if first_item else None
            rating = int(payload.get("rating") or 5)
            if rating < 1 or rating > 5:
                raise StaffApiError(
                    business_code="RATING_INVALID",
                    message="星级必须在 1 到 5 之间。",
                    status_code=400,
                )
            images = payload.get("images") or []
            if not isinstance(images, list) or len(images) > 5:
                raise StaffApiError(
                    business_code="IMAGES_INVALID",
                    message="评论图片最多 5 张。",
                    status_code=400,
                )
            product_snapshot = (
                {
                    "product_id": str(spu.public_id),
                    "title": first_item.title,
                    "quantity": first_item.quantity,
                    "unit_price": str(first_item.unit_price),
                }
                if first_item
                else {}
            )
            record = MerchantNotification.objects.create(
                merchant=merchant,
                kind=MerchantNotification.Kind.REVIEW,
                title=title,
                content=content,
                spu=spu,
                product_snapshot=product_snapshot,
                order=suborder,
                rating=rating,
                images=[str(url).strip() for url in images if str(url).strip()],
                read_at=None,
                created_by=request.staff_account,
            )
            created = [record]
        else:
            # 「全部接单商家」= 所有可经营店铺，各生成一条独立站内信。
            target = (payload.get("target") or "ALL").strip().upper()
            if target == "ALL":
                merchants = list(
                    Merchant.objects.filter(
                        onboarding_status=Merchant.OnboardingStatus.ACTIVE
                    ).exclude(merchant_type=Merchant.Type.IMPORT_FALLBACK)
                )
            else:
                merchants = [_resolve_merchant(require(payload, "merchant_id", label="店铺"))]
            if not merchants:
                raise StaffApiError(
                    business_code="NO_RECIPIENT", message="没有可接收通知的商家。", status_code=400
                )
            created = [
                MerchantNotification.objects.create(
                    merchant=merchant,
                    kind=MerchantNotification.Kind.NORMAL,
                    title=title,
                    content=content,
                    created_by=request.staff_account,
                )
                for merchant in merchants
            ]

        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_NOTIFICATION_SENT",
            target_type="merchant_notification",
            target_id=str(created[0].public_id),
            reason="",
            before_state={},
            after_state={"title": title, "kind": kind, "recipients": len(created)},
        )
        return Response(
            {
                "notifications": [_notification_payload(row) for row in created],
                "count": len(created),
            },
            status=201,
        )


# S-24（迭代文档07，2026-12-02）：回复图片校验抽到
# ``merchant_ops.reply_images.validated_reply_images``，商家端回复接口复用同一份；
# 这里保留旧名字以免既有调用点/单测失效。
_validated_reply_images = validated_reply_images


class AdminNotificationDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]
    view_permissions = ["notifications.view"]

    def _get(self, public_id):
        record = (
            MerchantNotification.objects.select_related("merchant", "order", "spu")
            .prefetch_related("replies", "order__items__offer__sku__spu")
            .filter(public_id=public_id)
            .first()
        )
        if record is None:
            raise StaffApiError(
                business_code="NOTIFICATION_NOT_FOUND", message="通知不存在。", status_code=404
            )
        return record

    def get(self, request, public_id):
        return Response({"notification": _notification_payload(self._get(public_id), detail=True)})


def _review_buyer_label(record) -> str:
    """好评通知线程的「买家侧」署名（2026-12-02 #5 用户定案）。

    买家只能通过评价表达自己，管理端在 REVIEW 线程里的回复按买家侧呈现，
    署名取该子单所属买家的昵称（display_name）；取不到就留空，由前端兜底显示「买家」。
    """

    suborder = record.order if record.order_id else None
    order = getattr(suborder, "order", None) if suborder is not None else None
    # Order 上的买家字段叫 ``account``（不是 buyer），别写错——写错只会静默空署名。
    buyer = getattr(order, "account", None) if order is not None else None
    return str(getattr(buyer, "display_name", "") or "").strip()[:120]


class AdminNotificationReplyView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]

    def post(self, request, public_id):
        record = MerchantNotification.objects.filter(public_id=public_id).first()
        if record is None:
            raise StaffApiError(
                business_code="NOTIFICATION_NOT_FOUND", message="通知不存在。", status_code=404
            )
        payload = request.data or {}
        content = str(payload.get("content") or "").strip()
        # A2-08：回复支持带图（URL 数组，最多 9 张，单张 ≤10MB 由上传接口把关）。
        images = _validated_reply_images(payload.get("images"))
        if not content and not images:
            raise StaffApiError(
                business_code="FIELD_REQUIRED", message="回复内容不能为空。", status_code=400
            )
        if len(content) > 1000:
            raise StaffApiError(
                business_code="CONTENT_TOO_LONG", message="回复最多 1000 个字。", status_code=400
            )
        # #5（2026-12-02 用户定案）：好评通知线程里的回复按【买家】呈现——
        # 买家只能用评价说话，管理端代回的内容属于买家侧；其它类型通知仍是平台回复。
        if record.kind == MerchantNotification.Kind.REVIEW:
            reply_role = MerchantNotificationReply.Role.BUYER
            author_label = _review_buyer_label(record)
        else:
            reply_role = MerchantNotificationReply.Role.PLATFORM
            author_label = request.staff_account.display_name
        reply = MerchantNotificationReply.objects.create(
            notification=record,
            role=reply_role,
            author_label=author_label,
            content=content,
            images=images,
        )
        # 平台回复后商家端重新未读（文档 M10 明确要求）。
        record.read_at = None
        record.save(update_fields=["read_at", "updated_at"])
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_NOTIFICATION_REPLIED",
            target_type="merchant_notification",
            target_id=str(record.public_id),
            reason="",
            before_state={},
            after_state={"reply_id": reply.pk, "images": len(images)},
        )
        return Response(
            {
                "reply": {
                    "id": reply.pk,
                    "role": reply.role,
                    "author": reply.author_label,
                    "content": reply.content,
                    "images": list(reply.images or []),
                    "created_at": iso(reply.created_at),
                }
            },
            status=201,
        )


class AdminNotificationMerchantsView(OpsAPIView):
    """确认店铺选择的搜索框数据源。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]
    view_permissions = ["notifications.view"]

    def get(self, request):
        query = (request.query_params.get("q") or "").strip()
        queryset = Merchant.objects.exclude(merchant_type=Merchant.Type.IMPORT_FALLBACK).exclude(
            onboarding_status=Merchant.OnboardingStatus.DRAFT
        )
        if query:
            # 2026-11-28 可搜索下拉框：店铺编号 JYM 整号/部分号都能搜。
            queryset = queryset.filter(
                Q(display_name__icontains=query)
                | Q(slug__icontains=query)
                | Q(public_id__icontains=query)
            )
        return Response(
            {
                "items": [
                    {
                        "id": str(merchant.public_id),
                        "name": merchant.display_name,
                        "status": merchant.onboarding_status,
                    }
                    for merchant in queryset.order_by("-created_at")[:20]
                ]
            }
        )


class AdminNotificationOrdersView(OpsAPIView):
    """好评推送的【店铺订单】下拉：该店已完成且未评价的订单，支持订单号搜索。

    迭代02：【店铺商品】改为【店铺订单】——"已完成"= 子单状态 COMPLETED，
    "未评价"= 该订单从未被推送过好评通知。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]
    view_permissions = ["notifications.view"]

    def get(self, request):
        from orders.models import MerchantOrder

        merchant = _resolve_merchant(require(request.query_params, "merchant_id", label="店铺"))
        query = (request.query_params.get("q") or "").strip()
        completed = MerchantOrder.objects.select_related("order__account").filter(
            merchant=merchant, status=MerchantOrder.Status.COMPLETED
        )
        if query:
            # 2026-12-03 用户反馈「搜已完成订单搜不到」的根因收口：原实现只按**子单号**
            # 匹配，而管理端订单页/商家端还可能给到父订单号或商品名，按这些搜必然空。
            # 现在三种都能搜：子单号、父订单号、商品标题（占位文案一直这么承诺）。
            completed = completed.filter(
                Q(public_id__icontains=query)
                | Q(order__public_id__icontains=query)
                | Q(items__title__icontains=query)
            ).distinct()
        # 「未评价」= 该子单从未推送过好评；已推送的订单不能再推（409），
        # 但也别让它静默消失——下面单独回一份 excluded_reviewed 给前端提示。
        unreviewed = completed.exclude(review_notifications__isnull=False)
        reviewed = completed.filter(review_notifications__isnull=False)
        rows = []
        for order in unreviewed.order_by("-settled_at", "-pk")[:30]:
            first_item = order.items.first()
            rows.append(
                {
                    "id": str(order.public_id),
                    # 2026-12-03：展示完整子单号（原来只截 8 位，用户按完整号搜时
                    # 会误以为没命中）。
                    "order_no": str(order.public_id),
                    "buyer": order.order.account.email
                    or order.order.account.phone_e164
                    or "买家",
                    "completed_at": iso(order.settled_at) or iso(order.updated_at),
                    "amount": money_str(order.items_total),
                    "product": first_item.title if first_item else "",
                }
            )
        excluded_reviewed = [
            {"id": str(order.public_id), "order_no": str(order.public_id)}
            for order in reviewed.order_by("-settled_at", "-pk")[:5]
        ]
        return Response({"items": rows, "excluded_reviewed": excluded_reviewed})


class AdminNotificationProductsView(OpsAPIView):
    """按店铺过滤「该店已上架商品」，避免管理员翻几百条下拉。"""

    permission_classes = [StaffRbacPermission]
    required_permissions = ["notifications.manage"]
    view_permissions = ["notifications.view"]

    def get(self, request):
        merchant = _resolve_merchant(require(request.query_params, "merchant_id", label="店铺"))
        query = (request.query_params.get("q") or "").strip()
        spu_ids = (
            Offer.objects.filter(merchant=merchant, status=Offer.Status.ACTIVE)
            .values_list("sku__spu_id", flat=True)
            .distinct()
        )
        queryset = (
            Spu.objects.filter(pk__in=list(spu_ids))
            .select_related("local_category")
            .prefetch_related("translations")
        )
        if query:
            # 2026-12-03：商品名搜索切到统一实现（FULLTEXT 候选 + 精确 LIKE），
            # 不再 JOIN translations + DISTINCT（会产生重复行与临时表）。
            title_condition = build_title_search_q(query)
            if title_condition is not None:
                queryset = queryset.filter(title_condition)
        rows = []
        for spu in queryset[:30]:
            offer = (
                Offer.objects.select_related("currency")
                .filter(merchant=merchant, sku__spu=spu, status=Offer.Status.ACTIVE)
                .order_by("current_price")
                .first()
            )
            rows.append(
                {
                    "id": str(spu.public_id),
                    "name": _product_title(spu),
                    "category": spu.local_category.name_zh
                    if spu.local_category and spu.local_category.name_zh
                    else (spu.local_category.name if spu.local_category else ""),
                    "price": money_str(offer.current_price) if offer else None,
                    "currency": offer.currency.code if offer else "",
                    "cost": money_str(offer.cost_price) if offer and offer.cost_price else None,
                    "image": (spu.image_urls or [None])[0],
                }
            )
        return Response({"items": rows})


def _resolve_merchant(value) -> Merchant:
    merchant = Merchant.objects.filter(public_id=value).first() if value else None
    if merchant is None:
        raise StaffApiError(
            business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
        )
    return merchant


def _resolve_listed_product(merchant: Merchant, value) -> Spu:
    spu = Spu.objects.filter(public_id=value).prefetch_related("translations").first()
    if spu is None:
        raise StaffApiError(
            business_code="PRODUCT_NOT_FOUND", message="商品不存在。", status_code=404
        )
    listed = Offer.objects.filter(
        merchant=merchant, sku__spu=spu, status=Offer.Status.ACTIVE
    ).exists()
    if not listed:
        raise StaffApiError(
            business_code="PRODUCT_NOT_LISTED",
            message="该商品不属于该店铺的已上架商品。",
            status_code=400,
        )
    return spu


def _product_snapshot(spu: Spu) -> dict:
    offer = (
        Offer.objects.select_related("currency")
        .filter(sku__spu=spu, status=Offer.Status.ACTIVE)
        .order_by("current_price")
        .first()
    )
    return {
        "id": str(spu.public_id),
        "name": _product_title(spu),
        "category": spu.local_category.name if spu.local_category else "",
        "price": money_str(offer.current_price) if offer else None,
        "cost": money_str(offer.cost_price) if offer and offer.cost_price else None,
        "image": (spu.image_urls or [None])[0],
        "snapshot_at": iso(timezone.now()),
    }
