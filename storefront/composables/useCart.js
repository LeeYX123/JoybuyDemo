import { computed } from 'vue'
import { refreshNuxtData, useFetch, useRequestHeaders, useRuntimeConfig } from '#imports'

import { formatDisplayPrice } from '../utils/display'

// Cart writes shared by the composable and lightweight callers (product
// cards): Django CSRF applies to cart writes, so refresh the browser-side
// token through the same-origin session endpoint first. The browser only —
// mutations never run during SSR.
async function writeCart(method, path, body) {
  const session = await $fetch('/api/v1/auth/buyer/session', { credentials: 'include' })
  const response = await $fetch(`/api/v1/cart${path}`, {
    method,
    body,
    headers: { 'X-CSRFToken': session?.csrf_token || '' },
    credentials: 'include',
    ignoreResponseError: true,
  })
  return response
}

function addItemBody(target, quantity) {
  // 加购入参二选一（2026-11-28）：详情页传 offer_public_id（字符串，原签名
  // 不变）；列表卡片【+】拿不到 offer，传 `{ spu_public_id }`，后端按当前
  // 市场解析成最低价 ACTIVE Offer 后走同一条加购逻辑。
  return target && typeof target === 'object'
    ? { quantity, ...target }
    : { offer_public_id: target, quantity }
}

// ---- 结算勾选集（2026-12-01 缺陷修复：未勾选商品不再进付款页）----
// 购物车的勾选一直是**页面本地状态**（后端 cart 行没有 selected 字段），而结算
// 页过去直接让后端按 GET /cart 全量出报价/下单 → 未勾选行跟着进付款页。
// 现在改由购物车把勾选行显式写进 /checkout 的 query，结算页原样回传给后端：
//   /checkout?items=<cart item public_id>,<...>
// 两个纯函数（encode/parse）刻意放在 composable 里，方便单测直接覆盖。
export const CHECKOUT_ITEMS_QUERY_KEY = 'items'

// 勾选 id 列表 → query 值（去空、去重、保序）
export function encodeCheckoutItemIds(ids) {
  const list = Array.isArray(ids) ? ids : []
  const seen = new Set()
  for (const raw of list) {
    const id = String(raw ?? '').trim()
    if (id) seen.add(id)
  }
  return [...seen].join(',')
}

// query 值 → 勾选 id 数组（兼容 `?items=a,b`、`?items=a&items=b`、空值）
export function parseCheckoutItemIds(value) {
  const parts = Array.isArray(value) ? value : [value]
  const ids = []
  for (const part of parts) {
    for (const chunk of String(part ?? '').split(',')) {
      const id = chunk.trim()
      if (id && !ids.includes(id)) ids.push(id)
    }
  }
  return ids
}

// 勾选行 → 结算要带的行 id（只取「有效 + 被勾选」的行，顺序随购物车）
export function selectedCartItemIds(items, selectedIds) {
  const picked =
    selectedIds instanceof Set
      ? selectedIds
      : new Set(selectedIds instanceof Array ? selectedIds : [])
  return (Array.isArray(items) ? items : [])
    .filter((item) => item && item.is_valid && picked.has(item.public_id))
    .map((item) => String(item.public_id))
}

// 结算跳转目标：有勾选项才给路由（一件都没勾 → null，调用方提示且不跳转）
export function buildCheckoutTarget(itemIds) {
  const value = encodeCheckoutItemIds(itemIds)
  if (!value) return null
  return { path: '/checkout', query: { [CHECKOUT_ITEMS_QUERY_KEY]: value } }
}

// 只写不读的购物车动作（2026-11-28 卡片【+】用）：**不调用 useFetch**。
// 列表页每张卡都调 useCart() 会各自发起一次 key='cart' 的读请求，SSR 时
// 没有购物车 cookie 的每个子请求都会新建一个匿名购物车（实测列表页
// 一次渲染 +5 条 cart 行）；这里只写，写完统一刷新共享的 'cart' 数据，
// 头部角标照常更新。
export function useCartActions() {
  async function addItem(target, quantity = 1) {
    const response = await writeCart('POST', '/items', addItemBody(target, quantity))
    await refreshNuxtData('cart')
    return response
  }

  return { addItem }
}

// Cart state: reads render on the server with the buyer/cart cookies
// forwarded; mutations always run in the browser (anonymous token cookie is
// set by the backend response).
export async function useCart() {
  const config = useRuntimeConfig()

  function cartUrl(path = '') {
    return import.meta.server ? `${config.apiBaseInternal}/cart${path}` : `/api/v1/cart${path}`
  }

  const { data, refresh, error } = await useFetch(() => cartUrl(''), {
    key: 'cart',
    headers: { cookie: useRequestHeaders(['cookie']).cookie || '' },
  })

  const items = computed(() => (Array.isArray(data.value?.items) ? data.value.items : []))
  const subtotal = computed(() => data.value?.subtotal ?? null)
  const currency = computed(() => data.value?.currency || 'GBP')
  const needsAttention = computed(() => Boolean(data.value?.needs_attention))

  function formatMoney(value) {
    return formatDisplayPrice(value)
  }

  async function mutate(method, path, body) {
    const response = await writeCart(method, path, body)
    await refresh()
    return response
  }

  async function addItem(target, quantity = 1) {
    return mutate('POST', '/items', addItemBody(target, quantity))
  }

  async function updateItem(itemPublicId, quantity) {
    return mutate('PATCH', `/items/${itemPublicId}`, { quantity })
  }

  async function removeItem(itemPublicId) {
    return mutate('DELETE', `/items/${itemPublicId}`)
  }

  return {
    items,
    subtotal,
    currency,
    needsAttention,
    error,
    formatMoney,
    refresh,
    addItem,
    updateItem,
    removeItem,
  }
}
