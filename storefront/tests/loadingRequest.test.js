import { describe, expect, it } from 'vitest'

import { shouldTrackLoadingRequest } from '../utils/loadingRequest'

describe('shouldTrackLoadingRequest', () => {
  it('前台数据请求触发 loading', () => {
    expect(shouldTrackLoadingRequest('/api/v1/search?q=tv')).toBe(true)
    expect(shouldTrackLoadingRequest('/api/v1/products/abc')).toBe(true)
    expect(shouldTrackLoadingRequest('/api/v1/account/orders?page=1')).toBe(true)
  })

  it('聊天/通知/购物车/会话轮询不触发', () => {
    expect(shouldTrackLoadingRequest('/api/v1/account/support-chat/messages')).toBe(false)
    expect(shouldTrackLoadingRequest('/api/v1/account/merchant-chat/threads')).toBe(false)
    expect(shouldTrackLoadingRequest('/api/v1/account/chat/unread?sync=1')).toBe(false)
    expect(shouldTrackLoadingRequest('/api/v1/account/notifications?page=1')).toBe(false)
    expect(shouldTrackLoadingRequest('/api/v1/cart')).toBe(false)
    expect(shouldTrackLoadingRequest('/api/v1/auth/buyer/session')).toBe(false)
  })

  it('PDP 内切规格（带 sku）不触发，首屏详情仍触发', () => {
    expect(
      shouldTrackLoadingRequest(
        '/api/v1/products/01a68f7b-d537-4f16-bf5f-df17bdfed6bd?market=GB&locale=en-GB&sku=9c6cdebc-570b-456f-9f7f-2f932b61fe89',
      ),
    ).toBe(false)
    expect(
      shouldTrackLoadingRequest('/api/v1/products/01a68f7b-d537-4f16-bf5f-df17bdfed6bd?market=GB&locale=en-GB'),
    ).toBe(true)
  })

  it('非 API 请求不触发', () => {
    expect(shouldTrackLoadingRequest('/media/products/a.png')).toBe(false)
    expect(shouldTrackLoadingRequest('')).toBe(false)
  })
})
