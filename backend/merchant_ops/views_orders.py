"""A05 订单管理：按商家履约子单维护物流节点与回款。

迭代05（A2-11 / A2-12 / A2-13 / A2-14 / A2-15 / A2-16 / X2-01）：
- 订单详情不再返回【物流凭证】``tracking_reference`` 与【回款时间】``settled_at``
  （历史数据保留，只是不再对外展示；对账/收益统计仍读库里的 ``settled_at``）；
- 下单时间 + 各物流节点时间改为**批量原子提交**（前端"暂存 + 统一提交"），
  时序硬约束：任一节点不得早于上一节点、**允许相等**、不做自动顺延，
  违背时返回指向具体节点的业务错误；
- 【更新订单进度】只允许【已发货】订单单步正向推进，到【已签收】为止，
  不得经由本接口把订单置为已完成；
- 子单号/父单号字段口径见 X2-01（对外展示 ``sub_order_no``，``order_id`` 仅内部关联）。
"""

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.response import Response

from accounts_staff.api_exceptions import StaffApiError
from accounts_staff.permissions import StaffRbacPermission
from audit.services import record_audit
from merchant_ops.api_utils import OpsAPIView, csv_response, iso, money_str, paginate
from merchant_ops.services import MerchantOpsError, advance_progress, complete_all_nodes
from orders import states
from orders.commerce_payloads import payment_payloads, refund_payloads, shipment_payloads
from orders.models import MerchantOrder, Order

STATUS_TABS = {"PENDING", "SHIPPED", "COMPLETED"}

# A2-14：物流节点链是「待出库(0) → 已出库 → 已揽收 → 运输中 → 到达网点 → 派送中 → 已签收(6)」，
# 下标 7 的「用户确认收货」属于完成链路（回款/售后），不经【更新订单进度】操作。
PROGRESS_LAST_NODE = 6
# A2-12/A2-16：节点区展示的节点数（含「用户确认收货」，共 8 个）。
NODE_COUNT = 8


def _exclude_canceled_parent(queryset):
    """剔除「父单已取消」的商家子单（2026-11-29）。

    买家端已无取消入口，历史 ``PENDING_PAYMENT`` 父单统一置为 ``CANCELED``；
    ``MerchantOrder`` 只有待处理/已发货/已完成三态、没有 CANCELED，只能按
    父单关系排除，否则平台/商家订单列表里会出现「取消单待发货」。
    """

    return queryset.exclude(order__status=Order.Status.CANCELED)


def _three_state(order: MerchantOrder) -> str:
    """对外三态（待发货 / 已发货 / 已完成）：唯一口径在 ``orders.states``。

    2026-12-01 修复：改为 **status 优先**（``SHIPPED`` 即已发货，哪怕 progress 还是
    0「待出库」）。历史实现只看 ``progress >= 1``，导致商家已点发货、列表仍显示
    【待发货】。买家端 / 商家端 / 管理端三处必须同源，禁止各自再算一套。
    """

    return states.state_of(order)


def _client_tz():
    """请求头 ``X-Client-Timezone`` 解析出的时区对象；缺失/非法返回 None。"""

    from zoneinfo import ZoneInfo

    from common.client_timezone import get_client_timezone

    tz_name = get_client_timezone()
    if not tz_name:
        return None
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return None


def _parse_datetime(raw, *, field="时间"):
    """解析前端日期时间选择器的值（2026-12-01 时区修复）。

    前端 ``datetime-local`` 回传的是**浏览器本地墙上时间**，不带 offset；后端
    之前按站点时区（``settings.TIME_ZONE``，Europe/London）补 tz，浏览器 +08:00
    时整体偏移 8 小时，正常的过去时间被判成「晚于当前系统时间」。

    规则（两边都兼容）：

    1. 带 offset / ``Z`` 的 ISO 直接采信，不做任何换算；
    2. naive 值按请求头 ``X-Client-Timezone``（浏览器时区）解释；
    3. 头缺失或非法时回退站点时区 ``settings.TIME_ZONE``。

    返回值一律是 aware datetime，后续所有比较都在 aware 上做。
    """

    if raw in (None, ""):
        return None
    value = parse_datetime(str(raw).replace(" ", "T"))
    if value is None:
        raise StaffApiError(
            business_code="DATETIME_INVALID",
            message=f"{field}格式不正确。",
            status_code=400,
        )
    if timezone.is_naive(value):
        client_tz = _client_tz()
        if client_tz is not None:
            value = value.replace(tzinfo=client_tz)
        else:
            value = timezone.make_aware(value)
    return value


def _node_error(code: str, message: str, *, field: str, node_index=None, node_label=None):
    """业务错误 + 可机读的冲突节点（``error.details`` 里带 field / node_index）。

    ``common/exceptions.py`` 会把 400 的 ``detail`` 原样塞进 ``error.details``，
    所以这里把 ``detail`` 换成 dict：前端既能直接展示 message，也能定位到具体节点。
    """

    error = StaffApiError(business_code=code, message=message, status_code=400)
    detail = {"detail": message, "field": field}
    if node_index is not None:
        detail["node_index"] = node_index
        # 前端用 ``node_code`` 高亮/滚动定位（与详情 ``nodes[].code`` 同源）。
        detail["node_code"] = _node_code(node_index)
    if node_label:
        detail["node_label"] = node_label
    error.detail = detail
    return error


def _fmt_time(value) -> str:
    """报错文案里的时间：「2026-11-30 20:00」。

    2026-12-01：与前端展示同口径，按请求头 ``X-Client-Timezone`` 转换（缺失时
    回退站点时区），否则报错里的时间会和页面上看到的时间差 8 小时。
    """

    if value is None:
        return ""
    client_tz = _client_tz()
    if client_tz is not None:
        return timezone.localtime(value, client_tz).strftime("%Y-%m-%d %H:%M")
    return timezone.localtime(value).strftime("%Y-%m-%d %H:%M")


def _node_values(order: MerchantOrder) -> list:
    """``node_times`` 归一化成固定 8 项的 datetime|None 列表。"""

    values = []
    for raw in list(order.node_times or [])[:NODE_COUNT]:
        values.append(_parse_datetime(raw) if raw else None)
    while len(values) < NODE_COUNT:
        values.append(None)
    return values


def _node_code(index: int) -> str:
    """节点机读标识（前端提交/定位用）：``node_0`` … ``node_7``。"""

    return f"node_{index}"


def _node_index_from_code(code: str) -> int | None:
    """``node_3`` / ``NODE_3`` / ``"3"`` → 3；认不出返回 None。"""

    text = str(code or "").strip().lower()
    if text.startswith("node_"):
        text = text[5:]
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _node_time_fields(order: MerchantOrder, *, nodes=None) -> dict:
    """节点时间编辑清单（A2-16）：返回每个节点的当前值与可编辑性。

    前端据此渲染禁用态，并把 ``value`` 作为「未保存标记」的比对基准；
    ``code`` 是前端回传时用的机读标识（``node_0``…``node_7``）。
    """

    nodes = _node_values(order) if nodes is None else nodes
    created_editable = order.status == MerchantOrder.Status.COMPLETED
    return {
        "created_at": {
            "value": iso(order.created_at),
            "editable": created_editable,
            "hint": "(仅已完成可改)",
            "disabled_reason": None if created_editable else "仅已完成订单可修改下单时间",
        },
        "nodes": [
            {
                "index": index,
                "code": _node_code(index),
                "label": label,
                "name": label,
                "value": iso(nodes[index]),
                # ``occurred_at`` 与 ``value`` 同值，兼容两种前端字段名。
                "occurred_at": iso(nodes[index]),
                "editable": nodes[index] is not None,
                "disabled_reason": None if nodes[index] is not None else "节点尚未发生，不能设置时间",
            }
            for index, label in enumerate(MerchantOrder.NODE_LABELS[:NODE_COUNT])
        ],
        # 时序约束口径（前端提示与后端校验同一套）
        "rule": {
            "allow_equal": True,
            "auto_shift": False,
            # 2026-12-01 文案原文（前端提示模板与后端错误同一句）。
            "message_template": "当前节点时间不能早于上一阶段节点的时间（{上一阶段节点名} {时间}）",
            # 发货时间是节点链的第一环：待出库不得早于发货时间。
            "chain_head": "发货时间" if order.shipped_at is not None else "下单时间",
        },
    }


def _progress_update(order: MerchantOrder) -> dict:
    """【更新订单进度】面板数据（A2-14）：只给当前节点与唯一的下一个节点。"""

    shipped = order.status == MerchantOrder.Status.SHIPPED
    current_index = order.progress if order.progress >= 0 else None
    if shipped and current_index is None:
        # 已发货即默认停在【待出库】（progress=0），历史脏数据兜底。
        current_index = 0
    next_index = None
    if shipped and current_index is not None and current_index < PROGRESS_LAST_NODE:
        next_index = current_index + 1
    finished = bool(shipped and current_index is not None and current_index >= PROGRESS_LAST_NODE)
    labels = MerchantOrder.NODE_LABELS
    return {
        "allowed": shipped,
        "blocked_reason": None if shipped else "仅已发货订单可更新进度",
        "current": (
            {"index": current_index, "label": labels[current_index]}
            if current_index is not None
            else None
        ),
        # A2-14：下拉只显示这一个节点；到【已签收】后为 null（按钮禁用）。
        "next": (
            {"index": next_index, "label": labels[next_index]} if next_index is not None else None
        ),
        "finished": finished,
        "finished_hint": "已到达最后一个节点" if finished else None,
    }


def _payload(order: MerchantOrder, *, detail=False) -> dict:
    items = (
        list(order.items.select_related("offer", "offer__sku")[:20]) if detail else []
    )
    payload = {
        # X2-01：对外展示一律用**子订单号**。``id`` / ``public_id`` / ``sub_order_no``
        # 三者同值（历史字段名保留，前端取哪个都不会拿到父单号）；
        # ``order_id`` / ``parent_order_no`` 是父订单号，仅作内部关联，不得展示。
        "id": str(order.public_id),
        "public_id": str(order.public_id),
        "sub_order_no": str(order.public_id),
        "order_id": str(order.order.public_id),
        "parent_order_no": str(order.order.public_id),
        "merchant": {
            "id": str(order.merchant.public_id),
            "name": order.merchant.display_name,
        },
        "currency": order.currency,
        "status": order.status,
        "progress": order.progress,
        # 对外三态标签（管理端/商家端列表与详情同源），见 ``_three_state``。
        "state": _three_state(order),
        "node_times": list(order.node_times or []),
        "node_labels": list(MerchantOrder.NODE_LABELS),
        "items_total": money_str(order.items_total),
        "cost_total": money_str(order.cost_total),
        "profit": money_str(order.items_total - order.cost_total),
        "payment_method": order.payment_method,
        "recipient_region": order.recipient_region,
        # A2-11：【物流凭证】整项移除（历史数据不删，只是不再对外返回）。
        # A2-13：【回款时间】展示字段移除；``settled`` 仍保留用于「盈利 / 回款后预估盈利」。
        # 对账与收益统计读库里的 ``MerchantOrder.settled_at``，不受展示移除影响。
        "settled": order.settled,
        "shipped_at": iso(order.shipped_at),
        "created_at": iso(order.created_at),
    }
    if detail:
        payload["node_time_fields"] = _node_time_fields(order)
        # 平铺一份节点清单（fe-admin-a 口径）：``code`` 机读、``name`` 展示、
        # ``occurred_at`` 当前值、``editable`` 是否可改。
        payload["nodes"] = [
            {
                "code": node["code"],
                "index": node["index"],
                "name": node["name"],
                "occurred_at": node["occurred_at"],
                "editable": node["editable"],
            }
            for node in payload["node_time_fields"]["nodes"]
        ]
        payload["progress_update"] = _progress_update(order)
        # 2026-12-01：商品行补「商品 ID + 规格 + 主图」（管理端要【复制商品ID】、
        # 要对得上商品卡）。主图按 SPU 一次批量取（``_primary_images`` 整页只多
        # 1–2 条 SQL），禁止逐行查库——与商家端详情完全同一套口径。
        from merchant_ops.views_catalog import _primary_images, _sku_spec_label

        images = _primary_images(
            [item.offer.sku.spu_id for item in items], prefer_variant=True
        )
        payload["items"] = [
            {
                "title": item.title,
                # 商品 ID：前端【复制商品ID】用；规格：同商品多规格时区分行。
                "spu_public_id": item.spu_public_id,
                "specification": _sku_spec_label(
                    getattr(getattr(item.offer, "sku", None), "specification", None)
                ),
                "image_url": images.get(
                    getattr(getattr(item.offer, "sku", None), "spu_id", None), ""
                ),
                "quantity": item.quantity,
                "unit_price": money_str(item.unit_price),
                "unit_cost": money_str(item.unit_cost) if item.unit_cost is not None else None,
                "amount": money_str(item.unit_price * item.quantity),
                "cost_amount": money_str((item.unit_cost or 0) * item.quantity),
            }
            for item in items
        ]
        payload["buyer"] = {
            "id": str(order.order.account.public_id),
            "name": order.order.account.email or order.order.account.phone_e164 or "买家",
        }
        # 2026-12-01：收货地址整串（管理端详情要展示「收货地址」）。
        # 复用商家端同一套 ``_shipping_snapshot``（固定键集合、缺值填空串、
        # 地址整串自带逗号拼接），管理端不另写一份；``recipient_region`` 保持不动。
        from merchant_ops.views_merchant_orders import _shipping_snapshot

        shipping = _shipping_snapshot(order.order)
        payload["shipping_address"] = shipping["address"]
        payload["recipient_address"] = shipping["address_text"]
        payload["recipient_name"] = shipping["recipient_name"]
        payload["recipient_phone"] = shipping["recipient_phone"]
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
    return payload


def _filtered_orders(request):
    queryset = _exclude_canceled_parent(
        MerchantOrder.objects.select_related("order__account", "merchant")
    )
    status = (request.query_params.get("status") or "").strip().upper()
    if status and status != "ALL" and status in STATUS_TABS:
        # 2026-12-01 三态口径统一到 ``orders.states``（status 优先）：商家点过
        # 【发货】的子单（status=SHIPPED、progress=0 待出库）归【已发货】，
        # 不能再按 progress>=1 判成【待发货】。列表与 tab 计数同源。
        queryset = states.filter_state(queryset, status)
    query = (request.query_params.get("q") or "").strip()
    if query:
        condition = (
            Q(merchant__display_name__icontains=query)
            | Q(items__title__icontains=query)
            | Q(tracking_reference__icontains=query)
        )
        # 2026-11-27 全站编号改造：订单号是 JYO+YYYYMMDD+6 位随机字符串，
        # 直接按字符串（大小写不敏感）精确匹配，不再 uuid.UUID() 解析。
        # X2-01：**父订单号与子订单号都要能搜到**，命中后仍按子单逐行返回。
        condition |= Q(public_id__iexact=query)
        condition |= Q(order__public_id__iexact=query)
        # 只记得部分号时（复制粘贴截断）也能命中父/子单号。
        condition |= Q(public_id__icontains=query) | Q(order__public_id__icontains=query)
        # 2026-11-28 可搜索下拉框：商家编号 JYM 整号/部分号也能搜。
        condition |= Q(merchant__public_id__icontains=query)
        queryset = queryset.filter(condition).distinct()
    start = (request.query_params.get("start") or "").strip()
    end = (request.query_params.get("end") or "").strip()
    if start:
        queryset = queryset.filter(created_at__date__gte=start[:10])
    if end:
        queryset = queryset.filter(created_at__date__lte=end[:10])
    return queryset.order_by("-created_at", "-pk")


def _node_entry_index(entry) -> int:
    """条目里的节点下标：``index`` 优先，其次 ``code``（``node_3``），认不出 → 400。"""

    raw_index = entry.get("index")
    if raw_index not in (None, ""):
        try:
            return int(raw_index)
        except (TypeError, ValueError):
            index = _node_index_from_code(raw_index)
            if index is None:
                raise StaffApiError(
                    business_code="NODE_INDEX_INVALID",
                    message=f"节点序号必须在 0 到 {NODE_COUNT - 1} 之间。",
                    status_code=400,
                ) from None
            return index
    index = _node_index_from_code(entry.get("code"))
    if index is None:
        raise StaffApiError(
            business_code="NODE_INDEX_INVALID",
            message=f"节点序号必须在 0 到 {NODE_COUNT - 1} 之间（code 形如 node_0）。",
            status_code=400,
        )
    return index


def _parse_node_changes(payload, nodes) -> dict:
    """把三种请求体里的节点变更解析成 ``{下标: datetime}``（只做解析，不改库）。

    支持的写法（前两种是本期新契约，第三种是旧页面）::

        {"nodes":      [{"index": 2, "occurred_at": "..."}]}
        {"node_times": [{"code": "node_2", "occurred_at": "..."}]}
        {"node_times": [null, null, "2026-11-30T20:00", null, ...]}   # 8 项按下标
    """

    labels = MerchantOrder.NODE_LABELS
    changes: dict = {}

    def apply_object(entry) -> None:
        index = _node_entry_index(entry)
        if index < 0 or index >= NODE_COUNT:
            raise StaffApiError(
                business_code="NODE_INDEX_INVALID",
                message=f"节点序号必须在 0 到 {NODE_COUNT - 1} 之间。",
                status_code=400,
            )
        value = _parse_datetime(
            entry.get("occurred_at", entry.get("value")), field=f"{labels[index]}时间"
        )
        if value is None:
            raise StaffApiError(
                business_code="NODE_TIME_REQUIRED",
                message=f"{labels[index]}时间不能为空。",
                status_code=400,
            )
        changes[index] = value

    raw_nodes = payload.get("nodes")
    if raw_nodes is not None:
        if not isinstance(raw_nodes, list):
            raise StaffApiError(
                business_code="NODE_TIMES_INVALID",
                message="节点时间必须用数组（nodes）提交。",
                status_code=400,
            )
        for entry in raw_nodes:
            if not isinstance(entry, dict):
                raise StaffApiError(
                    business_code="NODE_TIMES_INVALID",
                    message="节点时间格式不正确。",
                    status_code=400,
                )
            apply_object(entry)

    legacy = payload.get("node_times")
    if legacy is not None:
        if not isinstance(legacy, list):
            raise StaffApiError(
                business_code="NODE_TIMES_INVALID",
                message=f"节点时间必须是最多 {NODE_COUNT} 项的数组。",
                status_code=400,
            )
        if legacy and isinstance(legacy[0], dict):
            # 对象数组写法（元素带 code/index），不按位置解释。
            for entry in legacy:
                if not isinstance(entry, dict):
                    raise StaffApiError(
                        business_code="NODE_TIMES_INVALID",
                        message="节点时间格式不正确。",
                        status_code=400,
                    )
                apply_object(entry)
        else:
            if len(legacy) > NODE_COUNT:
                raise StaffApiError(
                    business_code="NODE_TIMES_INVALID",
                    message=f"节点时间必须是最多 {NODE_COUNT} 项的数组。",
                    status_code=400,
                )
            for index, raw in enumerate(legacy):
                value = _parse_datetime(raw, field=f"第 {index + 1} 个节点时间")
                if value is None:
                    # 已存在的节点不能清空（只允许改时间，不允许抹掉节点）。
                    if nodes[index] is not None and index not in changes:
                        raise StaffApiError(
                            business_code="NODE_TIME_REQUIRED",
                            message=f"第 {index + 1} 个节点时间已存在，不能清空。",
                            status_code=400,
                        )
                    continue
                changes.setdefault(index, value)
    return changes


def _submit_time_changes(request, order: MerchantOrder, payload: dict) -> list:
    """A2-12/A2-15/A2-16 批量提交：先整体校验，再在一个事务里落库 + 逐条写审计。

    2026-12-01（P0 修复）三处口径变化：

    1. 时间解析按 ``X-Client-Timezone``（浏览器时区）解释 naive 输入，见
       :func:`_parse_datetime`；
    2. 「发货时间」进入节点链第一环 → 「待出库」不得早于发货时间；
    3. **校验顺序**：先比「与上一阶段节点」的先后，再比「晚于当前系统时间」，
       否则把节点往早里改会收到一句「不能晚于当前系统时间」，指错方向。
    """

    nodes = _node_values(order)
    labels = MerchantOrder.NODE_LABELS
    created_at = order.created_at
    created_changed = False
    now = timezone.now()
    changes: list = []

    if "created_at" in payload:
        # 只有【已完成】订单可改下单时间（A2-16）；前端置灰不能算数。
        if order.status != MerchantOrder.Status.COMPLETED:
            raise StaffApiError(
                business_code="ORDER_NOT_COMPLETED",
                message="只有已完成的订单才能修改下单时间。",
                status_code=400,
            )
        new_created_at = _parse_datetime(payload.get("created_at"), field="下单时间")
        if new_created_at is None:
            raise StaffApiError(
                business_code="DATETIME_REQUIRED", message="下单时间不能为空。", status_code=400
            )
        if new_created_at != order.created_at:
            changes.append(
                {
                    "field": "created_at",
                    "label": "下单时间",
                    "index": None,
                    "before": order.created_at,
                    "after": new_created_at,
                }
            )
            created_changed = True
        created_at = new_created_at

    node_changes = _parse_node_changes(payload, nodes)

    new_nodes = list(nodes)
    for index, value in node_changes.items():
        new_nodes[index] = value

    # ---- 1) 时序硬约束（先比先后，再比未来）----
    #
    # 节点链第一环：**发货时间**（已发货的子单）。历史上链首只有「下单时间」，
    # 「待出库」早于「发货时间」也能存进去，正是本期缺陷的入口。
    # 未发货（``shipped_at`` 为空）或数据异常（发货时间早于下单时间）时退回「下单时间」。
    previous_time, previous_label, previous_index = created_at, "下单时间", None
    if order.shipped_at is not None and order.shipped_at >= created_at:
        previous_time, previous_label = order.shipped_at, "发货时间"

    for index in range(NODE_COUNT):
        value = new_nodes[index]
        if value is None:
            continue
        if value < previous_time:
            # 冲突责任方：本节点被改、上一阶段节点被改、或「下单时间」被改晚。
            blamed = (
                index in node_changes
                or previous_index in node_changes
                or (previous_label == "下单时间" and created_changed)
            )
            if not blamed:
                # 历史脏数据（链首「发货时间」与待出库、或旧单两节点本身就倒挂）：
                # 本次没有触碰冲突的任何一侧 → 放行，不阻断其它节点提交
                # （否则旧单永远改不动）。新写入的数据一律受这里的硬约束。
                previous_time, previous_label, previous_index = value, labels[index], index
                continue
            if previous_label == "下单时间" and created_changed:
                # 冲突来自"下单时间被改晚"：指向被它压住的那个节点。
                raise _node_error(
                    "CREATED_AFTER_NODE",
                    f"下单时间不能晚于下一节点（{labels[index]} {_fmt_time(previous_time)}）",
                    field="created_at",
                    node_index=index,
                    node_label=labels[index],
                )
            # 文案原文（2026-12-01 拍板）：当前节点时间不能早于上一阶段节点的时间。
            raise _node_error(
                "NODE_OUT_OF_ORDER",
                f"当前节点时间不能早于上一阶段节点的时间"
                f"（{previous_label} {_fmt_time(previous_time)}）",
                field=f"node_times[{index}]",
                node_index=index,
                node_label=labels[index],
            )
        previous_time, previous_label, previous_index = value, labels[index], index

    # ---- 2) 只有「不早于上一阶段」的节点才需要判未来时间 ----
    # 顺序很重要：先报「早于上一阶段」，再报「晚于当前系统时间」，否则用户把节点
    # 往早里改会收到一句「不能晚于当前系统时间」，完全指错方向。
    for index, value in node_changes.items():
        if value > now:
            raise _node_error(
                "NODE_IN_FUTURE",
                "节点时间不能晚于当前系统时间。",
                field=f"node_times[{index}]",
                node_index=index,
                node_label=labels[index],
            )
        if value != nodes[index]:
            changes.append(
                {
                    "field": f"node_times[{index}]",
                    "label": labels[index],
                    "index": index,
                    "before": nodes[index],
                    "after": value,
                }
            )

    if not changes:
        return []

    with transaction.atomic():
        locked = MerchantOrder.objects.select_for_update().get(pk=order.pk)
        touched_created_at = any(change["field"] == "created_at" for change in changes)
        if touched_created_at:
            # created_at 是 auto_now_add，只能走 queryset.update 绕开。
            MerchantOrder.objects.filter(pk=locked.pk).update(created_at=created_at)
            locked.created_at = created_at
        if node_changes:
            locked.node_times = [
                value.isoformat() if value is not None else None for value in new_nodes
            ]
            locked.save(update_fields=["node_times", "updated_at"])
        # 一条变更一条审计：谁、何时、原值 → 新值。
        for change in changes:
            record_audit(
                request=request,
                actor=request.staff_account,
                action="MERCHANT_ORDER_TIME_UPDATED",
                target_type="merchant_order",
                target_id=str(locked.public_id),
                reason="",
                before_state={
                    "field": change["field"],
                    "label": change["label"],
                    "value": iso(change["before"]),
                },
                after_state={
                    "field": change["field"],
                    "label": change["label"],
                    "value": iso(change["after"]),
                },
                tenant_type="merchant",
                tenant_id=str(locked.merchant_id),
            )

    return [
        {
            "field": change["field"],
            "label": change["label"],
            "before": iso(change["before"]),
            "after": iso(change["after"]),
        }
        for change in changes
    ]


def _advance_one_step(request, order: MerchantOrder, payload: dict) -> MerchantOrder:
    """A2-14【更新订单进度】：只允许已发货订单、只推进到下一个节点、不置为已完成。

    - 去掉物流凭证入参（``reference`` 一律忽略，不再写 ``tracking_reference``）；
    - 待发货 / 已完成 / 已取消 → 「仅已发货订单可更新进度」；
    - 跳节点、回退 → 一律拒绝（回退与"同一目标重复提交"要分开，后者给刷新提示）；
    - 推进到【已签收】为止，之后 ``next`` 为 null，不通过本接口置为已完成；
    - 并发/重复提交只生效一次：后到者得 409「订单进度已变更，请刷新后重试」。
    """

    raw_index = payload.get("node_index")
    if raw_index in (None, ""):
        # 兼容前端只传 ``node_code``（``node_1``）的写法。
        raw_index = payload.get("node_code")
    if isinstance(raw_index, str):
        parsed = _node_index_from_code(raw_index)
        if parsed is not None:
            raw_index = parsed
    try:
        node_index = int(raw_index)
    except (TypeError, ValueError):
        raise StaffApiError(
            business_code="NODE_INVALID", message="请选择要推进的节点。", status_code=400
        ) from None

    labels = MerchantOrder.NODE_LABELS
    with transaction.atomic():
        locked = MerchantOrder.objects.select_for_update().get(pk=order.pk)
        if locked.status != MerchantOrder.Status.SHIPPED:
            raise StaffApiError(
                business_code="ORDER_NOT_SHIPPED",
                message="仅已发货订单可更新进度",
                status_code=400,
            )
        current = max(locked.progress, 0)
        expected = payload.get("current_progress")
        if expected not in (None, ""):
            try:
                expected_index = int(expected)
            except (TypeError, ValueError):
                expected_index = None
            if expected_index is not None and expected_index != current:
                raise StaffApiError(
                    business_code="ORDER_PROGRESS_CHANGED",
                    message="订单进度已变更，请刷新后重试",
                    status_code=409,
                )
        if current >= PROGRESS_LAST_NODE:
            raise StaffApiError(
                business_code="ORDER_PROGRESS_FINISHED",
                message="已到达最后一个节点",
                status_code=400,
            )
        if node_index == current:
            # 同一目标被再次提交：并发/重复点击，只生效一次。
            raise StaffApiError(
                business_code="ORDER_PROGRESS_CHANGED",
                message="订单进度已变更，请刷新后重试",
                status_code=409,
            )
        if node_index < current:
            raise _node_error(
                "NODE_NOT_FORWARD",
                f"不能回退到已过去的节点（当前 {labels[current]}）。",
                field="node_index",
                node_index=current,
                node_label=labels[current],
            )
        if node_index > current + 1 or node_index > PROGRESS_LAST_NODE:
            raise _node_error(
                "NODE_SKIP",
                f"只能推进到下一个节点（{labels[current + 1]}），不能跳节点。",
                field="node_index",
                node_index=current + 1,
                node_label=labels[current + 1],
            )
        # 推进即写节点时间，必须守 A2-12 的时序（不得早于上一节点，允许相等）。
        previous = _node_values(locked)[current]
        now = timezone.now()
        if previous is not None and previous > now:
            raise _node_error(
                "NODE_OUT_OF_ORDER",
                f"当前节点时间不能早于上一阶段节点的时间（{labels[current]} {_fmt_time(previous)}）",
                field=f"node_times[{node_index}]",
                node_index=node_index,
                node_label=labels[node_index],
            )
        try:
            return advance_progress(locked, node_index=node_index, actor=request.staff_account)
        except MerchantOpsError as exc:
            if exc.code == "NODE_NOT_FORWARD":
                raise StaffApiError(
                    business_code="ORDER_PROGRESS_CHANGED",
                    message="订单进度已变更，请刷新后重试",
                    status_code=409,
                ) from exc
            raise


class AdminMerchantOrdersView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def get(self, request):
        rows, meta = paginate(_filtered_orders(request), request)
        return Response({"items": [_payload(order) for order in rows], **meta})


class AdminMerchantOrderDetailView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def _get(self, public_id):
        order = (
            MerchantOrder.objects.select_related("order__account", "merchant")
            .filter(public_id=public_id)
            .first()
        )
        if order is None:
            raise StaffApiError(
                business_code="ORDER_NOT_FOUND", message="订单不存在。", status_code=404
            )
        if order.order.status == Order.Status.CANCELED:
            # 父单已取消的子单不对外开放（列表已排除），旧链接与深链一律 404。
            raise StaffApiError(
                business_code="MERCHANT_ORDER_NOT_FOUND",
                message="订单已取消，无需处理。",
                status_code=404,
            )
        return order

    def get(self, request, public_id):
        return Response({"order": _payload(self._get(public_id), detail=True)})

    def patch(self, request, public_id):
        """批量提交节点时间（A2-12 / A2-15 / A2-16）：一次提交、原子落库。

        请求体（两种写法等价，前端用 ``nodes``；``node_times`` 为兼容旧调用保留）::

            {"created_at": "2026-11-01T10:00",
             "nodes": [{"index": 2, "occurred_at": "2026-11-30T20:00"}]}
            {"created_at": "2026-11-01T10:00",
             "node_times": [null, null, "2026-11-30T20:00", ...]}

        - 一条不合法 → 整批不落库（先在内存里校验完再开事务）；
        - 时序硬约束：任一节点不得早于上一节点，**允许相等**，不做自动顺延；
        - 下单时间只有【已完成】订单可改；
        - 每条实际变更写一条审计（谁 / 何时 / 原值 → 新值），无变更不写审计。
        """

        order = self._get(public_id)
        payload = request.data or {}
        updated = _submit_time_changes(request, order, payload)
        order.refresh_from_db()
        return Response({"order": _payload(order, detail=True), "updated": updated})


class AdminMerchantOrderActionsView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def post(self, request, public_id):
        order = MerchantOrder.objects.filter(public_id=public_id).first()
        if order is None:
            raise StaffApiError(
                business_code="ORDER_NOT_FOUND", message="订单不存在。", status_code=404
            )
        payload = request.data or {}
        action = (payload.get("action") or "").strip().lower()
        before = {
            "status": order.status,
            "progress": order.progress,
            "settled": order.settled,
        }

        # ``advance`` 是正式名（现有前端在用）；``advance_progress`` 为别名，
        # 两种写法等价，方便新前端命名（A2-14）。
        if action in {"advance", "advance_progress"}:
            order = _advance_one_step(request, order, payload)
            audit_action = "MERCHANT_ORDER_NODE_ADVANCED"
        elif action == "complete_all":
            order = complete_all_nodes(order, actor=request.staff_account)
            audit_action = "MERCHANT_ORDER_COMPLETED"
        else:
            raise StaffApiError(
                business_code="ACTION_UNSUPPORTED", message="不支持的操作。", status_code=400
            )

        record_audit(
            request=request,
            actor=request.staff_account,
            action=audit_action,
            target_type="merchant_order",
            target_id=str(order.public_id),
            reason="",
            before_state=before,
            after_state={
                "status": order.status,
                "progress": order.progress,
                "settled": order.settled,
            },
            tenant_type="merchant",
            tenant_id=str(order.merchant_id),
        )
        order.refresh_from_db()
        payload_order = _payload(order, detail=True)
        update = payload_order["progress_update"]
        return Response(
            {
                "order": payload_order,
                # A2-14：顶层再给一份进度与下一节点，前端不必走嵌套
                # （``next`` 为 null 表示已到最后一个节点，按钮禁用）。
                "progress": order.progress,
                "next": update["next"],
                "progress_update": update,
            }
        )


class AdminMerchantOrdersExportView(OpsAPIView):
    permission_classes = [StaffRbacPermission]
    required_permissions = ["orders.manage"]
    view_permissions = ["orders.view"]

    def get(self, request):
        orders = list(_filtered_orders(request)[:2000])
        rows = []
        for order in orders:
            payload = _payload(order)
            rows.append(
                [
                    payload["sub_order_no"],
                    # 父订单号仅内部关联（X2-01）：导出保留供财务对账，不用于对外展示。
                    payload["parent_order_no"],
                    payload["merchant"]["name"],
                    payload["status"],
                    payload["progress"],
                    payload["items_total"],
                    payload["cost_total"],
                    payload["profit"],
                    payload["created_at"],
                    # A2-13：详情页不再展示回款时间，导出仍直接读库（不改数据来源）。
                    iso(order.settled_at),
                ]
            )
        return csv_response(
            "merchant-orders.csv",
            [
                "子单号",
                "父订单号",
                "商家",
                "状态",
                "进度节点",
                "成交金额",
                "发货成本",
                "盈利",
                "下单时间",
                "回款时间",
            ],
            rows,
        )
