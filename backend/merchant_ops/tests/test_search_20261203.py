"""2026-12-03 商品名搜索加速 / 商品参数双分支 / 返佣档位标签的针对性单测。"""

from decimal import Decimal

from django.db import connection
from django.db.models import Q
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.utils import timezone

from accounts_staff.models import (
    PlatformPermission,
    PlatformRole,
    StaffAccount,
    StaffRoleAssignment,
)
from accounts_staff.services import create_staff_session
from catalog.models import Sku, Spu, SpuTranslation
from merchant_ops.search_utils import (
    _normalised_title,
    title_match_spu_ids,
)
from merchant_ops.views_service import _tier_label
from merchants.models import Merchant
from offers.models import Currency, Market, Offer


class _Program:
    tiers = [
        {"min": "0", "rate": "1"},
        {"min": "10000", "rate": "2"},
        {"min": "50000", "rate": "3"},
    ]


class TierLabelTests(SimpleTestCase):
    def _label(self, shipped, rate, locale="zh"):
        commission = type(
            "Commission", (), {"shipped_amount": Decimal(shipped), "rate": Decimal(rate)}
        )()
        return _tier_label(commission, _Program(), locale=locale)

    def test_hit_tier_includes_interval_and_rate(self):
        # 2026-12-04：档位改为左闭右开区间展示（docs/25 推荐返佣细则）；
        # M6：第一档「低于 10,000」、最高档「50,000 以上」（不再用 0–9,999 / 50,000+）。
        self.assertEqual(self._label("52000", "3"), "50,000 以上 · 3%")
        self.assertEqual(self._label("10000", "2"), "10,000–49,999 · 2%")
        self.assertEqual(self._label("0", "1"), "低于 10,000 · 1%")

    def test_tier_labels_support_english_locale(self):
        # M6：后端按 locale 输出中/英两种；英文为 Below / and above。
        self.assertEqual(self._label("52000", "3", locale="en"), "50,000 and above · 3%")
        self.assertEqual(self._label("10000", "2", locale="en-GB"), "10,000–49,999 · 2%")
        self.assertEqual(self._label("0", "1", locale="en"), "Below 10,000 · 1%")

    def test_missing_or_changed_tier_falls_back_to_rate(self):
        # 规则已改成 2%，而快照是 3% → 不展示新档位区间，避免把旧快照说错。
        self.assertEqual(self._label("52000", "2"), "2%")
        self.assertEqual(self._label("25000", "2.5"), "2.5%")


class TitleSearchImplementationTests(TransactionTestCase):
    """用 TransactionTestCase：InnoDB FULLTEXT 索引对新行在提交前不可见，
    普通 TestCase 的事务会一直走 LIKE 回退（结果仍正确，但测不到 MATCH 分支）。"""
    def setUp(self):
        self.iphone = self._spu("Apple iPhone 18 256G")
        self.coffee = self._spu("Coffee Beans Roasted 1kg")
        self.laptop = self._spu("笔记本电脑 Pro 14")
        self.phone_case = self._spu("手机壳 透明")

    def _spu(self, title):
        spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("10.00"))
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=title)
        return spu

    def _like_ids(self, query):
        from merchant_ops.search_utils import normalise_search_text

        raw = query.strip()
        compact = normalise_search_text(raw)
        condition = Q(title__icontains=raw)
        if compact and compact != raw.lower():
            condition |= Q(title__icontains=compact)
        if compact:
            condition |= Q(_norm__contains=compact)
        return set(
            SpuTranslation.objects.annotate(_norm=_normalised_title())
            .filter(condition)
            .values_list("spu_id", flat=True)
        )

    def _ids(self, query):
        return {row["spu_id"] for row in title_match_spu_ids(query)}

    def test_short_query_keeps_like_and_same_result(self):
        sql = str(title_match_spu_ids("co").query)
        self.assertNotIn("MATCH(", sql)
        self.assertEqual(self._ids("co"), self._like_ids("co"))
        self.assertIn(self.coffee.pk, self._ids("co"))

    def test_long_queries_match_like_exactly(self):
        for query in ("iphone", "iPhone 18", "iphone18", "coffee beans", "笔记本电脑", "手机"):
            with self.subTest(query=query):
                self.assertEqual(self._ids(query), self._like_ids(query))

    def test_compact_query_still_hits_spaced_title(self):
        self.assertIn(self.iphone.pk, self._ids("iphone18"))
        self.assertIn(self.iphone.pk, self._ids("iPhone-18"))

    def test_mysql_uses_fulltext_for_long_query(self):
        if connection.vendor != "mysql":
            self.skipTest("FULLTEXT 只在 MySQL 上启用")
        sql = str(title_match_spu_ids("iphone").query)
        self.assertIn("MATCH(", sql)
        self.assertIn("IN BOOLEAN MODE", sql)


class MerchantListingsProductParamTests(TestCase):
    """``product`` 参数：UUID 精确匹配，其它形态按商品名搜索（不再 400）。"""

    def setUp(self):
        self.currency = Currency.objects.get(code="GBP")
        self.market = Market.objects.get(code="GB")
        self.merchant = Merchant.objects.create(
            slug="listing-product-param",
            display_name="参数测试店铺",
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
        )
        self.staff = self._login(["catalog.listings.view", "catalog.listings.manage"])
        self.spu = Spu.objects.create(status=Spu.Status.ACTIVE, retail_price=Decimal("20.00"))
        SpuTranslation.objects.create(spu=self.spu, locale="zh-CN", title="Picker 18 演示商品")
        sku = Sku.objects.create(
            spu=self.spu, specification={}, specification_signature="picker-18"
        )
        self.offer = Offer.objects.create(
            merchant=self.merchant,
            sku=sku,
            market=self.market,
            currency=self.currency,
            current_price=Decimal("20.00"),
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )

    def _login(self, permissions):
        role, _ = PlatformRole.objects.update_or_create(
            code="product-param-role", defaults={"name": "Product param", "is_system": False}
        )
        perms = [
            PlatformPermission.objects.get_or_create(code=code, defaults={"name": code})[0]
            for code in permissions
        ]
        role.permissions.set(perms)
        staff, _ = StaffAccount.objects.get_or_create(
            email="product-param@joybuy.test",
            defaults={
                "display_name": "参数测试管理员",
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

    def test_uuid_still_matches_exactly(self):
        response = self.client.get(
            f"/api/v1/admin/merchant-listings?product={self.spu.public_id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["items"]), 1)

    def test_name_falls_back_to_title_search_instead_of_400(self):
        for url in (
            "/api/v1/admin/merchant-listings?product=Picker%2018",
            "/api/v1/admin/merchant-listings?group=spu&product=picker18",
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["total"], 1)
