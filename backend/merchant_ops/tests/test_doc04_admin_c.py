"""文档 04 管理端 C 组（M04 / M05 / M06）的针对性测试。

覆盖：
- M04 入驻申请待审计数（轻量 COUNT 端点 + 只数 PENDING + 审核后递减 + 权限）；
- M05 折扣必填（0 < 值 ≤ 100）在「入驻申请审核」「商家列表审核」「编辑商家」三处
  同一口径；存量 NULL 商家标【待补折扣】、可按筛选取出、新增上架被拦；
- M06 封店四点：改天数即时封店、封店可发货不可上架、购物端仍可见可下单、
  定时任务只封不解封（R02）。
"""

import json
from datetime import timedelta
from decimal import Decimal

from django.test import RequestFactory, TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_staff.models import (
    PlatformPermission,
    PlatformRole,
    StaffAccount,
    StaffRoleAssignment,
)
from accounts_staff.services import create_staff_session
from cart.models import Cart
from cart.services import add_item, resolve_cart_context, serialize_cart
from catalog.models import LocalCategory, Spu, SpuTranslation
from checkout.models import Address
from merchant_ops.listing_services import list_spu_for_merchant
from merchant_ops.services import ship_merchant_order
from merchants.models import Merchant, MerchantApplication, MerchantMembership, MerchantRole
from merchants.services import auto_suspend_overdue_merchants, set_merchant_suspension
from offers.models import Currency, Market, Offer
from orders.models import MerchantOrder, Order
from orders.order_services import place_order

ADMIN_PERMISSIONS = ("merchants.manage", "catalog.pool.manage", "catalog.listings.manage")


class AdminLoginMixin:
    def _login_admin(self, permissions=ADMIN_PERMISSIONS, email="doc04c-admin@joybuy.test"):
        role, _ = PlatformRole.objects.update_or_create(
            code="role-doc04c", defaults={"name": "Doc04 C role", "is_system": False}
        )
        perms = [
            PlatformPermission.objects.get_or_create(code=code, defaults={"name": code})[0]
            for code in permissions
        ]
        role.permissions.set(perms)
        staff, _ = StaffAccount.objects.get_or_create(
            email=email,
            defaults={
                "display_name": "C 组管理员",
                "password": "x",
                "status": StaffAccount.Status.ACTIVE,
            },
        )
        staff.set_password("Doc04C#2026pass")
        staff.save()
        StaffRoleAssignment.objects.get_or_create(staff=staff, role=role)
        token, _session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token
        return staff

    def post_json(self, path, payload=None):
        return self.client.post(
            path, data=json.dumps(payload or {}), content_type="application/json"
        )

    def patch_json(self, path, payload=None):
        return self.client.patch(
            path, data=json.dumps(payload or {}), content_type="application/json"
        )


class Doc04CBase(AdminLoginMixin, TestCase):
    def setUp(self):
        self.currency = Currency.objects.get(code="GBP")
        self.market = Market.objects.get(code="GB")
        self.category = LocalCategory.objects.create(
            name="Kitchen", name_en="Kitchen", name_zh="厨房", slug="kitchen", path="kitchen"
        )
        self.merchant = Merchant.objects.create(
            slug="doc04c-shop",
            display_name="C组测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MDOC04C01",
            discount_rate=Decimal("20.00"),
            activity_discount_rate=Decimal("30.00"),
            ban_after_days=4,
        )
        self.staff = self._login_admin()

    # ---- 造数据 ----
    def make_spu(self, *, price="100.00", is_activity=False, sku_count=1):
        spu = Spu.objects.create(
            local_category=self.category,
            merchant_category=Spu.MerchantCategory.HOME,
            status=Spu.Status.ACTIVE,
            retail_price=Decimal(price),
            is_activity=is_activity,
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="C组测试商品")
        for index in range(sku_count):
            spu.skus.create(
                specification={"Colour": f"颜色{index}"},
                specification_signature=f"colour-{index}",
            )
        return spu

    def make_buyer_with_pending_order(self, *, days_ago=3, merchant=None):
        merchant = merchant or self.merchant
        buyer, _ = BuyerAccount.objects.get_or_create(
            email=f"doc04c-buyer-{days_ago}@joybuy.test",
            defaults={"status": BuyerAccount.Status.ACTIVE, "password": "x"},
        )
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal("100.00"),
            shipping_cost=Decimal("0"),
            total=Decimal("100.00"),
            status=Order.Status.PAID,
            payment_expires_at=timezone.now() + timedelta(hours=1),
        )
        suborder = MerchantOrder.objects.create(
            order=order,
            merchant=merchant,
            currency=self.currency.code,
            items_total=Decimal("100.00"),
            cost_total=Decimal("80.00"),
        )
        MerchantOrder.objects.filter(pk=suborder.pk).update(
            created_at=timezone.now() - timedelta(days=days_ago)
        )
        suborder.refresh_from_db()
        return suborder

    def make_application(self, email, *, status=MerchantApplication.Status.PENDING):
        buyer, _ = BuyerAccount.objects.get_or_create(
            email=email, defaults={"status": BuyerAccount.Status.ACTIVE, "password": "x"}
        )
        return MerchantApplication.objects.create(
            buyer=buyer,
            user_name="申请人",
            shop_name=f"店铺-{email}",
            phone="+447700900123",
            status=status,
        )


# ---------------------------------------------------------------------------
# M04 入驻申请待审计数徽标
# ---------------------------------------------------------------------------


class MerchantApplicationBadgeTests(Doc04CBase):
    def test_counts_only_pending(self):
        self.make_application("m04-a@joybuy.test")
        self.make_application("m04-b@joybuy.test")
        self.make_application("m04-c@joybuy.test", status=MerchantApplication.Status.APPROVED)
        self.make_application("m04-d@joybuy.test", status=MerchantApplication.Status.REJECTED)

        response = self.client.get("/api/v1/admin/merchant-applications/counts")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"pending": 2})

    def test_count_decrements_after_review(self):
        first = self.make_application("m04-e@joybuy.test")
        self.make_application("m04-f@joybuy.test")
        self.assertEqual(
            self.client.get("/api/v1/admin/merchant-applications/counts").json()["pending"], 2
        )

        approved = self.post_json(
            "/api/v1/admin/merchant-applications/actions",
            {
                "application_id": str(first.pk),
                "action": "approve",
                "require_deposit": False,
                "ban_after_days": 4,
                "discount_rate": "20",
                "activity_discount_rate": "30",
            },
        )
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(
            self.client.get("/api/v1/admin/merchant-applications/counts").json()["pending"], 1
        )

    def test_count_requires_permission(self):
        self._login_admin(permissions=(), email="doc04c-nobody@joybuy.test")
        response = self.client.get("/api/v1/admin/merchant-applications/counts")
        self.assertEqual(response.status_code, 403)


# ---------------------------------------------------------------------------
# M05 折扣必填（0 < 值 ≤ 100）：审核 + 编辑 + 存量 NULL 拦截上架
# ---------------------------------------------------------------------------


class DiscountRequiredTests(Doc04CBase):
    def _approve_payload(self, application, **overrides):
        payload = {
            "application_id": str(application.pk),
            "action": "approve",
            "require_deposit": False,
            "ban_after_days": 4,
            "discount_rate": "20",
            "activity_discount_rate": "30",
        }
        payload.update(overrides)
        return payload

    def test_approve_rejects_invalid_discounts(self):
        """ "留空 / 0 / 负数 / 超 100 / 三位小数" 全部拦截，申请保持 PENDING。"""
        cases = (
            ({"discount_rate": ""}, "DISCOUNT_REQUIRED"),
            ({"discount_rate": None}, "DISCOUNT_REQUIRED"),
            ({"discount_rate": "0"}, "DISCOUNT_NOT_POSITIVE"),
            ({"discount_rate": "-5"}, "DISCOUNT_NOT_POSITIVE"),
            ({"discount_rate": "120"}, "DISCOUNT_OUT_OF_RANGE"),
            ({"discount_rate": "20.123"}, "DISCOUNT_PRECISION"),
            ({"activity_discount_rate": ""}, "DISCOUNT_REQUIRED"),
            ({"activity_discount_rate": "0"}, "DISCOUNT_NOT_POSITIVE"),
        )
        for index, (override, code) in enumerate(cases):
            application = self.make_application(f"m05-invalid-{index}@joybuy.test")
            response = self.post_json(
                "/api/v1/admin/merchant-applications/actions",
                self._approve_payload(application, **override),
            )
            self.assertEqual(response.status_code, 400, (override, response.content))
            self.assertEqual(response.json()["error"]["code"], code, override)
            application.refresh_from_db()
            self.assertEqual(application.status, MerchantApplication.Status.PENDING)
            self.assertIsNone(application.merchant)

    def test_approve_persists_discounts_and_cost_follows(self):
        application = self.make_application("m05-ok@joybuy.test")
        response = self.post_json(
            "/api/v1/admin/merchant-applications/actions", self._approve_payload(application)
        )
        self.assertEqual(response.status_code, 200, response.content)
        application.refresh_from_db()
        merchant = application.merchant
        self.assertEqual(merchant.discount_rate, Decimal("20.00"))
        self.assertEqual(merchant.activity_discount_rate, Decimal("30.00"))

        # 折扣 20 → 成本 = 零售 × 80%；活动商品用活动折扣 30 → 零售 × 70%。
        spu = self.make_spu(price="100.00")
        list_spu_for_merchant(merchant, spu)
        offer = Offer.objects.get(merchant=merchant, sku=spu.skus.first())
        self.assertEqual(offer.cost_price, Decimal("80.00"))

        active_spu = self.make_spu(price="100.00", is_activity=True)
        list_spu_for_merchant(merchant, active_spu)
        active_offer = Offer.objects.get(merchant=merchant, sku=active_spu.skus.first())
        self.assertEqual(active_offer.cost_price, Decimal("70.00"))

    def test_approve_tiny_discount_001(self):
        """折扣 0.01 → 成本 = ceil(零售价 × 99.99%)。"""
        application = self.make_application("m05-tiny@joybuy.test")
        response = self.post_json(
            "/api/v1/admin/merchant-applications/actions",
            self._approve_payload(application, discount_rate="0.01", activity_discount_rate="0.01"),
        )
        self.assertEqual(response.status_code, 200, response.content)
        application.refresh_from_db()
        self.assertEqual(application.merchant.discount_rate, Decimal("0.01"))

        spu = self.make_spu(price="100.00")
        list_spu_for_merchant(application.merchant, spu)
        offer = Offer.objects.get(merchant=application.merchant, sku=spu.skus.first())
        self.assertEqual(offer.cost_price, Decimal("99.99"))  # 100 × 99.99%

        spu2 = self.make_spu(price="200.00")
        list_spu_for_merchant(application.merchant, spu2)
        offer2 = Offer.objects.get(merchant=application.merchant, sku=spu2.skus.first())
        self.assertEqual(offer2.cost_price, Decimal("199.98"))  # ceil(199.98) = 199.98

    def test_merchant_list_review_requires_discounts(self):
        """商家列表「审核」（PENDING_REVIEW 商家）同样必填折扣。"""
        merchant = Merchant.objects.create(slug="m05-review-shop", display_name="待审店铺")
        url = f"/api/v1/admin/merchants/{merchant.public_id}/actions"
        response = self.post_json(url, {"action": "review", "approved": True})
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "DISCOUNT_REQUIRED")
        merchant.refresh_from_db()
        self.assertEqual(merchant.onboarding_status, Merchant.OnboardingStatus.DRAFT)

        ok = self.post_json(
            url,
            {
                "action": "review",
                "approved": True,
                "discount_rate": "22.50",
                "activity_discount_rate": "35.00",
            },
        )
        self.assertEqual(ok.status_code, 200, ok.content)
        merchant.refresh_from_db()
        self.assertEqual(merchant.discount_rate, Decimal("22.50"))
        self.assertEqual(merchant.activity_discount_rate, Decimal("35.00"))

    def test_edit_merchant_discount_is_required_and_ranged(self):
        url = f"/api/v1/admin/merchants/{self.merchant.public_id}"
        for override, code in (
            ({"discount_rate": ""}, "DISCOUNT_REQUIRED"),
            ({"activity_discount_rate": ""}, "DISCOUNT_REQUIRED"),
            ({"discount_rate": "0"}, "DISCOUNT_NOT_POSITIVE"),
            ({"discount_rate": "-1"}, "DISCOUNT_NOT_POSITIVE"),
            ({"discount_rate": "100.01"}, "DISCOUNT_OUT_OF_RANGE"),
        ):
            response = self.patch_json(url, override)
            self.assertEqual(response.status_code, 400, (override, response.content))
            self.assertEqual(response.json()["error"]["code"], code, override)

        # 100 允许（文档 04 遗留 6：本组按 0 < 值 ≤ 100 实现，不收窄到 99.99）。
        ok = self.patch_json(url, {"discount_rate": "100", "activity_discount_rate": "100"})
        self.assertEqual(ok.status_code, 200, ok.content)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.discount_rate, Decimal("100.00"))

    def test_null_discount_merchant_is_flagged_and_filterable(self):
        spu = self.make_spu(price="100.00")
        null_merchant = Merchant.objects.create(
            slug="m05-null-shop",
            display_name="待补折扣店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
        )
        list_row = next(
            item
            for item in self.client.get("/api/v1/admin/merchants").json()["items"]
            if item["id"] == str(null_merchant.public_id)
        )
        self.assertTrue(list_row["discount_pending"])

        filtered = self.client.get("/api/v1/admin/merchants?discount=missing").json()["items"]
        self.assertEqual([item["id"] for item in filtered], [str(null_merchant.public_id)])

        # 未补录折扣的商家上架被拒（服务层与接口层同一 guard）。
        from accounts_staff.api_exceptions import StaffApiError

        with self.assertRaises(StaffApiError) as raised:
            list_spu_for_merchant(null_merchant, spu)
        self.assertEqual(raised.exception.business_code, "MERCHANT_DISCOUNT_REQUIRED")

        # 商品池 publish 同样不激活该商家的报价。
        sku = spu.skus.first()
        offer = Offer.objects.create(
            merchant=null_merchant,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("100.00"),
            status=Offer.Status.DRAFT,
        )
        response = self.post_json(
            f"/api/v1/admin/products/{spu.public_id}/actions", {"action": "publish"}
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_DISCOUNT_REQUIRED")
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.Status.DRAFT)

        # 补录折扣后即可上架。
        Merchant.objects.filter(pk=null_merchant.pk).update(
            discount_rate=Decimal("20.00"), activity_discount_rate=Decimal("20.00")
        )
        null_merchant.refresh_from_db()
        listed, _skipped = list_spu_for_merchant(null_merchant, spu)
        self.assertEqual(len(listed), 1)


# ---------------------------------------------------------------------------
# M06 封店四点 + R02
# ---------------------------------------------------------------------------


class SuspensionTests(Doc04CBase):
    def test_save_ban_days_suspends_immediately(self):
        """GWT：超 2 天未发货的商家把天数 3 改 1 并保存 → 立即封店。"""
        self.merchant.ban_after_days = 3
        self.merchant.save(update_fields=["ban_after_days"])
        self.make_buyer_with_pending_order(days_ago=2)

        response = self.patch_json(
            f"/api/v1/admin/merchants/{self.merchant.public_id}",
            {"ban_after_days": 1, "confirm_suspend": True},
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()["merchant"]
        self.assertTrue(body["auto_suspended"])
        self.assertEqual(body["suspended_count"], 1)
        self.assertEqual(body["status"], Merchant.OnboardingStatus.SUSPENDED)
        self.assertIn("自动封店", body["suspend_reason"])

    def test_save_same_days_also_triggers_judgement(self):
        """保存天数即触发一次判定（不必改小）；未命中则保持接单中。"""
        self.make_buyer_with_pending_order(days_ago=2)
        response = self.patch_json(
            f"/api/v1/admin/merchants/{self.merchant.public_id}", {"ban_after_days": 4}
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["merchant"]["auto_suspended"])
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.ACTIVE)

    def test_suspended_cannot_ship_but_cannot_add_listings(self):
        self.make_buyer_with_pending_order(days_ago=1)
        Merchant.objects.filter(pk=self.merchant.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
            suspend_reason="测试封店",
            wallet_balance=Decimal("1000.00"),
        )
        self.merchant.refresh_from_db()
        suborder = MerchantOrder.objects.get(merchant=self.merchant)

        # 05 S2-02（推翻 04 M06-2）：封店后**不能**发货，余额充足也不行，提示原文照用。
        from merchant_ops.services import MerchantOpsError

        with self.assertRaises(MerchantOpsError) as raised:
            ship_merchant_order(suborder, actor=self.staff)
        self.assertEqual(raised.exception.code, "MERCHANT_SUSPENDED")
        self.assertEqual(
            raised.exception.message, "您当前店铺状态是已封店，无法发货，如需发货请联系客服。"
        )
        suborder.refresh_from_db()
        self.assertEqual(suborder.status, MerchantOrder.Status.PENDING)

        spu = self.make_spu(price="100.00")
        from accounts_staff.api_exceptions import StaffApiError

        with self.assertRaises(StaffApiError) as raised:
            list_spu_for_merchant(self.merchant, spu)
        self.assertEqual(raised.exception.business_code, "MERCHANT_SUSPENDED")
        self.assertIn("店铺已封店，请联系平台", str(raised.exception.detail))

        # 管理端「代上架」同一函数：同样拒绝。
        response = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_SUSPENDED")
        self.assertFalse(Offer.objects.filter(merchant=self.merchant, sku__spu=spu).exists())

    def test_suspended_publish_does_not_activate_offers(self):
        Merchant.objects.filter(pk=self.merchant.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED
        )
        spu = self.make_spu(price="100.00")
        offer = Offer.objects.create(
            merchant=self.merchant,
            sku=spu.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("100.00"),
            status=Offer.Status.DRAFT,
        )
        response = self.post_json(
            f"/api/v1/admin/products/{spu.public_id}/actions", {"action": "publish"}
        )
        self.assertEqual(response.status_code, 400, response.content)
        offer.refresh_from_db()
        self.assertEqual(offer.status, Offer.Status.DRAFT)

    def test_suspended_shop_still_visible_and_buyable(self):
        spu = self.make_spu(price="100.00")
        offer = Offer.objects.create(
            merchant=self.merchant,
            sku=spu.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("100.00"),
            cost_price=Decimal("80.00"),
            local_inventory=10,
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
        Merchant.objects.filter(pk=self.merchant.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED
        )
        self.merchant.refresh_from_db()

        # 店铺页仍可打开。
        detail = self.client.get(f"/api/v1/merchants/{self.merchant.slug}")
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["merchant"]["status"], Merchant.OnboardingStatus.SUSPENDED)

        # 商家仍可被搜到。
        search = self.client.get("/api/v1/merchants/search?q=C组测试店")
        self.assertEqual(search.status_code, 200)
        self.assertIn(
            self.merchant.slug,
            [item.get("slug") for item in search.json()["items"]],
        )

        # 下单单成功（不出现「店铺不可用」）。
        buyer, _ = BuyerAccount.objects.get_or_create(
            email="m06-buyer@joybuy.test",
            defaults={"status": BuyerAccount.Status.ACTIVE, "password": "x"},
        )
        address = Address.objects.create(
            account=buyer,
            full_name="Test Buyer",
            phone="+447000000000",
            line1="1 High Street",
            city="London",
            postcode="SW1A 1AA",
        )
        factory = RequestFactory()
        context = resolve_cart_context(factory.get("/"))
        context.account = buyer
        add_item(context, offer_public_id=str(offer.public_id), quantity=1)
        snapshot = serialize_cart(Cart.objects.get(account=buyer, status=Cart.Status.OPEN))
        order = place_order(
            account=buyer,
            cart_snapshot=snapshot,
            address_snapshot={"public_id": str(address.public_id)},
            payment_method="CARD",
        )
        self.assertEqual(order.status, Order.Status.PAID)
        self.assertTrue(MerchantOrder.objects.filter(order=order, merchant=self.merchant).exists())

    def test_sweep_suspends_with_reason_and_never_unsuspends(self):
        """R02：超期未发货 → 自动封店（原因含「自动封店」）；发货后跑任务不得解封。"""
        suborder = self.make_buyer_with_pending_order(days_ago=5)
        Merchant.objects.filter(pk=self.merchant.pk).update(wallet_balance=Decimal("1000.00"))
        self.merchant.refresh_from_db()

        suspended = auto_suspend_overdue_merchants()
        self.assertEqual([m.pk for m in suspended], [self.merchant.pk])
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.SUSPENDED)
        self.assertIn("自动封店", self.merchant.suspend_reason)
        # 幂等：再跑一轮不重复计数。
        self.assertEqual(auto_suspend_overdue_merchants(), [])

        # 封店后禁止发货（05 S2-02）；把订单直接置为已完成再跑一轮：仍是封店（不自动解封）。
        from merchant_ops.services import MerchantOpsError

        with self.assertRaises(MerchantOpsError) as raised:
            ship_merchant_order(suborder, actor=self.staff)
        self.assertEqual(raised.exception.code, "MERCHANT_SUSPENDED")
        MerchantOrder.objects.filter(pk=suborder.pk).update(status=MerchantOrder.Status.COMPLETED)
        self.assertEqual(auto_suspend_overdue_merchants(), [])
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.onboarding_status, Merchant.OnboardingStatus.SUSPENDED)

        # 只有管理端人工解封才恢复。
        restored = set_merchant_suspension(self.merchant, suspended=False)
        self.assertEqual(restored.onboarding_status, Merchant.OnboardingStatus.ACTIVE)
        self.assertEqual(restored.suspend_reason, "")

    def test_suspended_merchant_membership_listing_rejected_via_api(self):
        """商家端接口层：封店后点【上架】被拒（错误码 MERCHANT_SUSPENDED）。"""
        owner = StaffAccount.objects.create(
            email="m06-owner@joybuy.test", display_name="店主", status="ACTIVE"
        )
        owner.set_password("Owner#2026pass")
        owner.save()
        MerchantMembership.objects.create(
            merchant=self.merchant,
            staff=owner,
            role=MerchantRole.objects.get(code="merchant_owner"),
            status=MerchantMembership.Status.ACTIVE,
        )
        token, _session = create_staff_session(
            staff=owner, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token
        Merchant.objects.filter(pk=self.merchant.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED
        )
        spu = self.make_spu(price="100.00")
        response = self.client.post(
            "/api/v1/merchant/listings",
            data=json.dumps({"product_id": str(spu.public_id)}),
            content_type="application/json",
            HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
        )
        self.assertEqual(response.status_code, 400, response.content)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_SUSPENDED")
