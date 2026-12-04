import { mount, flushPromises } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { messages } from '../locales/messages'

// 登录页状态机（docs/17）：identifier → lookup → password / register。
// 组件只依赖三个 composable，测试把它们整体 mock，出网为零。
const route = vi.hoisted(() => ({ query: {} }))
const navigateTo = vi.hoisted(() => vi.fn())

vi.mock('#imports', () => ({
  navigateTo,
  useHead: vi.fn(),
  useRoute: () => ({ query: route.query }),
  // C03：登录页与 SupportChatLauncher 共享 useState 的 open 状态；测试里用可写
  // 普通对象代替（组件只读写 .value）。
  useState: (_key, initializer) => ({
    value: typeof initializer === 'function' ? initializer() : initializer,
  }),
  // 组件在 SSR 阶段 await 一次渠道拉取；测试里直接同步执行 handler。
  useAsyncData: async (_key, handler) => ({ data: await handler() }),
}))

const auth = vi.hoisted(() => ({
  isAuthenticated: { value: false },
  login: vi.fn(),
  registerEmail: vi.fn(),
  lookupIdentifier: vi.fn(),
  oauthProviders: { value: [] },
}))

vi.mock('../composables/useBuyerAuth', async () => {
  const { ref } = await import('vue')
  // isAuthenticated 必须是真 ref：组件对它做了 watch。
  auth.isAuthenticated = ref(false)
  return {
    useBuyerAuth: () => ({
      isAuthenticated: auth.isAuthenticated,
      login: auth.login,
      registerEmail: auth.registerEmail,
      lookupIdentifier: auth.lookupIdentifier,
      oauthProviders: auth.oauthProviders,
      loadOAuthProviders: async () => auth.oauthProviders.value,
    }),
  }
})

vi.mock('../composables/useLocale', async () => {
  const { ref } = await import('vue')
  return {
    useLocale: () => ({
      t: (key) => messages.en[key] ?? key,
      // C-02：AuthForm 用 locale 取 formCopy（7 语种密码/已注册文案）。
      locale: ref('en'),
      localeCode: ref('en-GB'),
      accountLocaleCode: ref(''),
      setLocale: vi.fn(),
    }),
  }
})

const setMarketLocale = vi.fn()
vi.mock('../composables/useMarketLocale', () => ({
  useMarketLocale: () => ({
    marketOption: { name: 'United Kingdom' },
    availableLocales: [{ code: 'en-GB', name: 'English' }],
    localeCode: 'en-GB',
    setMarketLocale,
  }),
}))

const AuthForm = (await import('../components/AuthForm.vue')).default

function mountForm(mode = 'login', providers = [], options = {}) {
  return mount(AuthForm, {
    props: { mode, providers },
    ...options,
    // 批次 CA：登录页新增 <NuxtLink> 注册入口；测试里用轻量 stub 保持输出干净。
    global: {
      stubs: {
        NuxtLink: { props: ['to'], template: '<a :href="to"><slot /></a>' },
      },
      ...(options.global || {}),
    },
  })
}

async function submitIdentifier(wrapper, value = 'buyer@example.test') {
  await wrapper.find('#auth-identifier').setValue(value)
  // 2026-11-29：登录/注册不再用 <form> 提交（避免 Chrome 保存密码气泡），
  // 改为按钮 @click；测试同步改为点击 .auth-submit。
  await wrapper.find('.auth-submit').trigger('click')
  await flushPromises()
}

describe('AuthForm email-first', () => {
  beforeEach(() => {
    auth.isAuthenticated.value = false
    auth.oauthProviders.value = []
    auth.login.mockReset()
    auth.registerEmail.mockReset()
    auth.lookupIdentifier.mockReset()
    route.query = {}
  })

  it('opens on the identifier step without promo banner and with a register entry', () => {
    const wrapper = mountForm()

    expect(wrapper.find('#auth-identifier').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('Welcome Offers')
    expect(wrapper.text()).toContain('Create an account')
    expect(wrapper.text()).toContain('Continue')
    expect(wrapper.findAll('[data-testid="oauth-button"]')).toHaveLength(0)
    // 真站没有忘记密码入口
    expect(wrapper.text()).not.toContain('Forgot')
  })

  // 2026-12-04：购物端「切换语言 = 整页刷新」，但登录页下拉必须传 reload:false——
  // 这里没有商品数据，刷新只会丢掉用户已输入的账号/密码；也因为不刷新，登录后
  // 对齐账号语言才不会被刷新循环干扰。
  it('passes reload:false from the login page language dropdown', async () => {
    setMarketLocale.mockClear()
    const wrapper = mountForm('login', [
      { provider: 'google', enabled: true, start_url: '/api/v1/auth/buyer/oauth/google/start' },
    ])

    await wrapper.find('#auth-region-select').trigger('change')

    expect(setMarketLocale).toHaveBeenCalledWith('en-GB', { reload: false })
  })

  it('goes to the password step when the identifier exists', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: true })
    const wrapper = mountForm()

    await submitIdentifier(wrapper)

    expect(auth.lookupIdentifier).toHaveBeenCalledWith('buyer@example.test')
    expect(wrapper.find('#auth-password').exists()).toBe(true)
    const pwd = wrapper.find('#auth-password')
    // 2026-12-02（问题 2）：密码框改用 ui/PasswordField —— 默认密文 + 小眼睛切换。
    // 2026-12-03（铁律）：密文不再靠 type="password"，改 text + 遮罩类，
    // 浏览器侧就不会把它当凭证字段（不回填、不弹"保存密码"）。
    expect(pwd.attributes('type')).toBe('text')
    expect(pwd.attributes('data-role')).toBe('password')
    expect(pwd.attributes('autocomplete')).toBe('off')
    expect(pwd.classes()).toContain('pwd-field__input--masked')
    // 点小眼睛 → 明文；再点 → 回到密文（切换只改遮罩，不动已输入内容）。
    await wrapper.find('[data-testid="pwd-eye"]').trigger('click')
    expect(wrapper.find('#auth-password').classes()).not.toContain('pwd-field__input--masked')
    expect(wrapper.find('#auth-password').element.value).toBe('')
    await wrapper.find('[data-testid="pwd-eye"]').trigger('click')
    expect(wrapper.find('#auth-password').classes()).toContain('pwd-field__input--masked')
    // name 由 plugins/no-autofill.client.js 在客户端补随机值，SSR 模板不输出。
    expect(wrapper.find('#auth-locked-identifier').attributes('readonly')).toBeDefined()
    expect(wrapper.text()).toContain('Sign in')
  })

  it('goes to the create-account step when the email is unknown', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: false })
    const wrapper = mountForm()

    await submitIdentifier(wrapper)

    expect(wrapper.text()).toContain('Create your Joybuy account')
    expect(wrapper.find('#auth-register-email').exists()).toBe(true)
    expect(wrapper.find('#auth-register-password').exists()).toBe(true)
    const pwd = wrapper.find('#auth-register-password')
    expect(pwd.attributes('type')).toBe('text')
    expect(pwd.attributes('data-role')).toBe('password')
    expect(pwd.attributes('autocomplete')).toBe('off')
    await wrapper.find('[data-testid="pwd-eye"]').trigger('click')
    expect(wrapper.find('#auth-register-password').classes()).not.toContain(
      'pwd-field__input--masked',
    )
    expect(wrapper.text()).toContain('Create account')
  })

  it('asks the user to sign in with the email when it is already registered', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: false })
    auth.registerEmail.mockResolvedValue({
      error: { code: 'BUYER_ACCOUNT_EXISTS', message: 'already registered' },
    })
    const wrapper = mountForm()

    await submitIdentifier(wrapper, 'taken@example.test')
    await wrapper.find('#auth-register-password').setValue('Passw0rd!')
    await wrapper.find('[data-testid="auth-submit-register"]').trigger('click')
    await flushPromises()

    // 提示文案（en 语种）与右侧【去登录】。
    expect(wrapper.find('[data-testid="auth-register-error"]').text()).toContain(
      'This email is already registered',
    )
    const goSignIn = wrapper.find('[data-testid="auth-go-signin"]')
    expect(goSignIn.exists()).toBe(true)
    expect(goSignIn.text()).toBe('Sign in')

    navigateTo.mockClear()
    await goSignIn.trigger('click')
    // 跳登录页并带上该邮箱（登录页据此回填 + 光标进密码框）。
    expect(navigateTo).toHaveBeenCalledWith({
      path: '/auth/login',
      query: { email: 'taken@example.test' },
    })
  })

  it('prefills the email from ?email= and lands on the password step', async () => {
    route.query = { email: 'back@example.test' }
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: true })
    // focus() 只对真实挂在文档上的元素生效，所以这里 attachTo。
    const host = document.createElement('div')
    document.body.appendChild(host)
    const wrapper = mountForm('login', [], { attachTo: host })

    await flushPromises()

    expect(auth.lookupIdentifier).toHaveBeenCalledWith('back@example.test')
    expect(wrapper.find('#auth-password').exists()).toBe(true)
    expect(wrapper.find('#auth-locked-identifier').element.value).toBe('back@example.test')
    // 光标已在密码框（用户只需输密码）。
    expect(document.activeElement?.id).toBe('auth-password')
    wrapper.unmount()
    host.remove()
  })

  it('refuses an unregistered mobile number with a pointer to email signup', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'PHONE', exists: false })
    const wrapper = mountForm()

    await submitIdentifier(wrapper, '+447700900123')

    expect(wrapper.find('#auth-register-email').exists()).toBe(false)
    expect(wrapper.text()).toContain('This mobile number is not registered')
  })

  it('renders only providers whose credentials are configured', () => {
    route.query = { next: '/cart' }
    const wrapper = mountForm('login', [
      { provider: 'google', enabled: true, start_url: '/api/v1/auth/buyer/oauth/google/start' },
      {
        provider: 'facebook',
        enabled: false,
        start_url: '/api/v1/auth/buyer/oauth/facebook/start',
      },
    ])

    const buttons = wrapper.findAll('[data-testid="oauth-button"]')
    // Facebook 凭据未配置时按钮整条隐藏；填上凭据（enabled=true）后会自动出现
    expect(buttons).toHaveLength(1)
    expect(buttons[0].text()).toContain('Continue with Google')
    expect(wrapper.text()).not.toContain('Continue with Facebook')
    expect(buttons[0].attributes('href')).toBe('/api/v1/auth/buyer/oauth/google/start?next=%2Fcart')
  })

  it('renders both buttons when both providers are configured', () => {
    const wrapper = mountForm('login', [
      { provider: 'google', enabled: true, start_url: '/api/v1/auth/buyer/oauth/google/start' },
      { provider: 'facebook', enabled: true, start_url: '/api/v1/auth/buyer/oauth/facebook/start' },
    ])

    const buttons = wrapper.findAll('[data-testid="oauth-button"]')
    expect(buttons).toHaveLength(2)
    expect(buttons[1].text()).toContain('Continue with Facebook')
  })

  it('shows the language name (not the country) below the social buttons', () => {
    const wrapper = mountForm('login', [
      { provider: 'google', enabled: true, start_url: '/api/v1/auth/buyer/oauth/google/start' },
    ])

    const region = wrapper.find('.auth-region')
    expect(region.text()).toContain('English')
    expect(region.text()).not.toContain('United Kingdom')
    expect(region.find('svg.auth-region__flag').exists()).toBe(false)
  })

  it('starts directly on the create-account step for /auth/register', () => {
    const wrapper = mountForm('register')

    expect(wrapper.find('#auth-register-email').exists()).toBe(true)
    // 直达注册页的邮箱是可编辑的（不是从 lookup 带过来的锁定值）
    expect(wrapper.find('#auth-register-email').attributes('readonly')).toBeUndefined()
  })

  it('maps an oauth_error from the callback into an inline alert', () => {
    route.query = { oauth_error: 'disabled' }
    const wrapper = mountForm()

    expect(wrapper.find('[role="alert"]').text()).toContain('disabled')
  })
})

// 2026-12-03（用户铁律：登录/注册不要让浏览器缓存或记住账号密码）。
// 验收口径全部落在 DOM 上：能断言的属性 + 表单级 off + 无 type="password"。
describe('AuthForm 无痕化（不缓存 / 不记住 / 不弹保存密码）', () => {
  it('renders the identifier step as a non-remembering form', () => {
    const wrapper = mountForm()
    const form = wrapper.get('[data-testid="auth-form-identifier"]')
    expect(form.element.tagName).toBe('FORM')
    expect(form.attributes('autocomplete')).toBe('off')
    const input = wrapper.get('#auth-identifier')
    expect(input.attributes('autocomplete')).toBe('off')
    expect(input.attributes('autocapitalize')).toBe('off')
    expect(input.attributes('autocorrect')).toBe('off')
    expect(input.attributes('spellcheck')).toBe('false')
    // 随机 name 由客户端插件补，SSR 不带（否则 Chrome 按 name 命中表单历史）。
    expect(input.attributes('name')).toBeUndefined()
  })

  it('keeps the password step attribute-clean and free of type="password"', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: true })
    const wrapper = mountForm()

    await submitIdentifier(wrapper)

    const form = wrapper.get('[data-testid="auth-form-password"]')
    expect(form.attributes('autocomplete')).toBe('off')
    const locked = wrapper.get('#auth-locked-identifier')
    expect(locked.attributes('autocomplete')).toBe('off')
    expect(locked.attributes('spellcheck')).toBe('false')
    const pwd = wrapper.get('#auth-password')
    expect(pwd.attributes('type')).toBe('text')
    expect(pwd.attributes('autocomplete')).toBe('off')
    expect(wrapper.html()).not.toContain('type="password"')
  })

  it('keeps the register step attribute-clean and free of type="password"', async () => {
    auth.lookupIdentifier.mockResolvedValue({ kind: 'EMAIL', exists: false })
    const wrapper = mountForm()

    await submitIdentifier(wrapper)

    const form = wrapper.get('[data-testid="auth-form-register"]')
    expect(form.attributes('autocomplete')).toBe('off')
    const email = wrapper.get('#auth-register-email')
    expect(email.attributes('autocomplete')).toBe('off')
    expect(email.attributes('autocapitalize')).toBe('off')
    expect(email.attributes('autocorrect')).toBe('off')
    expect(email.attributes('spellcheck')).toBe('false')
    expect(wrapper.get('#auth-register-password').attributes('autocomplete')).toBe('off')
    expect(wrapper.html()).not.toContain('type="password"')
  })
})
