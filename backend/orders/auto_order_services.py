"""一键下单任务的创建校验与到点执行（迭代02 + 迭代04 M01/M02）。

- 触发时间按**电脑（服务器）时间**判定，不做时区换算；
- 下单前检查：白名单身份、收件人快照、每条明细的规格（offer）是否仍有效；
- 下单复用 ``place_order``（2026-11-28 用户拍板「不扣除余额」——余额不校验、
  不扣款，与直购/购物车链路同口径）；2026-11-29 起支付方式可选（默认
  ``BALANCE``），取值限定在 ``Order.PAYMENT_METHODS`` 内；
- 迭代04 M01：收件人在任务创建时手填快照，执行时组装成自由字典
  ``address_snapshot`` 传给 ``place_order``，**不写 Address 表**；
- 迭代04 M02：一个任务可含多条 ``AutoOrderTaskItem``（同商家、可多规格、
  每行独立数量），执行时生成**一个订单、多条明细**；
- 任一检查失败 → 任务置 FAILED 并记录原因（管理端可见"提醒"），不再自动重试。
"""

import re
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from orders.models import AutoOrderTask, AutoOrderTaskItem, Order
from orders.order_services import OrderError, place_order

DEFAULT_PAYMENT_METHOD = "BALANCE"

RECIPIENT_NAME_MAX = 60
RECIPIENT_ADDRESS_MAX = 255
# 收件人姓名/地址允许的字符：中英文、数字、空格与 -,./#()（迭代04 M01 规则 3）。
RECIPIENT_VALUE_PATTERN = re.compile(r"^[A-Za-z0-9\u3400-\u4dbf\u4e00-\u9fff\s\-.,/#()]+$")

DEFAULT_ADDRESS_COUNTRY = "GB"


def normalize_payment_method(value) -> str:
    """空值回落默认余额支付；返回值仍需调用方按 PAYMENT_METHODS 校验。"""

    method = str(value or "").strip().upper()
    return method or DEFAULT_PAYMENT_METHOD


class AutoOrderError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


def _max_qty_per_item() -> int:
    from cart.models import MAX_QTY_PER_ITEM

    return MAX_QTY_PER_ITEM


def _coerce_quantity(value):
    """数量转 int；bool / 非整数 / 非数字返回 None。"""

    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number


def _offer_title(offer) -> str:
    translation = offer.sku.spu.translations.order_by("pk").first()
    if translation and translation.title:
        return translation.title
    return f"SPU {str(offer.sku.spu.public_id)[:8]}"


def _offer_label(offer, index: int) -> str:
    """不可售提示里的明细标识：第 N 项「标题（规格）」。"""

    if offer is None:
        return f"第 {index} 项"
    spec = offer.sku.specification or {}
    spec_text = " / ".join(f"{key}:{value}" for key, value in spec.items())
    title = _offer_title(offer)
    label = f"第 {index} 项「{title}"
    if spec_text:
        label += f"（{spec_text}）"
    return label + "」"


def validate_recipient_snapshot(name, address) -> tuple[str, str]:
    """收件人快照校验（迭代04 M01）：去首尾空格后必填，长度与字符白名单。"""

    name = str(name or "").strip()
    address = str(address or "").strip()
    if not name:
        raise AutoOrderError("RECIPIENT_NAME_REQUIRED", "请填写收件人姓名。")
    if len(name) > RECIPIENT_NAME_MAX:
        raise AutoOrderError(
            "RECIPIENT_NAME_INVALID", f"收件人姓名不能超过 {RECIPIENT_NAME_MAX} 个字符。"
        )
    if not RECIPIENT_VALUE_PATTERN.match(name):
        raise AutoOrderError(
            "RECIPIENT_NAME_INVALID", "收件人姓名只能包含中英文、数字、空格与 -,./#()。"
        )
    if not address:
        raise AutoOrderError("RECIPIENT_ADDRESS_REQUIRED", "请填写收件人地址。")
    if len(address) > RECIPIENT_ADDRESS_MAX:
        raise AutoOrderError(
            "RECIPIENT_ADDRESS_INVALID", f"收件人地址不能超过 {RECIPIENT_ADDRESS_MAX} 个字符。"
        )
    if not RECIPIENT_VALUE_PATTERN.match(address):
        raise AutoOrderError(
            "RECIPIENT_ADDRESS_INVALID", "收件人地址只能包含中英文、数字、空格与 -,./#()。"
        )
    return name, address


def validate_task_offer(offer, quantity=None) -> str:
    """规格（offer）有效性校验：创建与触发时都要做（doc02 拍板 4）。

    ``quantity`` 传入时同时校验库存是否够本行数量（迭代04 M02 规则 5）。
    """

    from offers.models import Offer

    if offer is None or offer.status != Offer.Status.ACTIVE:
        return "所选规格已失效（商品或规格已下架）"
    if offer.local_inventory < 1:
        return "所选规格已无库存"
    if offer.source_availability == Offer.SourceAvailability.UNAVAILABLE:
        return "所选规格已不可售"
    if quantity is not None and offer.local_inventory < quantity:
        return f"库存不足（剩余 {offer.local_inventory}，需要 {quantity}）"
    return ""


def _merge_item_entries(entries) -> list[dict]:
    """校验并合并明细：数量 1–99，同一 offer 重复出现时数量累加。"""

    max_qty = _max_qty_per_item()
    merged: dict[int, dict] = {}
    order: list[int] = []
    for index, (offer, raw_quantity) in enumerate(entries, start=1):
        if offer is None:
            raise AutoOrderError(
                "ITEM_INVALID", f"第 {index} 个明细缺少商品规格，请重新选择。"
            )
        quantity = _coerce_quantity(raw_quantity)
        if quantity is None or quantity < 1:
            raise AutoOrderError(
                "QUANTITY_INVALID", f"第 {index} 个明细的数量必须是 ≥ 1 的正整数。"
            )
        if quantity > max_qty:
            raise AutoOrderError(
                "QUANTITY_INVALID",
                f"第 {index} 个明细的数量不能超过单件上限 {max_qty} 件。",
            )
        if offer.pk not in merged:
            merged[offer.pk] = {"offer": offer, "quantity": quantity}
            order.append(offer.pk)
        else:
            merged[offer.pk]["quantity"] += quantity
            if merged[offer.pk]["quantity"] > max_qty:
                raise AutoOrderError(
                    "QUANTITY_INVALID",
                    f"同一规格数量累加后不能超过单件上限 {max_qty} 件。",
                )
    if not order:
        raise AutoOrderError("ITEM_REQUIRED", "请至少添加一个商品明细。")
    return [merged[pk] for pk in order]


def create_auto_order_task(
    *,
    account,
    merchant,
    trigger_at,
    items=None,
    offer=None,
    quantity=1,
    recipient_name: str = "",
    recipient_address: str = "",
    created_by=None,
    payment_method: str = DEFAULT_PAYMENT_METHOD,
) -> AutoOrderTask:
    """创建任务：白名单/明细/收件人/触发时间/支付方式校验（余额只提醒不阻断）。

    ``items`` 为 ``[{"offer": Offer, "quantity": int}, ...]``（迭代04 M02）；
    旧调用方仍可只传 ``offer`` + ``quantity``，按单条明细处理。
    """

    if account is None or not account.purchase_whitelisted:
        raise AutoOrderError("ACCOUNT_NOT_WHITELISTED", "只能选择白名单用户的账号。")
    # 管理端编辑的支付权限关闭后不能建自动下单任务（与 place_order 同一条闸门）。
    if not account.payment_enabled:
        raise AutoOrderError("PAYMENT_DISABLED", "该买家已关闭支付权限，不能创建自动下单任务。")
    # 2026-11-29：支付方式可选（默认余额），非法值直接拒绝（中文提示）。
    payment_method = normalize_payment_method(payment_method)
    if payment_method not in Order.PAYMENT_METHODS:
        raise AutoOrderError("PAYMENT_METHOD_INVALID", "不支持的支付方式。")
    now = timezone.now()
    if trigger_at is None:
        raise AutoOrderError("TRIGGER_TIME_REQUIRED", "请设置任务触发时间。")
    if trigger_at < now - timedelta(minutes=1):
        raise AutoOrderError("TRIGGER_TIME_INVALID", "触发时间不能早于当前时间。")
    if merchant is None:
        raise AutoOrderError("MERCHANT_MISMATCH", "请选择商家。")

    entries = []
    if items:
        for entry in items:
            entries.append((entry.get("offer"), entry.get("quantity")))
    elif offer is not None:
        entries.append((offer, quantity))
    merged = _merge_item_entries(entries)

    # 全部明细必须同一商家（一键下单任务按商家创建）。
    for row in merged:
        item_offer = row["offer"]
        if item_offer.merchant_id != merchant.pk:
            raise AutoOrderError(
                "MERCHANT_MISMATCH", "一键下单任务只能包含同一商家的商品"
            )

    currencies = set()
    for index, row in enumerate(merged, start=1):
        item_offer = row["offer"]
        invalid_reason = validate_task_offer(item_offer, quantity=row["quantity"])
        if invalid_reason:
            raise AutoOrderError(
                "OFFER_INVALID",
                f"明细{_offer_label(item_offer, index)}不可售：{invalid_reason}。",
            )
        currencies.add(item_offer.currency_id)
    if len(currencies) > 1:
        raise AutoOrderError(
            "CURRENCY_MISMATCH", "同一任务的商品明细必须使用同一币种。"
        )

    name, address = validate_recipient_snapshot(recipient_name, recipient_address)

    first = merged[0]
    first_offer = first["offer"]
    with transaction.atomic():
        task = AutoOrderTask.objects.create(
            account=account,
            merchant=merchant,
            # 旧字段只读兼容：新任务回写首条明细，历史任务由 0011 迁移回填。
            offer=first_offer,
            product_title=_offer_title(first_offer),
            specification=first_offer.sku.specification or {},
            quantity=first["quantity"],
            unit_price=first_offer.current_price,
            recipient_name=name,
            recipient_address=address,
            payment_method=payment_method,
            trigger_at=trigger_at,
            status=AutoOrderTask.Status.PENDING,
            created_by=created_by,
        )
        AutoOrderTaskItem.objects.bulk_create(
            [
                AutoOrderTaskItem(
                    task=task,
                    offer=row["offer"],
                    product_title=_offer_title(row["offer"]),
                    specification=row["offer"].sku.specification or {},
                    quantity=row["quantity"],
                    unit_price=row["offer"].current_price,
                )
                for row in merged
            ]
        )
    return task


def execute_due_auto_orders(*, now=None) -> dict:
    """执行到点任务（trigger_at <= 服务器当前时间，按拍板不换算时区）。"""

    now = now or timezone.now()
    executed = 0
    failed = 0
    due_ids = list(
        AutoOrderTask.objects.filter(
            status=AutoOrderTask.Status.PENDING, trigger_at__lte=now
        ).values_list("pk", flat=True)
    )
    for task_id in due_ids:
        with transaction.atomic():
            locked = AutoOrderTask.objects.select_for_update().filter(pk=task_id).first()
            if locked is None or locked.status != AutoOrderTask.Status.PENDING:
                continue
            reason = _execute_one(locked)
            if reason:
                locked.status = AutoOrderTask.Status.FAILED
                locked.failure_reason = reason[:255]
                failed += 1
            else:
                locked.status = AutoOrderTask.Status.EXECUTED
                executed += 1
            locked.executed_at = timezone.now()
            locked.save(
                update_fields=[
                    "status",
                    "failure_reason",
                    "executed_order",
                    "executed_at",
                    "updated_at",
                ]
            )
    return {"executed": executed, "failed": failed}


def _task_item_rows(task: AutoOrderTask) -> list[dict]:
    """读取任务明细；历史任务没有明细时回退到任务上的旧单条字段。"""

    rows = list(task.items.select_related("offer").all())
    if rows:
        return [
            {"offer": row.offer, "quantity": row.quantity, "snapshot_price": row.unit_price}
            for row in rows
        ]
    if task.offer_id:
        return [
            {"offer": task.offer, "quantity": task.quantity, "snapshot_price": task.unit_price}
        ]
    return []


def _execute_one(task: AutoOrderTask) -> str:
    """执行单个任务；返回失败原因（空串=成功）。必须在外层事务内调用。"""

    account = task.account
    if not account.purchase_whitelisted:
        return "买家已不在购买白名单内，已停止下单。"
    if not account.payment_enabled:
        return "买家已关闭支付权限，已停止下单。"

    # 迭代04 M01：收件人是创建时快照，执行时不再读取买家地址簿。
    recipient_name = str(task.recipient_name or "").strip()
    recipient_address = str(task.recipient_address or "").strip()
    if not recipient_name or not recipient_address:
        return "收件人为空：任务缺少收件人姓名或地址，无法自动下单。"

    item_rows = _task_item_rows(task)
    if not item_rows:
        return "任务没有商品明细，无法自动下单。"

    cart_items = []
    subtotal = Decimal("0")
    currency_code = None
    max_qty = _max_qty_per_item()
    for index, row in enumerate(item_rows, start=1):
        offer = row["offer"]
        quantity = row["quantity"]
        invalid_reason = validate_task_offer(offer, quantity=quantity)
        if invalid_reason:
            return f"明细{_offer_label(offer, index)}不可售：{invalid_reason}。"
        if quantity < 1 or quantity > max_qty:
            return (
                f"明细{_offer_label(offer, index)}数量不合法（单件上限 {max_qty} 件）。"
            )
        if currency_code is None:
            currency_code = offer.currency.code
        elif offer.currency.code != currency_code:
            return "明细币种不一致，无法生成同一订单。"
        subtotal += offer.current_price * quantity
        cart_items.append(
            {"offer_public_id": str(offer.public_id), "quantity": quantity}
        )

    subtotal = subtotal.quantize(Decimal("0.01"))
    cart_snapshot = {
        "items": cart_items,
        "subtotal": str(subtotal),
        "total": str(subtotal),
        "currency": currency_code,
        "needs_attention": False,
    }
    # 自由字典：place_order 走「无 public_id」分支直接使用该快照，不落 Address 表。
    address_snapshot = {
        "full_name": recipient_name,
        "phone": "",
        "line1": recipient_address,
        "line2": "",
        "city": "",
        "county": "",
        "postcode": "",
        "country_code": DEFAULT_ADDRESS_COUNTRY,
    }
    try:
        order = place_order(
            account=account,
            cart_snapshot=cart_snapshot,
            address_snapshot=address_snapshot,
            # 迭代04 M01：仅一键下单允许自由字典地址快照（不读写地址簿）。
            allow_free_address=True,
            # 2026-11-29：按任务所选支付方式下单（默认余额）；订单记录该值。
            payment_method=normalize_payment_method(task.payment_method),
        )
    except OrderError as exc:
        return f"自动下单被拒绝：{exc.message}"
    task.executed_order = order
    return ""


def cancel_auto_order_task(task, *, actor=None) -> AutoOrderTask:
    if task.status != AutoOrderTask.Status.PENDING:
        raise AutoOrderError("TASK_NOT_PENDING", "只有待执行的任务可以取消。")
    task.status = AutoOrderTask.Status.CANCELED
    task.save(update_fields=["status", "updated_at"])
    return task
