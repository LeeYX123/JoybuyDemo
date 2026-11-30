"""后台图片上传：校验 → 落盘（内容寻址）→ 返回可直接入库的 URL。

落盘路径由 ``media.storage.store_bytes`` 决定：
``<MEDIA_ROOT>/<kind>/original/<aa>/<bb>/<sha256>.<ext>``，
数据库只存相对路径，对外 URL 由 ``media_url()`` 拼成 ``/media/...``，
生产由 Nginx 直接服务该前缀，开发由 ``serve_media_file`` 兜底。

上传只接受 JPG / PNG / WebP（与需求文档一致），单张统一 **10MB**（``IMAGE_MAX_BYTES``，
拍板 6），另加 4000 万像素上限防解压炸弹，
**不信任客户端的 Content-Type 与文件名**：真实格式一律由 Pillow 解码判定。
"""

from io import BytesIO

from media.domain import MediaContentInvalid
from media.models import MediaAsset
from media.storage import media_url, store_bytes

# 迭代文档05 X2-05 5.3-1（拍板 6）：所有图片用途统一 10MB。
# 原先 product 10MB / review 1MB / cms 2MB / merchant 2MB 四档不一致，
# 用户在不同页面看到不同上限；现在只有这一个常量，新增用途直接复用。
IMAGE_MAX_BYTES = 10 * 1024 * 1024
IMAGE_MAX_MB = IMAGE_MAX_BYTES // (1024 * 1024)
IMAGE_TOO_LARGE_MESSAGE = f"图片不能超过 {IMAGE_MAX_MB}MB"

# 兼容旧引用（历史上商品图单独放宽到 10MB，现已并入 IMAGE_MAX_BYTES）。
PRODUCT_MAX_BYTES = IMAGE_MAX_BYTES

# 解压炸弹防护：限制解码后的总像素数（8000×6000 之类的大图直接拒绝）。
# 与 10MB 是两条独立规则，拒绝文案必须说清"是分辨率过大"，否则用户会
# 看到"明明没超 10MB 却被拒"而无从下手。
MAX_PIXELS = 40_000_000

# 单条聊天消息最多 9 张图（前端限制，后端同样要挡住超量）。
MAX_CHAT_IMAGES = 9

# Pillow 的 format 名 → 对外 MIME。只放白名单，其余一律拒绝。
ALLOWED_FORMATS = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}

# 用途 → (MediaAsset.Kind, 大小上限)。前端只传 purpose，不直接传 kind。
PURPOSES = {
    "product": (MediaAsset.Kind.PRODUCT, IMAGE_MAX_BYTES),
    "review": (MediaAsset.Kind.REVIEW, IMAGE_MAX_BYTES),
    # X2-05 5.3-4：聊天图独立成 CHAT 桶（chats/），不再借评价图的 reviews/ 目录。
    # 历史 reviews/ 老 URL 是落库的绝对相对路径，换个 kind 只影响新图，老图照旧可读。
    "chat": (MediaAsset.Kind.CHAT, IMAGE_MAX_BYTES),
    # X2-05 5.3-5 / C2-03：游客聊天图与登录买家同桶（拍板 8：不建私有桶），
    # 区别只在接口层限流，不在存储层。
    "guest_chat": (MediaAsset.Kind.CHAT, IMAGE_MAX_BYTES),
    # A2-17 / X2-05 5.3-2：活动页 Hero 图、分区图（前端传 purpose=cms）。
    "cms": (MediaAsset.Kind.CMS, IMAGE_MAX_BYTES),
    "banner": (MediaAsset.Kind.CMS, IMAGE_MAX_BYTES),
    "channel_banner": (MediaAsset.Kind.CMS, IMAGE_MAX_BYTES),
    "channel_page_card": (MediaAsset.Kind.CMS, IMAGE_MAX_BYTES),
    "activity": (MediaAsset.Kind.CMS, IMAGE_MAX_BYTES),
    "avatar": (MediaAsset.Kind.MERCHANT, IMAGE_MAX_BYTES),
    # 2026-11-17 开店申请：店铺 logo 与个人证件照（买家侧上传，落 MERCHANT 桶；
    # 拍板 8：与普通图片同等处理，走公开前缀，仅在展示面上控制）。
    "shop_application": (MediaAsset.Kind.MERCHANT, IMAGE_MAX_BYTES),
}

# 聊天场景的用途别名：接口层默认落 chat，guest_chat 只为语义清楚而存在。
CHAT_PURPOSES = frozenset({"chat", "guest_chat"})


class UploadError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def read_limited(file, *, max_bytes: int = IMAGE_MAX_BYTES) -> bytes:
    """读取上传内容，超过上限立即中断，避免把超大文件读进内存。"""

    declared = getattr(file, "size", None)
    if declared is not None and declared > max_bytes:
        raise UploadError("FILE_TOO_LARGE", IMAGE_TOO_LARGE_MESSAGE, status_code=413)

    chunks = []
    total = 0
    while True:
        chunk = file.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise UploadError("FILE_TOO_LARGE", IMAGE_TOO_LARGE_MESSAGE, status_code=413)
        chunks.append(chunk)

    if total == 0:
        raise UploadError("FILE_EMPTY", "上传的文件是空的。")
    return b"".join(chunks)


def inspect_image(data: bytes) -> tuple[str, int, int]:
    """解出真实格式与尺寸。格式不在白名单、像素超限或解不开都拒绝。"""

    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - 依赖已在 requirements 里
        raise UploadError("IMAGE_SUPPORT_MISSING", "服务器缺少图片处理组件。", 500) from exc

    # 先用 verify() 确认不是伪装成图片的可执行内容，再重新打开拿尺寸
    # （verify() 之后对象不可再用，这是 Pillow 的既有约定）。
    try:
        with Image.open(BytesIO(data)) as probe:
            fmt = (probe.format or "").upper()
            probe.verify()
    except Exception as exc:
        raise UploadError("FILE_NOT_IMAGE", "文件不是有效的图片。") from exc

    if fmt not in ALLOWED_FORMATS:
        raise UploadError(
            "IMAGE_FORMAT_UNSUPPORTED",
            "只支持 JPG、PNG、WebP 格式的图片。",
        )

    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
    except Exception as exc:
        raise UploadError("FILE_NOT_IMAGE", "文件不是有效的图片。") from exc

    if width <= 0 or height <= 0:
        raise UploadError("IMAGE_DIMENSION_INVALID", "图片尺寸不正确。")
    if width * height > MAX_PIXELS:
        # 文案必须点明是「分辨率」问题，并与 10MB 明确区分：用户可能上传了
        # 一张 3MB 但 8000×6000 的图，看到"不能超过 10MB"只会困惑。
        raise UploadError(
            "IMAGE_TOO_LARGE_PIXELS",
            f"图片分辨率过大（{width}×{height} 像素，上限 {MAX_PIXELS // 10_000} 万像素），"
            "请压缩或缩小尺寸后重新上传。",
        )
    return ALLOWED_FORMATS[fmt], width, height


def store_upload(file, *, purpose: str, source_url: str = "") -> dict:
    """校验并落盘，返回前端可直接使用的 URL 与元数据。"""

    resolved = PURPOSES.get(str(purpose or "").strip().lower())
    if resolved is None:
        raise UploadError(
            "UPLOAD_PURPOSE_INVALID",
            f"上传用途不正确，可选：{'、'.join(sorted(PURPOSES))}。",
        )
    kind, max_bytes = resolved

    data = read_limited(file, max_bytes=max_bytes)
    mime_type, width, height = inspect_image(data)

    try:
        asset, created = store_bytes(
            data,
            kind=kind,
            mime_type=mime_type,
            source_url=source_url,
        )
    except MediaContentInvalid as exc:
        raise UploadError("FILE_NOT_IMAGE", "文件不是有效的图片。") from exc

    return {
        "url": media_url(asset.relative_path),
        "sha256": asset.sha256,
        "mime_type": asset.mime_type,
        "width": asset.width or width,
        "height": asset.height or height,
        "byte_size": asset.byte_size,
        "deduplicated": not created,
    }


def store_uploads(
    files, *, purpose: str, source_url: str = "", max_images: int = MAX_CHAT_IMAGES
) -> list[dict]:
    """一条消息的多张图：超量在解码之前就拒绝，不浪费 IO。

    单张校验完全复用 :func:`store_upload`（格式 / 10MB / 像素同一套），
    因此三端聊天看到的错误码与文案必然一致（X2-04）。
    """

    items = [item for item in (files or []) if item is not None]
    if not items:
        raise UploadError("FILE_REQUIRED", "请选择要上传的图片。")
    if len(items) > max_images:
        raise UploadError(
            "CHAT_IMAGE_LIMIT_EXCEEDED",
            f"单条消息最多 {max_images} 张图片。",
        )
    return [store_upload(item, purpose=purpose, source_url=source_url) for item in items]


def validate_chat_image_urls(urls, *, max_images: int = MAX_CHAT_IMAGES) -> list[str]:
    """聊天消息体里的图片地址清单：数量上限 + 只收站内 /media/ 或 http(s)。

    消息落库前的统一闸口，文字/多图消息都走它，避免各端各写一套。
    """

    items = list(urls or [])
    if len(items) > max_images:
        raise UploadError(
            "CHAT_IMAGE_LIMIT_EXCEEDED",
            f"单条消息最多 {max_images} 张图片。",
        )
    cleaned = []
    for raw in items:
        value = str(raw or "").strip()
        if not value:
            continue
        if not (value.startswith("/media/") or value.startswith(("http://", "https://"))):
            raise UploadError(
                "IMAGE_URL_INVALID",
                "图片地址不正确，只接受站内上传或 http(s) 地址。",
            )
        cleaned.append(value)
    return cleaned
