"""端到端归属校验（dev，2026-11-30，跑完自动清理测试订单）。

覆盖任务 B 的两条链路：

1. 搜索/首页直达（无商家上下文）：搜索 API 卡片带的 ``cart_offer_public_id``
   → PDP 默认 offer = 自营（merchant_id=1） → 加购 → 下单 → ``MerchantOrder``
   只有一条且 merchant=1，商家端看不到这笔单。
2. 商家店铺页（有商家上下文）：店铺页给的 offer → PDP ``?offer=`` 默认选中
   该商家 → 直购下单 → ``MerchantOrder.merchant_id`` = 该商家。

测试买家/地址/订单全部用独立标识并在结束时删除（cancel 释放库存 → 删 Payment
→ 删订单 → 回退当日订单量统计 → 删地址/买家）。真站/用户数据不受影响。

用法（在 backend/ 目录下，需先启动 127.0.0.1:8000）：
    ../.venv/Scripts/python.exe -I var/self_operated_backfill_20261130/e2e_attribution_verify.py
"""

import json
import os
import sys
import urllib.request
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent
BASE = OUT_DIR.parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.test import RequestFactory  # noqa: E402
from django.utils import timezone  # noqa: E402

from accounts_buyers.models import BuyerAccount  # noqa: E402
from cart.models import Cart  # noqa: E402
from cart.services import add_item, resolve_cart_context, serialize_cart  # noqa: E402
from checkout.models import Address  # noqa: E402
from merchants.models import Merchant, MerchantDailyStat  # noqa: E402
from merchants.services import SELF_OPERATED_MERCHANT_ID  # noqa: E402
from offers.models import Offer  # noqa: E402
from orders.models import MerchantOrder  # noqa: E402
from orders.order_services import cancel_order, place_order  # noqa: E402

try:  # Windows 控制台默认 GBK，商品标题里的 BOM/emoji 会打断 print。
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, ValueError):  # pragma: no cover - 非 TTY 环境
    pass

API_BASE = os.environ.get("JOYBUY_API_BASE", "http://127.0.0.1:8000")
RESULTS_PATH = OUT_DIR / "e2e_results.json"


def api(path: str) -> dict:
    with urllib.request.urlopen(f"{API_BASE}{path}", timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def buyer_identity():
    factory = RequestFactory()

    def context():
        ctx = resolve_cart_context(factory.get("/"))
        ctx.account = account
        return ctx

    stamp = timezone.now().strftime("%Y%m%d%H%M%S")
    account, _ = BuyerAccount.objects.get_or_create(
        email=f"selfop-e2e-{stamp}@joybuy.test",
        defaults={"status": BuyerAccount.Status.ACTIVE},
    )
    address = Address.objects.create(
        account=account,
        full_name="Self-op E2E",
        phone="+447000000001",
        line1="1 Test Street",
        city="London",
        postcode="SW1A 1AA",
    )
    return account, address, context


def cleanup(account, address, order=None):
    if order is not None:
        merchant_ids = list(
            MerchantOrder.objects.filter(order=order).values_list("merchant_id", flat=True)
        )
        for payment in order.payments.all():
            payment.delete()
        cancel_order(order, reason="dev e2e cleanup")
        for merchant_id in set(merchant_ids):
            stat = MerchantDailyStat.objects.filter(
                merchant_id=merchant_id, stat_date=timezone.localdate()
            ).first()
            if stat is not None and stat.order_count > 0:
                stat.order_count -= 1
                stat.save(update_fields=["order_count", "updated_at"])
        order.delete()
    Cart.objects.filter(account=account).delete()
    address.delete()
    account.delete()


def order_merchant_ids(order) -> list[int]:
    return sorted(MerchantOrder.objects.filter(order=order).values_list("merchant_id", flat=True))


def chain_search(account, address, context) -> dict:
    search = api("/api/v1/search?market=GB&locale=en-GB&page=1&page_size=24")
    picked = None
    for item in search["items"]:
        offer_public_id = item.get("cart_offer_public_id") or ""
        if not offer_public_id:
            continue
        pdp = api(
            f"/api/v1/products/{item['spu_public_id']}?market=GB&locale=en-GB"
        )
        sku_entry = next(
            (
                sku
                for sku in pdp["skus"]
                if sku.get("offer") and sku["offer"]["public_id"] == offer_public_id
            ),
            None,
        )
        if sku_entry is not None:
            picked = (item, pdp, sku_entry)
            break
    if picked is None:
        raise SystemExit("搜索首屏没有可用于归属校验的商品")

    item, pdp, sku_entry = picked
    default_offer = sku_entry["offer"]
    result = {
        "spu_public_id": item["spu_public_id"],
        "title": item["title"],
        "retail_price": item["retail_price"],
        "card_cart_offer_public_id": item["cart_offer_public_id"],
        "pdp_default_offer_merchant_slug": default_offer["merchant"]["slug"],
        "pdp_default_offer_price": default_offer["price"],
        "pdp_self_operated_unavailable": pdp.get("self_operated_unavailable_skus"),
    }
    # 卡片【+】的 offer 就是 PDP 默认 offer（自营）
    assert result["pdp_default_offer_merchant_slug"] == "joybuy-self-operated-import"
    assert default_offer["public_id"] == item["cart_offer_public_id"]
    # 卡片显示零售价 = 默认 offer 成交价
    assert result["retail_price"] == default_offer["price"]

    add_item(
        context(),
        offer_public_id=item["cart_offer_public_id"],
        quantity=1,
    )
    cart = Cart.objects.get(account=account, status=Cart.Status.OPEN)
    snapshot = serialize_cart(cart)
    result["cart_item_merchant_slug"] = snapshot["items"][0]["merchant"]["merchant_id"]
    result["cart_item_price"] = snapshot["items"][0]["price"]
    assert snapshot["items"][0]["merchant"]["merchant_id"] == str(
        Merchant.objects.get(pk=SELF_OPERATED_MERCHANT_ID).public_id
    )

    order = place_order(
        account=account,
        cart_snapshot=snapshot,
        address_snapshot={"public_id": str(address.public_id)},
        payment_method="CARD",
    )
    result["order_merchant_ids"] = order_merchant_ids(order)
    result["order_merchant_1_visible"] = MerchantOrder.objects.filter(
        order=order, merchant_id=SELF_OPERATED_MERCHANT_ID
    ).exists()
    result["order_other_merchant_visible"] = (
        MerchantOrder.objects.filter(order=order)
        .exclude(merchant_id=SELF_OPERATED_MERCHANT_ID)
        .exists()
    )
    try:
        assert result["order_merchant_ids"] == [SELF_OPERATED_MERCHANT_ID]
        assert result["order_other_merchant_visible"] is False
    except AssertionError:
        cleanup(account, address, order)
        raise
    cleanup(account, address, order)
    result["cleaned_up"] = True
    return result


def chain_merchant_store() -> dict:
    # 优先用任务里点名的 CHiQ（pk=11）；没有就退回第一个有在售商品的非自营商家。
    merchant = (
        Merchant.objects.filter(display_name__iexact="CHiQ", offers__status=Offer.Status.ACTIVE)
        .distinct()
        .first()
    )
    if merchant is None:
        merchant = (
            Merchant.objects.filter(
                merchant_type=Merchant.Type.STANDARD, offers__status=Offer.Status.ACTIVE
            )
            .distinct()
            .order_by("pk")
            .first()
        )
    # 走购物端真实的店铺页接口（/api/v1/merchants/<slug>），取卡片上的商品，
    # 它同时给出 PDP 链接里的 product_id + offer_id。
    store = api(f"/api/v1/merchants/{merchant.slug}")["merchant"]
    product = store["products"][0]
    pdp = api(
        f"/api/v1/products/{product['product_id']}?market=GB&locale=en-GB"
        f"&offer={product['offer_id']}"
    )
    sku_entry = next(
        (
            sku
            for sku in pdp["skus"]
            if (sku.get("offer") or {}).get("public_id") == product["offer_id"]
            or any(
                offer["public_id"] == product["offer_id"] for offer in sku.get("offers", [])
            )
        ),
        None,
    )
    if sku_entry is None:
        raise SystemExit("店铺页商品在 PDP 里找不到对应 offer")
    default_offer = sku_entry["offer"]
    result = {
        "merchant_id": merchant.pk,
        "merchant_slug": merchant.slug,
        "merchant_name": merchant.display_name,
        "store_page_product_count": len(store["products"]),
        "store_card_offer_public_id": product["offer_id"],
        "spu_public_id": product["product_id"],
        "pdp_default_offer_merchant_slug": default_offer["merchant"]["slug"],
        "pdp_default_offer_price": default_offer["price"],
    }
    assert default_offer["public_id"] == product["offer_id"]
    assert default_offer["merchant"]["slug"] == merchant.slug

    account, address, context = buyer_identity()
    # 直购（PDP Buy now）：offer_public_id 直接进下单管线。
    order = place_order(
        account=account,
        address_snapshot={"public_id": str(address.public_id)},
        payment_method="CARD",
        offer_public_id=product["offer_id"],
        quantity=1,
    )
    result["order_merchant_ids"] = order_merchant_ids(order)
    result["order_self_operated_visible"] = MerchantOrder.objects.filter(
        order=order, merchant_id=SELF_OPERATED_MERCHANT_ID
    ).exists()
    result["order_store_merchant_visible"] = MerchantOrder.objects.filter(
        order=order, merchant_id=merchant.pk
    ).exists()
    try:
        assert result["order_merchant_ids"] == [merchant.pk]
        assert result["order_self_operated_visible"] is False
    except AssertionError:
        cleanup(account, address, order)
        raise
    cleanup(account, address, order)
    result["cleaned_up"] = True
    return result


def main() -> None:
    account, address, context = buyer_identity()
    try:
        search_chain = chain_search(account, address, context)
    except AssertionError:
        cleanup(account, address)
        raise
    results = {"search_chain": search_chain, "merchant_store_chain": chain_merchant_store()}
    RESULTS_PATH.write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(results, ensure_ascii=False, indent=2))
    print(f"\n产物：{RESULTS_PATH}")


if __name__ == "__main__":
    main()
