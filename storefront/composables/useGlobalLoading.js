// 全站数据加载计数（2026-12-03）。
//
// 购物端的 API 请求都走浏览器 fetch（$fetch/useFetch 底层同源），
// plugins/loading.client.js 在此计数；LoadingOverlay 据此显示脉冲加载态。
// 用 useState 保证 SSR/客户端共享同一个 key，不在服务端渲染遮罩。
export function useGlobalLoadingCount() {
  return useState('global-loading-count', () => 0)
}

export function beginGlobalLoading() {
  const count = useGlobalLoadingCount()
  count.value += 1
}

export function endGlobalLoading() {
  const count = useGlobalLoadingCount()
  count.value = Math.max(0, count.value - 1)
}
