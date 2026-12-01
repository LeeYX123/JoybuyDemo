import { computed } from 'vue'
import { useCookie, useState } from '#imports'

import { messages, pickName } from '../locales/messages'

// 迭代文档07 C-11 / C-02：语言优先级链
//   **账号 last_locale > cookie > 默认 en**（明确去掉「浏览器语言请求头」一级）
// 1) 未登录/首次访问：无 cookie、无账号、无 ?lang= 时强制 en-GB，绝不读
//    浏览器语言（本文件与全站都不读浏览器语言：既不看请求头，也不看浏览器 API）；
// 2) ?lang=fr 这类显式参数由 middleware/locale.global.js 落到 cookie；
// 3) 已登录：账号字段说了算（登录成功后据此渲染/跳转），切换语言时同步写回账号
//    （未登录时只写 cookie + localStorage）。
// SSR 与客户端读同一份时序：会话在 plugins/buyer-session.server.js 里渲染前已
// await，因此首帧就是账号语言，不会水合后闪回。
export const LOCALE_COOKIE_NAME = 'joybuy-locale'
export const LOCALE_STORAGE_KEY = 'joybuy-locale'
export const DEFAULT_LOCALE_CODE = 'en-GB'

const localeAliases = {
  en: 'en-GB',
  zh: 'zh-CN',
  de: 'de-DE',
  fr: 'fr-FR',
  nl: 'nl-NL',
  lb: 'lb-LU',
  ja: 'ja-JP',
  ko: 'ko-KR',
}

export const SUPPORTED_LOCALE_CODES = Object.values(localeAliases)

/**
 * 归一化语言代码：`fr` / `fr-FR` / `fr-fr` / `FR` 都收敛成 `fr-FR`。
 * 未知语言返回 ''（调用方据此「不落库、不切语言」）。
 */
export function normalizeLocaleCode(value) {
  const raw = String(value ?? '').trim()
  if (!raw) return ''
  if (localeAliases[raw]) return localeAliases[raw]
  const lower = raw.toLowerCase()
  if (localeAliases[lower]) return localeAliases[lower]
  const exact = SUPPORTED_LOCALE_CODES.find((code) => code.toLowerCase() === lower)
  if (exact) return exact
  const base = lower.split('-')[0]
  return localeAliases[base] || ''
}

/**
 * 账号侧只存**短码**（后端白名单 en/zh/fr/de/nl/ja/ko）：`fr-FR` → `fr`。
 * 与 normalizeLocaleCode 正好相反方向，两个方向都集中在本文件，避免各处
 * 各切一刀导致 cookie(BCP-47) 与账号(短码) 来回漂移。
 */
export function toAccountLocaleCode(value) {
  return String(value ?? '')
    .trim()
    .split('-')[0]
    .toLowerCase()
}

// 账号侧字段（后端 BuyerAccount.last_locale）→ 归一化代码。
// 兼容 `account.last_locale` 与顶层 `last_locale` 两种下发位置。
function accountLocaleOf(session) {
  const raw = session?.account?.last_locale ?? session?.last_locale
  return normalizeLocaleCode(raw)
}

// 已登录时把语言写回账号（C-02）。契约：POST /api/v1/account/locale
// body `{ locale }`，locale 用**短码**（en/zh/fr/de/nl/ja/ko，后端 BUYER_LOCALES
// 白名单），不接受 `fr-FR` 这种带地区的写法。
// 失败（未登录 400 / 接口未上线 404 / CSRF 过期 / 网络抖动）一律静默——语言切换
// 的即时效果已由 cookie + 本地状态保证，绝不能因为持久化失败卡住用户。
async function persistAccountLocale(code, csrfToken) {
  const send = (token) =>
    $fetch('/api/v1/account/locale', {
      method: 'POST',
      body: { locale: toAccountLocaleCode(code) },
      credentials: 'include',
      headers: token ? { 'X-CSRFToken': token } : {},
      ignoreResponseError: true,
    })
  try {
    let response = await send(csrfToken || '')
    if (response?.error?.code === 'CSRF_FAILED' || response?.error?.code === 'CSRF_TOKEN_INVALID') {
      const fresh = await $fetch('/api/v1/auth/buyer/session', { credentials: 'include' })
      if (fresh?.csrf_token) response = await send(fresh.csrf_token)
    }
    return response
  } catch {
    return null
  }
}

// Locale is persisted as a full BCP-47-like code. UI copy may fall back to
// English while product content and specifications still use the exact locale.
export function useLocale() {
  const cookie = useCookie(LOCALE_COOKIE_NAME, {
    default: () => DEFAULT_LOCALE_CODE,
    maxAge: 60 * 60 * 24 * 365,
    sameSite: 'lax',
  })
  // 与 useBuyerAuth 共用同一份会话状态（key 必须一致），只读不写业务字段。
  const session = useState('buyer-session-data', () => null)

  const accountLocaleCode = computed(() => accountLocaleOf(session.value))
  const cookieLocaleCode = computed(
    () => normalizeLocaleCode(cookie.value) || DEFAULT_LOCALE_CODE,
  )
  // 账号 > cookie > 默认 en；浏览器语言这一级已按要求移除。
  const localeCode = computed(() => accountLocaleCode.value || cookieLocaleCode.value)
  const locale = computed(() => localeCode.value.split('-')[0].toLowerCase())

  function t(key, params) {
    let text = messages[locale.value]?.[key] ?? messages.en[key] ?? key
    if (params) {
      for (const [name, value] of Object.entries(params)) {
        text = text.replaceAll(`{${name}}`, String(value))
      }
    }
    return text
  }

  /**
   * 切换语言。已登录时同时写回账号字段（乐观更新本地会话 + POST）。
   * @param {string} value 语言代码（短码或 BCP-47 均可）
   * @param {{ persist?: boolean }} options persist=false 只改本地（用于服务端
   *   回写账号后的对齐，避免再发一次 POST）
   */
  function setLocale(value, options = {}) {
    const code = normalizeLocaleCode(value)
    if (!code) return localeCode.value
    cookie.value = code
    if (import.meta.client) {
      try {
        window.localStorage?.setItem(LOCALE_STORAGE_KEY, code)
      } catch {
        // 隐私模式/存储被禁用：忽略，cookie 仍然是唯一权威来源。
      }
    }
    const current = session.value
    if (current?.authenticated) {
      // 乐观更新共享会话，UI 立刻按新语言渲染（不必等 /session 回来）。
      session.value = {
        ...current,
        account: current.account ? { ...current.account, last_locale: code } : current.account,
      }
      if (import.meta.client && options.persist !== false) {
        void persistAccountLocale(code, current.csrf_token)
      }
    }
    return code
  }

  function toggleLocale() {
    return setLocale(locale.value === 'zh' ? 'en-GB' : 'zh-CN')
  }

  // Category rows come from the API with name_en/name_zh.
  function categoryName(category) {
    return pickName(category, locale.value)
  }

  return {
    locale,
    localeCode,
    accountLocaleCode,
    t,
    setLocale,
    toggleLocale,
    categoryName,
    persistAccountLocale,
  }
}
