"""图片上传规则统一（迭代文档05 X2-05 5.3-1 / 5.3-2 / 5.3-4、X2-04、X2-06 6.3）。

覆盖：
* 所有用途共用 10MB 上限，11MB 拒绝、9MB 通过，文案均为「图片不能超过 10MB」；
* 像素上限与 10MB 是两条规则，拒绝文案必须说明「分辨率过大」；
* ``purpose=cms`` 已注册（A2-17 活动页图上传不再报"用途不正确"），落 ``cms/``；
* ``purpose=chat`` 落新的 ``chats/``（不再借评价图的 ``reviews/``）；
* 同一张图跨用途上传只留一条 ``MediaAsset``；
* 管理端 ``chat`` 用途需要 ``support.manage``（X2-06 6.3）。
"""

import io
import os
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from media.models import MediaAsset
from media.uploads import (
    CHAT_PURPOSES,
    IMAGE_MAX_BYTES,
    MAX_CHAT_IMAGES,
    MAX_PIXELS,
    PURPOSES,
    UploadError,
    store_upload,
    store_uploads,
    validate_chat_image_urls,
)

_REQUIRED_PURPOSES = (
    "product",
    "review",
    "chat",
    "banner",
    "channel_banner",
    "channel_page_card",
    "activity",
    "avatar",
    "shop_application",
)


def image_bytes(fmt="PNG", size=(200, 150), color=(220, 40, 60)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


class MediaUploadRuleTests(TestCase):
    MAX_BYTES_CACHE: dict = {}

    def setUp(self):
        self.media_root = tempfile.mkdtemp(prefix="joybuy-media-rules-")
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

    def root(self):
        return override_settings(MEDIA_ROOT=self.media_root)

    def noisy_png(self, size):
        """按尺寸缓存噪声 PNG，避免每个用例重复编码（噪声压缩率≈1:1）。"""

        if size not in MediaUploadRuleTests.MAX_BYTES_CACHE:
            buffer = io.BytesIO()
            Image.frombytes("RGB", (size, size), os.urandom(size * size * 3)).save(
                buffer, format="PNG"
            )
            MediaUploadRuleTests.MAX_BYTES_CACHE[size] = buffer.getvalue()
        return MediaUploadRuleTests.MAX_BYTES_CACHE[size]

    def upload(self, data, *, purpose, name="a.png"):
        return store_upload(
            SimpleUploadedFile(name, data, content_type="image/png"), purpose=purpose
        )

    def test_all_purposes_share_single_ten_megabyte_limit(self):
        """拍板 6：不再有 1MB / 2MB / 10MB 三档。"""

        self.assertEqual(IMAGE_MAX_BYTES, 10 * 1024 * 1024)
        for purpose in _REQUIRED_PURPOSES:
            with self.subTest(purpose=purpose):
                self.assertIn(purpose, PURPOSES)
                self.assertEqual(PURPOSES[purpose][1], IMAGE_MAX_BYTES)

    def test_nine_megabyte_image_is_accepted(self):
        data = self.noisy_png(1800)
        self.assertGreater(len(data), 8 * 1024 * 1024)
        self.assertLess(len(data), IMAGE_MAX_BYTES)
        with self.root():
            result = self.upload(data, purpose="review")
        self.assertTrue(result["url"].startswith("/media/reviews/original/"))

    def test_eleven_megabyte_image_is_rejected_with_ten_megabyte_message(self):
        data = self.noisy_png(1900)
        self.assertGreater(len(data), IMAGE_MAX_BYTES)
        with self.root():
            with self.assertRaises(UploadError) as caught:
                self.upload(data, purpose="review")
        self.assertEqual(caught.exception.code, "FILE_TOO_LARGE")
        self.assertEqual(caught.exception.status_code, 413)
        self.assertEqual(caught.exception.message, "图片不能超过 10MB")
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_oversized_bytes_rejected_before_decoding(self):
        """非图片但超过 10MB 也先按大小拒绝（省下解码成本）。"""

        with self.root():
            with self.assertRaises(UploadError) as caught:
                self.upload(b"x" * (IMAGE_MAX_BYTES + 1), purpose="product")
        self.assertEqual(caught.exception.code, "FILE_TOO_LARGE")
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_pixel_limit_message_is_distinct_from_size_limit(self):
        """像素超限的文案必须说清是分辨率问题，不能被误读成「超过 10MB」。"""

        buffer = io.BytesIO()
        Image.new("RGB", (7000, 6000), (1, 2, 3)).save(buffer, format="PNG")
        data = buffer.getvalue()
        self.assertLess(len(data), IMAGE_MAX_BYTES)
        with self.root():
            with self.assertRaises(UploadError) as caught:
                self.upload(data, purpose="banner")
        self.assertEqual(caught.exception.code, "IMAGE_TOO_LARGE_PIXELS")
        self.assertIn("分辨率过大", caught.exception.message)
        self.assertIn(f"{MAX_PIXELS // 10_000} 万像素", caught.exception.message)
        self.assertNotIn("10MB", caught.exception.message)

    def test_cms_purpose_is_registered_and_lands_in_cms_folder(self):
        """A2-17：活动页 Hero/分区图前端传 purpose=cms，不能再报用途不正确。"""

        with self.root():
            result = self.upload(image_bytes(), purpose="cms")
        self.assertTrue(result["url"].startswith("/media/cms/original/"))
        asset = MediaAsset.objects.get(sha256=result["sha256"])
        self.assertEqual(asset.kind, MediaAsset.Kind.CMS)

    def test_chat_purpose_lands_in_chats_folder(self):
        """X2-05 5.3-4：聊天图独立成 chats/，不再借 reviews/。"""

        with self.root():
            result = self.upload(image_bytes(), purpose="chat")
        self.assertTrue(result["url"].startswith("/media/chats/original/"))
        asset = MediaAsset.objects.get(sha256=result["sha256"])
        self.assertEqual(asset.kind, MediaAsset.Kind.CHAT)

    def test_historical_review_urls_stay_resolvable(self):
        """老图仍按原相对路径可读：换 kind 只影响新图。"""

        from media.storage import media_url

        self.assertEqual(
            media_url("reviews/original/ab/cd/old.png"), "/media/reviews/original/ab/cd/old.png"
        )

    def test_same_image_across_purposes_is_stored_once(self):
        data = image_bytes()
        with self.root():
            product = self.upload(data, purpose="product")
            cms = self.upload(data, purpose="cms", name="b.png")
        self.assertEqual(product["url"], cms["url"])
        self.assertTrue(cms["deduplicated"])
        self.assertEqual(MediaAsset.objects.count(), 1)

    def test_chat_batch_rejects_more_than_nine_images(self):
        files = [
            SimpleUploadedFile(f"{index}.png", b"x", content_type="image/png")
            for index in range(MAX_CHAT_IMAGES + 1)
        ]
        with self.assertRaises(UploadError) as caught:
            store_uploads(files, purpose="chat")
        self.assertEqual(caught.exception.code, "CHAT_IMAGE_LIMIT_EXCEEDED")
        self.assertEqual(caught.exception.message, "单条消息最多 9 张图片。")

    def test_chat_batch_rejects_non_whitelisted_format(self):
        with self.root():
            with self.assertRaises(UploadError) as caught:
                store_uploads(
                    [SimpleUploadedFile("a.gif", image_bytes(fmt="GIF"), content_type="image/gif")],
                    purpose="chat",
                )
        self.assertEqual(caught.exception.code, "IMAGE_FORMAT_UNSUPPORTED")
        self.assertEqual(caught.exception.message, "只支持 JPG、PNG、WebP 格式的图片。")

    def test_chat_image_urls_accept_media_prefix_only(self):
        self.assertEqual(CHAT_PURPOSES, frozenset({"chat", "guest_chat"}))
        self.assertEqual(
            validate_chat_image_urls(["/media/chats/original/a.png"]),
            ["/media/chats/original/a.png"],
        )
        with self.assertRaises(UploadError) as caught:
            validate_chat_image_urls(["data:image/png;base64,AAAA"])
        self.assertEqual(caught.exception.code, "IMAGE_URL_INVALID")


class AdminChatPurposePermissionTests(TestCase):
    """管理端 /api/v1/admin/media 的 chat 用途（X2-06 6.3）。"""

    def setUp(self):
        from accounts_staff.models import (
            PlatformPermission,
            PlatformRole,
            StaffAccount,
            StaffRoleAssignment,
        )
        from accounts_staff.services import create_staff_session

        self.media_root = tempfile.mkdtemp(prefix="joybuy-media-admin-")
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

        role, _ = PlatformRole.objects.update_or_create(
            code="chat-media-role", defaults={"name": "Chat media", "is_system": False}
        )
        permission, _ = PlatformPermission.objects.get_or_create(
            code="support.manage", defaults={"name": "客服"}
        )
        role.permissions.set([permission])
        staff = StaffAccount.objects.create(
            email="chat-media@joybuy.test", display_name="客服", status="ACTIVE"
        )
        StaffRoleAssignment.objects.create(staff=staff, role=role)
        token, _session = create_staff_session(
            staff=staff, ip_address="127.0.0.1", user_agent="test", totp_verified=True
        )
        self.client.cookies["joybuy_admin_session"] = token

    def upload(self, *, purpose):
        return self.client.post(
            "/api/v1/admin/media",
            {
                "file": SimpleUploadedFile("a.png", image_bytes(), content_type="image/png"),
                "purpose": purpose,
            },
        )

    def test_support_role_can_upload_chat_image(self):
        with override_settings(MEDIA_ROOT=self.media_root):
            response = self.upload(purpose="chat")
        self.assertEqual(response.status_code, 201, response.content)
        media = response.json()["media"]
        self.assertTrue(media["url"].startswith("/media/chats/original/"))

    def test_support_role_cannot_upload_banner(self):
        """按模块校验：客服权限不能顶替 CMS 权限。"""

        with override_settings(MEDIA_ROOT=self.media_root):
            response = self.upload(purpose="banner")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "STAFF_PERMISSION_DENIED")
