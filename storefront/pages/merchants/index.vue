<script setup>
// 商家目录 / 搜商家结果页（WP-42；需求 04 C06 / C07）。
// C07：页面不再自带搜索框（搜索统一由顶部搜索框的【商家】按钮承担）。
// - 无 q：商家目录（browse=1，取全量可搜商家）；
// - 带 q：按商家名称 / 商家 ID（JYM…）/ slug 检索，展示「清除筛选」回目录；
// - q 为空串/只有标点：空态提示，不回落到全量（C06「空输入不返回全部商家」）。
import { useLocale } from '../../composables/useLocale'

const route = useRoute()
const { t } = useLocale()

// 有 q 参数即视为「搜索态」（包括 q= 空串，此时显示输入提示）。
const hasQueryParam = computed(() => route.query.q !== undefined)
const query = computed(() => String(route.query.q || '').trim())
const searchMode = computed(() => hasQueryParam.value && query.value.length > 0)

// SSR 直连后端（apiBaseInternal），客户端走 devProxy（与 useSearch 同一模式）。
const config = useRuntimeConfig()
const searchUrl = computed(() => {
  const qs = searchMode.value ? `q=${encodeURIComponent(query.value)}` : 'browse=1'
  return import.meta.server
    ? `${config.apiBaseInternal}/merchants/search?${qs}`
    : `/api/v1/merchants/search?${qs}`
})

const { data, status, error } = await useFetch(searchUrl, {
  // 缓存键必须随 q 变化：从 /merchants?q=H 点「清除筛选」到 /merchants 时，
  // 固定 key 会复用上一页的搜索结果（只显示 20 条而不是目录全量）。
  key: computed(() => `merchant-search-${searchMode.value ? `q:${query.value}` : 'browse'}`),
})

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

      <!-- 搜索态：结果说明 + 清除筛选（回 /merchants 目录全量）。 -->
      <p v-if="searchMode" class="merchant-search__filterbar">
        <span>{{ t('merchant.filtering', { query }) }}</span>
        <NuxtLink class="merchant-search__clear" to="/merchants">
          {{ t('merchant.clearFilter') }}
        </NuxtLink>
      </p>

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

/* 搜索态说明行：结果口径 + 清除筛选（回到目录全量）。 */
.merchant-search__filterbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin: 0 0 20px;
  color: #707070;
  font-size: 14px;
}

.merchant-search__clear {
  color: #e1251b;
  text-decoration: none;
  border-bottom: 1px solid transparent;
}

.merchant-search__clear:hover,
.merchant-search__clear:focus-visible {
  border-bottom-color: currentColor;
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
