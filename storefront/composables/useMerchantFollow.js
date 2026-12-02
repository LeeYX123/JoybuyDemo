import { ref } from 'vue'
import { navigateTo, useRoute } from '#imports'

import { useBuyerAuth } from './useBuyerAuth'
import { useLocale } from './useLocale'
import { useUiToast } from './useUiToast'

// 「商家页面」关注商家（文档07 C-14，2026-12-02）。
//
// 后端契约（与本文件一一对应）：
//   GET    /api/v1/merchants/<public_id>          → 含 follower_count / is_following
//   POST   /api/v1/merchants/<public_id>/follow   → { follower_count, is_following: true }
//   DELETE /api/v1/merchants/<public_id>/follow   → { follower_count, is_following: false }
//
// 口径：
//   · 关注数**只认服务端**：点击时先乐观 ±1 让按钮/数字立刻响应，成功后一律用
//     响应里的 follower_count 覆盖（不做本地长期缓存，刷新即回到服务端口径）；
//   · 失败（网络/CSRF/非 200）→ 回滚到点击前的状态并提示，绝不留半截状态；
//   · 幂等：pending 期间按钮 disabled 且再点直接返回，保证「连续点击只 +1」
//     （后端另有 (buyer, merchant) 唯一约束兜底）；
//   · 未登录点击 → 跳登录并带 next=当前商家页地址，登录后回跳该商家页面。
export function useMerchantFollow() {
  const { isAuthenticated } = useBuyerAuth()
  const { t } = useLocale()
  const { show } = useUiToast()
  const route = useRoute()

  const isFollowing = ref(false)
  const followerCount = ref(0)
  const pending = ref(false)
  // 「连续点击只 +1」的第二道闸：请求刚落地后的极短窗口内也吃掉点击。
  // 只有 in-flight 的 disabled 不足以覆盖「接口很快返回 + 用户连点」——那时第二次
  // 点击会把状态又切回去（等于 +0）。400ms 内视为同一次操作。
  const TOGGLE_GUARD_MS = 400
  let lastSettledAt = 0

  /**
   * 用商家详情接口的返回初始化关注状态。
   * 兼容后端尚未上线新字段的过渡期：`follower_count` 缺失时退回旧的
   * `followers_total`，`is_following` 缺失按未关注处理。
   */
  function hydrate(merchant) {
    if (!merchant) return
    isFollowing.value = Boolean(merchant.is_following)
    const count = Number(merchant.follower_count ?? merchant.followers_total ?? 0)
    followerCount.value = Number.isFinite(count) && count > 0 ? count : 0
  }

  function applyServerState(payload, fallbackFollowing) {
    if (!payload || typeof payload !== 'object' || payload.error) {
      // 后端未回 follower_count 时至少把按钮状态定下来，数字保留乐观值。
      if (typeof fallbackFollowing === 'boolean') isFollowing.value = fallbackFollowing
      return
    }
    if (typeof payload.is_following === 'boolean') isFollowing.value = payload.is_following
    else if (typeof fallbackFollowing === 'boolean') isFollowing.value = fallbackFollowing
    if (payload.follower_count !== undefined && payload.follower_count !== null) {
      const next = Number(payload.follower_count)
      if (Number.isFinite(next)) followerCount.value = Math.max(0, next)
    }
  }

  function loginTarget() {
    const next = route.fullPath || route.path || '/'
    return `/auth/login?next=${encodeURIComponent(next)}`
  }

  async function csrfToken() {
    try {
      const session = await $fetch('/api/v1/auth/buyer/session', {
        credentials: 'include',
        ignoreResponseError: true,
      })
      return session?.csrf_token || ''
    } catch {
      return ''
    }
  }

  /**
   * 关注 / 取消关注（同一入口）。publicId = 商家 public_id（JYM…）。
   * @returns {Promise<boolean>} 最终是否处于「已关注」状态（失败时为原状态）
   */
  async function toggle(publicId) {
    const id = String(publicId || '')
    if (!id) return isFollowing.value
    // 连续点击只算一次：请求未落地前 disabled，落地后 400ms 内也忽略。
    if (pending.value) return isFollowing.value
    if (typeof performance !== 'undefined' && performance.now() - lastSettledAt < TOGGLE_GUARD_MS) {
      return isFollowing.value
    }

    if (!isAuthenticated.value) {
      // 未登录不是错误：跳登录并保留回跳地址（回跳到该商家页面）。
      await navigateTo(loginTarget())
      return isFollowing.value
    }

    const wasFollowing = isFollowing.value
    const wasCount = followerCount.value
    const nextFollowing = !wasFollowing

    // 乐观更新：按钮立刻翻转，关注数 ±1（取消到 0 为止，不出现负数）。
    isFollowing.value = nextFollowing
    followerCount.value = nextFollowing ? wasCount + 1 : Math.max(0, wasCount - 1)
    pending.value = true

    try {
      const response = await $fetch(`/api/v1/merchants/${encodeURIComponent(id)}/follow`, {
        method: nextFollowing ? 'POST' : 'DELETE',
        headers: { 'X-CSRFToken': await csrfToken() },
        credentials: 'include',
        ignoreResponseError: true,
      })
      if (response?.error?.code === 'BUYER_AUTH_REQUIRED') {
        // 服务端判定未登录（会话过期）：回滚并走登录，不留错误提示。
        isFollowing.value = wasFollowing
        followerCount.value = wasCount
        await navigateTo(loginTarget())
        return wasFollowing
      }
      if (response?.error) throw new Error(response.error.code || 'follow')
      applyServerState(response, nextFollowing)
      return isFollowing.value
    } catch {
      isFollowing.value = wasFollowing
      followerCount.value = wasCount
      show(t('merchant.followFailed'), { type: 'error' })
      return wasFollowing
    } finally {
      pending.value = false
      if (typeof performance !== 'undefined') lastSettledAt = performance.now()
    }
  }

  return { isFollowing, followerCount, pending, hydrate, toggle }
}
