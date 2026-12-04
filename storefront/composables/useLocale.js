import { computed, nextTick } from 'vue'
import { useCookie, useState } from '#imports'

import { messages, pickName } from '../locales/messages'

// 迭代文档07 C-11 / C-02：语言优先级链（2026-12-02 修正，第二轮）
//   **cookie（本机最近一次显式选择）> 账号 last_locale > 默认 en**
// 1) 未登录/首次访问：无 cookie、无账号、无 ?lang= 时强制 en-GB，绝不读
//    浏览器语言（本文件与全站都不读浏览器语言：既不看请求头，也不看浏览器 API）；
// 2) ?lang=fr 这类显式参数由 middleware/locale.global.js 落到 cookie；
// 3) cookie 与账号同时存在时以 cookie 为准。理由：cookie 是**同一浏览器内「人刚
//    点过」的事实**（商家端 i18n.js 的 setLang() 写的也是这个同域 cookie），账号
//    字段用于**新设备/清缓存/换浏览器后的初始值**。若反过来让账号盖 cookie，
//    商家端切中文后购物端永远读不到（账号里存的仍是旧的 en），两端就互相失效。
// 4) 但账号必须**同步**，否则 C-02（跨设备记住语言）等于失效：
//    - 手动切语言：``setLocale`` 立刻写 cookie + 立刻写账号（已登录时）——
//      见 ``persistAccountLocale``；
//    - **登录成功后**：本机有 cookie → 以 cookie 为准并把 cookie **写回账号**；
//      本机没 cookie → 用账号值初始化 cookie。口径集中在 ``planLocaleSync``，
//      useBuyerAuth 只负责执行（见 ``syncLocaleOnLogin``）。
// SSR 与客户端读同一份时序：cookie 在服务端由 useCookie 从请求头读取，两端一致，
// 不会水合后闪回（本文件在服务端不碰 localStorage）。
export const LOCALE_COOKIE_NAME = 'joybuy-locale'

/**
 * 跨端共享语言 cookie 必须写**父域**。
 *
 * 2026-12-03 用户实测：商家端切英文后回购物端仍是中文。原因是商家端写的是
 * `domain=.joyfumi.com` 的 cookie，而购物端 `useCookie` 没带 domain → 写的是
 * www 的 host-only cookie。浏览器随后对 www 同时带两个同名 cookie，服务端解析取
 * 第一个（host-only 那个旧的 zh-CN），于是「切了但没生效」。
 *
 * 规则与 `merchant-web/src/folio/i18n.js` 的 cookieDomain() 完全一致：
 * localhost / IP / 无点主机名不写 domain（host-only，不同端口天然共享）。
 */
export function localeCookieDomain(hostname) {
  const host = String(hostname || '')
  if (!host || host === 'localhost' || /^\d+(\.\d+){3}$/.test(host) || !host.includes('.')) {
    return undefined
  }
  return `.${host.split('.').slice(-2).join('.')}`
}

/**
 * 清掉历史遗留的 host-only 同名 cookie（只在浏览器端有效）。
 *
 * 不清理的话，即使新 cookie 写了父域，旧的 host-only 仍会被优先读到，
 * 表现就是「改了语言没反应」，只能靠用户手动清 cookie 才恢复。
 */
export function clearHostOnlyLocaleCookie() {
  if (import.meta.server || typeof document === 'undefined') return
  try {
    document.cookie = `${LOCALE_COOKIE_NAME}=; path=/; max-age=0; samesite=lax`
  } catch {
    /* 隐私模式忽略 */
  }
}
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
// 导出给 useBuyerAuth 复用（登录后把 cookie 对齐写回账号），避免两套请求口径。
export async function persistAccountLocale(code, csrfToken) {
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
//
// 最终语言的统一解析（供单测直接断言，不依赖 Nuxt 运行时）：
//   本机 cookie（最近一次显式选择）> 账号 last_locale > 默认 en-GB。
// cookie 缺失（undefined / 空串 / 非法值）才轮到账号，账号也为空则回默认。
export function resolveLocaleCode({ cookie, account } = {}) {
  return normalizeLocaleCode(cookie) || normalizeLocaleCode(account) || DEFAULT_LOCALE_CODE
}

/**
 * 登录成功后的语言对齐计划（C-02，纯函数，便于单测四种组合）。
 *
 * | cookie | 账号 last_locale | 结果 |
 * |--------|------------------|------|
 * | 有     | 空/不同         | 以 cookie 为准，**写回账号**（商家端切中文后登录 → 账号也变中文） |
 * | 有     | 相同             | 什么都不写（幂等，避免每次登录都发请求） |
 * | 无     | 有               | 用账号值**初始化 cookie**（账号已是该值，无需回写） |
 * | 无     | 空               | 保持默认 en-GB，不动账号（用户从未选过） |
 *
 * @returns {{ code: string, writeCookie: boolean, writeAccount: boolean }}
 */
export function planLocaleSync({ cookie, account } = {}) {
  const cookieCode = normalizeLocaleCode(cookie)
  const accountCode = normalizeLocaleCode(account)
  if (cookieCode) {
    return {
      code: cookieCode,
      writeCookie: false,
      writeAccount: accountCode !== cookieCode,
    }
  }
  if (accountCode) {
    return { code: accountCode, writeCookie: true, writeAccount: false }
  }
  return { code: '', writeCookie: false, writeAccount: false }
}

/**
 * 执行登录后的语言对齐（写入动作由调用方注入，方便单测断言"会不会写账号"）。
 * @param {{ cookie?: string, account?: string,
 *           writeCookie?: (code: string) => void,
 *           writeAccount?: (code: string) => Promise<unknown>|unknown }} options
 */
export async function syncLocaleOnLogin({ cookie, account, writeCookie, writeAccount } = {}) {
  const plan = planLocaleSync({ cookie, account })
  if (plan.writeCookie) writeCookie?.(plan.code)
  if (plan.writeAccount) await writeAccount?.(plan.code)
  return plan
}

/**
 * 当前是否浏览器运行时。
 *
 * Nuxt 构建期会把 `import.meta.client` 静态替换成 true/false（SSR 为 false），
 * 此时以它为准；纯 Vite/vitest 环境里它是 undefined，退回 window 探测——这样
 * 单测能用 happy-dom 直接断言「会不会刷新」，而 SSR 仍然绝不会刷新。
 */
export function isClientRuntime() {
  if (typeof import.meta.client === 'boolean') return import.meta.client
  return typeof window !== 'undefined' && typeof window.location?.reload === 'function'
}

/**
 * 这次 setLocale 是否需要整页刷新（纯函数，便于单测）。
 *
 * 三条**同时**成立才刷新：
 *   1. 调用方显式要求（`reload` 严格等于 true）——登录后对齐账号语言、
 *      `?lang=` 中间件、服务端回写等一律不传，避免刷新循环；
 *   2. 语言确实变化（同语言再选一次不刷新）；
 *   3. 浏览器端（SSR 不刷新）。
 */
export function shouldReloadLocale({ reload = false, previous, next, client = false } = {}) {
  if (reload !== true) return false
  if (!client) return false
  if (!next) return false
  return next !== previous
}

// 账号 locale POST 最长等这么久再刷新：等它的目的是让 last_locale 真正落库，
// 但网络抖动时不能把用户卡在新旧语言混排的页面上（cookie 已同步写好，
// 刷新后以 cookie 为准，账号值下次登录也会被 cookie 覆盖回来）。
const RELOAD_WAIT_MS = 1500

/**
 * 去掉 URL 上的 `?lang=`（保留 path / 其余 query / hash）。
 *
 * 为什么必须去：`middleware/locale.global.js` 每次路由加载都会把 `?lang=` 落到
 * cookie。用户在带 `?lang=zh` 的页面上手动切到 en 后，若不清掉这个参数，刷新时
 * 中间件又会把中文写回 cookie → 表现为「切了没反应」（2026-12-04 实测踩到）。
 * 只有用户主动切换（reload:true）才会清，深链 `?lang=fr` 首次访问仍然照常生效。
 *
 * @returns {string} 去掉 lang 后的相对 URL；不需要改（没有 lang / 解析失败）时返回 ''
 */
export function withoutLocaleQuery(href) {
  try {
    const url = new URL(href)
    if (!url.searchParams.has('lang')) return ''
    url.searchParams.delete('lang')
    return `${url.pathname}${url.search}${url.hash}`
  } catch {
    return ''
  }
}

function reloadPage() {
  if (typeof window === 'undefined' || !window.location) return false
  try {
    const cleaned = withoutLocaleQuery(window.location.href)
    if (cleaned) window.history?.replaceState(window.history.state, '', cleaned)
  } catch {
    /* 清不掉参数也要刷新：cookie 已写好，最坏情况是 ?lang 再次覆盖 */
  }
  try {
    window.location.reload()
    return true
  } catch {
    return false
  }
}

/**
 * 等账号 locale 请求（可能为 null）结束后整页刷新；超时则先刷新。
 * 刷新前先 `nextTick()`：cookie 是 useCookie（watch 驱动）写入的，必须等它落进
 * `document.cookie` 再 reload，否则新请求不带新语言、刷新后仍是旧语言。
 * `window.location.reload()` 保留当前 URL / query / hash，不做 navigateTo。
 */
function reloadAfterAccountRequest(pending) {
  const run = () => {
    nextTick(() => reloadPage())
  }
  if (!pending || typeof pending.then !== 'function') {
    run()
    return
  }
  let done = false
  const once = () => {
    if (done) return
    done = true
    run()
  }
  const timer = setTimeout(once, RELOAD_WAIT_MS)
  Promise.resolve(pending).then(
    () => {
      clearTimeout(timer)
      once()
    },
    () => {
      clearTimeout(timer)
      once()
    },
  )
}

export function useLocale() {
  // 不设 default：只有「真的没写过 cookie」才能得到空值，从而区分「用户从未选择」
  // 与「用户选了英文」。默认值在 resolveLocaleCode 里兜底。
  const cookie = useCookie(LOCALE_COOKIE_NAME, {
    maxAge: 60 * 60 * 24 * 365,
    sameSite: 'lax',
    path: '/',
    // 与商家端共用同一个 cookie：必须写父域，否则两端各写一份同名 cookie，
    // 浏览器同时带上两个，解析取到旧的那个 → 「切了语言不生效」。
    domain: localeCookieDomain(import.meta.client ? window.location.hostname : ''),
  })
  // 与 useBuyerAuth 共用同一份会话状态（key 必须一致），只读不写业务字段。
  const session = useState('buyer-session-data', () => null)

  const accountLocaleCode = computed(() => accountLocaleOf(session.value))
  // cookie > 账号 > 默认 en；浏览器语言这一级已按要求移除。
  const localeCode = computed(() =>
    resolveLocaleCode({ cookie: cookie.value, account: accountLocaleCode.value }),
  )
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
   * @param {{ persist?: boolean, reload?: boolean }} options
   *   - persist=false 只改本地（用于服务端回写账号后的对齐，避免再发一次 POST）
   *   - reload=true 写完 cookie/账号后**整页刷新**（购物端「切换语言 = 整体
   *     切换」口径：全站 14 个 useFetch 只有 4 处把 locale 放进 key/请求，不刷新
   *     的话 PDP 标题/规格/详情、店铺、活动等仍是旧语言）。只给**用户主动从
   *     下拉切换**的入口传（AppHeader 顶栏 + 活动页头部 / 手机语言页）；
   *     登录后对齐账号语言、`?lang=` 中间件等一律不传，否则刷新循环。
   */
  function setLocale(value, options = {}) {
    const { persist = true, reload = false } = options
    const code = normalizeLocaleCode(value)
    if (!code) return localeCode.value
    const previous = localeCode.value
    const client = isClientRuntime()
    // 只在**真的变化**时重写 cookie。useCookie 是 watch 驱动（同值不会触发写入），
    // 所以「先 clear 再赋同值」会把 cookie 直接删掉、页面却看不出变化——下一次
    // 刷新就会掉回账号/默认语言（2026-12-04 浏览器实测踩到）。
    if (normalizeLocaleCode(cookie.value) !== code) {
      // 先清掉可能存在的 host-only 旧 cookie，再写父域 cookie（顺序不能反）。
      clearHostOnlyLocaleCookie()
      cookie.value = code
      if (client) {
        try {
          window.localStorage?.setItem(LOCALE_STORAGE_KEY, code)
        } catch {
          // 隐私模式/存储被禁用：忽略，cookie 仍然是唯一权威来源。
        }
      }
    }
    const current = session.value
    let accountRequest = null
    if (current?.authenticated) {
      // 乐观更新共享会话，UI 立刻按新语言渲染（不必等 /session 回来）。
      session.value = {
        ...current,
        account: current.account ? { ...current.account, last_locale: code } : current.account,
      }
      if (client && persist !== false) {
        // 保存 promise：刷新要等它发出去，否则 unload 会中断请求、账号落不了库。
        accountRequest = persistAccountLocale(code, current.csrf_token)
      }
    }
    // 刷新前不清页面状态：cookie 已写好，刷新后 SSR 按 cookie 渲染新语言。
    if (shouldReloadLocale({ reload, previous, next: code, client })) {
      reloadAfterAccountRequest(accountRequest)
    }
    return code
  }

  function toggleLocale() {
    // 用户主动切换：与下拉同口径（整页刷新），否则商品数据仍是旧语言。
    return setLocale(locale.value === 'zh' ? 'en-GB' : 'zh-CN', { reload: true })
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
