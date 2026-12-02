import { describe, expect, it } from 'vitest'

import { resolveLocaleCode } from '../composables/useLocale'

// 迭代文档07 C-11 / C-02（2026-12-02 修正）：最终语言优先级
//   cookie（本机最近一次显式选择）> 账号 last_locale > 默认 en-GB。
//
// 触发这个缺陷的真实链路：商家端 `setLang()` 写同域 cookie `joybuy-locale=zh-CN`，
// 购物端刷新时若让账号字段（该买家落库的仍是 `en`）盖住 cookie，商家端切的中文
// 就永远不生效。cookie 才是「同一浏览器里人刚点过」的事实，账号值只用于新设备/
// 清缓存后的初始值。
describe('locale priority: cookie > account > default', () => {
  it('lets the local cookie win over the account last_locale', () => {
    // 商家端刚切成中文（cookie=zh-CN），账号里仍是旧值 en → 取中文。
    expect(resolveLocaleCode({ cookie: 'zh-CN', account: 'en' })).toBe('zh-CN')
    expect(resolveLocaleCode({ cookie: 'zh-CN', account: 'en-GB' })).toBe('zh-CN')
    // 反向同样成立：购物端切英文，商家端 cookie 已是 en-GB。
    expect(resolveLocaleCode({ cookie: 'en-GB', account: 'zh' })).toBe('en-GB')
  })

  it('falls back to the account value when the cookie is missing', () => {
    // 新设备 / 清缓存：只有账号值可用。
    expect(resolveLocaleCode({ cookie: '', account: 'en' })).toBe('en-GB')
    expect(resolveLocaleCode({ account: 'zh' })).toBe('zh-CN')
    expect(resolveLocaleCode({ cookie: undefined, account: 'fr' })).toBe('fr-FR')
  })

  it('defaults to en-GB when neither side has a value', () => {
    expect(resolveLocaleCode({})).toBe('en-GB')
    expect(resolveLocaleCode({ cookie: null, account: '' })).toBe('en-GB')
    // 非法值不算「用户选择」，继续往下一级回落。
    expect(resolveLocaleCode({ cookie: 'xx-YY', account: 'ja' })).toBe('ja-JP')
    expect(resolveLocaleCode({ cookie: 'xx-YY', account: 'yy' })).toBe('en-GB')
  })
})
