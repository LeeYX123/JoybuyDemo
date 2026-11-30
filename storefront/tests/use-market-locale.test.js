import { describe, expect, it } from 'vitest'

import { MARKET_OPTIONS } from '../composables/useMarketLocale'

describe('European market locale options', () => {
  it('contains the six requested markets', () => {
    expect(MARKET_OPTIONS.map((item) => item.code).sort()).toEqual([
      'BE',
      'DE',
      'FR',
      'GB',
      'LU',
      'NL',
    ])
  })

  it('supports multilingual Belgium and Luxembourg', () => {
    const belgium = MARKET_OPTIONS.find((item) => item.code === 'BE')
    const luxembourg = MARKET_OPTIONS.find((item) => item.code === 'LU')
    expect(belgium.locales.map((item) => item.code)).toEqual(['nl-BE', 'fr-BE', 'de-BE'])
    expect(luxembourg.locales.map((item) => item.code)).toEqual(['lb-LU', 'fr-LU', 'de-LU'])
  })

  // 2026-11-28: GB gained Japanese and Korean after Dutch (7 locales total).
  it('lists seven GB locales ending with Japanese and Korean', () => {
    const gb = MARKET_OPTIONS.find((item) => item.code === 'GB')
    expect(gb.locales).toHaveLength(7)
    expect(gb.locales.map((item) => item.code)).toEqual([
      'en-GB',
      'zh-CN',
      'de-DE',
      'fr-FR',
      'nl-NL',
      'ja-JP',
      'ko-KR',
    ])
    expect(gb.locales.slice(-2).map((item) => item.name)).toEqual(['日本語', '한국어'])
  })
})
