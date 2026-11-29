import { onBeforeUnmount, onMounted, reactive } from 'vue'

import { apiRequest } from '@/lib/api'

// 【商家管理】待审核入驻申请数（文档 04 M04）。
//
// 数据源是轻量 COUNT 端点 /merchant-applications/counts（只一条 COUNT，不取列表）：
// - 模块级单例状态，侧边导航徽标与商家管理页共用，避免各请求一次；
// - 刷新时机：应用启动、路由切换（由调用方触发）、审核/驳回成功回调里（实时递减）；
// - 轮询：45s 一次，且仅在页面可见时轮询，页面重新可见时立即补一次。
// 计数口径只含 PENDING（不含驳回重申的历史记录），0 时徽标不渲染。
const POLL_MS = 45000

const badge = reactive({
  pending: 0,
  loaded: false,
})

let inFlight = null
let timer = null

export async function refreshMerchantApplicationBadge() {
  if (inFlight) return inFlight
  inFlight = apiRequest('/merchant-applications/counts')
    .then((payload) => {
      badge.pending = Number(payload?.pending) || 0
      badge.loaded = true
      return badge
    })
    .catch(() => {
      // 无权限 / 网络失败时静默（徽标不显示错误，避免污染导航）。
      return badge
    })
    .finally(() => {
      inFlight = null
    })
  return inFlight
}

function tick() {
  if (typeof document !== 'undefined' && document.hidden) return
  refreshMerchantApplicationBadge()
}

function onVisibilityChange() {
  if (!document.hidden) refreshMerchantApplicationBadge()
}

// 在侧边导航（常驻组件）里调用一次，负责全局轮询生命周期。
export function useMerchantApplicationBadgePolling() {
  onMounted(() => {
    refreshMerchantApplicationBadge()
    timer = setInterval(tick, POLL_MS)
    document.addEventListener('visibilitychange', onVisibilityChange)
  })
  onBeforeUnmount(() => {
    if (timer) clearInterval(timer)
    timer = null
    document.removeEventListener('visibilitychange', onVisibilityChange)
  })
}

export function useMerchantApplicationBadge() {
  return { badge, refreshMerchantApplicationBadge }
}
