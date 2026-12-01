import { describe, expect, it } from 'vitest'

import { resolveProductRootSlug, warrantyEligible, WARRANTY_ROOT_SLUGS } from '../utils/pdpGuarantee'

// 2026-12-01（用户拍板）：PDP「厂家保修1年」只对三个根品类下的商品显示。
// 白名单收敛在 utils/pdpGuarantee.js；这里锁住 slug 与判定/解析逻辑。
const tree = [
  {
    slug: 'electronics',
    name_en: 'Electronics',
    name_zh: '电子产品',
    children: [{ slug: 'electronics-accessories', name_en: 'Accessories' }],
  },
  {
    slug: 'computers-accessories',
    name_en: 'Computers & Accessories',
    name_zh: '计算机与配件',
    children: [{ slug: 'monitors', name_en: 'Monitors' }],
  },
  {
    slug: 'games-accessories',
    name_en: 'Gaming',
    name_zh: '游戏',
    children: [{ slug: 'consoles', name_en: 'Consoles' }],
  },
  {
    slug: 'home-living',
    name_en: 'Home & Living',
    name_zh: '家居生活',
    children: [{ slug: 'furniture', name_en: 'Furniture' }],
  },
]

describe('WARRANTY_ROOT_SLUGS', () => {
  it('whitelists exactly the three user-approved root slugs', () => {
    expect([...WARRANTY_ROOT_SLUGS].sort()).toEqual([
      'computers-accessories',
      'electronics',
      'games-accessories',
    ])
  })
})

describe('warrantyEligible', () => {
  it('is true for every whitelisted root slug', () => {
    for (const slug of WARRANTY_ROOT_SLUGS) {
      expect(warrantyEligible(slug)).toBe(true)
    }
  })

  it('is false for non-whitelisted roots and empty/unknown slugs', () => {
    expect(warrantyEligible('home-living')).toBe(false)
    expect(warrantyEligible('outdoor-sports')).toBe(false)
    expect(warrantyEligible('')).toBe(false)
    expect(warrantyEligible(null)).toBe(false)
    expect(warrantyEligible('not-a-category')).toBe(false)
  })
})

describe('resolveProductRootSlug', () => {
  it('maps a whitelisted L2 category_slug to its root', () => {
    expect(resolveProductRootSlug({ category_slug: 'consoles' }, tree)).toBe('games-accessories')
    expect(resolveProductRootSlug({ category_slug: 'monitors' }, tree)).toBe(
      'computers-accessories',
    )
  })

  it('returns a whitelisted L1 category_slug unchanged', () => {
    expect(resolveProductRootSlug({ category_slug: 'games-accessories' }, tree)).toBe(
      'games-accessories',
    )
  })

  it('falls back to the depth-0 breadcrumb local_slug (mapped to its root)', () => {
    const data = { category_breadcrumb: [{ id: '361', name: '游戏配件', depth: 0, local_slug: 'consoles' }] }
    expect(resolveProductRootSlug(data, tree)).toBe('games-accessories')
  })

  it('falls back to matching the depth-0 breadcrumb name against local roots', () => {
    const data = { category_breadcrumb: [{ id: '50', name: 'Gaming', depth: 0 }] }
    expect(resolveProductRootSlug(data, tree)).toBe('games-accessories')
  })

  it('falls back to the Chinese breadcrumb name (源站面包屑是中文原名)', () => {
    const data = { category_breadcrumb: [{ id: '50', name: '游戏', depth: 0 }] }
    expect(resolveProductRootSlug(data, tree)).toBe('games-accessories')
  })

  it('returns "" (warranty hidden) when nothing resolves', () => {
    expect(resolveProductRootSlug(null, tree)).toBe('')
    expect(resolveProductRootSlug({}, tree)).toBe('')
    expect(resolveProductRootSlug({ category_breadcrumb: [] }, tree)).toBe('')
  })
})
