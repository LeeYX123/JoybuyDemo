import { defineComponent, h, nextTick, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// 右下角两个聊天入口共用的未读状态（composables/useChatUnread）。
//
// 2026-12-03 两处修正的单元口径：
//  1) 【客服】红标：面板关着时也要有未读来源 —— 轮询带 `?sync=1`（后端先入站拉
//     Crisp 再聚合），这里断言请求 URL；
//  2) 【联系商家】红标按**商家维度**：`merchant_unreads` 给出 per-slug 数字，
//     已读只清当前商家；切到别的商家不受影响，切回来也不会凭空恢复。

const store = vi.hoisted(() => new Map())

vi.mock('#imports', () => ({
  // 与 Nuxt 同签名：key 是全局共享的键（测试里用 Map 复刻同一份 state）。
  useState: (key, initializer) => {
    if (!store.has(key)) {
      store.set(key, ref(typeof initializer === 'function' ? initializer() : initializer))
    }
    return store.get(key)
  },
}))

const { useChatUnread, CHAT_UNREAD_SYNC_URL, formatUnreadBadge } = await import(
  '../composables/useChatUnread'
)

const Harness = defineComponent({
  setup() {
    const unread = useChatUnread()
    return { unread }
  },
  render() {
    return h('div')
  },
})

function payload({
  support = 0,
  merchant = 0,
  byMerchant = {},
  supportThreadId = null,
  merchantThreadId = null,
} = {}) {
  return {
    support_unread: support,
    merchant_unread: merchant,
    merchant_unreads: byMerchant,
    support_thread_id: supportThreadId,
    merchant_thread_id: merchantThreadId,
  }
}

let wrapper
let response
let requests

beforeEach(() => {
  store.clear()
  requests = []
  response = payload()
  globalThis.$fetch = vi.fn(async (url) => {
    requests.push(String(url))
    return response
  })
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  delete globalThis.$fetch
})

async function mountUnread() {
  wrapper = mount(Harness)
  // onMounted → retain + 首屏 refresh（$fetch 打桩，同步 resolve）。
  await Promise.resolve()
  await nextTick()
  return wrapper.vm.unread
}

describe('useChatUnread 数据来源', () => {
  it('polls the unread endpoint with ?sync=1 so closed panels still hear the reply', async () => {
    await mountUnread()
    expect(requests[0]).toBe(CHAT_UNREAD_SYNC_URL)
    expect(CHAT_UNREAD_SYNC_URL).toBe('/api/v1/account/chat/unread?sync=1')
  })

  it('formats badges like the launcher does (0 → empty, >99 → 99+)', () => {
    expect(formatUnreadBadge(0)).toBe('')
    expect(formatUnreadBadge(-1)).toBe('')
    expect(formatUnreadBadge(3)).toBe('3')
    expect(formatUnreadBadge(120)).toBe('99+')
  })
})

describe('useChatUnread 按商家维度', () => {
  it('exposes per-merchant unread and a zero for other merchants', async () => {
    response = payload({
      support: 2,
      merchant: 7,
      byMerchant: { 'shop-a': 5, 'shop-b': 2 },
    })
    const unread = await mountUnread()

    expect(unread.supportBadge.value).toBe('2')
    expect(unread.merchantUnread.value).toBe(7)
    expect(unread.merchantUnreadFor('shop-a')).toBe(5)
    expect(unread.merchantUnreadFor('shop-b')).toBe(2)
    // 切到没未读的商家 → 0（PDP 就不该挂角标）。
    expect(unread.merchantUnreadFor('shop-c')).toBe(0)
    expect(unread.merchantUnreadFor('')).toBe(0)
    expect(unread.merchantUnreadFor(undefined)).toBe(0)
  })

  it('clears only the merchant that was read', async () => {
    response = payload({ merchant: 7, byMerchant: { 'shop-a': 5, 'shop-b': 2 } })
    const unread = await mountUnread()

    unread.markMerchantRead('shop-a')

    expect(unread.merchantUnreadFor('shop-a')).toBe(0)
    expect(unread.merchantUnreadFor('shop-b')).toBe(2)
    expect(unread.merchantUnread.value).toBe(2)
  })

  it('keeps a read merchant at zero when switching back and forth', async () => {
    response = payload({ merchant: 5, byMerchant: { 'shop-a': 5 } })
    const unread = await mountUnread()

    unread.markMerchantRead('shop-a')
    expect(unread.merchantUnreadFor('shop-b')).toBe(0)
    expect(unread.merchantUnreadFor('shop-a')).toBe(0)

    // 下一轮轮询带回服务端真实数字（后端 GET /messages 已清零 → 0）。
    response = payload({ merchant: 0, byMerchant: {} })
    await unread.refresh()
    expect(unread.merchantUnreadFor('shop-a')).toBe(0)
  })

  it('does not invent a merchant count from the global total', async () => {
    // 老后端只给总和、不给明细：单个商家的角标必须是 0（宁可不显示，也不能把
    // 别的商家的未读挂到当前页面）。
    response = payload({ merchant: 9 })
    const unread = await mountUnread()

    expect(unread.merchantUnread.value).toBe(9)
    expect(unread.merchantUnreadFor('shop-a')).toBe(0)
  })

  it('drops junk entries instead of showing a broken badge', async () => {
    response = payload({
      merchant: 3,
      byMerchant: { 'shop-a': '2', 'shop-b': 0, 'shop-c': -4, '': 5, bad: 'x' },
    })
    const unread = await mountUnread()

    expect(unread.merchantUnreadFor('shop-a')).toBe(2)
    expect(unread.merchantUnreadFor('shop-b')).toBe(0)
    expect(unread.merchantUnreadFor('shop-c')).toBe(0)
    expect(unread.merchantUnreadFor('bad')).toBe(0)
    expect(unread.merchantUnread.value).toBe(2)
  })
})

describe('useChatUnread 派生态', () => {
  it('keeps support reads separate from merchant reads', async () => {
    response = payload({ support: 4, merchant: 3, byMerchant: { 'shop-a': 3 } })
    const unread = await mountUnread()

    unread.markSupportRead()
    expect(unread.supportBadge.value).toBe('')
    expect(unread.merchantUnreadFor('shop-a')).toBe(3)

    unread.markMerchantRead('shop-a')
    expect(unread.merchantUnread.value).toBe(0)
  })

  it('keeps the last numbers when the poll fails', async () => {
    response = payload({ support: 2, merchant: 1, byMerchant: { 'shop-a': 1 } })
    const unread = await mountUnread()
    expect(unread.supportUnread.value).toBe(2)

    globalThis.$fetch = vi.fn(async () => {
      throw new Error('network down')
    })
    await unread.refresh()

    expect(unread.supportUnread.value).toBe(2)
    expect(unread.merchantUnreadFor('shop-a')).toBe(1)
  })
})
