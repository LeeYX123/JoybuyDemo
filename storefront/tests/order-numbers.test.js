import { describe, expect, it } from 'vitest'

import { orderDisplayNumber, orderDisplayNumbers, subOrderNumbers } from '../utils/orderNumbers'

// 迭代05 X2-01：购物端面向用户的单号一律展示**子订单号**，父订单号不展示。
describe('order number display (X2-01)', () => {
  it('shows the merchant sub-order number instead of the parent order number', () => {
    const order = {
      public_id: 'JYO20261130000001',
      merchant_orders: [{ id: 'JYO20261130000101', status: 'SHIPPED', progress: 2 }],
    }
    expect(subOrderNumbers(order)).toEqual(['JYO20261130000101'])
    expect(orderDisplayNumbers(order)).toEqual(['JYO20261130000101'])
    expect(orderDisplayNumber(order)).toBe('JYO20261130000101')
    expect(orderDisplayNumber(order)).not.toContain('JYO20261130000001')
  })

  it('lists every sub-order when one payment splits across merchants', () => {
    const order = {
      public_id: 'JYO20261130000002',
      merchant_orders: [{ id: 'JYO20261130000201' }, { id: 'JYO20261130000202' }],
    }
    expect(orderDisplayNumbers(order)).toEqual(['JYO20261130000201', 'JYO20261130000202'])
    expect(orderDisplayNumber(order)).toBe('JYO20261130000201, JYO20261130000202')
  })

  it('falls back to the parent number only when the payload has no sub-orders', () => {
    expect(orderDisplayNumber({ public_id: 'JYO20261130000003' })).toBe('JYO20261130000003')
    expect(orderDisplayNumber({})).toBe('')
  })

  it('deduplicates repeated sub-order numbers', () => {
    const order = { merchant_orders: [{ id: 'A' }, { id: 'A' }, { public_id: 'B' }] }
    expect(orderDisplayNumbers(order)).toEqual(['A', 'B'])
  })
})
