"""C 项连带影响实测：自营成本从「公式成本」变 NULL 后，新订单的
``MerchantOrder.cost_total`` / ``profit`` 有什么变化（2026-12-04，一次性）。

做法（**只用于 dev**，可完全清理）：

1. ``--phase before``：建一条可还原的测试商品（SPU + SKU + 自营 Offer，
   价 100.00、成本 80.00 = 改动前的公式成本），走「下单 → 发货 → 完成」，
   记录子单 ``items_total / cost_total / profit``、钱包流水、回款；
   同时在 ``measure_state.json`` 里快照自营商家（pk=1）的钱包余额、接单状态、
   流水主键集合、日统计与返佣记录，供 ``--phase cleanup`` 还原。
2. 执行 ``null_costs.py --apply``（把自营 Offer 成本置 NULL）。
3. ``--phase after``：同一条 Offer（此时成本已 NULL）再走一遍下单 → 发货 → 完成，
   记录同样的指标。
4. ``--phase cleanup``：删除测试订单/商品与本次新增的钱包流水，还原钱包余额、
   接单状态、日统计、返佣记录。

顺带记录 C.7「商家端钱包指标」：对 dev 商家端店铺 ``JYM2XG3RN5AO0`` 与自营
``merchant 1`` 分别算「今日回款 / 今日新增收益 / 店铺总收益」，apply 前后对比。

用法（backend/ 目录下）::

    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/measure_order_impact.py --phase before
    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/measure_order_impact.py --phase after
    ../.venv/Scripts/python.exe -I var/self_cost_null_20261204/measure_order_impact.py --phase cleanup
"""

import argparse
import json
import os
import sys
from decimal import Decimal

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.db import transaction  # noqa: E402
from django.db.models import Max  # noqa: E402
from django.utils import timezone  # noqa: E402

from accounts_buyers.models import BuyerAccount  # noqa: E402
from catalog.models import Sku, Spu, SpuTranslation  # noqa: E402
from merchant_ops.models import (  # noqa: E402
    MerchantWalletEntry,
    ReferralCommission,
)
from merchant_ops.services import complete_all_nodes, ship_merchant_order  # noqa: E402
from merchants.models import Merchant, MerchantDailyStat  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Market, Offer  # noqa: E402
from orders.models import MerchantOrder, Order, Payment, Shipment  # noqa: E402
from orders.order_services import place_order  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "measure_state.json")
RESULT_PATH = os.path.join(HERE, "measure_result.json")
TEST_TITLE = "验收-自营成本置空-20261204"
TEST_PRICE = Decimal("100.00")
TEST_COST_BEFORE = Decimal("80.00")  # = ceil(100 × (1 − 20%))
DEMO_SHOP_PUBLIC_ID = "JYM2XG3RN5AO0"


def _load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return default


def _save_json(path, payload):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)


def _db_banner() -> str:
    db = settings.DATABASES["default"]
    return f"DB name={db.get('NAME')} host={db.get('HOST')} port={db.get('PORT')}"


def wallet_metrics(merchant) -> dict:
    """照抄 ``MerchantWalletView.get`` 的三个指标口径（只读）。"""

    from django.db.models import Q, Sum  # noqa: PLC0415

    today = timezone.localdate()
    today_settlements = list(
        MerchantWalletEntry.objects.filter(
            merchant=merchant,
            kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT,
            occurred_at__date=today,
        ).select_related("order")
    )
    settlement_today = sum((row.amount for row in today_settlements), Decimal("0"))
    settled_cost_today = sum(
        (row.order.cost_total or 0 for row in today_settlements if row.order_id), Decimal("0")
    )
    completed = MerchantOrder.objects.filter(
        merchant=merchant, status=MerchantOrder.Status.COMPLETED
    ).only("items_total", "cost_total")
    profit_total = sum(
        (order.items_total or 0) - (order.cost_total or 0) for order in completed
    )
    totals = MerchantWalletEntry.objects.filter(merchant=merchant).aggregate(
        income=Sum("amount", filter=Q(amount__gt=0))
    )
    return {
        "settlement_today": str(settlement_today),
        "profit_today": str(settlement_today - settled_cost_today),
        "profit_total_completed": str(profit_total),
        "balance": str(merchant.wallet_balance),
        "income_total": str(totals["income"] or 0),
        "completed_orders": completed.count(),
    }


# --------------------------------------------------------------------------
# 测试商品
# --------------------------------------------------------------------------
def _ensure_test_product(merchant):
    """建（或复用）测试 SPU/SKU/自营 Offer；返回 (spu, sku, offer)。"""

    spu = Spu.objects.filter(translations__title=TEST_TITLE).first()
    if spu is None:
        spu = Spu.objects.create(
            status=Spu.Status.ACTIVE,
            retail_price=TEST_PRICE,
            description="[验收] 自营成本置空影响实测，用完即删。",
            merchant_category=Spu.MerchantCategory.HOME,
            image_urls=[],
            specs=[],
        )
        SpuTranslation.objects.create(
            spu=spu, locale="zh-CN", title=TEST_TITLE, description=spu.description
        )
    sku = spu.skus.filter(status=Sku.Status.ACTIVE).first()
    if sku is None:
        sku = Sku.objects.create(
            spu=spu,
            specification={"规格": "验收"},
            specification_signature="acceptance-self-cost-20261204",
            variant_price=TEST_PRICE,
            status=Sku.Status.ACTIVE,
        )
    market = Market.objects.get(code="GB")
    offer = Offer.objects.filter(merchant=merchant, sku=sku).first()
    if offer is None:
        offer = Offer.objects.create(
            merchant=merchant,
            sku=sku,
            market=market,
            currency=market.default_currency,
            current_price=TEST_PRICE,
            list_price=TEST_PRICE,
            cost_price=None,
            local_inventory=999,
            source_availability=Offer.SourceAvailability.IN_STOCK,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
    return spu, sku, offer


def _whitelisted_buyer():
    buyer = (
        BuyerAccount.objects.filter(purchase_whitelisted=True, payment_enabled=True)
        .order_by("pk")
        .first()
    )
    if buyer is None:
        raise SystemExit("没有可用的白名单买家账号（purchase_whitelisted + payment_enabled）")
    return buyer


# --------------------------------------------------------------------------
# phases
# --------------------------------------------------------------------------
def phase_before() -> int:
    merchant = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
    buyer = _whitelisted_buyer()

    state = {
        "created_at": timezone.now().isoformat(),
        "merchant_id": merchant.pk,
        "merchant_wallet_balance": str(merchant.wallet_balance),
        "merchant_onboarding_status": merchant.onboarding_status,
        "wallet_entry_pks": list(
            MerchantWalletEntry.objects.filter(merchant=merchant).values_list("pk", flat=True)
        ),
        "daily_stats": list(
            MerchantDailyStat.objects.filter(merchant=merchant).values(
                "pk", "stat_date", "exposure_delta", "followers_delta", "order_count"
            )
        ),
        # 返佣行挂在 MerchantReferral 上、没有 merchant 外键：记当前最大主键，
        # cleanup 只删本次实测之后新增的行。
        "referral_max_pk": (ReferralCommission.objects.aggregate(m=Max("pk"))["m"] or 0),
        "metrics_before": {
            "self": wallet_metrics(merchant),
            "demo_shop": wallet_metrics(Merchant.objects.get(public_id=DEMO_SHOP_PUBLIC_ID)),
        },
    }

    spu, sku, offer = _ensure_test_product(merchant)
    # 还原「改动前」的状态：自营 Offer 带公式成本 80.00。
    Offer.objects.filter(pk=offer.pk).update(cost_price=TEST_COST_BEFORE)
    offer.refresh_from_db()
    state["test"] = {
        "spu_pk": spu.pk,
        "sku_pk": sku.pk,
        "offer_pk": offer.pk,
        "offer_public_id": str(offer.public_id),
    }
    # 发货前置校验要「接单中 + 余额 ≥ 成本」，仅本次实测临时打开，cleanup 还原。
    Merchant.objects.filter(pk=merchant.pk).update(
        onboarding_status=Merchant.OnboardingStatus.ACTIVE, wallet_balance=Decimal("1000.00")
    )
    _save_json(STATE_PATH, state)

    result = _run_order_flow(buyer, offer, label="before_null", reference="ACCEPT-BEFORE")
    result["offer_cost_at_order_time"] = str(offer.cost_price)
    payload = _load_json(RESULT_PATH, {})
    payload["before"] = result
    payload["metrics_after_before_phase"] = {
        "self": wallet_metrics(Merchant.objects.get(pk=merchant.pk)),
        "demo_shop": wallet_metrics(Merchant.objects.get(public_id=DEMO_SHOP_PUBLIC_ID)),
    }
    _save_json(RESULT_PATH, payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def phase_after() -> int:
    state = _load_json(STATE_PATH, None)
    if not state:
        raise SystemExit("先跑 --phase before（缺 measure_state.json）")
    merchant = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
    buyer = _whitelisted_buyer()
    offer = Offer.objects.get(pk=state["test"]["offer_pk"])
    print(f"当前自营 Offer 成本：{offer.cost_price}（期望 None）")

    result = _run_order_flow(buyer, offer, label="after_null", reference="ACCEPT-AFTER")
    result["offer_cost_at_order_time"] = (
        None if offer.cost_price is None else str(offer.cost_price)
    )
    payload = _load_json(RESULT_PATH, {})
    payload["after"] = result
    payload["metrics_after"] = {
        "self": wallet_metrics(Merchant.objects.get(pk=merchant.pk)),
        "demo_shop": wallet_metrics(Merchant.objects.get(public_id=DEMO_SHOP_PUBLIC_ID)),
    }
    _save_json(RESULT_PATH, payload)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _run_order_flow(buyer, offer, *, label, reference) -> dict:
    order = place_order(
        account=buyer,
        address_snapshot={
            "full_name": "Acceptance Tester",
            "phone": "07000000000",
            "line1": "1 Test Street",
            "city": "London",
            "postcode": "E1 6AN",
            "country_code": "GB",
        },
        allow_free_address=True,
        payment_method="CARD",
        offer_public_id=str(offer.public_id),
        quantity=1,
    )
    merchant_order = MerchantOrder.objects.get(order=order)
    shipped = ship_merchant_order(merchant_order, reference=reference)
    completed = complete_all_nodes(merchant_order)
    completed.refresh_from_db()

    entries = list(
        MerchantWalletEntry.objects.filter(order=completed).values(
            "kind", "amount", "note", "idempotency_key", "occurred_at"
        )
    )
    return {
        "label": label,
        "order_public_id": str(order.public_id),
        "order_total": str(order.total),
        "merchant_order_public_id": str(completed.public_id),
        "items_total": str(completed.items_total),
        "cost_total": str(completed.cost_total),
        "profit": str(completed.profit),
        "settled": completed.settled,
        "status": completed.status,
        "order_item_unit_cost": [
            None if item.unit_cost is None else str(item.unit_cost)
            for item in completed.items.all()
        ],
        "wallet_entries": [
            {
                "kind": row["kind"],
                "amount": str(row["amount"]),
                "note": row["note"],
                "key": row["idempotency_key"],
            }
            for row in entries
        ],
    }


def phase_cleanup() -> int:
    state = _load_json(STATE_PATH, None)
    if not state:
        raise SystemExit("缺 measure_state.json，无可清理")
    merchant = Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID)
    order_ids = set()
    payload = _load_json(RESULT_PATH, {})
    for key in ("before", "after"):
        if payload.get(key):
            order_ids.add(payload[key]["order_public_id"])

    removed = {"payments": 0, "shipments": 0, "orders": 0, "wallet_entries": 0}
    with transaction.atomic():
        orders = list(Order.objects.filter(public_id__in=order_ids))
        pk_list = [order.pk for order in orders]
        removed["shipments"] = Shipment.objects.filter(order_id__in=pk_list).delete()[0]
        removed["payments"] = Payment.objects.filter(order_id__in=pk_list).delete()[0]
        removed["orders"] = Order.objects.filter(pk__in=pk_list).delete()[0]

        baseline = set(state["wallet_entry_pks"])
        extra = MerchantWalletEntry.objects.filter(merchant=merchant).exclude(pk__in=baseline)
        removed["wallet_entries"] = extra.delete()[0]

        Merchant.objects.filter(pk=merchant.pk).update(
            wallet_balance=Decimal(state["merchant_wallet_balance"]),
            onboarding_status=state["merchant_onboarding_status"],
        )

        # 日统计：删掉本次新增行，把被改过的旧行还原。
        baseline_stats = {row["pk"]: row for row in state["daily_stats"]}
        for row in MerchantDailyStat.objects.filter(merchant=merchant):
            saved = baseline_stats.get(row.pk)
            if saved is None:
                row.delete()
            else:
                MerchantDailyStat.objects.filter(pk=row.pk).update(
                    exposure_delta=saved["exposure_delta"],
                    followers_delta=saved["followers_delta"],
                    order_count=saved["order_count"],
                )
        # 返佣：删掉本次实测之后新增的行（详见 state 注释）。
        removed["referral_commissions"] = ReferralCommission.objects.filter(
            pk__gt=state.get("referral_max_pk") or 0
        ).delete()[0]

        test = state.get("test") or {}
        if test.get("offer_pk"):
            Offer.objects.filter(pk=test["offer_pk"]).delete()
        if test.get("spu_pk"):
            SpuTranslation.objects.filter(spu_id=test["spu_pk"]).delete()
            Spu.objects.filter(pk=test["spu_pk"]).delete()

    spu_left = Spu.objects.filter(translations__title=TEST_TITLE).exists()
    print(f"已清理：{removed}；测试商品残留={spu_left}")
    print(
        "自营商家还原: wallet_balance={} onboarding={}".format(
            Merchant.objects.get(pk=merchant.pk).wallet_balance,
            Merchant.objects.get(pk=merchant.pk).onboarding_status,
        )
    )
    print(
        "自营剩余 Offer 有成本行: "
        f"{Offer.objects.filter(merchant_id=SELF_OPERATED_MERCHANT_ID, cost_price__isnull=False).count()}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", required=True, choices=["before", "after", "cleanup"])
    options = parser.parse_args()
    print(_db_banner())
    if options.phase == "before":
        return phase_before()
    if options.phase == "after":
        return phase_after()
    return phase_cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
