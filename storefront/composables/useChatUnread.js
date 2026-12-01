// 右下角聊天入口的未读红标（2026-12-01 修复：客服/商家回复后入口没有任何未读提示）。
//
// 数据源是**轻量聚合**接口 `GET /api/v1/account/chat/unread`（只读，不碰已读状态，
// 见 backend/accounts_buyers/views_chat_unread.py）：
//   { support_unread, merchant_unread, support_thread_id, merchant_thread_id }
//
// 设计要点：
//  · 【客服】与【联系商家】两个入口共用**同一份** state（`useState('chat-unread')`），
//    全站只跑**一个**定时器、一个 visibilitychange 监听（模块级单例 + 订阅计数），
//    避免两个组件各拉一遍；
//  · 拉取时机：组件挂载（页面加载）、面板打开/关闭后、每 45s 轮询；
//    `document.hidden` 时跳过，恢复可见立刻补一次；
//  · 失败静默降级：保留上次数字，绝不弹错（轮询路径不能每 45s 骚一次错误提示）；
//  · 已读语义完全沿用现有接口：GET /messages 打开会话时后端就清零 buyer_unread，
//    前端只在"读到消息"之后把本地数字归 0（`markSupportRead`/`markMerchantRead`），
//    不发明第二套已读接口。
import { computed, onBeforeUnmount, onMounted } from 'vue'
import { useState } from '#imports'

import { ensureGuestId } from './useGuestIdentity'

export const CHAT_UNREAD_URL = '/api/v1/account/chat/unread'
export const CHAT_UNREAD_POLL_MS = 45 * 1000

// 同一瞬间的重复请求（两个入口同时挂载 / 面板开合 + 可见性切回）合并成一次。
const MIN_FETCH_GAP_MS = 1200

/** 角标文案：0 → 空（不显示），>99 → 99+。 */
export function formatUnreadBadge(value) {
  const count = Math.floor(Number(value))
  if (!Number.isFinite(count) || count <= 0) return ''
  return count > 99 ? '99+' : String(count)
}

// 模块级单例（只在浏览器侧读写）：定时器 + 可见性监听 + 首屏 state 引用。
const poller = {
  timer: null,
  subscribers: 0,
  inFlight: false,
  lastFetchAt: 0,
  state: null,
  visibilityBound: false,
}

function emptyState() {
  return {
    support: 0,
    merchant: 0,
    supportThreadId: null,
    merchantThreadId: null,
    loaded: false,
  }
}

function toCount(value) {
  const count = Math.floor(Number(value))
  return Number.isFinite(count) && count > 0 ? count : 0
}

function applyPayload(payload) {
  const holder = poller.state
  if (!holder || !payload || payload.error) return
  holder.value = {
    support: toCount(payload.support_unread),
    merchant: toCount(payload.merchant_unread),
    supportThreadId: payload.support_thread_id || null,
    merchantThreadId: payload.merchant_thread_id || null,
    loaded: true,
  }
}

async function fetchUnread({ force = false } = {}) {
  if (typeof document === 'undefined') return
  if (poller.inFlight) return
  if (!force && Date.now() - poller.lastFetchAt < MIN_FETCH_GAP_MS) return
  poller.inFlight = true
  try {
    const guestId = ensureGuestId()
    const payload = await $fetch(CHAT_UNREAD_URL, {
      credentials: 'include',
      headers: guestId ? { 'X-Guest-Id': guestId } : {},
      ignoreResponseError: true,
    })
    // 失败（网络异常/5xx/未登录 401）一律保留上次数字，不清零、不弹错。
    applyPayload(payload)
  } catch {
    // 静默降级：下次轮询再试。
  } finally {
    poller.lastFetchAt = Date.now()
    poller.inFlight = false
  }
}

function onVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden) fetchUnread({ force: true })
}

function retain(state) {
  poller.state = state
  poller.subscribers += 1
  if (typeof document === 'undefined') return
  if (!poller.timer) {
    poller.timer = setInterval(() => {
      if (!document.hidden) fetchUnread({ force: true })
    }, CHAT_UNREAD_POLL_MS)
  }
  if (!poller.visibilityBound) {
    document.addEventListener('visibilitychange', onVisibilityChange)
    poller.visibilityBound = true
  }
}

function release() {
  poller.subscribers = Math.max(0, poller.subscribers - 1)
  if (poller.subscribers > 0) return
  if (poller.timer) {
    clearInterval(poller.timer)
    poller.timer = null
  }
  if (typeof document !== 'undefined' && poller.visibilityBound) {
    document.removeEventListener('visibilitychange', onVisibilityChange)
    poller.visibilityBound = false
  }
  poller.state = null
  poller.inFlight = false
}

/**
 * 未读数：两个入口共用一份响应式状态 + 一份轮询。
 *
 * @returns {{
 *   supportUnread: import('vue').ComputedRef<number>,
 *   merchantUnread: import('vue').ComputedRef<number>,
 *   supportBadge: import('vue').ComputedRef<string>,
 *   merchantBadge: import('vue').ComputedRef<string>,
 *   refresh: () => Promise<void>,
 *   markSupportRead: () => void,
 *   markMerchantRead: () => void,
 * }}
 */
export function useChatUnread() {
  const state = useState('chat-unread', emptyState)

  const supportUnread = computed(() => toCount(state.value?.support))
  const merchantUnread = computed(() => toCount(state.value?.merchant))
  const supportBadge = computed(() => formatUnreadBadge(supportUnread.value))
  const merchantBadge = computed(() => formatUnreadBadge(merchantUnread.value))

  // 打开会话并读到消息后归 0（后端 GET /messages 已经把 buyer_unread 清零，
  // 这里只同步本地数字，避免等下一次轮询才变 0）。
  function markSupportRead() {
    if (state.value) state.value = { ...state.value, support: 0 }
  }

  function markMerchantRead() {
    if (state.value) state.value = { ...state.value, merchant: 0 }
  }

  async function refresh() {
    await fetchUnread({ force: true })
  }

  onMounted(() => {
    retain(state)
    refresh()
  })
  onBeforeUnmount(release)

  return {
    supportUnread,
    merchantUnread,
    supportBadge,
    merchantBadge,
    refresh,
    markSupportRead,
    markMerchantRead,
  }
}

export default useChatUnread
