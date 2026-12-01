import { describe, expect, it } from 'vitest'

import { joinAddressParts, stripCountrySuffix } from '../utils/addressText'
import {
  SHOP_PHONE_ERROR,
  SHOP_PHONE_MAX_LENGTH,
  checkShopPhone,
  normalizeShopPhone,
} from '../utils/shopPhone'

// 迭代文档07 C-03 / G-03：订单详情地址去掉系统拼接的两位国家码。
describe('order address country suffix (C-03)', () => {
  it('drops a trailing two-letter country code', () => {
    expect(stripCountrySuffix('12 Baker Street, London, GB')).toBe('12 Baker Street, London')
    expect(stripCountrySuffix('12 Baker Street, London,GB')).toBe('12 Baker Street, London')
    expect(stripCountrySuffix('12 Baker Street, London ,  GB  ')).toBe('12 Baker Street, London')
    expect(stripCountrySuffix('GB')).toBe('')
    expect(stripCountrySuffix('UK')).toBe('')
  })

  it('keeps country names the user typed themselves', () => {
    expect(stripCountrySuffix('12 Baker Street, London, United Kingdom')).toBe(
      '12 Baker Street, London, United Kingdom',
    )
    // 三位代码/小写不是系统拼接格式：一律保留（宁可多显示，不乱删）。
    expect(stripCountrySuffix('12 Baker Street, London, gb')).toBe(
      '12 Baker Street, London, gb',
    )
  })

  it('does not touch two-letter sequences in the middle of the address', () => {
    expect(stripCountrySuffix('GB Road 5, London')).toBe('GB Road 5, London')
  })

  it('joins the parts and cleans the whole line', () => {
    expect(
      joinAddressParts(['12 Baker Street', '', 'London', 'Greater London', 'NW1 6XE']),
    ).toBe('12 Baker Street · London · Greater London · NW1 6XE')
    expect(joinAddressParts(['12 Baker Street', 'London', 'NW1 6XE', 'GB'])).toBe(
      '12 Baker Street · London · NW1 6XE · GB',
    )
    expect(joinAddressParts(['London, GB'])).toBe('London')
    expect(joinAddressParts(null)).toBe('')
  })
})

// 迭代文档07 C-01：申请开店手机号必填、纯数字、1–30（不校验国家码/号段）。
describe('shop phone rule (C-01)', () => {
  it('keeps the documented bound', () => {
    expect(SHOP_PHONE_MAX_LENGTH).toBe(30)
  })

  it('accepts 1 digit and 30 digits, with surrounding spaces trimmed', () => {
    expect(checkShopPhone('1')).toMatchObject({ ok: true, phone: '1' })
    expect(checkShopPhone('  ' + '9'.repeat(30) + '  ').ok).toBe(true)
    expect(normalizeShopPhone('  07700900123 ')).toBe('07700900123')
  })

  it('rejects empty, letters/symbols and 31 digits with distinct codes', () => {
    expect(checkShopPhone('   ').code).toBe(SHOP_PHONE_ERROR.EMPTY)
    expect(checkShopPhone('0770 090 123').code).toBe(SHOP_PHONE_ERROR.NOT_DIGITS)
    expect(checkShopPhone('+447700900123').code).toBe(SHOP_PHONE_ERROR.NOT_DIGITS)
    expect(checkShopPhone('abc12345').code).toBe(SHOP_PHONE_ERROR.NOT_DIGITS)
    expect(checkShopPhone('9'.repeat(31)).code).toBe(SHOP_PHONE_ERROR.TOO_LONG)
  })
})
