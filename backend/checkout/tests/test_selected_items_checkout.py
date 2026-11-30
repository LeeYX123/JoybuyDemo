"""结算勾选（cart_item_ids）：只结算购物车里勾选的条目（2026-12-01）。

根因回归：此前 ``checkout_quote`` 用 ``serialize_cart(cart)`` 取**整个购物车**、
下单也按整车建单，购物车页的勾选在服务端完全无效——未勾选的商品进了付款页
并可能被下单。现在两条入口都支持可选的 ``cart_item_ids``：

- 不传 / 空数组 = 整车（旧调用与既有测试不破）；
- 传了就只算这些条目，非法/跨购物车 id → 400 ``CART_ITEM_INVALID``
  「购物车条目不存在或已失效。」（部分无效也整单报错，不静默丢弃）；
- 下单成功后只移除已下单条目，未勾选的留在购物车。
"""

import json
import uuid

from django.test import RequestFactory, TestCase
from django.urls import reverse

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from cart.models import Cart, CartItem
from cart.services import add_item, resolve_cart_context
from catalog.models import Spu
from catalog.product_services import get_or_create_sku_from_source, get_or_create_spu_from_source
from checkout.models import Address
from merchants.models import Merchant
from merchants.services import get_import_fallback_merchant
from offers.models import Market, Offer
from offers.services import import_offer_from_source
from orders.models import MerchantOrder, Order


class SelectedItemsCheckoutTestBase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.merchant = get_import_fallback_merchant()
        self.other_merchant = Merchant.objects.create(
            slug="selected-items-other",
            display_name="Selected Items Other Seller",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )
        self.market = Market.objects.get(code="GB")
        self.spu, _ = get_or_create_spu_from_source(
            source_system="joybuy", source_id="sel-spu", title="Selected product"
        )
        Spu.objects.filter(pk=self.spu.pk).update(status=Spu.Status.ACTIVE)
        self.sku, _ = get_or_create_sku_from_source(
            spu=self.spu,
            source_system="joybuy",
            source_id="sel-sku",
            specification={},
            skip_attribute_validation=True,
        )
        self.offer, _ = import_offer_from_source(
            sku=self.sku,
            merchant=self.merchant,
            market=self.market,
            currency=self.market.default_currency,
            source_system="joybuy",
            source_id="sel-offer",
            current_price="25.00",
        )
        Offer.objects.filter(pk=self.offer.pk).update(
            status=Offer.Status.ACTIVE, local_inventory=100, cost_price="20.00"
        )
        self.other_offer, _ = import_offer_from_source(
            sku=self.sku,
            merchant=self.other_merchant,
            market=self.market,
            currency=self.market.default_currency,
            source_system="joybuy",
            source_id="sel-offer-other",
            current_price="40.00",
        )
        Offer.objects.filter(pk=self.other_offer.pk).update(
            status=Offer.Status.ACTIVE, local_inventory=100, cost_price="30.00"
        )
        self.offer.refresh_from_db()
        self.other_offer.refresh_from_db()

        self.account, _ = BuyerAccount.objects.get_or_create(
            email="selected-items@joybuy.test",
            defaults={"status": BuyerAccount.Status.ACTIVE},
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

    # --- helpers ---

    def add(self, offer, quantity=1):
        context = resolve_cart_context(self.factory.get("/"))
        context.account = self.account
        add_item(context, offer_public_id=str(offer.public_id), quantity=quantity)
        return CartItem.objects.get(cart__account=self.account, offer=offer)

    def cart(self):
        return Cart.objects.get(account=self.account, status=Cart.Status.OPEN)

    def quote(self, cart_item_ids=..., address=None):
        payload = {"address_public_id": str((address or self.address).public_id)}
        if cart_item_ids is not ...:
            payload["cart_item_ids"] = cart_item_ids
        return self.client.post(
            reverse("checkout-quote"), data=json.dumps(payload), content_type="application/json"
        )

    def place(self, cart_item_ids=..., payment_method="CARD"):
        payload = {
            "address": {"public_id": str(self.address.public_id)},
            "payment_method": payment_method,
        }
        if cart_item_ids is not ...:
            payload["cart_item_ids"] = cart_item_ids
        return self.client.post(
            reverse("orders"), data=json.dumps(payload), content_type="application/json"
        )


class QuoteSelectionTests(SelectedItemsCheckoutTestBase):
    def test_quote_without_cart_item_ids_keeps_whole_cart(self):
        """回归：不传 cart_item_ids 仍然整车报价（旧调用不破）。"""

        self.add(self.offer)
        self.add(self.other_offer)
        response = self.quote()
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["subtotal"], "65.0000")
        self.assertEqual(data["total"], "65.0000")
        self.assertEqual(data["excluded_count"], 0)

    def test_quote_with_empty_ids_keeps_whole_cart(self):
        """契约：空数组 = 维持现状（整车）。"""

        self.add(self.offer)
        self.add(self.other_offer)
        response = self.quote(cart_item_ids=[])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["subtotal"], "65.0000")

    def test_quote_only_counts_selected_item(self):
        first = self.add(self.offer, quantity=2)
        self.add(self.other_offer)
        response = self.quote(cart_item_ids=[str(first.public_id)])
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["public_id"], str(first.public_id))
        self.assertEqual(data["items"][0]["quantity"], 2)
        # 只按勾选子集算金额。
        self.assertEqual(data["subtotal"], "50.0000")
        self.assertEqual(data["total"], "50.0000")
        self.assertEqual(data["excluded_count"], 1)

    def test_quote_rejects_foreign_cart_item_id(self):
        """别的买家的购物车条目 id 不属于本车 → 400 + 约定文案。"""

        self.add(self.offer)
        foreign_account = BuyerAccount.objects.create(
            email="selected-items-foreign@joybuy.test", status=BuyerAccount.Status.ACTIVE
        )
        foreign_cart = Cart.objects.create(account=foreign_account)
        foreign_item = CartItem.objects.create(
            cart=foreign_cart, offer=self.other_offer, quantity=1
        )
        response = self.quote(cart_item_ids=[str(foreign_item.public_id)])
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "CART_ITEM_INVALID")
        self.assertEqual(error["message"], "购物车条目不存在或已失效。")

    def test_quote_rejects_unknown_and_partial_invalid_ids(self):
        first = self.add(self.offer)
        self.add(self.other_offer)
        unknown = uuid.uuid4()
        response = self.quote(cart_item_ids=[str(first.public_id), str(unknown)])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "CART_ITEM_INVALID")

        garbage = self.quote(cart_item_ids=["not-a-uuid"])
        self.assertEqual(garbage.status_code, 400, garbage.content)
        self.assertEqual(garbage.json()["error"]["code"], "CART_ITEM_INVALID")

    def test_quote_rejects_non_list_cart_item_ids(self):
        self.add(self.offer)
        response = self.quote(cart_item_ids=str(self.offer.public_id))
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "BAD_REQUEST")


class OrderSelectionTests(SelectedItemsCheckoutTestBase):
    def test_order_only_selected_items_leaves_rest_in_cart(self):
        first = self.add(self.offer)
        second = self.add(self.other_offer, quantity=2)
        response = self.place(cart_item_ids=[str(first.public_id)])
        self.assertEqual(response.status_code, 201, response.content)
        order = Order.objects.get(public_id=response.json()["public_id"])

        self.assertEqual(order.items.count(), 1)
        self.assertEqual(order.items.get().offer_id, self.offer.pk)
        self.assertEqual(str(order.total), "25.0000")

        # 未勾选的条目留在原购物车，购物车仍是 OPEN。
        cart = self.cart()
        self.assertEqual(cart.status, Cart.Status.OPEN)
        remaining = list(cart.items.all())
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].public_id, second.public_id)
        self.assertEqual(remaining[0].quantity, 2)

    def test_order_all_selected_items_leaves_empty_open_cart(self):
        first = self.add(self.offer)
        response = self.place(cart_item_ids=[str(first.public_id)])
        self.assertEqual(response.status_code, 201, response.content)
        cart = self.cart()
        self.assertEqual(cart.status, Cart.Status.OPEN)
        self.assertFalse(cart.items.exists())

    def test_order_without_ids_still_takes_whole_cart(self):
        """回归：不传 cart_item_ids 仍整车下单并关闭购物车（旧行为）。"""

        self.add(self.offer)
        self.add(self.other_offer)
        response = self.place()
        self.assertEqual(response.status_code, 201, response.content)
        order = Order.objects.get(public_id=response.json()["public_id"])
        self.assertEqual(order.items.count(), 2)
        self.assertEqual(Cart.objects.get(account=self.account).status, Cart.Status.CHECKED_OUT)

    def test_order_rejects_foreign_cart_item_id(self):
        self.add(self.offer)
        foreign_account = BuyerAccount.objects.create(
            email="selected-items-foreign2@joybuy.test", status=BuyerAccount.Status.ACTIVE
        )
        foreign_cart = Cart.objects.create(account=foreign_account)
        foreign_item = CartItem.objects.create(
            cart=foreign_cart, offer=self.other_offer, quantity=1
        )
        response = self.place(cart_item_ids=[str(foreign_item.public_id)])
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "CART_ITEM_INVALID")
        self.assertEqual(error["message"], "购物车条目不存在或已失效。")
        self.assertFalse(Order.objects.exists())
        # 本车条目一件没少。
        self.assertEqual(self.cart().items.count(), 1)

    def test_multi_merchant_selected_items_split_suborders(self):
        first = self.add(self.offer, quantity=2)
        second = self.add(self.other_offer, quantity=2)
        response = self.place(cart_item_ids=[str(first.public_id), str(second.public_id)])
        self.assertEqual(response.status_code, 201, response.content)
        order = Order.objects.get(public_id=response.json()["public_id"])
        suborders = list(MerchantOrder.objects.filter(order=order))
        self.assertEqual(len(suborders), 2)
        by_merchant = {sub.merchant_id: sub for sub in suborders}
        self.assertEqual(str(by_merchant[self.merchant.pk].items_total), "50.0000")  # 25.00 × 2
        self.assertEqual(
            str(by_merchant[self.other_merchant.pk].items_total), "80.0000"
        )  # 40.00 × 2
        self.assertEqual(str(order.total), "130.0000")
        # 两件都已下单，购物车清空但仍 OPEN。
        self.assertFalse(self.cart().items.exists())
