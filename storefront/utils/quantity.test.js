import { describe, expect, it } from 'vitest'

import { clampQuantity, parseQuantity, resolveQuantityInput } from './quantity'

// 2026-12-04 优化批次 S6：数量输入实时钳制 1–99。
describe('PDP quantity clamping (S6)', () => {
  it('clamps above 99 down to 99 (instead of resetting to 1)', () => {
    expect(clampQuantity('100')).toBe(99)
    expect(clampQuantity(1000)).toBe(99)
    expect(clampQuantity(99)).toBe(99)
    expect(clampQuantity(' 100 ')).toBe(99)
  })

  it('clamps 0 and negatives up to 1', () => {
    expect(clampQuantity(0)).toBe(1)
    expect(clampQuantity('0')).toBe(1)
    expect(clampQuantity(-5)).toBe(1)
    expect(clampQuantity('-0')).toBe(1)
  })

  it('truncates decimals', () => {
    expect(clampQuantity('2.5')).toBe(2)
    expect(clampQuantity(2.9)).toBe(2)
    expect(clampQuantity('99.9')).toBe(99)
    expect(clampQuantity('0.5')).toBe(1)
  })

  it('falls back to 1 for empty / non-numeric values (blur)', () => {
    expect(clampQuantity('')).toBe(1)
    expect(clampQuantity('   ')).toBe(1)
    expect(clampQuantity(null)).toBe(1)
    expect(clampQuantity(undefined)).toBe(1)
    expect(clampQuantity('abc')).toBe(1)
  })

  it('keeps valid in-range integers untouched', () => {
    expect(clampQuantity(1)).toBe(1)
    expect(clampQuantity('42')).toBe(42)
    expect(clampQuantity(' 7 ')).toBe(7)
  })

  it('lets the live input stay empty while typing but clamps everything else', () => {
    expect(resolveQuantityInput('')).toBeNull()
    expect(resolveQuantityInput('  ')).toBeNull()
    expect(resolveQuantityInput('100')).toBe(99)
    expect(resolveQuantityInput('0')).toBe(1)
    expect(resolveQuantityInput('2.5')).toBe(2)
    expect(resolveQuantityInput('12')).toBe(12)
    expect(resolveQuantityInput('abc')).toBe(1)
  })

  it('parses integers with a null marker for empty input', () => {
    expect(parseQuantity('10')).toBe(10)
    expect(parseQuantity('2.5')).toBe(2)
    expect(parseQuantity('')).toBeNull()
    expect(parseQuantity('abc')).toBeNull()
  })
})
