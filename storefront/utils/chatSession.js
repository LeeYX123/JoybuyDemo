// 迭代文档05 C2-11：会话清理口径（两条线必须分清）。
//
// ① 买家 ↔ 平台客服：以**最后一条消息时间**为基准，>24h 且期间无新消息 →
//    打开时前端清空显示回欢迎语。只清展示、不删数据，客服侧仍可见全部历史。
//    **计时用服务端时间**（响应里的 `server_time` / 线程上的服务端时间字段），
//    绝不读本地时钟（改系统时间不得误清）。
// ② 买家 ↔ 商家：**永不自动清理**（售后举证），只提供手动【清除】（软隐藏）。
export const SUPPORT_IDLE_WINDOW_MS = 24 * 60 * 60 * 1000

/** 解析服务端时间：接受 ISO 字符串 / 毫秒数 / 秒数，非法值返回 0。 */
export function parseServerTime(value) {
  if (value === null || value === undefined || value === '') return 0
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return 0
    // 10 位按秒级时间戳处理。
    return value < 1e12 ? value * 1000 : value
  }
  const parsed = Date.parse(String(value))
  return Number.isNaN(parsed) ? 0 : parsed
}

/**
 * 从消息接口响应里取服务端「现在」与当前会话起点。
 *
 * 契约（需后端对齐）：GET /api/v1/account/support-chat/messages 的响应带
 * `server_time`（ISO8601，服务端 now）；线程对象上带 `session_started_at`。
 * 两个字段都缺失时返回 0 —— 此时**不清展示**（宁可保留历史，也不拿本地时钟误清）。
 */
export function resolveServerClock(payload) {
  const thread = payload?.thread || {}
  return {
    serverNow: parseServerTime(
      payload?.server_time ?? thread.server_time ?? payload?.now ?? thread.now,
    ),
    sessionStartedAt: parseServerTime(
      payload?.session_started_at ?? thread.session_started_at,
    ),
  }
}

function messageTime(message) {
  return parseServerTime(message?.created_at || message?.last_message_at)
}

/**
 * 平台客服会话「应该显示哪些消息」。
 *
 * - 有 `sessionStartedAt`：只保留该时间点之后的消息（后端开新会话时不回灌历史）；
 * - 有 `serverNow`：若最后一条消息距今 >24h，整段清空（回欢迎语初始态）；
 * - 缺服务端时间：原样返回（不误清）。
 */
export function filterSupportMessages(messages, { serverNow = 0, sessionStartedAt = 0 } = {}) {
  const list = Array.isArray(messages) ? messages.filter(Boolean) : []
  if (!list.length) return []
  // 允许传 ISO 字符串（后端直出）或毫秒数。
  const now = parseServerTime(serverNow)
  const startedAt = parseServerTime(sessionStartedAt)
  let visible = list
  if (startedAt) {
    visible = visible.filter((message) => {
      const at = messageTime(message)
      // 时间不可解析时保留（宁可多显示，也不要吞掉一条真实消息）。
      return !at || at >= startedAt
    })
  }
  if (!visible.length) return []
  const last = visible.reduce((best, message) => Math.max(best, messageTime(message)), 0)
  if (now && last && now - last > SUPPORT_IDLE_WINDOW_MS) return []
  return visible
}

/** 判定「是否因 >24h 空闲而清空」（供单测与埋点用，不影响渲染逻辑）。 */
export function shouldClearSupportHistory(messages, clock = {}) {
  const list = Array.isArray(messages) ? messages.filter(Boolean) : []
  if (!list.length) return false
  return filterSupportMessages(list, clock).length === 0
}

// ---------------------------------------------------------------------------
// ② 买家 ↔ 商家：只手动清（软隐藏）。
// ---------------------------------------------------------------------------
// 语义：仅清除该消费者侧显示（不删消息、不影响商家端与售后取证）。做法是记住
// 「本次清除的时刻」，渲染时过滤掉早于该时刻的消息；商家之后发的新消息时间
// 更晚，自然继续显示。时间取浏览器当前时刻仅用于**本机标记**，不参与任何
// 24h 判定（那条线只看服务端时间）。
const CLEARED_STORAGE_PREFIX = 'joybuy-chat-cleared:'

export function filterClearedMessages(messages, clearedAt = 0) {
  const list = Array.isArray(messages) ? messages.filter(Boolean) : []
  const cutoff = Number(clearedAt) || 0
  if (!cutoff) return list
  return list.filter((message) => {
    const at = parseServerTime(message?.created_at)
    if (!at) return true
    return at > cutoff
  })
}

export function readClearedAt(key) {
  if (typeof window === 'undefined' || !key) return 0
  try {
    return Number(window.localStorage.getItem(`${CLEARED_STORAGE_PREFIX}${key}`) || 0) || 0
  } catch {
    return 0
  }
}

export function writeClearedAt(key, at) {
  if (typeof window === 'undefined' || !key) return
  try {
    window.localStorage.setItem(`${CLEARED_STORAGE_PREFIX}${key}`, String(at))
  } catch {
    // 存储不可用（隐私模式）：本次会话内仍然按内存里的 clearedAt 过滤。
  }
}
