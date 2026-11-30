// 文档05 C2-04（2026-12-01）：政策页链接治理 —— 统一链接判定层。
//
// 背景：政策正文里的链接多来自真站（joybuy.co.uk）HTML，落地到本地时有三种情况：
//   1. 本地已有对应页面（/help/<slug>、/pages/<slug> 互链）→ 必须保持可点且真实可达；
//   2. 真站有、本地没有（如 /help/giftcard-terms-conditions）→ 早期实现被替换成站根
//      https://www.joyfumi.com，用户点了必回首页，等于死链；
//   3. 邮箱（mailto:）→ 不在治理范围内，保持可点。
//
// 本模块给渲染层（CsArticlePage.vue / HelpCenter.vue）一个统一判定：
//   resolvePolicyLink(href) → null（降级为纯文本） | { href, external }（保持可点）
// 判定原则：能落到本地真实路由的一律改写成本地路径；只有真站域名下确实无本地页的目标
// 与"看起来能点"的兜底（站根、空 href、#、错拼域名）一律返回 null → 模板渲染 <span>，
// 不可点、无下划线、无手型光标、不可聚焦（天然不可聚焦）。外链仅放行"确实存在且与场景
// 相关"的白名单域名，并新窗口 + rel="noopener"。
import { csArticleBySlug } from './csArticles'
import { helpPageBySlug, resolveHelpSlug } from '../helpPages'

// 早前批次把真站无本地页的链接替换成站根，故这两个 host 出现在正文里不代表"真实外链"。
const SITE_HOSTS = new Set(['joyfumi.com', 'www.joyfumi.com'])

// 放行的站外链接：仅 cookie 政策里"如何管理 Cookie"指向的第三方科普站（真实存在且相关）。
const TRUSTED_EXTERNAL_HOSTS = new Set(['allaboutcookies.org', 'www.allaboutcookies.org'])

// 真站 customer-service 分类路径 → 本地分类页 slug（本地分类页即 helpPages 里的页面）。
const CATEGORY_PATH_TO_SLUG = {
  'customer-service/returns & refunds': 'returns-and-refunds',
  'customer-service/checkout & payments': 'payment-and-invoice',
  'customer-service/payment & invoices': 'payment-and-invoice',
}

function isValidHelpSlug(slug) {
  if (!slug) return false
  if (helpPageBySlug[slug] || csArticleBySlug[slug]) return true
  return Boolean(resolveHelpSlug(slug))
}

// 把路径规整成"本地真实可达"的形态；不可达返回 null。
function toLocalRoute(rawPath) {
  let path = String(rawPath || '').split('#')[0].split('?')[0]
  try {
    path = decodeURIComponent(path)
  } catch {
    /* 保持原样 */
  }
  path = path.trim().replace(/^\/+/, '').replace(/\/+$/, '')
  if (!path) return null // 站根 → 无信息量，降级

  const lower = path.toLowerCase()
  if (CATEGORY_PATH_TO_SLUG[lower]) return `/help/${CATEGORY_PATH_TO_SLUG[lower]}`

  const m = lower.match(/^(help|pages)\/(.+)$/)
  if (m) {
    const slug = m[2]
    return isValidHelpSlug(slug) ? `/help/${slug}` : null
  }
  // 真站写法 /customer-service-centre、/hc/en-us… 本地无对应页 → 降级
  return null
}

/**
 * 政策正文链接判定。
 * @param {string} href 原始目标
 * @returns {{href: string, external: boolean}|null} null = 降级为纯文本
 */
export function resolvePolicyLink(href) {
  const raw = String(href || '').trim()
  if (!raw) return null
  // 治理例外：邮箱链接点了唤起邮件客户端是正常预期，保持可点。
  if (/^mailto:/i.test(raw)) return { href: raw, external: false }
  if (raw === '#' || raw.startsWith('#')) return null

  // 站内相对路径：命中本地真实路由原样保留（真站写法别名归一成 kebab slug）。
  if (raw.startsWith('/')) {
    const bare = raw.split('#')[0].split('?')[0]
    const m = bare.match(/^\/(help|pages)\/([^/]+)\/?$/)
    if (m) {
      const slug = m[2]
      const canonical =
        helpPageBySlug[slug] || csArticleBySlug[slug] ? slug : resolveHelpSlug(slug)
      if (canonical) return { href: `/${m[1]}/${canonical}`, external: false }
    }
    const local = toLocalRoute(raw)
    return local ? { href: local, external: false } : null
  }

  let url
  try {
    url = new URL(raw)
  } catch {
    return null // 无协议/错拼（如 w.www.joyfumi.com）→ 无法确认，降级
  }
  if (!/^https?:$/.test(url.protocol)) return null

  const host = url.hostname.toLowerCase()
  if (SITE_HOSTS.has(host)) {
    // 真站域名：能落到本地页就改写成本地路径，否则降级（不得回首页兜底）。
    const local = toLocalRoute(url.pathname)
    return local ? { href: local, external: false } : null
  }
  if (TRUSTED_EXTERNAL_HOSTS.has(host)) return { href: raw, external: true }
  // 其余域名一律"无法确认"，按规则降级为纯文本。
  return null
}

function decorateSeg(seg) {
  if (!seg || typeof seg !== 'object') return seg
  const { href, ...rest } = seg
  return { ...rest, link: href ? resolvePolicyLink(href) : null }
}

/**
 * 把 blocks 里的 segments 逐个挂上判定结果（seg.link）。
 * 渲染层据此决定 <a> 还是纯文本，避免各组件各写一套判定。
 */
export function decorateBlocks(blocks) {
  return (blocks || []).map((block) => {
    if (!block || typeof block !== 'object') return block
    if (block.type === 'list') {
      return {
        ...block,
        items: (block.items || []).map((item) => (item || []).map(decorateSeg)),
      }
    }
    if (Array.isArray(block.segments)) {
      return { ...block, segments: block.segments.map(decorateSeg) }
    }
    return block
  })
}
