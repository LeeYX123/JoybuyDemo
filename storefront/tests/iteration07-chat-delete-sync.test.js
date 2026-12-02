import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { imageSyncChanges, isSessionGone, removedMessages } from '../utils/chatSync'

// 文档07 S-32 / S-33（购物端联动，2026-12-02）：
//   S-33 Crisp 删一条消息 → 我方库里物理删除 → 前端轮询 diff 把该气泡拿掉；
//   S-32 Crisp 删整个对话 → 会话不存在（THREAD_NOT_FOUND）→ 关闭面板 + 提示。
// WS 未上线，因此靠「增量轮询 + 每轮全量对账」实现。

vi.mock('../composables/useChatUnread', async () => {
  const { ref: vueRef } = await import('vue')
  return {
    useChatUnread: () => ({
      merchantBadge: vueRef(''),
      supportBadge: vueRef(''),
      // 2026-12-03：入口角标按商家维度取数（MerchantChatPanel 现在调这个）。
      merchantUnreadFor: () => 0,
      markMerchantRead: () => {},
      markSupportRead: () => {},
      refresh: async () => {},
    }),
  }
})

vi.mock('../composables/useBuyerAuth', async () => {
  const { ref: vueRef } = await import('vue')
  return {
    useBuyerAuth: () => ({
      isAuthenticated: vueRef(true),
      account: vueRef({ id: 'buyer-1' }),
    }),
  }
})

import { useUiToast } from '../composables/useUiToast'
import MerchantChatPanel from '../components/MerchantChatPanel.vue'

const MERCHANT = { slug: 'demo-shop', display_name: 'Demo Shop', avatar_url: '' }
const BASE = '/api/v1/account/merchant-chat'
const MESSAGES_URL = `${BASE}/threads/thread-1/messages`

function message(id, senderKind, body, createdAt) {
  return { id, sender_kind: senderKind, body, created_at: createdAt, read_at: null }
}

const THREE = [
  message(1, 'merchant', 'Hello from the shop', '2026-12-02T10:00:00+00:00'),
  message(2, 'buyer', 'Is it in stock?', '2026-12-02T10:01:00+00:00'),
  message(3, 'merchant', 'Yes, next-day delivery.', '2026-12-02T10:02:00+00:00'),
]

let wrapper
let serverMessages
let sessionGone
let requests

function installFetch() {
  globalThis.$fetch = vi.fn(async (url, options = {}) => {
    const method = options.method || 'GET'
    requests.push({ url: String(url), method })
    if (String(url) === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf' }
    if (String(url) === `/api/v1/account/chat/unread`) {
      return { support_unread: 0, merchant_unread: 0 }
    }
    if (method === 'POST' && String(url) === `${BASE}/threads`) {
      if (sessionGone) return { error: { code: 'THREAD_NOT_FOUND' } }
      return { thread: { id: 'thread-1' } }
    }
    if (method === 'GET' && String(url).startsWith(MESSAGES_URL)) {
      if (sessionGone) {
        // 后端口径：会话被删后详情接口返回 **404**（body 可能是通用 not found）。
        options.onResponse?.({ response: { status: 404 } })
        return { detail: 'Not found.' }
      }
      return { thread: { id: 'thread-1' }, messages: serverMessages }
    }
    throw new Error(`unexpected request: ${method} ${url}`)
  })
}

async function mountPanel() {
  wrapper = mount(MerchantChatPanel, {
    props: { open: true, merchant: MERCHANT },
    global: { stubs: { NuxtLink: { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  await flushPromises()
  return wrapper
}

const bubbles = () => wrapper.findAll('.merchant-chat__bubble')

beforeEach(() => {
  requests = []
  serverMessages = [...THREE]
  sessionGone = false
  installFetch()
  useUiToast().toasts.value = []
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
  delete globalThis.__pollCallback
  delete globalThis.$fetch
})

describe('chatSync 纯函数', () => {
  it('removedMessages 只挑「本地有、服务端快照没有」的已确认消息', () => {
    const local = [
      { serverId: 1, body: 'a' },
      { serverId: 2, body: 'b' },
      { serverId: null, clientId: 'c1', body: 'pending' },
    ]
    const removed = removedMessages(local, [{ id: 1 }, { id: 3 }])
    expect(removed.map((item) => item.serverId)).toEqual([2])
  })

  it('isSessionGone 识别 THREAD_NOT_FOUND 与 HTTP 404', () => {
    expect(isSessionGone({ error: { code: 'THREAD_NOT_FOUND' } })).toBe(true)
    expect(isSessionGone({ error: { code: 'NOT_WHITELISTED' } })).toBe(false)
    expect(isSessionGone({ messages: [] })).toBe(false)
    // 团队口径（2026-12-02）：详情 404 一律按「会话已结束」处理。
    expect(isSessionGone({ detail: 'Not found.' }, 404)).toBe(true)
    expect(isSessionGone({ messages: [] }, 200)).toBe(false)
  })

  it('imageSyncChanges 只在图片变少时返回、且不误删无图片字段的消息', () => {
    const local = [
      { serverId: 1, imageUrls: ['a.jpg', 'b.jpg'] },
      { serverId: 2, imageUrls: ['c.jpg'] },
      { serverId: 3, imageUrls: ['d.jpg'] },
      { serverId: null, clientId: 'x', imageUrls: ['pending.jpg'] },
    ]
    const server = [
      { id: 1, image_urls: ['a.jpg'] }, // 删了第 2 张
      { id: 2, image_urls: ['c.jpg'] }, // 没变
      { id: 3 }, // 老接口不回图片字段 → 不动本地
    ]
    const changes = imageSyncChanges(local, server)
    expect(changes).toHaveLength(1)
    expect(changes[0].message.serverId).toBe(1)
    expect(changes[0].imageUrls).toEqual(['a.jpg'])
  })
})

describe('S-33 删除单条消息：气泡随之减少', () => {
  it('第一次 3 条、第二次 2 条 → 气泡同步少一条', async () => {
    await mountPanel()
    expect(bubbles()).toHaveLength(3)
    expect(wrapper.text()).toContain('Hello from the shop')

    // Crisp 侧删掉第 1 条（我方库同步物理删除）。
    serverMessages = THREE.slice(1)
    await globalThis.__pollCallback()
    await flushPromises()

    expect(bubbles()).toHaveLength(2)
    expect(wrapper.text()).not.toContain('Hello from the shop')
    expect(wrapper.text()).toContain('Is it in stock?')
    expect(wrapper.text()).toContain('Yes, next-day delivery.')
    // 顺序不变。
    expect(bubbles()[0].text()).toContain('Is it in stock?')
  })

  it('反复对账不会重复提示、也不会删掉本地乐观气泡', async () => {
    await mountPanel()
    serverMessages = THREE.slice(1)
    await globalThis.__pollCallback()
    await flushPromises()
    await globalThis.__pollCallback()
    await flushPromises()

    expect(bubbles()).toHaveLength(2)
    expect(useUiToast().toasts.value).toHaveLength(0)
  })
})

describe('S-33 只删单张图（image_index）：气泡保留、只少一张图', () => {
  it('同一消息 images 2→1：气泡还在，只剩一张图', async () => {
    serverMessages = [
      {
        ...message(1, 'merchant', 'Two photos', '2026-12-02T10:00:00+00:00'),
        image_urls: ['https://cdn.example.com/1.jpg', 'https://cdn.example.com/2.jpg'],
      },
      message(2, 'buyer', 'Thanks', '2026-12-02T10:01:00+00:00'),
    ]
    await mountPanel()
    expect(bubbles()).toHaveLength(2)
    expect(wrapper.findAll('.merchant-chat__image')).toHaveLength(2)

    // Crisp 删掉第 2 张图：消息 id 不变，image_urls 变短。
    serverMessages = [
      {
        ...message(1, 'merchant', 'Two photos', '2026-12-02T10:00:00+00:00'),
        image_urls: ['https://cdn.example.com/1.jpg'],
      },
      message(2, 'buyer', 'Thanks', '2026-12-02T10:01:00+00:00'),
    ]
    await globalThis.__pollCallback()
    await flushPromises()

    // 气泡没被删（2 条仍在），只是这张消息里的图剩 1 张。
    expect(bubbles()).toHaveLength(2)
    expect(wrapper.text()).toContain('Two photos')
    const images = wrapper.findAll('.merchant-chat__image')
    expect(images).toHaveLength(1)
    expect(images[0].attributes('src')).toBe('https://cdn.example.com/1.jpg')
  })
})

describe('S-32 删除整个对话：关闭面板并提示', () => {
  it('详情接口返回 404（body 无业务码）→ 关闭面板并提示一次', async () => {
    await mountPanel()
    expect(bubbles()).toHaveLength(3)

    sessionGone = true
    await globalThis.__pollCallback()
    await flushPromises()

    expect(wrapper.emitted('close')).toHaveLength(1)
    expect(useUiToast().toasts.value.at(-1).message).toBe('This conversation has ended.')
    // 404 不能退化成通用错误（面板里不得出现"加载失败/重试"文案）。
    expect(wrapper.text()).not.toContain('加载失败')
  })

  it('轮询发现会话不存在 → 关闭面板 + 「该会话已结束」', async () => {
    await mountPanel()
    expect(bubbles()).toHaveLength(3)

    sessionGone = true
    await globalThis.__pollCallback()
    await flushPromises()

    const closeEvents = wrapper.emitted('close') || []
    expect(closeEvents).toHaveLength(1)
    const toasts = useUiToast().toasts.value
    expect(toasts.at(-1).message).toBe('This conversation has ended.')
  })

  it('会话消失只提示一次（幂等）', async () => {
    await mountPanel()
    sessionGone = true
    await globalThis.__pollCallback()
    await flushPromises()
    await globalThis.__pollCallback()
    await flushPromises()

    const toasts = useUiToast().toasts.value.filter(
      (toast) => toast.message === 'This conversation has ended.',
    )
    expect(toasts).toHaveLength(1)
    expect(wrapper.emitted('close')).toHaveLength(1)
  })
})
