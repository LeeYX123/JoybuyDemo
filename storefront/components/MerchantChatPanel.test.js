import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import MerchantChatPanel from './MerchantChatPanel.vue'

// 需求 19.3-5/19.3-6：面板契约——打开即 get-or-create 会话并拉消息、
// 自己右对齐/商家左对齐、乐观发送后被服务端消息替换、403 白名单提示、
// 空白与超长消息不发送、5s 轮询增量。

const MERCHANT = { slug: 'demo-shop', display_name: 'Demo Shop', avatar_url: '' }
const BASE = '/api/v1/account/merchant-chat'
const MESSAGES_URL = `${BASE}/threads/thread-1/messages`
const UNREAD_URL = '/api/v1/account/chat/unread'

// 2026-12-01：入口未读红标的轻量聚合接口响应。
// 2026-12-03：新增 per-merchant 明细（`merchant_unreads`）——红标按商家维度判断，
// 不给明细就等于"这个商家没有未读"。
function unreadPayload({ support = 0, merchant = 0, byMerchant } = {}) {
  const map = byMerchant || (merchant ? { [MERCHANT.slug]: merchant } : {})
  return {
    support_unread: support,
    merchant_unread: merchant,
    merchant_unreads: map,
    support_thread_id: support ? 'thread-1' : null,
    merchant_thread_id: merchant ? 'thread-1' : null,
  }
}

function message(id, senderKind, body, createdAt) {
  return { id, sender_kind: senderKind, body, created_at: createdAt, read_at: null }
}

let wrapper
let fetchMock
let requests

function createFetchMock(overrides = {}) {
  return vi.fn(async (url, options = {}) => {
    const method = options.method || 'GET'
    requests.push({ url, method, options })
    const key = `${method} ${url}`
    const custom = overrides[key]
    if (custom) return custom(options)
    // 2026-12-03：未读接口改为 `?sync=1`（面板关闭时也要发现新回复），
    // 因此 overrides 里按不带参数的 key 声明，这里做前缀兜底。
    const unreadOverride = url.startsWith(UNREAD_URL) ? overrides[`GET ${UNREAD_URL}`] : null
    if (unreadOverride) return unreadOverride(options)
    if (url === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf-token' }
    if (key === `POST ${BASE}/threads`) return { thread: { id: 'thread-1' } }
    if (key === `GET ${MESSAGES_URL}`) {
      return {
        thread: { id: 'thread-1' },
        messages: [message(1, 'merchant', 'Hello from the shop', '2026-11-22T10:00:00+00:00')],
      }
    }
    if (url.startsWith(UNREAD_URL)) return unreadPayload()
    if (key === `POST ${MESSAGES_URL}`) {
      const body = JSON.parse(options.body).body
      return {
        message: message(2, 'buyer', body, '2026-11-22T10:01:00+00:00'),
        thread: { id: 'thread-1' },
      }
    }
    throw new Error(`unexpected request: ${key}`)
  })
}

beforeEach(() => {
  // C2-11 的「手动清除」标记存在 localStorage，用例之间要清干净（否则后续用例
  // 读到上一个用例的清除时刻，历史消息会被软隐藏）。
  if (typeof window !== 'undefined') window.localStorage.clear()
  requests = []
  fetchMock = createFetchMock()
  globalThis.$fetch = fetchMock
  // 捕获轮询回调，测试里手动触发，避免等真实 5s。
  vi.spyOn(globalThis, 'setInterval').mockImplementation((callback) => {
    globalThis.__pollCallback = callback
    return 1
  })
  vi.spyOn(globalThis, 'clearInterval').mockImplementation(() => {})
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  vi.restoreAllMocks()
  delete globalThis.$fetch
  delete globalThis.__pollCallback
})

async function mountPanel(props = {}) {
  wrapper = mount(MerchantChatPanel, {
    props: { open: true, merchant: MERCHANT, ...props },
    global: {
      stubs: {
        NuxtLink: { template: '<a><slot /></a>' },
      },
    },
  })
  await flushPromises()
  await flushPromises()
  return wrapper
}

describe('MerchantChatPanel', () => {
  it('creates the thread on open and renders seller messages on the left', async () => {
    await mountPanel()

    const createCall = requests.find(
      (call) => call.method === 'POST' && call.url === `${BASE}/threads`,
    )
    expect(createCall).toBeTruthy()
    // 会话创建带当前商品上下文（需求 3），断言只看商家 slug。
    expect(createCall.options.body).toMatchObject({ merchant: 'demo-shop' })

    const bubbles = wrapper.findAll('.merchant-chat__bubble')
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].text()).toContain('Hello from the shop')
    expect(bubbles[0].classes()).not.toContain('merchant-chat__bubble--mine')
  })

  it('appends the message optimistically and replaces it with the server one', async () => {
    await mountPanel()

    const input = wrapper.find('.merchant-chat__input')
    await input.setValue('Do you ship to London?')
    await wrapper.find('.merchant-chat__send').trigger('click')
    await flushPromises()

    const sendCall = requests.find((call) => call.method === 'POST' && call.url === MESSAGES_URL)
    expect(sendCall).toBeTruthy()
    // 迭代05 C2-06：图片数组随消息一起发送（无图时为空数组）。
    expect(sendCall.options.body).toMatchObject({ body: 'Do you ship to London?', image_urls: [] })
    expect(sendCall.options.headers['X-CSRFToken']).toBe('csrf-token')

    const bubbles = wrapper.findAll('.merchant-chat__bubble')
    expect(bubbles).toHaveLength(2)
    const mine = bubbles[1]
    expect(mine.text()).toContain('Do you ship to London?')
    expect(mine.classes()).toContain('merchant-chat__bubble--mine')
    expect(input.element.value).toBe('')
  })

  // 迭代05 C2-06：买家会话也要能发图（此前只有客服会话有入口）。
  it('offers the image entry with the shared 10MB/JPG-PNG-WebP contract', async () => {
    await mountPanel()

    const button = wrapper.find('[data-testid="merchant-chat-image-open"]')
    expect(button.exists()).toBe(true)
    const input = wrapper.find('[data-testid="merchant-chat-image-input"]')
    expect(input.exists()).toBe(true)
    expect(input.attributes('accept')).toBe('image/jpeg,image/png,image/webp')
    expect(input.attributes('multiple')).toBeDefined()
  })

  // 迭代05 C2-11：商家会话只能手动【清除】，二次确认说清「仅清你这边」。
  it('clears only the buyer-side view after a confirmed 【清除】', async () => {
    await mountPanel()
    expect(wrapper.findAll('.merchant-chat__bubble')).toHaveLength(1)

    await wrapper.find('[data-testid="merchant-chat-more"]').trigger('click')
    await wrapper.find('[data-testid="merchant-chat-clear"]').trigger('click')
    const dialog = wrapper.find('[data-testid="merchant-chat-clear-dialog"]')
    expect(dialog.exists()).toBe(true)
    expect(dialog.text()).toContain('This only clears the records you see on your side')

    // 取消不清。
    await wrapper.find('[data-testid="merchant-chat-clear-cancel"]').trigger('click')
    expect(wrapper.findAll('.merchant-chat__bubble')).toHaveLength(1)

    await wrapper.find('[data-testid="merchant-chat-more"]').trigger('click')
    await wrapper.find('[data-testid="merchant-chat-clear"]').trigger('click')
    await wrapper.find('[data-testid="merchant-chat-clear-confirm"]').trigger('click')
    await flushPromises()

    expect(wrapper.findAll('.merchant-chat__bubble')).toHaveLength(0)
    expect(wrapper.text()).toContain('Conversation cleared.')
    // 不删数据：没有发出任何删除请求。
    expect(requests.some((call) => call.method === 'DELETE')).toBe(false)
  })

  it('shows the whitelist notice, hides the composer and emits blocked on 403', async () => {
    fetchMock = createFetchMock({
      [`POST ${BASE}/threads`]: () => ({ error: { code: 'NOT_WHITELISTED', message: 'no' } }),
    })
    globalThis.$fetch = fetchMock
    await mountPanel()

    const notice = wrapper.find('.merchant-chat__notice')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('cannot contact sellers')
    expect(wrapper.find('.merchant-chat__compose').exists()).toBe(false)
    expect(wrapper.emitted('blocked')).toBeTruthy()
    expect(requests.some((call) => call.url.startsWith(MESSAGES_URL))).toBe(false)
  })

  it('never sends blank or over-long messages', async () => {
    await mountPanel()

    await wrapper.find('.merchant-chat__send').trigger('click')
    await flushPromises()
    expect(requests.some((call) => call.method === 'POST' && call.url === MESSAGES_URL)).toBe(false)

    // happy-dom 的 setValue 会遵守 maxlength，直接写 value + input 事件模拟粘贴超长内容。
    const textarea = wrapper.find('.merchant-chat__input')
    expect(textarea.attributes('maxlength')).toBe('2000')
    textarea.element.value = 'x'.repeat(2001)
    await textarea.trigger('input')
    await wrapper.find('.merchant-chat__send').trigger('click')
    await flushPromises()
    expect(requests.some((call) => call.method === 'POST' && call.url === MESSAGES_URL)).toBe(false)
    expect(wrapper.find('.merchant-chat__send').attributes('disabled')).toBeDefined()
  })

  it('renders a platform support reply with its own label and style', async () => {
    // 批次 AA：Crisp 人工回复回传为 sender_kind=support，不能当成商家本人。
    fetchMock = createFetchMock({
      [`GET ${MESSAGES_URL}`]: () => ({
        thread: { id: 'thread-1' },
        messages: [
          message(1, 'merchant', 'Hello from the shop', '2026-11-22T10:00:00+00:00'),
          message(2, 'support', 'Support here, we are on it', '2026-11-22T10:02:00+00:00'),
        ],
      }),
    })
    globalThis.$fetch = fetchMock
    await mountPanel()

    const bubbles = wrapper.findAll('.merchant-chat__bubble')
    expect(bubbles).toHaveLength(2)
    const support = bubbles[1]
    expect(support.text()).toContain('Support here')
    expect(support.classes()).toContain('merchant-chat__bubble--support')
    expect(support.classes()).not.toContain('merchant-chat__bubble--mine')
    expect(support.find('.merchant-chat__tag').text()).toBe('Support')
    expect(bubbles[0].find('.merchant-chat__tag').exists()).toBe(false)
  })

  it('polls with the last server timestamp and appends the seller reply', async () => {
    await mountPanel()

    const poll = globalThis.__pollCallback
    expect(typeof poll).toBe('function')

    fetchMock.mockImplementation(async (url, options = {}) => {
      const method = options.method || 'GET'
      requests.push({ url, method, options })
      if (url === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf-token' }
      if (method === 'GET' && url.startsWith(MESSAGES_URL)) {
        // 文档07 S-32/S-33：轮询每周期发两次——增量（?after=）只回新消息，
        // 不带 after 的全量快照是服务端真实状态（含历史消息）。对账不会误删。
        const snapshot = [
          message(1, 'merchant', 'Hello from the shop', '2026-11-22T10:00:00+00:00'),
          message(9, 'merchant', 'Yes, next-day delivery.', '2026-11-22T10:05:00+00:00'),
        ]
        return {
          thread: { id: 'thread-1' },
          messages: url.includes('after=') ? [snapshot[1]] : snapshot,
        }
      }
      throw new Error(`unexpected request: ${method} ${url}`)
    })

    await poll()
    await flushPromises()

    const pollCall = requests.find(
      (call) => call.method === 'GET' && call.url.startsWith(`${MESSAGES_URL}?after=`),
    )
    expect(pollCall).toBeTruthy()
    expect(decodeURIComponent(pollCall.url)).toContain('2026-11-22T10:00:00+00:00')

    const bubbles = wrapper.findAll('.merchant-chat__bubble')
    expect(bubbles).toHaveLength(2)
    expect(bubbles[1].text()).toContain('Yes, next-day delivery.')
    expect(bubbles[1].classes()).not.toContain('merchant-chat__bubble--mine')
  })

  // 竞态回归（验收 FAIL）：真实 Crisp 让首发 POST ~3.7s，5s 轮询会先拿到
  // 同一条服务端消息。轮询先认领乐观气泡、POST 随后返回同一 id，最终也只能有 1 条。
  for (const round of [1, 2, 3]) {
    it(`keeps one bubble when polling confirms the message before a slow POST returns (round ${round})`, async () => {
      fetchMock = createFetchMock({
        [`GET ${MESSAGES_URL}`]: () => ({ thread: { id: 'thread-1' }, messages: [] }),
      })
      globalThis.$fetch = fetchMock
      await mountPanel()

      const body = `Slow first send ${round}`
      const serverRow = message(42, 'buyer', body, '2026-11-22T10:02:00+00:00')
      let resolvePost = null

      // 慢 POST：手动 resolve，模拟首发被 Crisp 拖到 3.7s。
      fetchMock.mockImplementation((url, options = {}) => {
        const method = options.method || 'GET'
        requests.push({ url, method, options })
        if (url === '/api/v1/auth/buyer/session') {
          return Promise.resolve({ csrf_token: 'csrf-token' })
        }
        if (method === 'GET' && url.startsWith(`${MESSAGES_URL}?after=`)) {
          return Promise.resolve({ thread: { id: 'thread-1' }, messages: [serverRow] })
        }
        if (method === 'POST' && url === MESSAGES_URL) {
          return new Promise((resolve) => {
            resolvePost = () => resolve({ message: serverRow, thread: { id: 'thread-1' } })
          })
        }
        throw new Error(`unexpected request: ${method} ${url}`)
      })

      await wrapper.find('.merchant-chat__input').setValue(body)
      await wrapper.find('.merchant-chat__send').trigger('click')
      await flushPromises()

      // POST 未返回：只有一条 pending 乐观气泡。
      let bubbles = wrapper.findAll('.merchant-chat__bubble')
      expect(bubbles).toHaveLength(1)
      expect(bubbles[0].classes()).toContain('merchant-chat__bubble--pending')

      // 轮询先到：游标必须带乐观消息时间（不是空的全量拉取），并认领该气泡。
      await globalThis.__pollCallback()
      await flushPromises()
      const pollCall = requests.find(
        (call) => call.method === 'GET' && call.url.startsWith(`${MESSAGES_URL}?after=`),
      )
      expect(pollCall).toBeTruthy()

      bubbles = wrapper.findAll('.merchant-chat__bubble')
      expect(bubbles).toHaveLength(1)
      expect(bubbles[0].text()).toContain(body)

      // POST 随后返回同一 id：原地替换，不能再 append 第二条。
      resolvePost()
      await flushPromises()

      bubbles = wrapper.findAll('.merchant-chat__bubble')
      expect(bubbles).toHaveLength(1)
      expect(bubbles[0].text()).toContain(body)
      expect(bubbles[0].classes()).toContain('merchant-chat__bubble--mine')
      expect(bubbles[0].classes()).not.toContain('merchant-chat__bubble--pending')
      expect(wrapper.text().split(body)).toHaveLength(2)
    })
  }

  // ---- 2026-12-01 修复：商家回复后【联系商家】入口没有未读红标 ----
  // 入口按钮由 PDP 页面渲染（不在本次改动范围），面板只把未读数写到它的
  // `data-unread` 上，样式（红底白字胶囊）在同文件的非 scoped style 块里。
  it('mirrors merchant unread onto the PDP contact entry badge', async () => {
    const entry = document.createElement('button')
    entry.setAttribute('data-testid', 'pdp-contact-seller')
    document.body.appendChild(entry)
    try {
      fetchMock = createFetchMock({
        [`GET ${UNREAD_URL}`]: () => unreadPayload({ merchant: 4 }),
      })
      globalThis.$fetch = fetchMock
      await mountPanel({ open: false })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()

      expect(entry.getAttribute('data-unread')).toBe('4')
    } finally {
      entry.remove()
    }
  })

  it('clears the entry badge after the thread is opened and read', async () => {
    const entry = document.createElement('button')
    entry.setAttribute('data-testid', 'pdp-contact-seller')
    entry.setAttribute('data-unread', '4')
    document.body.appendChild(entry)
    try {
      fetchMock = createFetchMock({
        [`GET ${UNREAD_URL}`]: () => unreadPayload({ merchant: 4 }),
      })
      globalThis.$fetch = fetchMock
      await mountPanel()

      // 打开会话 = GET /messages（后端顺带清零 buyer_unread）→ 本地归 0 → 角标消失。
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()

      expect(entry.hasAttribute('data-unread')).toBe(false)
    } finally {
      entry.remove()
    }
  })
})

// ---- 2026-12-03 修复：角标必须按商家维度（切商家要清零，切回恢复） ----
describe('MerchantChatPanel 按商家维度的入口角标', () => {
  function makeEntry() {
    const entry = document.createElement('button')
    entry.setAttribute('data-testid', 'pdp-contact-seller')
    document.body.appendChild(entry)
    return entry
  }

  it('shows the badge only for the merchant that has unread', async () => {
    const entry = makeEntry()
    try {
      fetchMock = createFetchMock({
        [`GET ${UNREAD_URL}`]: () =>
          unreadPayload({ merchant: 5, byMerchant: { 'demo-shop': 5, 'other-shop': 2 } }),
      })
      globalThis.$fetch = fetchMock
      // 当前页面是 other-shop：只该显示 other-shop 自己的 2。
      await mountPanel({ open: false, merchant: { slug: 'other-shop', display_name: 'Other' } })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.getAttribute('data-unread')).toBe('2')

      // 切到第三个商家（没有未读）：角标必须消失，而不是继续挂 demo-shop 的 5。
      await wrapper.setProps({ merchant: { slug: 'quiet-shop', display_name: 'Quiet' } })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.hasAttribute('data-unread')).toBe(false)
    } finally {
      entry.remove()
    }
  })

  it('clears only the current merchant after reading, and restores it when switching back', async () => {
    const entry = makeEntry()
    try {
      // 后端语义：GET /messages 会把 buyer_unread 清零 → 之后的未读轮询返回 0。
      // 这里用一个可变变量模拟这个服务端状态，避免"读过了但还是 3"。
      let demoUnread = 3
      fetchMock = createFetchMock({
        [`GET ${UNREAD_URL}`]: () =>
          unreadPayload({
            merchant: demoUnread + 2,
            byMerchant: { 'demo-shop': demoUnread, 'other-shop': 2 },
          }),
        [`GET ${MESSAGES_URL}`]: () => {
          demoUnread = 0
          return {
            thread: { id: 'thread-1' },
            messages: [message(1, 'merchant', 'Hello', '2026-11-22T10:00:00+00:00')],
          }
        },
      })
      globalThis.$fetch = fetchMock
      await mountPanel({ open: false, merchant: { slug: 'demo-shop', display_name: 'Demo' } })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.getAttribute('data-unread')).toBe('3')

      // 打开 A 的会话（读到消息）→ 只清 A；切到 B 仍显示 B 的 2。
      await wrapper.setProps({ open: true })
      await flushPromises()
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.hasAttribute('data-unread')).toBe(false)

      await wrapper.setProps({ open: false, merchant: { slug: 'other-shop', display_name: 'O' } })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.getAttribute('data-unread')).toBe('2')

      // 切回 A：A 已被读过 → 不再显示（不是"恢复旧数字"）。
      await wrapper.setProps({ merchant: { slug: 'demo-shop', display_name: 'Demo' } })
      await new Promise((resolve) => setTimeout(resolve, 0))
      await flushPromises()
      expect(entry.hasAttribute('data-unread')).toBe(false)
    } finally {
      entry.remove()
    }
  })
})
