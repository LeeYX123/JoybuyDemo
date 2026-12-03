import { describe, expect, it } from 'vitest'

import { ratingAverageLabel, soldCountLabel } from '../utils/pdpDisplay'

describe('PDP rating / sold display (需求 22.1-5、23.1-2/3)', () => {
  it('always keeps the "+" on stored sale amounts (23.1-3)', () => {
    expect(soldCountLabel('10k+')).toBe('10k+')
    expect(soldCountLabel(' 2.6k+ ')).toBe('2.6k+')
    expect(soldCountLabel('40')).toBe('40+')
    expect(soldCountLabel('461')).toBe('461+')
    expect(soldCountLabel('12k')).toBe('12k+')
    expect(soldCountLabel('1.5K+')).toBe('1.5k+')
  })

  it('abbreviates plain numbers >= 1000 in the real-site k style', () => {
    expect(soldCountLabel('12000')).toBe('12k+')
    expect(soldCountLabel('1500')).toBe('1.5k+')
    expect(soldCountLabel('1,200')).toBe('1.2k+')
  })

  // 2026-12-03（用户拍板）：空销量不许造假（真实数据由 reroll_sold_counts 补库），
  // 也不拿 0 顶替——返回空串，页面整段不渲染。原来按 public_id 哈希生成
  // 10k–30k 的逻辑已删除。
  it('returns an empty label (nothing to render) when the field is missing', () => {
    expect(soldCountLabel(null)).toBe('')
    expect(soldCountLabel('')).toBe('')
    expect(soldCountLabel('   ')).toBe('')
    expect(soldCountLabel(undefined)).toBe('')
  })

  it('formats the review average, with a dash when there are no reviews', () => {
    expect(ratingAverageLabel({ average: '4.90', count: 1272 })).toBe('4.9')
    expect(ratingAverageLabel({ average: null, count: 0 })).toBe('—')
    expect(ratingAverageLabel(null)).toBe('—')
  })
})
