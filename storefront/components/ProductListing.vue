<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { noAutofillSearch } from '../utils/noAutofill'

// Category/search listing page shared by /c/[slug] and /search.
//
// 文档07 C-05（DC-04 已拍板）：品类页（mode === 'category'）**只允许**渲染按
// category 过滤后的主列表——推荐/热销/最近浏览/猜你喜欢/广告位一个都不渲染，
// 分页每一页同样成立。搜索页（mode === 'search'）如需追加推荐区块，必须放在
// `<section data-listing-aux>` 内并带独立标题与分隔线，不得与主列表连成一片。
// 本文件当前没有任何推荐区块；新增前请先看这条约束（验收按页面上不存在的区块为准）。
const props = defineProps({
  mode: {
    type: String,
    required: true,
    validator: (value) => ['category', 'search'].includes(value),
  },
  slug: {
    type: String,
    default: '',
  },
})

import { useCategoryTree } from '../composables/useCategoryTree'
import { useLocale } from '../composables/useLocale'

import CategoryTileCarousel from './CategoryTileCarousel.vue'
import SkeletonList from './ui/SkeletonList.vue'
import { resolveCategoryContext } from '../utils/categoryContext'
import { allCardImage } from '../utils/categoryAllCards'
import { categoryHref } from '../utils/categoryLinks'
import { buildPageList } from '../utils/pagination'

const route = useRoute()
const router = useRouter()

// Sidebar facets come from the shared category tree (11 standard roots).
const { categories } = useCategoryTree()
const { t, categoryName } = useLocale()

// Category mode resolves the current L2 to its parent so the page can show a
// trail (首页 / 一级 / 二级) plus the sibling tiles of that parent.
const categoryContext = computed(() =>
  props.mode === 'category'
    ? resolveCategoryContext(categories.value, props.slug)
    : { root: null, child: null },
)
const currentRoot = computed(() => categoryContext.value.root)
// Only set in the L2 view; the L1 view keeps the sidebar collapsed and the
// selection on the root itself.
const currentChild = computed(() => categoryContext.value.child)

// 批次 CA：品类条第一张固定为「全部」卡（同一级品类下拉里那张，图片取常量）；
// 当前就是该一级品类页时显示选中态。
const categoryAllCard = computed(() => {
  const root = currentRoot.value
  if (!root) return null
  return {
    label: t('categoryPanel.all'),
    image: allCardImage(root.slug),
    to: `/c/${root.slug}`,
    active: props.slug === root.slug,
  }
})

// The filter list only ever contains the 11 roots: an L2 page highlights its
// parent root (never expands the children in the sidebar).
function isActiveRoot(category) {
  return category.slug === props.slug || category.slug === currentRoot.value?.slug
}

// /s?k= is the spec'd discovery entry (docs/12 §4); /search?q= stays compatible.
const searchText = computed(() => String(route.query.q || route.query.k || ''))
const activeSort = computed(() => String(route.query.sort || 'relevance'))
const activePage = computed(() => Number(route.query.page || '1'))
const minPrice = computed(() => String(route.query.min_price || ''))
const maxPrice = computed(() => String(route.query.max_price || ''))

const params = computed(() => {
  const base = { sort: activeSort.value, page: activePage.value }
  if (minPrice.value) base.min_price = minPrice.value
  if (maxPrice.value) base.max_price = maxPrice.value
  if (props.mode === 'category') {
    base.category = props.slug
  } else if (searchText.value) {
    base.q = searchText.value
  }
  return base
})

const searchState = useSearch(params)
// SSR 首帧等数据落地：首屏 HTML 里直接是真实商品（SEO/无闪动）；客户端导航
// 进来时**不等**，先渲染骨架再由响应替换（C-09「点了没反应」）。
if (import.meta.server) await searchState
const { data, error, status } = searchState

const items = computed(() => (Array.isArray(data.value?.items) ? data.value.items : []))
// 16.3：列表不再展示商品总数，页数仍按接口返回的 total_pages 计算。
const totalPages = computed(() => data.value?.total_pages ?? 0)

// C-09（文档07）：首屏骨架 + 重新请求时保留旧列表。
// - SSR/首次进入：useSearch 已 await，HTML 里直接是真实列表（骨架不参与 SSR）；
// - 客户端首次挂载或跨页导航进本页（data 仍为 null）→ 网格内渲染骨架占位；
// - 切换品类/筛选/分页（已有列表）**不清空**，只在顶部给细进度条，避免闪空。
// 换 params 时 useFetch 会把 data 重置为 null，所以这里留一份「上次成功结果」，
// 请求进行中先用它顶上，请求成功后一次性替换。
const lastItems = ref([])
watch([items, status], () => {
  if (status.value === 'success' && items.value.length) lastItems.value = items.value
})
const displayItems = computed(() => {
  if (status.value !== 'pending') return items.value
  return items.value.length ? items.value : lastItems.value
})
const hasItems = computed(() => displayItems.value.length > 0)
const showSkeleton = computed(() => status.value === 'pending' && !hasItems.value)
const refreshing = computed(() => status.value === 'pending' && hasItems.value)

// 需求 14.7：底部分页按真站（页码窗口 ±1、首尾页 + 省略号，实测见
// var/align_search_20261120/measurement.md）。
const pageList = computed(() => buildPageList(activePage.value, totalPages.value))

const heading = computed(() => {
  if (props.mode === 'category') {
    // Localised category name (L2 when given, otherwise the L1); the slug is
    // only a fallback for unknown ids.
    const node = currentChild.value || currentRoot.value
    return node ? categoryName(node) : props.slug
  }
  return searchText.value ? `Search: ${searchText.value}` : 'Browse all products'
})

// 需求 04 C13：搜不到时给明确空态 + 建议词（不展示无关/随机商品）。
// 建议词是「检索关键词」而非界面文案，保留索引语言（英文标题）以便点开必有着落；
// 提示语本身按 locale 本地化（listing.searchEmptyHint）。
const suggestionWords = computed(() =>
  String(t('listing.searchSuggestions'))
    .split('|')
    .map((word) => word.trim())
    .filter(Boolean),
)
const searchEmpty = computed(
  () => props.mode === 'search' && !!searchText.value && !error.value && status.value !== 'pending',
)

const sortOptions = computed(() => [
  { value: 'relevance', label: t('listing.relevance') },
  { value: 'price_desc', label: t('listing.priceHighLow') },
  { value: 'price_asc', label: t('listing.priceLowHigh') },
  { value: 'rating_desc', label: t('listing.topRated') },
  { value: 'newest', label: t('listing.newest') },
])

function updateQuery(patch) {
  router.push({ query: { ...route.query, page: undefined, ...patch } })
}

// Custom sort dropdown state (click-outside closes it).
const sortOpen = ref(false)
// 文档07 C-06：<1024px 时筛选区收进顶部折叠面板（不再 sticky），默认收起，
// 点【筛选】展开；展开在文档流内，不遮挡商品区。
const filtersOpen = ref(false)
const sortRoot = ref(null)
const activeLabel = computed(
  () =>
    sortOptions.value.find((option) => option.value === activeSort.value)?.label ||
    t('listing.relevance'),
)

function pickSort(value) {
  sortOpen.value = false
  if (value !== activeSort.value) {
    updateQuery({ sort: value })
  }
}

function onDocClick(event) {
  if (sortOpen.value && sortRoot.value && !sortRoot.value.contains(event.target)) {
    sortOpen.value = false
  }
}

onMounted(() => document.addEventListener('click', onDocClick))
onBeforeUnmount(() => document.removeEventListener('click', onDocClick))

function applyPriceFilter(event) {
  event.preventDefault()
  // 输入框 name 改为随机值，价格筛选改读 data-price 稳定钩子。
  updateQuery({
    min_price: event.target.querySelector('[data-price="min"]')?.value,
    max_price: event.target.querySelector('[data-price="max"]')?.value,
  })
}

function goToPage(page) {
  if (page >= 1 && (totalPages.value === 0 || page <= totalPages.value)) {
    updateQuery({ page })
  }
}

useHead(() => ({ title: heading.value }))
</script>

<template>
  <!-- Full-bleed white row (real listing pages are white edge to edge). -->
  <div class="listing-page-bg" :data-listing-mode="props.mode">
    <AppContainer>
      <div class="listing-layout">
        <!-- 文档07 C-06：窄屏（<1024px）筛选区改为顶部折叠面板入口；
             桌面端隐藏，左侧列始终展示。 -->
        <button
          class="listing-filters-toggle"
          type="button"
          aria-controls="listing-filters"
          :aria-expanded="filtersOpen"
          @click="filtersOpen = !filtersOpen"
        >
          <span>{{ t('listing.filters') }}</span>
          <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
            <path d="m12 15-5-5h10l-5 5Z" fill="currentColor" />
          </svg>
        </button>

        <!-- Left filter sidebar (joybuy /s?k= spec: 234px column). -->
        <aside
          id="listing-filters"
          class="listing-sidebar"
          :class="{ 'listing-sidebar--open': filtersOpen }"
        >
          <p class="listing-sidebar__title">{{ t('listing.filters') }}</p>
          <section class="filter-card">
            <h2 class="filter-card__title">{{ t('listing.category') }}</h2>
            <ul class="filter-card__list">
              <li v-for="category in categories" :key="category.slug">
                <NuxtLink
                  class="filter-card__item"
                  :class="{ 'filter-card__item--active': isActiveRoot(category) }"
                  :to="`/s?category=${category.slug}`"
                >
                  {{ categoryName(category) }}
                </NuxtLink>
              </li>
            </ul>
            <!-- The filter list stays flat: opening an L2 (from the header
                 dropdown or the tile row) keeps the L1 selected instead of
                 expanding the children here — the tile row is the L2 picker. -->
          </section>

          <section class="filter-card">
            <h2 class="filter-card__title">{{ t('listing.price') }}</h2>
            <form class="filter-card__price" @submit="applyPriceFilter">
              <input
                data-price="min"
                type="number"
                min="0"
                step="0.01"
                v-bind="noAutofillSearch"
                :value="minPrice"
                :aria-label="t('listing.price') + ' ↓'"
              />
              <span aria-hidden="true">–</span>
              <input
                data-price="max"
                type="number"
                min="0"
                step="0.01"
                v-bind="noAutofillSearch"
                :value="maxPrice"
                :aria-label="t('listing.price') + ' ↑'"
              />
              <button type="submit">{{ t('listing.apply') }}</button>
            </form>
          </section>
        </aside>

        <div class="listing-main">
          <!-- Category mode: trail (首页 / 一级 / 二级) + one carousel row of
               the sibling tiles of the same parent, current one highlighted. -->
          <template v-if="props.mode === 'category' && currentRoot">
            <nav class="listing-breadcrumb" :aria-label="t('categoryStrip.label')">
              <NuxtLink class="listing-breadcrumb__link" to="/">
                {{ t('breadcrumb.home') }}
              </NuxtLink>
              <span class="listing-breadcrumb__sep" aria-hidden="true">/</span>
              <!-- 一级回频道落地页（有频道 code 时），无 code 降级 /c/<slug>。 -->
              <NuxtLink class="listing-breadcrumb__link" :to="categoryHref(currentRoot)">
                {{ categoryName(currentRoot) }}
              </NuxtLink>
              <template v-if="currentChild">
                <span class="listing-breadcrumb__sep" aria-hidden="true">/</span>
                <span class="listing-breadcrumb__current">{{ categoryName(currentChild) }}</span>
              </template>
            </nav>
            <CategoryTileCarousel
              v-if="currentRoot.children?.length"
              class="listing-category-strip"
              :items="currentRoot.children"
              :active-slug="props.slug"
              :all-card="categoryAllCard"
              :scroll-key="currentRoot.slug"
            />
          </template>
          <header class="listing-head">
            <h1>{{ heading }}</h1>
          </header>

          <!-- C-09：重新请求（换品类/筛选/翻页）时旧列表保留，只在顶部给细进度条，
               不清空列表、不闪骨架。 -->
          <div v-if="refreshing" class="listing-progress" aria-hidden="true"><span /></div>

          <div class="listing-toolbar">
            <div ref="sortRoot" class="sort-control">
              <span class="sort-control__label">{{ t('listing.sortBy') }}</span>
              <!-- Custom dropdown (native select popups are OS-rendered blue):
                   white menu, grey hover, dark-border trigger. -->
              <button
                class="sort-control__trigger"
                type="button"
                :aria-expanded="sortOpen"
                @click="sortOpen = !sortOpen"
              >
                <span>{{ activeLabel }}</span>
                <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
                  <path d="m12 15-5-5h10l-5 5Z" fill="currentColor" />
                </svg>
              </button>
              <ul v-if="sortOpen" class="sort-control__menu" role="listbox">
                <li v-for="option in sortOptions" :key="option.value">
                  <button
                    class="sort-control__option"
                    :class="{ 'sort-control__option--active': option.value === activeSort }"
                    type="button"
                    role="option"
                    :aria-selected="option.value === activeSort"
                    @click="pickSort(option.value)"
                  >
                    {{ option.label }}
                  </button>
                </li>
              </ul>
            </div>
          </div>

          <div v-if="error" class="listing-state" role="alert">
            <p>{{ t('listing.loadError') }}</p>
          </div>

          <!-- C-09：首屏请求未返回时的网格骨架（列数与卡片高度对齐真实卡片）。 -->
          <SkeletonList
            v-else-if="showSkeleton"
            class="listing-skeleton"
            variant="product"
            :rows="4"
            :label="t('common.loading')"
          />

          <ul v-else-if="displayItems.length > 0" class="listing-grid">
            <li v-for="item in displayItems" :key="item.spu_public_id">
              <ProductCard :product="item" />
            </li>
          </ul>

          <!-- C13：搜索无结果 → 明确空态 + 建议词（不铺无关商品）。 -->
          <div v-else-if="searchEmpty" class="listing-state listing-state--search" role="status">
            <p class="listing-state__title">
              {{ t('listing.searchEmptyTitle', { query: searchText }) }}
            </p>
            <p class="listing-state__hint">{{ t('listing.searchEmptyHint') }}</p>
            <ul class="listing-suggestions">
              <li v-for="word in suggestionWords" :key="word">
                <NuxtLink class="listing-suggestion" :to="`/s?k=${encodeURIComponent(word)}`">
                  {{ word }}
                </NuxtLink>
              </li>
            </ul>
          </div>

          <div v-else-if="status !== 'pending'" class="listing-state" role="status">
            <p>
              {{ t('listing.emptyResults') }}
            </p>
          </div>

          <nav v-if="totalPages > 1" class="listing-pager" :aria-label="t('pagination.label')">
            <ul class="listing-pager__list">
              <li>
                <button
                  class="listing-pager__btn listing-pager__btn--arrow"
                  type="button"
                  :disabled="activePage <= 1"
                  :aria-label="t('pagination.previous')"
                  @click="goToPage(activePage - 1)"
                >
                  <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
                    <path d="M15.41 7.41L14 6l-6 6 6 6 1.41-1.41L10.83 12z" fill="currentColor" />
                  </svg>
                </button>
              </li>
              <template v-for="(entry, index) in pageList" :key="`${entry}-${index}`">
                <li v-if="entry === 'gap'">
                  <span class="listing-pager__ellipsis" aria-hidden="true">…</span>
                </li>
                <li v-else-if="entry === activePage">
                  <span
                    class="listing-pager__btn listing-pager__btn--active"
                    aria-current="page"
                    :aria-label="t('listing.pageCurrentAria', { page: entry })"
                    >{{ entry }}</span
                  >
                </li>
                <li v-else>
                  <button
                    class="listing-pager__btn"
                    type="button"
                    :aria-label="t('listing.pageAria', { page: entry })"
                    @click="goToPage(entry)"
                  >
                    {{ entry }}
                  </button>
                </li>
              </template>
              <li>
                <button
                  class="listing-pager__btn listing-pager__btn--arrow"
                  type="button"
                  :disabled="activePage >= totalPages"
                  :aria-label="t('pagination.next')"
                  @click="goToPage(activePage + 1)"
                >
                  <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
                    <path d="M10 6L8.59 7.41 13.17 12l-4.58 4.59L10 18l6-6z" fill="currentColor" />
                  </svg>
                </button>
              </li>
            </ul>
          </nav>
        </div>
      </div>
    </AppContainer>
  </div>
</template>

<style scoped>
/* Full-bleed white: escapes the centered container so ultra-wide strips are
 * white too (scoped attr beats the .app-main > * margin rule). */
.listing-page-bg.listing-page-bg {
  /* One flush white block: zero outer margin (doubled class beats the
   * .app-main > * margin rule), spacing comes from the inner padding. */
  margin-block: 0;
  margin-inline: calc(50% - 50vw);
  background: #ffffff;
  padding-block: 32px 24px;
}

/* Two-column layout per the joybuy /s?k= spec: 234px sidebar + results. */
.listing-layout {
  display: grid;
  grid-template-columns: 234px minmax(0, 1fr);
  gap: 24px;
  margin-block: 0;
}

/* Category trail: 首页 / 一级 / 二级 (current one is plain text). */
.listing-main {
  position: relative;
}

/* 需求 14.7：筛选列与商品列表之间的 1px 竖线。真站
 * `.search_productArea::before` 实测（2026-11-20）：width 1px、top 0、
 * bottom 0（通栏、无上下留白）、background rgb(224,225,229)=#E0E1E5，
 * 绝对定位贴列间距左缘（真站 left:-23px = 其 23px 列间距）。本地列间距
 * 24px，故 left:-24px。绝对定位不占布局、不影响 sidebar 的 sticky。 */
.listing-main::before {
  position: absolute;
  top: 0;
  bottom: 0;
  left: -24px;
  width: 1px;
  background: #e0e1e5;
  content: '';
  pointer-events: none;
}

.listing-breadcrumb {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-block: 0 var(--space-3);
  font-size: 0.875rem;
  color: var(--colour-text-secondary);
}

.listing-breadcrumb__link {
  color: var(--colour-text-secondary);
  text-decoration: none;
}

.listing-breadcrumb__link:hover {
  color: var(--colour-text);
  text-decoration: underline;
}

.listing-breadcrumb__sep {
  color: var(--colour-text-secondary);
}

.listing-breadcrumb__current {
  color: var(--colour-text);
  font-weight: 500;
}

/* Sibling category tiles of the current parent (same tile language as the
 * header dropdown); the open category keeps the white + outline state. */
.listing-category-strip {
  padding-block: 0 var(--space-5);
}

/* 文档07 C-06：筛选列吸顶不随页面滚动。偏移取站头实际高度
 * （AppHeader 用 ResizeObserver 写入 --site-header-height，含窄屏换行），
 * 否则会滚到吸顶 header 下面被遮住。 */
.listing-sidebar {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  align-self: start;
  position: sticky;
  top: calc(var(--site-header-height, 120px) + var(--space-4));
  /* The carousel row sits in the right column, so the filter column starts at
   * the top of the page like the source site. */
  padding-block: var(--space-5) 0;
}

/* 折叠面板入口只在小屏出现（见文件末尾 64rem 断点）。 */
.listing-filters-toggle {
  display: none;
}

.listing-sidebar__title {
  margin: 0;
  font-size: 1rem;
  font-weight: var(--font-weight-bold);
  color: var(--colour-text);
}

.filter-card {
  padding: var(--space-3);
  border-radius: 8px;
  background: var(--colour-surface);
}

/* Divider between the Category and Price sections (real sidebar). */
.filter-card + .filter-card {
  border-top: 1px solid var(--colour-border);
  border-radius: 0 0 8px 8px;
}

.filter-card__title {
  margin: 0 0 var(--space-2);
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-bold);
}

.filter-card__list {
  display: flex;
  flex-direction: column;
}

.filter-card__item {
  display: flex;
  align-items: center;
  min-height: 32px;
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  text-decoration: none;
  font-size: var(--font-size-sm);
  color: var(--colour-text-secondary);
}

.filter-card__item:hover {
  background: var(--colour-hover);
  color: var(--colour-text);
}

.filter-card__item--active {
  background: #f7f7f7;
  color: #1a1a1a;
  font-weight: var(--font-weight-bold);
}

.filter-card__price {
  display: flex;
  align-items: center;
  gap: var(--space-1);
}

.filter-card__price input {
  min-height: 36px;
  width: 100%;
  min-width: 0;
  padding: 0 var(--space-2);
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  font: inherit;
  font-size: var(--font-size-sm);
}

.filter-card__price button {
  min-height: 36px;
  padding: 0 var(--space-3);
  flex-shrink: 0;
  border: 1px solid var(--colour-border-strong);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  cursor: pointer;
  font: inherit;
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-semibold);
}

.listing-head h1 {
  margin: 0;
  font-size: 1.5rem;
  font-weight: var(--font-weight-bold);
}

.listing-toolbar {
  display: flex;
  align-items: center;
  margin-block: var(--space-4);
}

/* Sort sits on the left, right after the heading block (real site). */
.sort-control {
  position: relative;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: 16px;
  font-weight: var(--font-weight-medium);
  color: #1a1a1a;
}

.sort-control__trigger {
  display: inline-flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  min-width: 172px;
  white-space: nowrap;
  min-height: 40px;
  padding: 0 var(--space-3);
  border: 1px solid #1a1a1a;
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  color: #1a1a1a;
  font: inherit;
  font-size: 16px;
  cursor: pointer;
}

.sort-control__menu {
  position: absolute;
  top: calc(100% + 4px);
  left: auto;
  right: 0;
  z-index: var(--z-overlay);
  min-width: max-content;
  width: 100%;
  padding: var(--space-1) 0;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  box-shadow: var(--shadow-overlay);
  list-style: none;
  margin: 0;
}

.sort-control__option {
  display: flex;
  align-items: center;
  width: 100%;
  min-height: 40px;
  padding: 0 var(--space-3);
  border: 0;
  background: transparent;
  text-align: left;
  font: inherit;
  font-size: 16px;
  color: #1a1a1a;
  cursor: pointer;
}

/* Hover/selected: light grey — never the OS blue. */
.sort-control__option:hover {
  background: var(--colour-hover);
}

.sort-control__option--active,
.sort-control__option--active:hover {
  background: var(--colour-surface-muted);
  font-weight: var(--font-weight-semibold);
}

.listing-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
}

/* C-09 首屏骨架：复用 SkeletonList（variant=product），但按商品网格排版——
 * 图片块 1:1、标题两行、价格一行，占位高度与 ProductCard 一致，数据到达时
 * 不产生布局跳动。 */
.listing-skeleton {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
}

.listing-skeleton :deep(.skeleton-row) {
  flex-direction: column;
  gap: var(--space-2);
  min-height: 0;
  padding: 0;
  border: 0;
  background: transparent;
}

.listing-skeleton :deep(.sk--thumb) {
  width: 100%;
  height: auto;
  aspect-ratio: 1 / 1;
  border-radius: 12px;
}

.listing-skeleton :deep(.skeleton-row__body) {
  /* 真实卡片 266(图) + 196(内容) = 462px；骨架 = 图 + 本块 + 价格行 + 间距，
   * 所以内容区取 162px 才能和真实卡等高（实测数据到达前后高度一致）。 */
  min-height: 162px;
  padding-top: 0;
}

.listing-skeleton :deep(.sk--price) {
  align-self: flex-start;
  width: 45%;
}

/* C-09：重新请求时的顶部细进度条（2px，不占布局高度）。 */
.listing-progress {
  position: relative;
  height: 2px;
  margin-bottom: var(--space-2);
  overflow: hidden;
  border-radius: 2px;
  background: var(--colour-surface-muted);
}

.listing-progress span {
  position: absolute;
  inset-block: 0;
  width: 32%;
  background: var(--colour-accent, #e1251b);
  animation: listing-progress-slide 1.1s ease-in-out infinite;
}

@keyframes listing-progress-slide {
  from {
    left: -32%;
  }

  to {
    left: 100%;
  }
}

@media (prefers-reduced-motion: reduce) {
  .listing-progress span {
    width: 100%;
    animation: none;
  }
}

.listing-state {
  margin-block: var(--space-10);
  padding: var(--space-8);
  border: 1px dashed var(--colour-border-strong);
  border-radius: var(--radius-lg);
  color: var(--colour-muted);
  text-align: center;
}

/* C13 搜索空态：标题 + 提示 + 建议词（可点，直接换检索词）。 */
.listing-state--search .listing-state__title {
  margin: 0 0 var(--space-2);
  color: var(--colour-text);
  font-size: 1.0625rem;
  font-weight: var(--font-weight-bold);
  overflow-wrap: anywhere;
}

.listing-state--search .listing-state__hint {
  margin: 0;
}

.listing-suggestions {
  display: flex;
  flex-wrap: wrap;
  justify-content: center;
  gap: var(--space-2);
  margin: var(--space-4) 0 0;
  padding: 0;
  list-style: none;
}

.listing-suggestion {
  display: inline-flex;
  align-items: center;
  min-height: 32px;
  padding: 0 var(--space-3);
  border: 1px solid var(--colour-border-strong);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  color: var(--colour-text);
  font-size: var(--font-size-sm);
  text-decoration: none;
}

.listing-suggestion:hover,
.listing-suggestion:focus-visible {
  border-color: #1a1a1a;
  background: var(--colour-hover);
}

/* 需求 14.7：底部分页对齐真站（真站 MUI Pagination，2026-11-20 实测）：
 * 40×40 方块、4px 圆角、16px/500、4px 间距、无边框；当前页与 hover 同为
 * rgba(0,16,71,.1) 浅色块；禁用箭头 opacity .38；省略号占同样 40×40。
 * 容器顶部 24px 留白（真站 paginationContainer padding-top 24px）居中。 */
.listing-pager {
  display: flex;
  justify-content: center;
  padding-top: 24px;
}

.listing-pager__list {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.listing-pager__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  padding: 0 10px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: #1a1a1a;
  font: inherit;
  font-size: 16px;
  font-weight: 500;
  cursor: pointer;
}

.listing-pager__btn:hover:not(:disabled),
.listing-pager__btn--active {
  background: rgb(0 16 71 / 10%);
}

.listing-pager__btn:disabled {
  opacity: 0.38;
  cursor: default;
}

.listing-pager__btn--arrow {
  padding: 0;
}

.listing-pager__ellipsis {
  display: block;
  width: 40px;
  height: 40px;
  padding: 0 10px;
  color: #1a1a1a;
  font-size: 16px;
  font-weight: 500;
  line-height: 40px;
  text-align: center;
}

@media (max-width: 80rem) {
  .listing-grid,
  .listing-skeleton {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

/* 文档07 C-06：<1024px 不做 sticky——左侧筛选列改为顶部折叠面板
 * （文档流内展开，不遮挡商品区，也不做浮层抽屉）。 */
@media (max-width: 64rem) {
  .listing-layout {
    /* minmax(0, 1fr) 而非 1fr：单列时 1fr 的自动最小尺寸会把商品网格的
     * min-content 顶成固定宽度（实测 900px 视口下 1316px），导致横向溢出。 */
    grid-template-columns: minmax(0, 1fr);
    gap: var(--space-3);
  }

  .listing-filters-toggle {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-2);
    width: 100%;
    min-height: 44px;
    padding: 0 var(--space-3);
    border: 1px solid var(--colour-border-strong);
    border-radius: var(--radius-sm);
    background: var(--colour-surface);
    color: var(--colour-text);
    font: inherit;
    font-size: var(--font-size-md);
    font-weight: var(--font-weight-bold);
    cursor: pointer;
  }

  .listing-filters-toggle svg {
    transition: transform 0.15s ease;
  }

  .listing-filters-toggle[aria-expanded='true'] svg {
    transform: rotate(180deg);
  }

  .listing-sidebar {
    display: none;
    position: static;
    padding-block: 0;
  }

  .listing-sidebar--open {
    display: flex;
  }

  /* 折叠面板的标题由入口按钮承担，面板内不再重复「Filters」。 */
  .listing-sidebar__title {
    display: none;
  }

  /* Single-column layout: no sidebar gap left to divide. */
  .listing-main::before {
    display: none;
  }
}

@media (max-width: 48rem) {
  .listing-grid,
  .listing-skeleton {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 30rem) {
  .listing-grid,
  .listing-skeleton {
    grid-template-columns: 1fr;
  }
}
</style>
