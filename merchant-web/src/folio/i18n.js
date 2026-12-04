// ---------------------------------------------------------------------------
// folio/i18n.js — 渲染后 DOM 本地化层。
//
// 静态稿原码（base-1..4.js + merchant-mobile.js）保持一字不改：所有界面文案
// 仍按中文原样渲染，本模块在渲染完成后遍历 DOM：
//   1. 精确字典 locale-en.js/PHRASES（中文原文 → 英文）
//   2. 正则模式 locale-en.js/PATTERNS（带变量的文案，如「共 8353 件」）
// 只替换文本节点与 placeholder/title/aria-label/alt，绝不碰 input/textarea
// 的 value；商品名、店名、买家昵称、消息正文等用户数据通过 NO_TRANSLATE
// 容器跳过。
//
// 幂等与还原：
// - 每个被翻译的文本节点在 WeakMap 里保存中文原文；重复 localize 时英文
//   文本不会再次命中字典（en→en 不变），切回中文时按保存的原文还原。
// - 属性同理按「元素 + 属性名」保存原文。
// - MutationObserver 监听 body 子树（childList + characterData + 四个可译
//   属性），30ms 防抖后自动重跑，覆盖静态稿频繁 innerHTML re-render。
// ---------------------------------------------------------------------------
import {
  translateEn,
  translateZh,
} from './locale-en.js'

export const LANGUAGE_KEY = 'joybuy.merchant.language'
// 商品数据用的原始 locale（en-GB / zh-CN / de-DE …）。界面只有中/英两档，
// 但后端按这个值取 SpuTranslation，所以必须单独存一份原值。
export const LOCALE_KEY = 'joybuy.merchant.locale'
export const LANGUAGE_EVENT = 'joybuy:languagechange'
// S01（2026-11-29）跨端语言同步：三端共用同一个 cookie。
// 购物端 `useLocale()` 读的就是 `joybuy-locale`（值 `zh-CN` / `en-GB` / 其它 BCP-47），
// 商家端切换语言后必须写同一个键，购物端下次加载即生效（反向同理：商家端初始化
// 优先读 cookie）。localStorage 保留作为兼容回退（老会话/无 cookie 环境）。
export const LOCALE_COOKIE = 'joybuy-locale'

// 购物端 locale（useLocale.localeCode 已归一化）→ 商家端商品数据 locale。
// 只做别名收敛；未列出的直接透传（如 de-DE / ja-JP）。
const LOCALE_ALIASES = {
  en: 'en-GB',
  'en-GB': 'en-GB',
  'en-US': 'en-GB',
  zh: 'zh-CN',
  'zh-CN': 'zh-CN',
  'zh-TW': 'zh-CN',
  de: 'de-DE',
  fr: 'fr-FR',
  nl: 'nl-NL',
  lb: 'lb-LU',
  ja: 'ja-JP',
  ko: 'ko-KR',
}

export function normalizeLocale(value) {
  const raw = String(value || '').trim()
  if (!raw) return ''
  return LOCALE_ALIASES[raw] || LOCALE_ALIASES[raw.split('-')[0].toLowerCase()] || raw
}

// 界面语言只有中/英：中文（zh*）→ zh，其余一律 → en（用户口径）。
export function uiLangForLocale(locale) {
  return /^zh/i.test(String(locale || '')) ? 'zh' : 'en'
}

export function getProductLocale() {
  try {
    const saved = window.localStorage.getItem(LOCALE_KEY)
    if (saved) return normalizeLocale(saved)
  } catch {
    /* ignore */
  }
  return getLang() === 'en' ? 'en-GB' : 'zh-CN'
}

const CJK = /[\u3400-\u9fff\uf900-\ufaff]/
const TRANSLATABLE_ATTRS = ['placeholder', 'title', 'aria-label', 'alt']
const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA', 'CODE', 'PRE'])
// 用户数据容器：这些节点里的文本不翻译（商品名/店名/买家昵称/消息正文/
// 通知内容/售后问题描述/地址值等）。属性仍会按需翻译（例如通知行的
// aria-label 前缀「未读通知：」）。
const NO_TRANSLATE_TEXT = [
  '.identity-name',
  '.shop-switch',
  '.product-name',
  '.product h3',
  '.order-item h2',
  '.detail-product h3',
  '.chat-product-context h3',
  '.bubble',
  '.conversation-text small',
  '.notice-summary',
  '.system-notice',
  '.service-case h2',
  '.review-text',
  '.review-author',
  '.od-information dd',
  '.order-art',
  // S04（2026-11-29）左上角 Logo：品牌图形不论中英文都保持同一个（静态稿原来是一个
  // 汉字「寰」，会被本地化层翻成字母 J 造成中英换图）。这里连同 C04 的三端 Logo
  // 一起排除翻译——图形由品牌侧统一，翻译层不参与。
  '.brand .logo',
  // 手机端订单卡：只跳过第一个 span（订单号），后面的状态 tag 必须翻译。
  '.merchant-order .order-top > span:first-child',
  // 2026-12-04 i18n 审计（var/i18n_audit_20261204）：以下都是**后台录入的数据**，
  // 不是界面文案，英文界面必须保持原样（否则店名/活动名会被字典误伤或半翻）。
  //   - 右上角店铺名 / 店铺资料栏店名（merchant.name，后台录入）；
  //   - 看板「平台经营通知」行的标题（通知标题，后台录入；图标 span 不在此列）；
  //   - 好评详情里每条回复的正文（买家/平台发的内容）；
  //   - 活动卡片的活动名与活动说明（后端活动 title/description；推荐活动的固定
  //     营销卡有 .referral-activity-card 类，标题仍需翻译，故排除它）。
  //     说明文字**不跳过**：真实数据不在字典里自然保持原文，只有平台固定话术
  //     （如「限时活动，结束时间…」）才有词条需要翻译。
  //   - 聊天左侧商品卡里的品类名（后端 category label，可能是中文品类）。
  '.topright-shop-name',
  '.shop-profile-bar h2',
  '.notice > span:not(.notice-icon)',
  '.review-reply p',
  // 好评详情/通知卡里的商品名（.review-product h3）同样是数据。
  '.review-product h3',
  // 商品详情弹层里紧跟商品图的标题就是商品名（后台录入）。
  '.product-detail-art + h3',
  '.card.activity:not(.referral-activity-card) .content h2',
  '.chat-product-context p.small',
].join(',')

// 在 NO_TRANSLATE 容器内部仍需翻译的 UI 控件（容器是为了跳过用户数据，
// 但挂在上面的操作按钮/静态说明是界面文案）：
// - 通知卡片（.system-notice 整卡跳过）里的「查看详情」按钮；
// - 平台客服会话行（.conversation.pinned）的静态副标题「平台专属客服 · 单独联系」。
const NO_TRANSLATE_EXCEPTIONS = [
  '.system-notice button',
  '.system-notice .link',
  // 好评通知卡的「规格 / 数量 / 金额」前缀是界面文案（值是数据，已在模板里拆成独立 span）。
  '.system-notice .notice-review-meta',
  // 通知标题里的系统固定话术（如「您收到一个商品好评」）走字典精确匹配；
  // 运营自己写的标题不在字典里，自然保持原文，不会被误翻。
  '.system-notice .notification-title b',
  '.conversation.pinned .conversation-text small',
].join(',')

let lang = 'zh'
let observer = null
let applying = false
let titleOrig = null
const textOrig = new WeakMap() // Text -> { raw }
const attrOrig = new WeakMap() // Element -> Map(attr -> raw)

function normalizeLang(value) {
  if (value === 'en' || value === 'English') return 'en'
  return 'zh'
}

// 同域部署（生产 www / merchant 同主域）时写到父域，端口不同也能共享；
// localhost / IP 不写 domain（host-only cookie，不同端口天然共享）。
function cookieDomain() {
  if (typeof location === 'undefined') return ''
  const host = String(location.hostname || '')
  if (!host || host === 'localhost' || /^\d+(\.\d+){3}$/.test(host) || !host.includes('.')) {
    return ''
  }
  return `; domain=.${host.split('.').slice(-2).join('.')}`
}

export function readLocaleCookie() {
  if (typeof document === 'undefined' || !document.cookie) return ''
  const hit = document.cookie
    .split(';')
    .map((part) => part.trim())
    .find((part) => part.startsWith(`${LOCALE_COOKIE}=`))
  if (!hit) return ''
  try {
    return decodeURIComponent(hit.slice(LOCALE_COOKIE.length + 1))
  } catch {
    return ''
  }
}

export function writeLocaleCookie(locale) {
  if (typeof document === 'undefined') return
  // 2026-12-03：先清掉可能存在的 host-only 同名 cookie，再写父域 cookie。
  // 否则浏览器对同一主机同时带两个 joybuy-locale，读到旧的那个 → 切语言不生效。
  try {
    document.cookie = `${LOCALE_COOKIE}=; path=/; max-age=0; samesite=lax`
  } catch {
    /* 隐私模式忽略 */
  }
  const value = normalizeLocale(locale) || 'zh-CN'
  document.cookie = `${LOCALE_COOKIE}=${encodeURIComponent(value)}; path=/; max-age=${
    60 * 60 * 24 * 365
  }; samesite=lax${cookieDomain()}`
}

// 把「内存语言」同步到 DOM 与 localStorage（壳脚本读 LANGUAGE_KEY 的中文面值，
// 商品请求读 LOCALE_KEY）。cookie 抢先时也要走一遍，否则会出现「界面英文、
// html[lang] 还是 zh-CN、右上角语言标签还是中文、商品仍按 zh 拉取」的错位。
function applyLangSideEffects(locale) {
  try {
    window.localStorage.setItem(LANGUAGE_KEY, lang === 'en' ? 'English' : '简体中文')
    if (locale) window.localStorage.setItem(LOCALE_KEY, locale)
  } catch {
    /* localStorage 不可用时只改内存 */
  }
  if (typeof document === 'undefined' || !document.documentElement) return
  document.documentElement.lang = lang === 'en' ? 'en' : 'zh-CN'
  document.documentElement.dataset.merchantLang = lang
}

// cookie 已经和 localStorage 对齐过就不再重复写（getLang 会被 localize 高频调用）。
let localeSyncedFromCookie = false

export function getLang() {
  // S01：先看购物端写的 cookie —— 这是跨端同步的唯一事实源。
  // 2026-12-02：购物端切语言后回商家端刷新，必须跟着变（反向同步）。
  // 取舍说明：cookie 优先于 localStorage，包括「购物端首次访问默认写 en」的场景——
  // 那样商家端会跟着变英文，这是双端共读同一键的既定口径；无 cookie 时行为不变
  // （首次进入仍默认中文）。
  const cookieLocale = readLocaleCookie()
  if (cookieLocale) {
    const next = uiLangForLocale(cookieLocale)
    if (next !== lang) {
      lang = next
      applyLangSideEffects(normalizeLocale(cookieLocale))
      localeSyncedFromCookie = true
    } else if (!localeSyncedFromCookie) {
      // 内存值恰好一致（多半是默认 zh），但 localStorage 可能停在另一种语言：
      // 一次性按 cookie 对齐，壳脚本的语言标签/商品 locale 才不会与界面不一致。
      localeSyncedFromCookie = true
      const savedLang = (() => {
        try {
          return window.localStorage.getItem(LANGUAGE_KEY)
        } catch {
          return ''
        }
      })()
      if (normalizeLang(savedLang) !== next) applyLangSideEffects(normalizeLocale(cookieLocale))
    }
  } else {
    try {
      const saved = window.localStorage.getItem(LANGUAGE_KEY)
      if (saved) lang = normalizeLang(saved)
    } catch {
      /* localStorage 不可用时使用内存值 */
    }
  }
  return lang
}

export function setLang(next) {
  lang = normalizeLang(next)
  try {
    // 壳脚本（merchant-desktop.js / merchant-mobile.js）读的就是这两个中文面值，
    // 不能写 'en'/'zh'，否则它们的语言标签与选中态会退化。
    window.localStorage.setItem(LANGUAGE_KEY, lang === 'en' ? 'English' : '简体中文')
    // 手动切换时商品数据跟着切到对应 locale（handoff 带入的第三方 locale 由
    // applyLocaleFromUrl 在其后覆盖）。
    window.localStorage.setItem(LOCALE_KEY, lang === 'en' ? 'en-GB' : 'zh-CN')
  } catch {
    /* localStorage 不可用时使用内存值 */
  }
  // S01：写购物端同款 cookie（同一键、同一取值口径），另一侧加载即生效。
  writeLocaleCookie(lang === 'en' ? 'en-GB' : 'zh-CN')
  document.documentElement.lang = lang === 'en' ? 'en' : 'zh-CN'
  document.documentElement.dataset.merchantLang = lang
  localize()
  window.dispatchEvent(new CustomEvent(LANGUAGE_EVENT, { detail: { lang } }))
}

// 从商家端地址栏的 ?lang=<locale> 落地语言（购物端【切换商家端】带入）。
// 返回 { locale, lang } 或 null（无参数）。只写 localStorage，不改地址栏。
export function applyLocaleFromUrl(search = typeof location !== 'undefined' ? location.search : '') {
  let raw
  try {
    raw = (new URLSearchParams(search).get('lang') || '').trim()
  } catch {
    return null
  }
  if (!raw) return null
  const locale = normalizeLocale(raw)
  const next = uiLangForLocale(locale)
  setLang(next)
  try {
    // 覆盖 setLang 写的中/英默认值：商品数据按购物端原始语言请求。
    window.localStorage.setItem(LOCALE_KEY, locale)
  } catch {
    /* ignore */
  }
  writeLocaleCookie(locale)
  return { locale, lang: next }
}

// JS 主动取译文（toast / 动态 title 等）。中文模式下返回原文。
export function t(zh) {
  if (getLang() !== 'en') return zh
  return translateZh(String(zh)) || zh
}

export function tf(text) {
  return getLang() === 'en' ? translateZh(String(text)) || text : translateEn(String(text)) || text
}

function isSkippedText(node) {
  const parent = node.parentElement
  if (!parent) return true
  if (SKIP_TAGS.has(parent.tagName)) return true
  if (parent.closest('[data-i18n-skip]')) return true
  // 例外优先于用户数据容器（容器仍跳过其余文本，只放行挂在上面的 UI 控件）。
  if (parent.closest(NO_TRANSLATE_EXCEPTIONS)) return false
  return Boolean(parent.closest(NO_TRANSLATE_TEXT))
}

function splitWhitespace(raw) {
  const match = String(raw).match(/^(\s*)([\s\S]*?)(\s*)$/)
  return { lead: match[1], core: match[2], trail: match[3] }
}

function localizeTextNode(node) {
  const { lead, core, trail } = splitWhitespace(node.nodeValue || '')
  if (!core) return
  const stored = textOrig.get(node)
  if (getLang() === 'en') {
    if (!CJK.test(core)) {
      // 已经是英文（或纯数字/品牌）——保持幂等，不重复翻译。
      if (stored && core === translateZh(stored.raw)?.trim()) return
      return
    }
    const en = translateZh(core)
    if (en == null || en === core) return
    if (!stored || stored.core !== core) {
      textOrig.set(node, { raw: node.nodeValue || core, core })
    }
    // 2026-12-01 修复：<option> 没有显式 value 时，value 就是文本本身。翻译文本会
    // 连带改掉 value，导致「category=this.value」拿到英文去比对中文品类 → 筛选失效
    // （现象：英文态切换商品品类列表不变）。这里先把中文原文钉进 value 再改文本。
    const parent = node.parentElement
    if (parent && parent.tagName === 'OPTION' && !parent.hasAttribute('value')) {
      parent.setAttribute('value', core)
    }
    node.nodeValue = lead + en + trail
    return
  }
  // 切回中文：按保存的中文原文还原（保留原始空白）。
  if (stored) {
    node.nodeValue = stored.raw
  }
}

function localizeAttributes(el) {
  for (const attr of TRANSLATABLE_ATTRS) {
    const raw = el.getAttribute(attr)
    if (raw == null || !CJK.test(raw)) continue
    const core = raw.trim()
    if (!core) continue
    let store = attrOrig.get(el)
    if (getLang() === 'en') {
      const en = translateZh(core)
      if (en == null || en === core) continue
      if (!store) {
        store = new Map()
        attrOrig.set(el, store)
      }
      store.set(attr, raw)
      el.setAttribute(attr, en)
    } else if (store && store.has(attr)) {
      el.setAttribute(attr, store.get(attr))
    }
  }
}

function localizeTitle() {
  if (getLang() === 'en') {
    const current = document.title
    if (!CJK.test(current)) return
    if (titleOrig == null) titleOrig = current
    const en = translateZh(current.trim())
    if (en) document.title = en
  } else if (titleOrig != null) {
    document.title = titleOrig
    titleOrig = null
  }
}

export function localize(root = document.body) {
  if (!root) return
  if (applying) return
  applying = true
  try {
    const start = root.nodeType === Node.TEXT_NODE ? root : root
    if (start.nodeType === Node.TEXT_NODE) {
      if (!isSkippedText(start)) localizeTextNode(start)
    } else {
      const walker = document.createTreeWalker(start, NodeFilter.SHOW_TEXT)
      let node = walker.nextNode()
      while (node) {
        if (!isSkippedText(node)) localizeTextNode(node)
        node = walker.nextNode()
      }
      for (const el of start.querySelectorAll('*')) {
        localizeAttributes(el)
      }
      if (start.nodeType === Node.ELEMENT_NODE) localizeAttributes(start)
    }
    if (start === document.body) localizeTitle()
  } finally {
    applying = false
  }
}

// 清掉地址栏里的 ?lang=（避免刷新/前进后退时重复覆盖 localStorage），
// 其余 query 与 hash 原样保留。
export function stripLocaleParam() {
  if (typeof location === 'undefined' || typeof history === 'undefined') return
  if (!location.search) return
  const params = new URLSearchParams(location.search)
  if (!params.has('lang')) return
  params.delete('lang')
  const query = params.toString()
  try {
    history.replaceState(
      history.state,
      '',
      location.pathname + (query ? `?${query}` : '') + location.hash,
    )
  } catch {
    /* ignore */
  }
}

export function startAutoLocalize() {
  if (observer || typeof MutationObserver === 'undefined') return
  // 2026-12-01：原先 30ms 防抖会让首帧先绘制中文、再被替换成英文（页面"闪一下"）。
  // MutationObserver 回调在渲染前执行，改为同步 localize 即可消除闪烁；
  // 多次 innerHTML 变更在同一回调里批量到达，不会放大开销。
  const schedule = () => {
    if (getLang() === 'en') localize(document.body)
  }
  observer = new MutationObserver(schedule)
  observer.observe(document.body, {
    subtree: true,
    childList: true,
    characterData: true,
    attributes: true,
    attributeFilter: TRANSLATABLE_ATTRS,
  })
  if (getLang() === 'en') localize(document.body)
}

export function stopAutoLocalize() {
  if (observer) observer.disconnect()
  observer = null
}

// 测试/调试入口：不参与业务逻辑。
// 同时挂成 __MERCHANT_I18N__：classic 壳脚本（merchant-desktop.js /
// merchant-mobile.js）通过它触发语言切换，不能再 import ES 模块。
export function installDebugI18n() {
  const api = {
    getLang,
    setLang,
    t,
    tf,
    localize,
    normalizeLocale,
    getProductLocale,
    startAutoLocalize,
    stopAutoLocalize,
  }
  window.__JOYPLAY_I18N__ = api
  window.__MERCHANT_I18N__ = api
}
