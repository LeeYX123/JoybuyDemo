"""商家子单 / 买家父单的**对外三态**：全站唯一判定口径（2026-12-01 缺陷修复）。

历史缺陷（P0）：三态只看 ``progress``（``progress >= 1`` 才算已发货），但商家点
【发货】后 ``status=SHIPPED``、``progress`` 仍是 0（停在【待出库】），于是管理端与
商家端列表继续显示【待发货】，和买家的实际认知相反。

新口径 —— **status 优先**：

- ``COMPLETED`` 或 ``progress >= 7`` → ``COMPLETED`` 已完成；
- ``SHIPPED``（含 progress 0–6，即刚点发货停在【待出库】）→ ``SHIPPED`` 已发货；
- 其余（``PENDING`` / 未发货）→ ``TO_SHIP`` 待发货。

买家端（``orders.order_views``）、商家端（``merchant_ops.views_merchant_orders``）、
管理端（``merchant_ops.views_orders``）**只准调用本模块**，不要再各自算一套：
列表筛选、tab 计数、行内展示必须同源，否则三端会互相打架。
"""

TO_SHIP = "TO_SHIP"
SHIPPED = "SHIPPED"
COMPLETED = "COMPLETED"

LABELS = {TO_SHIP: "待发货", SHIPPED: "已发货", COMPLETED: "已完成"}

# 8 节点里下标 7 是「用户确认收货」，它同时也是完成阈值（0–6 是物流链路）。
PROGRESS_COMPLETED = 7


def state_of(merchant_order) -> str:
    """单个商家子单的对外三态（status 优先，见模块 docstring）。"""

    status = str(getattr(merchant_order, "status", "") or "")
    progress = getattr(merchant_order, "progress", -1)
    progress = -1 if progress is None else int(progress)
    if status == "COMPLETED" or progress >= PROGRESS_COMPLETED:
        return COMPLETED
    if status == "SHIPPED":
        return SHIPPED
    return TO_SHIP


def order_state(order) -> str:
    """买家父单的三态（多商家子单聚合）。

    取消单 / 未付款单不参与三态，原样返回 ``CANCELED`` / ``PENDING_PAYMENT``
    （买家订单页只在【全部】tab 里展示它们）。其余：所有子单都完成才算
    ``COMPLETED``；任一子单已发货即 ``SHIPPED``；否则 ``TO_SHIP``。
    """

    status = str(getattr(order, "status", "") or "")
    if status == "CANCELED":
        return "CANCELED"
    if status == "PENDING_PAYMENT":
        return "PENDING_PAYMENT"
    suborders = list(order.merchant_orders.all())
    if suborders:
        states = [state_of(suborder) for suborder in suborders]
        if all(state == COMPLETED for state in states):
            return COMPLETED
        if any(state == SHIPPED for state in states):
            return SHIPPED
    return TO_SHIP


def filter_state(queryset, state: str):
    """按对外三态过滤 ``MerchantOrder`` 查询集（与 :func:`state_of` 严格等价）。

    列表筛选与 tab 计数都走这里，避免「列表里有、计数里没有」这种口径漂移。
    """

    from django.db.models import Q

    from orders.models import MerchantOrder

    status = MerchantOrder.Status
    if state == COMPLETED:
        return queryset.filter(
            Q(status=status.COMPLETED) | Q(progress__gte=PROGRESS_COMPLETED)
        )
    if state == SHIPPED:
        return queryset.filter(status=status.SHIPPED, progress__lt=PROGRESS_COMPLETED)
    return queryset.filter(status=status.PENDING, progress__lt=PROGRESS_COMPLETED)
