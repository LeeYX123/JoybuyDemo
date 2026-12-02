import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import CategoryLevelFilter from './CategoryLevelFilter.vue'

const CATEGORIES = [
  { id: 'p1', name_zh: '家居生活', depth: 0, parent_id: null },
  { id: 'c1', name_zh: '派对装饰', depth: 1, parent_id: 'p1' },
  { id: 'c2', name_zh: '厨具餐具', depth: 1, parent_id: 'p1' },
  { id: 'p2', name_zh: '电子产品', depth: 0, parent_id: null },
]

function mountFilter(props = {}) {
  return mount(CategoryLevelFilter, { props: { categories: CATEGORIES, ...props } })
}

describe('CategoryLevelFilter', () => {
  it('一级选「全部」时二级禁用', () => {
    const wrapper = mountFilter()
    const selects = wrapper.findAll('select')
    expect(selects[1].attributes('disabled')).toBeDefined()
  })

  it('二级只列所选一级下的子类目（保留派对装饰）', () => {
    const wrapper = mountFilter({ parent: 'p1' })
    const options = wrapper.findAll('select')[1].findAll('option').map((item) => item.text())
    expect(options).toHaveLength(3)
    expect(options[0]).toBe('全部')
    expect(options).toContain('派对装饰')
    expect(options).toContain('厨具餐具')
  })

  it('切换一级时清空二级并触发查询', async () => {
    const wrapper = mountFilter({ parent: 'p1', child: 'c1' })
    await wrapper.findAll('select')[0].setValue('p2')
    expect(wrapper.emitted('update:parent')?.[0]).toEqual(['p2'])
    expect(wrapper.emitted('update:child')?.[0]).toEqual([''])
    expect(wrapper.emitted('change')).toHaveLength(1)
  })
})
