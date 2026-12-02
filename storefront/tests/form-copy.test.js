import { describe, expect, it } from 'vitest'

import { FORM_COPY_LOCALES, formCopy } from '../utils/formCopy'

// 用户可见文案必须 7 语种齐全（团队铁律）：新增键最容易只补中英文，
// 这里对 formCopy 的每个语种做一次"键必须存在且非空"的守卫。
const REQUIRED_KEYS = ['showPassword', 'hidePassword', 'emailRegistered', 'goToSignIn']

describe('formCopy 7 语种完整性', () => {
  it('covers en/zh/de/fr/nl/ja/ko', () => {
    expect(FORM_COPY_LOCALES.sort()).toEqual(['de', 'en', 'fr', 'ja', 'ko', 'nl', 'zh'])
  })

  it('has every copy key in every locale', () => {
    const missing = []
    for (const locale of FORM_COPY_LOCALES) {
      const copy = formCopy(locale)
      for (const key of REQUIRED_KEYS) {
        if (!copy[key] || !String(copy[key]).trim()) missing.push(`${locale}.${key}`)
      }
    }
    expect(missing).toEqual([])
  })

  it('keeps the requested Chinese wording for a registered email', () => {
    expect(formCopy('zh').emailRegistered).toBe('该邮箱已注册，请直接登录。')
    expect(formCopy('zh').goToSignIn).toBe('去登录')
  })

  it('normalises region codes and falls back to English for unknown locales', () => {
    expect(formCopy('zh-CN').goToSignIn).toBe('去登录')
    expect(formCopy('xx-YY').goToSignIn).toBe(formCopy('en').goToSignIn)
  })
})
