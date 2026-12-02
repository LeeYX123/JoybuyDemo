// 会话对账（文档07 S-32 / S-33，2026-12-02）。
//
// Crisp 侧「删除整个对话」/「删除单条消息」后，我方库里对应记录被**物理删除**；
// WS 事件（conversation:removed / message:removed）尚未上线，前端只能靠轮询
// 对账：把服务端的**全量消息快照**和本地气泡比一遍——
//   · 本地有、服务端没有的服务端消息 → 移除该气泡（S-33）；
//   · 整个会话都查不到（THREAD_NOT_FOUND）→ 关闭面板并提示「该会话已结束」（S-32）。
//
// 这里只放纯函数，方便单测；网络/滚动由组件负责。
import { messageImageUrls } from './chatMedia'

// 后端在会话被物理删除后返回的错误码（merchant-chat 与 support-chat 都用
// THREAD_NOT_FOUND；其余是兼容/防御口径）。
const SESSION_GONE_CODES = new Set([
  'THREAD_NOT_FOUND',
  'SUPPORT_THREAD_NOT_FOUND',
  'MERCHANT_THREAD_NOT_FOUND',
  'CONVERSATION_NOT_FOUND',
  'CHAT_THREAD_NOT_FOUND',
])

/**
 * 服务端已不存在该会话（S-32）。
 *
 * 后端口径（2026-12-02 团队对齐）：会话被物理删除后详情接口**返回 404**。
 * 因此这里既认业务错误码，也认 HTTP 404 —— 404 一律按「该会话已结束」处理，
 * 不能当通用错误重试或弹「加载失败」。
 *
 * @param {any} payload 轮询响应体（ignoreResponseError 下解析出来的 JSON）
 * @param {number} [httpStatus] 该次请求的 HTTP 状态码（拿不到时传 0/undefined）
 * @returns {boolean}
 */
export function isSessionGone(payload, httpStatus) {
  if (Number(httpStatus) === 404) return true
  const code = payload?.error?.code
  return typeof code === 'string' && SESSION_GONE_CODES.has(code)
}

/**
 * 找出「本地有、服务端快照里没有」的**已确认**消息（S-33）。
 *
 * 只比对带 serverId 的消息：乐观发送中的气泡（无 serverId）与失败待重试的
 * 气泡不属于服务端快照，绝不能因为对账被删掉。
 *
 * @param {Array<{serverId?: number|string|null}>} localMessages 本地气泡
 * @param {Array<{id: number|string}>} serverMessages 服务端全量快照
 * @returns {Array} 需要移除的本地气泡（保持原有顺序）
 */
export function removedMessages(localMessages, serverMessages) {
  if (!Array.isArray(localMessages) || !localMessages.length) return []
  const serverIds = new Set(
    (Array.isArray(serverMessages) ? serverMessages : [])
      .filter((raw) => raw && raw.id !== undefined && raw.id !== null)
      .map((raw) => String(raw.id)),
  )
  return localMessages.filter((message) => {
    if (!message || message.serverId === undefined || message.serverId === null) return false
    return !serverIds.has(String(message.serverId))
  })
}

/**
 * 只删了某条消息里的**某一张图**（S-33 的 `image_index` 场景）：消息 id 不变，
 * 但服务端的图片列表变短了。返回需要就地改图的本地气泡。
 *
 * 规则：
 *   · 只比图片**数量**——少了就整段用服务端列表覆盖（图被删后下标会前移，
 *     逐张比对 URL 会把「删第 1 张」误判成「全换了一遍」）；
 *   · 服务端这条消息压根没带图片字段（老接口/字段省流）→ 不动本地，避免误删；
 *   · 图片变多不进这里（新增图会以新消息出现，见 applyServerMessage）。
 *
 * @param {Array<{serverId?: any, imageUrls?: string[]}>} localMessages 本地气泡
 * @param {Array<any>} serverMessages 服务端全量快照
 * @returns {Array<{ message: object, imageUrls: string[] }>}
 */
export function imageSyncChanges(localMessages, serverMessages) {
  if (!Array.isArray(localMessages) || !localMessages.length) return []
  const byId = new Map(
    (Array.isArray(serverMessages) ? serverMessages : [])
      .filter((raw) => raw && raw.id !== undefined && raw.id !== null)
      .map((raw) => [String(raw.id), raw]),
  )
  const changes = []
  for (const message of localMessages) {
    if (!message || message.serverId === undefined || message.serverId === null) continue
    const raw = byId.get(String(message.serverId))
    if (!raw) continue
    // 服务端没回图片字段 → 无法判断，保持本地原样。
    if (!Array.isArray(raw.image_urls) && typeof raw.image_url !== 'string') continue
    const serverUrls = messageImageUrls(raw)
    const localUrls = Array.isArray(message.imageUrls) ? message.imageUrls.filter(Boolean) : []
    if (serverUrls.length >= localUrls.length) continue
    changes.push({ message, imageUrls: serverUrls })
  }
  return changes
}
