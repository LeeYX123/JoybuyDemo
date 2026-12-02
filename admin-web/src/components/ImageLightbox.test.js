import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'

import ImageLightbox from './ImageLightbox.vue'

// #3（2026-12-02）：图片查看器行为与商家端 openImageViewer 对齐。
// 关键断言：点 stage 空白 emit close、点 img 不关闭、Esc 关闭、多图计数 + 左右切换。
const IMAGES = ['https://cdn.test/a.png', 'https://cdn.test/b.png', 'https://cdn.test/c.png']

function mountBox(props = {}) {
  return mount(ImageLightbox, {
    props: { images: IMAGES, startIndex: 0, ...props },
    attachTo: document.body,
  })
}

afterEach(() => {
  document.body.innerHTML = ''
  document.body.classList.remove('lightbox-locked')
  document.body.style.top = ''
})

describe('ImageLightbox', () => {
  it('点空白（stage）关闭', async () => {
    const wrapper = mountBox()
    await wrapper.find('.lightbox__stage').trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('点图片本身不关闭', async () => {
    const wrapper = mountBox()
    await wrapper.find('.lightbox__img').trigger('click')
    expect(wrapper.emitted('close')).toBeUndefined()
    wrapper.unmount()
  })

  it('点操作条不关闭', async () => {
    const wrapper = mountBox()
    await wrapper.find('.lightbox__counter').trigger('click')
    expect(wrapper.emitted('close')).toBeUndefined()
    wrapper.unmount()
  })

  it('Esc 关闭', async () => {
    const wrapper = mountBox()
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })

  it('多图显示计数并可左右切换', async () => {
    const wrapper = mountBox({ startIndex: 0 })
    expect(wrapper.find('.lightbox__counter').text()).toBe('1 / 3')
    await wrapper.find('[aria-label="上一张"]').trigger('click')
    expect(wrapper.find('.lightbox__counter').text()).toBe('3 / 3')
    await wrapper.find('[aria-label="下一张"]').trigger('click')
    expect(wrapper.find('.lightbox__counter').text()).toBe('1 / 3')
    wrapper.unmount()
  })

  it('关闭 ✕ 在操作条内', async () => {
    const wrapper = mountBox()
    const close = wrapper.find('.lightbox__btn--close')
    expect(close.exists()).toBe(true)
    await close.trigger('click')
    expect(wrapper.emitted('close')).toHaveLength(1)
    wrapper.unmount()
  })
})
