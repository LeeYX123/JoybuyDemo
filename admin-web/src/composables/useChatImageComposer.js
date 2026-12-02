// 聊天/回复图片输入区（X2-06 6.2 / A2-08 / S-24）——管理端唯一一份实现。
// 2026-12-02 #4：此前这段状态机在 NotificationsView.vue 与 SupportView.vue 各抄一份，
// 且上传进度按「raw 对象」更新，导致进度条一直停在 0%（见 addFiles 里的注释）。
// 抽到 composable 后两处行为一致，也便于单测覆盖。
import { computed, reactive, ref } from 'vue'

import { useStaffAuth } from '@/composables/useStaffAuth'

const CHAT_API_BASE = import.meta.env.VITE_API_BASE_URL || '/api/v1/admin'
export const CHAT_IMAGE_MAX_COUNT = 9
export const CHAT_IMAGE_MAX_MB = 10
export const CHAT_IMAGE_ACCEPT = 'image/jpeg,image/png,image/webp'
export const CHAT_IMAGE_FORMAT_HINT = 'JPG / PNG / WebP，单张不超过 10MB，单条最多 9 张'
const CHAT_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp']

// 超限 / 超格式统一文案（与 S2-12 / C2-06 同一套规则）。
export function chatImageRejectReason(file, currentCount) {
  if (!file) return '无法读取该图片。'
  if (!CHAT_IMAGE_TYPES.includes(String(file.type || '').toLowerCase())) {
    return `${file.name}：只支持 JPG / PNG / WebP 格式`
  }
  if (file.size > CHAT_IMAGE_MAX_MB * 1024 * 1024) {
    return `${file.name}：图片不能超过 ${CHAT_IMAGE_MAX_MB}MB`
  }
  if (currentCount >= CHAT_IMAGE_MAX_COUNT) return `单条消息最多 ${CHAT_IMAGE_MAX_COUNT} 张图片`
  return ''
}

function isChatPurposeError(error) {
  return (
    error?.code === 'UPLOAD_PURPOSE_INVALID' ||
    /用途/.test(error?.message || '') ||
    error?.status === 403
  )
}

// 要显示上传进度，这里用 XHR（fetch 没有上传进度），同时带 CSRF 与 cookie。
function chatUploadOnce(form, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${CHAT_API_BASE}/media`)
    xhr.withCredentials = true
    xhr.setRequestHeader('Accept', 'application/json')
    const csrf = useStaffAuth().session.value?.csrf_token || ''
    if (csrf) xhr.setRequestHeader('X-CSRFToken', csrf)
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable || typeof onProgress !== 'function') return
      onProgress(Math.min(99, Math.round((event.loaded / event.total) * 100)))
    }
    xhr.onload = () => {
      let payload
      try {
        payload = JSON.parse(xhr.responseText)
      } catch {
        payload = null
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        // 后端实际返回 {"media": {"url": ...}}；契约里也允许直接返回 {"url": ...}。
        const url = payload?.media?.url || payload?.url || ''
        if (!url) {
          reject(
            Object.assign(new Error('上传返回缺少图片地址。'), {
              code: 'UPLOAD_BAD_RESPONSE',
              status: xhr.status,
            }),
          )
          return
        }
        resolve(url)
        return
      }
      const error = payload?.error || {}
      reject(
        Object.assign(new Error(error.message || '图片上传失败，请重试。'), {
          code: error.code || 'UPLOAD_FAILED',
          status: xhr.status,
        }),
      )
    }
    xhr.onerror = () =>
      reject(
        Object.assign(new Error('图片上传失败，请检查网络后重试。'), { code: 'NETWORK_ERROR' }),
      )
    xhr.onabort = () =>
      reject(Object.assign(new Error('图片上传已取消。'), { code: 'UPLOAD_ABORTED' }))
    xhr.send(form)
  })
}

// purpose 默认 chat；万一后端用途未放开（用途不正确 / 403），降级 review 保证可用。
async function uploadChatImage(file, purpose, fallbackPurpose, onProgress) {
  const send = (target) => {
    const form = new FormData()
    form.append('file', file)
    form.append('purpose', target)
    return chatUploadOnce(form, onProgress)
  }
  try {
    return await send(purpose)
  } catch (error) {
    if (!fallbackPurpose || fallbackPurpose === purpose || !isChatPurposeError(error)) throw error
    return send(fallbackPurpose)
  }
}

let chatImageSeed = 0

// 消息体里的图片数组 → 气泡/缩略图渲染用的 URL 列表。
export function messageImages(message) {
  const list = Array.isArray(message?.images) ? message.images : []
  return list.map((url) => String(url || '').trim()).filter(Boolean)
}

// 输入区图片状态机：uploading → done / error；error 可重试，done 才有 URL。
export function useChatImageComposer({ purpose = 'chat', fallbackPurpose = 'review' } = {}) {
  const items = reactive([])
  const error = ref('')

  const uploading = computed(() => items.some((item) => item.status === 'uploading'))
  const failed = computed(() => items.filter((item) => item.status === 'error'))
  const done = computed(() => items.filter((item) => item.status === 'done'))

  async function run(item) {
    item.status = 'uploading'
    item.progress = 0
    try {
      item.url = await uploadChatImage(item.file, purpose, fallbackPurpose, (percent) => {
        item.progress = percent
      })
      item.status = 'done'
      item.progress = 100
    } catch (uploadError) {
      item.status = 'error'
      item.errorMessage = uploadError.message
      error.value = `图片上传失败：${uploadError.message}`
    }
  }

  function addFiles(fileList) {
    const files = Array.from(fileList || [])
    if (!files.length) return
    error.value = ''
    const rejections = []
    for (const file of files) {
      const reason = chatImageRejectReason(file, items.length)
      if (reason) {
        rejections.push(reason)
        continue
      }
      chatImageSeed += 1
      const item = {
        id: `chat-image-${chatImageSeed}`,
        name: file.name,
        file,
        preview: URL.createObjectURL(file),
        url: '',
        progress: 0,
        status: 'uploading',
        errorMessage: '',
      }
      items.push(item)
      // #4：必须拿 reactive 数组里的**代理对象**跑上传。push 进 reactive([]) 后
      // 读出来才是 Proxy；继续改 raw item 不会触发依赖收集，模板里的
      // progress/status 就不会重渲染（表现为一直 0%，直到下一次 push 才一起刷新）。
      run(items[items.length - 1])
    }
    if (rejections.length) error.value = rejections.join('；')
  }

  function remove(id) {
    const index = items.findIndex((item) => item.id === id)
    if (index < 0) return
    const [removed] = items.splice(index, 1)
    if (removed?.preview) URL.revokeObjectURL(removed.preview)
  }

  function retry(id) {
    const item = items.find((entry) => entry.id === id)
    if (!item || item.status === 'uploading') return
    error.value = ''
    run(item)
  }

  function onDrop(event) {
    const files = event?.dataTransfer?.files
    if (files?.length) addFiles(files)
  }

  // 只有真带文件时才接管粘贴，普通文本粘贴不受影响。
  function onPaste(event) {
    const files = event?.clipboardData?.files
    if (!files?.length) return
    event.preventDefault()
    addFiles(files)
  }

  // 发送前收敛：先丢掉失败项（不阻塞文字），仍在上传则由调用方提示稍候。
  function prepare() {
    for (const item of [...failed.value]) remove(item.id)
    return { urls: done.value.map((item) => item.url).filter(Boolean), uploading: uploading.value }
  }

  function reset() {
    for (const item of items) {
      if (item.preview) URL.revokeObjectURL(item.preview)
    }
    items.splice(0, items.length)
    error.value = ''
  }

  return {
    items,
    error,
    uploading,
    failed,
    done,
    addFiles,
    remove,
    retry,
    onDrop,
    onPaste,
    prepare,
    reset,
  }
}
