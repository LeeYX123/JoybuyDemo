import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// 迭代05 C2-01：设置登录密码弹窗——双路径兼容（auth/buyer 优先，404/405 回落
// account）、强度规则与错误文案、成功后翻转 has_password。
const authState = vi.hoisted(() => ({
  refresh: vi.fn(async () => {}),
  markPasswordSet: vi.fn(),
  account: { value: { email: 'buyer@example.com', display_name: 'user4323txlb' } },
}))

vi.mock('../composables/useBuyerAuth', () => ({
  useBuyerAuth: () => ({
    refresh: authState.refresh,
    markPasswordSet: authState.markPasswordSet,
    account: authState.account,
  }),
}))

import ChangePasswordModal from '../components/account/ChangePasswordModal.vue'

let wrapper
let requests

const responses = {}
let fetchMock

function mountModal(props = {}) {
  wrapper = mount(ChangePasswordModal, {
    props: { open: true, mode: 'set', ...props },
    attachTo: document.body,
    // Teleport 关掉，弹窗内容留在 wrapper 内便于断言（组件本身在 body 里也能跑）。
    global: { stubs: { Teleport: true } },
  })
  return wrapper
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
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  delete globalThis.$fetch
})

async function fill(password = 'Str0ngPass1', confirm = password) {
  const inputs = wrapper.findAll('input[data-role="password"]')
  await inputs[0].setValue(password)
  await inputs[1].setValue(confirm)
}

const SET_PRIMARY = '/api/v1/auth/buyer/set-password'
const SET_FALLBACK = '/api/v1/account/set-password'

describe('ChangePasswordModal set mode (C2-01)', () => {
  it('renders no old-password field and posts to the primary path first', async () => {
    responses[SET_PRIMARY] = { account: { email: 'buyer@example.com' }, password_set: true }
    mountModal()

    expect(wrapper.find('[data-testid="pwd-old"]').exists()).toBe(false)
    await fill()
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await flushPromises()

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
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await flushPromises()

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
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await flushPromises()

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
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await flushPromises()

    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(0)
    expect(wrapper.find('[data-testid="pwd-error"]').exists()).toBe(true)
  })

  it('reports an error when both set-password routes are missing', async () => {
    responses[SET_PRIMARY] = { detail: 'Not found.' }
    responses[SET_FALLBACK] = { detail: 'Not found.' }
    mountModal()

    await fill()
    await wrapper.find('[data-testid="pwd-save"]').trigger('click')
    await flushPromises()

    expect(wrapper.emitted('success')).toBeFalsy()
    expect(wrapper.find('[data-testid="pwd-error"]').text()).toBe(
      'Could not change the password. Please try again.',
    )
  })
})
