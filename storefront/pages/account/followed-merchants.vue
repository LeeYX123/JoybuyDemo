<script setup>
// 「关注的商家」**列表页**（文档07 C-15，2026-12-02）。
//
// 术语（v3.6 §6.5.0）：本页是「关注的商家列表页」，**不是**商家页面——
// 一行一个商家（复用商家页面顶部商家卡样式），点整行才进该商家的「商家页面」。
//
// 数据：GET /api/v1/account/followed-merchants → { items: [{ public_id, name,
// avatar, followed_at, follower_count }] }
//   · useAsyncData + refresh：取消关注后只 refresh 这一份列表，不整页重载，
//     返回本页时滚动状态因此保留；
//   · 取消关注是**乐观移除**（立刻少一行）＋ 失败时把这一行放回并提示。
import { computed, ref, watch } from 'vue'
import { useAsyncData, useHead, useRequestHeaders, useRuntimeConfig } from '#imports'

import AccountShell from '../../components/account/AccountShell.vue'
import FollowedMerchantsList from '../../components/account/FollowedMerchantsList.vue'
import { useLocale } from '../../composables/useLocale'
import { useUiToast } from '../../composables/useUiToast'

const { t } = useLocale()
const { show } = useUiToast()
const config = useRuntimeConfig()

const listUrl = computed(() =>
  import.meta.server
    ? `${config.apiBaseInternal}/account/followed-merchants`
    : '/api/v1/account/followed-merchants',
)

const { data, status, error, refresh } = await useAsyncData('followed-merchants', () =>
  $fetch(listUrl.value, {
    // SSR 必须把买家的会话 cookie 带上，否则首屏只会拿到「未登录」。
    headers: import.meta.server ? { cookie: useRequestHeaders(['cookie']).cookie || '' } : {},
    credentials: 'include',
    ignoreResponseError: true,
  }),
)

const authRequired = computed(() => {
  const code = data.value?.error?.code
  return code === 'BUYER_AUTH_REQUIRED' || code === 'AUTH_REQUIRED' || code === 'BUYER_AUTH'
})

const loadFailed = computed(() => Boolean(data.value?.error) && !authRequired.value)

// 本地可变列表：取消关注要「立刻少一行」，不能直接改 useAsyncData 的返回值。
const items = ref([])
const pending = ref([])

function syncItems(payload) {
  const rows = Array.isArray(payload) ? payload : payload?.items
  items.value = Array.isArray(rows) ? rows.map((row) => ({ ...row })) : []
}

watch(data, syncItems, { immediate: true })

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

async function unfollow(merchant) {
  const id = String(merchant?.public_id || '')
  if (!id || pending.value.includes(id)) return
  const snapshot = items.value
  const target = snapshot.find((row) => String(row.public_id) === id)
  if (!target) return
  pending.value = [...pending.value, id]
  // 乐观移除：立刻从列表消失（无需手动刷新）。
  items.value = snapshot.filter((row) => String(row.public_id) !== id)
  try {
    const response = await $fetch(`/api/v1/merchants/${encodeURIComponent(id)}/follow`, {
      method: 'DELETE',
      headers: { 'X-CSRFToken': await csrfToken() },
      credentials: 'include',
      ignoreResponseError: true,
    })
    if (response?.error) throw new Error(response.error.code || 'unfollow')
  } catch {
    // 失败：把这一行放回原位，并以服务端为准再对一次账。
    items.value = snapshot
    show(t('followedMerchants.unfollowFailed'), { type: 'error' })
    await refresh()
  } finally {
    pending.value = pending.value.filter((value) => value !== id)
  }
}

useHead(() => ({ title: t('followedMerchants.title') }))
</script>

<template>
  <AccountShell :title="t('followedMerchants.title')">
    <FollowedMerchantsList
      :items="items"
      :pending="pending"
      :status="status"
      :load-failed="loadFailed || Boolean(error)"
      :auth-required="authRequired"
      @unfollow="unfollow"
    />
  </AccountShell>
</template>
