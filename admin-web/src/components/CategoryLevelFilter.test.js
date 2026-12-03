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

  // 批次 5：活动商品页在一级里合成【派对装饰品】（插在家居生活之后），
  // 选中它时没有二级候选 → 二级自动禁用；不传 parentExtras 的页面（商品池）不受影响。
  it('parentExtras 插到指定一级之后，且该一级下二级禁用', () => {
    const extras = [{ id: '__party__', name_zh: '派对装饰品', afterId: 'p1' }]
    const wrapper = mountFilter({ parent: '__party__', parentExtras: extras })
    const selects = wrapper.findAll('select')
    const options = selects[0].findAll('option').map((item) => item.text())
    expect(options).toEqual(['全部品类', '电子产品', '家居生活', '派对装饰品'])
    expect(selects[0].element.value).toBe('__party__')
    expect(selects[1].attributes('disabled')).toBeDefined()
  })

  it('不传 parentExtras 时一级候选与类目树一致', () => {
    const wrapper = mountFilter()
    const options = wrapper.findAll('select')[0].findAll('option').map((item) => item.text())
    expect(options).toEqual(['全部品类', '电子产品', '家居生活'])
  })
})
