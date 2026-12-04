import { describe, expect, it } from 'vitest'

import { formatShippingAddress, isRegionCode, stripRegionCode } from './address'

// 2026-12-05 用户口径（三端统一）：管理端商家订单「收货地址」只展示
// 收件人 + 电话 + line1（line2 仅保存不展示、不拼接，line1 为空才回退），
// 不再拼城市/郡/邮编。
describe('formatShippingAddress', () => {
  const row = {
    shipping_address: {
      full_name: 'Alex Wu',
      phone: '07700900123',
      line1: '221B Baker Street',
      line2: 'Flat 2',
      city: 'London',
      county: 'Greater London',
      postcode: 'NW1 6XE',
      country_code: 'GB',
    },
    recipient_address: '221B Baker Street, Flat 2, London, Greater London, NW1 6XE',
  }

  it('keeps name/phone/line1 and hides line2/city/county/postcode', () => {
    const text = formatShippingAddress(row)
    expect(text).toBe('Alex Wu，07700900123，221B Baker Street')
    for (const hidden of ['Flat 2', 'London', 'Greater London', 'NW1 6XE']) {
      expect(text).not.toContain(hidden)
    }
  })

  it('falls back to line2 only when line1 is blank', () => {
    expect(
      formatShippingAddress({
        shipping_address: {
          name: 'Alex',
          phone_e164: '+447700900123',
          line1: '',
          line2: 'Flat 2',
        },
      }),
    ).toBe('Alex，+447700900123，Flat 2')
  })

  it('supports name/phone aliases and skips blank lines', () => {
    const text = formatShippingAddress({
      shipping_address: {
        name: 'Alex',
        phone_e164: '+447700900123',
        line1: '1 High Street',
        line2: '',
      },
    })
    expect(text).toBe('Alex，+447700900123，1 High Street')
  })

  it('falls back to the historical full string when line1/line2 are missing', () => {
    // 旧订单只有整串地址：无法可靠拆分城市/邮编，原样展示（保留逗号与全部内容）。
    expect(
      formatShippingAddress({
        shipping_address: '1 High Street, London, Greater London, SW1A 1AA',
      }),
    ).toBe('1 High Street, London, Greater London, SW1A 1AA')
    expect(
      formatShippingAddress({
        shipping_address: {},
        recipient_address: '1 High Street, London, SW1A 1AA',
      }),
    ).toBe('1 High Street, London, SW1A 1AA')
  })

  it('returns an empty string when there is no address at all', () => {
    expect(formatShippingAddress(null)).toBe('')
    expect(formatShippingAddress({})).toBe('')
  })
})

describe('region code helpers', () => {
  it('detects two-letter system codes', () => {
    expect(isRegionCode('GB')).toBe(true)
    expect(isRegionCode('United Kingdom')).toBe(false)
  })

  it('strips only a trailing region code', () => {
    expect(stripRegionCode('1 High Street, London, SW1A 1AA, GB')).toBe(
      '1 High Street, London, SW1A 1AA',
    )
    expect(stripRegionCode('London, United Kingdom')).toBe('London, United Kingdom')
  })
})
