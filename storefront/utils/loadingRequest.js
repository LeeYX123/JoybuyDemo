// 哪些请求应该触发全局 loading（2026-12-03）。
//
// 后台轮询/实时会话相关的请求不触发：客服与商家聊天、未读角标、通知、
// 购物车角标、会话探测——这些通常每 5~45 秒跑一次，触发全屏遮罩会周期性闪烁。
const SKIP_PATTERNS = [
  /\/chat\b/,
  /\/support-chat\b/,
  /\/merchant-chat\b/,
  /\/notifications\b/,
  /\/cart\b/,
  /\/session\b/,
]

// 商品详情页内切换规格（?sku=）只更新价格/图片，不弹全屏 loading。
// 首屏/从列表进入 PDP 的请求不带 sku 参数，仍然正常显示加载态。
const PRODUCT_DETAIL_WITH_SKU = /\/api\/v1\/products\/[^/?]+.*[?&]sku=/

export function shouldTrackLoadingRequest(url) {
  const value = String(url || '')
  if (!value.includes('/api/')) return false
  if (PRODUCT_DETAIL_WITH_SKU.test(value)) return false
  return !SKIP_PATTERNS.some((pattern) => pattern.test(value))
}
