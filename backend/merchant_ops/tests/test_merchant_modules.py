"""商家端 M03–M10 接口测试。

覆盖商家端最容易出事的几条线：
1. 店铺隔离：跨店的订单/售后/通知/会话一律 404，不泄漏别家数据；
2. 资金一致性：发货扣成本、提现占用余额、密码错误计数；
3. 状态机：已完成售后只读、确认收货后禁止退货完成、活动参与幂等；
4. 通知已读语义：打开详情自动已读、平台新回复重新未读（后台写回复）。
"""

import json
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_staff.models import StaffAccount
from accounts_staff.services import create_staff_session
from catalog.models import LocalCategory, Sku, Spu, SpuDetail, SpuTranslation
from media.models import MediaAsset, MediaUsage, MediaVariant
from merchant_ops.models import (
    AfterSale,
    MerchantActivity,
    MerchantWalletEntry,
    MerchantWithdrawal,
    ReferralCommission,
    ReferralProgram,
    SupportConversation,
    SupportMessage,
)
from merchant_ops.services import (
    MerchantOpsError,
    complete_all_nodes,
    record_wallet_entry,
    ship_merchant_order,
)
from merchants.models import Merchant, MerchantMembership, MerchantRole
from notifications.models import MerchantNotification, MerchantNotificationReply
from offers.models import Currency, Market, Offer
from orders.models import MerchantOrder, Order, OrderItem


class MerchantModuleTestBase(TestCase):
    def setUp(self):
        self.currency = Currency.objects.get(code="GBP")
        self.market = Market.objects.get(code="GB")
        self.owner_role = MerchantRole.objects.get(code="merchant_owner")

        self.staff = StaffAccount.objects.create(
            email="module-seller@joybuy.test", display_name="店长", status="ACTIVE"
        )
        self.staff.set_password("Seller#2026pass")
        self.staff.save()

        # 文档 04 M05：上架要求折扣非空且 > 0。这里用 0.01% 的极小折扣，
        # 经 ceil 到分后与无折扣同值，既有成本断言（成本 = 零售价）不受影响。
        self.shop = Merchant.objects.create(
            slug="module-shop",
            display_name="模块测试店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MMOD0001",
            discount_rate=Decimal("0.01"),
            activity_discount_rate=Decimal("0.01"),
        )
        MerchantMembership.objects.create(
            merchant=self.shop, staff=self.staff, role=self.owner_role, status="ACTIVE"
        )
        self.other_shop = Merchant.objects.create(
            slug="other-shop",
            display_name="别家店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MOTHER001",
            discount_rate=Decimal("0.01"),
            activity_discount_rate=Decimal("0.01"),
        )
        self.category = LocalCategory.objects.create(
            name="Kitchen", name_en="Kitchen", name_zh="厨房", slug="kitchen", path="kitchen"
        )
        self._login()

    def _login(self):
        token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token

    # ---- 请求辅助 ----
    def get(self, path, *, shop=None):
        shop = shop or self.shop
        return self.client.get(path, HTTP_X_MERCHANT_ID=str(shop.public_id))

    def post(self, path, payload=None, *, shop=None):
        shop = shop or self.shop
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type="application/json",
            HTTP_X_MERCHANT_ID=str(shop.public_id),
        )

    # ---- 数据辅助 ----
    def make_product(self, *, cost="10.00", price="20.00", status=Spu.Status.ACTIVE, sku=True):
        spu = Spu.objects.create(
            local_category=self.category,
            status=status,
            cost_price=Decimal(cost) if cost is not None else None,
            retail_price=Decimal(price) if price is not None else None,
            description="演示商品",
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="演示商品")
        if sku:
            spu.skus.create(specification={}, specification_signature="default")
        return spu

    def make_order(self, *, merchant=None, items_total="40.00", cost_total="20.00", quantity=2):
        merchant = merchant or self.shop
        buyer, _ = BuyerAccount.objects.get_or_create(email="module-buyer@joybuy.test")
        order = Order.objects.create(
            account=buyer,
            currency=self.currency,
            items_subtotal=Decimal(items_total),
            shipping_cost=Decimal("0.00"),
            total=Decimal(items_total),
            shipping_address={"region": "London"},
            payment_expires_at=timezone.now(),
        )
        spu = self.make_product()
        offer = Offer.objects.create(
            merchant=merchant,
            sku=spu.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            cost_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
        )
        merchant_order = MerchantOrder.objects.create(
            order=order,
            merchant=merchant,
            currency="GBP",
            items_total=Decimal(items_total),
            cost_total=Decimal(cost_total),
            payment_method="VISA",
        )
        OrderItem.objects.create(
            order=order,
            merchant_order=merchant_order,
            offer=offer,
            spu_public_id=str(spu.public_id),
            title="演示商品",
            quantity=quantity,
            unit_price=Decimal("20.00"),
            unit_cost=Decimal("10.00"),
            currency="GBP",
        )
        return merchant_order

    def top_up(self, amount="1000.00"):
        return record_wallet_entry(
            merchant_id=self.shop.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal(amount),
            idempotency_key=f"test-topup-{self.shop.pk}-{amount}",
        )


class CatalogListingTests(MerchantModuleTestBase):
    def test_pool_marks_listed_state(self):
        product = self.make_product()
        listed_product = self.make_product(price="30.00")
        Offer.objects.create(
            merchant=self.shop,
            sku=listed_product.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("30.00"),
            cost_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

        response = self.get("/api/v1/merchant/catalog/products")
        self.assertEqual(response.status_code, 200)
        rows = {item["id"]: item for item in response.json()["items"]}
        self.assertFalse(rows[str(product.public_id)]["listed"])
        self.assertTrue(rows[str(listed_product.public_id)]["listed"])

    def test_catalog_and_listings_prefer_card_variant_image(self):
        """商品卡图片：优先 card 派生小图，无派生图回退原图，无图空串。"""
        from django.contrib.contenttypes.models import ContentType

        product = self.make_product()
        plain = self.make_product()
        now = timezone.now()
        asset = MediaAsset.objects.create(
            sha256="a" * 64,
            kind=MediaAsset.Kind.PRODUCT,
            relative_path="products/original/aa/bb/orig.webp",
            mime_type="image/webp",
            first_seen_at=now,
            last_seen_at=now,
        )
        MediaUsage.objects.create(
            asset=asset,
            content_type=ContentType.objects.get_for_model(Spu),
            object_id=product.pk,
            role="gallery",
        )
        MediaVariant.objects.create(
            asset=asset,
            preset="card",
            format=MediaVariant.Format.WEBP,
            width=640,
            relative_path="products/derived/card/cc/dd/card.webp",
            status=MediaVariant.Status.READY,
        )
        Offer.objects.create(
            merchant=self.shop,
            sku=product.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            cost_price=Decimal("10.00"),
            status=Offer.Status.ACTIVE,
            listed_at=now,
        )

        pool = self.get("/api/v1/merchant/catalog/products?page_size=8")
        self.assertEqual(pool.status_code, 200)
        rows = {item["id"]: item for item in pool.json()["items"]}
        self.assertEqual(
            rows[str(product.public_id)]["image_url"],
            "/media/products/derived/card/cc/dd/card.webp",
        )
        self.assertEqual(rows[str(plain.public_id)]["image_url"], "")

        listings = self.get("/api/v1/merchant/listings?page_size=8")
        self.assertEqual(listings.status_code, 200)
        listed = {item["product_id"]: item for item in listings.json()["items"]}
        self.assertEqual(
            listed[str(product.public_id)]["image_url"],
            "/media/products/derived/card/cc/dd/card.webp",
        )

    def test_product_detail_returns_crawler_content_and_specs(self):
        """查看详情：图文区块 / 规格表 / SKU 规格来自 SpuDetail 与 Sku。"""
        product = self.make_product()
        # 爬虫商品：Spu.description 是历史兜底字段，通常为空；真数据在 SpuDetail。
        product.description = ""
        product.save(update_fields=["description"])
        sku = product.skus.first()
        sku.specification = {"颜色": "黑色", "存储空间": "256GB"}
        sku.save(update_fields=["specification"])
        SpuDetail.objects.create(
            spu=product,
            content_sections=[
                {
                    "title": "商品描述",
                    "blocks": [
                        {"type": "heading", "text": "产品亮点"},
                        {"type": "paragraph", "text": "6.1 英寸超视网膜显示屏。"},
                    ],
                    "images": [],
                }
            ],
            specification_tables=[
                {"title": "规格参数", "rows": [{"name": "颜色", "value": "黑色"}]}
            ],
            specifications=[{"group": "", "name": "颜色", "value": "黑色"}],
        )

        response = self.get(f"/api/v1/merchant/catalog/products/{product.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["product"]
        # 既有字段保持不变（description 仍是历史兜底字段）。
        self.assertEqual(payload["name"], "演示商品")
        self.assertEqual(payload["description"], "")
        self.assertTrue(payload["has_detail"])
        self.assertEqual(
            payload["content_sections"][0]["blocks"][1]["text"], "6.1 英寸超视网膜显示屏。"
        )
        self.assertEqual(payload["specification_tables"][0]["rows"][0]["value"], "黑色")
        self.assertEqual(payload["specifications"][0]["name"], "颜色")
        self.assertEqual(payload["skus"][0]["specification"]["颜色"], "黑色")
        self.assertEqual(payload["sku_count"], 1)

    def test_product_detail_without_crawler_detail_returns_empty_structures(self):
        """商家自建 / 未采集详情的商品：结构字段返回空，不报错。"""
        product = self.make_product()
        response = self.get(f"/api/v1/merchant/catalog/products/{product.public_id}")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()["product"]
        self.assertFalse(payload["has_detail"])
        self.assertEqual(payload["content_sections"], [])
        self.assertEqual(payload["specification_tables"], [])
        self.assertEqual(payload["description"], "演示商品")

    def test_product_detail_hides_inactive_product(self):
        product = self.make_product(status=Spu.Status.INACTIVE)
        response = self.get(f"/api/v1/merchant/catalog/products/{product.public_id}")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "PRODUCT_NOT_FOUND")

    def test_list_product_creates_offer_with_cost_snapshot(self):
        product = self.make_product(cost="11.50", price="25.00")
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 201, response.content)
        offer = Offer.objects.get(merchant=self.shop, sku__spu=product)
        # 2026-11-10 口径：本店未设置折扣（减免 0%）→ 成本价 = 零售价 25.00，
        # 商品池 cost_price（11.50）不参与公式。
        self.assertEqual(offer.cost_price, Decimal("25.00"))
        self.assertEqual(offer.current_price, Decimal("25.00"))
        self.assertEqual(offer.status, Offer.Status.ACTIVE)
        self.assertIsNotNone(offer.listed_at)

    def test_list_product_creates_search_document(self):
        """上架后必须立刻能搜到：没有文档的商品在购物端完全不可见。"""
        from catalog.models import ProductSearchDocument

        product = self.make_product()
        self.assertFalse(ProductSearchDocument.objects.filter(spu=product).exists())
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 201, response.content)
        document = ProductSearchDocument.objects.filter(spu=product).first()
        self.assertIsNotNone(document)
        self.assertTrue(document.is_searchable)
        self.assertEqual(document.local_category_id, product.local_category_id)

    def test_list_same_product_twice_is_idempotent(self):
        """2026-11-29 口径：重复上架只跳过已在本店在售的规格，不再 409 整个请求。"""
        product = self.make_product()
        first = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(first.status_code, 201)
        second = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(second.status_code, 200, second.content)
        payload = second.json()
        self.assertEqual(payload["listed"], 0)
        self.assertEqual(
            payload["skipped"],
            [{"sku_id": str(product.skus.first().public_id), "reason": "ALREADY_LISTED"}],
        )
        self.assertEqual(Offer.objects.filter(merchant=self.shop, sku__spu=product).count(), 1)

    def make_multisku_product(self, *, price="20.00", sku_count=3):
        spu = Spu.objects.create(
            local_category=self.category,
            status=Spu.Status.ACTIVE,
            cost_price=None,
            retail_price=Decimal(price),
            description="多规格商品",
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title="多规格商品")
        for index in range(sku_count):
            spu.skus.create(
                specification={"Colour": f"颜色{index}"},
                specification_signature=f"colour-{index}",
            )
        return spu

    def test_list_product_lists_every_active_sku(self):
        """上架 = 该商品全部在售规格一起上（用户 2026-11-29 口径）。"""
        product = self.make_multisku_product(sku_count=3)
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        self.assertEqual(payload["listed"], 3)
        self.assertEqual(payload["skipped"], [])
        self.assertEqual(len(payload["offers"]), 3)
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.shop, sku__spu=product, status=Offer.Status.ACTIVE
            ).count(),
            3,
        )
        # 同一口径：每条 offer 的价格/成本都来自 compute_listing_cost + SPU 零售价。
        for offer in Offer.objects.filter(merchant=self.shop, sku__spu=product):
            self.assertEqual(offer.current_price, Decimal("20.00"))
            self.assertEqual(offer.cost_price, Decimal("20.00"))
            self.assertEqual(offer.market, self.market)
            self.assertEqual(offer.currency, self.currency)
        # 旧字段兼容：listing / offer 指向第一个 SKU。
        self.assertEqual(payload["listing"]["offer_id"], payload["offers"][0]["offer_id"])
        self.assertEqual(payload["offer"]["offer_id"], payload["offers"][0]["offer_id"])

    def test_list_product_skips_inactive_sku(self):
        """非 ACTIVE 的 SKU 不参与上架，不产生 offer。"""
        product = self.make_multisku_product(sku_count=3)
        Sku.objects.filter(pk=product.skus.order_by("pk").first().pk).update(
            status=Sku.Status.INACTIVE
        )
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["listed"], 2)
        self.assertEqual(Offer.objects.filter(merchant=self.shop, sku__spu=product).count(), 2)

    def test_list_product_does_not_revive_platform_removed_sku(self):
        """平台下架的规格：跳过并在响应里列出，商家不能自行复活。"""
        product = self.make_multisku_product(sku_count=2)
        blocked = product.skus.order_by("pk").first()
        Offer.objects.create(
            merchant=self.shop,
            sku=blocked,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            cost_price=Decimal("20.00"),
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
            removed_at=timezone.now(),
        )
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()
        self.assertEqual(payload["listed"], 1)
        self.assertEqual(
            payload["skipped"],
            [{"sku_id": str(blocked.public_id), "reason": "REMOVED_BY_PLATFORM"}],
        )
        blocked_offer = Offer.objects.get(merchant=self.shop, sku=blocked)
        self.assertEqual(blocked_offer.status, Offer.Status.INACTIVE)
        self.assertTrue(blocked_offer.removed_by_platform)

    def test_list_product_without_price_is_rejected(self):
        product = self.make_product(cost=None, price=None)
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PRODUCT_PRICE_MISSING")

    def test_list_product_requires_operable_shop(self):
        product = self.make_product()
        Merchant.objects.filter(pk=self.shop.pk).update(
            deposit_enabled=True, deposit_initial_paid=False
        )
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 400)
        # 迭代02：未缴保证金有专门提示文案。
        self.assertEqual(response.json()["error"]["code"], "DEPOSIT_NOT_PAID")

    def test_list_delisted_product_is_rejected(self):
        product = self.make_product(status=Spu.Status.INACTIVE)
        response = self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "PRODUCT_NOT_AVAILABLE")

    # ---- 2026-11-29（用户口径）：商家商品管理按商品（SPU）一行 ----
    def test_listings_group_spu_returns_one_row_per_product(self):
        """?group=spu：多规格商品一行，total=商品数（不是 Offer 数）。"""
        product = self.make_multisku_product(sku_count=3)
        other = self.make_product(price="30.00")
        self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        self.post("/api/v1/merchant/listings", {"product_id": str(other.public_id)})

        grouped = self.get("/api/v1/merchant/listings?group=spu&page_size=8")
        self.assertEqual(grouped.status_code, 200, grouped.content)
        payload = grouped.json()
        self.assertEqual(payload["total"], 2)
        self.assertEqual(len(payload["items"]), 2)
        row = {item["product_id"]: item for item in payload["items"]}[str(product.public_id)]
        self.assertEqual(row["sku_count"], 3)
        self.assertEqual(row["total_sku_count"], 3)
        self.assertEqual(row["status"], "LISTED")
        self.assertEqual(row["price_min"], "20.00")
        self.assertEqual(row["price_max"], "20.00")
        self.assertEqual(len(row["variants"]), 3)
        self.assertEqual({variant["status"] for variant in row["variants"]}, {"LISTED"})
        self.assertTrue(row["representative_offer_id"])
        self.assertIsNotNone(row["listed_at"])

        # 向后兼容：不带 group 仍是每 Offer 一行（3 + 1 = 4）。
        legacy = self.get("/api/v1/merchant/listings?page_size=20")
        self.assertEqual(legacy.status_code, 200, legacy.content)
        self.assertEqual(legacy.json()["total"], 4)

    def test_listings_group_spu_marks_partial_and_hides_removed_specs(self):
        """部分在售 = PARTIAL；Q9：已下架规格在商家端完全隐藏，只回在售规格。"""
        product = self.make_multisku_product(sku_count=3)
        self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        offers = list(
            Offer.objects.filter(merchant=self.shop, sku__spu=product).order_by("sku__pk")
        )
        now = timezone.now()
        # 商家自行下架一个规格
        Offer.objects.filter(pk=offers[0].pk).update(status=Offer.Status.INACTIVE, removed_at=now)
        # 平台下架另一个规格
        Offer.objects.filter(pk=offers[1].pk).update(
            status=Offer.Status.INACTIVE, removed_at=now, removed_by_platform=True
        )

        payload = self.get("/api/v1/merchant/listings?group=spu").json()
        self.assertEqual(payload["total"], 1)
        row = payload["items"][0]
        self.assertEqual(row["sku_count"], 1)
        self.assertEqual(row["total_sku_count"], 3)
        self.assertEqual(row["listed_count"], 1)
        self.assertEqual(row["status"], "PARTIAL")
        # variants 只返回在售规格：已下架/平台下架的两条都不出现。
        self.assertEqual(len(row["variants"]), 1)
        self.assertEqual(row["variants"][0]["offer_id"], str(offers[2].public_id))
        self.assertEqual(row["variants"][0]["status"], "LISTED")
        self.assertEqual(row["variants"][0]["sku_id"], str(offers[2].sku.public_id))
        self.assertNotIn(
            str(offers[0].public_id), {variant["offer_id"] for variant in row["variants"]}
        )
        self.assertNotIn(
            str(offers[1].public_id), {variant["offer_id"] for variant in row["variants"]}
        )

    def test_listings_group_spu_matches_keyword_and_category_filters(self):
        product = self.make_multisku_product(sku_count=2)
        self.make_product(price="99.00")
        self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})

        hit = self.get("/api/v1/merchant/listings?group=spu&q=多规格").json()
        self.assertEqual(hit["total"], 1)
        self.assertEqual(hit["items"][0]["product_id"], str(product.public_id))
        miss = self.get("/api/v1/merchant/listings?group=spu&q=不存在的商品").json()
        self.assertEqual(miss["total"], 0)

    def test_merchant_unpublish_is_rejected(self):
        """商家端不允许自行下架（2026-11-29 用户口径）：一律 403 + 报价不变。"""
        product = self.make_multisku_product(sku_count=3)
        self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        # 别家店同款商品的在售报价也不能被这个被拒的请求影响。
        Offer.objects.create(
            merchant=self.other_shop,
            sku=product.skus.first(),
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            cost_price=Decimal("20.00"),
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

        def snapshot():
            return {
                str(offer.public_id): (offer.status, offer.removed_at, offer.removed_by_platform)
                for offer in Offer.objects.filter(sku__spu=product).order_by("pk")
            }

        before = snapshot()
        for payload in (
            {"product_id": str(product.public_id)},
            # 不存在的商品也走同一条拒绝分支，不泄露商品是否存在。
            {"product_id": "00000000-0000-0000-0000-000000000000"},
            {},
        ):
            response = self.post("/api/v1/merchant/listings/unpublish", payload)
            self.assertEqual(response.status_code, 403, response.content)
            error = response.json()["error"]
            self.assertEqual(error["code"], "UNLIST_VIA_SUPPORT")
            self.assertEqual(error["message"], "下架商品需联系平台客服处理。")

        self.assertEqual(snapshot(), before)
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.shop, sku__spu=product, status=Offer.Status.ACTIVE
            ).count(),
            3,
        )
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.other_shop, sku__spu=product, status=Offer.Status.ACTIVE
            ).count(),
            1,
        )
        # 列表状态照旧显示「已上架」（状态展示不变，只是不再提供下架动作）。
        row = self.get("/api/v1/merchant/listings?group=spu").json()["items"][0]
        self.assertEqual(row["status"], "LISTED")
        self.assertEqual(row["sku_count"], 3)

    def test_unpublish_permission_check_precedes_fixed_rejection(self):
        """先做权限判定再固定拒绝：无 merchant.listings.manage 的角色报权限错。"""
        product = self.make_multisku_product(sku_count=1)
        self.post("/api/v1/merchant/listings", {"product_id": str(product.public_id)})
        role = MerchantRole.objects.create(
            code="listing_viewer_test", name="只看商品", description="无商品管理权限"
        )
        viewer = StaffAccount.objects.create(
            email="viewer@joybuy.test", display_name="只读成员", status="ACTIVE"
        )
        viewer.set_password("Viewer#2026pass")
        viewer.save()
        MerchantMembership.objects.create(
            merchant=self.shop, staff=viewer, role=role, status="ACTIVE"
        )
        token, _session = create_staff_session(
            staff=viewer, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token

        response = self.post(
            "/api/v1/merchant/listings/unpublish", {"product_id": str(product.public_id)}
        )
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_PERMISSION_DENIED")
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.shop, sku__spu=product, status=Offer.Status.ACTIVE
            ).count(),
            1,
        )


class MerchantOrderTests(MerchantModuleTestBase):
    def test_list_only_returns_own_orders(self):
        own = self.make_order()
        self.make_order(merchant=self.other_shop)
        response = self.get("/api/v1/merchant/orders")
        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["items"]]
        self.assertEqual(ids, [str(own.public_id)])
        self.assertEqual(response.json()["counts"]["ALL"], 1)

    def test_ship_deducts_cost_and_moves_progress(self):
        """05 S2-01：余额充足时发货成功——状态变已发货、余额减成本、写 −成本 一条。"""
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        response = self.post(
            f"/api/v1/merchant/orders/{order.public_id}/ship", {"reference": "JB1"}
        )
        self.assertEqual(response.status_code, 200, response.content)
        order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.SHIPPED)
        self.assertEqual(order.progress, 0)
        self.assertEqual(order.tracking_reference, "JB1")
        self.assertEqual(self.shop.wallet_balance, Decimal("80.00"))
        entry = MerchantWalletEntry.objects.get(order=order)
        self.assertEqual(entry.kind, MerchantWalletEntry.Kind.ORDER_SHIPPING)
        self.assertEqual(entry.amount, Decimal("-20.00"))

    def test_ship_without_balance_is_rejected(self):
        """05 S2-01：余额 < 本单成本时拒绝发货——状态、余额、流水都不变，且提示原文。"""
        self.assertEqual(self.shop.wallet_balance, Decimal("0.00"))
        order = self.make_order(cost_total="20.00")
        response = self.post(f"/api/v1/merchant/orders/{order.public_id}/ship", {})
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "INSUFFICIENT_WALLET_BALANCE")
        self.assertEqual(error["message"], "余额不足，无法发货")
        order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.PENDING)
        self.assertEqual(order.progress, -1)
        self.assertIsNone(order.shipped_at)
        self.assertEqual(self.shop.wallet_balance, Decimal("0.00"))
        self.assertFalse(MerchantWalletEntry.objects.filter(order=order).exists())

    def test_ship_twice_only_writes_one_cost_entry(self):
        """幂等键 ``ship:<子单号>``：连点两次只产生一条成本流水。"""
        self.top_up("100.00")
        order = self.make_order(cost_total="20.00")
        url = f"/api/v1/merchant/orders/{order.public_id}/ship"
        first = self.post(url, {})
        self.assertEqual(first.status_code, 200, first.content)
        second = self.post(url, {})
        self.assertEqual(second.status_code, 400, second.content)
        self.assertEqual(second.json()["error"]["code"], "ORDER_ALREADY_SHIPPED")
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("80.00"))
        self.assertEqual(
            MerchantWalletEntry.objects.filter(
                order=order, kind=MerchantWalletEntry.Kind.ORDER_SHIPPING
            ).count(),
            1,
        )

    def test_suspended_merchant_cannot_ship(self):
        """05 S2-02：封店后禁止发货（后端强校验），且封店提示优先于余额提示。"""
        self.top_up("100.00")
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
        )
        order = self.make_order(cost_total="20.00")
        response = self.post(f"/api/v1/merchant/orders/{order.public_id}/ship", {})
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "MERCHANT_SUSPENDED")
        self.assertEqual(
            error["message"], "您当前店铺状态是已封店，无法发货，如需发货请联系客服。"
        )
        order.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.PENDING)
        self.assertFalse(MerchantWalletEntry.objects.filter(order=order).exists())

    def test_suspended_merchant_cannot_request_withdrawal(self):
        """A2-02：封店后申请提现被拒（提示原文），不生成申请单、不动余额。"""
        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        Merchant.objects.filter(pk=self.shop.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED,
            suspended_at=timezone.now(),
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "100.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": "6222020200011112222", "holder": "张三"},
            },
        )
        self.assertEqual(response.status_code, 400, response.content)
        error = response.json()["error"]
        self.assertEqual(error["code"], "MERCHANT_SUSPENDED")
        self.assertEqual(error["message"], "您当前店铺状态是已封店，无法提现！")
        self.assertFalse(MerchantWithdrawal.objects.filter(merchant=self.shop).exists())
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("500.00"))

    def test_settlement_credits_full_price_only_once(self):
        """两段式：发货扣成本 −20、完成按零售价回款 +40，只入账一次（净额 = 利润 20）。"""
        self.top_up("100.00")
        order = self.make_order(items_total="40.00", cost_total="20.00")
        ship_merchant_order(order)
        complete_all_nodes(order)
        order.refresh_from_db()
        self.shop.refresh_from_db()
        self.assertEqual(order.status, MerchantOrder.Status.COMPLETED)
        self.assertTrue(order.settled)
        # 100 − 20（发货成本）+ 40（回款）= 120，净额 = 利润 20
        self.assertEqual(self.shop.wallet_balance, Decimal("120.00"))
        entries = MerchantWalletEntry.objects.filter(
            order=order, kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT
        )
        self.assertEqual(entries.count(), 1)
        entry = entries.first()
        self.assertEqual(entry.amount, Decimal("40.00"))
        self.assertEqual(
            MerchantWalletEntry.objects.filter(
                order=order, kind=MerchantWalletEntry.Kind.ORDER_SHIPPING
            ).count(),
            1,
        )

        # 再结算一次：进度已到 7 / settled 已置位，不重复入账。
        complete_all_nodes(order)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("120.00"))
        self.assertEqual(entries.count(), 1)

    def test_settlement_zero_profit_writes_zero_entry(self):
        """利润为 0 仍写一条 0 金额结算流水，资金明细可追溯。"""
        order = self.make_order(items_total="20.00", cost_total="20.00")
        complete_all_nodes(order)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("0.00"))
        entry = MerchantWalletEntry.objects.get(
            order=order, kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT
        )
        self.assertEqual(entry.amount, Decimal("0.00"))
        self.assertIn("利润", entry.note)

    def test_settlement_loss_is_clamped_to_zero(self):
        """成本高于售价的异常单按 0 入账，不写成负利润扣钱。"""
        order = self.make_order(items_total="10.00", cost_total="20.00")
        complete_all_nodes(order)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("0.00"))
        entry = MerchantWalletEntry.objects.get(
            order=order, kind=MerchantWalletEntry.Kind.ORDER_SETTLEMENT
        )
        self.assertEqual(entry.amount, Decimal("0.00"))
        self.assertIn("异常", entry.note)

    def test_other_merchant_order_is_not_found(self):
        foreign = self.make_order(merchant=self.other_shop)
        response = self.get(f"/api/v1/merchant/orders/{foreign.public_id}")
        self.assertEqual(response.status_code, 404)

    def test_completed_order_hides_progress_semantics(self):
        self.top_up("100.00")
        order = self.make_order()
        ship_merchant_order(order)
        response = self.get(f"/api/v1/merchant/orders/{order.public_id}")
        self.assertEqual(response.status_code, 200)
        payload = response.json()["order"]
        self.assertEqual(payload["status"], "SHIPPED")
        self.assertFalse(payload["can_ship"])

    def test_canceled_parent_order_is_hidden(self):
        """父单已取消（Order.status=CANCELED）的子单不再出现在商家待处理列表。"""

        canceled = self.make_order()
        visible = self.make_order()
        Order.objects.filter(pk=canceled.order_id).update(status=Order.Status.CANCELED)

        response = self.get("/api/v1/merchant/orders?status=PENDING")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual([item["id"] for item in body["items"]], [str(visible.public_id)])
        self.assertEqual(body["counts"]["PENDING"], 1)
        self.assertEqual(body["counts"]["ALL"], 1)

        detail = self.get(f"/api/v1/merchant/orders/{canceled.public_id}")
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(detail.json()["error"]["code"], "MERCHANT_ORDER_NOT_FOUND")


class WalletTests(MerchantModuleTestBase):
    def test_wallet_password_must_be_six_digits(self):
        response = self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "12345", "confirm_password": "12345"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "WALLET_PASSWORD_FORMAT")

    def test_wallet_password_set_then_change_requires_old(self):
        first = self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        self.assertEqual(first.status_code, 200, first.content)

        wrong = self.post(
            "/api/v1/merchant/wallet/password",
            {"old_password": "000000", "new_password": "654321", "confirm_password": "654321"},
        )
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json()["error"]["code"], "WALLET_PASSWORD_OLD_INVALID")

        ok = self.post(
            "/api/v1/merchant/wallet/password",
            {"old_password": "123456", "new_password": "654321", "confirm_password": "654321"},
        )
        self.assertEqual(ok.status_code, 200, ok.content)

    def test_withdrawal_requires_wallet_password(self):
        self.top_up("500.00")
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "100.00",
                "wallet_password": "",
                "bank": {
                    "name": "中国银行",
                    "account": "6222020200011112222",
                    "holder": "张三",
                    "branch": "上海分行",
                    "code": "0012",
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "WALLET_PASSWORD_NOT_SET")

    def test_withdrawal_over_balance_is_rejected(self):
        self.top_up("50.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "100.00",
                "wallet_password": "123456",
                "bank": {
                    "name": "中国银行",
                    "account": "6222020200011112222",
                    "holder": "张三",
                    "branch": "上海分行",
                    "code": "0012",
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "INSUFFICIENT_WALLET_BALANCE")

    def test_withdrawal_reserves_balance_once(self):
        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "120.00",
                "wallet_password": "123456",
                "chain": {
                    "coin": "USDT",
                    "network": "TRC-20",
                    "address": "TXYZabcdefghijklmnopqrstuvwxyz123456",
                },
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.shop.refresh_from_db()
        self.assertEqual(self.shop.wallet_balance, Decimal("380.00"))
        entries = MerchantWalletEntry.objects.filter(
            merchant=self.shop, kind=MerchantWalletEntry.Kind.WITHDRAWAL
        )
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.first().amount, Decimal("-120.00"))

    def test_chain_address_accepts_any_text_up_to_1000(self):
        """2026-12-02：链上转账地址不校验格式，任意文本、≤1000 字符。"""

        from merchant_ops.models import MerchantWithdrawal

        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        # 含中文、空格、符号都能提交，且原样存档（不做格式化/去空格）。
        arbitrary = "随便写的 钱包地址 ### 123 abc-DEF"
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "10.00",
                "wallet_password": "123456",
                "chain": {"coin": "USDT", "network": "TRC-20", "address": arbitrary},
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            MerchantWithdrawal.objects.latest("id").chain_address, arbitrary
        )

        # 1000 字符刚好通过。
        long_ok = "a" * 1000
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "10.00",
                "wallet_password": "123456",
                "chain": {"coin": "USDT", "network": "TRC-20", "address": long_ok},
            },
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(
            len(MerchantWithdrawal.objects.latest("id").chain_address), 1000
        )

        # 1001 字符拒绝。
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "10.00",
                "wallet_password": "123456",
                "chain": {"coin": "USDT", "network": "TRC-20", "address": "a" * 1001},
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"]["code"], "WITHDRAWAL_CHAIN_ADDRESS_TOO_LONG"
        )

    def test_chain_address_required(self):
        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "10.00",
                "wallet_password": "123456",
                "chain": {"coin": "USDT", "network": "TRC-20", "address": "   "},
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"]["code"], "WITHDRAWAL_CHAIN_ADDRESS_REQUIRED"
        )

    def test_withdrawal_rejects_more_than_two_decimals(self):
        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        response = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "10.123",
                "wallet_password": "123456",
                "chain": {
                    "coin": "USDT",
                    "network": "TRC-20",
                    "address": "TXYZabcdefghijklmnopqrstuvwxyz123456",
                },
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "WITHDRAWAL_AMOUNT_PRECISION")

    def test_withdrawal_bank_account_accepts_1_to_30_digits(self):
        """S-19（2026-12-02）：纯数字 1–30 位即可，空格任意分组都会去掉。"""

        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        # 1 位数字能过
        one = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "10.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": "1", "holder": "张三"},
            },
        )
        self.assertEqual(one.status_code, 201, one.content)
        self.assertEqual(one.json()["withdrawal"]["bank"]["account"], "1")

        # 30 位数字（带分组空格）能过，空格被去掉后原样存档
        account30 = " ".join(["1234567890"] * 3)
        full = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "10.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": account30, "holder": "张三"},
            },
        )
        self.assertEqual(full.status_code, 201, full.content)
        self.assertEqual(full.json()["withdrawal"]["bank"]["account"], "1234567890" * 3)

    def test_withdrawal_bank_account_rejects_31_digits_and_letters(self):
        """S-19：31 位或含字母被拒，提示针对性（不是笼统的「格式不正确」）。"""

        self.top_up("500.00")
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        too_long = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "10.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": "1" * 31, "holder": "张三"},
            },
        )
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(
            too_long.json()["error"]["code"], "WITHDRAWAL_BANK_ACCOUNT_INVALID"
        )
        self.assertIn("30", too_long.json()["error"]["message"])

        letters = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "BANK",
                "amount": "10.00",
                "wallet_password": "123456",
                "bank": {"name": "中国银行", "account": "6222abcd", "holder": "张三"},
            },
        )
        self.assertEqual(letters.status_code, 400)
        self.assertEqual(
            letters.json()["error"]["code"], "WITHDRAWAL_BANK_ACCOUNT_INVALID"
        )
        self.assertIn("数字", letters.json()["error"]["message"])

    def test_ledger_only_shows_own_entries(self):
        self.top_up("100.00")
        record_wallet_entry(
            merchant_id=self.other_shop.pk,
            kind=MerchantWalletEntry.Kind.RECHARGE,
            amount=Decimal("999.00"),
            idempotency_key="other-shop-topup",
        )
        response = self.get("/api/v1/merchant/wallet/entries")
        self.assertEqual(response.status_code, 200)
        amounts = [item["amount"] for item in response.json()["items"]]
        self.assertEqual(amounts, ["100.00"])


class DepositTests(MerchantModuleTestBase):
    def test_deposit_disabled_returns_empty_structure(self):
        response = self.get("/api/v1/merchant/deposit")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["deposit"]["enabled"])
        self.assertEqual(payload["items"], [])


class AfterSaleTests(MerchantModuleTestBase):
    def _make_after_sale(self, *, kind=AfterSale.Kind.RETURN, state=AfterSale.State.PENDING):
        order = self.make_order()
        record = AfterSale.objects.create(
            merchant=self.shop,
            order=order.order,
            merchant_order=order,
            kind=kind,
            state=state,
            issue="外包装破损",
            progress="",
            currency="GBP",
        )
        return record

    def test_progress_moves_state_to_processing(self):
        record = self._make_after_sale()
        response = self.post(
            f"/api/v1/merchant/after-sales/{record.public_id}/actions",
            {"action": "progress", "progress": "已联系买家"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        record.refresh_from_db()
        self.assertEqual(record.state, AfterSale.State.PROCESSING)
        self.assertEqual(record.progress, "已联系买家")
        self.assertEqual(record.events.count(), 1)

    def test_completed_after_sale_is_readonly(self):
        record = self._make_after_sale(state=AfterSale.State.COMPLETED)
        response = self.post(
            f"/api/v1/merchant/after-sales/{record.public_id}/actions",
            {"action": "progress", "progress": "再处理一次"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "AFTER_SALE_CLOSED")

    def test_return_cannot_complete_after_receipt(self):
        self.top_up("100.00")
        record = self._make_after_sale()
        ship_merchant_order(record.merchant_order)
        from merchant_ops.services import complete_all_nodes

        complete_all_nodes(record.merchant_order)

        response = self.post(
            f"/api/v1/merchant/after-sales/{record.public_id}/actions",
            {"action": "complete", "result": "同意退货"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "RETURN_AFTER_RECEIPT_BLOCKED")

    def test_escalate_sets_platform_state(self):
        record = self._make_after_sale(kind=AfterSale.Kind.COMPLAINT)
        response = self.post(
            f"/api/v1/merchant/after-sales/{record.public_id}/actions",
            {"action": "escalate", "note": "需要平台协助"},
        )
        self.assertEqual(response.status_code, 200, response.content)
        record.refresh_from_db()
        self.assertEqual(record.state, AfterSale.State.PLATFORM)


class ActivityTests(MerchantModuleTestBase):
    def test_join_is_idempotent(self):
        activity = MerchantActivity.objects.create(
            title="测试活动",
            kind=MerchantActivity.Kind.PERMANENT,
            start_date=timezone.localdate(),
            description="",
        )
        first = self.post(f"/api/v1/merchant/activities/{activity.public_id}/join", {})
        self.assertEqual(first.status_code, 200, first.content)
        self.assertTrue(first.json()["created"])

        second = self.post(f"/api/v1/merchant/activities/{activity.public_id}/join", {})
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()["created"])
        self.assertEqual(activity.participations.count(), 1)

    def test_referral_only_lists_own_commissions(self):
        ReferralProgram.load()
        other_referrer = self.other_shop
        referee = Merchant.objects.create(
            slug="referee-shop",
            display_name="新人店",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MREF00001",
        )
        from merchant_ops.models import MerchantReferral

        referral = MerchantReferral.objects.create(
            referrer=other_referrer, referee=referee, code_used=other_referrer.referral_code
        )
        ReferralCommission.objects.create(
            referral=referral,
            period="2026-10",
            shipped_amount=Decimal("12000.00"),
            rate=Decimal("1.000"),
            amount=Decimal("120.00"),
        )
        response = self.get("/api/v1/merchant/referral")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["commissions"], [])
        self.assertEqual(payload["stats"]["referred_count"], 0)


class InboxTests(MerchantModuleTestBase):
    def test_support_conversation_is_first(self):
        SupportConversation.objects.create(
            merchant=self.shop,
            kind=SupportConversation.Kind.BUYER,
            peer_name="买家甲",
            last_message_at=timezone.now(),
        )
        response = self.get("/api/v1/merchant/conversations")
        self.assertEqual(response.status_code, 200)
        items = response.json()["items"]
        self.assertEqual(items[0]["kind"], SupportConversation.Kind.PLATFORM_SUPPORT)
        self.assertEqual(items[0]["peer_name"], "客服中心")

    def test_send_message_rejects_blank(self):
        conversation = SupportConversation.objects.create(
            merchant=self.shop, kind=SupportConversation.Kind.BUYER, peer_name="买家"
        )
        response = self.post(
            f"/api/v1/merchant/conversations/{conversation.public_id}/messages", {"text": "   "}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "MESSAGE_EMPTY")

    def test_send_message_creates_record(self):
        conversation = SupportConversation.objects.create(
            merchant=self.shop, kind=SupportConversation.Kind.BUYER, peer_name="买家"
        )
        response = self.post(
            f"/api/v1/merchant/conversations/{conversation.public_id}/messages",
            {"text": "支持 220V"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(conversation.messages.count(), 1)
        self.assertEqual(conversation.messages.first().sender, SupportMessage.Sender.MERCHANT)

    def test_notification_detail_marks_read(self):
        record = MerchantNotification.objects.create(
            merchant=self.shop, title="测试通知", content="正文"
        )
        self.assertIsNone(record.read_at)
        response = self.get(f"/api/v1/merchant/notifications/{record.public_id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["notification"]["read"])
        record.refresh_from_db()
        self.assertIsNotNone(record.read_at)

    def test_platform_reply_makes_notification_unread_again(self):
        record = MerchantNotification.objects.create(
            merchant=self.shop, title="测试通知", content="正文", read_at=timezone.now()
        )
        MerchantNotificationReply.objects.create(
            notification=record,
            role=MerchantNotificationReply.Role.PLATFORM,
            content="平台补充说明",
        )
        # 后台写回复时会把 read_at 清空（A11 的约定），这里验证商家端读得到未读。
        record.read_at = None
        record.save(update_fields=["read_at"])
        response = self.get("/api/v1/merchant/notifications?state=UNREAD")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["counts"]["UNREAD"], 1)

    def test_merchant_reply_keeps_notification_read(self):
        """2026-12-03 晚用户口径反转（反转当日 c9d1707）：商家回复后保持已读。"""
        record = MerchantNotification.objects.create(
            merchant=self.shop, title="测试通知", content="正文", read_at=timezone.now()
        )
        response = self.post(
            f"/api/v1/merchant/notifications/{record.public_id}/replies",
            {"content": "已处理"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        record.refresh_from_db()
        self.assertIsNotNone(record.read_at)
        detail = self.get(f"/api/v1/merchant/notifications/{record.public_id}").json()
        self.assertTrue(detail["notification"]["read"])
        # 未读 tab / 计数都不再命中该条。
        unread = self.get("/api/v1/merchant/notifications?state=UNREAD").json()
        self.assertEqual(unread["counts"]["UNREAD"], 0)
        self.assertEqual(unread["total"], 0)

    def test_merchant_reply_on_unread_notification_marks_it_read(self):
        record = MerchantNotification.objects.create(
            merchant=self.shop, title="测试通知", content="正文"
        )
        self.assertIsNone(record.read_at)
        response = self.post(
            f"/api/v1/merchant/notifications/{record.public_id}/replies",
            {"content": "收到"},
        )
        self.assertEqual(response.status_code, 201, response.content)
        record.refresh_from_db()
        self.assertIsNotNone(record.read_at)

    def test_reply_length_is_validated(self):
        record = MerchantNotification.objects.create(
            merchant=self.shop, title="测试通知", content="正文"
        )
        too_long = self.post(
            f"/api/v1/merchant/notifications/{record.public_id}/replies",
            {"content": "字" * 1001},
        )
        self.assertEqual(too_long.status_code, 400)
        self.assertEqual(too_long.json()["error"]["code"], "REPLY_TOO_LONG")

        ok = self.post(
            f"/api/v1/merchant/notifications/{record.public_id}/replies", {"content": "收到"}
        )
        self.assertEqual(ok.status_code, 201, ok.content)
        self.assertEqual(record.replies.count(), 1)

    def test_reply_accepts_images_and_echoes_them(self):
        """S-24（迭代文档07）：商家回复可带图片，与平台侧同一份校验。"""

        record = MerchantNotification.objects.create(
            merchant=self.shop, title="好评通知", content="买家给了 5 星"
        )
        url = f"/api/v1/merchant/notifications/{record.public_id}/replies"

        # 无图：仍可回复（images 缺省）。
        no_image = self.post(url, {"content": "无图回复"})
        self.assertEqual(no_image.status_code, 201, no_image.content)
        self.assertEqual(no_image.json()["reply"]["images"], [])

        # 1 图：写入回复记录并在详情里回显。
        one_image = self.post(
            url, {"content": "带图回复", "images": ["/media/reviews/2026/12/a.webp"]}
        )
        self.assertEqual(one_image.status_code, 201, one_image.content)
        self.assertEqual(one_image.json()["reply"]["images"], ["/media/reviews/2026/12/a.webp"])
        reply = MerchantNotificationReply.objects.get(pk=one_image.json()["reply"]["id"])
        self.assertEqual(reply.images, ["/media/reviews/2026/12/a.webp"])
        detail = self.get(f"/api/v1/merchant/notifications/{record.public_id}")
        self.assertEqual(detail.status_code, 200, detail.content)
        images_by_content = {
            row["content"]: row["images"] for row in detail.json()["notification"]["replies"]
        }
        self.assertEqual(images_by_content["带图回复"], ["/media/reviews/2026/12/a.webp"])
        self.assertEqual(images_by_content["无图回复"], [])

        # 10 张被拒。
        too_many = self.post(url, {"content": "太多图", "images": [f"/media/a{i}.webp" for i in range(10)]})
        self.assertEqual(too_many.status_code, 400)
        self.assertEqual(too_many.json()["error"]["code"], "IMAGES_TOO_MANY")
        # 非法 URL（既不是站内路径也不是 http(s)）被拒。
        bad_url = self.post(url, {"content": "坏地址", "images": ["javascript:alert(1)"]})
        self.assertEqual(bad_url.status_code, 400)
        self.assertEqual(bad_url.json()["error"]["code"], "IMAGES_INVALID")
        # Base64 直传被拒。
        base64_image = self.post(url, {"content": "base64", "images": ["data:image/png;base64,AAA"]})
        self.assertEqual(base64_image.status_code, 400)
        self.assertEqual(base64_image.json()["error"]["code"], "IMAGES_INVALID")
        # 被拒的请求不落库。
        self.assertEqual(record.replies.count(), 2)

    def test_mark_all_read_only_touches_own(self):
        MerchantNotification.objects.create(merchant=self.shop, title="A", content="")
        MerchantNotification.objects.create(merchant=self.shop, title="B", content="")
        other = MerchantNotification.objects.create(
            merchant=self.other_shop, title="别家", content=""
        )
        response = self.post("/api/v1/merchant/notifications/mark-all-read", {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 2)
        other.refresh_from_db()
        self.assertIsNone(other.read_at)


class WalletPasswordLockTests(MerchantModuleTestBase):
    def test_five_wrong_passwords_lock_wallet(self):
        self.post(
            "/api/v1/merchant/wallet/password",
            {"new_password": "123456", "confirm_password": "123456"},
        )
        for index in range(4):
            response = self.post(
                "/api/v1/merchant/wallet/withdrawals",
                {
                    "method": "CHAIN",
                    "amount": "1.00",
                    "wallet_password": "000000",
                    "chain": {
                        "coin": "USDT",
                        "network": "TRC-20",
                        "address": "TXYZabcdefghijklmnopqrstuvwxyz123456",
                    },
                },
            )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["error"]["code"], "WALLET_PASSWORD_INVALID")

        fifth = self.post(
            "/api/v1/merchant/wallet/withdrawals",
            {
                "method": "CHAIN",
                "amount": "1.00",
                "wallet_password": "000000",
                "chain": {
                    "coin": "USDT",
                    "network": "TRC-20",
                    "address": "TXYZabcdefghijklmnopqrstuvwxyz123456",
                },
            },
        )
        self.assertEqual(fifth.status_code, 400)
        self.assertEqual(fifth.json()["error"]["code"], "WALLET_PASSWORD_LOCKED")
        self.shop.refresh_from_db()
        self.assertIsNotNone(self.shop.wallet_password_locked_until)

    def test_service_raises_for_short_password(self):
        with self.assertRaises(MerchantOpsError):
            from merchant_ops.services import set_wallet_password

            set_wallet_password(self.shop, new_password="12", confirm_password="12")
