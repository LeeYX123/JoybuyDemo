import { beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick, ref } from 'vue'

// 购物端「切换语言 = 整体切换（整页刷新）」口径（2026-12-04）：
//   - setLocale 默认**不**刷新（登录后对齐账号语言、?lang= 中间件都必须保持无刷新，
//     否则登录回跳会刷新循环）；
//   - 只有显式 `{ reload: true }`（用户从下拉切换）且语言真的变化时才刷新；
//   - 刷新发生在账号 locale POST 之后（否则 unload 会中断请求）。

const cookieRef = vi.hoisted(() => ({ current: null }))
const sessionRef = vi.hoisted(() => ({ current: null }))

vi.mock('#imports', async () => {
  const { ref: vueRef } = await import('vue')
  cookieRef.current = vueRef('zh-CN')
  sessionRef.current = vueRef(null)
  return {
    useCookie: () => cookieRef.current,
    useState: () => sessionRef.current,
  }
})

import {
  isClientRuntime,
  shouldReloadLocale,
  useLocale,
  withoutLocaleQuery,
} from '../composables/useLocale'
import { useMarketLocale } from '../composables/useMarketLocale'

function stubReload() {
  const spy = vi.fn()
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: { ...window.location, reload: spy, hostname: 'localhost' },
  })
  return spy
}

describe('shouldReloadLocale（纯函数）', () => {
  it('默认不刷新', () => {
    expect(shouldReloadLocale({ previous: 'zh-CN', next: 'en-GB', client: true })).toBe(false)
    expect(
      shouldReloadLocale({ reload: false, previous: 'zh-CN', next: 'en-GB', client: true }),
    ).toBe(false)
  })

  it('显式 reload + 语言变化 + 浏览器端才刷新', () => {
    expect(
      shouldReloadLocale({ reload: true, previous: 'zh-CN', next: 'en-GB', client: true }),
    ).toBe(true)
  })

  it('同语言不刷新（下拉重复选中同一项）', () => {
    expect(
      shouldReloadLocale({ reload: true, previous: 'zh-CN', next: 'zh-CN', client: true }),
    ).toBe(false)
  })

  it('服务端（client=false）与未知语言都不刷新', () => {
    expect(
      shouldReloadLocale({ reload: true, previous: 'zh-CN', next: 'en-GB', client: false }),
    ).toBe(false)
    expect(shouldReloadLocale({ reload: true, previous: 'zh-CN', next: '', client: true })).toBe(
      false,
    )
  })
})

describe('withoutLocaleQuery（刷新前清掉 ?lang）', () => {
  it('去掉 lang，保留 path / 其他 query / hash', () => {
    expect(withoutLocaleQuery('http://localhost:3000/p/x?lang=zh&a=1#top')).toBe('/p/x?a=1#top')
    expect(withoutLocaleQuery('http://localhost:3000/c/electronics?lang=zh')).toBe('/c/electronics')
  })

  it('没有 lang 或非法 URL 时返回空串（不跳转、不改 URL）', () => {
    expect(withoutLocaleQuery('http://localhost:3000/c/electronics')).toBe('')
    expect(withoutLocaleQuery('not a url')).toBe('')
  })
})

describe('setLocale 刷新行为', () => {
  let reloadSpy

  beforeEach(() => {
    reloadSpy = stubReload()
    cookieRef.current.value = 'zh-CN'
    sessionRef.current.value = null
  })

  it('happy-dom 下被识别为浏览器运行时', () => {
    expect(isClientRuntime()).toBe(true)
  })

  it('默认（无 reload 选项）只写 cookie，不刷新', () => {
    const { setLocale } = useLocale()
    setLocale('en-GB')
    expect(cookieRef.current.value).toBe('en-GB')
    expect(reloadSpy).not.toHaveBeenCalled()
  })

  it('reload: true 且语言变化 → 整页刷新（等 cookie 写入后再刷新）', async () => {
    const { setLocale } = useLocale()
    setLocale('en-GB', { reload: true })
    expect(cookieRef.current.value).toBe('en-GB')
    // reload 排在 nextTick 之后（useCookie 的写入是 watch 驱动的）。
    expect(reloadSpy).not.toHaveBeenCalled()
    await nextTick()
    expect(reloadSpy).toHaveBeenCalledTimes(1)
  })

  it('reload: true 但语言未变化 → 不刷新，且不清 cookie', async () => {
    const before = document.cookie
    const { setLocale } = useLocale()
    setLocale('zh-CN', { reload: true })
    await nextTick()
    expect(reloadSpy).not.toHaveBeenCalled()
    expect(cookieRef.current.value).toBe('zh-CN')
    expect(document.cookie).toBe(before)
  })

  it('已登录：刷新发生在账号 locale POST 之后（先落库再整页刷新）', async () => {
    sessionRef.current.value = { authenticated: true, account: { last_locale: 'zh' } }
    const order = []
    const fetchSpy = vi.fn(() => {
      order.push('post')
      return Promise.resolve({ ok: true })
    })
    vi.stubGlobal('$fetch', fetchSpy)
    reloadSpy.mockImplementation(() => order.push('reload'))

    const { setLocale } = useLocale()
    setLocale('en-GB', { reload: true })

    // `post` 只是记录「请求已发出」，真正的刷新必须排在响应之后。
    expect(order).toEqual(['post'])
    await Promise.resolve()
    await Promise.resolve()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(fetchSpy).toHaveBeenCalledTimes(1)
    expect(order).toEqual(['post', 'reload'])
    vi.unstubAllGlobals()
  })

  it('下拉入口（setMarketLocale）默认带 reload，登录页可传 reload:false', async () => {
    const { setMarketLocale, availableLocales } = useMarketLocale()
    expect(availableLocales.value.map((item) => item.code)).toContain('en-GB')

    setMarketLocale('en-GB')
    await nextTick()
    expect(reloadSpy).toHaveBeenCalledTimes(1)

    reloadSpy.mockClear()
    cookieRef.current.value = 'zh-CN'
    setMarketLocale('en-GB', { reload: false })
    await nextTick()
    expect(cookieRef.current.value).toBe('en-GB')
    expect(reloadSpy).not.toHaveBeenCalled()
  })
})
