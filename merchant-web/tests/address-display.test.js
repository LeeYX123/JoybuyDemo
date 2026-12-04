import { describe, expect, it } from 'vitest'

import { streetAddressOf, structuredStreetAddress } from '../src/folio/address.js'

// 2026-12-05 用户口径（三端统一）：商家端订单详情「收货地址」只展示
// 详细地址 line1 + line2，不再拼城市/郡/邮编（city / county / postcode）。
describe('merchant order address display', () => {
  const detail = {
    shipping_address: {
      full_name: 'Alex Wu',
      phone: '07700900123',
      line1: '221B Baker Street',
      line2: 'Flat 2',
      city: 'London',
      county: 'Greater London',
      postcode: 'NW1 6XE',
      country_code: '',
    },
    recipient_address: '221B Baker Street, Flat 2, London, Greater London, NW1 6XE',
  }

  it('prefers the structured snapshot and drops city/county/postcode', () => {
    const text = streetAddressOf(detail)
    expect(text).toBe('221B Baker Street Flat 2')
    for (const hidden of ['London', 'Greater London', 'NW1 6XE']) {
      expect(text).not.toContain(hidden)
    }
  })

  it('joins only line1 when line2 is blank', () => {
    expect(structuredStreetAddress({ line1: '1 High Street', line2: '  ', city: 'London' })).toBe(
      '1 High Street',
    )
  })

  it('falls back to the historical full string when no structured street exists', () => {
    // 旧订单只有整串地址：无法可靠拆分城市/邮编，原样展示（不删内容）。
    expect(streetAddressOf({ recipient_address: '1 High Street, London, SW1A 1AA' })).toBe(
      '1 High Street, London, SW1A 1AA',
    )
    expect(streetAddressOf({ shipping_address: '1 High Street, London, SW1A 1AA' })).toBe(
      '1 High Street, London, SW1A 1AA',
    )
  })

  it('uses flat street fields when present and ignores city-level fields', () => {
    expect(streetAddressOf({ address_line1: '1 High Street', city: 'London' })).toBe(
      '1 High Street',
    )
  })

  it('returns an empty string when there is no usable address', () => {
    expect(streetAddressOf(null)).toBe('')
    expect(streetAddressOf({})).toBe('')
    expect(streetAddressOf({ shipping_address: { city: 'London', postcode: 'SW1A' } })).toBe('')
  })
})
