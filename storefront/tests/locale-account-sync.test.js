import { describe, expect, it, vi } from 'vitest'

import { planLocaleSync, syncLocaleOnLogin } from '../composables/useLocale'

// 迭代文档07 C-02（2026-12-02 第二轮）：账号必须真正成为跨设备持久值。
//
// 上一轮把优先级改成 cookie > 账号（为了「商家端切中文 → 购物端跟着变」）之后，
// 切语言写账号 + 登录后按账号对齐这两条都断了。这里锁死四种组合的最终语言与
// 「会不会调写账号接口」：
//
//   cookie | 账号 | 最终 code | 写 cookie | 写账号
//   -------|------|-----------|-----------|--------
//   有     | 空/不同 | cookie  | 否        | 是（cookie 写回账号）
//   有     | 相同 | cookie    | 否        | 否（幂等）
//   无     | 有   | 账号      | 是        | 否（账号已是该值）
//   无     | 空   | 默认 en   | 否        | 否（用户从未选过）
describe('C-02 登录后语言对齐（cookie > 账号，并回写账号）', () => {
  it('有 cookie + 账号为空：以 cookie 为准并写回账号', async () => {
    const writeCookie = vi.fn()
    const writeAccount = vi.fn()
    const plan = await syncLocaleOnLogin({
      cookie: 'zh-CN',
      account: '',
      writeCookie,
      writeAccount,
    })

    expect(plan).toMatchObject({ code: 'zh-CN', writeCookie: false, writeAccount: true })
    expect(writeCookie).not.toHaveBeenCalled()
    // 短码口径由 persistAccountLocale 负责（zh-CN → zh），这里断言"调了、且值是中文"。
    expect(writeAccount).toHaveBeenCalledWith('zh-CN')
  })

  it('有 cookie + 账号是不同的旧值：cookie 赢，并把账号改成 cookie 的值', async () => {
    // 真实链路：商家端 setLang('zh-CN') 写了 cookie，账号里仍存着旧 en。
    const writeAccount = vi.fn()
    const plan = await syncLocaleOnLogin({
      cookie: 'zh-CN',
      account: 'en',
      writeCookie: vi.fn(),
      writeAccount,
    })

    expect(plan.code).toBe('zh-CN')
    expect(plan.writeAccount).toBe(true)
    expect(writeAccount).toHaveBeenCalledWith('zh-CN')
  })

  it('有 cookie + 账号相同：幂等，不发写账号请求', async () => {
    const writeAccount = vi.fn()
    const plan = await syncLocaleOnLogin({
      cookie: 'zh-CN',
      account: 'zh',
      writeCookie: vi.fn(),
      writeAccount,
    })

    expect(plan).toMatchObject({ code: 'zh-CN', writeCookie: false, writeAccount: false })
    expect(writeAccount).not.toHaveBeenCalled()
  })

  it('无 cookie + 账号有值：用账号值初始化 cookie，不重复写账号', async () => {
    const writeCookie = vi.fn()
    const writeAccount = vi.fn()
    const plan = await syncLocaleOnLogin({
      cookie: '',
      account: 'fr',
      writeCookie,
      writeAccount,
    })

    expect(plan).toMatchObject({ code: 'fr-FR', writeCookie: true, writeAccount: false })
    expect(writeCookie).toHaveBeenCalledWith('fr-FR')
    expect(writeAccount).not.toHaveBeenCalled()
  })

  it('无 cookie + 账号为空：什么都不写（保持默认 en-GB）', () => {
    expect(planLocaleSync({ cookie: '', account: '' })).toEqual({
      code: '',
      writeCookie: false,
      writeAccount: false,
    })
    expect(planLocaleSync({})).toEqual({ code: '', writeCookie: false, writeAccount: false })
  })

  it('非法值不当作已选择：落到下一级', () => {
    // cookie=xx-YY 不算"用户选过"，账号 ja 生效。
    expect(planLocaleSync({ cookie: 'xx-YY', account: 'ja' })).toEqual({
      code: 'ja-JP',
      writeCookie: true,
      writeAccount: false,
    })
  })
})
