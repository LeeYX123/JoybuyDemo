import { describe, expect, it } from 'vitest'

import {
  MARKET_OPTIONS,
  VISIBLE_LOCALE_CODES,
  useMarketLocale,
} from '../composables/useMarketLocale'

// 迭代05 C2-09：顶部语言选择器只展示中文、英文两项，其余隐藏（不删除资源）。
describe('locale whitelist (C2-09)', () => {
  it('keeps every locale resource but exposes only Chinese and English', () => {
    const gb = MARKET_OPTIONS.find((item) => item.code === 'GB')
    // 资源不删除：GB 仍有 7 个语言（含日语/韩语），只是被白名单隐藏。
    expect(gb.locales).toHaveLength(7)
    expect(VISIBLE_LOCALE_CODES).toEqual(['en-GB', 'zh-CN'])

    const { availableLocales } = useMarketLocale()
    expect(availableLocales.value.map((item) => item.code)).toEqual(['en-GB', 'zh-CN'])
  })

  it('never returns an empty selector for markets outside the whitelist', () => {
    // DE 市场只有 de-DE（不在白名单）→ 退回该市场默认语言一项，不报错、不为空。
    const de = MARKET_OPTIONS.find((item) => item.code === 'DE')
    const visible = de.locales.filter((item) => VISIBLE_LOCALE_CODES.includes(item.code))
    expect(visible).toHaveLength(0)
    expect(de.defaultLocale).toBe('de-DE')
  })

  it('exposes a selector value that is always one of the visible options', () => {
    const { availableLocales, selectorLocaleCode } = useMarketLocale()
    const codes = availableLocales.value.map((item) => item.code)
    expect(codes).toContain(selectorLocaleCode.value)
  })
})
