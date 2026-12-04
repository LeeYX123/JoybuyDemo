"""2026-12-04 商家端数据英文本地化（用户 5 条口径）的针对性测试。

覆盖点（对应用户拍板）：
1. 口径 1-3：商品名 / 描述 / SKU 规格值按请求语言下发；缺译文回退原文；
   单位口径（inch→英寸）只在中文生效；不写库。
2. 口径 4-5：普通通知原文照发；好评通知除评论正文外都要本地化（标题固定话术、
   商品名、规格），运营自定义标题原样。
3. 口径 6：售后固定枚举（kind/state）以代码下发由前端词典翻译，买家自定义
   issue/progress 原样。
4. 口径 7：活动参与记录的固定状态 label 按语言下发，活动名（运营自定义）原样。
"""

from datetime import date

from django.test import TestCase

from catalog.merchant_category_labels import merchant_category_label
from catalog.models import SkuSpecificationTranslation, Spu
from merchant_ops.models import (
    AfterSale,
    MerchantActivity,
    MerchantActivityParticipation,
)
from merchant_ops.tests.test_merchant_modules import MerchantModuleTestBase
from notifications.models import MerchantNotification
from offers.models import Locale

EN_TITLE = "Demo Product (EN)"
ZH_TITLE = "演示商品"
EN_DESCRIPTION = "English description from the translation table."


class MerchantDataLocalizationBase(MerchantModuleTestBase):
    def setUp(self):
        super().setUp()
        self.zh_locale = Locale.objects.get(code="zh-CN")
        self.order = self.make_order()
        self.item = self.order.items.first()
        self.spu = self.item.offer.sku.spu
        # S09：商品池不展示「未分类」，测试要覆盖池子必须给主类目。
        Spu.objects.filter(pk=self.spu.pk).update(merchant_category="ELECTRONICS")
        self.spu.refresh_from_db()
        # 标题：中文原文 + 英文译文；描述只有英文译文（zh 走回退链拿英文）。
        self._upsert_translation("zh-CN", ZH_TITLE, "")
        self._upsert_translation("en-GB", EN_TITLE, EN_DESCRIPTION)
        # 规格：源数据英文，中文译文存在（与 dev 库现状一致）。
        self.sku = self.item.offer.sku
        self.sku.specification = {"Colour": "Black", "Size": "50 Inch"}
        self.sku.save(update_fields=["specification"])
        SkuSpecificationTranslation.objects.update_or_create(
            sku=self.sku,
            locale=self.zh_locale,
            defaults={"specification": {"颜色": "黑色", "尺寸": "50 Inch"}},
        )
        self.item.title = ZH_TITLE
        self.item.save(update_fields=["title"])

    def _upsert_translation(self, locale, title, description):
        from catalog.models import SpuTranslation

        SpuTranslation.objects.update_or_create(
            spu=self.spu,
            locale=locale,
            defaults={"title": title, "description": description},
        )

    def _lang(self, path, locale):
        return self.client.get(
            path,
            HTTP_X_MERCHANT_ID=str(self.shop.public_id),
            HTTP_ACCEPT_LANGUAGE=locale,
        )


class ProductContentLocalizationTests(MerchantDataLocalizationBase):
    def test_pool_card_description_and_name_follow_locale(self):
        zh = self.get("/api/v1/merchant/catalog/products?page=1&page_size=8").json()
        en = self._lang(
            "/api/v1/merchant/catalog/products?page=1&page_size=8", "en-GB"
        ).json()
        zh_row = next(row for row in zh["items"] if row["id"] == str(self.spu.public_id))
        en_row = next(row for row in en["items"] if row["id"] == str(self.spu.public_id))
        self.assertEqual(zh_row["name"], ZH_TITLE)
        self.assertEqual(en_row["name"], EN_TITLE)
        # 中文请求没有 zh 描述译文 → 回退链拿到 en-GB（源语言）。
        self.assertEqual(zh_row["description"], EN_DESCRIPTION)
        self.assertEqual(en_row["description"], EN_DESCRIPTION)

    def test_pool_without_description_translation_falls_back_to_source(self):
        Spu.objects.filter(pk=self.spu.pk).update(description="原文描述")
        from catalog.models import SpuTranslation

        SpuTranslation.objects.filter(spu=self.spu).update(description="")
        en = self._lang(
            "/api/v1/merchant/catalog/products?page=1&page_size=8", "en-GB"
        ).json()
        row = next(row for row in en["items"] if row["id"] == str(self.spu.public_id))
        self.assertEqual(row["description"], "原文描述")

    def test_pool_detail_description_and_sku_specification_follow_locale(self):
        path = f"/api/v1/merchant/catalog/products/{self.spu.public_id}"
        zh = self.get(path).json()["product"]
        en = self._lang(path, "en-GB").json()["product"]
        self.assertEqual(zh["description"], EN_DESCRIPTION)
        self.assertEqual(en["description"], EN_DESCRIPTION)
        # 中文：规格译文 + inch→英寸；英文：原文规格（无 en 译文，回退源数据）。
        self.assertEqual(zh["skus"][0]["specification"]["颜色"], "黑色")
        self.assertEqual(zh["skus"][0]["specification"]["尺寸"], "50 英寸")
        self.assertEqual(
            en["skus"][0]["specification"], {"Colour": "Black", "Size": "50 Inch"}
        )

    def test_listings_variants_specification_follow_locale(self):
        path = "/api/v1/merchant/listings?page=1&page_size=8&group=spu"
        zh = self.get(path).json()
        en = self._lang(path, "en-GB").json()
        zh_row = next(row for row in zh["items"] if row["product_id"] == str(self.spu.public_id))
        en_row = next(row for row in en["items"] if row["product_id"] == str(self.spu.public_id))
        self.assertEqual(zh_row["variants"][0]["specification"]["颜色"], "黑色")
        self.assertEqual(en_row["variants"][0]["specification"]["Colour"], "Black")
        self.assertEqual(zh_row["description"], EN_DESCRIPTION)

    def test_order_detail_item_specification_follows_locale(self):
        path = f"/api/v1/merchant/orders/{self.order.public_id}"
        zh = self.get(path).json()["order"]
        en = self._lang(path, "en-GB").json()["order"]
        self.assertEqual(zh["items"][0]["title"], ZH_TITLE)
        self.assertIn("颜色: 黑色", zh["items"][0]["specification"])
        self.assertEqual(en["items"][0]["title"], EN_TITLE)
        self.assertIn("Colour: Black", en["items"][0]["specification"])

    def test_inch_unit_display_only_for_chinese(self):
        path = f"/api/v1/merchant/orders/{self.order.public_id}"
        zh = self.get(path).json()["order"]
        en = self._lang(path, "en-GB").json()["order"]
        # 中文：规格译文里的 inch → 英寸（与商城端口径一致）；英文原样。
        self.assertIn("50 英寸", zh["items"][0]["specification"])
        self.assertIn("50 Inch", en["items"][0]["specification"])


class ReviewNotificationLocalizationTests(MerchantDataLocalizationBase):
    def _make_review(self, *, title="您收到一个商品好评", content="很好用"):
        return MerchantNotification.objects.create(
            merchant=self.shop,
            kind=MerchantNotification.Kind.REVIEW,
            title=title,
            content=content,
            spu=self.spu,
            order=self.order,
            rating=5,
            product_snapshot={
                "product_id": str(self.spu.public_id),
                "title": ZH_TITLE,
                "quantity": 2,
                "unit_price": "20.00",
            },
        )

    def test_review_title_product_and_spec_localized_content_untouched(self):
        self._make_review()
        path = "/api/v1/merchant/notifications?page=1&page_size=8"
        zh = self.get(path).json()["items"][0]
        en = self._lang(path, "en-GB").json()["items"][0]

        self.assertEqual(zh["title"], "您收到一个商品好评")
        self.assertEqual(en["title"], "You received a product review")
        self.assertEqual(zh["product"]["name"], ZH_TITLE)
        self.assertEqual(en["product"]["name"], EN_TITLE)
        self.assertIn("颜色: 黑色", zh["product"]["spec"])
        self.assertIn("Colour: Black", en["product"]["spec"])
        # 评论正文是用户内容：两种语言都原样。
        self.assertEqual(zh["content"], "很好用")
        self.assertEqual(en["content"], "很好用")

    def test_review_detail_spec_localized(self):
        record = self._make_review()
        en = self._lang(f"/api/v1/merchant/notifications/{record.public_id}", "en-GB").json()
        notification = en["notification"]
        self.assertEqual(notification["layout"], "review")
        self.assertEqual(notification["title"], "You received a product review")
        self.assertIn("Colour: Black", notification["product"]["spec"])
        self.assertEqual(notification["content"], "很好用")

    def test_custom_review_title_is_not_translated(self):
        self._make_review(title="特别好评")
        en = self._lang("/api/v1/merchant/notifications?page=1&page_size=8", "en-GB").json()
        self.assertEqual(en["items"][0]["title"], "特别好评")

    def test_normal_notification_is_untouched(self):
        MerchantNotification.objects.create(
            merchant=self.shop,
            kind=MerchantNotification.Kind.NORMAL,
            title="平台结算周期调整通知",
            content="自下月起，订单回款统一在确认收货后 T+1 入账。",
            product_snapshot={"title": "中文快照名"},
        )
        en = self._lang("/api/v1/merchant/notifications?page=1&page_size=8", "en-GB").json()
        row = en["items"][0]
        self.assertEqual(row["title"], "平台结算周期调整通知")
        self.assertEqual(row["content"], "自下月起，订单回款统一在确认收货后 T+1 入账。")
        self.assertEqual(row["product"], {"title": "中文快照名"})


class AfterSaleAndActivityLocalizationTests(MerchantDataLocalizationBase):
    def test_after_sale_fixed_enums_stay_codes_and_custom_issue_untouched(self):
        record = AfterSale.objects.create(
            merchant=self.shop,
            order=self.order.order,
            merchant_order=self.order,
            kind=AfterSale.Kind.COMPLAINT,
            state=AfterSale.State.PENDING,
            issue="包装破损，买家要求退货",
            progress="已联系买家核实",
            currency="GBP",
        )
        path = f"/api/v1/merchant/after-sales/{record.public_id}"
        en = self._lang(path, "en-GB").json()["after_sale"]
        # 固定枚举以代码下发（前端词典负责翻译）；自定义 text 原样。
        self.assertEqual(en["kind"], "COMPLAINT")
        self.assertEqual(en["state"], "PENDING")
        self.assertEqual(en["issue"], "包装破损，买家要求退货")
        self.assertEqual(en["progress"], "已联系买家核实")
        # 商品名按语言本地化（已有口径不回归）。
        self.assertEqual(en["product"]["title"], EN_TITLE)

    def test_activity_participation_status_label_follows_locale(self):
        activity = MerchantActivity.objects.create(
            title="[demo] 秋季家居焕新",
            kind=MerchantActivity.Kind.PERMANENT,
            start_date=date.today(),
            description="运营自定义的活动说明",
        )
        MerchantActivityParticipation.objects.create(activity=activity, merchant=self.shop)
        path = "/api/v1/merchant/activities?scope=participations"
        zh = self.get(path).json()["items"][0]
        en = self._lang(path, "en-GB").json()["items"][0]
        self.assertEqual(zh["status_label"], "进行中")
        self.assertEqual(en["status_label"], "In progress")
        # 活动名 / 描述是运营自定义内容：原样。
        self.assertEqual(en["activity_name"], "[demo] 秋季家居焕新")


class MerchantCategoryLabelFallbackTests(TestCase):
    """固定品类只维护中/英两套文案：非中文语言回退英文（用户口径的回退链）。"""

    def test_fallback_chain(self):
        self.assertEqual(merchant_category_label("HOME", "en-GB"), "Home & Living")
        self.assertEqual(merchant_category_label("HOME", "de-DE"), "Home & Living")
        self.assertEqual(merchant_category_label("HOME", "zh-CN"), "家居生活")
        self.assertEqual(merchant_category_label("HOME", ""), "家居生活")
        self.assertEqual(merchant_category_label("", "en"), "Uncategorized")
        self.assertEqual(merchant_category_label("ACTIVITY", "en"), "Activity")
        self.assertEqual(merchant_category_label("ACTIVITY", "zh-CN"), "活动商品")
