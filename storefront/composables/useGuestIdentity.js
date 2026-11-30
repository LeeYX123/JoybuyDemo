// 迭代文档05 C2-03：游客标识（同一设备的匿名客服会话靠它续接，并与账号**不合并**）。
//
// 只存一个随机 UUID 在 localStorage：不采集任何额外个人信息（没有邮箱、没有
// 手机号、没有指纹），仅用于「同设备刷新后会话还能继续」以及后端游客发图限流。
const STORAGE_KEY = 'joybuy-guest-id'

let cached = ''

function readStorage() {
  try {
    return window.localStorage.getItem(STORAGE_KEY) || ''
  } catch {
    return ''
  }
}

function writeStorage(value) {
  try {
    window.localStorage.setItem(STORAGE_KEY, value)
  } catch {
    // 隐私模式/禁用存储：本次会话内仍可用内存值，刷新后重新生成（可接受）。
  }
}

/** 取得（必要时生成）本设备的游客标识；服务端渲染返回空串。 */
export function ensureGuestId() {
  if (typeof window === 'undefined') return ''
  if (cached) return cached
  cached = readStorage()
  if (!cached) {
    cached =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `guest-${Date.now()}-${Math.random().toString(36).slice(2)}`
    writeStorage(cached)
  }
  return cached
}
