import { RouterLinkStub, mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import ActivityProductCard from '../components/activity/ActivityProductCard.vue'
import ProductCard from '../components/ProductCard.vue'
import { soldCountLabel } from '../utils/pdpDisplay'
import { soldDisplayLabel } from '../utils/saleLabel'
import { merchantSoldLabel } from '../utils/merchantProductStats'

// 批次5（2026-12-03）：「已售」在列表与详情页必须逐字符一致。
// 起因：HOMCOM 店铺列表显示「0 已售」、详情页显示「已售 27k+」——
// 同一个 SpuDetail.sale_amount（空串）被列表按 0、详情按哈希占位处理。
// 用户拍板：空值不许造假（真实数据用 reroll_sold_counts 补库），也不显示 0。
describe('已售展示口径（全站统一）', () => {
  it('空值：返回空串，任何入口都不渲染已售段、不出现数字', () => {
    expect(soldCountLabel('')).toBe('')
    expect(soldDisplayLabel(undefined)).toBe('')
    expect(merchantSoldLabel({ sold_amount: null })).toBe('')
  })

  it('有值：纯数字补 +、千位缩写成 k+，与详情页归一化一致', () => {
    expect(soldDisplayLabel('461')).toBe('461+')
    expect(soldDisplayLabel('12000')).toBe('12k+')
    expect(soldDisplayLabel('1,200')).toBe('1.2k+')
    expect(soldDisplayLabel('1.5K+')).toBe('1.5k+')
    expect(soldDisplayLabel('8.3k+')).toBe('8.3k+')
    expect(soldDisplayLabel('2k+')).toBe('2k+')
  })

  it('商品卡 / 活动卡的已售文案 = 详情页的同一个串', () => {
    const product = { spu_public_id: 'x', title: 'Toaster', price: '29.99', href: '/p/x' }

    for (const amount of ['2k+', '461']) {
      const expected = `${soldDisplayLabel(amount)} sold`

      const card = mount(ProductCard, {
        props: { product: { ...product, price_min: 29.99, sold_amount: amount } },
        global: { stubs: { NuxtLink: RouterLinkStub, BaseSkeleton: true } },
      })
      expect(card.get('.product-card__sold').text()).toBe(expected)

      const activityCard = mount(ActivityProductCard, {
        props: { product: { ...product, sold_amount: amount } },
        global: { stubs: { NuxtLink: RouterLinkStub } },
      })
      expect(activityCard.get('.activity-card__sold').text()).toBe(expected)

      expect(merchantSoldLabel({ sold_amount: amount })).toBe(soldDisplayLabel(amount))
    }
  })

  it('空值时商品卡 / 活动卡不渲染已售段', () => {
    const product = { spu_public_id: 'x', title: 'Toaster', price: '29.99', href: '/p/x' }

    const card = mount(ProductCard, {
      props: { product: { ...product, price_min: 29.99, sold_amount: null } },
      global: { stubs: { NuxtLink: RouterLinkStub, BaseSkeleton: true } },
    })
    expect(card.find('.product-card__sold').exists()).toBe(false)
    expect(card.text()).not.toMatch(/\dsold|sold\b/)

    const activityCard = mount(ActivityProductCard, {
      props: { product: { ...product, sold_amount: '' } },
      global: { stubs: { NuxtLink: RouterLinkStub } },
    })
    expect(activityCard.find('.activity-card__sold').exists()).toBe(false)
  })
})
