import { readFileSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it } from 'vitest'

import {
  formatDate,
  formatDateTime,
  formatMonthDayTime,
  parseParts,
} from '../utils/datetime'

// 迭代文档07 G-01：时间显示统一口径（docs/datetime-format.md §2）。
// 关键：**不做时区换算**——后端返回的是平台时区的墙上时间，前端只重排格式。
describe('formatDateTime (G-01)', () => {
  it('keeps the wall clock of the payload (no timezone conversion)', () => {
    // Z / +00:00 / BST +01:00 三种 offset 取到的都是同样的墙上时间。
    expect(formatDateTime('2026-12-01T17:06:38Z', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('2026-12-01T17:06:38+00:00', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('2026-12-01T17:06:38+01:00', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('2026-12-01T17:06:38+08:00', 'en')).toBe('01/12/2026 17:06')
  })

  it('formats zh/ja/ko as YYYY-MM-DD HH:mm and the rest as DD/MM/YYYY HH:mm (no seconds)', () => {
    const value = '2026-12-01T17:06:38Z'
    expect(formatDateTime(value, 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'zh-CN')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'ja')).toBe('2026-12-01 17:06')
    expect(formatDateTime(value, 'ko-KR')).toBe('2026-12-01 17:06')
    for (const locale of ['en', 'en-GB', 'fr', 'de', 'nl', '', undefined]) {
      expect(formatDateTime(value, locale)).toBe('01/12/2026 17:06')
    }
  })

  it('always prints minutes and never seconds (even when the payload has none)', () => {
    expect(formatDateTime('2026-12-01 17:06', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('2026-12-01 17:06:38', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('2026-12-01', 'en')).toBe('01/12/2026 00:00')
  })

  it('is idempotent for the day-first display form (never swaps day/month)', () => {
    // `01/12/2026` 不能被 new Date() 当美式 MM/DD 读成 1 月 12 日。
    expect(formatDateTime('01/12/2026 17:06', 'en')).toBe('01/12/2026 17:06')
    expect(formatDateTime('01/12/2026 17:06', 'zh')).toBe('2026-12-01 17:06')
    expect(formatDateTime(formatDateTime('2026-12-01T17:06:38Z', 'en'), 'en')).toBe(
      '01/12/2026 17:06',
    )
  })

  it('passes unparseable values through and renders em dash for empty', () => {
    expect(formatDateTime(null, 'en')).toBe('—')
    expect(formatDateTime(undefined, 'en')).toBe('—')
    expect(formatDateTime('', 'en')).toBe('—')
    expect(formatDateTime('not a date', 'en')).toBe('not a date')
  })

  it('parses parts straight from the string', () => {
    expect(parseParts('2026-12-01T17:06:38+01:00')).toEqual({
      y: 2026,
      m: 12,
      d: 1,
      H: 17,
      M: 6,
      S: 38,
    })
    expect(parseParts('2026-12-01')).toMatchObject({ y: 2026, m: 12, d: 1, H: 0, M: 0, S: 0 })
    expect(parseParts(null)).toBeNull()
  })
})

describe('formatDate / formatMonthDayTime (G-01)', () => {
  it('formats date-only values per locale', () => {
    expect(formatDate('2026-12-01T17:06:38Z', 'zh')).toBe('2026-12-01')
    expect(formatDate('2026-12-01T17:06:38Z', 'en')).toBe('01/12/2026')
    expect(formatDate('', 'en')).toBe('—')
  })

  it('keeps the compact order-step layout without string slicing', () => {
    expect(formatMonthDayTime('2026-11-27T15:42:29+08:00')).toBe('11-27 15:42')
    expect(formatMonthDayTime('2026-11-27 15:42')).toBe('11-27 15:42')
    expect(formatMonthDayTime('')).toBe('')
  })
})

describe('docs/datetime-format.md 逐字一致 (G-01)', () => {
  it('contains the canonical implementation from the spec verbatim', () => {
    const root = join(__dirname, '..', '..')
    const doc = readFileSync(join(root, 'docs', 'datetime-format.md'), 'utf8').replace(/\r\n/g, '\n')
    const canonical = doc.match(/```js\n([\s\S]*?)\n```/)?.[1] || ''
    expect(canonical).toContain('export function formatDateTime')
    const implementation = readFileSync(join(__dirname, '..', 'utils', 'datetime.js'), 'utf8').replace(
      /\r\n/g,
      '\n',
    )
    expect(implementation).toContain(canonical)
  })

  it('is the only place that formats order/notification times', () => {
    // 页面里不允许再出现就地截断（G-01：禁止再写 slice(0, 16) / replace('T',' ')）。
    const files = [
      'pages/account/orders/index.vue',
      'pages/account/orders/[id].vue',
      'pages/account/messages.vue',
      'pages/account/balance.vue',
      'utils/orderDetail.js',
      'components/account/ShopApplicationDetails.vue',
    ]
    const offenders = files.filter((file) => {
      const source = readFileSync(join(__dirname, '..', file), 'utf8')
      return /slice\(0,\s*16\)|replace\(['"]T['"],\s*['"] ['"]\)/.test(source)
    })
    expect(offenders).toEqual([])
  })
})
