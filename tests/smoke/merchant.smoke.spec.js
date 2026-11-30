// SMK-M: merchant console smoke checks (read-only).
//
// The merchant console has no login page of its own: a merchant owner enters
// through the storefront ("切换商家端" -> POST /api/v1/account/merchant-console-session)
// and the session gate in merchant-web/src/folio/boot.js redirects anonymous
// visitors back to the mall. Therefore M01/M02 are HTTP-level checks (no
// browser navigation) and M04 logs in through the real buyer -> console flow.
import { expect, test } from '@playwright/test'

import {
  SMOKE_URLS,
  WWW_ORIGIN,
  csrfHeaders,
  expectStatus,
  getCsrfToken,
  getJson,
  readJson,
  url,
} from './helpers.js'

const MERCHANT = SMOKE_URLS.merchant
const WWW = SMOKE_URLS.www

function expectHtmlShell(response, body, label) {
  const contentType = response.headers()['content-type'] || ''
  expect(
    contentType,
    `${label}: ${response.url()} content-type "${contentType}" is not HTML`,
  ).toContain('text/html')
  expect(
    body.includes('id="app"'),
    `${label}: ${response.url()} does not contain the SPA root id="app" (first 200 chars: ${body.slice(0, 200)})`,
  ).toBe(true)
}

test.describe('merchant smoke (SMK-M)', () => {
  test('M01 merchant console entry returns 200 with an HTML shell', async ({ request }) => {
    const target = url(MERCHANT, '/')
    const response = await request.get(target, { failOnStatusCode: false })
    await expectStatus(response, [200], 'M01 merchant entry')
    const body = await response.text()
    expectHtmlShell(response, body, 'M01 merchant entry')
    expect(
      /<title>[^<]*(商家端|Merchant)/i.test(body),
      `M01: ${target} does not carry the merchant-console title (first 200 chars: ${body.slice(0, 200)})`,
    ).toBe(true)
  })

  test('M02 merchant SPA routes fall back to 200 instead of 404', async ({ request }) => {
    for (const path of ['/orders', '/wallet', '/activities']) {
      const target = url(MERCHANT, path)
      const response = await request.get(target, { failOnStatusCode: false })
      await expectStatus(response, [200], `M02 merchant route ${path}`)
      const body = await response.text()
      expectHtmlShell(response, body, `M02 merchant route ${path}`)
    }
  })

  test('M03 /api/v1/merchant/session answers JSON (never 5xx)', async ({ request }) => {
    const target = url(MERCHANT, '/api/v1/merchant/session')
    const response = await request.get(target, { failOnStatusCode: false })
    const status = await expectStatus(response, [200, 401, 403], 'M03 merchant session')
    const body = await readJson(response, `M03 merchant session (HTTP ${status})`)
    if (status === 200) {
      expect(
        body.authenticated,
        `M03: anonymous merchant session at ${target} must report authenticated=false, got ${JSON.stringify(body).slice(0, 200)}`,
      ).toBe(false)
    }
  })

  test('M04 authenticated merchant endpoints return expected JSON (requires env)', async ({
    request,
  }) => {
    const email = (process.env.SMOKE_STAFF_EMAIL || '').trim()
    const password = process.env.SMOKE_STAFF_PASSWORD || ''
    test.skip(
      !email || !password,
      'SMOKE_STAFF_EMAIL / SMOKE_STAFF_PASSWORD not set; M04 is optional',
    )

    // Merchant owner staff password == buyer password at approval time
    // (merchant_ops/views_shop_application.py), so the buyer login below is the
    // real console-entry flow even though it is not a /merchant/login endpoint.
    const csrf = await getCsrfToken(
      request,
      url(WWW, '/api/v1/auth/buyer/session'),
      'M04 buyer session',
    )
    const login = await request.post(url(WWW, '/api/v1/auth/buyer/login'), {
      data: { identifier: email, password },
      headers: { ...csrfHeaders(WWW_ORIGIN), 'X-CSRFToken': csrf },
      failOnStatusCode: false,
    })
    await expectStatus(login, [200], `M04 buyer login for ${email}`)

    const refreshed = await getJson(
      request,
      url(WWW, '/api/v1/auth/buyer/session'),
      'M04 buyer session after login',
    )
    const consoleSession = await request.post(
      url(WWW, '/api/v1/account/merchant-console-session'),
      {
        headers: {
          ...csrfHeaders(WWW_ORIGIN),
          'X-CSRFToken': refreshed.body.csrf_token || '',
        },
        failOnStatusCode: false,
      },
    )
    await expectStatus(consoleSession, [200], 'M04 merchant console session')

    const checks = [
      ['/api/v1/merchant/overview', ['merchant', 'stats']],
      ['/api/v1/merchant/listings', ['items']],
      ['/api/v1/merchant/orders', ['items']],
      ['/api/v1/merchant/wallet', ['balance', 'totals']],
    ]
    for (const [path, keys] of checks) {
      const target = url(MERCHANT, path)
      const response = await request.get(target, { failOnStatusCode: false })
      await expectStatus(response, [200], `M04 ${path}`)
      const body = await readJson(response, `M04 ${path}`)
      for (const key of keys) {
        expect(
          Object.prototype.hasOwnProperty.call(body, key),
          `M04: ${target} JSON is missing "${key}" (keys: ${Object.keys(body).join(', ')})`,
        ).toBe(true)
      }
    }
  })
})
