import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useUiToast } from '../composables/useUiToast'
import SupportChatLauncher from '../components/SupportChatLauncher.vue'

// 面板（需求 23.3 / 批次 AB）：会话视图首屏（头像/欢迎语/FAQ/添加图片/输入框）、
// FAQ 点击即发送、清除只清显示、5s 轮询在进入会话时启用、关闭即停。
// 迭代05 C2-10：【发送订单】按钮与弹层已移除（历史订单文本消息仍照常展示）。
//
// useBuyerAuth 用 mock 固定已登录（未登录跳转由 e2e 覆盖）；HTTP 走
// globalThis.$fetch 打桩（Nuxt 运行时里 $fetch 是全局函数，组件不导入它）。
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

function installFetch({ messages = [], orders = [] } = {}) {
  const state = { messages: [...messages], orders, posts: [], gets: [] }
  let nextId = 100
  const mock = vi.fn(async (url, options = {}) => {
    const target = String(url)
    if (target.includes('/auth/buyer/session')) return { csrf_token: 'csrf' }
    if (target.endsWith('/support-chat/thread')) {
      return {
        thread: {
          id: 'thread-1',
          buyer_unread: 2,
          last_message_at: state.messages.at(-1)?.created_at || '2026-11-23T09:00:00+00:00',
        },
      }
    }
    if (target.includes('/support-chat/messages')) {
      if ((options.method || 'GET') === 'POST') {
        const payload = typeof options.body === 'string' ? JSON.parse(options.body) : options.body
        const body = payload.body
        const message = {
          id: nextId++,
          sender_kind: 'buyer',
          body,
          created_at: `2026-11-23T10:0${state.posts.length}:00+00:00`,
        }
        state.posts.push(body)
        state.messages.push(message)
        return { message, thread: { id: 'thread-1', buyer_unread: 0 } }
      }
      state.gets.push(target)
      const after = /after=([^&]+)/.exec(target)
      const list = after
        ? state.messages.filter(
            (item) => Date.parse(item.created_at) > Date.parse(decodeURIComponent(after[1])),
          )
        : state.messages
      return { messages: list, thread: { id: 'thread-1', buyer_unread: 0 } }
    }
    if (target.includes('/api/v1/orders')) return { orders: state.orders }
    throw new Error(`unexpected fetch: ${target}`)
  })
  globalThis.$fetch = mock
  return state
}

function mountLauncher() {
  return mount(SupportChatLauncher, {
    global: { stubs: { NuxtLink: NuxtLinkStub } },
  })
}

async function openPanel(wrapper) {
  await wrapper.get('[data-testid="support-chat-launcher"]').trigger('click')
  await flushPromises()
}

// 文档 04 C09：点【客服】直接进入对话，没有会话列表首屏；openPanel 之后
// 已经在对话视图里，这里只等异步渲染落定（不能重复点 launcher，会关掉面板）。
async function openConversation() {
  await flushPromises()
}

function bubbleTexts(wrapper) {
  return wrapper.findAll('.support-chat__text').map((node) => node.text())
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

describe('SupportChatLauncher 直达对话', () => {
  it('opens straight into the conversation without the list screen', async () => {
    installFetch({ messages: [] })
    wrapper = mountLauncher()
    await openPanel(wrapper)

    expect(wrapper.find('[data-testid="support-chat-panel"]').exists()).toBe(true)
    // C09：会话列表相关节点全部移除。
    expect(wrapper.find('[data-testid="support-chat-list-item"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-list"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-back"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-conversation"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="support-chat-welcome"]').exists()).toBe(true)

    // 头部：清除 / 客服标题 / 关闭。
    expect(wrapper.get('[data-testid="support-chat-clear"]').exists()).toBe(true)
    expect(wrapper.get('.support-chat__title').text()).toBe('Customer Service')
    expect(wrapper.get('[data-testid="support-chat-close"]').exists()).toBe(true)
  })

  it('shows the conversation first screen right after opening', async () => {
    installFetch({ messages: [] })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)

    const welcome = wrapper.get('[data-testid="support-chat-welcome"]')
    expect(welcome.find('.support-chat__welcome-avatar').exists()).toBe(true)
    // C10：默认语去掉黑五前缀。
    expect(welcome.text()).toContain('Welcome to Joybuy')
    expect(welcome.text()).not.toContain('Black Friday')

    const faqs = wrapper.findAll('[data-testid="support-chat-faq"]')
    expect(faqs).toHaveLength(3)
    expect(faqs[0].text()).toBe('Where is my parcel?')

    // C2-10：【发送订单】入口已移除；C2-06：输入区固定【添加图片】。
    expect(wrapper.find('[data-testid="support-chat-order-open"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="support-chat-image-open"]').text()).toBe('Add image')
    const input = wrapper.get('[data-testid="support-chat-input"]')
    expect(input.attributes('placeholder')).toBe('Type your question')
    // 发送按钮在输入框容器内（框内右侧）且有 aria-label。
    expect(input.element.closest('.support-chat__field')).not.toBeNull()
    const send = wrapper.get('[data-testid="support-chat-send"]')
    expect(send.attributes('aria-label')).toBe('Send')
    expect(send.element.closest('.support-chat__field')).not.toBeNull()
  })
})

describe('SupportChatLauncher 发送与 FAQ', () => {
  it('sends the typed text with the in-field send button', async () => {
    const state = installFetch({ messages: [] })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)

    const input = wrapper.get('[data-testid="support-chat-input"]')
    await input.setValue('Hello support')
    const send = wrapper.get('[data-testid="support-chat-send"]')
    expect(send.attributes('disabled')).toBeUndefined()
    await send.trigger('click')
    await flushPromises()

    expect(state.posts).toEqual(['Hello support'])
    expect(bubbleTexts(wrapper)).toContain('Hello support')
    expect(input.element.value).toBe('')
  })

  it('sends a FAQ sentence as a normal message when clicked', async () => {
    const state = installFetch({ messages: [] })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)

    await wrapper.findAll('[data-testid="support-chat-faq"]')[0].trigger('click')
    await flushPromises()

    expect(state.posts).toEqual(['Where is my parcel?'])
    expect(bubbleTexts(wrapper)).toContain('Where is my parcel?')
    // 发了消息后回到普通消息流，FAQ 首屏不再展示。
    expect(wrapper.findAll('[data-testid="support-chat-faq"]')).toHaveLength(0)
  })
})

describe('SupportChatLauncher 清除', () => {
  it('clears the rendered history only, and re-entering reloads it from the server', async () => {
    installFetch({
      messages: [
        {
          id: 1,
          sender_kind: 'support',
          body: 'Welcome to Joybuy support',
          created_at: '2026-11-23T09:00:00+00:00',
        },
      ],
    })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)
    expect(bubbleTexts(wrapper)).toEqual(['Welcome to Joybuy support'])

    await wrapper.get('[data-testid="support-chat-clear"]').trigger('click')
    await flushPromises()
    expect(bubbleTexts(wrapper)).toEqual([])
    // 清空后重新回到首屏（欢迎语 + FAQ）。
    expect(wrapper.findAll('[data-testid="support-chat-faq"]')).toHaveLength(3)

    // 关闭后重新打开 → 后端历史重新拉回来（Q4：不删库）。
    await wrapper.get('[data-testid="support-chat-close"]').trigger('click')
    await flushPromises()
    await openPanel(wrapper)
    expect(bubbleTexts(wrapper)).toEqual(['Welcome to Joybuy support'])
  })

  it('keeps the poll cursor after clearing so history is not re-appended', async () => {
    // 只伪造 interval，setTimeout 留给 flushPromises。
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installFetch({
      messages: [
        {
          id: 1,
          sender_kind: 'support',
          body: 'Old message',
          created_at: '2026-11-23T09:00:00+00:00',
        },
      ],
    })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)
    await wrapper.get('[data-testid="support-chat-clear"]').trigger('click')
    await flushPromises()

    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()

    expect(bubbleTexts(wrapper)).toEqual([])
  })
})

describe('SupportChatLauncher 发送订单入口已移除（C2-10）', () => {
  it('no longer offers the send-order entry or dialog, and keeps sent order messages readable', async () => {
    const orderLine =
      'Order enquiry — Order no.: JYO20261123000101, amount: $12.50, status: Shipped'
    const state = installFetch({
      messages: [
        {
          id: 1,
          sender_kind: 'buyer',
          body: orderLine,
          created_at: '2026-11-23T09:00:00+00:00',
        },
      ],
    })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)

    // 入口与弹层全部不存在（含勾选框）。
    expect(wrapper.find('[data-testid="support-chat-order-open"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="support-chat-order-dialog"]').exists()).toBe(false)
    expect(wrapper.findAll('[data-testid="support-chat-order-checkbox"]')).toHaveLength(0)
    // 也不再请求订单列表接口（它只服务于已被移除的弹层）。
    expect(state.gets.some((url) => url.includes('/api/v1/orders'))).toBe(false)

    // 已发送过的订单消息照常完整展示（不截断、不丢行），仍是可交互的普通消息气泡。
    expect(bubbleTexts(wrapper)).toEqual([orderLine])
    expect(wrapper.find('.support-chat__bubble--mine').exists()).toBe(true)
  })
})

describe('SupportChatLauncher 轮询', () => {
  it('polls every 5s in the conversation and stops when the panel closes', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const state = installFetch({
      messages: [
        {
          id: 1,
          sender_kind: 'support',
          body: 'Welcome',
          created_at: '2026-11-23T09:00:00+00:00',
        },
      ],
    })

    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)
    const base = state.gets.length

    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    // 文档07 S-32/S-33 起每个轮询周期发两次：①增量（带 after 游标）拉新消息；
    // ②全量快照对账（不带 after），用来发现服务端已删除的消息/会话。
    expect(state.gets.length).toBe(base + 2)
    const tickRequests = state.gets.slice(base)
    expect(tickRequests.some((url) => url.includes('after='))).toBe(true)
    expect(tickRequests.some((url) => !url.includes('after='))).toBe(true)

    await wrapper.get('[data-testid="support-chat-close"]').trigger('click')
    await flushPromises()
    const afterClose = state.gets.length
    await vi.advanceTimersByTimeAsync(10000)
    await flushPromises()
    expect(state.gets.length).toBe(afterClose)
  })
})

// 文档07 S-32 / S-33（购物端联动，2026-12-02）：Crisp 删除后我方库物理删除，
// WS 未上线 → 每轮轮询做一次全量对账。
describe('SupportChatLauncher 对账（S-32 / S-33）', () => {
  const m = (id, body, at) => ({
    id,
    sender_kind: 'support',
    body,
    created_at: at,
  })

  it('S-33：服务端少一条消息时，对应气泡随之消失', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    const state = installFetch({
      messages: [
        m(1, 'First message', '2026-11-23T09:00:00+00:00'),
        m(2, 'Second message', '2026-11-23T09:01:00+00:00'),
      ],
    })
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)
    expect(bubbleTexts(wrapper)).toEqual(['First message', 'Second message'])

    // Crisp 侧删掉第 1 条（我方库同步删除）。
    state.messages = [state.messages[1]]
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()

    expect(bubbleTexts(wrapper)).toEqual(['Second message'])
    // 幂等：再对账一次不再变化、不弹提示。
    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()
    expect(bubbleTexts(wrapper)).toEqual(['Second message'])
    expect(useUiToast().toasts.value).toHaveLength(0)
  })

  it('S-32：整个会话被删除（THREAD_NOT_FOUND）→ 关闭面板并提示一次', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    installFetch({
      messages: [m(1, 'Only message', '2026-11-23T09:00:00+00:00')],
    })
    useUiToast().toasts.value = []
    wrapper = mountLauncher()
    await openPanel(wrapper)
    await openConversation(wrapper)

    const base = globalThis.$fetch
    globalThis.$fetch = vi.fn(async (url, options = {}) => {
      if (String(url).includes('/support-chat/messages')) {
        // 后端口径：会话被物理删除 → 详情接口 404（body 可能是通用 not found，
        // 不带业务错误码），前端必须只靠状态码判定「已结束」。
        options.onResponse?.({ response: { status: 404 } })
        return { detail: 'Not found.' }
      }
      return base(url, options)
    })

    await vi.advanceTimersByTimeAsync(5000)
    await flushPromises()

    expect(wrapper.find('[data-testid="support-chat-panel"]').exists()).toBe(false)
    const ended = useUiToast().toasts.value.filter(
      (toast) => toast.message === 'This conversation has ended.',
    )
    expect(ended).toHaveLength(1)
  })
})
