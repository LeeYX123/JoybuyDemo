import { computed, ref } from 'vue'

import { useLocale } from './useLocale'
import { ensureGuestId } from './useGuestIdentity'
import {
  CHAT_IMAGE_MAX_COUNT,
  CHAT_UPLOAD_URL,
  validateChatImageFiles,
} from '../utils/chatMedia'

// 迭代文档05 C2-06 / X2-06 / C2-03：聊天发图（平台客服与买家↔商家共用）。
//
// 统一行为（两处输入框完全一致）：
//   · 【添加图片】按钮点击选择、拖拽入框、粘贴截图三种入口；
//   · 格式 jpg/png/webp、单张 ≤10MB、单条 ≤9 张；超限/超格式**即时提示**；
//   · 上传中显示占位与进度，失败可重试，且**不阻塞**文字消息发送
//     （文字走各自的发送链路，图片只等自己的 upload 结果）；
//   · 游客同样可发图（带 X-Guest-Id，后端按会话/设备/IP 限流）。
//
// 上传接口契约（后端 accounts_buyers/views_chat_media.py 已实现）：
//   POST /api/v1/account/chat/media   multipart: file, purpose=chat
//   成功 201 → { url, urls, media }；游客超限 429 → code=CHAT_UPLOAD_LIMITED。
export function useChatUpload() {
  const { t } = useLocale()
  const attachments = ref([])
  const notice = ref('')
  const limited = ref(false)
  let seq = 0

  const uploading = computed(() => attachments.value.some((item) => item.status === 'uploading'))
  const pending = computed(() => attachments.value.length)
  const readyUrls = computed(() =>
    attachments.value.filter((item) => item.status === 'done' && item.url).map((item) => item.url),
  )
  const canAddMore = computed(() => attachments.value.length < CHAT_IMAGE_MAX_COUNT)

  function translateError(code) {
    if (code === 'tooMany' || code === 'CHAT_IMAGE_LIMIT_EXCEEDED') {
      return t('media.tooMany', { max: CHAT_IMAGE_MAX_COUNT })
    }
    if (code === 'tooLarge' || code === 'FILE_TOO_LARGE') return t('media.tooLarge')
    if (code === 'type' || code === 'FILE_NOT_IMAGE' || code === 'FILE_TYPE_UNSUPPORTED') {
      return t('media.typeError')
    }
    if (code === 'CHAT_UPLOAD_LIMITED') return t('media.limited')
    return t('media.uploadFailed')
  }

  async function csrfToken() {
    try {
      const session = await $fetch('/api/v1/auth/buyer/session', {
        credentials: 'include',
        ignoreResponseError: true,
      })
      return session?.csrf_token || ''
    } catch {
      return ''
    }
  }

  /**
   * 取数组里的**响应式代理**对象（而不是 `addFiles` 里那个原始字面量）。
   *
   * 根因（2026-12-01）：对象 `attachments.value = [...attachments.value, attachment]`
   * 入列后，Vue 的 `ref([])` 深度代理只对**读取时**返回的代理对象建依赖；后续直接改
   * 原始 `attachment.status/progress/url` 不触发任何依赖 → 模板百分比停在 0%、
   * `readyUrls` 永远为空、发送按钮一直 disabled。所有状态写入必须走这里拿到的代理。
   */
  function findAttachment(id) {
    return attachments.value.find((item) => item.id === id)
  }

  // 用 XHR 而不是 $fetch：需要 upload.progress 事件画进度条（占位 + 百分比）。
  // 注意 `attachment` 必须是 `findAttachment()` 拿到的代理对象，进度才会渲染。
  function sendFile(attachment, token) {
    return new Promise((resolve) => {
      if (typeof XMLHttpRequest === 'undefined') {
        resolve({ status: 0, body: null })
        return
      }
      const form = new FormData()
      form.append('file', attachment.file)
      form.append('purpose', 'chat')
      const xhr = new XMLHttpRequest()
      xhr.open('POST', CHAT_UPLOAD_URL, true)
      xhr.withCredentials = true
      if (token) xhr.setRequestHeader('X-CSRFToken', token)
      const guestId = ensureGuestId()
      if (guestId) xhr.setRequestHeader('X-Guest-Id', guestId)
      xhr.upload.onprogress = (event) => {
        if (!event.lengthComputable) return
        attachment.progress = Math.min(99, Math.round((event.loaded / event.total) * 100))
      }
      xhr.onload = () => {
        let body = null
        try {
          body = JSON.parse(xhr.responseText || 'null')
        } catch {
          // 非 JSON 响应（网关错误页等）：按上传失败处理，body 保持 null。
        }
        resolve({ status: xhr.status, body })
      }
      xhr.onerror = () => resolve({ status: 0, body: null })
      xhr.ontimeout = () => resolve({ status: 0, body: null })
      xhr.send(form)
    })
  }

  /**
   * 上传单张图。**只接受附件 id**，状态一律写到 `findAttachment(id)`（响应式代理）上；
   * 直接改 `addFiles` 里的原始字面量不会触发视图更新（见 `findAttachment` 注释）。
   */
  async function upload(id) {
    let target = findAttachment(id)
    if (!target) return
    target.status = 'uploading'
    target.progress = 0
    target.errorCode = ''
    const token = await csrfToken()
    // await 之后可能已被 removeAttachment() 移除：重新取一次代理，取不到就放弃。
    target = findAttachment(id)
    if (!target) return
    const { status, body } = await sendFile(target, token)
    target = findAttachment(id)
    if (!target) return
    const url = body?.url || (Array.isArray(body?.urls) ? body.urls[0] : '')
    if (status >= 200 && status < 300 && url) {
      target.url = url
      target.progress = 100
      target.status = 'done'
      return
    }
    const code = body?.error?.code || body?.code || 'upload'
    target.status = 'error'
    target.errorCode = code
    if (code === 'CHAT_UPLOAD_LIMITED') limited.value = true
    notice.value = translateError(code)
  }

  /** 三种入口共用：校验 → 入列 → 并行上传（不等待，文字可照发）。 */
  function addFiles(fileList) {
    notice.value = ''
    const files = Array.from(fileList || [])
    if (!files.length) return
    const { accepted, errors } = validateChatImageFiles(files, {
      existingCount: attachments.value.length,
    })
    if (errors.length) notice.value = translateError(errors[0].code)
    accepted.forEach((file) => {
      seq += 1
      const attachment = {
        id: `att-${seq}`,
        file,
        name: file.name || '',
        previewUrl: typeof URL !== 'undefined' && URL.createObjectURL ? URL.createObjectURL(file) : '',
        url: '',
        status: 'uploading',
        progress: 0,
        errorCode: '',
      }
      attachments.value = [...attachments.value, attachment]
      // 传 id，让 upload() 自己从数组里取代理对象（改原始字面量不会触发更新）。
      upload(attachment.id)
    })
  }

  function onPaste(event) {
    const items = event?.clipboardData?.items || []
    const files = []
    for (const item of items) {
      if (item?.kind === 'file') {
        const file = item.getAsFile?.()
        if (file) files.push(file)
      }
    }
    if (!files.length) return false
    event.preventDefault?.()
    addFiles(files)
    return true
  }

  function onDrop(event) {
    const files = event?.dataTransfer?.files
    if (!files || !files.length) return false
    event.preventDefault?.()
    addFiles(files)
    return true
  }

  function removeAttachment(id) {
    const target = attachments.value.find((item) => item.id === id)
    if (target?.previewUrl && typeof URL !== 'undefined' && URL.revokeObjectURL) {
      URL.revokeObjectURL(target.previewUrl)
    }
    attachments.value = attachments.value.filter((item) => item.id !== id)
    if (!attachments.value.length) notice.value = ''
  }

  function retryAttachment(id) {
    const target = attachments.value.find((item) => item.id === id)
    if (!target || target.status === 'uploading') return
    notice.value = ''
    if (target.errorCode === 'CHAT_UPLOAD_LIMITED') limited.value = false
    // 走与首次上传完全相同的路径：upload() 内部再取一次代理对象。
    upload(id)
  }

  function clear() {
    attachments.value.forEach((item) => {
      if (item.previewUrl && typeof URL !== 'undefined' && URL.revokeObjectURL) {
        URL.revokeObjectURL(item.previewUrl)
      }
    })
    attachments.value = []
    notice.value = ''
    limited.value = false
  }

  return {
    attachments,
    notice,
    limited,
    uploading,
    pending,
    readyUrls,
    canAddMore,
    addFiles,
    onPaste,
    onDrop,
    removeAttachment,
    retryAttachment,
    clear,
    translateError,
  }
}
