"""多规格一致化（docs/22）后端接口 + 对齐脚本的针对性测试（2026-11-29）。

覆盖范围：
1. 商品池规格级列表（一行一个 SKU，含无规格 SPU 占位行）与规格级下架/恢复；
2. 管理端「商家商品管理」按 SPU 聚合 + 整批上架/下架；
3. 商家端 catalog/products 的 sku_total / listable_sku_count（含 N+1 校验）；
4. 商家端 listings?group=spu 只返回在售规格；
5. 对齐脚本 report/align/rollback/verify 的 DRY_RUN 与 apply/rollback 行为。
"""

import importlib.util
import json
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts_staff.models import (
    PlatformPermission,
    PlatformRole,
    StaffAccount,
    StaffRoleAssignment,
)
from accounts_staff.services import create_staff_session
from audit.models import AuditLog
from catalog.models import LocalCategory, Sku, Spu, SpuTranslation
from merchants.models import Merchant, MerchantMembership, MerchantRole
from offers.models import Currency, Market, Offer

ALL_ADMIN_PERMISSIONS = (
    "catalog.pool.manage",
    "catalog.listings.manage",
    "merchants.manage",
)

SCRIPT_DIR = Path(__file__).resolve().parents[2] / "var" / "multi_sku_align_20261129"


class MultiSkuDataMixin:
    def setUp(self):
        super().setUp()
        self.currency = Currency.objects.get(code="GBP")
        self.market = Market.objects.get(code="GB")
        self.category = LocalCategory.objects.create(
            name="Kitchen", name_en="Kitchen", name_zh="厨房", slug="kitchen", path="kitchen"
        )
        # 文档 04 M05：上架要求折扣非空且 > 0。0.01% 经 ceil 到分后与无折扣同值，
        # 既有成本断言（成本 = 零售价）不受影响。
        self.merchant = Merchant.objects.create(
            slug="sku-shop-a",
            display_name="规格店铺A",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MSKUA0001",
            discount_rate=Decimal("0.01"),
            activity_discount_rate=Decimal("0.01"),
        )
        self.other_merchant = Merchant.objects.create(
            slug="sku-shop-b",
            display_name="规格店铺B",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            admission_approved=True,
            deposit_initial_paid=True,
            referral_code="MSKUB0001",
            discount_rate=Decimal("0.01"),
            activity_discount_rate=Decimal("0.01"),
        )

    def make_spu(self, *, title="多规格商品", price="20.00", sku_count=3, status=Spu.Status.ACTIVE, merchant_category="ELECTRONICS"):
        spu = Spu.objects.create(
            local_category=self.category,
            status=status,
            cost_price=None,
            retail_price=Decimal(price) if price is not None else None,
            # 商家端上架要求已归类（S09：未分类商品不能上架）——默认给一个
            # 合法品类，需要测「未分类」时显式传空串。
            merchant_category=merchant_category,
            description="多规格演示",
        )
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        skus = []
        for index in range(sku_count):
            skus.append(
                spu.skus.create(
                    specification={"Colour": f"颜色{index}"},
                    specification_signature=f"colour-{index}",
                )
            )
        return spu, skus

    def make_offer(
        self,
        spu_or_sku,
        merchant=None,
        *,
        status=Offer.Status.ACTIVE,
        price="20.00",
        cost="20.00",
        removed_by_platform=False,
        sku=None,
    ):
        if sku is not None:
            sku_obj = sku
        elif hasattr(spu_or_sku, "skus"):
            sku_obj = spu_or_sku.skus.order_by("pk").first()
        else:
            sku_obj = spu_or_sku
        return Offer.objects.create(
            merchant=merchant or self.merchant,
            sku=sku_obj,
            market=self.market,
            currency=self.currency,
            current_price=Decimal(price),
            cost_price=Decimal(cost),
            local_inventory=100,
            status=status,
            listed_at=timezone.now(),
            removed_at=timezone.now() if status != Offer.Status.ACTIVE else None,
            removed_by_platform=removed_by_platform,
        )

    def post_json(self, url, payload=None):
        return self.client.post(
            url, data=json.dumps(payload or {}), content_type="application/json"
        )


class AdminSessionMixin:
    def _login_admin(self, permissions=ALL_ADMIN_PERMISSIONS, email="multisku-admin@joybuy.test"):
        role, _ = PlatformRole.objects.update_or_create(
            code=f"role-{email.split('@')[0]}",
            defaults={"name": "Multi SKU role", "is_system": False},
        )
        perms = []
        for code in permissions:
            permission, _ = PlatformPermission.objects.get_or_create(
                code=code, defaults={"name": code}
            )
            perms.append(permission)
        role.permissions.set(perms)
        staff, _ = StaffAccount.objects.get_or_create(
            email=email,
            defaults={
                "display_name": "规格测试管理员",
                "password": "x",
                "status": StaffAccount.Status.ACTIVE,
            },
        )
        StaffRoleAssignment.objects.get_or_create(staff=staff, role=role)
        token, _session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token
        return staff


class AdminProductPoolSkuTests(AdminSessionMixin, MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self._login_admin()

    def test_pool_list_is_one_row_per_sku_with_orphan_placeholder(self):
        spu, skus = self.make_spu(sku_count=3)
        # 停用的规格也是一行（管理端要能看到并处理），只是不可能显示为可售。
        inactive_sku = spu.skus.create(
            specification={"Colour": "停用色"},
            specification_signature="colour-inactive",
            status=Sku.Status.INACTIVE,
        )
        orphan, _ = self.make_spu(title="无规格商品", sku_count=0)
        self.make_offer(spu, sku=skus[0])

        response = self.client.get("/api/v1/admin/products")
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["total"], 5)  # 3 在售规格 + 1 停用规格 + 1 无规格占位行
        rows = payload["items"]
        sku_rows = [row for row in rows if row["sku_id"]]
        orphan_rows = [row for row in rows if not row["sku_id"]]
        self.assertEqual(len(sku_rows), 4)
        self.assertEqual(len(orphan_rows), 1)
        self.assertEqual(
            {row["sku_id"] for row in sku_rows},
            {str(sku.public_id) for sku in [*skus, inactive_sku]},
        )
        # 每行都保留 SPU 级 id（旧选择器/详情链接仍按商品 ID 工作）。
        self.assertEqual({row["id"] for row in sku_rows}, {str(spu.public_id)})
        listed = next(row for row in sku_rows if row["sku_id"] == str(skus[0].public_id))
        self.assertEqual(listed["pool_status"], "LISTED")
        self.assertEqual(listed["stores"], 1)
        self.assertEqual(listed["active_offer_count"], 1)
        self.assertEqual(listed["spec_label"], "Colour: 颜色0")
        self.assertEqual(listed["sku_count"], 4)
        unlisted = next(row for row in sku_rows if row["sku_id"] == str(skus[1].public_id))
        self.assertEqual(unlisted["pool_status"], "UNLISTED")
        self.assertEqual(unlisted["stores"], 0)
        disabled = next(row for row in sku_rows if row["sku_id"] == str(inactive_sku.public_id))
        self.assertEqual(disabled["sku_status"], Sku.Status.INACTIVE)
        self.assertEqual(disabled["pool_status"], "UNLISTED")
        self.assertEqual(orphan_rows[0]["id"], str(orphan.public_id))
        self.assertEqual(orphan_rows[0]["pool_status"], "UNLISTED")
        self.assertIsNone(orphan_rows[0]["sku"])

    def test_pool_list_keeps_q_category_status_filters(self):
        spu, _skus = self.make_spu(title="过滤演示锅具", sku_count=2)
        other, _ = self.make_spu(title="其它商品", sku_count=1)
        Spu.objects.filter(pk=other.pk).update(status=Spu.Status.INACTIVE)

        hit = self.client.get("/api/v1/admin/products?q=过滤演示").json()
        self.assertEqual(hit["total"], 2)  # 该 SPU 的两个规格
        self.assertEqual({row["name"] for row in hit["items"]}, {"过滤演示锅具"})

        category = self.client.get(f"/api/v1/admin/products?category={self.category.public_id}")
        self.assertEqual(category.json()["total"], 3)

        inactive = self.client.get("/api/v1/admin/products?status=INACTIVE").json()
        self.assertEqual(inactive["total"], 1)
        self.assertEqual(inactive["items"][0]["id"], str(other.public_id))

    def test_sku_unpublish_cascades_every_merchant_and_refreshes_documents(self):
        spu, skus = self.make_spu(sku_count=3)
        offers = [
            self.make_offer(spu, sku=skus[0], merchant=self.merchant),
            self.make_offer(spu, sku=skus[0], merchant=self.other_merchant),
            self.make_offer(spu, sku=skus[1], merchant=self.merchant),
        ]
        with patch(
            "catalog.search_services.refresh_spu_search_documents", return_value=2
        ) as refresh:
            response = self.post_json(
                f"/api/v1/admin/skus/{skus[0].public_id}/actions", {"action": "unpublish"}
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["sku"]["changed_offers"], 2)
        self.assertEqual(response.json()["sku"]["status"], Sku.Status.ACTIVE)
        refresh.assert_called_once_with(spu)
        for offer in offers[:2]:
            offer.refresh_from_db()
            self.assertEqual(offer.status, Offer.Status.INACTIVE)
            self.assertTrue(offer.removed_by_platform)
            self.assertIsNotNone(offer.removed_at)
        offers[2].refresh_from_db()
        self.assertEqual(offers[2].status, Offer.Status.ACTIVE)  # 其它规格不动
        for sku in skus:
            sku.refresh_from_db()
            self.assertEqual(sku.status, Sku.Status.ACTIVE)  # Q16：Sku.status 不变
        self.assertTrue(
            AuditLog.objects.filter(
                action="SKU_STATUS_CHANGED", target_id=str(skus[0].public_id)
            ).exists()
        )

    def test_sku_publish_restores_platform_removed_offers_keeping_their_prices(self):
        """恢复不重新定价（2026-12-01 口径修正）。

        旧行为：恢复时把 ``current_price`` / ``list_price`` 重置为
        ``spu.retail_price``、成本按商家折扣重算——多规格商品「下架 → 恢复」
        一次，2TB 2599 就被抹成 SPU 价，这正是商品池「所有规格同价」的另一半。
        新口径：Offer 只是被置 INACTIVE，价格字段还在，恢复必须原样保留。
        """
        spu, skus = self.make_spu(price="30.00", sku_count=2)
        Merchant.objects.filter(pk=self.other_merchant.pk).update(
            onboarding_status=Merchant.OnboardingStatus.SUSPENDED
        )
        removed_at = timezone.now()
        offer_a = self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            price="12.00",
            cost="9.00",
            removed_by_platform=True,
        )
        offer_b = self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.other_merchant,
            status=Offer.Status.INACTIVE,
            price="12.00",
            removed_by_platform=True,
        )
        Offer.objects.filter(pk__in=[offer_a.pk, offer_b.pk]).update(
            removed_at=removed_at, list_price=Decimal("15.00")
        )

        with patch(
            "catalog.search_services.refresh_spu_search_documents", return_value=0
        ) as refresh:
            response = self.post_json(
                f"/api/v1/admin/skus/{skus[0].public_id}/actions", {"action": "publish"}
            )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()["sku"]
        # 封店商家的报价不复活（与整品恢复既有口径一致），只回报跳过数。
        self.assertEqual(body["changed_offers"], 1)
        self.assertEqual(body["skipped_offers"], 1)
        refresh.assert_called_once_with(spu)
        offer_a.refresh_from_db()
        self.assertEqual(offer_a.status, Offer.Status.ACTIVE)
        self.assertFalse(offer_a.removed_by_platform)
        self.assertIsNone(offer_a.removed_at)
        # 价格 / 划线价 / 成本快照全保留，不再被 SPU 零售价 + 折扣覆盖。
        self.assertEqual(offer_a.current_price, Decimal("12.00"))
        self.assertEqual(offer_a.list_price, Decimal("15.00"))
        self.assertEqual(offer_a.cost_price, Decimal("9.00"))
        offer_b.refresh_from_db()
        self.assertEqual(offer_b.status, Offer.Status.INACTIVE)
        self.assertTrue(offer_b.removed_by_platform)
        skus[0].refresh_from_db()
        self.assertEqual(skus[0].status, Sku.Status.ACTIVE)

    def test_sku_unpublish_then_publish_keeps_each_spec_price(self):
        """用户场景：逐规格定价的商品「下架此规格 → 恢复此规格」价格必须不变。"""
        spu, skus = self.make_spu(price="1499.00", sku_count=2)
        offers = {}
        for sku, price in zip(skus, ("1699.00", "2599.00"), strict=True):
            offers[sku.pk] = self.make_offer(
                spu, sku=sku, merchant=self.merchant, price=price, cost="1199.20"
            )

        with patch("catalog.search_services.refresh_spu_search_documents", return_value=0):
            for sku in skus:
                unpublish = self.post_json(
                    f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "unpublish"}
                )
                self.assertEqual(unpublish.status_code, 200, unpublish.content)
            for sku in skus:
                publish = self.post_json(
                    f"/api/v1/admin/skus/{sku.public_id}/actions", {"action": "publish"}
                )
                self.assertEqual(publish.status_code, 200, publish.content)
                self.assertEqual(publish.json()["sku"]["changed_offers"], 1)

        for sku in skus:
            offer = offers[sku.pk]
            offer.refresh_from_db()
            self.assertEqual(offer.status, Offer.Status.ACTIVE)
            self.assertFalse(offer.removed_by_platform)
            self.assertEqual(
                offer.current_price,
                Decimal("1699.00") if sku.pk == skus[0].pk else Decimal("2599.00"),
            )
            self.assertEqual(offer.cost_price, Decimal("1199.20"))

    def test_sku_actions_reject_unknown_sku_and_action(self):
        _spu, skus = self.make_spu(sku_count=1)
        missing = self.post_json(
            "/api/v1/admin/skus/00000000-0000-0000-0000-000000000000/actions",
            {"action": "unpublish"},
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "SKU_NOT_FOUND")
        bad = self.post_json(
            f"/api/v1/admin/skus/{skus[0].public_id}/actions", {"action": "delete"}
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["error"]["code"], "ACTION_UNSUPPORTED")


class AdminMerchantListingSpuTests(AdminSessionMixin, MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        self._login_admin()

    def test_group_spu_returns_one_row_per_merchant_and_spu_with_variants(self):
        spu, skus = self.make_spu(price="20.00", sku_count=3)
        for sku in skus:
            self.make_offer(spu, sku=sku, merchant=self.merchant, price="20.00")
        self.make_offer(spu, sku=skus[0], merchant=self.other_merchant, price="22.00")
        self.make_offer(spu, sku=skus[1], merchant=self.other_merchant, price="24.00")
        self.make_offer(
            spu,
            sku=skus[2],
            merchant=self.other_merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )

        payload = self.client.get("/api/v1/admin/merchant-listings?group=spu").json()
        self.assertEqual(payload["total"], 2)
        rows = {row["merchant"]["id"]: row for row in payload["items"]}

        full = rows[str(self.merchant.public_id)]
        self.assertEqual(full["listed_spec_count"], 3)
        self.assertEqual(full["total_spec_count"], 3)
        self.assertEqual(full["status"], "LISTED")
        self.assertEqual(len(full["variants"]), 3)
        self.assertEqual({variant["status"] for variant in full["variants"]}, {"LISTED"})
        self.assertEqual(full["price_min"], "20.00")
        self.assertEqual(full["price_max"], "20.00")
        self.assertEqual(full["product"]["public_id"], str(spu.public_id))

        partial = rows[str(self.other_merchant.public_id)]
        self.assertEqual(partial["listed_spec_count"], 2)
        self.assertEqual(partial["total_spec_count"], 3)
        self.assertEqual(partial["status"], "PARTIAL")
        statuses = {variant["sku_id"]: variant["status"] for variant in partial["variants"]}
        self.assertEqual(statuses[str(skus[2].public_id)], "PLATFORM_REMOVED")
        self.assertEqual(partial["price_min"], "22.00")
        self.assertEqual(partial["price_max"], "24.00")

        # status tab 语义与旧行为一致；旧的一行一 Offer 行为不变（5 条 ACTIVE+1?）。
        listed_only = self.client.get(
            "/api/v1/admin/merchant-listings?group=spu&status=LISTED"
        ).json()
        self.assertEqual(listed_only["total"], 2)
        legacy = self.client.get("/api/v1/admin/merchant-listings").json()
        self.assertEqual(legacy["total"], 6)  # 3(A) + 2 ACTIVE + 1 平台下架(B)

    def test_group_spu_filters_by_merchant_and_keyword(self):
        spu, _skus = self.make_spu(title="聚合筛选商品", sku_count=2)
        self.make_offer(spu, sku=spu.skus.first(), merchant=self.merchant)
        by_merchant = self.client.get(
            f"/api/v1/admin/merchant-listings?group=spu&merchant={self.merchant.public_id}"
        ).json()
        self.assertEqual(by_merchant["total"], 1)
        by_q = self.client.get("/api/v1/admin/merchant-listings?group=spu&q=聚合筛选").json()
        self.assertEqual(by_q["total"], 1)
        miss = self.client.get("/api/v1/admin/merchant-listings?group=spu&q=不存在").json()
        self.assertEqual(miss["total"], 0)

    def test_batch_list_skips_platform_removed_and_unlist_is_merchant_scoped(self):
        spu, skus = self.make_spu(price="25.00", sku_count=3)
        self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )
        # 另一商家同款在售，整批下架不能波及。
        other_offer = self.make_offer(spu, sku=skus[0], merchant=self.other_merchant)

        with patch(
            "catalog.search_services.refresh_spu_search_documents", return_value=0
        ) as refresh:
            listed = self.post_json(
                f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
                {"action": "list", "merchant_id": str(self.merchant.public_id)},
            )
        self.assertEqual(listed.status_code, 200, listed.content)
        body = listed.json()
        self.assertEqual(body["listed"], 2)
        self.assertEqual(
            body["skipped"],
            [{"sku_id": str(skus[0].public_id), "reason": "REMOVED_BY_PLATFORM"}],
        )
        refresh.assert_called_with(spu)
        new_offers = Offer.objects.filter(
            merchant=self.merchant, sku__spu=spu, status=Offer.Status.ACTIVE
        )
        self.assertEqual(new_offers.count(), 2)
        # 2026-12-01 规格级口径：sku0 另一商家在售 @20.00 → 基价取该规格最低
        # ACTIVE 报价；sku1/sku2 无报价 → 回落 SPU 零售价。成本 = 基价 × (1−折扣)。
        for offer in new_offers:
            if offer.sku == skus[0]:
                self.assertEqual(offer.current_price, Decimal("20.00"))
                self.assertEqual(offer.cost_price, Decimal("20.00"))
            else:
                self.assertEqual(offer.current_price, Decimal("25.00"))
                self.assertEqual(offer.cost_price, Decimal("25.00"))
        blocked = Offer.objects.get(merchant=self.merchant, sku=skus[0])
        self.assertTrue(blocked.removed_by_platform)

        unlisted = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "unlist", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(unlisted.status_code, 200, unlisted.content)
        self.assertEqual(unlisted.json()["removed_offers"], 2)
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.merchant,
                sku__spu=spu,
                status=Offer.Status.ACTIVE,
            ).count(),
            0,
        )
        # Q4/C4：整批下架 = 商家侧下架（removed_by_platform=False，记录保留）；
        # 只有商品池下架的那条（sku0）仍是平台下架 True。
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.merchant,
                sku__spu=spu,
                status=Offer.Status.INACTIVE,
                removed_by_platform=False,
            ).count(),
            2,
        )
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.merchant,
                sku__spu=spu,
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
            ).count(),
            1,
        )
        other_offer.refresh_from_db()
        self.assertEqual(other_offer.status, Offer.Status.ACTIVE)
        self.assertTrue(AuditLog.objects.filter(action="LISTING_BATCH_REMOVED").exists())
        self.assertTrue(AuditLog.objects.filter(action="LISTING_BATCH_LISTED").exists())

    def test_batch_unlist_then_list_restores_all_offers_and_keeps_prices(self):
        """C4：整批下架（商家侧）→ 整批上架必须全部复活，价格/成本不被覆盖。"""
        spu, skus = self.make_spu(price="20.00", sku_count=3)
        first = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json()["listed"], 3)
        offers = list(
            Offer.objects.filter(merchant=self.merchant, sku__spu=spu).order_by("sku__pk")
        )
        # 模拟历史成交价 / 自定义成本：恢复后必须原样保留。
        Offer.objects.filter(pk=offers[0].pk).update(
            current_price=Decimal("15.00"),
            list_price=Decimal("18.00"),
            cost_price=Decimal("12.00"),
        )
        before = {
            offer.pk: (offer.current_price, offer.list_price, offer.cost_price)
            for offer in Offer.objects.filter(merchant=self.merchant, sku__spu=spu).order_by(
                "sku__pk"
            )
        }

        unlisted = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "unlist", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(unlisted.status_code, 200, unlisted.content)
        self.assertEqual(unlisted.json()["removed_offers"], 3)
        removed = list(
            Offer.objects.filter(merchant=self.merchant, sku__spu=spu).order_by("sku__pk")
        )
        self.assertEqual({offer.status for offer in removed}, {Offer.Status.INACTIVE})
        self.assertEqual({offer.removed_by_platform for offer in removed}, {False})
        self.assertTrue(all(offer.removed_at for offer in removed))

        # 聚合：全部为商家侧下架 → REMOVED + variants UNLISTED（不是 PLATFORM_REMOVED）。
        row = self.client.get(
            f"/api/v1/admin/merchant-listings?group=spu&merchant={self.merchant.public_id}"
        ).json()["items"][0]
        self.assertEqual(row["status"], "REMOVED")
        self.assertEqual(row["listed_spec_count"], 0)
        self.assertEqual({variant["status"] for variant in row["variants"]}, {"UNLISTED"})
        self.assertEqual({variant["removed_by_platform"] for variant in row["variants"]}, {False})

        listed = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(listed.status_code, 200, listed.content)
        self.assertEqual(listed.json()["listed"], 3)  # C4：全部复活
        self.assertEqual(listed.json()["skipped"], [])
        after = {
            offer.pk: (offer.current_price, offer.list_price, offer.cost_price)
            for offer in Offer.objects.filter(merchant=self.merchant, sku__spu=spu).order_by(
                "sku__pk"
            )
        }
        self.assertEqual(after, before)  # 价格/成本未被覆盖
        self.assertEqual(
            Offer.objects.filter(
                merchant=self.merchant, sku__spu=spu, status=Offer.Status.ACTIVE
            ).count(),
            3,
        )
        row = self.client.get(
            f"/api/v1/admin/merchant-listings?group=spu&merchant={self.merchant.public_id}"
        ).json()["items"][0]
        self.assertEqual(row["status"], "LISTED")
        self.assertEqual({variant["status"] for variant in row["variants"]}, {"LISTED"})

    def test_pool_sku_removal_is_not_revived_by_admin_batch_list(self):
        """隔离：商品池规格级下架（removed_by_platform=True）不能被管理端整批上架复活。"""
        spu, skus = self.make_spu(sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant)
        self.make_offer(spu, sku=skus[1], merchant=self.merchant)
        pool_remove = self.post_json(
            f"/api/v1/admin/skus/{skus[1].public_id}/actions", {"action": "unpublish"}
        )
        self.assertEqual(pool_remove.status_code, 200, pool_remove.content)
        blocked = Offer.objects.get(merchant=self.merchant, sku=skus[1])
        self.assertEqual(blocked.status, Offer.Status.INACTIVE)
        self.assertTrue(blocked.removed_by_platform)

        unlist = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "unlist", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(unlist.status_code, 200, unlist.content)
        # 整批下架只命中还在售的 sku0，平台下架的 sku1 不受影响。
        self.assertEqual(unlist.json()["removed_offers"], 1)
        still_blocked = Offer.objects.get(merchant=self.merchant, sku=skus[1])
        self.assertEqual(still_blocked.status, Offer.Status.INACTIVE)
        self.assertTrue(still_blocked.removed_by_platform)

        listed = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(listed.status_code, 200, listed.content)
        body = listed.json()
        self.assertEqual(body["listed"], 1)  # 只复活商家侧下架的 sku0
        self.assertEqual(
            body["skipped"],
            [{"sku_id": str(skus[1].public_id), "reason": "REMOVED_BY_PLATFORM"}],
        )
        blocked.refresh_from_db()
        self.assertEqual(blocked.status, Offer.Status.INACTIVE)
        self.assertTrue(blocked.removed_by_platform)
        row = self.client.get(
            f"/api/v1/admin/merchant-listings?group=spu&merchant={self.merchant.public_id}"
        ).json()["items"][0]
        statuses = {variant["sku_id"]: variant["status"] for variant in row["variants"]}
        self.assertEqual(statuses[str(skus[0].public_id)], "LISTED")
        self.assertEqual(statuses[str(skus[1].public_id)], "PLATFORM_REMOVED")
        self.assertEqual(row["status"], "PARTIAL")

    def test_single_remove_is_merchant_side_and_batch_list_restores_it(self):
        """旧单条下架同入口语义：商家侧下架，可被整批上架恢复。"""
        spu, skus = self.make_spu(sku_count=2)
        first = self.make_offer(spu, sku=skus[0], merchant=self.merchant)
        self.make_offer(spu, sku=skus[1], merchant=self.merchant)
        removed = self.post_json(
            f"/api/v1/admin/merchant-listings/{first.public_id}/actions",
            {"action": "remove"},
        )
        self.assertEqual(removed.status_code, 200, removed.content)
        first.refresh_from_db()
        self.assertEqual(first.status, Offer.Status.INACTIVE)
        self.assertFalse(first.removed_by_platform)
        self.assertIsNotNone(first.removed_at)

        listed = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(listed.status_code, 200, listed.content)
        first.refresh_from_db()
        self.assertEqual(first.status, Offer.Status.ACTIVE)
        self.assertIsNone(first.removed_at)
        self.assertFalse(first.removed_by_platform)

    def test_batch_actions_require_merchant_and_existing_product(self):
        spu, _skus = self.make_spu(sku_count=1)
        missing_merchant = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions", {"action": "list"}
        )
        self.assertEqual(missing_merchant.status_code, 400)
        self.assertEqual(missing_merchant.json()["error"]["code"], "FIELD_REQUIRED")
        unknown_merchant = self.post_json(
            f"/api/v1/admin/merchant-listings/{spu.public_id}/actions",
            {"action": "list", "merchant_id": "JYMNOTEXIST"},
        )
        self.assertEqual(unknown_merchant.status_code, 404)
        self.assertEqual(unknown_merchant.json()["error"]["code"], "MERCHANT_NOT_FOUND")
        unknown_product = self.post_json(
            "/api/v1/admin/merchant-listings/00000000-0000-0000-0000-000000000000/actions",
            {"action": "list", "merchant_id": str(self.merchant.public_id)},
        )
        self.assertEqual(unknown_product.status_code, 404)
        self.assertEqual(unknown_product.json()["error"]["code"], "PRODUCT_NOT_FOUND")


class MerchantSkuConsistencyTests(MultiSkuDataMixin, TestCase):
    def setUp(self):
        super().setUp()
        role = MerchantRole.objects.get(code="merchant_owner")
        self.staff = StaffAccount.objects.create(
            email="sku-seller@joybuy.test", display_name="规格店长", status="ACTIVE"
        )
        self.staff.set_password("Seller#2026pass")
        self.staff.save()
        MerchantMembership.objects.create(
            merchant=self.merchant, staff=self.staff, role=role, status="ACTIVE"
        )
        token, _session = create_staff_session(
            staff=self.staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_staff_session"] = token

    def _get(self, path):
        return self.client.get(path, HTTP_X_MERCHANT_ID=str(self.merchant.public_id))

    def _post(self, path, payload=None):
        return self.client.post(
            path,
            data=json.dumps(payload or {}),
            content_type="application/json",
            HTTP_X_MERCHANT_ID=str(self.merchant.public_id),
        )

    def test_catalog_products_expose_sku_total_and_listable_count(self):
        spu, skus = self.make_spu(title="徽标商品", sku_count=3)
        self.make_offer(
            spu,
            sku=skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )
        for index in range(3):
            self.make_spu(title=f"填充商品{index}", sku_count=2)

        payload = self._get("/api/v1/merchant/catalog/products?page_size=8").json()
        rows = {row["id"]: row for row in payload["items"]}
        target = rows[str(spu.public_id)]
        self.assertEqual(target["sku_total"], 3)
        self.assertEqual(target["listable_sku_count"], 2)  # 平台下架的 1 个不可上架
        fill = next(row for row in payload["items"] if row["name"] == "填充商品0")
        self.assertEqual(fill["sku_total"], 2)
        self.assertEqual(fill["listable_sku_count"], 2)

    def test_catalog_products_exclude_spu_without_listable_specs(self):
        """「下架 ≠ 删除」续（2026-12-04）：全部规格被平台下架的 SPU 不在上架中心出卡。

        判定必须与卡片徽标 listable_sku_count 同口径；列表在 SQL 里过滤，
        total 与实际行数一致（不是前端按页裁剪）。
        """
        hidden, hidden_skus = self.make_spu(title="全部下架商品", sku_count=2)
        for sku in hidden_skus:
            self.make_offer(
                hidden,
                sku=sku,
                merchant=self.merchant,
                status=Offer.Status.INACTIVE,
                removed_by_platform=True,
            )
        kept, kept_skus = self.make_spu(title="部分下架商品", sku_count=2)
        self.make_offer(
            kept,
            sku=kept_skus[0],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )

        payload = self._get("/api/v1/merchant/catalog/products?page_size=8").json()
        ids = [row["id"] for row in payload["items"]]
        self.assertNotIn(str(hidden.public_id), ids)
        self.assertIn(str(kept.public_id), ids)
        self.assertEqual(payload["total"], len(ids))

    def test_catalog_products_query_count_is_page_size_independent(self):
        for index in range(6):
            spu, _skus = self.make_spu(title=f"分页商品{index}", sku_count=2)
            self.make_offer(spu, sku=spu.skus.first(), merchant=self.merchant)
        # 先预热 ContentType 等进程级缓存，避免首次请求多 1 条查询造成误判。
        self._get("/api/v1/merchant/catalog/products?page_size=1")
        with CaptureQueriesContext(connection) as small:
            self._get("/api/v1/merchant/catalog/products?page_size=2")
        with CaptureQueriesContext(connection) as large:
            self._get("/api/v1/merchant/catalog/products?page_size=8")
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))

    def test_catalog_product_detail_exposes_per_sku_listable_and_removed_flags(self):
        spu, skus = self.make_spu(price="20.00", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant, price="18.00", cost="16.00")
        self.make_offer(
            spu,
            sku=skus[1],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )

        payload = self._get(f"/api/v1/merchant/catalog/products/{spu.public_id}").json()["product"]
        self.assertEqual(payload["sku_count"], 2)
        self.assertEqual(payload["sku_total"], 2)
        self.assertEqual(payload["listable_sku_count"], 1)
        rows = {row["id"]: row for row in payload["skus"]}
        listed = rows[str(skus[0].public_id)]
        self.assertEqual(listed["price"], "18.00")
        self.assertEqual(listed["cost"], "16.00")
        self.assertTrue(listed["listed"])
        self.assertTrue(listed["listable"])
        blocked = rows[str(skus[1].public_id)]
        self.assertTrue(blocked["removed_by_platform"])
        self.assertFalse(blocked["listable"])

    def test_listings_group_spu_variants_only_include_listed_specs(self):
        spu, skus = self.make_spu(sku_count=3)
        self._post("/api/v1/merchant/listings", {"product_id": str(spu.public_id)})
        offers = list(
            Offer.objects.filter(merchant=self.merchant, sku__spu=spu).order_by("sku__pk")
        )
        now = timezone.now()
        # Q9：商家端完全隐藏已下架规格（商家下架 + 平台下架各一条）。
        Offer.objects.filter(pk=offers[0].pk).update(status=Offer.Status.INACTIVE, removed_at=now)
        Offer.objects.filter(pk=offers[1].pk).update(
            status=Offer.Status.INACTIVE, removed_at=now, removed_by_platform=True
        )

        payload = self._get("/api/v1/merchant/listings?group=spu").json()
        self.assertEqual(payload["total"], 1)
        row = payload["items"][0]
        self.assertEqual(row["sku_count"], 1)
        self.assertEqual(row["total_sku_count"], 3)
        self.assertEqual(row["listed_count"], 1)
        self.assertEqual(row["status"], "PARTIAL")
        self.assertEqual(len(row["variants"]), 1)
        self.assertEqual(row["variants"][0]["sku_id"], str(skus[2].public_id))
        self.assertEqual(row["variants"][0]["status"], "LISTED")
        hidden_ids = {str(offers[0].public_id), str(offers[1].public_id)}
        self.assertFalse(hidden_ids & {variant["offer_id"] for variant in row["variants"]})


def _load_script(name):
    path = SCRIPT_DIR / f"{name}.py"
    module_name = f"_multi_sku_align_{name}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


class AlignmentScriptTests(MultiSkuDataMixin, TestCase):
    """对齐脚本：DRY_RUN 不写库、apply 只补缺失规格、rollback 按快照还原。"""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.report = _load_script("report_partial")
        cls.align = _load_script("align_partial")
        cls.rollback = _load_script("rollback_align")
        cls.verify = _load_script("verify_after")

    def _pair_for(self, spu):
        collection = self.report.collect_partial_pairs()
        for pair in collection["pairs"]:
            if pair[1].pk == spu.pk:
                return collection, pair
        return collection, None

    def test_report_dry_run_and_apply_only_fill_missing_specs(self):
        spu, skus = self.make_spu(price="20.00", sku_count=3)
        # 已在售规格带自定义成交价 15.00：补齐不得覆盖。
        existing = self.make_offer(
            spu, sku=skus[0], merchant=self.merchant, status=Offer.Status.ACTIVE, price="15.00"
        )

        collection, pair = self._pair_for(spu)
        self.assertIsNotNone(pair)
        self.assertEqual(len(pair[2]), 3)  # 可售规格
        self.assertEqual(len(pair[3]), 1)  # 在售规格

        # DRY_RUN：只生成快照，不写库。
        snapshot = self.align.plan_snapshot([pair], market=self.market)
        self.assertEqual(len(snapshot["entries"]), 2)
        self.assertEqual({entry["action"] for entry in snapshot["entries"]}, {"CREATE"})
        self.assertEqual(Offer.objects.filter(merchant=self.merchant, sku__spu=spu).count(), 1)

        created, revived, summary = self.align.apply_plan(
            [pair], market=self.market, snapshot=snapshot
        )
        self.assertEqual(len(created), 2)
        self.assertEqual(revived, [])
        self.assertEqual(summary["recheck_failed"], [])
        existing.refresh_from_db()
        self.assertEqual(existing.current_price, Decimal("15.00"))  # 已 ACTIVE 的不动
        self.assertEqual(existing.cost_price, Decimal("20.00"))
        for sku in skus[1:]:
            offer = Offer.objects.get(merchant=self.merchant, sku=sku)
            self.assertEqual(offer.status, Offer.Status.ACTIVE)
            self.assertEqual(offer.current_price, Decimal("20.00"))
            self.assertEqual(offer.cost_price, Decimal("20.00"))

        result = self.verify.verify()
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["partial_pairs"], 0)

        # 按快照回滚：新建的 Offer 删除，数据回到补齐前。
        ledger = {"created": created, "revived": revived, "snapshot_entries": 2}
        dry = self.rollback.rollback(ledger, apply=False)
        self.assertEqual(dry["created_offers"], 2)
        self.assertEqual(Offer.objects.filter(merchant=self.merchant, sku__spu=spu).count(), 3)
        applied = self.rollback.rollback(ledger, apply=True)
        self.assertEqual(applied["deleted"], 2)
        self.assertEqual(Offer.objects.filter(merchant=self.merchant, sku__spu=spu).count(), 1)
        existing.refresh_from_db()
        self.assertEqual(existing.current_price, Decimal("15.00"))

    def test_apply_revives_merchant_unlisted_offer_and_rollback_restores_prestate(self):
        spu, skus = self.make_spu(price="20.00", sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant, status=Offer.Status.ACTIVE)
        dormant = self.make_offer(
            spu,
            sku=skus[1],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            price="11.00",
            cost="9.00",
        )
        Offer.objects.filter(pk=dormant.pk).update(removed_by_platform=False, removed_at=None)

        collection, pair = self._pair_for(spu)
        snapshot = self.align.plan_snapshot([pair], market=self.market)
        self.assertEqual(snapshot["entries"][0]["action"], "REVIVE")
        created, revived, summary = self.align.apply_plan(
            [pair], market=self.market, snapshot=snapshot
        )
        self.assertEqual(created, [])
        self.assertEqual(len(revived), 1)
        dormant.refresh_from_db()
        self.assertEqual(dormant.status, Offer.Status.ACTIVE)
        self.assertEqual(dormant.current_price, Decimal("20.00"))
        self.assertEqual(summary["recheck_failed"], [])

        ledger = {"created": [], "revived": revived, "snapshot_entries": 1}
        self.rollback.rollback(ledger, apply=True)
        dormant.refresh_from_db()
        self.assertEqual(dormant.status, Offer.Status.INACTIVE)
        self.assertEqual(dormant.current_price, Decimal("11.00"))
        self.assertEqual(dormant.cost_price, Decimal("9.00"))
        self.assertFalse(dormant.removed_by_platform)
        self.assertIsNone(dormant.removed_at)

    def test_apply_skips_platform_removed_specs(self):
        spu, skus = self.make_spu(sku_count=2)
        self.make_offer(spu, sku=skus[0], merchant=self.merchant, status=Offer.Status.ACTIVE)
        self.make_offer(
            spu,
            sku=skus[1],
            merchant=self.merchant,
            status=Offer.Status.INACTIVE,
            removed_by_platform=True,
        )
        collection = self.report.collect_partial_pairs()
        # 平台下架的规格从「可售」里扣除，这对已没有缺口，不应出现在盘点里。
        self.assertFalse([pair for pair in collection["pairs"] if pair[1].pk == spu.pk])
        snapshot = self.align.plan_snapshot(collection["pairs"], market=self.market)
        self.assertEqual(snapshot["entries"], [])
