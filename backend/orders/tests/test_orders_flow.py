import json
from datetime import datetime, timedelta

from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from cart.models import Cart
from cart.services import add_item, resolve_cart_context, serialize_cart
from catalog.models import Spu
from catalog.product_services import get_or_create_sku_from_source, get_or_create_spu_from_source
from checkout.models import Address
from merchants.services import get_import_fallback_merchant
from offers.models import InventoryLedger, Market, Offer
from offers.services import import_offer_from_source
from orders.models import InventoryReservation, Order
from orders.order_services import cancel_expired_orders, cancel_order, place_order
from orders.order_views import _error  # noqa: F401  (kept for parity)


class CheckoutOrderTestBase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.merchant = get_import_fallback_merchant()
        self.market = Market.objects.get(code="GB")
        self.spu, _ = get_or_create_spu_from_source(
            source_system="joybuy", source_id="order-spu", title="Ordered product"
        )
        Spu.objects.filter(pk=self.spu.pk).update(status=Spu.Status.ACTIVE)
        self.sku, _ = get_or_create_sku_from_source(
            spu=self.spu,
            source_system="joybuy",
            source_id="order-sku",
            specification={},
            skip_attribute_validation=True,
        )
        self.offer, _ = import_offer_from_source(
            sku=self.sku,
            merchant=self.merchant,
            market=self.market,
            currency=self.market.default_currency,
            source_system="joybuy",
            source_id="order-offer",
            current_price="25.00",
        )
        Offer.objects.filter(pk=self.offer.pk).update(status=Offer.Status.ACTIVE)

        self.account, _ = BuyerAccount.objects.get_or_create(
            email="order@joybuy.test", defaults={"status": BuyerAccount.Status.ACTIVE}
        )
        token, _session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies["joybuy_buyer_session"] = token
        self.address = Address.objects.create(
            account=self.account,
            full_name="Test Buyer",
            phone="+447000000000",
            line1="1 High Street",
            city="London",
            postcode="SW1A 1AA",
        )

    def add_to_cart(self, quantity=1, price="25.00"):
        context = resolve_cart_context(self.factory.get("/"))
        context.account = self.account
        Offer.objects.filter(pk=self.offer.pk).update(current_price=price)
        self.offer.refresh_from_db()
        add_item(context, offer_public_id=str(self.offer.public_id), quantity=quantity)
        return serialize_cart(Cart.objects.get(account=self.account, status=Cart.Status.OPEN))


class CheckoutQuoteTests(CheckoutOrderTestBase):
    def test_quote_computes_subtotal_shipping_and_total(self):
        self.add_to_cart(quantity=1)
        response = self.client.post(
            reverse("checkout-quote"),
            data=json.dumps({"address_public_id": str(self.address.public_id)}),
            content_type="application/json",
        )
        data = response.json()
        self.assertEqual(data["subtotal"], "25.0000")
        self.assertEqual(data["shipping_cost"], "0.0000", "Free shipping over £20.")
        self.assertEqual(data["total"], "25.0000")
        self.assertEqual(data["shipping_method"], "FREE")

    def test_quote_below_threshold_charges_standard_shipping(self):
        # 2026-11-28 全站免邮：任意金额运费 0，订单总额 = 小计。
        self.add_to_cart(quantity=1, price="10.00")
        data = self.client.post(
            reverse("checkout-quote"),
            data=json.dumps({"address_public_id": str(self.address.public_id)}),
            content_type="application/json",
        ).json()
        self.assertEqual(data["shipping_cost"], "0.0000")
        self.assertEqual(data["shipping_method"], "FREE")
        self.assertEqual(data["total"], "10.0000")

    def test_unserviceable_and_unknown_addresses_are_rejected(self):
        # 2026-11-28 配送范围放开：任意地址（含海外/任意邮编）都可报价。
        self.add_to_cart()
        overseas = Address.objects.create(
            account=self.account,
            full_name="X",
            phone="1",
            line1="2",
            city="Paris",
            postcode="75001",
            country_code="FR",
        )
        response = self.client.post(
            reverse("checkout-quote"),
            data=json.dumps({"address_public_id": str(overseas.public_id)}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)

        missing = self.client.post(
            reverse("checkout-quote"),
            data=json.dumps({"address_public_id": "00000000-0000-0000-0000-000000000000"}),
            content_type="application/json",
        )
        self.assertEqual(missing.status_code, 404)


class OrderPlacementTests(CheckoutOrderTestBase):
    def place(self, quantity=1, price="25.00"):
        snapshot = self.add_to_cart(quantity=quantity, price=price)
        return place_order(
            account=self.account,
            cart_snapshot=snapshot,
            address_snapshot={"public_id": str(self.address.public_id)},
        )

    def test_buyer_free_form_address_without_public_id_is_rejected(self):
        # 迭代04 M01 回归（2026-11-29 主 agent 抽查）：自由字典地址快照只对
        # 一键下单显式开关开放；买家下单接口不带 public_id 仍必须被地址簿校验拦下。
        self.add_to_cart()
        response = self.client.post(
            reverse("orders"),
            data=json.dumps(
                {
                    "address": {"full_name": "Free Form", "line1": "1 Free Street"},
                    "payment_method": "BALANCE",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error"]["code"], "ADDRESS_UNSUPPORTED")
        self.assertFalse(Order.objects.exists())

    def test_order_creation_does_not_touch_inventory(self):
        """G-02（2026-12-02 拍板）：下单**不扣库存**、不写 reservation / 流水。"""

        order = self.place(quantity=2)
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)
        self.assertEqual(str(order.total), "50.0000")
        self.assertLess(
            abs((order.payment_expires_at - order.created_at).total_seconds() - 3600), 5
        )
        self.assertEqual(len(order.items.all()), 1)
        self.assertEqual(str(order.items.get().unit_price), "25.0000")
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.local_inventory, 9999)
        self.assertFalse(InventoryReservation.objects.filter(order=order).exists())
        self.assertFalse(
            InventoryLedger.objects.filter(
                idempotency_key=f"order-reserve:{order.public_id}:{self.offer.public_id}"
            ).exists()
        )

        # Cart checked out and closed.
        self.assertEqual(Cart.objects.get(account=self.account).status, Cart.Status.CHECKED_OUT)

    def test_zero_inventory_does_not_block_place_order(self):
        """G-02：库存为 0 也能下单（白名单是唯一闸门，库存不拦截）。"""

        snapshot = self.add_to_cart(quantity=1)
        Offer.objects.filter(pk=self.offer.pk).update(local_inventory=0)
        self.offer.refresh_from_db()
        order = place_order(
            account=self.account,
            cart_snapshot=snapshot,
            address_snapshot={"public_id": str(self.address.public_id)},
        )
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())
        self.assertEqual(InventoryReservation.objects.count(), 0)
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.local_inventory, 0)

    def test_payment_attempt_returns_region_unsupported(self):
        order = self.place()
        response = self.client.post(
            reverse("payment-attempt", kwargs={"public_id": order.public_id})
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "PAYMENT_REGION_UNSUPPORTED")
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)

    def test_cancel_does_not_restock_and_is_idempotent(self):
        """G-02：取消不回补库存（下单就没扣），只做一次状态流转。"""

        order = self.place(quantity=3)
        self.assertTrue(cancel_order(order, reason="PAYMENT_WINDOW_EXPIRED"))
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.local_inventory, 9999)
        self.assertFalse(InventoryReservation.objects.filter(order=order).exists())

        # Second cancel is a no-op.
        self.assertFalse(cancel_order(order, reason="PAYMENT_WINDOW_EXPIRED"))
        self.offer.refresh_from_db()
        self.assertEqual(self.offer.local_inventory, 9999)
        self.assertEqual(
            InventoryLedger.objects.filter(
                idempotency_key=f"order-release:{order.public_id}:{self.offer.public_id}"
            ).count(),
            0,
        )

    def test_expired_sweep_cancels_and_releases_only_expired_orders(self):
        fresh = self.place(quantity=1)
        expired = self.place(quantity=1)
        Order.objects.filter(pk=expired.pk).update(
            payment_expires_at=timezone.now() - timedelta(minutes=1)
        )

        result = cancel_expired_orders()
        self.assertEqual(result["canceled"], 1)
        expired.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(expired.status, Order.Status.CANCELED)
        self.assertEqual(fresh.status, Order.Status.PENDING_PAYMENT)

        # Re-running the sweep is idempotent.
        self.assertEqual(cancel_expired_orders()["canceled"], 0)

    def test_buyer_order_times_ignore_client_timezone_header(self):
        """2026-12-01 用户口径：购物端时间一律平台时区，四 header 输出完全一致。"""

        order = self.place()
        expected = timezone.localtime(order.created_at).isoformat()

        seen = []
        for header in (None, "Asia/Shanghai", "Europe/London", "America/New_York"):
            kwargs = {"HTTP_X_CLIENT_TIMEZONE": header} if header else {}
            listing = self.client.get(reverse("orders"), **kwargs).json()["orders"][0]
            detail = self.client.get(
                reverse("order-detail", kwargs={"public_id": order.public_id}), **kwargs
            ).json()
            seen.append((listing["created_at"], detail["created_at"]))

        for listing_value, detail_value in seen:
            self.assertEqual(listing_value, detail_value)
            # 平台时区（Europe/London）的 localtime 表示，与请求头无关。
            self.assertEqual(
                datetime.fromisoformat(listing_value),
                datetime.fromisoformat(expected),
            )
        self.assertEqual(len({value for pair in seen for value in pair}), 1)

    def test_buyer_order_listing_and_detail_states(self):
        order = self.place()
        listing = self.client.get(reverse("orders")).json()
        self.assertEqual(listing["orders"][0]["status"], "PENDING_PAYMENT")

        detail = self.client.get(
            reverse("order-detail", kwargs={"public_id": order.public_id})
        ).json()
        self.assertEqual(detail["items"][0]["title"], "Ordered product")
        self.assertEqual(detail["shipping_address"]["postcode"], "SW1A 1AA")

        cancel_order(order, reason="PAYMENT_WINDOW_EXPIRED")
        canceled_listing = self.client.get(reverse("orders")).json()
        self.assertEqual(canceled_listing["orders"][0]["status"], "CANCELED")

    def test_buyer_order_listing_exposes_card_payload_and_state(self):
        order = self.place(quantity=2)
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "PENDING_PAYMENT")
        self.assertEqual(listing["item_count"], 1)
        self.assertEqual(listing["total"], "50.0000")
        self.assertEqual(listing["items"][0]["title"], "Ordered product")
        self.assertEqual(listing["items"][0]["quantity"], 2)
        self.assertEqual(listing["items"][0]["unit_price"], "25.0000")
        self.assertEqual(listing["items"][0]["spu_public_id"], str(self.spu.public_id))

        # 已付款未发货：待发货（progress=-1）。
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PAID)
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "TO_SHIP")

        from orders.models import MerchantOrder

        # 2026-12-01 口径变更（P0 修复）：status 优先 —— 已点发货（SHIPPED）即【已发货】，
        # 哪怕还停在 progress=0「待出库」。旧口径按 progress>=1 判定会显示【待发货】。
        order.merchant_orders.update(progress=0, status=MerchantOrder.Status.SHIPPED)
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "SHIPPED")

        order.merchant_orders.update(
            progress=2, status=MerchantOrder.Status.SHIPPED
        )
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "SHIPPED")

        order.merchant_orders.update(
            progress=7, status=MerchantOrder.Status.COMPLETED
        )
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "COMPLETED")

        # 未发货（PENDING）一律仍是待发货：只有 SHIPPED / COMPLETED 或 progress>=7
        # 才升级（status 优先，不看脏掉的 progress）。
        order.merchant_orders.update(
            progress=0, status=MerchantOrder.Status.PENDING
        )
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "TO_SHIP")

        order.merchant_orders.update(
            progress=7, status=MerchantOrder.Status.COMPLETED
        )
        # 详情接口与列表同口径。
        detail = self.client.get(
            reverse("order-detail", kwargs={"public_id": order.public_id})
        ).json()
        self.assertEqual(detail["state"], "COMPLETED")

    def test_buyer_order_state_collapses_multi_merchant_suborders(self):
        """多商家子单：全部完成才算已完成；任一已发货即已发货；否则待发货。

        2026-12-01 口径（P0 修复）：``status=SHIPPED`` 即已发货，不再要求
        ``progress>=1``——商家点过【发货】但还停在【待出库】也是已发货。
        """

        from merchants.models import Merchant
        from orders.models import MerchantOrder

        order = self.place()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.PAID)
        first = order.merchant_orders.get()
        MerchantOrder.objects.filter(pk=first.pk).update(
            status=MerchantOrder.Status.PENDING, progress=-1
        )
        other_merchant = Merchant.objects.create(
            slug="order-state-second-shop", display_name="Second shop"
        )
        second = MerchantOrder.objects.create(
            order=order,
            merchant=other_merchant,
            currency="GBP",
            items_total=order.total,
            cost_total=0,
            status=MerchantOrder.Status.SHIPPED,
            progress=0,
        )

        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "SHIPPED", "任一子单已发货即已发货")

        MerchantOrder.objects.filter(pk=second.pk).update(progress=3)
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "SHIPPED", "仍在物流链路 -> 已发货")

        # 两个子单都回到待发货 → 父单待发货。
        MerchantOrder.objects.filter(pk=second.pk).update(
            status=MerchantOrder.Status.PENDING, progress=-1
        )
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "TO_SHIP", "都没有发货 -> 待发货")

        order.merchant_orders.update(
            progress=7, status=MerchantOrder.Status.COMPLETED
        )
        listing = self.client.get(reverse("orders")).json()["orders"][0]
        self.assertEqual(listing["state"], "COMPLETED", "全部子单 >=7 -> 已完成")
