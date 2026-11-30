import { describe, expect, it } from 'vitest'

import {
  filterClearedMessages,
  filterSupportMessages,
  parseServerTime,
  resolveServerClock,
  shouldClearSupportHistory,
  SUPPORT_IDLE_WINDOW_MS,
} from '../utils/chatSession'

// 迭代05 C2-11：客服会话 24h 自动清（服务端时间）、商家会话永不自动清。
function msg(id, createdAt) {
  return { id, created_at: createdAt, body: `m${id}`, imageUrls: [] }
}

const T0 = '2026-11-30T10:00:00+00:00'
const HOUR = 60 * 60 * 1000

describe('support thread 24h idle clearing', () => {
  it('keeps history when the last message is 2 hours old', () => {
    const messages = [msg(1, T0)]
    const serverNow = new Date(Date.parse(T0) + 2 * HOUR).toISOString()
    expect(filterSupportMessages(messages, { serverNow })).toHaveLength(1)
  })

  it('clears the visible history when the last message is 25 hours old', () => {
    const messages = [msg(1, T0), msg(2, T0)]
    const serverNow = new Date(Date.parse(T0) + 25 * HOUR).toISOString()
    expect(filterSupportMessages(messages, { serverNow })).toEqual([])
    expect(shouldClearSupportHistory(messages, { serverNow })).toBe(true)
  })

  it('clears only past the boundary (exactly 24h still shows)', () => {
    const messages = [msg(1, T0)]
    const atBoundary = new Date(Date.parse(T0) + SUPPORT_IDLE_WINDOW_MS).toISOString()
    expect(filterSupportMessages(messages, { serverNow: atBoundary })).toHaveLength(1)
  })

  it('never clears without a server clock (改本地时间不得误清)', () => {
    const messages = [msg(1, T0)]
    expect(filterSupportMessages(messages, {})).toHaveLength(1)
    expect(filterSupportMessages(messages, { serverNow: 0 })).toHaveLength(1)
    expect(shouldClearSupportHistory(messages, {})).toBe(false)
  })

  it('drops messages older than the current session start', () => {
    const messages = [msg(1, '2026-11-29T10:00:00+00:00'), msg(2, '2026-11-30T10:00:00+00:00')]
    const visible = filterSupportMessages(messages, {
      serverNow: Date.parse('2026-11-30T11:00:00+00:00'),
      sessionStartedAt: Date.parse('2026-11-30T00:00:00+00:00'),
    })
    expect(visible.map((item) => item.id)).toEqual([2])
  })
})

describe('server clock parsing', () => {
  it('reads server_time from the payload or nested thread', () => {
    expect(resolveServerClock({ server_time: T0 }).serverNow).toBe(Date.parse(T0))
    expect(resolveServerClock({ thread: { server_time: T0 } }).serverNow).toBe(Date.parse(T0))
    expect(resolveServerClock({ thread: { session_started_at: T0 } }).sessionStartedAt).toBe(
      Date.parse(T0),
    )
    expect(resolveServerClock({})).toEqual({ serverNow: 0, sessionStartedAt: 0 })
  })

  it('accepts ISO strings, milliseconds and seconds', () => {
    expect(parseServerTime(T0)).toBe(Date.parse(T0))
    expect(parseServerTime(1700000000000)).toBe(1700000000000)
    expect(parseServerTime(1700000000)).toBe(1700000000000)
    expect(parseServerTime('not-a-date')).toBe(0)
    expect(parseServerTime(null)).toBe(0)
  })
})

describe('merchant thread manual clearing', () => {
  const old = msg(1, '2026-10-01T10:00:00+00:00')

  it('never auto-clears by time (30-day-old history stays)', () => {
    // 商家会话不走 24h 规则：即使消息很旧，只要没有手动清除标记就全部显示。
    expect(filterClearedMessages([old], 0)).toHaveLength(1)
  })

  it('hides messages up to the manual clear marker, keeps newer ones', () => {
    const newer = msg(2, '2026-12-01T10:00:00+00:00')
    const clearedAt = Date.parse('2026-11-30T00:00:00+00:00')
    expect(filterClearedMessages([old, newer], clearedAt).map((item) => item.id)).toEqual([2])
  })

  it('keeps messages whose timestamp cannot be parsed', () => {
    expect(filterClearedMessages([{ id: 9, created_at: '' }], Date.now())).toHaveLength(1)
  })
})
