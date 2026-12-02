<script setup>
// 「关注的商家列表页」的展示层（文档07 C-15）：一行一个商家（不做多列网格），
// 复用商家页面顶部商家卡的尺寸口径（48px 圆头像 / 白底 / 1px 边框 / 10px 圆角）。
//
// 纯展示 + 事件：数据拉取、乐观移除、失败回滚都在页面 / composable 里，
// 这样组件可以单独单测（点整行进店、取消关注、空态、未登录）。
import { useLocale } from '../../composables/useLocale'
import { formatDate } from '../../utils/datetime'

const props = defineProps({
  items: { type: Array, default: () => [] },
  // 正在请求取消关注的 public_id 列表（按钮 disabled）。
  pending: { type: Array, default: () => [] },
  status: { type: String, default: 'success' },
  loadFailed: { type: Boolean, default: false },
  authRequired: { type: Boolean, default: false },
})

const emit = defineEmits(['unfollow'])

const { t, locale } = useLocale()

const SIGN_IN_HREF = '/auth/login?next=%2Faccount%2Ffollowed-merchants'

function shopPath(merchant) {
  // 后端返回 public_id；商家页面路由按 slug，接口给了 slug 时优先用 slug。
  return `/merchants/${merchant.slug || merchant.public_id}`
}

function followedAtLabel(merchant) {
  return t('followedMerchants.followedAt', { date: formatDate(merchant.followed_at, locale.value) })
}

function isPending(merchant) {
  return props.pending.includes(String(merchant.public_id))
}
</script>

<template>
  <p v-if="status === 'pending'" class="follow-list__hint">{{ t('common.loading') }}</p>

  <!-- 未登录：给登录入口（带 next 回跳本页）。 -->
  <p v-else-if="authRequired" class="follow-list__hint">
    {{ t('followedMerchants.signInHint') }}
    <NuxtLink class="follow-list__link" :to="SIGN_IN_HREF">
      {{ t('followedMerchants.signIn') }}
    </NuxtLink>
  </p>

  <p v-else-if="loadFailed" class="follow-list__hint" role="alert">
    {{ t('followedMerchants.loadFailed') }}
  </p>

  <!-- 空态：还没有关注的商家 + 去逛商家入口。 -->
  <div v-else-if="!items.length" class="follow-list__empty" role="status">
    <p>{{ t('followedMerchants.empty') }}</p>
    <NuxtLink class="follow-list__browse" to="/merchants">
      {{ t('followedMerchants.browse') }}
    </NuxtLink>
  </div>

  <!-- 一行一个商家：整行 = 进店链接（撑满行宽）+ 右侧【取消关注】。 -->
  <ul v-else class="follow-list">
    <li
      v-for="merchant in items"
      :key="merchant.public_id"
      class="follow-row"
      data-testid="followed-merchant-row"
    >
      <NuxtLink
        class="follow-row__main"
        :to="shopPath(merchant)"
        :data-testid="`followed-merchant-link-${merchant.public_id}`"
      >
        <span class="follow-row__avatar">
          <img v-if="merchant.avatar" :src="merchant.avatar" :alt="merchant.name" />
          <template v-else>{{ String(merchant.name || '?').slice(0, 1) }}</template>
        </span>
        <span class="follow-row__info">
          <b class="follow-row__name">{{ merchant.name }}</b>
          <span class="follow-row__time">{{ followedAtLabel(merchant) }}</span>
        </span>
      </NuxtLink>
      <button
        class="follow-row__action"
        type="button"
        :disabled="isPending(merchant)"
        :aria-label="`${t('followedMerchants.unfollow')} ${merchant.name}`"
        data-testid="followed-merchant-unfollow"
        @click.prevent.stop="emit('unfollow', merchant)"
      >
        {{ t('followedMerchants.unfollow') }}
      </button>
    </li>
  </ul>
</template>

<style scoped>
.follow-list__hint {
  margin: var(--space-4) 0 0;
  color: var(--colour-muted);
  font-size: var(--font-size-md);
}

.follow-list__link {
  color: var(--colour-accent);
  font-weight: var(--font-weight-medium);
  text-decoration: none;
}

.follow-list__empty {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-3);
  margin-top: var(--space-4);
  color: var(--colour-muted);
  font-size: var(--font-size-md);
}

.follow-list__empty p {
  margin: 0;
}

.follow-list__browse {
  display: inline-flex;
  align-items: center;
  height: 36px;
  padding: 0 18px;
  border-radius: var(--radius-sm);
  background: var(--colour-accent);
  color: var(--colour-white);
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-medium);
  text-decoration: none;
}

.follow-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin: var(--space-4) 0 0;
  padding: 0;
  list-style: none;
}

/* 与商家页面顶部商家卡同口径（白底、1px 边框、10px 圆角、48px 圆头像）。 */
.follow-row {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 16px;
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  background: #fff;
}

.follow-row:hover {
  border-color: #e1251b;
}

.follow-row__main {
  display: flex;
  flex: 1;
  align-items: center;
  gap: 14px;
  min-width: 0;
  color: inherit;
  text-decoration: none;
}

.follow-row__avatar {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 48px;
  height: 48px;
  overflow: hidden;
  border-radius: 50%;
  background: #f2f3f5;
  font-weight: 600;
}

.follow-row__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.follow-row__info {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.follow-row__name {
  overflow: hidden;
  font-size: var(--font-size-md);
  text-overflow: ellipsis;
  white-space: nowrap;
}

.follow-row__time {
  color: #707070;
  font-size: var(--font-size-xs);
}

.follow-row__action {
  flex: none;
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--colour-border);
  border-radius: 999px;
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-sm);
  cursor: pointer;
}

.follow-row__action:hover:not(:disabled) {
  border-color: #e1251b;
  color: #e1251b;
}

.follow-row__action:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.follow-row__action:focus-visible,
.follow-list__browse:focus-visible,
.follow-row__main:focus-visible {
  outline: 2px solid var(--colour-focus-ring);
  outline-offset: 2px;
}
</style>
