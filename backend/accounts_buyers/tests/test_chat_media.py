"""购物端聊天图片上传（迭代文档05 X2-06 6.3 / C2-03 / C2-06 / X2-04）。

端点 ``POST /api/v1/account/chat/media``：登录买家与游客共用同一套校验；
游客按 X-Guest-Id（缺失时 IP+UA 兜底）限流，超限 429 + CHAT_UPLOAD_LIMITED。
"""

import io
import shutil
import tempfile

from django.conf import settings
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from PIL import Image

from accounts_buyers.models import BuyerAccount
from accounts_buyers.services import create_buyer_session
from accounts_buyers.views_chat_media import GUEST_LIMITED_MESSAGE, GUEST_UPLOAD_MAX_FILES
from media.models import MediaAsset
from media.uploads import IMAGE_MAX_BYTES

CHAT_MEDIA_URL = "/api/v1/account/chat/media"
SESSION_URL = "/api/v1/auth/buyer/session"
GUEST_FILES_KEY = "chat_upload:guest:guest-abc:files"
GUEST_BYTES_KEY = "chat_upload:guest:guest-abc:bytes"
IP_FILES_KEY = "chat_upload:ip:127.0.0.1:files"


def image_bytes(fmt="PNG", size=(120, 90), color=(30, 120, 220)):
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format=fmt)
    return buffer.getvalue()


def uploaded(data=None, name="chat.png", content_type="image/png", tint=0):
    if data is None:
        data = image_bytes(color=(30 + tint * 20, 120, 220))
    return SimpleUploadedFile(name, data, content_type=content_type)


class ChatMediaUploadTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.media_root = tempfile.mkdtemp(prefix="joybuy-chat-media-")
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        self.client = Client()

    def post_media(self, payload, **headers):
        with override_settings(MEDIA_ROOT=self.media_root):
            return self.client.post(CHAT_MEDIA_URL, payload, **headers)


class BuyerChatMediaTests(ChatMediaUploadTestBase):
    def setUp(self):
        super().setUp()
        self.client = Client(enforce_csrf_checks=True)
        self.csrf_token = self.client.get(SESSION_URL).json()["csrf_token"]
        self.account = BuyerAccount(
            email="chat-media@joybuy.test", status=BuyerAccount.Status.ACTIVE
        )
        self.account.set_password("StrongPass1!")
        self.account.save()
        token, _session = create_buyer_session(
            account=self.account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = token

    def post_chat(self, *, data=None, purpose=None, files=None, name="chat.png",
                  content_type="image/png", **headers):
        payload = {"file": files if files is not None else uploaded(data, name, content_type)}
        if purpose is not None:
            payload["purpose"] = purpose
        headers.setdefault("HTTP_X_CSRFTOKEN", self.csrf_token)
        return self.post_media(payload, **headers)

    def test_logged_in_buyer_uploads_chat_image(self):
        response = self.post_chat(purpose="chat")
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertTrue(body["url"].startswith("/media/chats/original/"))
        self.assertEqual(body["urls"], [body["url"]])
        self.assertEqual(body["media"][0]["url"], body["url"])
        asset = MediaAsset.objects.get(sha256=body["media"][0]["sha256"])
        self.assertEqual(asset.kind, MediaAsset.Kind.CHAT)

    def test_purpose_defaults_to_chat(self):
        response = self.post_chat()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["url"].startswith("/media/chats/original/"))

    def test_guest_chat_purpose_is_accepted(self):
        response = self.post_chat(purpose="guest_chat")
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["url"].startswith("/media/chats/original/"))

    def test_non_chat_purpose_is_rejected(self):
        response = self.post_chat(purpose="product")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "UPLOAD_PURPOSE_INVALID")

    def test_over_ten_megabytes_is_rejected_with_unified_message(self):
        response = self.post_chat(data=b"x" * (IMAGE_MAX_BYTES + 1))
        self.assertEqual(response.status_code, 413)
        body = response.json()
        self.assertEqual(body["code"], "FILE_TOO_LARGE")
        self.assertEqual(body["message"], "图片不能超过 10MB")
        # 保留全局错误结构，前端读 code 或 error.code 都成立
        self.assertEqual(body["error"]["code"], "FILE_TOO_LARGE")
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_non_whitelisted_format_is_rejected(self):
        response = self.post_chat(
            data=image_bytes(fmt="GIF"), name="a.gif", content_type="image/gif"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "IMAGE_FORMAT_UNSUPPORTED")
        self.assertEqual(response.json()["message"], "只支持 JPG、PNG、WebP 格式的图片。")

    def test_more_than_nine_images_in_one_request_is_rejected(self):
        files = [uploaded(name=f"{index}.png", tint=index) for index in range(10)]
        response = self.post_chat(files=files)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "CHAT_IMAGE_LIMIT_EXCEEDED")
        self.assertEqual(response.json()["message"], "单条消息最多 9 张图片。")
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_nine_images_in_one_request_are_accepted(self):
        files = [uploaded(name=f"{index}.png", tint=index) for index in range(9)]
        response = self.post_chat(files=files)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(len(response.json()["urls"]), 9)
        self.assertEqual(MediaAsset.objects.count(), 9)

    def test_missing_file_is_rejected(self):
        response = self.post_media({"purpose": "chat"}, HTTP_X_CSRFTOKEN=self.csrf_token)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "FILE_REQUIRED")

    def test_same_image_twice_is_deduplicated(self):
        first = self.post_chat()
        second = self.post_chat()
        self.assertEqual(first.json()["url"], second.json()["url"])
        self.assertTrue(second.json()["media"][0]["deduplicated"])
        self.assertEqual(MediaAsset.objects.count(), 1)


class GuestChatMediaTests(ChatMediaUploadTestBase):
    """游客（未登录）：可上传，但受配额限制。"""

    def post_guest(self, *, guest_id="guest-abc", data=None, files=None):
        payload = {"file": files if files is not None else uploaded(data)}
        headers = {} if guest_id is None else {"HTTP_X_GUEST_ID": guest_id}
        return self.post_media(payload, **headers)

    def test_guest_can_upload_chat_image(self):
        response = self.post_guest()
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(response.json()["url"].startswith("/media/chats/original/"))
        self.assertEqual(MediaAsset.objects.get().kind, MediaAsset.Kind.CHAT)

    def test_guest_without_guest_id_falls_back_to_ip_and_ua(self):
        headers = {"HTTP_USER_AGENT": "Mozilla/5.0 (chat test)"}
        first = self.post_media({"file": uploaded()}, **headers)
        second = self.post_media({"file": uploaded(name="b.png")}, **headers)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(second.status_code, 201, second.content)
        # 同一个 IP+UA 指纹共享配额（两次上传各记一次）
        self.assertEqual(cache.get(IP_FILES_KEY), 2)

    def test_guest_quota_exceeded_returns_429_with_login_hint(self):
        # 直接预置计数，避免真的上传 20 次。
        cache.set(GUEST_FILES_KEY, GUEST_UPLOAD_MAX_FILES, 3600)
        response = self.post_guest()
        self.assertEqual(response.status_code, 429)
        body = response.json()
        self.assertEqual(body["code"], "CHAT_UPLOAD_LIMITED")
        self.assertEqual(body["message"], GUEST_LIMITED_MESSAGE)
        self.assertIn("请登录", body["message"])
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_guest_byte_quota_exceeded_returns_429(self):
        cache.set(GUEST_BYTES_KEY, 50 * 1024 * 1024, 3600)
        response = self.post_guest()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["code"], "CHAT_UPLOAD_LIMITED")

    def test_guest_uploads_are_counted_in_quota(self):
        response = self.post_guest()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(cache.get(GUEST_FILES_KEY), 1)
        self.assertGreater(cache.get(GUEST_BYTES_KEY), 0)

    def test_logged_in_buyer_is_not_rate_limited(self):
        cache.set(IP_FILES_KEY, 999, 3600)
        account = BuyerAccount(email="free@joybuy.test", status=BuyerAccount.Status.ACTIVE)
        account.set_password("StrongPass1!")
        account.save()
        token, _session = create_buyer_session(
            account=account, ip_address="127.0.0.1", user_agent="test"
        )
        self.client.cookies[settings.BUYER_SESSION_COOKIE_NAME] = token
        response = self.post_media({"file": uploaded()})
        self.assertEqual(response.status_code, 201, response.content)

    def test_guest_missing_file_does_not_consume_quota(self):
        response = self.post_media({"purpose": "chat"}, HTTP_X_GUEST_ID="guest-abc")
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(cache.get(GUEST_FILES_KEY))
