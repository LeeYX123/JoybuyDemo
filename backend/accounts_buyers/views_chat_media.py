"""购物端聊天图片上传（迭代文档05 X2-06 6.3 / C2-03 / C2-06）。

端点：``POST /api/v1/account/chat/media``

为什么单独一条接口：买家侧原先只有 ``/api/v1/account/merchant-application/media``
（purpose 固定为开店申请），聊天发图无处可去。这条通道供三处聊天框复用：

* 购物端平台客服对话（C2-06）
* 购物端买家 ↔ 商家会话（X2-06 6.1 #2）
* 游客客服对话（C2-03）——**未登录也可上传**，靠限流防匿名刷图

落盘一律走 ``media.uploads.store_upload`` → 内容寻址 → ``/media/chats/...``，
没有任何写服务器磁盘的旁路（拍板 7：图片存 Spaces，本地只做兜底）。
"""

import hashlib
import re

from django.core.cache import cache
from rest_framework.response import Response

from accounts_buyers.views import BuyerCsrfAPIView
from media.uploads import (
    CHAT_PURPOSES,
    MAX_CHAT_IMAGES,
    UploadError,
    store_uploads,
)

# 游客限流（X2-06 6.3「游客发图防刷」）：按 游客标识（X-Guest-Id，缺失时退化成
# IP+UA 指纹）计文件数与总字节；再按 IP 兜一层，防止客户端轮换 X-Guest-Id。
# 窗口用缓存实现：生产是 Redis（多进程共享），开发/测试是 locmem。
GUEST_UPLOAD_WINDOW_SECONDS = 60 * 60
GUEST_UPLOAD_MAX_FILES = 20
GUEST_UPLOAD_MAX_BYTES = 50 * 1024 * 1024
GUEST_IP_MAX_FILES = 60
GUEST_LIMITED_MESSAGE = "游客上传图片已达上限，请登录后继续。"

_GUEST_ID_RE = re.compile(r"[^0-9A-Za-z_-]")


def _guest_identity(request) -> tuple[str, str]:
    """返回 ``(游客标识, 客户端 IP)``。

    ``X-Guest-Id`` 由前端生成（建议 localStorage 里的 UUID）；缺失时按 IP+UA
    哈希兜底，保证「同一设备的匿名上传」仍然共享一个配额。
    """

    raw = str(request.META.get("HTTP_X_GUEST_ID") or "").strip()
    guest_id = _GUEST_ID_RE.sub("", raw)[:64]
    ip = str(request.META.get("REMOTE_ADDR") or "")
    if not guest_id:
        ua = str(request.META.get("HTTP_USER_AGENT") or "")[:200]
        guest_id = hashlib.sha256(f"{ip}|{ua}".encode()).hexdigest()[:32]
    return guest_id, ip


def _bump(key: str, amount: int) -> int:
    """缓存计数器 +N，返回累计值（键不存在时带上窗口 TTL 新建）。"""

    if cache.add(key, amount, GUEST_UPLOAD_WINDOW_SECONDS):
        return amount
    try:
        return cache.incr(key, amount)
    except ValueError:
        cache.set(key, amount, GUEST_UPLOAD_WINDOW_SECONDS)
        return amount


def _error(request, code: str, message: str, status_code: int) -> Response:
    """统一的失败体：``{"code","message"}``，并保留全局 ``error`` 结构。"""

    return Response(
        {
            "code": code,
            "message": message,
            "error": {"code": code, "message": message, "details": None},
            "request_id": getattr(request, "request_id", None),
        },
        status=status_code,
    )


def _guest_limited(request) -> Response:
    """游客配额用尽：429 + ``CHAT_UPLOAD_LIMITED``（文案引导登录）。"""

    return Response(
        {
            "code": "CHAT_UPLOAD_LIMITED",
            "message": GUEST_LIMITED_MESSAGE,
            "error": {
                "code": "CHAT_UPLOAD_LIMITED",
                "message": GUEST_LIMITED_MESSAGE,
                "details": None,
            },
            "request_id": getattr(request, "request_id", None),
        },
        status=429,
    )


class BuyerChatMediaView(BuyerCsrfAPIView):
    """登录买家与游客共用的聊天图片上传通道。"""

    def post(self, request):
        purpose = str((request.data or {}).get("purpose") or "chat").strip().lower()
        if purpose not in CHAT_PURPOSES:
            return _error(
                request,
                "UPLOAD_PURPOSE_INVALID",
                "上传用途不正确，该接口仅用于聊天图片。",
                400,
            )

        files = request.FILES.getlist("file") or request.FILES.getlist("files")
        if not files:
            return _error(request, "FILE_REQUIRED", "请选择要上传的图片。", 400)
        if len(files) > MAX_CHAT_IMAGES:
            return _error(
                request,
                "CHAT_IMAGE_LIMIT_EXCEEDED",
                f"单条消息最多 {MAX_CHAT_IMAGES} 张图片。",
                400,
            )

        buyer = getattr(request, "buyer_account", None)
        is_guest = buyer is None
        guest_id = ip = ""
        if is_guest:
            guest_id, ip = _guest_identity(request)
            declared = sum(int(getattr(item, "size", 0) or 0) for item in files)
            limited = self._guest_quota_exceeded(
                guest_id, ip, count=len(files), byte_size=declared
            )
            if limited:
                return _guest_limited(request)

        try:
            results = store_uploads(files, purpose="chat")
        except UploadError as exc:
            return _error(request, exc.code, exc.message, exc.status_code)

        if is_guest:
            # 以真实落库字节记账：dedup 命中也算一次额度，否则换名重传可绕过。
            _bump(f"chat_upload:guest:{guest_id}:files", len(results))
            _bump(f"chat_upload:guest:{guest_id}:bytes", sum(r["byte_size"] for r in results))
            _bump(f"chat_upload:ip:{ip}:files", len(results))

        return Response(
            {
                "url": results[0]["url"],
                "urls": [item["url"] for item in results],
                "media": results,
            },
            status=201,
        )

    @staticmethod
    def _guest_quota_exceeded(guest_id: str, ip: str, *, count: int, byte_size: int) -> bool:
        """游客是否已超限（文件数 / 总字节 / 同 IP 兜底）。"""

        files_key = f"chat_upload:guest:{guest_id}:files"
        bytes_key = f"chat_upload:guest:{guest_id}:bytes"
        ip_key = f"chat_upload:ip:{ip}:files"
        return (
            int(cache.get(files_key, 0) or 0) + count > GUEST_UPLOAD_MAX_FILES
            or int(cache.get(bytes_key, 0) or 0) + byte_size > GUEST_UPLOAD_MAX_BYTES
            or int(cache.get(ip_key, 0) or 0) + count > GUEST_IP_MAX_FILES
        )
