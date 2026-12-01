import { afterEach, describe, expect, it } from 'vitest'

import {
  buildCheckoutTarget,
  encodeCheckoutItemIds,
  parseCheckoutItemIds,
  selectedCartItemIds,
} from '../composables/useCart'
import {
  checkoutItemIdList,
  excludedItemsNote,
  unselectedQuoteItems,
  useCheckout,
} from '../composables/useCheckout'
import { stubCalls } from './nuxt-imports-stub'

// 2026-12-01 缺陷修复：购物车未勾选的商品被带进付款页。
// 目录约定：购物车把勾选行的 cart item public_id 写进 `/checkout?items=...`，
// 结算页解析后以 `cart_item_ids` 回传后端；未勾选行既不展示也不下单。
// 这里覆盖这几个纯函数（页面不再被「全量购物车」劫持）。

const merchantItem = { public_id: 'cart-1', is_valid: true, quantity: 1 }
const joybuyItem = { public_id: 'cart-2', is_valid: true, quantity: 2 }
const brokenItem = { public_id: 'cart-3', is_valid: false, quantity: 1 }

describe('cart → checkout selection transport', () => {
  it('encodes only the ticked rows, keeping cart order, trimming and de-duping', () => {
    const ids = selectedCartItemIds([merchantItem, joybuyItem, brokenItem], new Set(['cart-2']))
    expect(ids).toEqual(['cart-2'])
    expect(encodeCheckoutItemIds(ids)).toBe('cart-2')

    expect(encodeCheckoutItemIds(['a', ' b ', 'a', '', null])).toBe('a,b')
  })

  it('never carries an invalid row even when it is ticked', () => {
    const ids = selectedCartItemIds([merchantItem, brokenItem], new Set(['cart-1', 'cart-3']))
    expect(ids).toEqual(['cart-1'])
  })

  it('parses the query value back (string, repeated params, blanks)', () => {
    expect(parseCheckoutItemIds('cart-1,cart-2')).toEqual(['cart-1', 'cart-2'])
    expect(parseCheckoutItemIds(['cart-1', 'cart-2,cart-1'])).toEqual(['cart-1', 'cart-2'])
    expect(parseCheckoutItemIds('')).toEqual([])
    expect(parseCheckoutItemIds(undefined)).toEqual([])
    expect(parseCheckoutItemIds(' , ')).toEqual([])
  })

  it('builds the checkout target only when something is ticked', () => {
    expect(buildCheckoutTarget(['cart-1', 'cart-2'])).toEqual({
      path: '/checkout',
      query: { items: 'cart-1,cart-2' },
    })
    // 一件都没勾 → null，页面据此提示「请选择要结算的商品」并且不跳转
    expect(buildCheckoutTarget([])).toBeNull()
    expect(buildCheckoutTarget(['', null])).toBeNull()
  })

  it('round-trips cart selection through the URL (refresh keeps the same subset)', () => {
    const ticked = selectedCartItemIds([merchantItem, joybuyItem], new Set(['cart-1']))
    const target = buildCheckoutTarget(ticked)
    expect(parseCheckoutItemIds(target.query.items)).toEqual(['cart-1'])
  })
})

describe('checkout → backend cart_item_ids', () => {
  it('normalises the id list sent in quote/order payloads', () => {
    expect(checkoutItemIdList(['cart-1', ' cart-1 ', 'cart-2'])).toEqual(['cart-1', 'cart-2'])
    expect(checkoutItemIdList([])).toEqual([])
    expect(checkoutItemIdList(undefined)).toEqual([])
  })

  it('flags quote rows outside the selection (fail closed, never show unselected rows)', () => {
    const quoteItems = [
      { public_id: 'cart-1', title: 'Merchant mug' },
      { public_id: 'cart-2', title: 'Joybuy robot vacuum' },
    ]
    expect(unselectedQuoteItems(quoteItems, ['cart-1'])).toEqual(['cart-2'])
    expect(unselectedQuoteItems(quoteItems, ['cart-1', 'cart-2'])).toEqual([])
    // 没有勾选上下文（直链 / 立即购买）时不做额外约束，保持原有路径
    expect(unselectedQuoteItems(quoteItems, [])).toEqual([])
    // 直购快照的 public_id 为空，不应误判
    expect(unselectedQuoteItems([{ public_id: '' }], ['cart-1'])).toEqual([])
  })

  it('renders the excluded_count hint (未勾选仍在购物车的条数)', () => {
    expect(excludedItemsNote(2, 'en')).toBe(
      '2 more items in your cart are not included in this checkout.',
    )
    expect(excludedItemsNote(1, 'en')).toBe(
      '1 more item in your cart is not included in this checkout.',
    )
    expect(excludedItemsNote(3, 'zh')).toBe('另有 3 件商品未在本次结算，仍保留在购物车。')
    // 整车结算（excluded_count = 0）或字段缺失时不渲染提示
    expect(excludedItemsNote(0, 'en')).toBe('')
    expect(excludedItemsNote(undefined, 'en')).toBe('')
    expect(excludedItemsNote('0', 'zh')).toBe('')
  })
})

describe('quote / order payloads', () => {
  const realFetch = globalThis.$fetch
  afterEach(() => {
    globalThis.$fetch = realFetch
  })

  function captureFetch() {
    const calls = []
    globalThis.$fetch = async (url, options = {}) => {
      calls.push({ url, body: options.body })
      return { csrf_token: 'csrf-test' }
    }
    return calls
  }

  it('sends cart_item_ids only for the cart path — never for direct purchase', async () => {
    const calls = captureFetch()
    const { getQuote, placeOrder } = await useCheckout()

    await getQuote('addr-1', null, ['cart-1', 'cart-2'])
    await getQuote('addr-1', { offerPublicId: 'offer-1', quantity: 2 }, ['cart-1'])
    await placeOrder('addr-1', 'CARD', null, ['cart-1'])
    await placeOrder('addr-1', 'CARD', { offerPublicId: 'offer-1', quantity: 2 }, ['cart-1'])

    const sent = calls.filter((call) => call.body && !call.body.csrf_token)
    const quoteCalls = sent.filter((call) => String(call.url).endsWith('/checkout/quote'))
    const orderCalls = sent.filter((call) => String(call.url).endsWith('/orders'))

    expect(quoteCalls).toHaveLength(2)
    expect(quoteCalls[0].body).toEqual({
      address_public_id: 'addr-1',
      cart_item_ids: ['cart-1', 'cart-2'],
    })
    // 立即购买：只带 offer 上下文，绝不带 cart_item_ids（否则旧 id 会让直购 400）
    expect(quoteCalls[1].body).toEqual({
      address_public_id: 'addr-1',
      offer_public_id: 'offer-1',
      quantity: 2,
    })

    expect(orderCalls).toHaveLength(2)
    expect(orderCalls[0].body).toEqual({
      address: { public_id: 'addr-1' },
      payment_method: 'CARD',
      cart_item_ids: ['cart-1'],
    })
    expect(orderCalls[1].body).toEqual({
      address: { public_id: 'addr-1' },
      payment_method: 'CARD',
      offer_public_id: 'offer-1',
      quantity: 2,
    })
  })

  it('omits cart_item_ids entirely when nothing is selected (legacy whole-cart path)', async () => {
    const calls = captureFetch()
    const { getQuote } = await useCheckout()
    await getQuote('addr-1', null, [])
    const quoteCall = calls.find((call) => String(call.url).endsWith('/checkout/quote'))
    expect(quoteCall.body).toEqual({ address_public_id: 'addr-1' })
  })
})

// 2026-12-01 缺陷修复（问题 2）：4 件勾 3 件付款后右上角购物车角标仍显示 4。
// 下单成功后必须**立刻**刷新共享的 cart 数据（key='cart'，Header 角标读的就是它），
// 不等用户点购物车图标；下单失败不动角标；直购不读写购物车（刷新结果仍是原值）。
describe('下单后的购物车角标刷新', () => {
  const realFetch = globalThis.$fetch
  afterEach(() => {
    globalThis.$fetch = realFetch
    stubCalls.length = 0
  })

  function installFetch(response) {
    const calls = []
    globalThis.$fetch = async (url, options = {}) => {
      calls.push({ url, options })
      if (String(url).endsWith('/auth/buyer/session')) return { csrf_token: 'csrf-test' }
      return response
    }
    return calls
  }

  function cartRefreshes() {
    return stubCalls.filter((call) => call.name === 'refreshNuxtData').map((call) => call.args[0])
  }

  it('refreshes the shared cart data immediately after a successful order', async () => {
    stubCalls.length = 0
    installFetch({ public_id: 'order-1', state: 'PAID' })
    const { placeOrder } = await useCheckout()

    await placeOrder('addr-1', 'BALANCE', null, ['cart-1', 'cart-2'])

    expect(cartRefreshes()).toEqual(['cart'])
  })

  it('never touches the badge when the order fails', async () => {
    stubCalls.length = 0
    installFetch({ error: { code: 'CART_ITEM_INVALID', message: '购物车条目已变化' } })
    const { placeOrder } = await useCheckout()

    const response = await placeOrder('addr-1', 'BALANCE', null, ['cart-1'])

    expect(response.error.code).toBe('CART_ITEM_INVALID')
    expect(cartRefreshes()).toEqual([])
  })

  it('keeps refreshing on the direct-purchase path too (cart is untouched, never zeroed)', async () => {
    stubCalls.length = 0
    const calls = installFetch({ public_id: 'order-2', state: 'PAID' })
    const { placeOrder } = await useCheckout()

    await placeOrder('addr-1', 'BALANCE', { offerPublicId: 'offer-1', quantity: 1 }, ['cart-1'])

    // 直购不带 cart_item_ids（后端不动购物车）→ 刷新拿到的仍是原值，不会被清零。
    const orderCall = calls.find((call) => String(call.url).endsWith('/orders'))
    expect(orderCall.options.body.cart_item_ids).toBeUndefined()
    expect(cartRefreshes()).toEqual(['cart'])
  })
})
