import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'

import ImageLightbox from '../components/chat/ImageLightbox.vue'

// 迭代05 X2-02：图片查看器行为（滚轮缩放 0.5x–5x、双击复位、←/→ 切换、Esc 关闭、
// 关闭后不残留遮罩/不锁滚动）。
const IMAGES = ['/media/chats/a.png', '/media/chats/b.png', '/media/chats/c.png']
let wrapper

function mountLightbox(overrides = {}) {
  wrapper = mount(ImageLightbox, {
    props: { open: true, images: IMAGES, index: 0, ...overrides },
    attachTo: document.body,
  })
  return wrapper
}

function currentScale() {
  const transform = document.querySelector('.lightbox__image')?.style.transform || ''
  const match = transform.match(/scale\(([-\d.]+)\)/)
  return match ? Number(match[1]) : 1
}

afterEach(() => {
  wrapper?.unmount()
  wrapper = null
  document.body.style.overflow = ''
})

describe('ImageLightbox (X2-02)', () => {
  it('renders the current image with a counter and locks page scroll', async () => {
    mountLightbox()
    await wrapper.vm.$nextTick()

    expect(document.querySelector('.lightbox__image').getAttribute('src')).toBe(IMAGES[0])
    expect(document.querySelector('[data-testid="image-lightbox-counter"]').textContent).toContain(
      '1 / 3',
    )
    expect(document.body.style.overflow).toBe('hidden')
  })

  it('zooms with the wheel between 0.5x and 5x', async () => {
    mountLightbox()
    // Teleport 到 body：事件要打到 document 里的真实节点（bubbles 才会触发监听）。
    const overlay = document.querySelector('.lightbox')

    for (let index = 0; index < 80; index += 1) {
      overlay.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, bubbles: true, cancelable: true }))
    }
    await wrapper.vm.$nextTick()
    expect(currentScale()).toBe(5)

    for (let index = 0; index < 120; index += 1) {
      overlay.dispatchEvent(new WheelEvent('wheel', { deltaY: 100, bubbles: true, cancelable: true }))
    }
    await wrapper.vm.$nextTick()
    expect(currentScale()).toBe(0.5)
  })

  it('resets to 1x on double click', async () => {
    mountLightbox()
    document
      .querySelector('.lightbox')
      .dispatchEvent(new WheelEvent('wheel', { deltaY: -100, bubbles: true, cancelable: true }))
    await wrapper.vm.$nextTick()
    expect(currentScale()).toBeGreaterThan(1)

    document
      .querySelector('[data-testid="image-lightbox-stage"]')
      .dispatchEvent(new MouseEvent('dblclick', { bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(currentScale()).toBe(1)
  })

  it('switches images with ← / → and emits the new index', async () => {
    mountLightbox()

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('update:index')?.at(-1)).toEqual([1])

    await wrapper.setProps({ index: 1 })
    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('update:index')?.at(-1)).toEqual([0])
  })

  it('closes on Esc and restores page scrolling without leaving an overlay', async () => {
    mountLightbox()

    document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await wrapper.vm.$nextTick()
    expect(wrapper.emitted('close')).toBeTruthy()

    await wrapper.setProps({ open: false })
    expect(document.body.style.overflow).toBe('')
    expect(document.querySelector('.lightbox')).toBeNull()
  })
})
