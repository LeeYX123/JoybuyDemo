import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import { messages } from '../locales/messages'
import AppFooter from './AppFooter.vue'

// 需求 12.1（批次 E）→ 需求 16.5（批次 S）→ 文档 04 C08：页脚 1:1 复刻真站 footer_jdiFooter，
// 三列 9 链接（Get to know us 2 / Our policies 5 / Let us help you 2；Joybuy 新闻已整页删除），
// 全部指向本地内容页 /pages/<slug>；© 行保留，演示/法规声明已于 2026-12-05 按用户要求全语言删除。
const NuxtLinkStub = {
  name: 'NuxtLinkStub',
  props: ['to'],
  template: '<a :href="to"><slot /></a>',
}

function mountFooter() {
  return mount(AppFooter, { global: { stubs: { NuxtLink: NuxtLinkStub } } })
}

describe('AppFooter', () => {
  it('renders the three real-site columns with their links', () => {
    const wrapper = mountFooter()
    const titles = wrapper.findAll('.footer-column__title').map((node) => node.text())
    expect(titles).toEqual(['Get to know us', 'Our policies', 'Let us help you'])
    expect(wrapper.findAll('.footer-column__link').length).toBe(9)
  })

  it('links every footer entry to its local content page slug', () => {
    const wrapper = mountFooter()
    const hrefs = wrapper.findAll('.footer-column__link').map((node) => node.attributes('href'))
    expect(hrefs).toEqual([
      '/pages/contact-us',
      '/pages/about-us',
      '/pages/cookie-policy',
      '/pages/privacy-policy',
      '/pages/terms-conditions',
      '/pages/terms-of-use',
      '/pages/accessibility-statement',
      '/pages/payment-and-invoice',
      '/pages/returns-and-refunds',
    ])
  })

  it('drops JoyPlus and keeps the policy + help columns per requirement 16.5', () => {
    const wrapper = mountFooter()
    const hrefs = wrapper.findAll('.footer-column__link').map((node) => node.attributes('href'))
    const labels = wrapper.findAll('.footer-column__link').map((node) => node.text())
    expect(hrefs).not.toContain('/pages/joyplus')
    expect(labels).not.toContain('JoyPlus')
    expect(labels).toContain('Terms of Sale')
    expect(labels).toContain('Accessibility Statement')
    expect(labels).toContain('Payment and invoice')
    expect(labels).toContain('Returns and refunds')
  })

  it('renders the real-site top row, newsletter, app QR and We support row', () => {
    const wrapper = mountFooter()
    // 需求 13.6（批次 M）：顶行（logo+口号 / 语言·货币·国家）与中部（订阅 + App 下载）
    // 注释不渲染（代码保留），We support 支付行保留。
    expect(wrapper.find('.footer-top').exists()).toBe(false)
    expect(wrapper.find('.footer-top__slogan').exists()).toBe(false)
    expect(wrapper.find('.footer-middle').exists()).toBe(false)
    expect(wrapper.find('.footer-middle__qr').exists()).toBe(false)
    // 2026-11-28 起 We support 行是 11 个官方品牌 logo（8 卡组织 + Google Pay/
    // PayPal/Klarna，见 AppFooter.paymentBrands）；旧断言 7 已过期。
    expect(wrapper.findAll('.footer-support__icon').length).toBe(11)
  })

  // 2026-12-05（用户拍板）：页脚底部的 demo / 法规声明段落全语言删除（对应 i18n 键一并移除），
  // 且不得用真站 FCA 声明原文回填。
  it('renders no demo or legal disclaimer in the footer', () => {
    const wrapper = mountFooter()
    expect(wrapper.find('.footer-legal').exists()).toBe(false)
    const text = wrapper.text()
    expect(text).not.toContain('demo replica')
    expect(text).not.toContain('Demo project')
    expect(text).not.toContain('Joyfumi Limited')
    expect(text).not.toContain('内部研究演示项目')
    // 页脚其余部分不受影响：© 行与 We support 行仍在。
    expect(wrapper.find('.footer-bottom__copyright').exists()).toBe(true)
    expect(wrapper.find('.footer-support').exists()).toBe(true)
  })

  it('drops the disclaimer keys from every locale', () => {
    for (const locale of Object.keys(messages)) {
      expect(messages[locale], locale).not.toHaveProperty('footer.legal')
      expect(messages[locale], locale).not.toHaveProperty('footer.disclaimer')
    }
  })

  // 需求 17.4：三栏条目间距收紧为真站节奏（14px 字号、列表 gap 16px、
  // 相邻链接 y 差 37px）。间距值属计算样式，vitest（happy-dom，css 不注入）
  // 测不到，由 Playwright e2e 实测相邻链接 y 差值；这里断言承载结构完整。
  it('keeps the tightened column list structure for the real-site rhythm', () => {
    const wrapper = mountFooter()
    const lists = wrapper.findAll('.footer-column__list')
    expect(lists.length).toBe(3)
    // 每栏条目数与 16.5 → 文档 04 C08 口径一致（2 / 5 / 2，Joybuy 新闻入口已删），
    // 条目仍为链接元素。
    expect(lists.map((list) => list.findAll('.footer-column__link').length)).toEqual([2, 5, 2])
  })
})
