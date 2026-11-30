// SMK-A: platform admin smoke checks (anonymous unless env credentials set).
//
// The admin console lives under a deploy-only base path (/admin18vm6u4b83sf/);
// asset/script URLs are read from the served index.html instead of being
// hardcoded, so the same spec works for the production build and for a local
// Vite dev server (which has no --base prefix).
import { expect, test } from '@playwright/test'

import {
  ADMIN_BASE_PATH,
  ADMIN_ORIGIN,
  SMOKE_URLS,
  csrfHeaders,
  extractIconHref,
  extractScriptSources,
  expectStatus,
  getCsrfToken,
  readJson,
} from './helpers.js'

const ADMIN = SMOKE_URLS.admin

test.describe('admin smoke (SMK-A)', () => {
  test('A01 admin login page renders a password field', async ({ page }) => {
    const response = await page.goto(ADMIN, { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'A01 admin entry')

    await expect(
      page.locator('input[type="password"]').first(),
      `A01: admin login form did not render input[type=password] at ${page.url()}`,
    ).toBeVisible({ timeout: 15_000 })
  })

  test('A02 every admin bundle script is served as JavaScript', async ({ request }) => {
    const response = await request.get(ADMIN, { failOnStatusCode: false })
    await expectStatus(response, [200], 'A02 admin index')
    const html = await response.text()

    const sources = extractScriptSources(html)
    // Production: /admin18vm6u4b83sf/assets/*.js. Dev: /src/main.js, /@vite/client.
    let scripts = sources.filter((src) => src.startsWith(`${ADMIN_BASE_PATH}assets/`))
    if (scripts.length === 0) scripts = sources
    expect(
      scripts.length,
      `A02: ${ADMIN} index.html exposes no bundled scripts (script srcs: ${sources.join(', ') || 'none'})`,
    ).toBeGreaterThanOrEqual(1)

    for (const src of scripts) {
      const target = new URL(src, ADMIN_ORIGIN).toString()
      const asset = await request.get(target, { failOnStatusCode: false })
      await expectStatus(asset, [200], `A02 admin asset ${src}`)
      const contentType = asset.headers()['content-type'] || ''
      expect(
        contentType,
        `A02: admin asset ${target} is served as "${contentType}", expected a JavaScript content-type`,
      ).toContain('javascript')
    }
  })

  test('A03 protected admin API answers 401/403 when anonymous (never 5xx)', async ({
    request,
  }) => {
    // /api/v1/admin/products is guarded by StaffRbacPermission
    // (merchant_ops/views_catalog.py AdminProductPoolView).
    const target = `${ADMIN_ORIGIN}/api/v1/admin/products`
    const response = await request.get(target, { failOnStatusCode: false })
    await expectStatus(response, [401, 403], 'A03 anonymous admin API')
  })

  test('A04 admin favicon is served with an SVG content type', async ({ request }) => {
    const index = await request.get(ADMIN, { failOnStatusCode: false })
    await expectStatus(index, [200], 'A04 admin index')
    const html = await index.text()
    const href = extractIconHref(html) || `${ADMIN_BASE_PATH}favicon.svg`

    const target = new URL(href, ADMIN_ORIGIN).toString()
    const favicon = await request.get(target, { failOnStatusCode: false })
    await expectStatus(favicon, [200], 'A04 admin favicon')
    const contentType = favicon.headers()['content-type'] || ''
    expect(
      contentType,
      `A04: admin favicon ${target} content-type "${contentType}" is not image/svg+xml`,
    ).toContain('image/svg+xml')
  })

  test('A05 admin login reaches the product pool page (requires env)', async ({ request }) => {
    const email = (process.env.SMOKE_ADMIN_EMAIL || '').trim()
    const password = process.env.SMOKE_ADMIN_PASSWORD || ''
    test.skip(
      !email || !password,
      'SMOKE_ADMIN_EMAIL / SMOKE_ADMIN_PASSWORD not set; A05 is optional',
    )

    const csrf = await getCsrfToken(
      request,
      `${ADMIN_ORIGIN}/api/v1/admin/auth/session`,
      'A05 admin session',
    )
    const login = await request.post(`${ADMIN_ORIGIN}/api/v1/admin/auth/login`, {
      data: { email, password },
      headers: { ...csrfHeaders(ADMIN_ORIGIN), 'X-CSRFToken': csrf },
      failOnStatusCode: false,
    })
    await expectStatus(login, [200], `A05 admin login for ${email}`)

    const target = `${ADMIN_ORIGIN}/api/v1/admin/products?page=1`
    const products = await request.get(target, { failOnStatusCode: false })
    await expectStatus(products, [200], 'A05 admin product pool')
    const body = await readJson(products, 'A05 admin product pool')
    expect(
      Array.isArray(body.items),
      `A05: ${target} did not return an items array (keys: ${Object.keys(body).join(', ')})`,
    ).toBe(true)
  })
})
