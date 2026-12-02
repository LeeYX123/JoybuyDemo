"""C-14 关注商家：接口契约 + 幂等 + 负值保护 + 未登录 401 + 列表倒序。"""

from datetime import timedelta

from django.test import Client, TestCase
from django.utils import timezone

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from catalog.models import Sku, Spu, SpuTranslation
from merchants.models import Merchant, MerchantFollower
from merchants.services import follow_merchant
from offers.models import Currency, Market, Offer


class FollowTestBase(TestCase):
    def setUp(self):
        self.client = Client()
        self.account = self._buyer("follow-1@joybuy.test")
        self.other = self._buyer("follow-2@joybuy.test")
        self.merchant = self._merchant("follow-shop", "关注测试店")
        self.merchant_b = self._merchant("follow-shop-b", "第二家店")
        self.login(self.account)

    # --- fixtures ---------------------------------------------------
    def _buyer(self, email):
        account, _ = BuyerAccount.objects.get_or_create(
            email=email, defaults={"status": BuyerAccount.Status.ACTIVE}
        )
        return account

    def login(self, account):
        token, _session = create_buyer_session(
            account=account, ip_address="127.0.0.1", user_agent="test-agent"
        )
        self.client.cookies["joybuy_buyer_session"] = token

    def _merchant(self, slug, name, *, followers=0):
        merchant = Merchant.objects.create(
            slug=slug,
            display_name=name,
            onboarding_status=Merchant.OnboardingStatus.ACTIVE,
            followers=followers,
        )
        spu = Spu.objects.create(status=Spu.Status.ACTIVE)
        SpuTranslation.objects.create(spu=spu, locale="zh-CN", title=f"{name}商品")
        sku = Sku.objects.create(spu=spu, specification={}, specification_signature=f"sig-{slug}")
        currency, _ = Currency.objects.get_or_create(
            code="GBP", defaults={"name": "Pound", "symbol": "£"}
        )
        market, _ = Market.objects.get_or_create(
            code="GB",
            defaults={
                "name": "United Kingdom",
                "default_locale": "en-GB",
                "time_zone": "Europe/London",
                "default_currency": currency,
            },
        )
        Offer.objects.create(
            merchant=merchant,
            sku=sku,
            market=market,
            currency=currency,
            current_price="9.90",
            list_price="9.90",
            status=Offer.Status.ACTIVE,
            listed_at=timezone.now(),
        )
        return merchant

    # --- helpers ----------------------------------------------------
    def detail(self, key):
        response = self.client.get(f"/api/v1/merchants/{key}")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["merchant"]

    def follow(self, key):
        return self.client.post(f"/api/v1/merchants/{key}/follow")

    def unfollow(self, key):
        return self.client.delete(f"/api/v1/merchants/{key}/follow")

    def followed_list(self):
        response = self.client.get("/api/v1/account/followed-merchants")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["items"]


class FollowContractTests(FollowTestBase):
    def test_detail_exposes_follower_fields(self):
        payload = self.detail(self.merchant.public_id)
        self.assertEqual(payload["follower_count"], 0)
        self.assertFalse(payload["is_following"])
        # 旧字段仍然在，且等于总量（人工 0 + 真实 0）。
        self.assertEqual(payload["followers_total"], 0)

    def test_detail_by_slug_still_works(self):
        self.assertEqual(self.detail(self.merchant.slug)["id"], str(self.merchant.public_id))

    def test_follow_increments_once_and_is_idempotent(self):
        response = self.follow(self.merchant.public_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"follower_count": 1, "is_following": True})

        # 连续点 5 次只 +1（C-14 验收：幂等以 (buyer, merchant) 唯一约束保证）。
        for _ in range(5):
            response = self.follow(self.merchant.public_id)
            self.assertEqual(response.json(), {"follower_count": 1, "is_following": True})
        self.assertEqual(MerchantFollower.objects.count(), 1)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.follower_count, 1)
        self.assertEqual(self.detail(self.merchant.public_id)["is_following"], True)

    def test_unfollow_decrements_and_is_idempotent(self):
        self.follow(self.merchant.public_id)
        response = self.unfollow(self.merchant.public_id)
        self.assertEqual(response.json(), {"follower_count": 0, "is_following": False})
        # 未关注再调：幂等，且不会变成负数。
        for _ in range(3):
            response = self.unfollow(self.merchant.public_id)
            self.assertEqual(response.json(), {"follower_count": 0, "is_following": False})
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.follower_count, 0)
        self.assertEqual(MerchantFollower.objects.count(), 0)

    def test_unfollow_never_negative_even_if_counter_drifted(self):
        Merchant.objects.filter(pk=self.merchant.pk).update(follower_count=0)
        response = self.unfollow(self.merchant.public_id)
        self.assertEqual(response.json()["follower_count"], 0)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.follower_count, 0)

    def test_manual_followers_are_added_to_total(self):
        """C-14 与 A-05 分账：真实关注 + 人工调整都在总量里，来源可区分。"""

        Merchant.objects.filter(pk=self.merchant.pk).update(followers=10)
        response = self.follow(self.merchant.public_id)
        self.assertEqual(response.json()["follower_count"], 11)
        self.merchant.refresh_from_db()
        self.assertEqual(self.merchant.followers, 10)  # 人工调整不被真实关注改写
        self.assertEqual(self.merchant.follower_count, 1)  # 真实关注单独计数

    def test_followed_list_orders_by_followed_at_desc(self):
        self.follow(self.merchant.public_id)
        self.follow(self.merchant_b.public_id)
        # 手动错开关注时间，保证倒序判定与时钟精度无关。
        rows = list(MerchantFollower.objects.order_by("pk"))
        MerchantFollower.objects.filter(pk=rows[0].pk).update(
            created_at=timezone.now() - timedelta(minutes=10)
        )
        items = self.followed_list()
        self.assertEqual([item["name"] for item in items], ["第二家店", "关注测试店"])
        self.assertEqual(
            set(items[0].keys()),
            {"public_id", "slug", "name", "avatar", "followed_at", "follower_count"},
        )
        self.assertEqual(items[0]["public_id"], str(self.merchant_b.public_id))

    def test_other_buyer_follow_is_independent(self):
        self.follow(self.merchant.public_id)
        self.login(self.other)
        self.assertFalse(self.detail(self.merchant.public_id)["is_following"])
        response = self.follow(self.merchant.public_id)
        self.assertEqual(response.json()["follower_count"], 2)

    def test_daily_stat_bumped_for_trend(self):
        from merchants.models import MerchantDailyStat

        self.follow(self.merchant.public_id)
        row = MerchantDailyStat.objects.get(merchant=self.merchant)
        self.assertEqual(row.followers_delta, 1)


class FollowAuthTests(FollowTestBase):
    def setUp(self):
        super().setUp()
        self.client.cookies.clear()

    def test_follow_requires_login(self):
        self.assertEqual(self.follow(self.merchant.public_id).status_code, 401)
        self.assertEqual(self.unfollow(self.merchant.public_id).status_code, 401)

    def test_followed_list_requires_login(self):
        response = self.client.get("/api/v1/account/followed-merchants")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"]["code"], "AUTH_REQUIRED")

    def test_anonymous_detail_is_following_false(self):
        payload = self.detail(self.merchant.public_id)
        self.assertFalse(payload["is_following"])

    def test_unknown_merchant_404(self):
        self.login(self.account)
        response = self.follow("JYM0000000000")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "MERCHANT_NOT_FOUND")


class FollowServiceTests(FollowTestBase):
    def test_service_is_idempotent_without_http(self):
        merchant, created = follow_merchant(buyer=self.account, merchant=self.merchant)
        self.assertTrue(created)
        merchant, created = follow_merchant(buyer=self.account, merchant=self.merchant)
        self.assertFalse(created)
        merchant.refresh_from_db()
        self.assertEqual(merchant.follower_count, 1)
