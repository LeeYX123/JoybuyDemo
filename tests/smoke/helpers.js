// Shared helpers for the deployment smoke gate (tests/smoke).
//
// Rules:
// - Never hardcode a production host inside a spec: every URL comes from
//   SMOKE_WWW_URL / SMOKE_MERCHANT_URL / SMOKE_ADMIN_URL (defaults below).
// - Every failure message carries the URL / status / actual value so a red
//   gate points at the broken endpoint instead of a generic selector timeout.
import { expect } from '@playwright/test'

const DEFAULT_WWW_URL = 'https://www.joyfumi.com'
const DEFAULT_MERCHANT_URL = 'https://merchant.joyfumi.com'
const DEFAULT_ADMIN_URL = 'https://www.joyfumi.com/admin18vm6u4b83sf/'

function stripTrailingSlashes(value) {
  return String(value).replace(/\/+$/, '')
}

export const SMOKE_URLS = {
  www: stripTrailingSlashes(process.env.SMOKE_WWW_URL || DEFAULT_WWW_URL),
  merchant: stripTrailingSlashes(process.env.SMOKE_MERCHANT_URL || DEFAULT_MERCHANT_URL),
  admin: `${stripTrailingSlashes(process.env.SMOKE_ADMIN_URL || DEFAULT_ADMIN_URL)}/`,
}

export const WWW_ORIGIN = new URL(SMOKE_URLS.www).origin
export const MERCHANT_ORIGIN = new URL(SMOKE_URLS.merchant).origin
export const ADMIN_ORIGIN = new URL(SMOKE_URLS.admin).origin
// '/admin18vm6u4b83sf/' in production, '/' for a local Vite dev server
// (vite --base applies to builds only).
export const ADMIN_BASE_PATH = new URL(SMOKE_URLS.admin).pathname

// Join a base URL and an absolute path without duplicating slashes.
export function url(base, path = '/') {
  const cleanBase = stripTrailingSlashes(base)
  return `${cleanBase}${path.startsWith('/') ? path : `/${path}`}`
}

// Headers required by Django CSRF on HTTPS deployments. Dev (http) ignores
// them, production rejects writes without a matching Origin.
export function csrfHeaders(origin) {
  return { Origin: origin, Referer: `${origin}/` }
}

export async function expectStatus(response, allowed, label) {
  const status = response.status()
  expect(
    allowed.includes(status),
    `${label}: expected HTTP ${allowed.join(' or ')} but got ${status} for ${response.url()}`,
  ).toBe(true)
  return status
}

export async function readJson(response, label) {
  const text = await response.text()
  try {
    return JSON.parse(text)
  } catch {
    throw new Error(
      `${label}: expected JSON from ${response.url()} (HTTP ${response.status()}), got: ${text.slice(0, 200)}`,
    )
  }
}

export async function getJson(request, target, label, allowed = [200]) {
  const response = await request.get(target, { failOnStatusCode: false })
  await expectStatus(response, allowed, label)
  return { response, body: await readJson(response, label) }
}

// GET a CSRF-carrying endpoint (returns { csrf_token } and sets csrftoken).
export async function getCsrfToken(request, sessionUrl, label) {
  const { body } = await getJson(request, sessionUrl, label)
  expect(
    typeof body.csrf_token === 'string' && body.csrf_token.length > 0,
    `${label}: ${sessionUrl} did not return a csrf_token (body: ${JSON.stringify(body).slice(0, 200)})`,
  ).toBe(true)
  return body.csrf_token
}

// Collects console.error and uncaught page errors for one page navigation.
export function trackPageErrors(page) {
  const errors = []
  page.on('console', (message) => {
    if (message.type() === 'error') errors.push(`console.error: ${message.text()}`)
  })
  page.on('pageerror', (error) => errors.push(`pageerror: ${error.message}`))
  return errors
}

export function expectNoPageErrors(errors, label) {
  expect(errors, `${label}: browser console/page errors: ${errors.join(' | ')}`).toEqual([])
}

export function extractScriptSources(html) {
  return [...html.matchAll(/<script\b[^>]*\bsrc="([^"]+)"/g)].map((match) => match[1])
}

export function extractIconHref(html) {
  const match = html.match(/<link\b[^>]*\brel="icon"[^>]*\bhref="([^"]+)"/)
  return match ? match[1] : null
}
