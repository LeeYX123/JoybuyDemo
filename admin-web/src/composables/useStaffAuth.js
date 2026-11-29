import { computed, ref } from 'vue'

import { API_ORIGIN_PREFIX, apiRequest } from '@/lib/api'

// Staff session state backed by WP-06 cookie sessions (email + password login).
const session = ref({ authenticated: false, staff: null, permissions: [] })
const loaded = ref(false)
// 2026-11-29：当前浏览器只有商家端登录态（无平台权限）时的原因标记，
// 路由守卫据此带 ?reason=merchant-session 跳登录页。
const blockedReason = ref('')

const MERCHANT_SESSION_REASON = 'merchant-session'

// 平台权限码形如 `module.view` / `module.manage`；一个都没有说明这不是
// 可用的平台账号（典型是「切换商家端」留下的商家 StaffAccount）。
function hasPlatformPermission(staffPayload) {
  const codes = staffPayload?.permissions || []
  return codes.some((code) => code.endsWith('.view') || code.endsWith('.manage'))
}

// 三端会话隔离后，管理端 cookie 读不到时无法从自己这边判断原因；
// 用商家端自己的会话端点做一次只读探测（商家端点只认 STAFF cookie，
// 不共享身份，只回答「这个浏览器有没有商家端登录态」）。
async function hasMerchantSession() {
  try {
    const response = await fetch(`${API_ORIGIN_PREFIX}/merchant/session`, {
      credentials: 'include',
      headers: { Accept: 'application/json' },
    })
    if (!response.ok) return false
    const payload = await response.json()
    return payload?.authenticated === true
  } catch {
    return false
  }
}

export function useStaffAuth() {
  const isAuthenticated = computed(() => session.value.authenticated)
  const staff = computed(() => session.value.staff)
  const permissions = computed(() => new Set(session.value.staff?.permissions || []))

  async function loadSession() {
    try {
      const payload = await apiRequest('/auth/session')
      if (payload?.authenticated && !hasPlatformPermission(payload.staff)) {
        // authenticated 但没有任何平台权限 → 不可用会话：清空本地状态，
        // 让守卫走登录页，而不是进后台后落到「暂无可用模块」。
        // 保留 csrf_token，登录页仍需要它（WP-06 写操作强制 CSRF）。
        blockedReason.value = MERCHANT_SESSION_REASON
        session.value = { ...payload, authenticated: false, staff: null, permissions: [] }
      } else {
        if (payload?.authenticated) {
          blockedReason.value = ''
        } else {
          blockedReason.value = (await hasMerchantSession()) ? MERCHANT_SESSION_REASON : ''
        }
        session.value = payload
      }
    } catch {
      blockedReason.value = ''
      session.value = { authenticated: false, staff: null, permissions: [] }
    }
    loaded.value = true
    return session.value
  }

  async function login(email, password) {
    // The login page is a public route, so the guard never loaded a session;
    // load it first to set the csrftoken cookie and obtain the CSRF token
    // (WP-06 requires CSRF on all admin writes).
    const fresh = await loadSession()
    const response = await apiRequest('/auth/login', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': fresh.csrf_token || '',
      },
      body: JSON.stringify({ email, password }),
    })
    await loadSession()
    return response
  }

  async function logout() {
    try {
      await apiRequest('/auth/logout', {
        method: 'POST',
        headers: { 'X-CSRFToken': session.value.csrf_token || '' },
      })
    } finally {
      session.value = { authenticated: false, staff: null, permissions: [] }
    }
  }

  function hasPermission(code) {
    return permissions.value.has(code)
  }

  // A16：只有查看权限的角色也要能看到菜单（写操作由接口 403 兜底）。
  function canView(module) {
    return permissions.value.has(`${module}.view`) || permissions.value.has(`${module}.manage`)
  }

  // 模块目录里的访问/写权限判定，供页面按权限隐藏按钮。
  function canWrite(permission) {
    return permissions.value.has(permission)
  }

  return {
    session,
    isAuthenticated,
    staff,
    permissions,
    loaded,
    blockedReason,
    loadSession,
    login,
    logout,
    hasPermission,
    canView,
    canWrite,
  }
}
