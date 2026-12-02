<script setup>
// 商家目录 / 搜商家结果页（WP-42；需求 04 C06 / C07）。
// C07：页面不再自带搜索框（搜索统一由顶部搜索框的【商家】按钮承担）。
// - 无 q：商家目录（browse=1，取全量可搜商家）；
// - 带 q：按商家名称 / 商家 ID（JYM…）/ slug 检索，只展示结果口径说明；
// - q 为空串/只有标点：空态提示，不回落到全量（C06「空输入不返回全部商家」）。
// 文档07 C-12（DC-02 已拍板）：【清除筛选】按钮彻底移除，且不做等价替代
// （不提供"重置条件"）——换条件只能回到顶部搜索框重新检索。
// 显式 import（而不是只靠 Nuxt 自动导入）：页面因此可以在 vitest 里直接挂载断言。
import { computed } from 'vue'
import { useAsyncData, useHead, useRoute, useRuntimeConfig } from '#imports'

import { useLocale } from '../../composables/useLocale'

const route = useRoute()
const { t } = useLocale()

// 有 q 参数即视为「搜索态」（包括 q= 空串，此时显示输入提示）。
const hasQueryParam = computed(() => route.query.q !== undefined)
const query = computed(() => String(route.query.q || '').trim())
const searchMode = computed(() => hasQueryParam.value && query.value.length > 0)
// 直接打开 /merchants?q=（历史链接/外部残留）时是「空输入」：只显示提示，
// 不发任何请求（文档07 C-13 的口径——空输入不产生网络请求）。
const emptyQuery = computed(() => hasQueryParam.value && !searchMode.value)

// SSR 直连后端（apiBaseInternal），客户端走 devProxy（与 useSearch 同一模式）。
const config = useRuntimeConfig()
const searchUrl = computed(() => {
  const qs = searchMode.value ? `q=${encodeURIComponent(query.value)}` : 'browse=1'
  return import.meta.server
    ? `${config.apiBaseInternal}/merchants/search?${qs}`
    : `/api/v1/merchants/search?${qs}`
})

const { data, status, error } = await useAsyncData(
  // 缓存键必须随 q 变化：从 /merchants?q=H 换到 /merchants（目录）时，固定 key
  // 会复用上一页的搜索结果（只显示 20 条而不是目录全量）。
  () => `merchant-search-${searchMode.value ? `q:${query.value}` : 'browse'}`,
  () => (emptyQuery.value ? Promise.resolve({ items: [] }) : $fetch(searchUrl.value)),
)

const merchants = computed(() => data.value?.items || [])

useHead(() => ({
  title: searchMode.value
    ? `${t('merchant.searchTitle')}: ${query.value}`
    : t('merchant.searchTitle'),
}))
</script>

<template>
  <div class="merchant-search">
    <div class="merchant-search__inner">
      <h1 class="merchant-search__title">{{ t('merchant.searchTitle') }}</h1>

      <!-- 文档07 C-13：搜索结果页不再出现「"xxx"的搜索结果」这行文案（页面其余
           结构不变）。C-12 的【清除筛选】按钮此前已移除，两者同页互不冲突。 -->

      <p v-if="status === 'pending'" class="merchant-search__hint">{{ t('common.loading') }}</p>
      <p v-else-if="error" class="merchant-search__hint merchant-search__hint--error">
        {{ error.message }}
      </p>
      <!-- 空输入（q= 空串 / 只有标点）：给输入提示，不返回全量商家。 -->
      <p v-else-if="hasQueryParam && !searchMode" class="merchant-search__hint">
        {{ t('merchant.emptyQueryHint') }}
      </p>
      <p v-else-if="!merchants.length" class="merchant-search__hint">
        {{ t('merchant.noResults') }}
      </p>

      <ul v-else class="merchant-list">
        <li v-for="merchant in merchants" :key="merchant.id">
          <NuxtLink :to="`/merchants/${merchant.slug}`" class="merchant-card">
            <span class="merchant-card__avatar">
              <img v-if="merchant.avatar" :src="merchant.avatar" :alt="merchant.name" />
              <template v-else>{{ merchant.name.slice(0, 1) }}</template>
            </span>
            <span class="merchant-card__info">
              <b>{{ merchant.name }}</b>
              <span class="merchant-card__stats">
                {{ t('merchant.followers') }} {{ merchant.followers_total }} ｜
                {{ t('merchant.exposure') }} {{ merchant.exposure_total }}
              </span>
            </span>
            <span class="merchant-card__arrow">→</span>
          </NuxtLink>
        </li>
      </ul>
    </div>
  </div>
</template>

<style scoped>
.merchant-search {
  padding: 24px 0 48px;
}

.merchant-search__inner {
  max-width: 760px;
  margin: 0 auto;
  padding: 0 16px;
}

.merchant-search__title {
  font-size: 22px;
  margin: 0 0 16px;
}

.merchant-search__hint {
  color: #707070;
  font-size: 14px;
}

.merchant-search__hint--error {
  color: #e1251b;
}

.merchant-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.merchant-card {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 16px;
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  background: #fff;
  text-decoration: none;
  color: inherit;
}

.merchant-card:hover {
  border-color: #e1251b;
}

.merchant-card__avatar {
  width: 48px;
  height: 48px;
  border-radius: 50%;
  overflow: hidden;
  background: #f2f3f5;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 600;
  flex: none;
}

.merchant-card__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.merchant-card__info {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.merchant-card__stats {
  font-size: 12px;
  color: #707070;
}

.merchant-card__arrow {
  margin-left: auto;
  color: #b0b0b0;
}
</style>
