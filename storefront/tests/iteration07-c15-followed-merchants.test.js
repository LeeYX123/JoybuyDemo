import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Suspense, defineComponent, h } from 'vue'

// 文档07 C-15（2026-12-02）：「关注的商家」**列表页**验收——一行一个商家、
// 取消关注后立刻少一行、空态、点整行进该商家的「商家页面」。
// 页面用真实 SFC，只垫掉 Nuxt 运行时（#imports）与 $fetch。

const state = vi.hoisted(() => ({
  fetchCalls: [],
  listPayload: { items: [] },
}))

vi.mock('#imports', async () => {
  const vue = await import('vue')
  return {
    ...vue,
    useRoute: () => ({ params: {}, query: {}, path: '/account/followed-merchants' }),
    useRouter: () => ({ push: () => {} }),
    useRuntimeConfig: () => ({
      apiBaseInternal: 'http://127.0.0.1:8000/api/v1',
      public: { apiBase: '/api/v1' },
    }),
    useFetch: () => ({
      data: vue.ref(null),
      status: vue.ref('success'),
      error: vue.ref(null),
      refresh: async () => {},
    }),
    useAsyncData: (key, handler) => {
      const data = vue.ref(null)
      const status = vue.ref('pending')
      const error = vue.ref(null)
      const run = async () => {
        try {
          data.value = await handler()
          status.value = 'success'
        } catch (err) {
          error.value = err
          status.value = 'error'
        }
      }
      run()
      return { data, status, error, refresh: run }
    },
    useHead: () => {},
    useState: (init) => vue.ref(typeof init === 'function' ? init() : null),
    useCookie: () => vue.ref('en-GB'),
    useRequestHeaders: () => ({ cookie: '' }),
    navigateTo: () => Promise.resolve(),
    refreshNuxtData: () => Promise.resolve(),
  }
})

vi.mock('../composables/useBuyerAuth', async () => {
  const vue = await import('vue')
  return {
    useBuyerAuth: () => ({
      isAuthenticated: vue.ref(true),
      account: vue.ref({ id: 'buyer-1' }),
      hasPassword: vue.ref(true),
    }),
  }
})

import { useUiToast } from '../composables/useUiToast'
import FollowedMerchantsPage from '../pages/account/followed-merchants.vue'

const NuxtLinkStub = { name: 'NuxtLink', props: ['to'], template: '<a :href="to"><slot /></a>' }

function row(publicId, name, followedAt = '2026-12-01T10:00:00+00:00', extra = {}) {
  return {
    public_id: publicId,
    slug: `shop-${publicId}`,
    name,
    avatar: '',
    followed_at: followedAt,
    follower_count: 12,
    ...extra,
  }
}

function threeShops() {
  return { items: [row('JYM1', 'Alpha Shop'), row('JYM2', 'Beta Shop'), row('JYM3', 'Gamma Shop')] }
}

async function mountPage() {
  const Host = defineComponent({
    render: () => h(Suspense, null, { default: () => h(FollowedMerchantsPage) }),
  })
  const wrapper = mount(Host, { global: { stubs: { NuxtLink: NuxtLinkStub } } })
  await flushPromises()
  await flushPromises()
  return wrapper
}

let wrapper

beforeEach(() => {
  state.fetchCalls = []
  state.listPayload = threeShops()
  globalThis.$fetch = vi.fn(async (url, options = {}) => {
    const method = options.method || 'GET'
    state.fetchCalls.push({ url: String(url), method })
    if (String(url) === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf' }
    if (String(url).includes('/account/followed-merchants')) return state.listPayload
    if (String(url).includes('/follow')) return { follower_count: 11, is_following: false }
    throw new Error(`unexpected fetch: ${method} ${url}`)
  })
  useUiToast().toasts.value = []
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  delete globalThis.$fetch
  vi.restoreAllMocks()
})

const rows = () => wrapper.findAll('[data-testid="followed-merchant-row"]')

describe('C-15 关注的商家列表页', () => {
  it('关注 3 家就是 3 行（一行一个商家，不做网格）', async () => {
    wrapper = await mountPage()
    expect(rows()).toHaveLength(3)
    expect(rows()[0].text()).toContain('Alpha Shop')
    expect(rows()[1].text()).toContain('Beta Shop')
    expect(rows()[2].text()).toContain('Gamma Shop')
    // 每行都有【取消关注】与关注时间。
    expect(wrapper.findAll('[data-testid="followed-merchant-unfollow"]')).toHaveLength(3)
    expect(rows()[0].text()).toContain('Followed on')
  })

  it('点整行进该商家的「商家页面」（/merchants/<slug>）', async () => {
    wrapper = await mountPage()
    const link = rows()[0].get('a')
    expect(link.attributes('href')).toBe('/merchants/shop-JYM1')
  })

  it('取消关注后立刻少一行（3 → 2），无需手动刷新', async () => {
    wrapper = await mountPage()
    await rows()[0].get('[data-testid="followed-merchant-unfollow"]').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(rows()).toHaveLength(2)
    expect(wrapper.text()).not.toContain('Alpha Shop')
    // 注意：列表接口路径里也含 "followed"，这里按「以 /follow 结尾」精确取。
    const deleteCall = state.fetchCalls.find((call) => call.url.endsWith('/follow'))
    expect(deleteCall).toEqual({ url: '/api/v1/merchants/JYM1/follow', method: 'DELETE' })
  })

  it('取消关注失败：把这一行放回列表并提示', async () => {
    wrapper = await mountPage()
    globalThis.$fetch = vi.fn(async (url, options = {}) => {
      const method = options.method || 'GET'
      state.fetchCalls.push({ url: String(url), method })
      if (String(url) === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf' }
      // 取消关注接口失败；列表接口仍然正常（占位顺序很重要：列表路径也含 "followed"）。
      if (String(url).endsWith('/follow')) return { error: { code: 'INTERNAL' } }
      return state.listPayload
    })

    await rows()[0].get('[data-testid="followed-merchant-unfollow"]').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(wrapper.text()).toContain('Alpha Shop')
    expect(useUiToast().toasts.value.at(-1).message).toBe(
      'Could not unfollow. Please try again.',
    )
  })

  it('全部取关后显示空态与【去逛商家】入口', async () => {
    state.listPayload = { items: [row('JYM1', 'Alpha Shop')] }
    wrapper = await mountPage()
    await rows()[0].get('[data-testid="followed-merchant-unfollow"]').trigger('click')
    await flushPromises()
    await flushPromises()

    expect(rows()).toHaveLength(0)
    expect(wrapper.text()).toContain("You aren't following any shops yet.")
    const browse = wrapper.findAll('a').find((a) => a.text().includes('Browse shops'))
    expect(browse.attributes('href')).toBe('/merchants')
  })

  it('未登录（会话失效）：显示登录引导而不是空态', async () => {
    state.listPayload = { error: { code: 'BUYER_AUTH_REQUIRED', message: 'need sign in' } }
    wrapper = await mountPage()
    expect(wrapper.text()).toContain('Sign in to see the shops you follow.')
    expect(wrapper.text()).not.toContain("You aren't following any shops yet.")
  })
})
