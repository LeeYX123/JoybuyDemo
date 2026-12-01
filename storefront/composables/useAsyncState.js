import { computed, ref } from 'vue'

// 迭代文档07 C-09：所有「需要等接口」的提交/加载统一走这份小工具，避免各页
// 各写一套 pending / error / 防重复点击。
//
//   const { pending, error, run } = useAsyncState(() => $fetch(url, {...}))
//   <button :disabled="pending">{{ pending ? t('common.submitting') : t('common.submit') }}</button>
//
// 关键行为：
//  1. `run()` 在上一次未结束前**直接复用同一个 promise**，所以按钮被连点也只发
//     一次请求（不靠 UI 禁用兜底）；
//  2. pending / error / data 都是 ref，SSR 首帧与客户端水合一致；
//  3. 调用方可以 `catch` 不到异常——handler 抛错时只写 error，不冒泡（页面用
//     `error` 渲染提示即可）。
export function useAsyncState(handler, { initial = null } = {}) {
  const data = ref(initial)
  const error = ref(null)
  const pending = ref(false)
  let inFlight = null

  async function run(...args) {
    if (inFlight) return inFlight
    pending.value = true
    error.value = null
    inFlight = (async () => {
      try {
        const result = await handler(...args)
        data.value = result
        return result
      } catch (err) {
        error.value = err
        return null
      } finally {
        inFlight = null
        pending.value = false
      }
    })()
    return inFlight
  }

  function reset() {
    data.value = initial
    error.value = null
    pending.value = false
    inFlight = null
  }

  return {
    data,
    error,
    pending,
    loading: pending,
    failed: computed(() => Boolean(error.value)),
    run,
    reset,
  }
}
