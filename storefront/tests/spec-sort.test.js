import { describe, expect, it } from 'vitest'

import { sortSpecValueObjects, sortSpecValues } from '../utils/specSort'

// 2026-12-03 用户报单：PDP 规格轴值要按自然顺序升序展示。
describe('sortSpecValues - 容量/存储', () => {
  it('GB/TB 混排统一换算成 GB 升序', () => {
    expect(sortSpecValues('Storage Capacity', ['1 TB', '256 GB', '512 GB', '2 TB'])).toEqual([
      '256 GB',
      '512 GB',
      '1 TB',
      '2 TB',
    ])
  })

  it('无空格写法与大小写混排也能识别', () => {
    expect(sortSpecValues('Storage', ['2TB', '512GB', '128 gb', '1 tb'])).toEqual([
      '128 gb',
      '512GB',
      '1 tb',
      '2TB',
    ])
  })

  it('容量轴名允许单字母单位（512G / 1T）', () => {
    expect(sortSpecValues('存储容量', ['1T', '512G', '256G'])).toEqual(['256G', '512G', '1T'])
  })

  it('MB 也归入容量序列', () => {
    expect(sortSpecValues('Memory', ['2 GB', '512 MB', '1 GB'])).toEqual(['512 MB', '1 GB', '2 GB'])
  })
})

describe('sortSpecValues - 服装尺码', () => {
  it('S < M < L < XL < XXL（含 2XL 同档）', () => {
    expect(sortSpecValues('Size', ['XXL', 'M', 'XL', 'S', 'L'])).toEqual([
      'S',
      'M',
      'L',
      'XL',
      'XXL',
    ])
    expect(sortSpecValues('Size', ['2XL', 'S', 'XL', 'M'])).toEqual(['S', 'M', 'XL', '2XL'])
  })

  it('XXXL/3XL 排在 XXL 之后，XS 在最前', () => {
    expect(sortSpecValues('Size', ['XXXL', 'XS', 'M', 'XXL', 'S'])).toEqual([
      'XS',
      'S',
      'M',
      'XXL',
      'XXXL',
    ])
  })

  it('One Size / 均码 排最后', () => {
    expect(sortSpecValues('Size', ['One Size', 'M', 'S', '均码', 'L'])).toEqual([
      'S',
      'M',
      'L',
      'One Size',
      '均码',
    ])
    expect(sortSpecValues('Size', ['Free Size', 'XL', 'S'])).toEqual(['S', 'XL', 'Free Size'])
  })

  it('中文尺码 小码/中码/大码/加大码 按序', () => {
    expect(sortSpecValues('尺码', ['加大码', '小码', '大码', '中码'])).toEqual([
      '小码',
      '中码',
      '大码',
      '加大码',
    ])
  })
})

describe('sortSpecValues - 鞋码 / 纯数字', () => {
  it('纯数字尺码升序', () => {
    expect(sortSpecValues('Size', ['38', '36', '37'])).toEqual(['36', '37', '38'])
  })

  it('带前缀的鞋码同前缀内数值升序，前缀组按首次出现顺序', () => {
    expect(sortSpecValues('Size', ['US 10', 'US 8', 'US 9'])).toEqual(['US 8', 'US 9', 'US 10'])
    expect(sortSpecValues('Size', ['EU 42', 'US 9', 'EU 40', 'US 8'])).toEqual([
      'EU 40',
      'EU 42',
      'US 8',
      'US 9',
    ])
  })

  it('小数尺码按数值比较', () => {
    expect(sortSpecValues('Size', ['10.5', '9', '8.5'])).toEqual(['8.5', '9', '10.5'])
  })

  it('型号码（字母前缀 + 数字）不按数字重排：Series/Type 保持原序', () => {
    expect(sortSpecValues('Series', ['AKP01E', 'AKP03E', 'AKP153'])).toEqual([
      'AKP01E',
      'AKP03E',
      'AKP153',
    ])
    expect(sortSpecValues('Type', ['Walking Pad', 'WP9'])).toEqual(['Walking Pad', 'WP9'])
    expect(sortSpecValues('Type', ['MD35', 'MD80', 'MD85', 'MD65'])).toEqual([
      'MD35',
      'MD80',
      'MD85',
      'MD65',
    ])
  })

  it('Battery Size 这类电池型号码不按数字重排', () => {
    expect(sortSpecValues('Battery Size', ['CR2430', 'CR2032', 'CR2016', 'CR2025'])).toEqual([
      'CR2430',
      'CR2032',
      'CR2016',
      'CR2025',
    ])
  })
})

describe('sortSpecValues - 重量 / 尺寸 / 数量', () => {
  it('重量换算到克升序', () => {
    expect(sortSpecValues('Weight', ['1 kg', '500 g', '2 kg', '250 g'])).toEqual([
      '250 g',
      '500 g',
      '1 kg',
      '2 kg',
    ])
  })

  it('尺寸换算到毫米升序', () => {
    expect(sortSpecValues('Dimensions', ['1 m', '10 cm', '5 cm', '10 inch'])).toEqual([
      '5 cm',
      '10 cm',
      '10 inch',
      '1 m',
    ])
  })

  // 2026-12-04：中文站展示层把 inch/inches 映射成「英寸」，排序必须同口径，
  // 否则换词后这条轴掉出尺寸识别、从数值升序退回源站顺序。
  it('「英寸」与 inch 同口径升序（Series 轴整值形态也认）', () => {
    expect(sortSpecValues('Series', ['55 inch', '32 Inch', '50 inch'])).toEqual([
      '32 Inch',
      '50 inch',
      '55 inch',
    ])
    expect(sortSpecValues('Series', ['55 英寸', '32 英寸', '50 英寸'])).toEqual([
      '32 英寸',
      '50 英寸',
      '55 英寸',
    ])
  })

  it('数量/规格数抽数字升序', () => {
    expect(sortSpecValues('Pack', ['Pack of 3', '2 Pack', '1 Pack'])).toEqual([
      '1 Pack',
      '2 Pack',
      'Pack of 3',
    ])
  })
})

describe('sortSpecValues - 不排序的轴', () => {
  it('颜色保持原始顺序（绝不按字母排）', () => {
    const colours = ['Silver', 'Space Black', 'Blue', 'Red']
    expect(sortSpecValues('Colour', colours)).toEqual(colours)
    expect(sortSpecValues('Color', ['Red', 'Blue'])).toEqual(['Red', 'Blue'])
    expect(sortSpecValues('颜色', ['黑色', '白色'])).toEqual(['黑色', '白色'])
  })

  it('材质保持原始顺序', () => {
    expect(sortSpecValues('Material', ['Wood', 'Aluminum', 'Cotton'])).toEqual([
      'Wood',
      'Aluminum',
      'Cotton',
    ])
  })

  it('无法识别的值保持原始顺序（Type 等）', () => {
    expect(sortSpecValues('Type', ['WiFi + Cellular', 'Wi-Fi'])).toEqual([
      'WiFi + Cellular',
      'Wi-Fi',
    ])
  })

  it('不改动传入数组', () => {
    const input = ['1 TB', '256 GB']
    sortSpecValues('Storage Capacity', input)
    expect(input).toEqual(['1 TB', '256 GB'])
  })
})

describe('sortSpecValues - 可识别 / 不可识别混合', () => {
  it('可识别的排在前，不可识别的按原始相对顺序追加', () => {
    expect(sortSpecValues('Capacity', ['Unknown', '1 TB', 'Custom', '256 GB'])).toEqual([
      '256 GB',
      '1 TB',
      'Unknown',
      'Custom',
    ])
  })

  it('单值/空数组原样返回', () => {
    expect(sortSpecValues('Size', ['M'])).toEqual(['M'])
    expect(sortSpecValues('Size', [])).toEqual([])
  })

  it('只有一个值可识别时不重排（没有顺序可排）', () => {
    expect(sortSpecValues('Model', ['Pro Max', '256 GB'])).toEqual(['Pro Max', '256 GB'])
  })
})

describe('sortSpecValueObjects', () => {
  it('对象形态只重排展示顺序，属性原样保留', () => {
    const values = [
      { value: '1 TB', sku_ids: ['a'], active: false, disabled: true },
      { value: '256 GB', sku_ids: ['b'], active: true, disabled: false },
      { value: '512 GB', sku_ids: ['c'], active: false, disabled: false },
    ]
    const sorted = sortSpecValueObjects('Storage Capacity', values)
    expect(sorted.map((item) => item.value)).toEqual(['256 GB', '512 GB', '1 TB'])
    expect(sorted[0]).toMatchObject({ sku_ids: ['b'], active: true, disabled: false })
    expect(sorted[1]).toMatchObject({ sku_ids: ['c'], active: false, disabled: false })
  })

  it('颜色轴对象顺序不变', () => {
    const values = [{ value: 'Silver' }, { value: 'Space Black' }]
    expect(sortSpecValueObjects('Colour', values).map((item) => item.value)).toEqual([
      'Silver',
      'Space Black',
    ])
  })
})
