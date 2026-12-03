// 页面停留期间的「静默重拉」：切回标签页 / 窗口重新获得焦点时刷一次数据。
//
// 背景（批次 5，2026-12-03）：管理端列表都是「打开时拉一次」的快照，买家在购物端
// 改名后，已经开着的页面不会自己变（例如【用户端管理】用户名、【评价管理】评价人）。
// 这里统一成一套行为，避免各页自己写一份：
//   * 2 秒节流：visibilitychange + focus 常常连着触发，只真正发一次请求；
//   * 静默：调用方的 refresh 自己传 ``{ silent: true }``，不置 loading、不闪骨架；
//   * 页面不可见（切到后台）时直接跳过；弹窗/抽屉开着时由 ``shouldSkip`` 拦住，
//     避免打断正在输入的表单。
import { onMounted, onUnmounted } from 'vue'

export const FOCUS_REFRESH_THROTTLE_MS = 2000

export function useRefreshOnFocus(refresh, { throttleMs = FOCUS_REFRESH_THROTTLE_MS, shouldSkip } = {}) {
  let lastRefreshAt = 0

  function onFocusOrVisible() {
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    const now = Date.now()
    if (now - lastRefreshAt < throttleMs) return
    lastRefreshAt = now
    if (shouldSkip && shouldSkip()) return
    refresh()
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', onFocusOrVisible)
    window.addEventListener('focus', onFocusOrVisible)
  })

  onUnmounted(() => {
    document.removeEventListener('visibilitychange', onFocusOrVisible)
    window.removeEventListener('focus', onFocusOrVisible)
  })

  return onFocusOrVisible
}
