import { describe, expect, it } from 'vitest'

import {
  categoryFilterParam,
  childCategoryOptions,
  parentCategoryOptions,
} from '@/lib/productPoolCategories'

const CATEGORIES = [
  { id: 'r2', depth: 0, sort_order: 2, name_zh: '宠物' },
  { id: 'r1', depth: 0, sort_order: 1, name_zh: '计算机与配件' },
  { id: 'c24', depth: 1, parent_id: 'r1', sort_order: 4, name_zh: '显示器' },
  { id: 'c21', depth: 1, parent_id: 'r1', sort_order: 1, name_zh: '笔记本电脑' },
  { id: 'c31', depth: 1, parent_id: 'r2', sort_order: 1, name_zh: '猫粮' },
  { id: 'x', depth: 1, parent_id: null, sort_order: 9, name_zh: '孤儿节点' },
]

describe('商品池品类筛选选项', () => {
  it('一级只列 depth=0 且按 sort_order 排序', () => {
    expect(parentCategoryOptions(CATEGORIES).map((item) => item.id)).toEqual(['r1', 'r2'])
  })

  it('二级只列所选一级的子节点', () => {
    expect(childCategoryOptions(CATEGORIES, 'r1').map((item) => item.id)).toEqual(['c21', 'c24'])
    expect(childCategoryOptions(CATEGORIES, 'r2').map((item) => item.id)).toEqual(['c31'])
  })

  it('未选一级时不列任何二级', () => {
    expect(childCategoryOptions(CATEGORIES, '')).toEqual([])
  })

  it('上送参数优先二级，其次一级，都没有则为空', () => {
    expect(categoryFilterParam('r1', 'c24')).toBe('c24')
    expect(categoryFilterParam('r1', '')).toBe('r1')
    expect(categoryFilterParam('', '')).toBe('')
  })
})
