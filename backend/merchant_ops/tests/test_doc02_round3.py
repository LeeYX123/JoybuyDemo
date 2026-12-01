"""迭代02 第 3 轮：一键下单任务（创建校验/到点执行/取消）+ 时区展示。"""

import json
from datetime import timedelta
from decimal import Decimal

from django.test import Client, TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_staff.models import PlatformRole, StaffAccount, StaffRoleAssignment
from catalog.models import Sku, Spu, SpuTranslation
from checkout.models import Address
from merchants.models import Merchant
from offers.models import Currency, Market, Offer
from orders.models import AutoOrderTask, MerchantOrder, Order


class AutoOrderBase(TestCase):
    def setUp(self):
        self.staff = StaffAccount.objects.create(
            email="r3-admin@joybuy.test", display_name="R3 Admin", status="ACTIVE"
        )
        self.staff.set_password("R3#Admin2026")
        self.staff.save()
        StaffRoleAssignment.objects.get_or_create(
            staff=self.staff, defaults={"role": PlatformRole.objects.get(code="platform_admin")}
        )
        from accounts_staff.services import create_staff_session

        token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="t", totp_verified=True
        )
        self.client = Client()
        self.client.cookies["joybuy_admin_session"] = token

        self.buyer = BuyerAccount.objects.create(
            email="r3-buyer@joybuy.test",
            password="x",
            status="ACTIVE",
            balance=Decimal("500.00"),
            purchase_whitelisted=True,
        )
        self.address = Address.objects.create(
            account=self.buyer,
            full_name="R3",
            phone="+447000000008",
            line1="1 Auto Street",
            city="London",
            postcode="SW1A 1AA",
        )
        self.shop = Merchant.objects.create(
            slug="r3-shop", display_name="R3 店", onboarding_status="ACTIVE"
        )
        self.currency, _ = Currency.objects.get_or_create(
            code="GBP", defaults={"name": "Pound", "symbol": "£"}
        )
        self.market, _ = Market.objects.get_or_create(
            code="G3",
            defaults={
                "name": "R3 Market",
                "default_locale": "en-GB",
                "time_zone": "UTC",
                "default_currency": self.currency,
            },
        )
        self.spu = Spu.objects.create(status=Spu.Status.ACTIVE)
        SpuTranslation.objects.create(spu=self.spu, locale="zh-CN", title="R3 定时商品")
        self.sku = Sku.objects.create(
            spu=self.spu,
            specification={"颜色": "黑"},
            specification_signature="r3",
        )
        self.offer = Offer.objects.create(
            merchant=self.shop,
            sku=self.sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            list_price=Decimal("20.00"),
            cost_price=Decimal("8.00"),
            local_inventory=50,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

    def _make_offer(
        self,
        *,
        merchant=None,
        spu=None,
        spec=None,
        signature="extra",
        title="迭代04 商品",
        price="20.00",
        inventory=50,
    ):
        """迭代04 M02 测试辅助：同店再建一个 SPU/SKU/Offer（默认独立 SPU）。"""

        if spu is None:
            spu = Spu.objects.create(status=Spu.Status.ACTIVE)
            SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        sku = Sku.objects.create(
            spu=spu,
            specification=spec or {"颜色": "黑"},
            specification_signature=signature,
        )
        return Offer.objects.create(
            merchant=merchant or self.shop,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal(price),
            list_price=Decimal(price),
            cost_price=Decimal("8.00"),
            local_inventory=inventory,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

    def _create(
        self,
        *,
        quantity=1,
        trigger_minutes=1,
        account=None,
        offer=None,
        balance=None,
        payment_method=None,
        items=None,
        recipient_name="张三",
        recipient_address="上海市浦东新区世纪大道 1 号",
    ):
        account = account or self.buyer
        offer = offer or self.offer
        if balance is not None:
            BuyerAccount.objects.filter(pk=account.pk).update(balance=Decimal(str(balance)))
            account.refresh_from_db()
        trigger = timezone.now() + timedelta(minutes=trigger_minutes)
        payload = {
            "account_id": str(account.public_id),
            "merchant_id": str(self.shop.public_id),
            "recipient_name": recipient_name,
            "recipient_address": recipient_address,
            "trigger_at": trigger.isoformat(),
        }
        # 迭代04 M02：items 优先（多商品多规格）；否则旧单条 offer_id + quantity。
        if items is not None:
            payload["items"] = items
        else:
            payload["offer_id"] = str(offer.public_id)
            payload["quantity"] = quantity
        # 2026-11-29：支付方式可选；None = 不传（走服务层默认余额支付）。
        if payment_method is not None:
            payload["payment_method"] = payment_method
        return self.client.post(
            "/api/v1/admin/auto-orders",
            data=json.dumps(payload),
            content_type="application/json",
        )


class AutoOrderCreateTests(AutoOrderBase):
    def test_create_task_allowed_when_balance_insufficient(self):
        # 2026-11-28 用户拍板「不扣除余额」：余额不足也能创建任务
        # （与 place_order 的 BALANCE 口径一致——只记录支付方式）。
        response = self._create(quantity=1, balance="5.00")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(AutoOrderTask.objects.exists())

    def test_create_rejects_non_whitelisted(self):
        BuyerAccount.objects.filter(pk=self.buyer.pk).update(purchase_whitelisted=False)
        response = self._create()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "ACCOUNT_NOT_WHITELISTED")

    def test_create_rejects_payment_disabled(self):
        # 2026-11-27 管理端编辑关闭支付权限：不能创建自动下单任务。
        BuyerAccount.objects.filter(pk=self.buyer.pk).update(payment_enabled=False)
        response = self._create()
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "PAYMENT_DISABLED")
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_create_rejects_invalid_offer(self):
        Offer.objects.filter(pk=self.offer.pk).update(status=Offer.Status.INACTIVE)
        response = self._create()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "OFFER_INVALID")
        self.assertIn("失效", response.json()["error"]["message"])

    def test_options_only_show_active_products(self):
        response = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}"
        )
        self.assertEqual(response.status_code, 200, response.content)
        items = response.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["offers"][0]["specification"], {"颜色": "黑"})

        # 平台下架后不再展示
        Spu.objects.filter(pk=self.spu.pk).update(status=Spu.Status.INACTIVE)
        response = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}"
        )
        self.assertEqual(response.json()["items"], [])

    def test_options_support_server_side_pagination(self):
        # 2026-11-28 向导【选商品】改版：卡片区服务端分页（不再 30 条截断）。
        for index in range(4):
            spu = Spu.objects.create(status=Spu.Status.ACTIVE)
            SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=f"分页商品 {index}")
            sku = Sku.objects.create(
                spu=spu, specification={"序号": str(index)}, specification_signature=f"pg{index}"
            )
            Offer.objects.create(
                merchant=self.shop,
                sku=sku,
                market=self.market,
                currency=self.currency,
                current_price=Decimal("10.00"),
                cost_price=Decimal("5.00"),
                local_inventory=10,
                status=Offer.Status.ACTIVE,
                listed_at=timezone.now(),
            )
        base = f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}&page_size=2"
        first = self.client.get(f"{base}&page=1").json()
        second = self.client.get(f"{base}&page=2").json()
        self.assertEqual(first["total"], 5)
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_next"])
        self.assertEqual(len(second["items"]), 2)
        self.assertTrue(second["has_next"])
        third = self.client.get(f"{base}&page=3").json()
        self.assertEqual(len(third["items"]), 1)
        self.assertFalse(third["has_next"])

    def test_options_q_filters_by_title_and_partial_uuid(self):
        # 搜索词与卡片列表共用同一数据源：标题与部分 UUID 都能命中。
        by_title = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}&q=定时商品"
        ).json()
        self.assertEqual(len(by_title["items"]), 1)
        prefix = str(self.spu.public_id)[:8]
        by_uuid = self.client.get(
            f"/api/v1/admin/auto-orders/options?merchant_id={self.shop.public_id}&q={prefix}"
        ).json()
        self.assertEqual(len(by_uuid["items"]), 1)
        self.assertEqual(by_uuid["items"][0]["id"], str(self.spu.public_id))


class AutoOrderPaymentMethodTests(AutoOrderBase):
    """2026-11-29：一键下单新增支付方式（默认余额，可选购物端支持的支付方式）。"""

    def test_create_defaults_to_balance_when_omitted(self):
        # 旧调用方不传 payment_method 时不炸，落库为 BALANCE（与改造前行为一致）。
        response = self._create()
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        self.assertEqual(task.payment_method, "BALANCE")
        self.assertEqual(response.json()["task"]["payment_method"], "BALANCE")
        self.assertEqual(response.json()["task"]["payment_method_label"], "余额支付")

    def test_create_persists_selected_payment_method(self):
        response = self._create(payment_method="PAYPAL")
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        self.assertEqual(task.payment_method, "PAYPAL")
        body = response.json()["task"]
        self.assertEqual(body["payment_method"], "PAYPAL")
        self.assertEqual(body["payment_method_label"], "PayPal")
        self.assertEqual(body["payment_method_label_en"], "PayPal")

    def test_create_rejects_invalid_payment_method(self):
        response = self._create(payment_method="BITCOIN")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "PAYMENT_METHOD_INVALID")
        self.assertIn("支付方式", response.json()["error"]["message"])
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_create_accepts_card_brand(self):
        response = self._create(payment_method="unionpay")
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        # 小写也归一化为枚举大写值。
        self.assertEqual(task.payment_method, "UNIONPAY")
        self.assertEqual(response.json()["task"]["payment_method_label"], "银联")

    def test_list_and_detail_payload_carry_payment_method(self):
        self._create(payment_method="KLARNA")
        listing = self.client.get("/api/v1/admin/auto-orders?status=ALL").json()
        row = listing["items"][0]
        self.assertEqual(row["payment_method"], "KLARNA")
        self.assertEqual(row["payment_method_label"], "Klarna")
        self.assertEqual(row["payment_method_label_en"], "Klarna")

    def test_executed_order_uses_task_payment_method(self):
        # 覆盖 BALANCE / VISA / PAYPAL / KLARNA 四个代表值：
        # 到点执行生成的订单与商家子单都记录任务所选支付方式。
        from orders.auto_order_services import execute_due_auto_orders

        for method in ("BALANCE", "VISA", "PAYPAL", "KLARNA"):
            AutoOrderTask.objects.all().delete()
            task = AutoOrderTask.objects.create(
                account=self.buyer,
                merchant=self.shop,
                offer=self.offer,
                recipient_name="张三",
                recipient_address="上海市浦东新区世纪大道 1 号",
                product_title="R3 定时商品",
                specification={"颜色": "黑"},
                quantity=1,
                unit_price=Decimal("20.00"),
                payment_method=method,
                trigger_at=timezone.now() - timedelta(minutes=1),
            )
            result = execute_due_auto_orders()
            self.assertEqual(result["executed"], 1, method)
            task.refresh_from_db()
            self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED, method)
            order = Order.objects.get(auto_order_tasks=task)
            self.assertEqual(order.payment_method, method)
            sub = MerchantOrder.objects.get(order=order)
            self.assertEqual(sub.payment_method, method)
            # 余额支付仍不校验/不扣款（2026-11-28 口径不变）。
            self.buyer.refresh_from_db()
            self.assertEqual(self.buyer.balance, Decimal("500.00"))


class AutoOrderExecuteTests(AutoOrderBase):
    def test_due_task_places_order_without_deducting_balance(self):
        trigger = timezone.now() - timedelta(minutes=1)
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            product_title="R3 定时商品",
            specification={"颜色": "黑"},
            quantity=2,
            unit_price=Decimal("20.00"),
            trigger_at=trigger,
        )
        from orders.auto_order_services import execute_due_auto_orders

        result = execute_due_auto_orders()
        self.assertEqual(result["executed"], 1)
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED)
        self.assertIsNotNone(task.executed_order)
        # 2026-11-28 用户拍板「不扣除余额」：执行后买家余额不变。
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.balance, Decimal("500.00"))
        # 商家端正常生成待处理子单
        self.assertTrue(
            MerchantOrder.objects.filter(order=task.executed_order, merchant=self.shop).exists()
        )

    def test_task_fails_when_offer_invalid_at_trigger(self):
        trigger = timezone.now() - timedelta(minutes=1)
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            quantity=1,
            trigger_at=trigger,
        )
        Offer.objects.filter(pk=self.offer.pk).update(status=Offer.Status.INACTIVE)
        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.FAILED)
        self.assertIn("失效", task.failure_reason)

    def test_task_executes_when_balance_insufficient(self):
        # 2026-11-28 用户拍板「不扣除余额」：余额不足不再让任务失败。
        trigger = timezone.now() - timedelta(minutes=1)
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            quantity=1,
            trigger_at=trigger,
        )
        BuyerAccount.objects.filter(pk=self.buyer.pk).update(balance=Decimal("1.00"))
        from orders.auto_order_services import execute_due_auto_orders

        result = execute_due_auto_orders()
        self.assertEqual(result["executed"], 1)
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED)
        self.assertTrue(Order.objects.filter(auto_order_tasks=task).exists())
        self.buyer.refresh_from_db()
        self.assertEqual(self.buyer.balance, Decimal("1.00"))

    def test_task_fails_when_payment_disabled_at_trigger(self):
        trigger = timezone.now() - timedelta(minutes=1)
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            quantity=1,
            trigger_at=trigger,
        )
        BuyerAccount.objects.filter(pk=self.buyer.pk).update(payment_enabled=False)
        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.FAILED)
        self.assertIn("支付权限", task.failure_reason)
        self.assertFalse(Order.objects.filter(auto_order_tasks=task).exists())

    def test_task_fails_when_recipient_missing(self):
        # 迭代04 M01：收件人是创建时快照，缺失时失败原因必须识别为
        # 「收件人为空」，不再回落到买家地址簿。
        trigger = timezone.now() - timedelta(minutes=1)
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            quantity=1,
            trigger_at=trigger,
        )
        Address.objects.all().delete()
        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.FAILED)
        self.assertIn("收件人为空", task.failure_reason)
        self.assertIn("地址", task.failure_reason)
        self.assertFalse(Order.objects.filter(auto_order_tasks=task).exists())

    def test_cancel_pending_task(self):
        task = AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            quantity=1,
            trigger_at=timezone.now() + timedelta(hours=1),
        )
        response = self.client.post(
            f"/api/v1/admin/auto-orders/{task.public_id}/actions",
            data=json.dumps({"action": "cancel"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.CANCELED)

    def test_future_task_not_executed_early(self):
        AutoOrderTask.objects.create(
            account=self.buyer,
            merchant=self.shop,
            offer=self.offer,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
            quantity=1,
            trigger_at=timezone.now() + timedelta(hours=1),
        )
        from orders.auto_order_services import execute_due_auto_orders

        result = execute_due_auto_orders()
        self.assertEqual(result["executed"], 0)


class AutoOrderRecipientTests(AutoOrderBase):
    """迭代04 M01：收件人两个输入框手填，下单快照不写地址簿。"""

    def test_recipient_snapshot_lands_on_order_and_address_book_unchanged(self):
        before = Address.objects.filter(account=self.buyer).count()
        response = self._create(
            trigger_minutes=-0.5,
            recipient_name="张三",
            recipient_address="上海市浦东新区世纪大道 1 号",
        )
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        self.assertEqual(task.recipient_name, "张三")

        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED)
        order = Order.objects.get(auto_order_tasks=task)
        self.assertEqual(order.shipping_address["full_name"], "张三")
        self.assertEqual(
            order.shipping_address["line1"], "上海市浦东新区世纪大道 1 号"
        )
        # GWT：该买家的地址簿条目数不变（不得写 Address 表）。
        self.assertEqual(Address.objects.filter(account=self.buyer).count(), before)

    def test_create_rejects_blank_recipient_name(self):
        response = self._create(recipient_name="   ")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "RECIPIENT_NAME_REQUIRED")
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_create_rejects_blank_recipient_address(self):
        response = self._create(recipient_address="  ")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "RECIPIENT_ADDRESS_REQUIRED")
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_create_accepts_any_recipient_characters(self):
        """A-03（2026-12-02 拍板）：姓名/地址不限字符集——纯符号/纯数字都能提交。"""

        for name, address in (
            ("---", "###"),
            ("***", "***"),
            ("12345", "67890"),
            ("!!!@@@", "···"),
        ):
            response = self._create(recipient_name=name, recipient_address=address)
            self.assertEqual(response.status_code, 201, (name, address, response.content))
            task = AutoOrderTask.objects.order_by("-pk").first()
            self.assertEqual(task.recipient_name, name)
            self.assertEqual(task.recipient_address, address)
            AutoOrderTask.objects.all().delete()

    def test_create_recipient_length_uses_existing_limits(self):
        """A-03：字符集放开，但长度沿用既有上限（姓名 60 / 地址 255）。"""

        ok = self._create(recipient_name="名" * 60, recipient_address="址" * 255)
        self.assertEqual(ok.status_code, 201, ok.content)

        too_long = self._create(recipient_name="名" * 61)
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json()["error"]["code"], "RECIPIENT_NAME_INVALID")
        self.assertIn("60", too_long.json()["error"]["message"])

        too_long_address = self._create(recipient_address="址" * 256)
        self.assertEqual(too_long_address.status_code, 400)
        self.assertEqual(
            too_long_address.json()["error"]["code"], "RECIPIENT_ADDRESS_INVALID"
        )
        self.assertIn("255", too_long_address.json()["error"]["message"])

    def test_detail_payload_echoes_recipient_snapshot(self):
        self._create(recipient_name="李四", recipient_address="北京市朝阳区建国路 8 号")
        task = AutoOrderTask.objects.get()
        task_items = list(task.items.all())
        self.assertEqual(len(task_items), 1)

        row = self.client.get("/api/v1/admin/auto-orders?status=ALL").json()["items"][0]
        self.assertEqual(row["recipient_name"], "李四")
        self.assertEqual(row["recipient_address"], "北京市朝阳区建国路 8 号")
        self.assertEqual(row["item_count"], 1)
        self.assertEqual(row["items"][0]["quantity"], 1)


class AutoOrderMultiItemTests(AutoOrderBase):
    """迭代04 M02：多商品多规格、各规格独立数量。"""

    def test_two_items_create_one_order_with_two_lines(self):
        offer_b = self._make_offer(
            signature="item-b", spec={"颜色": "白"}, title="商品 B", price="15.00"
        )
        response = self._create(
            trigger_minutes=-0.5,
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(offer_b.public_id), "quantity": 2},
            ],
        )
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        self.assertEqual(task.items.count(), 2)

        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED)
        orders = Order.objects.filter(auto_order_tasks=task)
        self.assertEqual(orders.count(), 1)
        order = orders.get()
        self.assertEqual(order.items.count(), 2)
        quantities = {item.offer_id: item.quantity for item in order.items.all()}
        self.assertEqual(quantities, {self.offer.pk: 1, offer_b.pk: 2})

    def test_same_spu_two_specs_resolve_to_each_offer(self):
        offer_white = self._make_offer(
            spu=self.spu,
            spec={"颜色": "白"},
            signature="same-spu-white",
            inventory=10,
        )
        response = self._create(
            trigger_minutes=-0.5,
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(offer_white.public_id), "quantity": 1},
            ],
        )
        self.assertEqual(response.status_code, 201, response.content)

        from orders.auto_order_services import execute_due_auto_orders

        execute_due_auto_orders()
        task = AutoOrderTask.objects.get()
        task.refresh_from_db()
        self.assertEqual(task.status, AutoOrderTask.Status.EXECUTED)
        order = Order.objects.get(auto_order_tasks=task)
        self.assertEqual(
            {item.offer_id for item in order.items.all()},
            {self.offer.pk, offer_white.pk},
        )
        self.assertEqual(
            sorted(
                tuple(sorted(item.specification.items()))
                for item in task.items.all()
            ),
            sorted([(("颜色", "黑"),), (("颜色", "白"),)]),
        )

    def test_inventory_shortage_does_not_block_task(self):
        """G-02（2026-12-02 拍板）：库存不拦截——库存 1 也能下 2 件，任务照常创建。"""

        offer_low = self._make_offer(
            signature="low-stock", spec={"颜色": "灰"}, title="缺货商品", inventory=1
        )
        response = self._create(
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(offer_low.public_id), "quantity": 2},
            ]
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(AutoOrderTask.objects.exists())
        offer_low.refresh_from_db()
        # 库存不再被扣减（下单/任务触发都不动它）。
        self.assertEqual(offer_low.local_inventory, 1)

    def test_cross_merchant_items_rejected(self):
        other_shop = Merchant.objects.create(
            slug="r3-shop-b", display_name="R3 店 B", onboarding_status="ACTIVE"
        )
        other_offer = self._make_offer(
            merchant=other_shop, signature="other-shop", title="别家商品"
        )
        response = self._create(
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(other_offer.public_id), "quantity": 1},
            ]
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "MERCHANT_MISMATCH")
        self.assertEqual(error["message"], "一键下单任务只能包含同一商家的商品")
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_duplicate_offer_quantities_accumulate(self):
        response = self._create(
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(self.offer.public_id), "quantity": 2},
            ]
        )
        self.assertEqual(response.status_code, 201, response.content)
        task = AutoOrderTask.objects.get()
        self.assertEqual(task.items.count(), 1)
        self.assertEqual(task.items.get().quantity, 3)

    def test_quantity_over_cap_rejected(self):
        response = self._create(
            items=[{"offer_id": str(self.offer.public_id), "quantity": 100}]
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "QUANTITY_INVALID")
        self.assertFalse(AutoOrderTask.objects.exists())

    def test_payload_shows_item_subtotals_and_task_total(self):
        offer_b = self._make_offer(signature="total-b", price="15.00")
        self._create(
            items=[
                {"offer_id": str(self.offer.public_id), "quantity": 1},
                {"offer_id": str(offer_b.public_id), "quantity": 2},
            ]
        )
        row = self.client.get("/api/v1/admin/auto-orders?status=ALL").json()["items"][0]
        self.assertEqual(row["item_count"], 2)
        self.assertEqual(row["quantity_total"], 3)
        self.assertEqual([item["subtotal"] for item in row["items"]], ["20.00", "30.00"])
        self.assertEqual(row["total"], "50.00")


class TimezoneDisplayTests(TestCase):
    """2026-12-01 用户口径：全平台统一平台时区，请求头 X-Client-Timezone 被忽略。"""

    def test_iso_ignores_client_timezone_header(self):
        from datetime import datetime
        from datetime import timezone as dt_timezone

        from common.client_timezone import set_client_timezone
        from merchant_ops.api_utils import iso

        # 7 月是 BST（UTC+1），能区分「平台时区」与「UTC」。
        value = datetime(2026, 7, 7, 12, 0, 0, tzinfo=dt_timezone.utc)

        set_client_timezone(None)
        default = iso(value)
        set_client_timezone("Asia/Shanghai")
        shanghai = iso(value)
        set_client_timezone("America/New_York")
        new_york = iso(value)
        set_client_timezone(None)

        # 三种「客户端时区」下输出必须完全一致。
        self.assertEqual(default, shanghai)
        self.assertEqual(default, new_york)
        # 平台时区 Europe/London 夏令时 = UTC+1。
        self.assertIn("+01:00", default)
        self.assertIn("13:00", default)
        self.assertNotIn("+08:00", default)
        self.assertNotIn("-05:00", default)

    def test_iso_uses_platform_timezone_in_winter(self):
        from datetime import datetime
        from datetime import timezone as dt_timezone

        from merchant_ops.api_utils import iso

        # 12 月是 GMT（UTC+0），offset 为 +00:00。
        self.assertEqual(
            iso(datetime(2026, 12, 1, 8, 2, 9, 587122, tzinfo=dt_timezone.utc)),
            "2026-12-01T08:02:09.587122+00:00",
        )
