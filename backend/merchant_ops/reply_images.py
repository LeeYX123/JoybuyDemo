"""通知回复图片的共用校验（S-24，迭代文档07，2026-12-02）。

平台侧（``merchant_ops.views_notifications``）与商家侧
（``merchant_ops.views_merchant_inbox``）的回复结构一致（``images`` 是 URL
数组），校验口径必须只有一份——商家端「好评回复」曾经不接收 ``images``，
图片被静默丢掉，所以这里抽出来两边共用。

规则：
* 缺省 / 空串 → ``[]``（图片可选）；
* 必须是 URL 数组，最多 9 张；
* 只接受站内 ``/media/...`` 或 http(s) URL；明确拒绝 Base64（``data:``），
  图片本体走上传接口，不进消息文本（X2-06 6.4-1）。
"""

from accounts_staff.api_exceptions import StaffApiError

MAX_REPLY_IMAGES = 9


def validated_reply_images(raw) -> list[str]:
    """校验并返回回复图片 URL 列表；不合规抛 :class:`StaffApiError`。"""

    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        raise StaffApiError(
            business_code="IMAGES_INVALID", message="回复图片必须是 URL 数组。", status_code=400
        )
    if len(raw) > MAX_REPLY_IMAGES:
        raise StaffApiError(
            business_code="IMAGES_TOO_MANY",
            message=f"单条回复最多 {MAX_REPLY_IMAGES} 张图片。",
            status_code=400,
        )
    images = []
    for entry in raw:
        url = str(entry or "").strip()
        if not url:
            continue
        if url.lower().startswith("data:"):
            raise StaffApiError(
                business_code="IMAGES_INVALID",
                message="图片请走上传接口，不能直接提交 Base64。",
                status_code=400,
            )
        if not (url.startswith("/") or url.lower().startswith(("http://", "https://"))):
            raise StaffApiError(
                business_code="IMAGES_INVALID", message="图片地址格式不正确。", status_code=400
            )
        if len(url) > 2000:
            raise StaffApiError(
                business_code="IMAGES_INVALID", message="图片地址过长。", status_code=400
            )
        images.append(url)
    return images
