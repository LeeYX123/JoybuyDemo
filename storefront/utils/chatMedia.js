// 迭代文档05 X2-04 / X2-06 / C2-06：聊天图片的统一校验口径。
//
// 三端（购物端客服、买家↔商家、商家端/管理端）共用同一套规则：格式
// jpg/png/webp、单张 ≤10MB、单条 ≤9 张。前端在这里做「即时提示」的第一道
// 校验（不发请求就给结论），后端 store_uploads 仍是最终裁决者。
export const CHAT_IMAGE_MAX_BYTES = 10 * 1024 * 1024
export const CHAT_IMAGE_MAX_COUNT = 9
export const CHAT_IMAGE_MIME_TYPES = ['image/jpeg', 'image/png', 'image/webp']
export const CHAT_IMAGE_EXTENSIONS = ['jpg', 'jpeg', 'png', 'webp']

export function isChatImageType(file) {
  const type = String(file?.type || '').toLowerCase()
  if (type) return CHAT_IMAGE_MIME_TYPES.includes(type)
  // 部分环境（拖拽自剪贴板/老浏览器）拿不到 MIME，退回扩展名判断。
  const name = String(file?.name || '').toLowerCase()
  if (!name.includes('.')) return false
  return CHAT_IMAGE_EXTENSIONS.includes(name.split('.').pop())
}

/**
 * 校验一批待发图片，返回「可上传」与「被拒」两组。
 *
 * `existingCount` 是本条消息已经选了但还没发出去的张数，用于累计 9 张上限。
 * 错误码：`type` / `tooLarge` / `tooMany`，调用方据此映射 locales 的
 * `media.typeError` / `media.tooLarge` / `media.tooMany`（不静默失败）。
 */
export function validateChatImageFiles(files, { existingCount = 0 } = {}) {
  const accepted = []
  const errors = []
  let count = Number(existingCount) || 0
  for (const file of Array.from(files || [])) {
    if (count >= CHAT_IMAGE_MAX_COUNT) {
      errors.push({ code: 'tooMany', name: file?.name || '' })
      continue
    }
    if (!isChatImageType(file)) {
      errors.push({ code: 'type', name: file?.name || '' })
      continue
    }
    if (Number(file?.size || 0) > CHAT_IMAGE_MAX_BYTES) {
      errors.push({ code: 'tooLarge', name: file?.name || '' })
      continue
    }
    accepted.push(file)
    count += 1
  }
  return { accepted, errors }
}

/**
 * 会话列表 / 服务端回传的最后一条消息预览文案：图片不算文字，只显示
 * 「［图片］」或「［图片 ×3］」（X2-06 6.4-2：不得显示原始 URL）。
 */
export function chatMessagePreview(body, imageUrls, translate) {
  const urls = Array.isArray(imageUrls) ? imageUrls.filter(Boolean) : []
  const text = String(body || '').trim()
  const t = typeof translate === 'function' ? translate : (key) => key
  const imagePart = urls.length
    ? urls.length > 1
      ? t('media.previewMany', { count: urls.length })
      : t('media.previewOne')
    : ''
  if (!imagePart) return text
  return text ? `${imagePart} ${text}` : imagePart
}

/** 把消息对象上的图片字段归一成 URL 数组（兼容单图 `image_url` 与多图 `image_urls`）。 */
export function messageImageUrls(raw) {
  const list = Array.isArray(raw?.image_urls) ? raw.image_urls : []
  const single = raw?.image_url ? [raw.image_url] : []
  const merged = [...list, ...single].map((item) => String(item || '')).filter(Boolean)
  return [...new Set(merged)]
}

export const CHAT_UPLOAD_URL = '/api/v1/account/chat/media'
