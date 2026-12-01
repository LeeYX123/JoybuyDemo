import { describe, expect, it } from 'vitest'

import {
  channelRootSlugForCode,
  collectSubtreeSlugs,
  filterProductsByCategoryScope,
  normaliseCategoryToken,
} from './channelCategoryScope'

// 精简版接口树（与 /api/v1/categories 同构：roots[].children，可再嵌套）。
const categories = [
  {
    slug: 'home-living',
    channel_code: 'UK-Mini-HP-Home-Living',
    children: [
      { slug: 'furniture', children: [{ slug: 'sofas-armchairs' }] },
      { slug: 'bedding-textiles', children: [] },
    ],
  },
  {
    slug: 'games-accessories',
    channel_code: 'UK-Mini-HP-Gaming',
    children: [{ slug: 'console-games', children: [] }, { slug: 'controllers', children: [] }],
  },
  {
    slug: 'outdoor-sports',
    channel_code: 'mini-hp-nl-sports-outdoor',
    children: [{ slug: 'camping-hiking', children: [] }],
  },
  {
    slug: 'computers-accessories',
    channel_code: null,
    children: [{ slug: 'gaming-pc-components', children: [] }],
  },
]

describe('collectSubtreeSlugs', () => {
  it('returns the root plus every descendant slug', () => {
    expect([...collectSubtreeSlugs(categories, 'home-living')].sort()).toEqual([
      'bedding-textiles',
      'furniture',
      'home-living',
      'sofas-armchairs',
    ])
  })

  it('is empty for an unknown or missing slug', () => {
    expect(collectSubtreeSlugs(categories, 'nope').size).toBe(0)
    expect(collectSubtreeSlugs(categories, '').size).toBe(0)
  })
})

describe('channelRootSlugForCode', () => {
  it('uses the declared channel_code first', () => {
    expect(channelRootSlugForCode(categories, 'UK-Mini-HP-Gaming')).toBe('games-accessories')
    expect(channelRootSlugForCode(categories, 'mini-hp-nl-sports-outdoor')).toBe('outdoor-sports')
  })

  it('falls back to token matching when the code is not declared', () => {
    // 声明对不上（大小写/写法差异）时仍能按 token 集合推导。
    expect(channelRootSlugForCode([{ slug: 'outdoor-sports' }], 'mini-hp-nl-sports-outdoor')).toBe(
      'outdoor-sports',
    )
  })

  it('returns null when nothing matches (caller must not filter)', () => {
    expect(channelRootSlugForCode(categories, 'unknown-channel')).toBe(null)
    expect(channelRootSlugForCode(categories, '')).toBe(null)
  })
})

describe('filterProductsByCategoryScope', () => {
  const allowed = collectSubtreeSlugs(categories, 'games-accessories')

  it('keeps only products inside the subtree', () => {
    const products = [
      { spu_public_id: 'a', category_slug: 'console-games' },
      { spu_public_id: 'b', category_slug: 'games-accessories' },
      { spu_public_id: 'c', category_slug: 'gaming-pc-components' },
      { spu_public_id: 'd', category_slug: null },
      { spu_public_id: 'e' },
    ]
    expect(filterProductsByCategoryScope(products, allowed).map((p) => p.spu_public_id)).toEqual([
      'a',
      'b',
    ])
  })

  it('returns the list untouched when the scope is unknown (null / empty)', () => {
    const products = [{ spu_public_id: 'a', category_slug: 'anything' }]
    expect(filterProductsByCategoryScope(products, null)).toHaveLength(1)
    expect(filterProductsByCategoryScope(products, new Set())).toHaveLength(1)
  })

  it('tolerates a missing products array', () => {
    expect(filterProductsByCategoryScope(undefined, allowed)).toEqual([])
  })
})

describe('normaliseCategoryToken', () => {
  it('strips separators and case', () => {
    expect(normaliseCategoryToken('UK-Mini-HP-Gaming')).toBe('ukminihpgaming')
    expect(normaliseCategoryToken(undefined)).toBe('')
  })
})
