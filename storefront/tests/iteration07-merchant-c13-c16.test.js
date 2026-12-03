import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Suspense, defineComponent, h } from 'vue'

// 文档07 C-13 / C-14 / C-16（购物端，2026-12-02）页面级断言。
//
// 页面用真实 SFC（不是复制一份模板），只把 Nuxt 运行时垫掉：
//   · #imports → useRoute / useFetch / useAsyncData / navigation 的轻量替身；
//   · $fetch → 打桩（关注接口 + 商家详情接口）；
//   · useBuyerAuth → 可控的登录态。
// 这样「【关注商家】是否在商家名右侧」「空输入是否发请求」「商品卡两处是否有
// 内容」这些验收点都是对**真实模板**的断言。

const state = vi.hoisted(() => ({
  route: { params: { slug: 'demo-shop' }, query: {}, path: '/merchants/demo-shop' },
  navigateCalls: [],
  fetchCalls: [],
  detail: null,
}))

vi.mock('#imports', async () => {
  const vue = await import('vue')
  return {
    ...vue,
    useRoute: () => state.route,
    useRouter: () => ({ push: () => {} }),
    useRuntimeConfig: () => ({
      apiBaseInternal: 'http://127.0.0.1:8000/api/v1',
      public: { apiBase: '/api/v1' },
    }),
    // 商家详情：同步返回 state.detail（用例里按需改）。
    useFetch: () => ({
      data: vue.ref(state.detail),
      status: vue.ref('success'),
      error: vue.ref(null),
      refresh: async () => {},
    }),
    // 搜索结果页：真的执行 handler，从而能断言「空输入不发请求」。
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
    navigateTo: (target) => {
      state.navigateCalls.push(target)
      return Promise.resolve()
    },
    refreshNuxtData: () => Promise.resolve(),
  }
})

const auth = vi.hoisted(() => ({ authenticated: true }))

vi.mock('../composables/useBuyerAuth', async () => {
  const vue = await import('vue')
  return {
    useBuyerAuth: () => ({
      isAuthenticated: vue.ref(auth.authenticated),
      account: vue.ref({ id: 'buyer-1' }),
    }),
  }
})

import { useUiToast } from '../composables/useUiToast'
import MerchantPage from '../pages/merchants/[slug].vue'
import MerchantSearchPage from '../pages/merchants/index.vue'

const NuxtLinkStub = { name: 'NuxtLink', props: ['to'], template: '<a :href="to"><slot /></a>' }

function merchantPayload({ following = false, followers = 7, products } = {}) {
  return {
    merchant: {
      id: 'JYMDEMO0001',
      slug: 'demo-shop',
      name: 'Demo Shop',
      avatar: '',
      follower_count: followers,
      is_following: following,
      products: products || [
        {
          product_id: 'p1',
          offer_id: 'o1',
          name: 'Thing',
          image: '',
          price: '9.99',
          rating_average: '4.50',
          sold_amount: '8.3k+',
        },
      ],
    },
  }
}

async function mountPage(Component) {
  const Host = defineComponent({
    render: () => h(Suspense, null, { default: () => h(Component) }),
  })
  const wrapper = mount(Host, { global: { stubs: { NuxtLink: NuxtLinkStub } } })
  await flushPromises()
  return wrapper
}

async function settle() {
  await flushPromises()
  await Promise.resolve()
  await flushPromises()
}

let wrapper
let followHandler

beforeEach(() => {
  auth.authenticated = true
  state.navigateCalls = []
  state.fetchCalls = []
  state.detail = merchantPayload()
  state.route = { params: { slug: 'demo-shop' }, query: {}, path: '/merchants/demo-shop' }
  followHandler = (url, options) => ({
    follower_count: options.method === 'DELETE' ? 6 : 8,
    is_following: options.method !== 'DELETE',
  })
  globalThis.$fetch = vi.fn(async (url, options = {}) => {
    const method = options.method || 'GET'
    state.fetchCalls.push({ url: String(url), method })
    if (String(url) === '/api/v1/auth/buyer/session') return { csrf_token: 'csrf' }
    if (String(url).includes('/follow')) return followHandler(String(url), { ...options, method })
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

describe('C-14 商家页面【关注商家】', () => {
  it('商家名右侧有关注按钮；点击后按钮变【已关注】且关注数 +1', async () => {
    wrapper = await mountPage(MerchantPage)
    const nameRow = wrapper.get('.shop-header__name-row')
    expect(nameRow.get('h1').text()).toBe('Demo Shop')
    const button = nameRow.get('button')
    expect(button.text()).toBe('Follow shop')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('7')

    await button.trigger('click')
    await settle()

    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Following')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('8')
    const followCall = state.fetchCalls.find((call) => call.url.includes('/follow'))
    expect(followCall).toEqual({ url: '/api/v1/merchants/JYMDEMO0001/follow', method: 'POST' })
  })

  it('连续点击 5 次只 +1（请求期间 disabled，只发一次）', async () => {
    let release = null
    followHandler = () =>
      new Promise((resolve) => {
        release = () => resolve({ follower_count: 8, is_following: true })
      })
    wrapper = await mountPage(MerchantPage)
    const button = wrapper.get('[data-testid="merchant-follow"]')

    for (let i = 0; i < 5; i += 1) {
      await button.trigger('click')
      await Promise.resolve()
    }
    await flushPromises()
    expect(state.fetchCalls.filter((call) => call.url.includes('/follow'))).toHaveLength(1)
    expect(wrapper.get('[data-testid="merchant-follow"]').attributes('disabled')).toBeDefined()

    release()
    await settle()
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('8')
    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Following')
  })

  it('接口很快返回时连点 5 次也只发 1 次（400ms 保护窗）', async () => {
    wrapper = await mountPage(MerchantPage)
    const button = wrapper.get('[data-testid="merchant-follow"]')
    for (let i = 0; i < 5; i += 1) {
      await button.trigger('click')
      await settle()
    }
    expect(state.fetchCalls.filter((call) => call.url.endsWith('/follow'))).toHaveLength(1)
    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Following')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('8')
  })

  it('接口失败：回滚关注数与按钮状态并提示', async () => {
    followHandler = () => ({ error: { code: 'INTERNAL', message: 'boom' } })
    wrapper = await mountPage(MerchantPage)
    await wrapper.get('[data-testid="merchant-follow"]').trigger('click')
    await settle()

    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Follow shop')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('7')
    const toasts = useUiToast().toasts.value
    expect(toasts.at(-1).message).toBe('Could not update the follow status. Please try again.')
    expect(toasts.at(-1).type).toBe('error')
  })

  it('已关注时显示【已关注】，再点发 DELETE 且关注数 -1', async () => {
    state.detail = merchantPayload({ following: true, followers: 3 })
    wrapper = await mountPage(MerchantPage)
    const button = wrapper.get('[data-testid="merchant-follow"]')
    expect(button.text()).toBe('Following')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('3')

    await button.trigger('click')
    await settle()

    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Follow shop')
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('6')
    expect(state.fetchCalls.find((call) => call.url.includes('/follow')).method).toBe('DELETE')
  })

  it('取消关注到 0 时不会出现负数', async () => {
    state.detail = merchantPayload({ following: true, followers: 0 })
    followHandler = () => ({ follower_count: 0, is_following: false })
    wrapper = await mountPage(MerchantPage)
    await wrapper.get('[data-testid="merchant-follow"]').trigger('click')
    await settle()
    expect(wrapper.get('[data-testid="merchant-follower-count"]').text()).toBe('0')
  })

  it('未登录：跳登录并保留回跳地址，不发关注请求', async () => {
    auth.authenticated = false
    wrapper = await mountPage(MerchantPage)
    await wrapper.get('[data-testid="merchant-follow"]').trigger('click')
    await settle()

    expect(state.navigateCalls.at(-1)).toBe(
      '/auth/login?next=%2Fmerchants%2Fdemo-shop',
    )
    expect(state.fetchCalls.filter((call) => call.url.includes('/follow'))).toHaveLength(0)
    expect(wrapper.get('[data-testid="merchant-follow"]').text()).toBe('Follow shop')
  })
})

describe('C-16 商家页面商品卡销量/评价不留空白', () => {
  // 2026-12-03（批次5）：已售口径统一到 utils/saleLabel——缺值返回空串、整段不渲染
  // （不造假也不用 0 顶替），有值时与详情页逐字符相同（真实数据由 reroll_sold_counts 补库）。
  it('评分与销量都缺失时只显示「暂无评价」，不出现已售数字', async () => {
    state.detail = merchantPayload({
      products: [
        {
          product_id: 'p1',
          offer_id: 'o1',
          name: 'No stats',
          image: '',
          price: '1.00',
          rating_average: null,
          rating_count: 0,
          sold_amount: null,
        },
      ],
    })
    wrapper = await mountPage(MerchantPage)
    const meta = wrapper.get('[data-testid="merchant-product-meta"]')
    expect(meta.text()).toContain('No reviews yet')
    // 已售段整段不渲染：文案里没有 sold，也没有任何数字。
    expect(meta.text()).not.toContain('sold')
    expect(meta.find('.shop-product-card__sold').exists()).toBe(false)
    expect(meta.find('.shop-product-card__divider').exists()).toBe(false)
  })

  it('有展示口径的销量串原样展示（不当数字重排）', async () => {
    wrapper = await mountPage(MerchantPage)
    const meta = wrapper.get('[data-testid="merchant-product-meta"]')
    expect(meta.text()).toContain('★ 4.5')
    expect(meta.text()).toContain('8.3k+ sold')
  })
})

describe('C-13 搜商家结果页', () => {
  it('搜索态不再出现「"xxx"的搜索结果」文案，列表结构照旧', async () => {
    state.route = { params: {}, query: { q: 'HOMCOM' }, path: '/merchants' }
    wrapper = await mountPage(MerchantSearchPage)
    expect(wrapper.text()).not.toContain('Search results for')
    expect(wrapper.find('.merchant-search__filterbar').exists()).toBe(false)
    expect(wrapper.get('.merchant-search__title').text()).toBe('Shop search')
  })

  it('q 为空串（历史链接）：只显示输入提示，不发任何请求', async () => {
    state.route = { params: {}, query: { q: '' }, path: '/merchants' }
    wrapper = await mountPage(MerchantSearchPage)
    expect(state.fetchCalls).toHaveLength(0)
    expect(wrapper.text()).toContain('Enter a shop name or shop ID')
  })

  it('无 q 的目录页仍取目录数据（browse=1）', async () => {
    state.route = { params: {}, query: {}, path: '/merchants' }
    globalThis.$fetch = vi.fn(async (url) => {
      state.fetchCalls.push({ url: String(url), method: 'GET' })
      return { items: [{ id: 'JYM1', slug: 'demo', name: 'Demo Shop', followers_total: 1 }] }
    })
    wrapper = await mountPage(MerchantSearchPage)
    expect(state.fetchCalls.at(-1).url).toBe('/api/v1/merchants/search?browse=1')
  })
})
