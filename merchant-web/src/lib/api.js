import { uuidv4 } from './uuid.js'
import { beginLoading, endLoading } from './loading.js'

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || '/api/v1'

const MESSAGES = {
  MERCHANT_AUTH_REQUIRED: '登录状态已过期，请重新登录。',
  MERCHANT_MEMBERSHIP_REQUIRED: '该账号未绑定任何店铺，请联系平台客服。',
  MERCHANT_CONTEXT_REQUIRED: '你属于多家店铺，请先在顶部选择要操作的店铺。',
  MERCHANT_NOT_ACCESSIBLE: '无权访问该店铺。',
  MERCHANT_PERMISSION_DENIED: '当前店铺角色无权执行该操作。',
  STAFF_AUTH_REQUIRED: '登录状态已过期，请重新登录。',
  INVALID_STAFF_CREDENTIALS: '邮箱或密码不正确。',
  STAFF_ACCOUNT_DISABLED: '该账号已被停用。',
}

export class ApiError extends Error {
  constructor(message, { status = 0, code = 'NETWORK_ERROR', requestId = null } = {}) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
    this.requestId = requestId
  }
}

// 当前选中的店铺，由 useMerchantSession 维护；请求时以头部显式带上。
let currentShopId = ''

export function setCurrentShop(id) {
  currentShopId = id || ''
}

export function getCurrentShop() {
  return currentShopId
}

// 商家端当前商品数据 locale（en-GB / zh-CN / de-DE …），由 folio/i18n.js 写入
// localStorage：购物端【切换商家端】带进来的 ?lang= 或商家端手动切语言。
// 请求统一带 Accept-Language，后端据此返回本地化商品名（缺失回退原文）。
export const MERCHANT_LOCALE_KEY = 'joybuy.merchant.locale'

export function getApiLocale() {
  try {
    return (window.localStorage.getItem(MERCHANT_LOCALE_KEY) || '').trim()
  } catch {
    return ''
  }
}

// 请求超时（毫秒）：0/undefined = 不限时。超时走 AbortController 真正中止请求，
// 抛 ApiError（code=TIMEOUT），调用方按「发送超时，请重试」口径提示。
export const REQUEST_TIMEOUT_MESSAGE = '请求超时，请稍后重试'

async function apiRequestRaw(path, options = {}) {
  const requestId = uuidv4()
  const headers = {
    Accept: 'application/json',
    'X-Request-ID': requestId,
    // 2026-12-01：时间展示统一按平台时区（Europe/London），不再发送浏览器时区。
    ...options.headers,
  }
  if (currentShopId) headers['X-Merchant-Id'] = currentShopId
  if (!headers['Accept-Language']) {
    const locale = getApiLocale()
    if (locale) headers['Accept-Language'] = locale
  }

  // 超时中止：fetch 与响应体读取都要在 controller 的信号之下。
  const controller = new AbortController()
  let timer = null
  const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : 0
  if (timeoutMs) {
    timer = setTimeout(() => controller.abort(new DOMException('timeout', 'TimeoutError')), timeoutMs)
  }

  let response
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      ...options,
      credentials: 'include',
      headers,
      signal: controller.signal,
    })
  } catch {
    if (timer) clearTimeout(timer)
    if (controller.signal.aborted) {
      throw new ApiError(REQUEST_TIMEOUT_MESSAGE, { requestId, code: 'TIMEOUT' })
    }
    throw new ApiError('网络请求失败，请检查连接后重试。', { requestId })
  }

  let payload
  try {
    const contentType = response.headers.get('content-type') || ''
    payload = contentType.includes('application/json') ? await response.json() : null
  } catch {
    if (timer) clearTimeout(timer)
    if (controller.signal.aborted) {
      throw new ApiError(REQUEST_TIMEOUT_MESSAGE, { requestId, code: 'TIMEOUT' })
    }
    throw new ApiError('网络请求失败，请检查连接后重试。', { requestId })
  }
  if (timer) clearTimeout(timer)

  if (!response.ok) {
    // 后端统一包成 {error:{code,message}}；同时兼容扁平的 {code,message}，
    // 避免业务提示（如「余额不足，无法发货」）被通用文案吃掉。
    const code = payload?.error?.code || payload?.code || 'API_ERROR'
    const message =
      MESSAGES[code]
      || payload?.error?.message
      || payload?.message
      || `请求失败（${response.status}），请稍后重试。`
    throw new ApiError(message, {
      status: response.status,
      code,
      requestId: payload?.request_id || requestId,
    })
  }

  return payload
}

// 后台轮询/实时通道的请求不触发全局加载态（2026-12-03 用户反馈：
// 消息走 WS + 定时轮询，会让页面隔一会儿闪一次 loading）。
let silentLoadingDepth = 0

// 消息/通知类接口天然是实时或轮询驱动，打开页面后不应再触发全屏 loading。
const BACKGROUND_API_PATTERNS = [
  /\/merchant\/chats?\b/,
  /\/merchant\/conversations\b/,
  /\/merchant\/notifications\b/,
]

export function withSilentLoading(fn) {
  silentLoadingDepth += 1
  try {
    return fn()
  } finally {
    silentLoadingDepth -= 1
  }
}

// 全局数据加载态：仅前台请求计数；轮询/消息类接口走静默，不弹遮罩。
export async function apiRequest(path, options = {}) {
  if (
    options.silent
    || silentLoadingDepth > 0
    || BACKGROUND_API_PATTERNS.some((pattern) => pattern.test(path))
  ) {
    return apiRequestRaw(path, options)
  }
  beginLoading()
  try {
    return await apiRequestRaw(path, options)
  } finally {
    endLoading()
  }
}

// 商家端写操作：/merchant/* 走同一套员工会话，CSRF 头不能少。
// timeoutMs：请求超时（毫秒），0/缺省 = 不限时（消息发送等长操作由调用方传）。
export async function merchantWrite(path, body, method = 'POST', timeoutMs = 0) {
  const session = await apiRequest('/merchant/session')
  return apiRequest(path, {
    method,
    headers: {
      'Content-Type': 'application/json',
      'X-CSRFToken': session.csrf_token || '',
    },
    body: JSON.stringify(body ?? {}),
    timeoutMs,
  })
}

// 图片上传：multipart 表单。
// 不能手动设 Content-Type —— 浏览器要自己补 boundary，设了后端就解析不出文件。
export async function merchantUpload(file, purpose, timeoutMs = 0) {
  const session = await apiRequest('/merchant/session')
  const form = new FormData()
  form.append('file', file)
  form.append('purpose', purpose)
  return apiRequest('/merchant/media', {
    method: 'POST',
    headers: { 'X-CSRFToken': session.csrf_token || '' },
    body: form,
    timeoutMs,
  })
}
