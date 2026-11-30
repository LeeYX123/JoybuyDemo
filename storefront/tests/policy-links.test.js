import { describe, expect, it } from 'vitest'

import { decorateBlocks, resolvePolicyLink } from '../content/help/policyLinks'
import { csArticleBySlug } from '../content/help/csArticles'
import { translations as articleI18n } from '../content/help/csArticles.i18n.js'
import { helpPages } from '../content/helpPages'

// 文档05 C2-04（2026-12-01）：政策页链接治理判定层自检。
// 规则：有本地页 → 可点（必要时改写成本地路径）；mailto → 例外保持可点；
// 站根 / 无本地页 / 空 href / `#` / 错拼域名 / 无法确认的外链 → 降级纯文本（null）。

describe('resolvePolicyLink', () => {
  it('keeps local routes that really exist', () => {
    expect(resolvePolicyLink('/help/our-return-policy')).toEqual({
      href: '/help/our-return-policy',
      external: false,
    })
    expect(resolvePolicyLink('/pages/cookie-policy')?.href).toBe('/pages/cookie-policy')
    // 真站写法别名也要可达
    expect(resolvePolicyLink('/help/TermsofUse')?.href).toBe('/help/terms-of-use')
  })

  it('keeps mailto links untouched (治理例外)', () => {
    expect(resolvePolicyLink('mailto:Joybuyfumi@gmail.com')).toEqual({
      href: 'mailto:Joybuyfumi@gmail.com',
      external: false,
    })
  })

  it('rewrites real-site paths that exist locally to local routes', () => {
    expect(resolvePolicyLink('https://www.joyfumi.com/help/privacy-policy')?.href).toBe(
      '/help/privacy-policy',
    )
    expect(
      resolvePolicyLink('https://www.joyfumi.com/customer-service/Returns%20&%20Refunds')?.href,
    ).toBe('/help/returns-and-refunds')
  })

  it('downgrades targets without a local page (C2-04 缺陷点)', () => {
    // 礼品卡【条款与条件】：本地无 giftcard-terms-conditions 页 → 必须纯文本
    expect(resolvePolicyLink('https://www.joyfumi.com/help/giftcard-terms-conditions')).toBeNull()
    expect(resolvePolicyLink('https://www.joyfumi.com/customer-service-centre')).toBeNull()
    expect(resolvePolicyLink('https://www.joyfumi.com/hc/en-us')).toBeNull()
    expect(resolvePolicyLink('https://www.joyfumi.com')).toBeNull()
    expect(resolvePolicyLink('https://www.joyfumi.com/')).toBeNull()
    expect(resolvePolicyLink('w.www.joyfumi.com')).toBeNull()
    expect(resolvePolicyLink('')).toBeNull()
    expect(resolvePolicyLink('#')).toBeNull()
    expect(resolvePolicyLink('/help/not-exist-page')).toBeNull()
    expect(resolvePolicyLink('https://example.com/whatever')).toBeNull()
  })

  it('only lets whitelisted external sites through, flagged as external', () => {
    expect(resolvePolicyLink('https://allaboutcookies.org/')).toEqual({
      href: 'https://allaboutcookies.org/',
      external: true,
    })
  })

  it('decorateBlocks turns downgraded segments into plain text (link = null)', () => {
    const blocks = decorateBlocks([
      {
        type: 'p',
        segments: [
          { t: 'For full details, see ' },
          { t: 'Terms & Conditions', href: 'https://www.joyfumi.com/help/giftcard-terms-conditions' },
          { t: '.' },
        ],
      },
    ])
    expect(blocks[0].segments[1].link).toBeNull()
    expect(blocks[0].segments[1].href).toBeUndefined()
  })
})

describe('政策正文里不再残留"看起来能点"的兜底链接', () => {
  function collectHrefs(blocks, out) {
    for (const block of blocks || []) {
      if (block.type === 'list') {
        for (const item of block.items || []) for (const seg of item) if (seg.href) out.push(seg)
      } else if (Array.isArray(block.segments)) {
        for (const seg of block.segments) if (seg.href) out.push(seg)
      }
    }
  }

  const pages = []
  for (const [slug, article] of Object.entries(csArticleBySlug)) {
    const segs = []
    for (const blocks of Object.values(article.blocks || {})) collectHrefs(blocks, segs)
    for (const localized of Object.values(articleI18n[slug] || {}))
      collectHrefs(localized.blocks, segs)
    pages.push([`/help/${slug}`, segs])
  }
  for (const page of helpPages) {
    const segs = []
    for (const blocks of Object.values(page.blocks || {})) collectHrefs(blocks, segs)
    for (const localized of Object.values(page.localized || {})) collectHrefs(localized.blocks, segs)
    pages.push([`/help/${page.slug}`, segs])
  }

  it('每条正文链接都有明确判定：可点目标真实可达，降级目标不再产出 href', () => {
    for (const [path, segs] of pages) {
      for (const seg of segs) {
        const link = resolvePolicyLink(seg.href)
        if (!link) continue // 降级：渲染层不产出 <a>
        if (link.external) {
          expect(link.href, path).toMatch(/^https:\/\/allaboutcookies\.org\/$/)
          continue
        }
        expect(link.href.startsWith('/') || link.href.startsWith('mailto:'), path).toBe(true)
        // 站根兜底一律不允许可点
        expect(/^https?:\/\/[^/]*joyfumi\.com\/?$/.test(link.href), path).toBe(false)
      }
    }
  })
})
