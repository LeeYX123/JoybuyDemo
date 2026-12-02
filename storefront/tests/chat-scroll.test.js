// fix6（2026-12-01 问题 1）：会话滚动贴底行为。
//
// 覆盖两条面板（客服 SupportChatLauncher / 联系商家 MerchantChatPanel）：
//  1. 打开会话/轮询到新消息 → 滚动到底部（贴底）；
//  2. 用户上翻后轮询到新消息 → 不强拉回底部；
//  3. 消息气泡里的图片异步加载撑高内容（onload）→ 原本贴底时再贴底一次；
//  4. 用户已上翻时图片加载完成 → 不强拉。
//
// DOM 几何（scrollHeight/clientHeight/scrollTop）在 happy-dom 里用
// Object.defineProperty 手工控制，便于断言「有没有真的贴底」。
import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import MerchantChatPanel from '../components/MerchantChatPanel.vue'
import SupportChatLauncher from '../components/SupportChatLauncher.vue'

vi.mock('../composables/useBuyerAuth', async () => {
  const { computed } = await import('vue')
  return {
    useBuyerAuth: () => ({ isAuthenticated: computed(() => true) }),
  }
})

const NuxtLinkStub = {
  name: 'NuxtLink',
  props: ['to'],
  template: '<a :href="to"><slot /></a>',
}

const T0 = '2026-11-23T09:00:00+00:00'

// ---------------------------- 客服面板 ----------------------------

function installSupportFetch({ messages = [] } = {}) {
  const state = { messages: [...messages] }
  let nextId = 100
  globalThis.$fetch = vi.fn(async (url) => {
    const target = String(url)
    if (target.includes('/auth/buyer/session')) return { csrf_token: 'csrf' }
    if (target.includes('/account/chat/unread')) {
      return { support_unread: 0, merchant_unread: 0, support_thread_id: null, merchant_thread_id: null }
    }
    if (target.endsWith('/support-chat/thread')) {
      return { thread: { id: 'thread-1', buyer_unread: 0 } }
    }
    if (target.includes('/support-chat/messages')) {
      const after = /after=([^&]+)/.exec(target)
      const list = after
        ? state.messages.filter(
            (item) => Date.parse(item.created_at) > Date.parse(decodeURIComponent(after[1])),
          )
        : state.messages
      return { messages: list, thread: { id: 'thread-1', buyer_unread: 0 } }
    }
    throw new Error(`unexpected fetch: ${target}`)
  })
  return {
    addMessage(raw) {
      state.messages.push({ ...raw, id: raw.id ?? nextId++ })
    },
  }
}

function trackScrollGeometry(el, { scrollHeight = 1000, clientHeight = 300 } = {}) {
  let top = 0
  Object.defineProperty(el, 'scrollHeight', { configurable: true, get: () => scrollHeight })
  Object.defineProperty(el, 'clientHeight', { configurable: true, get: () => clientHeight })
  // 组件读写的是元素自身的 scrollTop：直接把它重定向到本闭包，才能断言。
  Object.defineProperty(el, 'scrollTop', {
    configurable: true,
    get: () => top,
    set: (value) => {
      top = value
    },
  })
  return {
    get scrollTop() {
      return top
    },
    set scrollTop(value) {
      top = value
    },
    get distanceFromBottom() {
      return scrollHeight - top - clientHeight
    },
  }
}

function imageMessage(id, body) {
  return {
    id,
    sender_kind: 'support',
    body,
    image_urls: ['/media/a.png'],
    created_at: T0,
  }
}

let wrapper = null

beforeEach(() => {
  vi.useRealTimers()
})

afterEach(() => {
  if (wrapper) {
    wrapper.unmount()
    wrapper = null
  }
  delete globalThis.$fetch
  vi.useRealTimers()
})

async function advancePoll() {
  await vi.advanceTimersByTimeAsync(5000)
  await flushPromises()
}

describe('SupportChatLauncher 会话贴底（问题 1）', () => {
  it('opens pinned to the bottom and keeps pinning while the user stays at the bottom', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const api = installSupportFetch({ messages: [imageMessage(1, '第一条')] })
    wrapper = mount(SupportChatLauncher, {
      global: { stubs: { NuxtLink: NuxtLinkStub } },
    })
    await wrapper.get('[data-testid="support-chat-launcher"]').trigger('click')
    await flushPromises()

    const list = wrapper.get('.support-chat__messages').element
    const geometry = trackScrollGeometry(list)
    // 用户停在底部 → 轮询到新消息 → 贴底。
    geometry.scrollTop = 700 // 1000 - 700 - 300 = 0 → 贴底
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()

    api.addMessage({
      sender_kind: 'support',
      body: '贴底时收到的新消息',
      created_at: '2026-11-23T09:05:00+00:00',
    })
    await advancePoll()
    expect(geometry.scrollTop).toBe(1000)
  })

  it('does not force the bottom after the user scrolled up', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const api = installSupportFetch({ messages: [imageMessage(1, '第一条')] })
    wrapper = mount(SupportChatLauncher, {
      global: { stubs: { NuxtLink: NuxtLinkStub } },
    })
    await wrapper.get('[data-testid="support-chat-launcher"]').trigger('click')
    await flushPromises()

    const list = wrapper.get('.support-chat__messages').element
    const geometry = trackScrollGeometry(list)
    // 用户上翻到顶 → 脱离贴底。
    geometry.scrollTop = 0
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()

    api.addMessage({
      sender_kind: 'support',
      body: '上翻时收到的新消息',
      created_at: '2026-11-23T09:06:00+00:00',
    })
    await advancePoll()
    expect(geometry.scrollTop).toBe(0)
  })

  it('re-pins to the bottom when a message image finishes loading while pinned', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installSupportFetch({ messages: [imageMessage(1, '带图的历史消息')] })
    wrapper = mount(SupportChatLauncher, {
      global: { stubs: { NuxtLink: NuxtLinkStub } },
    })
    await wrapper.get('[data-testid="support-chat-launcher"]').trigger('click')
    await flushPromises()

    const list = wrapper.get('.support-chat__messages').element
    const geometry = trackScrollGeometry(list)
    geometry.scrollTop = 700 // 贴底
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()

    const image = wrapper.get('img.support-chat__image')
    await image.trigger('load')
    await flushPromises()
    expect(geometry.scrollTop).toBe(1000)
  })

  it('does not re-pin on image load after the user scrolled up', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installSupportFetch({ messages: [imageMessage(1, '带图的历史消息')] })
    wrapper = mount(SupportChatLauncher, {
      global: { stubs: { NuxtLink: NuxtLinkStub } },
    })
    await wrapper.get('[data-testid="support-chat-launcher"]').trigger('click')
    await flushPromises()

    const list = wrapper.get('.support-chat__messages').element
    const geometry = trackScrollGeometry(list)
    geometry.scrollTop = 0 // 已上翻
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()

    const image = wrapper.get('img.support-chat__image')
    await image.trigger('load')
    await flushPromises()
    expect(geometry.scrollTop).toBe(0)
  })
})

// ---------------------------- 商家面板 ----------------------------

function installMerchantFetch({ messages = [] } = {}) {
  const state = { messages: [...messages] }
  globalThis.$fetch = vi.fn(async (url, options = {}) => {
    const target = String(url)
    if (target.includes('/auth/buyer/session')) return { csrf_token: 'csrf' }
    if (target.includes('/account/chat/unread')) {
      return { support_unread: 0, merchant_unread: 0, support_thread_id: null, merchant_thread_id: null }
    }
    if (target.endsWith('/merchant-chat/threads') && (options.method || 'GET') === 'POST') {
      return { thread: { id: 'mthread-1' } }
    }
    if (target.includes('/merchant-chat/threads/mthread-1/messages')) {
      const after = /after=([^&]+)/.exec(target)
      const list = after
        ? state.messages.filter(
            (item) => Date.parse(item.created_at) > Date.parse(decodeURIComponent(after[1])),
          )
        : state.messages
      return { messages: list }
    }
    throw new Error(`unexpected fetch: ${target}`)
  })
  return {
    addMessage(raw) {
      state.messages.push({ ...raw })
    },
  }
}

function mountPanel() {
  return mount(MerchantChatPanel, {
    props: {
      open: true,
      merchant: { slug: 'shop-a', display_name: 'Shop A', avatar_url: '' },
      product: 'spu-1',
    },
    global: { stubs: { NuxtLink: NuxtLinkStub } },
  })
}

describe('MerchantChatPanel 会话贴底（问题 1）', () => {
  it('scrolls to the bottom right after the conversation loads', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installMerchantFetch({
      messages: [
        { id: 1, sender_kind: 'merchant', body: '商家消息', image_urls: ['/media/a.png'], created_at: T0 },
        { id: 2, sender_kind: 'buyer', body: '买家消息', created_at: '2026-11-23T09:01:00+00:00' },
      ],
    })
    wrapper = mountPanel()
    // 面板打开时列表容器已渲染（loading 态也占位），先接管几何再让 init 完成。
    const list = wrapper.get('.merchant-chat__messages').element
    const geometry = trackScrollGeometry(list)
    await flushPromises()
    // 打开会话 → 强制贴底（scrollHeight 1000）。
    expect(geometry.scrollTop).toBe(1000)
  })

  it('keeps pinning while the user stays at the bottom and stops after scrolling up', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const api = installMerchantFetch({
      messages: [{ id: 1, sender_kind: 'merchant', body: '历史消息', created_at: T0 }],
    })
    wrapper = mountPanel()
    const list = wrapper.get('.merchant-chat__messages').element
    const geometry = trackScrollGeometry(list)
    await flushPromises()
    geometry.scrollTop = 1000 // 保持贴底

    api.addMessage({
      id: 2,
      sender_kind: 'merchant',
      body: '贴底时的新消息',
      image_urls: ['/media/b.png'],
      created_at: '2026-11-23T09:05:00+00:00',
    })
    await advancePoll()
    expect(geometry.scrollTop).toBe(1000)

    // 用户上翻 → 轮询到新消息不再强拉。
    geometry.scrollTop = 0
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()
    api.addMessage({
      id: 3,
      sender_kind: 'merchant',
      body: '上翻时的新消息',
      created_at: '2026-11-23T09:06:00+00:00',
    })
    await advancePoll()
    expect(geometry.scrollTop).toBe(0)
  })

  it('re-pins on message image load while pinned, and stays put when scrolled up', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installMerchantFetch({
      messages: [
        { id: 1, sender_kind: 'merchant', body: '多图消息', image_urls: ['/media/a.png', '/media/b.png'], created_at: T0 },
      ],
    })
    wrapper = mountPanel()
    const list = wrapper.get('.merchant-chat__messages').element
    const geometry = trackScrollGeometry(list)
    await flushPromises()

    geometry.scrollTop = 1000 // 贴底
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()
    const image = wrapper.get('img.merchant-chat__image')
    await image.trigger('load')
    await flushPromises()
    expect(geometry.scrollTop).toBe(1000)

    // 上翻后图片加载完成 → 不强拉。
    geometry.scrollTop = 0
    await list.dispatchEvent(new Event('scroll'))
    await flushPromises()
    const images = wrapper.findAll('img.merchant-chat__image')
    await images[images.length - 1].trigger('load')
    await flushPromises()
    expect(geometry.scrollTop).toBe(0)
  })
})
