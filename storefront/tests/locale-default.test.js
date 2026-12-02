import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'

import { describe, expect, it, vi } from 'vitest'

import {
  DEFAULT_LOCALE_CODE,
  LOCALE_COOKIE_NAME,
  normalizeLocaleCode,
  toAccountLocaleCode,
} from '../composables/useLocale'

// 迭代文档07 C-11 / C-02：语言优先级链 = cookie（本机最近一次显式选择）> 账号
// last_locale > 默认 en（2026-12-02 修正，顺序断言见 tests/locale-priority.test.js）。
// 明确**去掉**「浏览器语言请求头」这一级，浏览器语言不再参与任何判断。

const setLocaleSpy = vi.hoisted(() => vi.fn())

vi.mock('../composables/useLocale', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    useLocale: () => ({
      localeCode: { value: 'en-GB' },
      setLocale: setLocaleSpy,
    }),
  }
})

function listFiles(dir) {
  return readdirSync(dir).flatMap((entry) => {
    const full = join(dir, entry)
    return statSync(full).isDirectory() ? listFiles(full) : [full]
  })
}

describe('default locale (C-11)', () => {
  it('defaults to en-GB and normalises short codes', () => {
    expect(DEFAULT_LOCALE_CODE).toBe('en-GB')
    expect(LOCALE_COOKIE_NAME).toBe('joybuy-locale')
    expect(normalizeLocaleCode('fr')).toBe('fr-FR')
    expect(normalizeLocaleCode('FR')).toBe('fr-FR')
    expect(normalizeLocaleCode('fr-fr')).toBe('fr-FR')
    expect(normalizeLocaleCode('zh')).toBe('zh-CN')
    expect(normalizeLocaleCode('en')).toBe('en-GB')
    expect(normalizeLocaleCode('')).toBe('')
    expect(normalizeLocaleCode('xx-YY')).toBe('')
  })

  // C-02 契约：账号字段存短码（后端 BUYER_LOCALES = en/zh/fr/de/nl/ja/ko），
  // cookie 存 BCP-47（en-GB/fr-FR…），两个方向都由 useLocale 统一转换。
  it('posts the short code to the account API', () => {
    expect(toAccountLocaleCode('fr-FR')).toBe('fr')
    expect(toAccountLocaleCode('en-GB')).toBe('en')
    expect(toAccountLocaleCode('zh-CN')).toBe('zh')
    expect(toAccountLocaleCode('')).toBe('')
  })

  it('never reads the browser language anywhere in the runtime code', () => {
    const roots = ['composables', 'plugins', 'middleware', 'utils', 'layouts'].map((dir) =>
      join(__dirname, '..', dir),
    )
    const offenders = []
    for (const root of roots) {
      for (const file of listFiles(root)) {
        if (!file.endsWith('.js')) continue
        const source = readFileSync(file, 'utf8')
        // 关键词拆开拼接，避免本测试文件自己被同一条 grep 命中。
        const browserLanguage = new RegExp(['Accept', 'Language'].join('-') + '|navigator' + String.raw`\.` + 'language', 'i')
        if (browserLanguage.test(source)) {
          offenders.push(file)
        }
      }
    }
    expect(offenders).toEqual([])
  })

  it('uses ?lang= only when it maps to a known locale', async () => {
    globalThis.defineNuxtRouteMiddleware = (handler) => handler
    const { default: middleware } = await import('../middleware/locale.global')

    setLocaleSpy.mockClear()
    middleware({ query: {} })
    middleware({ query: { lang: 'zz' } })
    expect(setLocaleSpy).not.toHaveBeenCalled()

    middleware({ query: { lang: 'fr' } })
    expect(setLocaleSpy).toHaveBeenCalledWith('fr-FR')

    // 已经是当前语言时不再重复写（避免每次导航都触发一次账号回写）。
    setLocaleSpy.mockClear()
    middleware({ query: { lang: 'en' } })
    expect(setLocaleSpy).not.toHaveBeenCalled()
  })
})
