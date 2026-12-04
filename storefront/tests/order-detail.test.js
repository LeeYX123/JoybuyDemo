import { describe, expect, it } from 'vitest'

import {
  buildOrderSteps,
  formatStepTime,
  itemsSubtotal,
  orderStatusLabelKey,
  orderStatusNoteKey,
  paymentMethodLabel,
} from '../utils/orderDetail'

// 假 t()：直接把 key 原样返回，方便断言「命中了哪个 key」。
const t = (key) => key

const ORDER_BASE = {
  public_id: 'JYO20261129ORL6LM',
  total: '749.0000',
  created_at: '2026-11-29T14:05:19+08:00',
  paid_at: '2026-11-29T14:05:19+08:00',
  items: [
    { title: 'iPad Air', quantity: 1, unit_price: '749.0000' },
    { title: 'Buds4 Pro', quantity: 2, unit_price: '219.0000' },
  ],
}

describe('order detail helpers (2026-11-29 设计稿复刻)', () => {
  it('maps the three buyer states to label + note keys', () => {
    expect(orderStatusLabelKey({ state: 'TO_SHIP' })).toBe('orders.statusToShip')
    expect(orderStatusLabelKey({ state: 'SHIPPED' })).toBe('orders.statusShipped')
    expect(orderStatusLabelKey({ state: 'COMPLETED' })).toBe('orders.statusCompleted')
    expect(orderStatusLabelKey({ state: '' })).toBe('orders.statusToShip')

    expect(orderStatusNoteKey({ state: 'TO_SHIP' })).toBe('orders.statusNoteToShip')
    expect(orderStatusNoteKey({ state: 'SHIPPED' })).toBe('orders.statusNoteShipped')
    expect(orderStatusNoteKey({ state: 'COMPLETED' })).toBe('orders.statusNoteCompleted')
    expect(orderStatusNoteKey({ state: 'PENDING_PAYMENT' })).toBe('orders.statusNotePendingPayment')
  })

  it('renders payment methods in human form, never as raw enum codes', () => {
    expect(paymentMethodLabel('BALANCE', t)).toBe('checkout.balancePay')
    expect(paymentMethodLabel('UNIONPAY', t)).toBe('orders.payUnionPay')
    expect(paymentMethodLabel('CARD', t)).toBe('orders.payCard')
    expect(paymentMethodLabel('VISA', t)).toBe('Visa')
    expect(paymentMethodLabel('GOOGLE_PAY', t)).toBe('Google Pay')
    expect(paymentMethodLabel(' apple_pay ', t)).toBe('Apple Pay')
    expect(paymentMethodLabel('', t)).toBe('')
    expect(paymentMethodLabel('FOO_BAR', t)).toBe('FOO_BAR')
  })

  it('marks the current step and only timestamps it (design has one <time>)', () => {
    const toShip = buildOrderSteps({ ...ORDER_BASE, state: 'TO_SHIP' }, t)
    expect(toShip.map((step) => step.state)).toEqual(['current', 'upcoming', 'upcoming'])
    expect(toShip[0].at).toBe('2026-11-29T14:05:19+08:00')
    expect(toShip[1].at).toBe('')
    expect(toShip.map((step) => step.label)).toEqual([
      'orders.statusToShip',
      'orders.statusShipped',
      'orders.statusCompleted',
    ])

    const shipped = buildOrderSteps(
      {
        ...ORDER_BASE,
        state: 'SHIPPED',
        shipments: [{ shipped_at: '2026-11-28T23:58:01+08:00' }],
      },
      t,
    )
    expect(shipped.map((step) => step.state)).toEqual(['done', 'current', 'upcoming'])
    expect(shipped[1].at).toBe('2026-11-28T23:58:01+08:00')

    const completed = buildOrderSteps(
      {
        ...ORDER_BASE,
        state: 'COMPLETED',
        shipments: [
          { shipped_at: '2026-11-28T23:58:01+08:00', delivered_at: '2026-11-29T14:13:27+08:00' },
        ],
      },
      t,
    )
    expect(completed.map((step) => step.state)).toEqual(['done', 'done', 'current'])
    expect(completed[2].at).toBe('2026-11-29T14:13:27+08:00')
  })

  it('leaves the step time empty when no shipment exists', () => {
    const completed = buildOrderSteps({ ...ORDER_BASE, state: 'COMPLETED' }, t)
    expect(completed[2].at).toBe('')
  })

  it('formats step times by interface locale (G-01, minute precision)', () => {
    // 2026-12-02：订单详情节点时间不再用设计稿的紧凑写法 `11-27 15:42`，
    // 改为与全站一致的 formatDateTime（zh 年在前 / en 日在前）。
    // 2026-12-04：展示只到分钟，不再显示秒。
    expect(formatStepTime('2026-11-27T15:42:29+08:00', 'zh-CN')).toBe('2026-11-27 15:42')
    expect(formatStepTime('2026-11-27T15:42:29+08:00', 'en')).toBe('27/11/2026 15:42')
    expect(formatStepTime('2026-11-27 15:42', 'zh-CN')).toBe('2026-11-27 15:42')
    // 空值由页面的 v-if 拦住（不渲染 <time>），这里只保证不抛错。
    expect(formatStepTime('', 'en')).toBe('—')
  })

  it('sums unit price × quantity in cents (no float drift)', () => {
    expect(itemsSubtotal(ORDER_BASE)).toBe('1187.00')
    expect(itemsSubtotal({ items: [{ unit_price: '0.1', quantity: 3 }] })).toBe('0.30')
    expect(itemsSubtotal({ items: [] })).toBe('0.00')
    expect(itemsSubtotal(null)).toBe('0.00')
  })
})
