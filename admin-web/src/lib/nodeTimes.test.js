import { describe, expect, it } from 'vitest'

import {
  buildLegacyTimePatch,
  buildTimePatch,
  formatNodeTime,
  hasStagedChanges,
  stagedNodeCodes,
  toInputValue,
  validateNodeChain,
  validateNodeEdit,
  isFutureNodeTime,
  renderNodeTimeMessage,
  NODE_FUTURE_TEXT,
} from './nodeTimes'

function chain(values) {
  return values.map((value, index) => ({
    code: `node_${index}`,
    name: ['待出库', '已出库', '已揽收'][index] || `节点 ${index + 1}`,
    value,
  }))
}

describe('toInputValue / formatNodeTime', () => {
  it('truncates ISO to minute precision without shifting the wall clock', () => {
    expect(toInputValue('2026-11-30T20:15:33+08:00')).toBe('2026-11-30T20:15')
    expect(toInputValue('2026-11-30 20:15:00')).toBe('2026-11-30T20:15')
  })

  it('renders missing values as an em dash instead of 1970', () => {
    expect(formatNodeTime(null)).toBe('—')
    expect(formatNodeTime('')).toBe('—')
    expect(formatNodeTime('2026-11-30T20:15:00')).toBe('2026-11-30 20:15')
  })
})

describe('validateNodeChain', () => {
  it('rejects a node earlier than its previous node and names both', () => {
    const result = validateNodeChain({ created: '2026-11-30T19:00', nodes: chain(['2026-11-30T20:00', '2026-11-30T19:00']) })
    expect(result.ok).toBe(false)
    expect(result.message).toBe('当前节点时间不能早于上一阶段节点的时间（待出库 2026-11-30 20:00）')
    expect(result.code).toBe('node_1')
  })

  it('allows two nodes at the same minute', () => {
    expect(validateNodeChain({ created: '2026-11-30T19:00', nodes: chain(['2026-11-30T20:00', '2026-11-30T20:00']) })).toEqual({ ok: true })
  })

  it('rejects moving a node later than the next node (edit focus)', () => {
    const result = validateNodeEdit({
      code: 'node_0',
      created: '2026-11-30T19:00',
      nodes: chain(['2026-11-30T22:00', '2026-11-30T21:00']),
    })
    expect(result.ok).toBe(false)
    expect(result.message).toBe('当前节点时间不能早于上一阶段节点的时间（已出库 2026-11-30 21:00）')
    expect(result.code).toBe('node_0')
  })

  it('rejects a created_at later than the first logistics node (backend wording)', () => {
    // 固定「服务器当前时间」，避免用例随运行日期变化失效。
    const now = new Date('2027-01-01T00:00:00').getTime()
    const result = validateNodeChain({
      created: '2026-12-01T10:00',
      nodes: chain(['2026-11-30T20:00']),
      now,
    })
    expect(result.ok).toBe(false)
    expect(result.message).toBe('当前节点时间不能早于上一阶段节点的时间（待出库 2026-11-30 20:00）')
    expect(result.code).toBe('node_0')
  })

  it('rejects a node that is genuinely later than the system clock', () => {
    const result = validateNodeEdit({
      code: 'node_0',
      created: '2026-11-30T19:00',
      nodes: chain(['2099-01-01T00:00']),
    })
    expect(result.ok).toBe(false)
    expect(result.message).toBe(NODE_FUTURE_TEXT)
    expect(result.code).toBe('node_0')
  })

  it('keeps the same second-level tolerance so real "now" values are not rejected', () => {
    const now = new Date('2026-12-01T10:00:00').getTime()
    expect(isFutureNodeTime('2026-12-01T10:02', now)).toBe(false)
    expect(isFutureNodeTime('2026-12-01T10:10', now)).toBe(true)
  })

  it('renders the backend message_template when one is provided', () => {
    expect(
      renderNodeTimeMessage({
        template: '当前节点时间不能早于上一阶段节点的时间（发货时间 {时间}）',
        name: '待出库',
        time: '2026-11-30T20:00',
      }),
    ).toBe('当前节点时间不能早于上一阶段节点的时间（发货时间 2026-11-30 20:00）')
  })

  it('ignores empty nodes so cleared/unreached stages do not block', () => {
    expect(validateNodeChain({ created: '2026-11-30T19:00', nodes: chain(['2026-11-30T20:00', '', '']) })).toEqual({ ok: true })
  })
})

describe('staging', () => {
  const nodes = [
    { code: 'node_0', name: '待出库', baseline: '2026-11-30T20:00', value: '2026-11-30T20:00' },
    { code: 'node_1', name: '已出库', baseline: '2026-11-30T21:00', value: '2026-11-30T22:00' },
  ]

  it('reports no changes when nothing was edited', () => {
    const unchanged = nodes.map((node) => ({ ...node, value: node.baseline }))
    expect(buildTimePatch({ created: '2026-11-30T19:00', baselineCreated: '2026-11-30T19:00', nodes: unchanged })).toBeNull()
    expect(hasStagedChanges({ created: '2026-11-30T19:00', baselineCreated: '2026-11-30T19:00', nodes: unchanged })).toBe(false)
  })

  it('builds a single atomic patch for nodes plus created_at', () => {
    // 正式契约：只提交改动的节点，键名是 nodes。
    expect(buildTimePatch({ created: '2026-11-30T18:30', baselineCreated: '2026-11-30T19:00', nodes })).toEqual({
      nodes: [{ code: 'node_1', occurred_at: '2026-11-30T22:00' }],
      created_at: '2026-11-30T18:30',
    })
    expect([...stagedNodeCodes(nodes)]).toEqual(['node_1'])
  })

  it('keeps a legacy index-array fallback for the old backend contract', () => {
    expect(buildLegacyTimePatch({ created: '2026-11-30T18:30', baselineCreated: '2026-11-30T19:00', nodes })).toEqual({
      node_times: ['2026-11-30T20:00', '2026-11-30T22:00'],
      created_at: '2026-11-30T18:30',
    })
  })
})
