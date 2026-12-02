import { computed } from 'vue'
import {
  useAsyncData,
  useCookie,
  useNuxtApp,
  useRequestHeaders,
  useRuntimeConfig,
  useState,
} from '#imports'

import {
  LOCALE_COOKIE_NAME,
  normalizeLocaleCode,
  persistAccountLocale,
  planLocaleSync,
} from './useLocale'

// Buyer session state backed by WP-05 cookie sessions. SSR fetches Django
// directly (forwarding cookies); the client uses the same-origin proxy.
//
// 2026-11-24 缺陷修复：整页只发一次 session 请求。此前每个 ProductCard 都通过
// useWishlist → useBuyerAuth 各自注册一次 useFetch({ key: 'buyer-session' })，而
// Nuxt 的默认 dedupe:'cancel' 会把先前的同名请求 abort 掉，频道页实测 24 次
// 请求 / 23 次 abort。现在第一次调用负责唯一一次 useAsyncData 拉取并把结果写进
// useState（随 SSR payload 一起水合），其余调用只读共享状态，不再注册请求。
const SESSION_KEY = 'buyer-session'
const SESSION_DATA_KEY = 'buyer-session-data'
const SESSION_STARTED_KEY = 'buyer-session-started'
// 2026-11-27 缺陷修复（审核通过后入口仍是【申请店铺】）：会话是 SSR 首帧快照，
// 客户端水合后 `started` 已为 true、不会再请求，因此同一个 SPA 生命周期里一直
// 用首帧数据。管理端在另一个标签页把申请改成 APPROVED 后，买家回到商城点来点去
// 看到的仍是旧状态，必须先点进 /account/apply-shop（该页 mount 时强制刷新）才好。
// 现在在「客户端路由完成 / 标签页重新可见 / bfcache 恢复」时做一次**节流**再校验：
// TTL 内的多次导航合并为一次请求，正常浏览几乎不增加开销。
const REVALIDATE_NAV_TTL_MS = 20_000
const REVALIDATE_FOCUS_TTL_MS = 5_000
// 模块加载（≈ 客户端水合）时间即视为「刚同步过」：硬刷新时 SSR 刚取完会话，
// 不需要紧接着再打一次请求。
let lastSessionSyncAt = import.meta.client ? Date.now() : 0
let sessionSyncPromise = null
let sessionSyncHooksInstalled = false
// 三方登录渠道（docs/16）：只返回后端凭据已配置的渠道，登录页据此渲染按钮。
const OAUTH_DATA_KEY = 'buyer-oauth-providers-data'

export function useBuyerAuth() {
  const config = useRuntimeConfig()
  // useAsyncData 的句柄挂在 nuxtApp 上（SSR 时每个请求一份），供 ensureSession()
  // 从任何调用方 await 到「首个调用者」发起的那次请求。
  const nuxtApp = useNuxtApp()
  const csrfCookie = useCookie('csrftoken')
  // C01：商家端/购物端任一端退出都会写同域 `logout_at`（服务端毫秒时间戳）。
  // 初始化时对比本会话的 `session_started_at`（/session 下发），早于退出时间
  // 即视为已被另一端退出——不渲染登录态。后端 middleware 也会做同一判定，
  // 这里是前端侧的兜底自检（SSR 与 SPA 都读得到该 cookie）。
  const logoutAtCookie = useCookie('logout_at')
  // 共享的会话数据（服务端 → payload → 客户端水合；客户端刷新时原地更新）。
  const session = useState(SESSION_DATA_KEY, () => null)
  // useState 在单个请求/单个 SPA 生命周期内是共享的：只有第一个调用者发起
  // 请求，后续调用者（每个 ProductCard 各一次）直接读上面的共享状态。
  const started = useState(SESSION_STARTED_KEY, () => false)
  // 三方登录渠道：与 session 同一套「首个调用者拉取、其余只读共享状态」模式。
  const oauthProviders = useState(OAUTH_DATA_KEY, () => [])

  function authUrl(path) {
    return import.meta.server
      ? `${config.apiBaseInternal}/auth/buyer${path}`
      : `/api/v1/auth/buyer${path}`
  }

  // C01：本会话创建时间早于最近一次（任一端）退出时间 → 已退出。
  // 同一毫秒按已退出处理，与后端 middleware 的判定口径保持一致。
  function invalidatedByCrossEndLogout(payload) {
    const logoutAt = Number(logoutAtCookie.value || 0)
    const startedAt = Number(payload?.session_started_at || 0)
    return Boolean(logoutAt) && startedAt > 0 && startedAt <= logoutAt
  }

  // 迭代文档07 C-02（2026-12-02 第二轮修正）：登录成功后对齐「本机 cookie」与
  // 「账号 last_locale」，规则只有一份，见 useLocale.planLocaleSync：
  //   * 本机有 cookie（含商家端 setLang 写的同域 cookie）→ 以 cookie 为准，
  //     并**写回账号**：商家端切中文 → 购物端登录后同样是中文，且账号被更新；
  //   * 本机没 cookie → 用账号值初始化 cookie（新设备/清缓存后的初始值）；
  //   * 两边都空 → 保持默认 en-GB，绝不替用户「选」一个语言写进账号。
  // 绝不用账号值去覆盖已有 cookie（那会让商家端切的中文失效，C-11 回归）。
  function syncLocaleCookie(payload) {
    if (!payload?.authenticated) return
    const localeCookie = useCookie(LOCALE_COOKIE_NAME, {
      maxAge: 60 * 60 * 24 * 365,
      sameSite: 'lax',
    })
    const plan = planLocaleSync({
      cookie: localeCookie.value,
      account: payload?.account?.last_locale ?? payload?.last_locale,
    })
    if (!plan.code) return
    if (plan.writeCookie) localeCookie.value = plan.code
    if (plan.writeAccount && import.meta.client) {
      // 静默失败（网络/CSRF）：语言已由 cookie 生效，持久化不能卡住登录。
      void persistAccountLocale(plan.code, payload?.csrf_token)
    }
  }

  function applySession(payload) {
    if (payload?.authenticated && invalidatedByCrossEndLogout(payload)) {
      // 另一端退出：本地立即降级为未登录（服务端会话已被 middleware 撤销）。
      session.value = {
        authenticated: false,
        account: null,
        csrf_token: payload?.csrf_token || '',
        session_started_at: 0,
      }
      return session.value
    }
    session.value = payload ?? null
    syncLocaleCookie(payload)
    return session.value
  }

  // 只读一次：SSR 需要它把会话写进 payload（头部/心形首屏即为正确状态），
  // 客户端在 SPA 导航后走同一份共享状态，不再按页重复请求。
  const requestHeaders = { cookie: useRequestHeaders(['cookie']).cookie || '' }

  if (!started.value) {
    started.value = true
    nuxtApp._joybuySessionAsyncData = useAsyncData(
      SESSION_KEY,
      async () => {
        const response = await $fetch(authUrl('/session'), {
          headers: requestHeaders,
          credentials: 'include',
          ignoreResponseError: true,
        })
        // 写共享状态（useAsyncData 的 handler 在 Nuxt 请求上下文内运行，
        // useState 可用；SSR 时该值随 payload 序列化到客户端）。
        return applySession(response)
      },
      { dedupe: 'defer' },
    )
  }

  // 2026-11-25 缺陷修复（桌面 /account 被压成 480px 卡片）：会话是懒加载的，
  // 谁先调用 useBuyerAuth 谁发起请求，但没人 await 它 → Nuxt 可能在 /session
  // 返回前就把首帧渲染成「未登录」（header 出 Sign in、/account 走 v-else 的
  // .profile-signed-out），而 payload 里已是已登录 → hydration mismatch，
  // 客户端把登录态内容补进 SSR 留下的 .profile-signed-out 卡片里。
  // ensureSession() 只 await 已经发起过的那次请求（不会新增请求），供 SSR 侧
  // 需要在首帧按登录态分支渲染的入口（plugins/buyer-session.server.js）使用。
  async function ensureSession() {
    const pending = nuxtApp._joybuySessionAsyncData
    if (pending) await pending
    return session.value
  }

  // 三方登录渠道按需拉取（登录页在 SSR 阶段 await 它，避免首屏没按钮、水合后
  // 才冒出来导致 hydration mismatch）。取过一次就复用共享状态。
  async function loadOAuthProviders() {
    if (oauthProviders.value.length) return oauthProviders.value
    const response = await $fetch(authUrl('/oauth/providers'), {
      headers: requestHeaders,
      credentials: 'include',
      ignoreResponseError: true,
    })
    oauthProviders.value = response?.providers ?? []
    return oauthProviders.value
  }
  // 登录/登出/开店申请等写操作之后刷新共享会话（仅浏览器侧调用）。
  async function refresh() {
    const response = await $fetch(authUrl('/session'), {
      headers: requestHeaders,
      credentials: 'include',
      ignoreResponseError: true,
    })
    applySession(response)
    lastSessionSyncAt = Date.now()
    return response
  }

  // 节流的后台再校验：同一时刻只发一条请求（in-flight 复用），TTL 内直接返回
  // 当前共享状态。force 用于「明确的时机」（如从 bfcache 恢复）绕过 TTL。
  // 后端写入（管理端审核）发生在别的标签页/设备，这里不会轮询，只在用户
  // 重新看到商城（页面切换 / 切回标签页）时校准一次。
  async function revalidate({ force = false, minInterval = REVALIDATE_NAV_TTL_MS } = {}) {
    if (import.meta.server) return session.value
    if (sessionSyncPromise) return sessionSyncPromise
    if (!force && Date.now() - lastSessionSyncAt < minInterval) return session.value
    sessionSyncPromise = (async () => {
      try {
        await refresh()
      } catch {
        // 后台再校验失败时保留当前派生状态，绝不把已登录用户刷成未登录。
      } finally {
        sessionSyncPromise = null
        lastSessionSyncAt = Date.now()
      }
      return session.value
    })()
    return sessionSyncPromise
  }

  // 监听器只装一次（useBuyerAuth 被全站组件反复调用）。SSR 不装。
  if (import.meta.client && !sessionSyncHooksInstalled) {
    sessionSyncHooksInstalled = true
    try {
      // SPA 内导航完成（首帧水合时 TTL 刚重置，会被跳过，不额外发请求）。
      nuxtApp.hook?.('page:finish', () => {
        revalidate()
      })
    } catch {
      // 极简运行时（单测/嵌入场景）没有 hook 系统：忽略，revalidate 仍可手动调用。
    }
    if (typeof window !== 'undefined') {
      const onFocus = () => revalidate({ minInterval: REVALIDATE_FOCUS_TTL_MS })
      window.addEventListener('focus', onFocus)
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') onFocus()
      })
      // bfcache 恢复的页面不会重新执行 SSR，必须强制校准。
      window.addEventListener('pageshow', (event) => {
        if (event.persisted) revalidate({ force: true })
      })
    }
  }

  const data = computed(() => session.value)

  const isAuthenticated = computed(() => Boolean(data.value?.authenticated))
  const account = computed(() => data.value?.account || null)
  // 迭代文档07 C-02：账号语言偏好（归一化后的 BCP-47 代码，未设置时为 ''）。
  const lastLocale = computed(() =>
    normalizeLocaleCode(data.value?.account?.last_locale ?? data.value?.last_locale),
  )
  const csrfToken = computed(() => data.value?.csrf_token || csrfCookie.value || '')
  // 需求 12.2：开店申请状态随买家 session 一次带回（后端 _account_payload
  // 注入 merchant_application_status / merchant_id），头部入口不再单独发请求。
  const merchantApplicationStatus = computed(
    () => data.value?.account?.merchant_application_status || null,
  )
  // 需求 19.3-4：与商家沟通的白名单标记随买家 session 下发，商城端据此决定
  // 是否渲染【联系商家】入口（服务端仍会 403 兜底）。
  const purchaseWhitelisted = computed(() => Boolean(data.value?.account?.purchase_whitelisted))

  // 迭代文档05 C2-01：登录渠道 + 「是否已设置平台密码」。
  // `auth_provider` 缺失按 EMAIL 处理（老 payload 不回退成隐藏）；
  // `has_password` 由后端下发（GET /api/v1/auth/buyer/session），顶层或 account
  // 内均可；缺失时 EMAIL 账号视为已有密码（EMAIL 注册必然带密码），
  // 第三方账号视为未设置（首次显示【设置登录密码】）。
  const authProvider = computed(() => data.value?.account?.auth_provider || 'EMAIL')
  const hasPassword = computed(() => {
    const explicit =
      data.value?.has_password ?? data.value?.account?.has_password ?? null
    if (explicit !== null && explicit !== undefined) return Boolean(explicit)
    return authProvider.value === 'EMAIL'
  })

  // 首次设置密码成功后立即翻转标志（入口文案无需重新登录即可变【修改密码】）。
  // 后端下一次 /session 返回 has_password=true 时保持同一结果。
  function markPasswordSet() {
    if (!session.value) return
    if (session.value.account) session.value.account.has_password = true
    session.value.has_password = true
  }

  async function post(path, body) {
    // Auth posts always happen in the browser: the CSRF cookie must live in
    // the browser jar, and an SSR-internal session fetch cannot set it. The
    // same-origin session call first refreshes both token and cookie.
    if (import.meta.server) {
      return null
    }
    const fresh = await $fetch(authUrl('/session'), { credentials: 'include' })
    const token = fresh?.csrf_token || csrfToken.value
    const response = await $fetch(authUrl(path), {
      method: 'POST',
      body,
      headers: { 'X-CSRFToken': token },
      credentials: 'include',
      ignoreResponseError: true,
    })
    await refresh()
    return response
  }

  async function sendVerificationCode(channel, target) {
    return post('/verification-codes', { channel, target, purpose: 'REGISTER' })
  }

  async function register(payload) {
    return post('/register', payload)
  }

  // 迭代02：邮箱手动注册（免验证码：自填账号 + 密码即可注册成功）。
  async function registerEmail(email, password) {
    return post('/register/email', { email, password })
  }

  async function login(payload) {
    return post('/login', payload)
  }

  // docs/17 §4：email-first 第一步「这个邮箱/手机号是否已注册」。
  // 不走 post()，因为它会在写操作后 refresh() 会话，而这里只是一次查询。
  async function lookupIdentifier(value) {
    if (import.meta.server) return null
    const fresh = await $fetch(authUrl('/session'), { credentials: 'include' })
    const token = fresh?.csrf_token || csrfToken.value
    return $fetch(authUrl('/identifier/lookup'), {
      method: 'POST',
      body: { identifier: value },
      headers: { 'X-CSRFToken': token },
      credentials: 'include',
      ignoreResponseError: true,
    })
  }

  // 商家端「切换去商城」：兑换后端签发的一次性 handoff token。同源 POST，
  // CSRF 沿用 post() 的「先 GET session 取 csrftoken 再带 X-CSRFToken」约定；
  // 成功后 session cookie 由后端写在 storefront 自己的 host 上（host-only）。
  async function exchangeMerchantHandoff(token) {
    return post('/merchant-handoff', { token })
  }

  async function logout() {
    return post('/logout', {})
  }

  return {
    isAuthenticated,
    account,
    lastLocale,
    csrfToken,
    merchantApplicationStatus,
    purchaseWhitelisted,
    authProvider,
    hasPassword,
    markPasswordSet,
    oauthProviders,
    loadOAuthProviders,
    ensureSession,
    refresh,
    revalidate,
    sendVerificationCode,
    register,
    registerEmail,
    login,
    lookupIdentifier,
    exchangeMerchantHandoff,
    logout,
  }
}
