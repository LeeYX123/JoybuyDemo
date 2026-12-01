import { computed } from 'vue'
import { refreshNuxtData, useFetch, useRequestHeaders, useRuntimeConfig } from '#imports'

// 结算勾选集（2026-12-01 缺陷修复）：购物车页把勾选的 cart item public_id 通过
// `/checkout?items=...` 传进来，结算两步（quote / 下单）都以 `cart_item_ids`
// 回传给后端——后端据此只对这批行出价、拆单、下单；未勾选行既不进付款页也不
// 进订单，下单后仍留在购物车。字段缺省（空数组）时不发，保持后端「按全量购物车
// 结算」的旧行为（兼容直链进 /checkout 与立即购买）。后端契约见
// backend/cart/services.py::parse_cart_item_ids + checkout_views/order_views。
export function checkoutItemIdList(itemPublicIds) {
  const list = Array.isArray(itemPublicIds) ? itemPublicIds : []
  const ids = []
  for (const raw of list) {
    const id = String(raw ?? '').trim()
    if (id && !ids.includes(id)) ids.push(id)
  }
  return ids
}

function withCartItemIds(body, itemPublicIds) {
  const ids = checkoutItemIdList(itemPublicIds)
  if (ids.length) body.cart_item_ids = ids
  return body
}

// 防御：报价快照里出现了勾选集之外的行（后端还没支持 cart_item_ids 时会这样）
// → 返回这些行的 public_id，调用方据此拦住页面，绝不把未勾选商品摆上付款页。
export function unselectedQuoteItems(items, itemPublicIds) {
  const ids = checkoutItemIdList(itemPublicIds)
  if (!ids.length || !Array.isArray(items)) return []
  const allowed = new Set(ids)
  return items
    .filter((item) => {
      const publicId = String(item?.public_id || '').trim()
      return publicId && !allowed.has(publicId)
    })
    .map((item) => String(item.public_id).trim())
}

// 结算勾选提示（2026-12-01）：quote 的 `excluded_count` = 未勾选、仍留在购物车里
// 的条数。付款页据此提示「另有 N 件未结算」，避免用户以为购物车被清空。
export function excludedItemsNote(count, locale) {
  const value = Number(count)
  if (!Number.isInteger(value) || value < 1) return ''
  if (locale === 'zh') return `另有 ${value} 件商品未在本次结算，仍保留在购物车。`
  return `${value} more item${value > 1 ? 's' : ''} in your cart ${
    value > 1 ? 'are' : 'is'
  } not included in this checkout.`
}

// Buyer checkout helpers: address CRUD, quote, order placement. All
// mutations happen in the browser with a CSRF token from the session.
export async function useCheckout() {
  const config = useRuntimeConfig()

  function api(path) {
    return import.meta.server ? `${config.apiBaseInternal}${path}` : `/api/v1${path}`
  }

  const { data: addresses, refresh } = await useFetch(() => api('/addresses'), {
    key: 'addresses',
    headers: { cookie: useRequestHeaders(['cookie']).cookie || '' },
  })

  const addressList = computed(() =>
    Array.isArray(addresses.value?.addresses) ? addresses.value.addresses : [],
  )

  async function createAddress(payload) {
    const session = await $fetch(api('/auth/buyer/session'), { credentials: 'include' })
    return $fetch(api('/addresses'), {
      method: 'POST',
      body: payload,
      headers: { 'X-CSRFToken': session?.csrf_token || '' },
      credentials: 'include',
      ignoreResponseError: true,
    }).finally(() => refresh())
  }

  async function getQuote(addressPublicId, directPurchase, itemPublicIds) {
    const session = await $fetch(api('/auth/buyer/session'), { credentials: 'include' })
    // 立即购买（2026-11-28）：带 offer_public_id/quantity 走后端直购上下文，
    // 不读购物车；不带时保持原购物车快照路径。直购**绝不**带 cart_item_ids
    // （后端直购优先，但会先校验 id：从购物车带来的 stale id 会让直购 400）。
    const body = directPurchase?.offerPublicId
      ? { address_public_id: addressPublicId }
      : withCartItemIds({ address_public_id: addressPublicId }, itemPublicIds)
    if (directPurchase?.offerPublicId) {
      body.offer_public_id = directPurchase.offerPublicId
      body.quantity = directPurchase.quantity || 1
    }
    return $fetch(api('/checkout/quote'), {
      method: 'POST',
      body,
      headers: { 'X-CSRFToken': session?.csrf_token || '' },
      credentials: 'include',
      ignoreResponseError: true,
    })
  }

  async function placeOrder(addressPublicId, paymentMethod = '', directPurchase, itemPublicIds) {
    const session = await $fetch(api('/auth/buyer/session'), { credentials: 'include' })
    const body = directPurchase?.offerPublicId
      ? { address: { public_id: addressPublicId }, payment_method: paymentMethod }
      : withCartItemIds(
          { address: { public_id: addressPublicId }, payment_method: paymentMethod },
          itemPublicIds,
        )
    if (directPurchase?.offerPublicId) {
      body.offer_public_id = directPurchase.offerPublicId
      body.quantity = directPurchase.quantity || 1
    }
    const response = await $fetch(api('/orders'), {
      method: 'POST',
      body,
      headers: { 'X-CSRFToken': session?.csrf_token || '' },
      credentials: 'include',
      ignoreResponseError: true,
    })
    // 2026-12-01 缺陷修复（4 件勾 3 件付款后角标仍显示 4）：下单成功后**立刻**
    // 刷新共享的 `cart` 数据（layouts/default.vue / footer-page.vue 的
    // `useCart()` 与这里同一个 key='cart'），右上角角标随即变成「剩余未结算件数」，
    // 不必等用户点购物车图标。
    //  · 下单失败（response.error）不动角标——购物车根本没被改；
    //  · 直购（offer 上下文）不读写购物车，刷新拿到的仍是原值，不会被清零。
    if (!response?.error) await refreshNuxtData('cart')
    return response
  }

  return { addressList, createAddress, getQuote, placeOrder }
}
