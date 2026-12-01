"""管理端订单详情补字段 —— 2026-12-01。

管理端缺陷：详情里拿不到收货地址与商品 ID，导致「收货地址」显示未填写、
【复制商品ID】按钮无值可取。

本文件锁死详情（``detail=True``）的契约：

- ``shipping_address``：固定 8 键 dict（full_name / phone / line1 / line2 /
  city / county / postcode / country_code），缺值一律空串，不报错；
- ``recipient_address``：上述字段拼成的单行地址（复用商家端 ``_shipping_snapshot``）；
- ``items[].spu_public_id`` / ``specification`` / ``image_url``：商品 ID、规格、
  主图（主图走媒体库 ``role="gallery"``，与商家端同一套批量取图）；
- 原有 ``recipient_region`` 保留不动。
"""

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from catalog.models import Spu
from media.models import MediaAsset, MediaUsage
from orders.models import Order, OrderItem

from .test_doc05_admin_ops import Ops05TestBase

ADDRESS_KEYS = (
    "full_name",
    "phone",
    "line1",
    "line2",
    "city",
    "county",
    "postcode",
    "country_code",
)


class AdminOrderDetailExtraFieldsTests(Ops05TestBase):
    def _order_with_address(self):
        order = self.make_merchant_order()
        Order.objects.filter(pk=order.order_id).update(
            shipping_address={
                "full_name": "张三",
                "phone": "+8613800000000",
                "line1": "1 Test Street",
                "line2": "",
                "city": "London",
                "county": "",
                "postcode": "SW1A 1AA",
                "country_code": "GB",
            }
        )
        order.refresh_from_db()
        return order

    def _gallery_image(self, spu_public_id: str):
        spu = Spu.objects.get(public_id=spu_public_id)
        now = timezone.now()
        asset = MediaAsset.objects.create(
            sha256="c" * 64,
            kind=MediaAsset.Kind.PRODUCT,
            relative_path="products/original/cc/dd/detail.webp",
            mime_type="image/webp",
            first_seen_at=now,
            last_seen_at=now,
        )
        MediaUsage.objects.create(
            asset=asset,
            content_type=ContentType.objects.get_for_model(Spu),
            object_id=spu.pk,
            role="gallery",
        )
        return spu

    def test_shipping_address_is_full_key_set(self):
        order = self._order_with_address()

        detail = self.detail(order)

        address = detail["shipping_address"]
        for key in ADDRESS_KEYS:
            self.assertIn(key, address)
        self.assertEqual(address["full_name"], "张三")
        self.assertEqual(address["postcode"], "SW1A 1AA")
        # G-03（2026-12-02 拍板）：系统生成的两位国家码不再对外展示——键保留，
        # 值置空串；用户自己写的国家名不受影响。
        self.assertEqual(address["country_code"], "")
        # 单行地址：跳过空段，非空段用 ", " 连接（无 ", GB" 尾巴）。
        self.assertEqual(detail["recipient_address"], "1 Test Street, London, SW1A 1AA")
        self.assertEqual(detail["recipient_name"], "张三")
        # 老字段不动（前端不再展示，但不能删）。
        self.assertIn("recipient_region", detail)

    def test_items_expose_spu_id_specification_and_image(self):
        order = self._order_with_address()
        item = OrderItem.objects.get(merchant_order=order)
        spu = self._gallery_image(item.spu_public_id)

        detail = self.detail(order)

        row = detail["items"][0]
        self.assertEqual(row["spu_public_id"], item.spu_public_id)
        self.assertEqual(row["spu_public_id"], str(spu.public_id))
        self.assertIn("specification", row)
        # 主图来自媒体库 gallery 首图（不是 Spu.image_urls）。
        self.assertTrue(row["image_url"].startswith("/media/"), row["image_url"])
        self.assertIn("detail.webp", row["image_url"])

    def test_missing_address_degrades_to_empty_strings(self):
        order = self.make_merchant_order()
        Order.objects.filter(pk=order.order_id).update(shipping_address={})
        order.refresh_from_db()

        detail = self.detail(order)

        self.assertEqual(
            detail["shipping_address"], {key: "" for key in ADDRESS_KEYS}
        )
        self.assertEqual(detail["recipient_address"], "")
