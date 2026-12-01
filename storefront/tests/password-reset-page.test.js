import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { NuxtLink } from './nuxt-components-stub'
import { stubCalls } from './nuxt-imports-stub'
import ResetPasswordPage from '../pages/auth/forgot-password.vue'

// 迭代文档07 C-08「重置密码」：两步式（邮箱 → 发 6 位验证码 → 用码重置）。
// 契约见后端 accounts_buyers/urls.py + BuyerPasswordReset(Request)View。
const REQUEST_URL = '/api/v1/auth/buyer/password/reset/request'
const RESET_URL = '/api/v1/auth/buyer/password/reset'
const SESSION_URL = '/api/v1/auth/buyer/session'

let wrapper
let requests
let responses

function mountPage() {
  wrapper = mount(ResetPasswordPage, {
    attachTo: document.body,
    global: { components: { NuxtLink } },
  })
  return wrapper
}

async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0))
}

function field(selector) {
  return wrapper.find(selector)
}

async function typeEmail(value) {
  await field('[data-testid="reset-email"]').setValue(value)
}

/** 走完第一步：填邮箱 → 发码（默认后端回 200 `{status:'accepted'}`）。 */
async function goToStepTwo(email = 'buyer@example.com') {
  await typeEmail(email)
  await field('[data-testid="reset-send-code"]').trigger('click')
  await flush()
}

beforeEach(() => {
  requests = []
  responses = { [SESSION_URL]: { csrf_token: 'csrf-token' } }
  globalThis.$fetch = vi.fn(async (url, options = {}) => {
    requests.push({ url, method: options.method || 'GET', body: options.body })
    if (Object.prototype.hasOwnProperty.call(responses, url)) return responses[url]
    throw new Error(`unexpected request: ${url}`)
  })
  stubCalls.length = 0
})

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  delete globalThis.$fetch
})

describe('reset password page (C-08 两步式)', () => {
  it('starts on the email step and only shows the code form after a successful send', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    mountPage()

    expect(field('[data-testid="reset-email"]').exists()).toBe(true)
    expect(field('[data-testid="reset-code"]').exists()).toBe(false)
    expect(field('[data-testid="reset-submit"]').exists()).toBe(false)

    await goToStepTwo()

    const posted = requests.filter((call) => call.method === 'POST')
    expect(posted).toHaveLength(1)
    expect(posted[0].url).toBe(REQUEST_URL)
    expect(posted[0].body).toEqual({ email: 'buyer@example.com' })
    expect(field('[data-testid="reset-code"]').exists()).toBe(true)
    expect(field('[data-testid="reset-new"]').exists()).toBe(true)
    expect(field('[data-testid="reset-code-sent"]').text()).toBe(
      'If this email is registered, a code has been sent. Please check your inbox.',
    )
  })

  it('keeps the code field empty in production builds (test_code is not relied on)', async () => {
    // 后端生产环境不返回 test_code；即使返回也不回填（import.meta.dev 为假）。
    responses[REQUEST_URL] = { status: 'accepted', test_code: '123456' }
    mountPage()
    await goToStepTwo()

    expect(field('[data-testid="reset-code"]').element.value).toBe('')
  })

  it('disables the resend button for 60s so a double click only sends one code', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    mountPage()
    await goToStepTwo()

    const resend = field('[data-testid="reset-resend"]')
    expect(resend.attributes('disabled')).toBeDefined()
    expect(resend.text()).toContain('Resend in 60s')

    await resend.trigger('click')
    await flush()
    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(1)
  })

  it('rejects an invalid email before requesting a code', async () => {
    mountPage()
    await typeEmail('not-an-email')
    await field('[data-testid="reset-send-code"]').trigger('click')
    await flush()

    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(0)
    expect(field('[data-testid="reset-email-error"]').text()).toBe(
      'Please enter a valid email address.',
    )
    expect(field('[data-testid="reset-code"]').exists()).toBe(false)
  })

  it('surfaces the send-rate limit instead of moving to step two', async () => {
    responses[REQUEST_URL] = {
      error: { code: 'VERIFICATION_CODE_RATE_LIMITED', message: 'slow down' },
    }
    mountPage()
    await goToStepTwo()

    expect(field('[data-testid="reset-form-error"]').text()).toBe(
      'Too many requests. Please try again later.',
    )
    expect(field('[data-testid="reset-code"]').exists()).toBe(false)
  })

  it('can go back to the email step and clears the typed code', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    mountPage()
    await goToStepTwo()
    await field('[data-testid="reset-code"]').setValue('123456')

    await field('[data-testid="reset-change-email"]').trigger('click')

    expect(field('[data-testid="reset-email"]').element.value).toBe('buyer@example.com')
    expect(field('[data-testid="reset-code"]').exists()).toBe(false)

    // 60s 冷却未过：再点发码不会重发（跨步骤同样去重）。
    await field('[data-testid="reset-send-code"]').trigger('click')
    await flush()
    expect(requests.filter((call) => call.url === REQUEST_URL)).toHaveLength(1)
    expect(field('[data-testid="reset-code"]').exists()).toBe(false)
  })

  it('requires a 6-digit code before submitting', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    mountPage()
    await goToStepTwo()
    await field('[data-testid="reset-code"]').setValue('12')
    await field('[data-testid="reset-new"]').setValue('abcdefgh')
    await field('[data-testid="reset-confirm"]').setValue('abcdefgh')
    await field('[data-testid="reset-submit"]').trigger('click')
    await flush()

    expect(field('[data-testid="reset-code-error"]').text()).toBe('Enter the 6-digit code.')
    // 只有第一步发码那一次 POST，重置请求没有发出。
    expect(requests.filter((call) => call.method === 'POST')).toHaveLength(1)
  })

  it('posts email + code + space-free password and goes to the login page', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    responses[RESET_URL] = { status: 'password_reset', revoked_sessions: 2 }
    mountPage()

    await goToStepTwo(' buyer@example.com ')
    await field('[data-testid="reset-code"]').setValue('123456')
    await field('[data-testid="reset-new"]').setValue('abc 12345')
    await field('[data-testid="reset-confirm"]').setValue('abc12345')
    await field('[data-testid="reset-submit"]').trigger('click')
    await flush()

    const resetCalls = requests.filter((call) => call.url === RESET_URL)
    expect(resetCalls).toHaveLength(1)
    expect(resetCalls[0].body).toEqual({
      email: 'buyer@example.com',
      code: '123456',
      new_password: 'abc12345',
      confirm_password: 'abc12345',
    })
    // 成功后顺手刷新本地会话（后端已吊销全部旧会话），再跳登录页。
    expect(requests.some((call) => call.url === SESSION_URL && call.method === 'GET')).toBe(true)
    const navigations = stubCalls.filter((call) => call.name === 'navigateTo')
    expect(navigations.at(-1)?.args[0]).toBe('/auth/login')
  })

  it('maps verification-code errors to targeted messages without navigating', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    responses[RESET_URL] = {
      error: { code: 'VERIFICATION_CODE_EXPIRED', message: 'expired' },
    }
    mountPage()
    await goToStepTwo()
    await field('[data-testid="reset-code"]').setValue('999999')
    await field('[data-testid="reset-new"]').setValue('abcdefgh')
    await field('[data-testid="reset-confirm"]').setValue('abcdefgh')
    await field('[data-testid="reset-submit"]').trigger('click')
    await flush()

    expect(field('[data-testid="reset-code-error"]').text()).toBe(
      'The code has expired. Request a new one.',
    )
    expect(stubCalls.filter((call) => call.name === 'navigateTo')).toHaveLength(0)
  })

  it('maps password-policy errors to the password field', async () => {
    responses[REQUEST_URL] = { status: 'accepted' }
    responses[RESET_URL] = { error: { code: 'PASSWORD_TOO_LONG', message: 'too long' } }
    mountPage()
    await goToStepTwo()
    await field('[data-testid="reset-code"]').setValue('123456')
    await field('[data-testid="reset-new"]').setValue('a'.repeat(30))
    await field('[data-testid="reset-confirm"]').setValue('a'.repeat(30))
    await field('[data-testid="reset-submit"]').trigger('click')
    await flush()

    expect(field('[data-testid="reset-error"]').text()).toBe(
      'The password cannot be longer than 30 characters.',
    )
  })
})
