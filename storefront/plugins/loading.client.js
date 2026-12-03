// 购物端全局数据加载态（2026-12-03）。
//
// 拦截 window.fetch：只有前台数据请求计数，后台轮询（客服/商家聊天、未读、
// 通知、购物车角标、会话探测）由 utils/loadingRequest.js 排除，
// 避免 WS/定时轮询让页面周期性闪 loading。
import { beginGlobalLoading, endGlobalLoading } from '../composables/useGlobalLoading'
import { shouldTrackLoadingRequest } from '../utils/loadingRequest'

export default defineNuxtPlugin(() => {
  if (import.meta.server) return

  const originalFetch = window.fetch.bind(window)

  window.fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input?.url || ''
    if (!shouldTrackLoadingRequest(url)) return originalFetch(input, init)

    beginGlobalLoading()
    try {
      return await originalFetch(input, init)
    } finally {
      endGlobalLoading()
    }
  }
})
