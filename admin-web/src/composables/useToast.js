import { ref } from 'vue'

// 全局轻提示（toast）：模块级单例，任何页面 notify() 都会进同一队列。
// 只用于「操作成功/跳过数量」这类瞬时反馈；表单错误仍用页内 notice--error。
const toasts = ref([])
let seq = 0

function dismiss(id) {
  toasts.value = toasts.value.filter((item) => item.id !== id)
}

function notify(message, tone = 'ok', timeout = 4200) {
  const text = String(message || '').trim()
  if (!text) return null
  seq += 1
  const id = seq
  toasts.value.push({ id, message: text, tone })
  if (timeout > 0) {
    setTimeout(() => dismiss(id), timeout)
  }
  return id
}

export function useToast() {
  return { toasts, notify, dismiss }
}
