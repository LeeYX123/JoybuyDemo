// SMK-S: storefront smoke checks (anonymous, read-only).
//
// The category cases exist because /api/v1/categories returning 500 empties the
// whole header navigation (production incident 2026-12-01).
import { expect, test } from '@playwright/test'

import {
  SMOKE_URLS,
  expectNoPageErrors,
  expectStatus,
  getJson,
  readJson,
  trackPageErrors,
  url,
} from './helpers.js'

const WWW = SMOKE_URLS.www

test.describe('storefront smoke (SMK-S)', () => {
  test('S01 home page 200 with brand logo and >= 5 top-nav categories', async ({ page }) => {
    const errors = trackPageErrors(page)
    const response = await page.goto(url(WWW, '/'), { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S01 home page')

    await expect(page).toHaveTitle(/joybuy|joyfumi/i)
    await expect(
      page.locator('.brand__logo'),
      'S01: brand logo (.brand__logo) is not visible',
    ).toBeVisible()

    const navLinks = page.locator('.category-nav__link')
    await expect
      .poll(() => navLinks.count(), {
        message:
          'S01: top-nav category links (.category-nav__link) are below 5 — a 500 from ' +
          '/api/v1/categories leaves this row empty (2026-12-01 incident)',
        timeout: 15_000,
      })
      .toBeGreaterThanOrEqual(5)

    expectNoPageErrors(errors, 'S01 home page')
  })

  test('S02 /api/v1/health returns 200 and parseable JSON (never 5xx)', async ({ request }) => {
    const target = url(WWW, '/api/v1/health')
    const response = await request.get(target, { failOnStatusCode: false })
    await expectStatus(response, [200], 'S02 health')
    const body = await readJson(response, 'S02 health')
    expect(body, `S02: health body should be an object, got ${JSON.stringify(body)}`).toBeTruthy()
  })

  test('S03 /api/v1/categories 200 with >= 11 roots, >= 130 children and named slug', async ({
    request,
  }) => {
    const target = url(WWW, '/api/v1/categories')
    const { response, body } = await getJson(request, target, 'S03 categories')

    const categories = Array.isArray(body.categories) ? body.categories : []
    expect(
      Array.isArray(body.categories),
      `S03: /api/v1/categories must return a "categories" array (HTTP ${response.status()}), got: ${JSON.stringify(body).slice(0, 200)}`,
    ).toBe(true)
    expect(
      categories.length,
      `S03: categories.length = ${categories.length}, expected >= 11 (${target})`,
    ).toBeGreaterThanOrEqual(11)

    // 2026-12-02 方案 D 删除 6 个二级类目（二级 144→138），下限由 140 调至 130
    const childCount = categories.reduce(
      (total, category) =>
        total + (Array.isArray(category.children) ? category.children.length : 0),
      0,
    )
    expect(
      childCount,
      `S03: total child categories = ${childCount}, expected >= 130 (${target})`,
    ).toBeGreaterThanOrEqual(130)

    const first = categories[0] || {}
    expect(
      String(first.name || '').trim().length,
      `S03: first category name is empty (${target})`,
    ).toBeGreaterThan(0)
    expect(
      String(first.slug || '').trim().length,
      `S03: first category slug is empty (${target})`,
    ).toBeGreaterThan(0)
  })

  test('S04 category page /c/home-living renders h1 and >= 10 child links', async ({ page }) => {
    const errors = trackPageErrors(page)
    const response = await page.goto(url(WWW, '/c/home-living'), { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S04 category page')

    await expect(
      page.locator('h1').first(),
      'S04: /c/home-living has no rendered h1',
    ).toContainText(/Home & Living|家居/i)

    const childLinks = page.locator('a[href^="/c/"]')
    await expect
      .poll(() => childLinks.count(), {
        message: `S04: /c/home-living exposes fewer than 10 child category links (a[href^="/c/"])`,
        timeout: 15_000,
      })
      .toBeGreaterThanOrEqual(10)

    expectNoPageErrors(errors, 'S04 category page')
  })

  test('S05 search results for iPhone18 show at least one matching card', async ({ page }) => {
    const errors = trackPageErrors(page)
    const response = await page.goto(url(WWW, '/search?q=iPhone18'), {
      waitUntil: 'domcontentloaded',
    })
    await expectStatus(response, [200], 'S05 search')

    await expect
      .poll(() => page.locator('.product-card').count(), {
        message: 'S05: /search?q=iPhone18 rendered zero .product-card results',
        timeout: 15_000,
      })
      .toBeGreaterThanOrEqual(1)

    const firstTitle = page.locator('.product-card__title-link').first()
    await expect(firstTitle, 'S05: first result card has no title').toBeVisible()
    await expect(
      firstTitle,
      `S05: first result title does not contain "iPhone" (got: ${(await firstTitle.innerText()).slice(0, 80)})`,
    ).toContainText(/iPhone/i)

    expectNoPageErrors(errors, 'S05 search')
  })

  test('S06 search with nonsense query shows empty state and no product cards', async ({
    page,
  }) => {
    const errors = trackPageErrors(page)
    const response = await page.goto(url(WWW, '/search?q=zzzzqqq'), {
      waitUntil: 'domcontentloaded',
    })
    await expectStatus(response, [200], 'S06 empty search')

    await expect(
      page.getByText(/No results|没有找到/).first(),
      'S06: empty search state ("No results" / "没有找到") is not visible',
    ).toBeVisible({ timeout: 15_000 })

    const cardCount = await page.locator('.product-card').count()
    expect(cardCount, `S06: nonsense query rendered ${cardCount} product card(s); expected 0`).toBe(
      0,
    )

    expectNoPageErrors(errors, 'S06 empty search')
  })

  test('S07 product detail page from search API shows title, price and add-to-cart', async ({
    page,
    request,
  }) => {
    const search = await getJson(request, url(WWW, '/api/v1/search?q=iPhone18'), 'S07 search API')
    const first = Array.isArray(search.body.items) ? search.body.items[0] : null
    expect(
      Boolean(first && first.spu_public_id),
      `S07: /api/v1/search?q=iPhone18 returned no items[0].spu_public_id: ${JSON.stringify(search.body).slice(0, 200)}`,
    ).toBe(true)

    const errors = trackPageErrors(page)
    const pdpUrl = url(WWW, `/p/${first.spu_public_id}`)
    const response = await page.goto(pdpUrl, { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S07 product detail')

    await expect(
      page.locator('.detail__title').first(),
      `S07: product title (.detail__title) is missing on ${pdpUrl}`,
    ).toBeVisible()
    await expect(
      page.locator('.detail__price').first(),
      `S07: price (.detail__price) is missing on ${pdpUrl}`,
    ).toContainText('$')
    await expect(
      page.locator('.detail__add'),
      `S07: add-to-cart button (.detail__add) is missing on ${pdpUrl}`,
    ).toBeVisible()

    expectNoPageErrors(errors, 'S07 product detail')
  })

  test('S08 payment-and-invoice policy page has no 24/7 aside and exactly one refund chip', async ({
    page,
  }) => {
    const errors = trackPageErrors(page)
    const pageUrl = url(WWW, '/pages/payment-and-invoice')
    const response = await page.goto(pageUrl, { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S08 payment-and-invoice')

    const bodyText = await page.locator('body').innerText()
    expect(bodyText, `S08: ${pageUrl} still contains "24/7"`).not.toMatch(/24\/7/)
    expect(
      await page.locator('.cs-page__aside').count(),
      `S08: ${pageUrl} still renders the 24/7 service aside (.cs-page__aside)`,
    ).toBe(0)

    const chips = await page.locator('.cs-page__chip-text').allInnerTexts()
    expect(
      chips.length,
      `S08: ${pageUrl} should render exactly 1 browse chip, got ${chips.length}: ${chips.join(' | ')}`,
    ).toBe(1)
    expect(
      chips[0],
      `S08: the only browse chip should be "Returns & Refunds"/"退货与退款", got "${chips[0]}"`,
    ).toMatch(/Returns & Refunds|退货与退款/i)

    expectNoPageErrors(errors, 'S08 payment-and-invoice')
  })

  test('S09 returns-and-refunds policy page has no 24/7 aside and no browse block', async ({
    page,
  }) => {
    const errors = trackPageErrors(page)
    const pageUrl = url(WWW, '/pages/returns-and-refunds')
    const response = await page.goto(pageUrl, { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S09 returns-and-refunds')

    const bodyText = await page.locator('body').innerText()
    expect(bodyText, `S09: ${pageUrl} still contains "24/7"`).not.toMatch(/24\/7/)
    expect(
      await page.locator('.cs-page__aside').count(),
      `S09: ${pageUrl} still renders the 24/7 service aside (.cs-page__aside)`,
    ).toBe(0)

    // HEAD (doc05 C2-05) removes the whole "Browse by categories" block from this
    // page; doc04 C12 had already reduced it to the single Returns & Refunds chip.
    expect(
      await page.locator('.cs-page__browse').count(),
      `S09: ${pageUrl} still renders the browse-by-categories block (.cs-page__browse)`,
    ).toBe(0)
    expect(
      await page.locator('.cs-page__chip-text').count(),
      `S09: ${pageUrl} still renders browse chips (.cs-page__chip-text)`,
    ).toBe(0)

    expectNoPageErrors(errors, 'S09 returns-and-refunds')
  })

  test('S10 anonymous /account redirects to /auth/login', async ({ page }) => {
    const errors = trackPageErrors(page)
    await page.goto(url(WWW, '/account'), { waitUntil: 'domcontentloaded' })
    await expect(
      page,
      `S10: anonymous /account did not end on /auth/login (current URL: ${page.url()})`,
    ).toHaveURL(/\/auth\/login/, { timeout: 15_000 })

    expectNoPageErrors(errors, 'S10 account redirect')
  })

  test('S11 /merchants lists at least one merchant link', async ({ page }) => {
    const errors = trackPageErrors(page)
    const response = await page.goto(url(WWW, '/merchants'), { waitUntil: 'domcontentloaded' })
    await expectStatus(response, [200], 'S11 merchants')

    await expect
      .poll(() => page.locator('a[href^="/merchants/"]').count(), {
        message: 'S11: /merchants rendered no merchant cards/links (a[href^="/merchants/"])',
        timeout: 15_000,
      })
      .toBeGreaterThanOrEqual(1)

    expectNoPageErrors(errors, 'S11 merchants')
  })

  test('S12 logo.png and favicon.svg are served with correct content types', async ({
    request,
  }) => {
    const logoUrl = url(WWW, '/images/logo.png')
    const logo = await request.get(logoUrl, { failOnStatusCode: false })
    await expectStatus(logo, [200], 'S12 logo')
    const logoType = logo.headers()['content-type'] || ''
    expect(logoType, `S12: ${logoUrl} content-type "${logoType}" is not image/png`).toContain(
      'image/png',
    )

    const faviconUrl = url(WWW, '/favicon.svg')
    const favicon = await request.get(faviconUrl, { failOnStatusCode: false })
    await expectStatus(favicon, [200], 'S12 favicon')
    const faviconType = favicon.headers()['content-type'] || ''
    expect(
      faviconType,
      `S12: ${faviconUrl} content-type "${faviconType}" is not image/svg+xml`,
    ).toContain('image/svg+xml')
  })
})
