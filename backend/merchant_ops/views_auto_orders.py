"""一键下单（自动化下单任务）管理端接口（迭代02）。

创建向导的数据源：
- 白名单用户：复用 ``/admin/buyers/accounts?whitelisted=1``；
- 商家：复用 ``/admin/merchants``；
- 商品与规格：``GET /admin/auto-orders/options?merchant_id=&q=``（只列可售商品，
  已下架商品不展示——doc02 拍板）。
"""

import uuid
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import OpsAPIView, iso, money_str, paginate
from merchant_ops.search_utils import (
    NORMALISED_ALIAS,
    apply_text_or_id_filter,
    build_snapshot_title_q,
    build_title_search_q,
    rank_applies,
    title_search_rank,
)
from orders.auto_order_services import (
    AutoOrderError,
    cancel_auto_order_task,
    create_auto_order_task,
    execute_due_auto_orders,
)
from orders.models import AutoOrderTask

# 2026-11-29：一键下单可选支付方式（与购物端支付页 12 项一致），并保留
# 订单支付方式枚举中其余历史值的中英文展示名（与订单详情同口径）。
PAYMENT_METHOD_LABELS = {
    "BALANCE": ("余额支付", "Balance"),
    "CARD": ("银行卡", "Card"),
    "VISA": ("Visa", "Visa"),
    "MASTERCARD": ("Mastercard", "Mastercard"),
    "MAESTRO": ("Maestro", "Maestro"),
    "AMEX": ("American Express", "American Express"),
    "DINERS": ("Diners Club", "Diners Club"),
    "DISCOVER": ("Discover", "Discover"),
    "JCB": ("JCB", "JCB"),
    "UNIONPAY": ("银联", "UnionPay"),
    "GOOGLE_PAY": ("Google Pay", "Google Pay"),
    "APPLE_PAY": ("Apple Pay", "Apple Pay"),
    "WECHAT_PAY": ("微信支付", "WeChat Pay"),
    "PAYPAL": ("PayPal", "PayPal"),
    "REVOLUT_PAY": ("Revolut Pay", "Revolut Pay"),
    "NEW_PAY": ("NewPay", "NewPay"),
    "KLARNA": ("Klarna", "Klarna"),
}


def _payment_labels(value: str) -> tuple[str, str]:
    value = str(value or "").strip().upper()
    return PAYMENT_METHOD_LABELS.get(value, (value, value))


def _item_payload(item) -> dict:
    unit_price = item["unit_price"]
    subtotal = unit_price * item["quantity"] if unit_price is not None else None
    return {
        "offer_id": item["offer_id"],
        "product_title": item["product_title"],
        "specification": item["specification"] or {},
        "quantity": item["quantity"],
        "unit_price": money_str(unit_price) if unit_price is not None else None,
        "subtotal": money_str(subtotal) if subtotal is not None else None,
    }


def _task_item_rows(task: AutoOrderTask) -> list[dict]:
    """任务明细快照；历史任务（无明细）回退到任务上的旧单条字段。"""

    rows = list(task.items.all())
    if rows:
        return [
            {
                "offer_id": str(row.offer.public_id) if row.offer_id else "",
                "product_title": row.product_title,
                "specification": row.specification or {},
                "quantity": row.quantity,
                "unit_price": row.unit_price,
            }
            for row in rows
        ]
    if task.offer_id or task.product_title:
        return [
            {
                "offer_id": str(task.offer.public_id) if task.offer_id else "",
                "product_title": task.product_title,
                "specification": task.specification or {},
                "quantity": task.quantity,
                "unit_price": task.unit_price,
            }
        ]
    return []


def _task_sub_order_nos(task: AutoOrderTask) -> list[str]:
    """A2-03：任务执行后生成的**商家子单号**列表（父订单号不在此列，X2-01）。

    一个任务拆出多个子单（多商家/跨拆单）时全部返回，前端悬浮展示完整列表；
    未执行 / 执行失败 / 已取消返回空数组。
    """

    if not task.executed_order_id:
        return []
    return [str(order.public_id) for order in task.executed_order.merchant_orders.all()]


def _task_payload(task: AutoOrderTask) -> dict:
    label_zh, label_en = _payment_labels(task.payment_method)
    items = [_item_payload(row) for row in _task_item_rows(task)]
    total = sum(
        (
            (Decimal(str(item["subtotal"])) if item["subtotal"] is not None else Decimal("0"))
            for item in items
        ),
        Decimal("0"),
    )
    total_quantity = sum(item["quantity"] for item in items)
    first = items[0] if items else None
    sub_order_nos = _task_sub_order_nos(task)
    return {
        "id": str(task.public_id),
        "buyer": {
            "id": str(task.account.public_id),
            "name": task.account.email or task.account.phone_e164 or "买家",
            "balance": money_str(task.account.balance),
        },
        "merchant": {"id": str(task.merchant.public_id), "name": task.merchant.display_name},
        # 迭代04 M02：明细快照（多商品多规格）；旧单条字段保留兼容。
        "items": items,
        "item_count": len(items),
        "quantity_total": total_quantity,
        "total": money_str(total),
        # 迭代04 M01：收件人快照（手填，不写地址簿）。
        "recipient_name": task.recipient_name,
        "recipient_address": task.recipient_address,
        "product_title": first["product_title"] if first else task.product_title,
        "specification": first["specification"] if first else task.specification or {},
        "quantity": total_quantity,
        "unit_price": first["unit_price"] if first else (
            money_str(task.unit_price) if task.unit_price is not None else None
        ),
        "payment_method": task.payment_method,
        "payment_method_label": label_zh,
        "payment_method_label_en": label_en,
        "trigger_at": iso(task.trigger_at),
        "status": task.status,
        "failure_reason": task.failure_reason,
        # A2-03：列表「订单号」列只展示子订单号。``child_order_nos`` 是 fe-admin 的
        # 正式字段名（``sub_order_nos`` 同值保留，历史前端在用）；一个任务多个子单
        # 时全部返回，前端悬浮看全。``order_no`` 取第一个，``order_no_display``
        # 未执行时为「—」。父订单号仅内部关联，不得展示（X2-01）。
        "child_order_nos": sub_order_nos,
        "sub_order_nos": sub_order_nos,
        "order_no": sub_order_nos[0] if sub_order_nos else None,
        "order_no_display": sub_order_nos[0] if sub_order_nos else "—",
        # 父订单号仅内部关联，不得展示（X2-01）。
        "executed_order_id": str(task.executed_order.public_id)
        if task.executed_order_id
        else None,
        "executed_at": iso(task.executed_at),
        "created_at": iso(task.created_at),
    }


def _run_due_lazily() -> None:
    """开发环境无调度器的兜底：管理端列表页读取时顺手执行到点任务。

    生产环境由 ``run_order_sweeps``（cron）承担，见 docs/08。
    """

    try:
        execute_due_auto_orders()
    except Exception:  # pragma: no cover - 清扫失败不阻塞列表读取
        pass


class AdminAutoOrdersView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def get(self, request):
        _run_due_lazily()
        queryset = AutoOrderTask.objects.select_related(
            "account", "merchant", "executed_order"
        ).prefetch_related("items__offer", "executed_order__merchant_orders")
        status = (request.query_params.get("status") or "").strip().upper()
        if status and status != "ALL" and status in AutoOrderTask.Status.values:
            queryset = queryset.filter(status=status)
        query = (request.query_params.get("q") or "").strip()
        if query:
            # 2026-11-28 可搜索下拉框：买家号（JYU）/商家号（JYM）整号或部分号也能搜。
            # A-11（2026-12-02）：先判形态再分流。UUID 形态（任务 UUID 整号/前缀）
            # 只走 ID 分支；关键词形态才拼标题（快照标题，经 search_utils 归一化）
            # + 买家/商家/订单号这些文本分支。
            queryset = apply_text_or_id_filter(
                queryset,
                query,
                title_q_builder=lambda raw: build_snapshot_title_q(
                    raw, field="product_title", normalise_alias=NORMALISED_ALIAS
                ),
                id_field="public_id",
                normalise_field="product_title",
                extra_text_q=lambda raw: (
                    Q(account__email__icontains=raw)
                    | Q(account__public_id__icontains=raw)
                    | Q(merchant__display_name__icontains=raw)
                    | Q(merchant__public_id__icontains=raw)
                    # X2-01：按子单号 / 父单号都能搜到任务。
                    | Q(executed_order__public_id__icontains=raw)
                    | Q(executed_order__merchant_orders__public_id__icontains=raw)
                ),
            ).distinct()
        # A2-04：默认按创建时间倒序（最新在最前），切换筛选/翻页由同一 order_by 保持。
        rows, meta = paginate(queryset.order_by("-created_at", "-pk"), request)
        return Response({"items": [_task_payload(row) for row in rows], **meta})

    def post(self, request):
        from accounts_buyers.models import BuyerAccount
        from merchants.models import Merchant
        from offers.models import Offer

        payload = request.data or {}

        def _uuid(value, label):
            try:
                return uuid.UUID(str(value))
            except (ValueError, AttributeError, TypeError) as exc:
                raise StaffApiError(
                    business_code="ID_INVALID", message=f"{label} 格式不正确。", status_code=400
                ) from exc

        # 2026-11-27 全站编号改造：买家号是 JYU+10 位字符串，不再按 UUID 解析。
        account_id = str(payload.get("account_id") or "").strip()
        account = (
            BuyerAccount.objects.filter(public_id__iexact=account_id).first()
            if account_id
            else None
        )
        # 商家 ID 是 JYM+10 位字符串，按字符串精确匹配。
        merchant_id = str(payload.get("merchant_id") or "").strip()
        if not merchant_id:
            raise StaffApiError(
                business_code="ID_INVALID", message="商家 格式不正确。", status_code=400
            )
        merchant = Merchant.objects.filter(public_id__iexact=merchant_id).first()
        # 商品规格（Offer）仍是 UUID，保持原解析。
        # 迭代04 M02：优先读 items（多商品多规格）；旧调用方仍可传
        # offer_id + quantity，按单条明细处理。
        raw_items = payload.get("items")
        resolved_items = []
        if isinstance(raw_items, list) and raw_items:
            for index, entry in enumerate(raw_items, start=1):
                entry = entry if isinstance(entry, dict) else {}
                item_offer = (
                    Offer.objects.select_related("sku__spu", "currency")
                    .filter(public_id=_uuid(entry.get("offer_id"), "商品规格"))
                    .first()
                )
                if item_offer is None:
                    raise StaffApiError(
                        business_code="OFFER_NOT_FOUND",
                        message=f"第 {index} 个明细的商品规格不存在。",
                        status_code=404,
                    )
                resolved_items.append(
                    {"offer": item_offer, "quantity": entry.get("quantity")}
                )
            offer = resolved_items[0]["offer"]
            quantity = resolved_items[0]["quantity"]
        else:
            offer = (
                Offer.objects.select_related("sku__spu", "currency")
                .filter(public_id=_uuid(payload.get("offer_id"), "商品规格"))
                .first()
            )
            try:
                quantity = int(payload.get("quantity") or 1)
            except (TypeError, ValueError) as exc:
                raise StaffApiError(
                    business_code="QUANTITY_INVALID", message="数量必须是正整数。", status_code=400
                ) from exc
            resolved_items = [{"offer": offer, "quantity": quantity}]
        trigger_raw = payload.get("trigger_at")
        trigger_at = None
        if trigger_raw:
            from django.utils.dateparse import parse_datetime

            trigger_at = parse_datetime(str(trigger_raw))
            if trigger_at is None:
                raise StaffApiError(
                    business_code="TRIGGER_TIME_INVALID", message="触发时间格式不正确。", status_code=400
                )
            if timezone.is_naive(trigger_at):
                # 2026-12-01 用户口径：naive 输入一律按平台时区（Europe/London）
                # 解释；带 offset 的采信绝对时刻。库内仍存 UTC，展示走 ``iso()``。
                trigger_at = timezone.make_aware(trigger_at)

        if account is None:
            raise StaffApiError(
                business_code="ACCOUNT_NOT_FOUND", message="买家账号不存在。", status_code=404
            )
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        # 2026-11-28 用户拍板「不扣除余额」：一键下单不再校验/扣减买家余额
        # （与 place_order 的余额口径一致——BALANCE 仅记录支付方式，另行结算）。
        # 2026-11-29：支付方式随任务提交（非法值由服务层校验并返回 400）。
        payment_method = str(payload.get("payment_method") or "").strip().upper()
        # 迭代04 M01：收件人两个输入框手填；空值/超长/非法字符由服务层校验。
        recipient_name = str(payload.get("recipient_name") or "")
        recipient_address = str(payload.get("recipient_address") or "")
        try:
            task = create_auto_order_task(
                account=account,
                merchant=merchant,
                items=resolved_items,
                recipient_name=recipient_name,
                recipient_address=recipient_address,
                trigger_at=trigger_at,
                created_by=request.staff_account,
                payment_method=payment_method,
            )
        except AutoOrderError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=400
            ) from exc

        record_audit(
            request=request,
            actor=request.staff_account,
            action="AUTO_ORDER_TASK_CREATED",
            target_type="auto_order_task",
            target_id=str(task.public_id),
            reason="",
            before_state={},
            after_state={
                "buyer": str(account.public_id),
                "merchant": str(merchant.public_id),
                "items": [
                    {
                        "offer": str(row["offer"].public_id),
                        "quantity": row["quantity"],
                    }
                    for row in resolved_items
                    if row.get("offer") is not None
                ],
                "recipient_name": task.recipient_name,
                "recipient_address": task.recipient_address,
                "payment_method": task.payment_method,
                "trigger_at": iso(task.trigger_at),
            },
        )
        return Response({"task": _task_payload(task)}, status=201)


class AdminAutoOrderActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def post(self, request, public_id):
        task = AutoOrderTask.objects.filter(public_id=public_id).first()
        if task is None:
            raise StaffApiError(
                business_code="TASK_NOT_FOUND", message="任务不存在。", status_code=404
            )
        action = ((request.data or {}).get("action") or "").strip().lower()
        if action != "cancel":
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )
        try:
            task = cancel_auto_order_task(task, actor=request.staff_account)
        except AutoOrderError as exc:
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=409
            ) from exc
        record_audit(
            request=request,
            actor=request.staff_account,
            action="AUTO_ORDER_TASK_CANCELED",
            target_type="auto_order_task",
            target_id=str(task.public_id),
            reason="",
            before_state={"status": "PENDING"},
            after_state={"status": task.status},
        )
        return Response({"task": _task_payload(task)})


class AdminAutoOrderOptionsView(OpsAPIView):
    """向导第 3/4 步数据源：某商家的可售商品 + 规格（已下架商品不展示）。

    2026-11-28 改版：向导【选商品】恢复「顶部搜索 + 下方商品卡片区」，
    卡片区按 SPU 服务端分页（page/page_size + has_next），不再 30 条截断；
    搜索词（标题 / SPU UUID 整号或部分号）在 SQL 侧过滤，与卡片列表共用。
    """

    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def get(self, request):
        from catalog.models import Spu
        from merchants.models import Merchant
        from offers.models import Offer

        merchant_id = (request.query_params.get("merchant_id") or "").strip()
        merchant = (
            Merchant.objects.filter(public_id=merchant_id).first() if merchant_id else None
        )
        if merchant is None:
            raise StaffApiError(
                business_code="MERCHANT_NOT_FOUND", message="商家不存在。", status_code=404
            )
        query = (request.query_params.get("q") or "").strip()
        # 该商家在售（ACTIVE offer + 可售 SPU + 有货/未知可售性）。
        listed_offers = Offer.objects.filter(
            merchant=merchant,
            status=Offer.Status.ACTIVE,
            sku__spu__status=Spu.Status.ACTIVE,
            source_availability__in=[
                Offer.SourceAvailability.IN_STOCK,
                Offer.SourceAvailability.UNKNOWN,
            ],
        )
        spu_ids = listed_offers.values_list("sku__spu_id", flat=True).distinct()
        queryset = Spu.objects.filter(pk__in=spu_ids)
        if query:
            # 标题走子查询避免 JOIN 重复行（与 /admin/products 同一做法）；
            # 商品 SPU UUID 整号/部分号也能搜。
            # A-01 / G-05（2026-12-02）：标题匹配复用 search_utils 归一化
            # （iphone18 / iPhone 18 / iPhone-18 同一批结果）+ 相关度排序。
            # A-11（2026-12-02）：形态分流——UUID 形态只走 ID 分支（等值 /
            # 左锚定前缀），不再对 UUID 列做 ``__icontains``。
            queryset = apply_text_or_id_filter(
                queryset,
                query,
                title_q_builder=build_title_search_q,
                id_field="public_id",
            )
            if rank_applies(query):
                queryset = queryset.annotate(_search_rank=title_search_rank(query))
        ordering = (
            ("_search_rank", "-created_at", "-pk")
            if rank_applies(query)
            else ("-created_at", "-pk")
        )
        rows, meta = paginate(queryset.order_by(*ordering), request)

        page_spu_ids = [row.pk for row in rows]
        page_offers = (
            listed_offers.filter(sku__spu_id__in=page_spu_ids)
            .select_related("sku", "currency")
            .order_by("current_price", "pk")
        )
        offers_by_spu = {}
        for offer in page_offers:
            offers_by_spu.setdefault(offer.sku.spu_id, []).append(offer)

        items = []
        # 商品卡图片：媒体库 gallery 首图批量取（一次查询覆盖整页），
        # 兜底 spu.image_urls[0]，再兜底空串。
        gallery_images = _first_gallery_images(page_spu_ids)
        for spu in rows:
            spu_offers = offers_by_spu.get(spu.pk, [])
            first = spu_offers[0] if spu_offers else None
            items.append(
                {
                    "id": str(spu.public_id),
                    "title": _spu_title(spu),
                    "image": _spu_image(spu, gallery_images),
                    "price": money_str(first.current_price) if first else None,
                    "currency": first.currency.code if first else "",
                    "offers": [
                        {
                            "offer_id": str(offer.public_id),
                            "specification": offer.sku.specification or {},
                            "price": money_str(offer.current_price),
                            # G-02（2026-12-02 拍板）：库存不展示、不扣减、不拦截。
                            # 键保留但恒为 None，避免已缓存的旧前端读到 undefined；
                            # 库存列不删，恢复库存闸门前先补超卖防护。
                            "inventory": None,
                        }
                        for offer in spu_offers
                    ],
                }
            )
        return Response({"items": items, **meta})


def _spu_title(spu) -> str:
    for translation in spu.translations.all():
        if translation.title:
            return translation.title
    return f"SPU {str(spu.public_id)[:8]}"


def _first_gallery_images(spu_ids) -> dict[int, str]:
    """SPU pk → 首张本地画廊图 URL（整页一次查询，不逐 SPU 查库）。

    真实库里 ``Spu.image_urls`` 基本是空的（17,894 个 ACTIVE SPU 只有 4 个有值），
    图实际存在媒体库 ``MediaUsage(role="gallery")`` 里。这里与商城详情 / 买家订单 /
    频道楼层用的是同一套取图口径（``MediaUsage`` 按 ``sort_order, pk`` 取首张，
    URL 一律走 ``media.storage.media_url``，不另拼路径），只是把 ``__in`` 批量
    放到一页的所有 SPU 上一次查完。
    """

    if not spu_ids:
        return {}

    from django.contrib.contenttypes.models import ContentType

    from catalog.models import Spu as SpuModel
    from media.models import MediaUsage
    from media.storage import media_url

    spu_type = ContentType.objects.get_for_model(SpuModel)
    usages = (
        MediaUsage.objects.filter(
            content_type=spu_type,
            object_id__in=set(spu_ids),
            role="gallery",
        )
        .select_related("asset")
        .order_by("object_id", "sort_order", "pk")
    )
    images: dict[int, str] = {}
    for usage in usages:
        images.setdefault(usage.object_id, media_url(usage.asset.relative_path))
    return images


def _spu_image(spu, gallery_images: dict[int, str]) -> str:
    """商品卡图片兜底链：媒体库 gallery 首图 → ``spu.image_urls[0]`` → 空串。

    两者都没有时回空串，由前端显示「无图」（不塞占位图，避免把占位图当成真图存进
    一键下单快照）。
    """

    image = gallery_images.get(spu.pk)
    if image:
        return image
    urls = spu.image_urls if isinstance(spu.image_urls, list) else []
    if urls and urls[0]:
        return str(urls[0])
    return ""
