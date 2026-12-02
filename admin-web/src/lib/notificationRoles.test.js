import { describe, expect, it } from 'vitest'

import { replyAuthorLabel, replyRoleKey, replyRoleLabel } from './notificationRoles'

// #5（2026-12-02）：对话记录的角色署名——买家侧必须是【买家】，
// 不能显示成【平台 · 超级管理员】。
describe('notificationRoles', () => {
  it('买家侧署名「买家 · 买家昵称」，昵称缺失时只显示「买家」', () => {
    const reply = { role: 'BUYER', author: 'user8219urvy', content: '好评' }
    expect(replyRoleLabel(reply)).toBe('买家')
    expect(replyAuthorLabel(reply)).toBe('user8219urvy')
    expect(replyAuthorLabel({ role: 'BUYER', author: '' })).toBe('')
  })

  it('平台 / 商家署名保持原样（作者名照常展示）', () => {
    expect(replyRoleLabel({ role: 'PLATFORM', author: '超级管理员' })).toBe('平台')
    expect(replyAuthorLabel({ role: 'PLATFORM', author: '超级管理员' })).toBe('超级管理员')
    expect(replyRoleLabel({ role: 'MERCHANT', author: '电子星星' })).toBe('商家')
    expect(replyAuthorLabel({ role: 'MERCHANT', author: '电子星星' })).toBe('电子星星')
  })

  it('大小写/缺省容错：未知角色按商家兜底，空作者显示破折号', () => {
    expect(replyRoleKey({ role: 'buyer' })).toBe('BUYER')
    expect(replyRoleKey({ role: '' })).toBe('MERCHANT')
    expect(replyRoleKey({})).toBe('MERCHANT')
    expect(replyAuthorLabel({ role: 'MERCHANT', author: '' })).toBe('—')
  })
})
