import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'

// ProductCard 是纯展示组件，这里只测价格口径；把会发请求的 composable 全部 stub。
vi.mock('../composables/useCart', () => ({
  useCartActions: () => ({ addItem: vi.fn() }),
}))
vi.mock('../composables/useLocale', () => ({
  useLocale: () => ({ t: (key) => key }),
}))
vi.mock('../composables/useUiToast', () => ({
  useUiToast: () => ({ show: vi.fn() }),
}))
vi.mock('../composables/useWishlist', () => ({
  useWishlist: () => ({
    isFavourite: () => false,
    isPending: () => false,
    ensureLoaded: vi.fn(),
    toggle: vi.fn(),
  }),
}))

import ProductCard from './ProductCard.vue'

const RouterLinkStub = {
  name: 'RouterLinkStub',
  props: ['to'],
  template: '<a :href="to"><slot /></a>',
}

function mountCard(product, props = {}) {
  return mount(ProductCard, {
    props: { product, ...props },
    global: {
      stubs: { NuxtLink: RouterLinkStub, BaseRatingStars: true, BaseSkeleton: true },
    },
  })
}

const baseProduct = {
  spu_public_id: 'spu-sony',
  title: 'Sony BRAVIA 3',
  brand: 'Sony',
  image_path: '',
}

describe('ProductCard price contract', () => {
  // 2026-12-04 规格价（AGENTS.md 定价铁律）：卡片价 = 最低规格价（price_min），
  // 不再是 SPU 零售价，保证与 PDP 默认规格价一致。
  it('shows the lowest spec price (price_min) instead of retail_price', () => {
    const wrapper = mountCard({
      ...baseProduct,
      price_min: '649.0000',
      price_max: '1499.0000',
      retail_price: '999.0000',
    })
    expect(wrapper.get('.product-card__price').text()).toBe('$649.00')
  })

  it('falls back to retail_price when price_min is missing', () => {
    const wrapper = mountCard({
      ...baseProduct,
      price_min: null,
      retail_price: '999.0000',
    })
    expect(wrapper.get('.product-card__price').text()).toBe('$999.00')
  })

  it('keeps retail_price for channel floors that opt into useRetailPrice', () => {
    const wrapper = mountCard(
      { ...baseProduct, price_min: '649.0000', retail_price: '999.0000' },
      { useRetailPrice: true },
    )
    expect(wrapper.get('.product-card__price').text()).toBe('$999.00')
  })
})
