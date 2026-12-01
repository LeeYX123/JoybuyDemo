import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// 迭代05 C2-01 + 迭代07 C-08 / C-10：
//  * 设置/修改密码弹窗（双路径兼容 auth/buyer 优先、404/405 回落 account）；
//  * 密码规则 8–30 位、不限字符、空格提交前剔除（utils/password.js）；
//  * 成功后清空登录态（logout）并跳 /auth/login。
const authState = vi.hoisted(() => ({
  refresh: vi.fn(async () => {}),
  markPasswordSet: vi.fn(),
  logout: vi.fn(async () => {}),
  account: { value: { email: 'buyer@example.com', display_name: 'user4323txlb' } },
}))

vi.mock('../composables/useBuyerAuth', () => ({
  useBuyerAuth: () => ({
    refresh: authState.refresh,
    markPasswordSet: authState.markPasswordSet,
    logout: authState.logout,
    account: authState.account,
  }),
}))

import { stubCalls } from './nuxt-imports-stub'
import ChangePasswordModal from '../components/account/ChangePasswordModal.vue'

let wrapper
let requests

const responses = {}
let fetchMock

function mountModal(props = {}) {
  wrapper = mount(ChangePasswordModal, {
    props: { open: true, mode: 'set', ...props },
    attachTo: document.body,
    // Teleport 关掉，弹窗内容留在 wrapper 内便于断言。
    // 注：happy-dom 下 Teleport 桩内的子组件 v-model 只会回调第一个子组件，
    // 所以表单输入统一走 setupState（与真实浏览器行为等价，见 PasswordField 用例）。
    global: { stubs: { Teleport: true } },
  })
  return wrapper
}

/** 填表：直接写组件状态，绕开 Teleport 桩的 happy-dom 限制。 */
async function fill(password = 'Str0ngPass1', confirm = password, old = '') {
  const state = wrapper.vm.$.setupState
  if (old) state.oldPassword = old
  state.newPassword = password
  state.confirmPassword = confirm
  await nextTick()
}

async function clickSave() {
  await wrapper.find('[data-testid="pwd-save"]').trigger('click')
  await new Promise((resolve) => setTimeout(resolve, 0))
}

beforeEach(() => {
  requests = []
  Object.keys(responses).forEach((key) => delete responses[key])
  responses['/api/v1/auth/buyer/session'] = { csrf_token: 'csrf-token' }
  fetchMock = vi.fn(async (url, options = {}) => {
    requests.push({ url, method: options.method || 'GET', body: options.body })
    if (Object.prototype.hasOwnProperty.call(responses, url)) return responses[url]
    throw new Error(`unexpected request: ${url}`)
  })
  globalThis.$fetch = fetchMock
  authState.refresh.mockClear()
  authState.markPasswordSet.mockClear()
  authState.logout.mockClear()
  stubCalls.length = 0
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  delete globalThis.$fetch
  vi.useRealTimers()
})

const SET_PRIMARY = '/api/v1/auth/buyer/set-password'
const SET_FALLBACK = '/api/v1/account/set-password'

describe('ChangePasswordModal set mode (C2-01)', () => {
  it('renders no old-password field and posts to the primary path first', async () => {
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    expect(wrapper.find('[data-testid="pwd-old"]').exists()).toBe(false)
    await fill()
    await clickSave()

    const posted = requests.filter((call) => call.method === 'POST')
    expect(posted).toHaveLength(1)
    expect(posted[0].url).toBe(SET_PRIMARY)
    expect(posted[0].body).toEqual({
      new_password: 'Str0ngPass1',
      confirm_password: 'Str0ngPass1',
    })
    expect(authState.markPasswordSet).toHaveBeenCalled()
    expect(wrapper.emitted('success')).toBeTruthy()
  })

  it('falls back to account/set-password only when the primary route is missing', async () => {
    responses[SET_PRIMARY] = { error: { code: 'NOT_FOUND', message: 'Not found.' } }
    responses[SET_FALLBACK] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    await fill()
    await clickSave()

    const posted = requests.filter((call) => call.method === 'POST').map((call) => call.url)
    expect(posted).toEqual([SET_PRIMARY, SET_FALLBACK])
    expect(wrapper.emitted('success')).toBeTruthy()
  })

  it('shows the "same as email/account" error from the API without retrying the fallback', async () => {
    responses[SET_PRIMARY] = {
      error: { code: 'PASSWORD_SAME_AS_ACCOUNT', message: 'same' },
    }
    mountModal()

    await fill('Str0ngPass1')
    await clickSave()

    const posted = requests.filter((call) => call.method === 'POST').map((call) => call.url)
    expect(posted).toEqual([SET_PRIMARY])
    expect(wrapper.find('[data-testid="pwd-error"]').text()).toBe(
      'The new password cannot be the same as your email or account name.',
    )
    expect(wrapper.emitted('success')).toBeFalsy()
  })

  it('rejects a password identical to the account email before calling the API', async () => {
    mountModal()
    await fill('buyer@example.com')
    await clickSave()

    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(0)
    expect(wrapper.find('[data-testid="pwd-error"]').exists()).toBe(true)
  })

  it('reports an error when both set-password routes are missing', async () => {
    responses[SET_PRIMARY] = { detail: 'Not found.' }
    responses[SET_FALLBACK] = { detail: 'Not found.' }
    mountModal()

    await fill()
    await clickSave()

    expect(wrapper.emitted('success')).toBeFalsy()
    expect(wrapper.find('[data-testid="pwd-error"]').text()).toBe(
      'Could not change the password. Please try again.',
    )
  })
})

describe('ChangePasswordModal password rule (C-08)', () => {
  it('strips every space before validating and submitting', async () => {
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    await fill('abc 12345', 'abc 123 45')
    await clickSave()

    const posted = requests.filter((call) => call.method === 'POST')
    expect(posted).toHaveLength(1)
    expect(posted[0].body).toEqual({
      new_password: 'abc12345',
      confirm_password: 'abc12345',
    })
    expect(wrapper.emitted('success')).toBeTruthy()
  })

  it('accepts pure digits and pure special characters', async () => {
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }

    mountModal()
    await fill('12345678')
    await clickSave()
    expect(wrapper.emitted('success')).toBeTruthy()

    wrapper.unmount()
    mountModal()
    await fill('!!!!!!!!')
    await clickSave()
    expect(wrapper.emitted('success')).toBeTruthy()
  })

  it('rejects 7 characters and accepts exactly 8 and 30', async () => {
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    await fill('1234567')
    await clickSave()
    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(0)
    expect(wrapper.find('[data-testid="pwd-error"]').text()).toBe(
      'The new password must be at least 8 characters.',
    )

    await fill('a'.repeat(30))
    await clickSave()
    expect(wrapper.emitted('success')).toBeTruthy()
  })

  it('rejects 31 characters with a length-specific message', async () => {
    mountModal()

    await fill('a'.repeat(31))
    await clickSave()

    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(0)
    expect(wrapper.find('[data-testid="pwd-error"]').text()).toBe(
      'The password cannot be longer than 30 characters.',
    )
  })
})

describe('ChangePasswordModal sign-out after success (C-10)', () => {
  it('clears the session and goes to /auth/login once the success toast is shown', async () => {
    vi.useFakeTimers()
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    await fill()
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await vi.advanceTimersByTimeAsync(0)

    expect(wrapper.emitted('success')).toBeTruthy()
    expect(authState.logout).not.toHaveBeenCalled()

    await vi.advanceTimersByTimeAsync(1300)

    expect(authState.logout).toHaveBeenCalledTimes(1)
    const navigations = stubCalls.filter((call) => call.name === 'navigateTo')
    expect(navigations.at(-1)?.args[0]).toBe('/auth/login')
  })
})
