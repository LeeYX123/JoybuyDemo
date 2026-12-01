import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// 需求 21 批次 Y + 需求 23.3 批次 AB：全站【客服】入口契约——未登录先去登录
//（带 next）、登录后打开面板先看到会话列表（header 清除/客服/× + 【客户服务】
// 卡片），点进会话是首屏（欢迎语 + 三条 FAQ + 输入框）、乐观发送被服务端消息
// 替换、FAQ 点击即发送、清除只清显示、发送订单弹层多选拼一条消息、5s 轮询增量、
// Escape 关闭并停轮询。
const { authState } = vi.hoisted(() => ({
  // 组件只读取 isAuthenticated.value，普通对象足够（测试里在 mount 前改值）。
  authState: { value: true },
}))

vi.mock('../composables/useBuyerAuth', () => ({
  useBuyerAuth: () => ({ isAuthenticated: authState }),
}))

vi.mock('#imports', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    useRoute: () => ({ params: {}, query: {}, path: '/cart', fullPath: '/cart?ref=1' }),
  }
})

import SupportChatLauncher from './SupportChatLauncher.vue'
import { stubCalls } from '../tests/nuxt-imports-stub'

const BASE = '/api/v1/account/support-chat'
const MESSAGES_URL = `${BASE}/messages`
const ORDERS_URL = '/api/v1/orders'
const UNREAD_URL = '/api/v1/account/chat/unread'

const ORDERS = [
  {
    public_id: 'aaaa1111-0000-0000-0000-000000000001',
    total: '12.50',
    currency: 'GBP',
    state: 'SHIPPED',
  },
  {
    public_id: 'bbbb2222-0000-0000-0000-000000000002',
    total: '40.00',
    currency: 'GBP',
    state: 'PENDING_PAYMENT',
  },
  {
    public_id: 'cccc3333-0000-0000-0000-000000000003',
    total: '7.99',
    currency: 'GBP',
    state: 'COMPLETED',
  },
]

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
    if (url === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf-token' }
    if (key === `POST ${BASE}/thread`) {
      return { thread: { id: 'thread-1', last_message_at: null, buyer_unread: 0 } }
    }
    if (key === `GET ${MESSAGES_URL}`) {
      return {
        thread: { id: 'thread-1' },
        messages: [message(1, 'support', 'Hello from Joybuy support', '2026-11-22T10:00:00+00:00')],
      }
    }
    if (key === `POST ${MESSAGES_URL}`) {
      const body = JSON.parse(options.body).body
      return {
        message: message(2, 'buyer', body, '2026-11-22T10:01:00+00:00'),
        thread: { id: 'thread-1' },
      }
    }
    if (key === `GET ${ORDERS_URL}`) return { orders: ORDERS }
    // 2026-12-01：入口未读红标的轻量聚合接口（默认 0 = 不显示角标）。
    if (key === `GET ${UNREAD_URL}`) return unreadPayload()
    throw new Error(`unexpected request: ${key}`)
  })
}

// 未读聚合响应（只读接口：support_unread / merchant_unread + 两个线程 id）。
function unreadPayload({ support = 0, merchant = 0 } = {}) {
  return {
    support_unread: support,
    merchant_unread: merchant,
    support_thread_id: support ? 'thread-1' : null,
    merchant_thread_id: merchant ? 'mthread-1' : null,
  }
}

beforeEach(() => {
  authState.value = true
  requests = []
  stubCalls.length = 0
  fetchMock = createFetchMock()
  globalThis.$fetch = fetchMock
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

async function mountLauncher() {
  wrapper = mount(SupportChatLauncher, {
    global: {
      stubs: {
        NuxtLink: { template: '<a><slot /></a>' },
      },
    },
  })
  await flushPromises()
  return wrapper
}

async function openPanel() {
  await wrapper.find('[data-testid="support-chat-launcher"]').trigger('click')
  await flushPromises()
  await flushPromises()
}

// 会话为空（只有接待语回退），用于验证会话首屏的欢迎语/FAQ。
function installEmptyThreadFetch() {
  fetchMock = createFetchMock({
    [`GET ${MESSAGES_URL}`]: () => ({
      thread: { id: 'thread-1', last_message_at: '2026-11-22T09:00:00+00:00' },
      messages: [],
    }),
  })
  globalThis.$fetch = fetchMock
}

// 文档 04 C09：点【客服】直接进对话，没有会话列表首屏。
async function enterConversation() {
  await flushPromises()
  await flushPromises()
}

describe('SupportChatLauncher', () => {
  it('renders the launcher and keeps the panel closed until clicked', async () => {
    await mountLauncher()
    const launcher = wrapper.find('[data-testid="support-chat-launcher"]')
    expect(launcher.exists()).toBe(true)
    expect(launcher.text()).toContain('Support')
    expect(wrapper.find('[data-testid="support-chat-panel"]').exists()).toBe(false)
    // 挂载即对一次未读数（红标轮询），除此之外不发起任何请求。
    expect(requests.filter((call) => call.url !== UNREAD_URL)).toHaveLength(0)
  })

  it('shows header and the conversation first screen directly', async () => {
    installEmptyThreadFetch()
    await mountLauncher()
    await openPanel()

    expect(requests.some((call) => call.method === 'POST' && call.url === `${BASE}/thread`)).toBe(
      true,
    )

    // header：左【清除】/ 中【客服】/ 右【×】。
    expect(wrapper.find('[data-testid="support-chat-clear"]').exists()).toBe(true)
    expect(wrapper.find('.support-chat__title').text()).toBe('Customer Service')
    expect(wrapper.find('[data-testid="support-chat-close"]').exists()).toBe(true)

    // C09：列表卡片/返回入口不存在，打开即对话。
    expect(wrapper.find('[data-testid="support-chat-list-item"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-list"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-back"]').exists()).toBe(false)

    await enterConversation()

    // 会话首屏：欢迎语 + 三条 FAQ + 输入框（placeholder 为需求指定文案）。
    // C10：默认语去掉黑五前缀。
    expect(wrapper.find('[data-testid="support-chat-welcome"]').text()).toContain(
      'Welcome to Joybuy',
    )
    expect(wrapper.find('[data-testid="support-chat-welcome"]').text()).not.toContain(
      'Black Friday',
    )
    expect(wrapper.findAll('[data-testid="support-chat-faq"]')).toHaveLength(3)
    expect(wrapper.find('[data-testid="support-chat-input"]').attributes('placeholder')).toBe(
      'Type your question',
    )
    expect(wrapper.findAll('.support-chat__bubble')).toHaveLength(0)
  })

  it('sends optimistically and replaces the bubble with the server message', async () => {
    await mountLauncher()
    await openPanel()
    await enterConversation()

    await wrapper.find('[data-testid="support-chat-input"]').setValue('Where is my order?')
    await wrapper.find('[data-testid="support-chat-send"]').trigger('click')
    await flushPromises()

    const sendCall = requests.find((call) => call.method === 'POST' && call.url === MESSAGES_URL)
    expect(sendCall).toBeTruthy()
    expect(sendCall.options.body).toMatchObject({ body: 'Where is my order?', image_urls: [] })
    expect(sendCall.options.headers['X-CSRFToken']).toBe('csrf-token')

    const bubbles = wrapper.findAll('.support-chat__bubble')
    expect(bubbles).toHaveLength(2)
    expect(bubbles[1].text()).toContain('Where is my order?')
    expect(bubbles[1].classes()).toContain('support-chat__bubble--mine')
    expect(wrapper.find('[data-testid="support-chat-input"]').element.value).toBe('')
  })

  it('sends a FAQ sentence as a normal message and collapses the FAQ block', async () => {
    installEmptyThreadFetch()
    await mountLauncher()
    await openPanel()
    await enterConversation()

    await wrapper.findAll('[data-testid="support-chat-faq"]')[0].trigger('click')
    await flushPromises()

    const sendCall = requests.find((call) => call.method === 'POST' && call.url === MESSAGES_URL)
    expect(sendCall.options.body).toMatchObject({ body: 'Where is my parcel?', image_urls: [] })
    const bubbles = wrapper.findAll('.support-chat__bubble')
    expect(bubbles).toHaveLength(1)
    expect(bubbles[0].text()).toContain('Where is my parcel?')
    expect(wrapper.findAll('[data-testid="support-chat-faq"]')).toHaveLength(0)
  })

  it('clears the rendered history only, and reloads it when re-entering', async () => {
    await mountLauncher()
    await openPanel()
    await enterConversation()
    expect(wrapper.findAll('.support-chat__bubble')).toHaveLength(1)

    await wrapper.find('[data-testid="support-chat-clear"]').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('.support-chat__bubble')).toHaveLength(0)
    expect(wrapper.findAll('[data-testid="support-chat-faq"]')).toHaveLength(3)

    await wrapper.find('[data-testid="support-chat-close"]').trigger('click')
    await flushPromises()
    await openPanel()
    expect(wrapper.findAll('.support-chat__bubble')).toHaveLength(1)
  })

  // 迭代05 C2-10：【发送订单】按钮与弹窗都要移除；C2-06：改由【添加图片】占位。
  it('no longer renders the send-order entry but offers the image entry', async () => {
    await mountLauncher()
    await openPanel()
    await enterConversation()

    expect(wrapper.find('[data-testid="support-chat-order-open"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-order-dialog"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-image-open"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="support-chat-image-input"]').attributes('accept')).toBe(
      'image/jpeg,image/png,image/webp',
    )
    // 旧接口不再被请求（订单列表只服务于已被移除的【发送订单】）。
    expect(requests.some((call) => call.url === ORDERS_URL)).toBe(false)
  })

  // 迭代05 C2-11：>24h 且无新消息（服务端时间）→ 打开时清空显示回欢迎语。
  it('clears the visible history when the server clock says the thread is idle over 24h', async () => {
    fetchMock = createFetchMock({
      [`GET ${MESSAGES_URL}`]: () => ({
        thread: { id: 'thread-1' },
        server_time: '2026-11-23T12:00:00+00:00',
        messages: [message(1, 'support', 'Old message', '2026-11-22T10:00:00+00:00')],
      }),
    })
    globalThis.$fetch = fetchMock
    await mountLauncher()
    await openPanel()
    await enterConversation()

    expect(wrapper.findAll('.support-chat__bubble')).toHaveLength(0)
    expect(wrapper.find('[data-testid="support-chat-welcome"]').exists()).toBe(true)
  })

  it('polls with the last timestamp and appends the support reply', async () => {
    await mountLauncher()
    await openPanel()
    await enterConversation()

    fetchMock.mockImplementation(async (url, options = {}) => {
      const method = options.method || 'GET'
      requests.push({ url, method, options })
      if (url === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf-token' }
      if (method === 'GET' && url.startsWith(`${MESSAGES_URL}?after=`)) {
        return {
          thread: { id: 'thread-1' },
          messages: [
            message(9, 'support', 'Your parcel is on the way.', '2026-11-22T10:05:00+00:00'),
          ],
        }
      }
      throw new Error(`unexpected request: ${method} ${url}`)
    })

    await globalThis.__pollCallback()
    await flushPromises()

    const pollCall = requests.find(
      (call) => call.method === 'GET' && call.url.startsWith(`${MESSAGES_URL}?after=`),
    )
    expect(pollCall).toBeTruthy()
    expect(decodeURIComponent(pollCall.url)).toContain('2026-11-22T10:00:00+00:00')

    const bubbles = wrapper.findAll('.support-chat__bubble')
    expect(bubbles).toHaveLength(2)
    expect(bubbles[1].text()).toContain('Your parcel is on the way.')
    expect(bubbles[1].classes()).not.toContain('support-chat__bubble--mine')
  })

  // 迭代05 C2-03：未登录也能直接进对话发消息（游客身份，不弹登录拦截），
  // 且所有客服请求都带 X-Guest-Id 以便同设备续接会话。
  it('lets signed-out visitors chat as a guest without a login gate', async () => {
    authState.value = false
    await mountLauncher()
    await wrapper.find('[data-testid="support-chat-launcher"]').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(stubCalls.filter((call) => call.name === 'navigateTo')).toHaveLength(0)
    expect(wrapper.find('[data-testid="support-chat-panel"]').exists()).toBe(true)
    const threadCall = requests.find((call) => call.method === 'POST' && call.url === `${BASE}/thread`)
    expect(threadCall).toBeTruthy()
    expect(String(threadCall.options.headers['X-Guest-Id'] || '')).not.toBe('')
  })

  it('closes on Escape and stops polling', async () => {
    await mountLauncher()
    await openPanel()
    // C09：打开面板即对话视图，轮询随之启动。

    const stop = vi.spyOn(globalThis, 'clearInterval')
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await flushPromises()

    expect(wrapper.find('[data-testid="support-chat-panel"]').exists()).toBe(false)
    expect(stop).toHaveBeenCalled()
  })

  it('shows the sign-in notice when the API reports an expired session', async () => {
    fetchMock = createFetchMock({
      [`POST ${BASE}/thread`]: () => ({
        error: { code: 'BUYER_AUTH_REQUIRED', message: 'sign in' },
      }),
    })
    globalThis.$fetch = fetchMock
    await mountLauncher()
    await openPanel()

    const notice = wrapper.find('.support-chat__notice')
    expect(notice.exists()).toBe(true)
    expect(notice.text()).toContain('sign in to contact support')
    expect(wrapper.find('.support-chat__compose').exists()).toBe(false)
  })

  // ---- 2026-12-01 修复：客服回复后入口没有未读红标 ----
  it('shows the unread badge on the launcher and clears it after opening the thread', async () => {
    fetchMock = createFetchMock({
      [`GET ${UNREAD_URL}`]: () => unreadPayload({ support: 3 }),
    })
    globalThis.$fetch = fetchMock
    await mountLauncher()

    const badge = () => wrapper.find('[data-testid="support-chat-unread-badge"]')
    expect(badge().exists()).toBe(true)
    expect(badge().text()).toBe('3')

    // 打开会话 = POST thread + GET messages（后端顺带清零 buyer_unread）→ 本地归 0。
    await openPanel()
    await flushPromises()
    expect(badge().exists()).toBe(false)
  })

  it('caps the unread badge at 99+', async () => {
    fetchMock = createFetchMock({
      [`GET ${UNREAD_URL}`]: () => unreadPayload({ support: 150 }),
    })
    globalThis.$fetch = fetchMock
    await mountLauncher()

    expect(wrapper.find('[data-testid="support-chat-unread-badge"]').text()).toBe('99+')
  })

  it('polls the unread aggregate and shows the number without opening the panel', async () => {
    await mountLauncher()
    expect(wrapper.find('[data-testid="support-chat-unread-badge"]').exists()).toBe(false)

    // 45s 轮询回调（setInterval 已被打桩捕获）：客服回了一条 → 角标出现。
    fetchMock.mockImplementation(async (url, options = {}) => {
      requests.push({ url, method: options.method || 'GET', options })
      if (url === UNREAD_URL) return unreadPayload({ support: 1 })
      throw new Error(`unexpected request: ${url}`)
    })

    await globalThis.__pollCallback()
    await flushPromises()

    expect(wrapper.find('[data-testid="support-chat-unread-badge"]').text()).toBe('1')
  })

  it('keeps the last number when the unread polling fails', async () => {
    fetchMock = createFetchMock({
      [`GET ${UNREAD_URL}`]: () => unreadPayload({ support: 2 }),
    })
    globalThis.$fetch = fetchMock
    await mountLauncher()
    expect(wrapper.find('[data-testid="support-chat-unread-badge"]').text()).toBe('2')

    // 轮询失败（500 / 断网）：保留上次数字，不弹错、不清零。
    fetchMock.mockImplementation(async (url, options = {}) => {
      requests.push({ url, method: options.method || 'GET', options })
      if (url === UNREAD_URL) return { error: { code: 'SERVER_ERROR', message: 'boom' } }
      throw new Error(`unexpected request: ${url}`)
    })
    await globalThis.__pollCallback()
    await flushPromises()

    expect(wrapper.find('[data-testid="support-chat-unread-badge"]').text()).toBe('2')
    expect(wrapper.find('.support-chat__error').exists()).toBe(false)
  })
})
