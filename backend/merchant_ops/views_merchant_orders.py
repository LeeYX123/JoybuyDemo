"""商家端 M04 订单管理与订单详情。

数据来自 ``orders.MerchantOrder``（按商家拆分的履约子单）：状态只有
待处理/已发货/已完成三种，物流 8 节点是履约进度而不是第 4 种状态。
发货与本店钱包扣成本走同一事务（05 S2-01：先扣成本再推进状态），
回款由节点 7 触发且只入账一次。

05 S2-03 / S2-04：详情返回**逐行商品明细**（主图 URL / 标题 / 规格 / 数量 /
单价 / 小计）与**完整收货地址 + 收货人姓名**；地址或联系人为空时返回空串/null，
不报错（前端显示「未填写」）。
"""

from decimal import Decimal

from django.db.models import Prefetch, Q
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from audit.services import record_audit
from merchant_ops.api_utils import csv_response, iso, money_str, paginate
from merchant_ops.localization import (
    request_locale,
    specification_map_by_sku_id,
    title_map_by_public_id,
)
from merchant_ops.merchant_context import MerchantAPIView
from merchant_ops.search_utils import (
    NORMALISED_ALIAS,
    apply_text_or_id_filter,
    build_snapshot_title_q,
)
from merchant_ops.services import MerchantOpsError, ship_merchant_order
from merchant_ops.views_catalog import _primary_images, _sku_spec_label
from merchants.models import Merchant
from orders import states
from orders.commerce_payloads import payment_payloads, refund_payloads, shipment_payloads
from orders.models import MerchantOrder, Order, OrderItem

STATUS_TABS = (
    MerchantOrder.Status.PENDING,
    MerchantOrder.Status.SHIPPED,
    MerchantOrder.Status.COMPLETED,
)

# 收货快照的字段顺序：line1/line2/city/county/postcode/country 拼成一行的顺序。
ADDRESS_KEYS = (
    "full_name",
    "phone",
    "line1",
    "line2",
    "city",
    "county",
    "postcode",
    "country_code",
)


# 列表行商品明细上限：与详情单页上限一致（20 行 × 20 单），避免列表响应被
# 多商品订单撑爆；超出部分只体现在 ``items_count`` / ``items_quantity_total`` 里。
LIST_ITEM_LIMIT = 20


# 列表行的商品明细预取：一次 prefetch 取完整页订单行（含 offer/sku/spu，
# 与详情分支同一跳表），禁止逐单查库。
_ORDER_ITEMS_PREFETCH = Prefetch(
    "items",
    queryset=OrderItem.objects.select_related("offer__sku__spu").order_by("pk"),
    to_attr="prefetched_items",
)


def _visible_orders(queryset):
    """剔除「父单已取消」的商家子单（2026-11-29）。

    买家端已无取消入口，历史 ``PENDING_PAYMENT`` 父单统一置为 ``CANCELED``；
    ``MerchantOrder`` 只有待处理/已发货/已完成三态、没有 CANCELED，所以
    只能按父单关系排除，否则商家侧还会看到这些取消单的「待发货」。
    列表、计数、详情、发货入口统一走这个过滤，保持口径一致。
    """

    return queryset.exclude(order__status=Order.Status.CANCELED)


def _item_title_lookup(items, locale):
    """订单行 → 本地化商品名映射（一次批量查询，不按行查）。"""

    return title_map_by_public_id(
        [getattr(item, "spu_public_id", "") for item in items], locale
    )


def _order_items(order: MerchantOrder) -> list:
    """订单行列表：优先用列表页的预取缓存，未预取时退回一次查询。

    返回**全部**行（明细截断在 :func:`_order_payload` 里做），这样
    ``items_quantity_total`` 才是整单口径而不是首 20 行口径。
    """

    cached = getattr(order, "prefetched_items", None)
    if cached is not None:
        return cached
    return list(order.items.select_related("offer__sku__spu").order_by("pk"))


def _shipping_snapshot(order: Order) -> dict:
    """收货快照 → 详情用的地址块（05 S2-03）。

    一键下单等历史/异常单可能整块为空：这里一律返回**固定键集合**，
    缺的填空串，前端不需要判空也不会 500。

    G-03（2026-12-02 拍板）：地址里**不再拼系统生成的两位国家码**。
    ``country_code`` 是系统字段（不是用户输入），这里置空串——前端按
    「``country_code``/``country`` 有值才拼」的写法（三端一致），空串即不展示；
    用户自己写进 ``line1``/``city`` 的国家名（如 ``London, United Kingdom``）
    原样保留。数据库里的快照、``MerchantOrder.recipient_region``
    （分单路由用）都不动。
    """

    raw = order.shipping_address if isinstance(order.shipping_address, dict) else {}
    snapshot = {key: str(raw.get(key) or "").strip() for key in ADDRESS_KEYS}
    # ``country_code`` 只用于分单/对账，不进展示文本（见上）。
    snapshot["country_code"] = ""
    lines = [
        snapshot["line1"],
        snapshot["line2"],
        snapshot["city"],
        snapshot["county"],
        snapshot["postcode"],
    ]
    return {
        "recipient_name": snapshot["full_name"],
        "recipient_phone": snapshot["phone"],
        "address": snapshot,
        # 单行完整地址（折行交给前端 CSS，不在这里截断）。
        "address_text": ", ".join(part for part in lines if part),
    }


def _order_payload(
    order: MerchantOrder,
    *,
    detail: bool = False,
    locale: str | None = None,
    title_map: dict | None = None,
    first_item=None,
    items=None,
) -> dict:
    def item_title(item) -> str:
        if item is None:
            return ""
        if title_map:
            return title_map.get(str(getattr(item, "spu_public_id", "") or "")) or item.title
        return item.title

    address = _shipping_snapshot(order.order)
    # 05 S2-02：封店后禁止发货，can_ship 一并反映（后端仍有强校验）。
    merchant_suspended = (
        getattr(order.merchant, "onboarding_status", "") == Merchant.OnboardingStatus.SUSPENDED
    )
    payload = {
        "id": str(order.public_id),
        "order_id": str(order.order.public_id),
        "currency": order.currency,
        "status": order.status,
        # 对外三态（待发货 / 已发货 / 已完成）：唯一口径在 ``orders.states``。
        # 2026-12-01 修复后商家端直接读这个字段，不再自己按 progress 算一套。
        "state": states.state_of(order),
        "progress": order.progress,
        "node_times": list(order.node_times or []),
        "node_labels": list(MerchantOrder.NODE_LABELS),
        "items_total": money_str(order.items_total),
        "cost_total": money_str(order.cost_total),
        "profit": money_str(order.items_total - order.cost_total),
        "payment_method": order.payment_method,
        "recipient_region": order.recipient_region,
        # 05 S2-03：收货人 = 联系人姓名（不是账号名/邮箱）；地址为完整地址。
        "recipient_name": address["recipient_name"],
        "recipient_phone": address["recipient_phone"],
        "recipient_address": address["address_text"],
        "shipping_address": address["address"],
        "tracking_reference": order.tracking_reference,
        "settled": order.settled,
        "settled_at": iso(order.settled_at),
        "shipped_at": iso(order.shipped_at),
        "created_at": iso(order.created_at),
        "can_ship": order.status == MerchantOrder.Status.PENDING and not merchant_suspended,
    }
    if detail:
        # 05 S2-04：逐行返回全部明细（含商品主图），N 个商品就 N 行。
        items = list(
            order.items.select_related("offer", "offer__sku", "offer__sku__spu").order_by("pk")[:50]
        )
        if title_map is None and locale:
            title_map = _item_title_lookup(items, locale)
        # 2026-12-04：订单行规格值按请求语言下发（一次 IN 查询覆盖整单明细）。
        spec_map = (
            specification_map_by_sku_id(
                {
                    item.offer.sku_id: item.offer.sku.specification
                    for item in items
                    if item.offer_id and item.offer.sku_id
                },
                locale,
            )
            if locale
            else {}
        )

        def item_specification(item) -> str:
            if item is None or not item.offer_id:
                return ""
            sku = getattr(item.offer, "sku", None)
            sku_id = getattr(item.offer, "sku_id", None)
            if sku_id in spec_map:
                return _sku_spec_label(spec_map[sku_id])
            return _sku_spec_label(getattr(sku, "specification", None))

        # 主图按 SPU 批量取（一次查询），不逐行查（列表/详情性能纪律）。
        images = _primary_images(
            [item.offer.sku.spu_id for item in items if item.offer_id and item.offer.sku_id],
            prefer_variant=True,
        )
        payload["items"] = [
            {
                "title": item_title(item),
                "spu_public_id": item.spu_public_id,
                "specification": item_specification(item),
                "image_url": images.get(item.offer.sku.spu_id, "") if item.offer_id else "",
                "quantity": item.quantity,
                "unit_price": money_str(item.unit_price),
                "unit_cost": money_str(item.unit_cost) if item.unit_cost is not None else None,
                "amount": money_str(item.unit_price * item.quantity),
                "cost_amount": money_str((item.unit_cost or 0) * item.quantity),
            }
            for item in items
        ]
        # 明细小计之和与订单商品金额可能因历史异常不一致：两个数都给出，前端高亮异常。
        payload["items_amount_total"] = money_str(
            sum((item.unit_price * item.quantity for item in items), Decimal("0"))
        )
        payload["title"] = item_title(items[0]) if items else ""
        # 阶段 2：支付/退款挂在父订单，物流挂当前商家子单。
        payload["payments"] = payment_payloads(
            order.order.payments.all().order_by("created_at", "pk"), iso_fn=iso
        )
        payload["refunds"] = refund_payloads(
            order.order.refunds.select_related("payment", "after_sale").order_by(
                "created_at", "pk"
            ),
            iso_fn=iso,
        )
        payload["shipments"] = shipment_payloads(
            order.shipments.all().order_by("created_at", "pk"), iso_fn=iso
        )
    else:
        # 2026-12-01：列表行也要带商品明细（前端要显示「共 N 件」并能展开多商品），
        # 但保持轻量：只给 title / quantity / spu_public_id，不给图片和单价。
        # 行数据来自 ``_ORDER_ITEMS_PREFETCH`` 的预取缓存，不在循环里查库。
        if items is None:
            items = _order_items(order)
        # 明细只下发前 20 行（响应体积可控），但 ``items_count`` / 数量合计
        # 一律按**全部**订单行统计，否则前端「共 N 件」会跟着截断变小。
        rows = items[:LIST_ITEM_LIMIT]
        payload["items"] = [
            {
                "title": item_title(row),
                "quantity": row.quantity,
                "spu_public_id": row.spu_public_id,
            }
            for row in rows
        ]
        payload["items_count"] = len(items)
        quantity_total = sum(row.quantity for row in items)
        payload["items_quantity_total"] = quantity_total
        # 商家端前端先读 ``total_quantity``、再回落 ``items_quantity_total``：
        # 两个别名都下发，任一命名都能读到同一口径（商品数量之和，不是行数）。
        payload["total_quantity"] = quantity_total
        first = first_item if first_item is not None else (rows[0] if rows else None)
        payload["title"] = item_title(first)
        payload["quantity"] = first.quantity if first else 0
    return payload


def _filtered_queryset(request):
    queryset = _visible_orders(
        MerchantOrder.objects.select_related("order", "merchant").filter(merchant=request.merchant)
    )
    status = (request.query_params.get("status") or "").strip().upper()
    if status and status != "ALL" and status in STATUS_TABS:
        # 2026-12-01：tab 过滤与三态展示同源（``orders.states.filter_state``），
        # 商家点过【发货】但还停在【待出库】的子单归【已发货】。
        queryset = states.filter_state(queryset, status)
    query = (request.query_params.get("q") or "").strip()
    if query:
        # 2026-11-27 全站编号改造：订单号是 JYO+YYYYMMDD+6 位随机字符串，
        # 直接按字符串（大小写不敏感）精确匹配，不再 uuid.UUID() 解析。
        # A-11（2026-12-02）：标题分支改走 search_utils 归一化（快照标题：
        # 原词 ∪ 紧凑词，``iphone18`` 也能命中「iPhone 18」），运单号 / 订单号
        # 作为附加文本分支保留；UUID 形态只走 ID 分支（左锚定前缀）。
        queryset = apply_text_or_id_filter(
            queryset,
            query,
            title_q_builder=lambda raw: build_snapshot_title_q(
                raw, field="items__title", normalise_alias=NORMALISED_ALIAS
            ),
            id_field="public_id",
            normalise_field="items__title",
            extra_text_q=lambda raw: (
                Q(tracking_reference__icontains=raw)
                | Q(public_id__iexact=raw)
                | Q(order__public_id__iexact=raw)
            ),
        ).distinct()
    start = (request.query_params.get("start") or "").strip()
    end = (request.query_params.get("end") or "").strip()
    if start:
        queryset = queryset.filter(created_at__date__gte=start[:10])
    if end:
        queryset = queryset.filter(created_at__date__lte=end[:10])
    return queryset.order_by("-created_at", "-pk")


def _resolve_order(request, public_id) -> MerchantOrder:
    order = (
        MerchantOrder.objects.select_related("order", "merchant")
        .filter(merchant=request.merchant, public_id=public_id)
        .first()
    )
    if order is None:
        raise StaffApiError(
            business_code="ORDER_NOT_FOUND", message="订单不存在或不属于当前店铺。", status_code=404
        )
    if order.order.status == Order.Status.CANCELED:
        # 父单已取消的子单对外不可见：旧链接直接 404，避免商家进详情继续发货。
        raise StaffApiError(
            business_code="MERCHANT_ORDER_NOT_FOUND",
            message="订单已取消，无需处理。",
            status_code=404,
        )
    return order


class MerchantOrdersView(MerchantAPIView):
    permission_any = ("merchant.orders.manage",)

    def get(self, request):
        rows, meta = paginate(
            _filtered_queryset(request).prefetch_related(_ORDER_ITEMS_PREFETCH), request
        )
        scoped = _visible_orders(MerchantOrder.objects.filter(merchant=request.merchant))
        # tab 计数与列表同源（``orders.states``），不再 ``filter(status=...)``：
        # 否则「已发货」tab 有单、角标却是 0（status=SHIPPED 但 progress=0 的历史缺陷）。
        counts = {key: states.filter_state(scoped, key).count() for key in STATUS_TABS}
        counts["ALL"] = scoped.count()
        # 商品名按请求语言本地化：整页所有订单行（每单最多 20 行，也就是实际
        # 下发的行）一次性查译文映射，避免在循环里逐单查 SpuTranslation。
        row_items = [(order, _order_items(order)) for order in rows]
        title_map = _item_title_lookup(
            [
                item
                for _, order_items in row_items
                for item in order_items[:LIST_ITEM_LIMIT]
            ],
            request_locale(request),
        )
        return Response(
            {
                "items": [
                    _order_payload(
                        order,
                        title_map=title_map,
                        items=items,
                        first_item=items[0] if items else None,
                    )
                    for order, items in row_items
                ],
                "counts": counts,
                **meta,
            }
        )


class MerchantOrderDetailView(MerchantAPIView):
    permission_any = ("merchant.orders.manage",)

    def get(self, request, public_id):
        order = _resolve_order(request, public_id)
        return Response(
            {"order": _order_payload(order, detail=True, locale=request_locale(request))}
        )


class MerchantOrderShipView(MerchantAPIView):
    permission_any = ("merchant.orders.manage",)

    def post(self, request, public_id):
        order = _resolve_order(request, public_id)
        reference = str((request.data or {}).get("reference") or "").strip()
        try:
            order = ship_merchant_order(order, actor=request.staff_account, reference=reference)
        except MerchantOpsError as exc:
            # 余额不足、重复发货等业务错误按域层码返回，前端可直接提示。
            raise StaffApiError(
                business_code=exc.code, message=exc.message, status_code=exc.status_code
            ) from exc
        record_audit(
            request=request,
            actor=request.staff_account,
            action="MERCHANT_ORDER_SHIPPED",
            target_type="merchant_order",
            target_id=str(order.public_id),
            reason="",
            before_state={},
            after_state={
                "status": order.status,
                "cost_total": str(order.cost_total),
                "tracking_reference": order.tracking_reference,
            },
            tenant_type="MERCHANT",
            tenant_id=str(request.merchant.public_id),
        )
        return Response(
            {"order": _order_payload(order, detail=True, locale=request_locale(request))}
        )


class MerchantOrdersExportView(MerchantAPIView):
    permission_any = ("merchant.orders.manage",)

    def get(self, request):
        orders = list(_filtered_queryset(request)[:5000])
        rows = [
            [
                str(order.public_id),
                str(order.order.public_id),
                order.status,
                money_str(order.items_total),
                money_str(order.cost_total),
                money_str(order.items_total - order.cost_total),
                order.payment_method,
                # G-01（2026-12-02 拍板，见 ``docs/datetime-format.md``）：导出同样
                # 只给 ISO 8601 / UTC 原始值，不再 ``strftime`` 成
                # 「YYYY-MM-DD HH:mm」（与管理端订单导出口径一致）。
                iso(order.created_at),
            ]
            for order in orders
        ]
        return csv_response(
            "merchant-orders.csv",
            ["订单号", "父订单号", "状态", "订单金额", "发货成本", "收益", "支付方式", "下单时间"],
            rows,
        )
