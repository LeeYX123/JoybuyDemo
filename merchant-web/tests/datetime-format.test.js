import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  formatDate,
  formatDateTime,
  formatTimeHM,
  parseParts,
  stripSeconds,
} from '../src/folio/datetime.js'

// 2026-12-04（用户口径）：商家端所有订单/记录时间只到分钟，不显示秒。
// 口径来源 docs/datetime-format.md §2/§4（商家端与购物端共用同一份 canonical 实现）。
describe('merchant formatDateTime (G-01, minute precision)', () => {
  it('formats zh/ja/ko as YYYY-MM-DD HH:mm and the rest as DD/MM/YYYY HH:mm', () => {
    const value = '2026-12-01T17:06:38Z'
    expect(formatDateTime(value, 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'zh-CN')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'ja')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'ko-KR')).toBe('2026-12-01 17:06')
    for (const locale of ['en', 'en-GB', 'fr', 'de', 'nl', '', undefined]) {
      expect(formatDateTime(value, locale)).toBe('01/12/2026 17:06')
    }
  })

  it('drops seconds from already-formatted payloads and from minute-only payloads', () => {
    expect(formatDateTime('2026-12-01 17:06:38', 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime('2026-12-01 17:06', 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime('2026-12-01', 'zh')).toBe('2026-12-01 00:00')
  })

  it('is idempotent for the day-first display form (never swaps day/month)', () => {
    expect(formatDateTime('01/12/2026 17:06', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('01/12/2026 17:06', 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime('01/12/2026 17:06:38', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime(formatDateTime('2026-12-01T17:06:38Z', 'en'), 'en')).toBe(
      '01/12/2026 17:06',
    )
  })

  it('keeps empty / unparseable values as before', () => {
    expect(formatDateTime(null, 'en')).toBe('—')
    expect(formatDateTime('', 'en')).toBe('—')
    expect(formatDateTime('not a date', 'en')).toBe('not a date')
    expect(parseParts('2026-12-01T17:06:38+01:00')).toEqual({
      y: 2026,
      m: 12,
      d: 1,
      H: 17,
      M: 6,
      S: 38,
    })
  })
})

describe('merchant formatDate / formatTimeHM / stripSeconds', () => {
  it('formatDate stays date-only', () => {
    expect(formatDate('2026-12-01T17:06:38Z', 'zh')).toBe('2026-12-01')
    expect(formatDate('2026-12-01T17:06:38Z', 'en')).toBe('01/12/2026')
  })

  it('chat bubbles stay HH:mm (formatTimeHM untouched)', () => {
    expect(formatTimeHM('2026-12-01T17:06:38Z')).toBe('17:06')
    expect(formatTimeHM('2026-12-01 17:06:38')).toBe('17:06')
    expect(formatTimeHM('01/12/2026 17:06:38')).toBe('17:06')
  })

  it('stripSeconds only trims the time segment of pre-built record strings', () => {
    expect(stripSeconds('2026-11-02 10:15:33 审核通过')).toBe('2026-11-02 10:15 审核通过')
    expect(stripSeconds('2026/11/2 10:15')).toBe('2026/11/2 10:15')
    expect(stripSeconds('10:15 钱包密码校验通过')).toBe('10:15 钱包密码校验通过')
    expect(stripSeconds(null)).toBe('')
  })
})

describe('docs/datetime-format.md 与购物端 canonical 实现一致 (G-01)', () => {
  it('merchant implementation reprints the same canonical formatDateTime output', () => {
    const root = join(__dirname, '..', '..')
    const doc = readFileSync(join(root, 'docs', 'datetime-format.md'), 'utf8').replace(/\r\n/g, '\n')
    const canonical = doc.match(/```js\n([\s\S]*?)\n```/)?.[1] || ''
    expect(canonical).toContain('return `${date} ${pad(p.H)}:${pad(p.M)}`')
    expect(canonical).not.toContain('pad(p.S)}')
  })
})
