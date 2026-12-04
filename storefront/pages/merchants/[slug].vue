<script setup>
// 商家主页（WP-42）：顶部商家头像/名称 + 右侧总关注/总曝光度，
// 下方为该商家当前上架的全部商品，可直接购买。
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useFetch, useHead, useRoute, useRouter, useRuntimeConfig } from '#imports'

import { useLocale } from '../../composables/useLocale'
import { useMerchantFollow } from '../../composables/useMerchantFollow'
import { formatDisplayPrice } from '../../utils/display'
import { merchantRatingLabel, merchantSoldLabel } from '../../utils/merchantProductStats'
import { buildPageList } from '../../utils/pagination'
const route = useRoute()
const router = useRouter()
const { t } = useLocale()

// 2026-12-03：一级品类筛选 + 分页（10/页，5 列 × 2 行）。
// 接口契约（后端并行实现）：GET /merchants/<slug>?page=&page_size=10&category=<key>
// → 原字段 + total/page/page_size/has_next/categories[{key,label,count}]。
// 后端未返回分页字段时退化为「对当前返回的商品做客户端分页 + 按 merchant_category
// 归类」，保证页面在契约落地前后都能用；后端字段到位后自动切到服务端分页。
const PAGE_SIZE = 10

const slug = computed(() => String(route.params.slug || ''))

// URL 里的 page 先宽松解析：非数字 / < 1 一律按第 1 页处理；越界（> 总页数）
// 由下面的 watcher 在拿到服务端 total 后纠正到最后一页。
function parseInitialPage(value) {
  const parsed = Number.parseInt(String(value ?? '').trim(), 10)
  return Number.isFinite(parsed) && parsed >= 1 ? parsed : 1
}

const page = ref(parseInitialPage(route.query.page))
const category = ref(String(route.query.category || ''))
const jumpPage = ref('')
// 是否已确认后端支持服务端分页（拿到 total/categories 后置 true）。
const serverPaged = ref(false)
// 是否已完成 hydration。越界纠正必须等 mounted 后再改 page：hydration 期间改
// useFetch 的 URL 源不会触发重新拉取，会停在旧数据（空页）。
const pageReady = ref(false)
onMounted(() => {
  pageReady.value = true
})

// SSR 直连后端（apiBaseInternal），客户端走 devProxy（与 useSearch 同一模式）。
const config = useRuntimeConfig()
const detailUrl = computed(() => {
  const base = import.meta.server
    ? `${config.apiBaseInternal}/merchants/${slug.value}`
    : `/api/v1/merchants/${slug.value}`
  const params = new URLSearchParams({ page_size: String(PAGE_SIZE) })
  // page / category 直接上送（后端契约已实现）；第 1 页不带 page，保持 URL 稳定。
  if (page.value > 1) params.set('page', String(page.value))
  if (category.value) params.set('category', category.value)
  return `${base}?${params.toString()}`
})

// 2026-12-03：不要给 useFetch 固定 key——固定 key 会让客户端命中 SSR 缓存，
// 翻页/切品类只改 URL 不重新请求（实测 page=2 仍是第 1 页数据）。让默认 key
// 按 URL 生成，page/category 变化才会真正拉新数据。
const { data, status, error } = await useFetch(detailUrl)

// 2026-12-04（优化批次 S2）：切品类/翻页时 useFetch 的新 key 会把 data 清空并进入
// pending，旧模板若直接读 data 就会整块换成「加载中」、页面高度骤降（浏览器顺带把
// 滚动位置钳到顶部）。这里缓存上一次成功数据：pending 期间继续显示旧商品列表
// （只轻微降透明度），新数据到达后自动替换。
const lastData = ref(null)
watch(
  data,
  (value) => {
    if (value) lastData.value = value
  },
  { immediate: true },
)
const viewData = computed(() => data.value || lastData.value)
const isRefreshing = computed(() => status.value === 'pending' && Boolean(lastData.value))

const merchant = computed(() => viewData.value?.merchant || null)
const rawProducts = computed(() => merchant.value?.products || [])

watch(
  merchant,
  (value) => {
    if (
      value &&
      Number.isFinite(Number(value.total)) &&
      Array.isArray(value.categories)
    ) {
      serverPaged.value = true
    }
  },
  { immediate: true },
)

// 客户端的品类归类兜底：一级品类 = merchant_category（商品已带 label）。
const fallbackCategories = computed(() => {
  const seen = new Map()
  for (const product of rawProducts.value) {
    const key = product.merchant_category || ''
    if (!key) continue
    const entry = seen.get(key) || {
      key,
      label: product.merchant_category_label || key,
      count: 0,
    }
    entry.count += 1
    seen.set(key, entry)
  }
  return Array.from(seen.values()).sort(
    (a, b) => b.count - a.count || String(a.label).localeCompare(String(b.label)),
  )
})

const categories = computed(() =>
  serverPaged.value ? merchant.value?.categories || [] : fallbackCategories.value,
)

const filteredProducts = computed(() => {
  if (serverPaged.value || !category.value) return rawProducts.value
  return rawProducts.value.filter((product) => (product.merchant_category || '') === category.value)
})

const total = computed(() =>
  serverPaged.value ? Number(merchant.value?.total) || 0 : filteredProducts.value.length,
)

const totalPages = computed(() => Math.max(1, Math.ceil(total.value / PAGE_SIZE)))

const products = computed(() => {
  if (serverPaged.value) return rawProducts.value
  const start = (page.value - 1) * PAGE_SIZE
  return filteredProducts.value.slice(start, start + PAGE_SIZE)
})

const pageList = computed(() => buildPageList(page.value, totalPages.value))

// 2026-12-04（优化批次 S4）：翻页/切品类/跳页都只改 query，Nuxt 对同路径的
// query 变化本来就返回 false（不滚顶），S2 保留旧列表后页面高度也不再塌陷，
// 因此浏览器会自然保持在原滚动位置。唯一要补的是「新页内容比旧页矮」的情况：
// 向下钳到页面底部，避免出现大片空白（不做平滑滚动、不回到顶部）。
async function clampScrollToContent() {
  await nextTick()
  const doc = document.documentElement
  const maxTop = Math.max(
    0,
    Math.max(doc.scrollHeight, document.body.scrollHeight) - window.innerHeight,
  )
  if (window.scrollY > maxTop) {
    window.scrollTo({ top: maxTop, behavior: 'auto' })
  }
}

watch(products, () => {
  if (!import.meta.client || !pageReady.value) return
  clampScrollToContent()
})

// 2026-12-03 稳健性：页码越界自动纠正（只在拿到服务端 total 后、且仅在客户端执行，
// 避免 SSR 首屏用未校正的页码误跳）。
//   - page > totalPages（如 ?page=10 但只有 2 页）→ 最后一页（保留 category）；
//   - page < 1 / 非数字 → 初始化时已回 1，这里再把 URL 上的非法值清掉；
//   - 品类筛选后当前页超出该品类总页数 → 同样纠到最后一页。
watch(
  [serverPaged, totalPages, page, pageReady],
  () => {
    if (!serverPaged.value || !import.meta.client || !pageReady.value) return
    const last = totalPages.value
    const target = Math.min(Math.max(1, page.value), last)
    const urlPage = String(route.query.page ?? '').trim()
    // URL 上还挂着非法/过期的 page 也要清掉（例如 ?page=0、?page=2 但已切到 1 页品类）。
    const urlNeedsFix = Boolean(urlPage) && urlPage !== String(target)
    if (target === page.value && !urlNeedsFix) return
    page.value = target
    jumpPage.value = ''
    syncQuery()
  },
  { immediate: true },
)

function syncQuery() {
  const query = { ...route.query }
  if (category.value) query.category = category.value
  else delete query.category
  if (page.value > 1) query.page = String(page.value)
  else delete query.page
  // 测试环境 / 极端情况下 router 可能没有 replace，兜底只更新本地状态。
  router?.replace?.({ query })
}

function selectCategory(key) {
  category.value = category.value === key ? '' : key
  page.value = 1
  jumpPage.value = ''
  syncQuery()
}

function goPage(target) {
  const next = Math.min(Math.max(1, Number(target) || 1), totalPages.value)
  if (next === page.value) return
  page.value = next
  jumpPage.value = ''
  syncQuery()
}

function submitJump() {
  const parsed = Number.parseInt(String(jumpPage.value || '').trim(), 10)
  jumpPage.value = ''
  if (!Number.isFinite(parsed)) return
  goPage(parsed)
}

// 文档07 C-14：商家信息区（商家名右侧）的【关注商家】/【已关注】。
// 关注数走 useMerchantFollow 的单一状态源（服务端口径），不读本地缓存。
const { isFollowing, followerCount, pending: followPending, hydrate, toggle } =
  useMerchantFollow()
watch(merchant, hydrate, { immediate: true })

function toggleFollow() {
  return toggle(merchant.value?.id)
}

// 文档07 C-16：评分缺失显示「暂无评价」；已售走全站统一口径（与 PDP 同一个值），
// 没有真实销量数据时返回空串 → 模板整段不渲染（2026-12-03 批次5：不编数字、
// 也不用 0 顶替）。
function ratingText(product) {
  return merchantRatingLabel(product) || t('merchant.noReviews')
}

function soldText(product) {
  const label = merchantSoldLabel(product)
  return label ? t('product.soldCount', { n: label }) : ''
}

useHead(() => ({
  title: merchant.value?.name
    ? `${merchant.value.name} · ${t('merchant.shopTitle')}`
    : t('merchant.shopTitle'),
}))
</script>

<template>
  <div class="shop-page">
    <div class="shop-page__inner">
      <!-- 2026-12-04（S2）：只有首屏（还没有任何数据）才显示「加载中」；
           切品类/翻页期间继续显示上一次的商品列表。 -->
      <p v-if="status === 'pending' && !merchant" class="shop-page__hint">
        {{ t('common.loading') }}
      </p>
      <p v-else-if="error || !merchant" class="shop-page__hint">{{ t('merchant.notFound') }}</p>

      <template v-else>
        <header class="shop-header">
          <span class="shop-header__avatar">
            <img v-if="merchant.avatar" :src="merchant.avatar" :alt="merchant.name" />
            <template v-else>{{ merchant.name.slice(0, 1) }}</template>
          </span>
          <div class="shop-header__info">
            <!-- 文档07 C-14：【关注商家】在商家名称右侧（未关注）/【已关注】（已关注，
                 点击可取消）；请求期间 disabled，连续点击只 +1。 -->
            <div class="shop-header__name-row">
              <h1>{{ merchant.name }}</h1>
              <button
                class="shop-header__follow"
                :class="{ 'shop-header__follow--active': isFollowing }"
                type="button"
                :disabled="followPending"
                :aria-pressed="isFollowing"
                data-testid="merchant-follow"
                @click="toggleFollow"
              >
                {{ isFollowing ? t('merchant.following') : t('merchant.follow') }}
              </button>
            </div>
            <p>{{ t('merchant.shopSubtitle') }}</p>
          </div>
          <dl class="shop-header__metrics">
            <div>
              <dt>{{ t('merchant.followers') }}</dt>
              <dd data-testid="merchant-follower-count">{{ followerCount }}</dd>
            </div>
            <div>
              <dt>{{ t('merchant.exposure') }}</dt>
              <dd>{{ merchant.exposure_total }}</dd>
            </div>
          </dl>
        </header>

        <h2 class="shop-products__title">{{ t('merchant.productsTitle') }}</h2>

        <!-- 2026-12-03（第二轮需求 F）：一级品类筛选行移到「该商家全部上架商品」
             标题下方；第一项固定「全部品类」，点击取消筛选。样式改为 /catalog 同款
             矩形按钮（5px 圆角、白底灰字灰边），不再用胶囊与数量角标。 -->
        <nav
          v-if="categories.length"
          class="shop-categories"
          :aria-label="t('merchant.categoryFilter')"
        >
          <button
            type="button"
            class="shop-categories__chip"
            :class="{ 'is-active': !category }"
            :aria-pressed="!category"
            @click="selectCategory('')"
          >
            {{ t('merchant.allCategories') }}
          </button>
          <button
            v-for="item in categories"
            :key="item.key"
            type="button"
            class="shop-categories__chip"
            :class="{ 'is-active': category === item.key }"
            :aria-pressed="category === item.key"
            @click="selectCategory(item.key)"
          >
            {{ item.label }}
          </button>
        </nav>

        <!-- 2026-12-03：空态分两种——店铺本身无商品 / 该品类筛选无结果。 -->
        <p v-if="!products.length" class="shop-page__hint">
          {{ category ? t('merchant.noCategoryProducts') : t('merchant.noProducts') }}
        </p>
        <div
          v-else
          class="shop-products"
          :class="{ 'shop-products--stale': isRefreshing }"
          :aria-busy="isRefreshing ? 'true' : 'false'"
        >
          <NuxtLink
            v-for="product in products"
            :key="product.offer_id"
            :to="`/p/${product.product_id}?offer=${product.offer_id}&merchant=${merchant.id}&from=merchant`"
            class="shop-product-card"
          >
            <span class="shop-product-card__media">
              <img v-if="product.image" :src="product.image" :alt="product.name" />
              <template v-else>···</template>
            </span>
            <span class="shop-product-card__name">{{ product.name }}</span>
            <!-- 文档07 C-16：评分缺失显示「暂无评价」；已售走全站统一口径
                 （与 PDP 同一个值），没有真实销量数据时整段不渲染（2026-12-03
                 批次5：不编数字、也不用 0 顶替）。 -->
            <span class="shop-product-card__meta" data-testid="merchant-product-meta">
              <span
                class="shop-product-card__rating"
                :class="{ 'shop-product-card__rating--empty': !(Number(product.rating_average) > 0) }"
              >
                {{ ratingText(product) }}
              </span>
              <!-- 评分与已售之间的灰色竖线，与其他列表页同口径（2026-11-27）。 -->
              <span v-if="soldText(product)" class="shop-product-card__divider" aria-hidden="true"></span>
              <span v-if="soldText(product)" class="shop-product-card__sold">{{ soldText(product) }}</span>
            </span>
            <b class="shop-product-card__price-row">
              <span class="shop-product-card__price">{{ formatDisplayPrice(product.price) }}</span>
            </b>
          </NuxtLink>
        </div>

        <!-- 2026-12-03：分页器（1 2 3 … 56 57 58 + 页码输入跳转 + 上一页/下一页）。 -->
        <nav v-if="totalPages > 1" class="shop-pager" :aria-label="t('pagination.label')">
          <button
            type="button"
            class="shop-pager__btn shop-pager__btn--arrow"
            :disabled="page <= 1"
            :aria-label="t('pagination.previous')"
            @click="goPage(page - 1)"
          >
            <!-- 2026-12-04（S3）：文字 ‹ 换成 18×18 内联 SVG chevron（不再受字体影响）。 -->
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="M15 5 8 12l7 7" />
            </svg>
          </button>
          <template v-for="(entry, index) in pageList" :key="`${entry}-${index}`">
            <span v-if="entry === 'gap'" class="shop-pager__ellipsis" aria-hidden="true">…</span>
            <span
              v-else-if="entry === page"
              class="shop-pager__btn shop-pager__btn--active"
              aria-current="page"
              :aria-label="t('listing.pageCurrentAria', { page: entry })"
              >{{ entry }}</span
            >
            <button
              v-else
              type="button"
              class="shop-pager__btn"
              :aria-label="t('listing.pageAria', { page: entry })"
              @click="goPage(entry)"
            >
              {{ entry }}
            </button>
          </template>
          <button
            type="button"
            class="shop-pager__btn shop-pager__btn--arrow"
            :disabled="page >= totalPages"
            :aria-label="t('pagination.next')"
            @click="goPage(page + 1)"
          >
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <path d="m9 5 7 7-7 7" />
            </svg>
          </button>
          <form class="shop-pager__jump" @submit.prevent="submitJump">
            <input
              v-model="jumpPage"
              type="text"
              inputmode="numeric"
              maxlength="4"
              class="shop-pager__input"
              :aria-label="t('merchant.pageJumpAria')"
            />
            <button type="submit" class="shop-pager__btn shop-pager__btn--jump">
              {{ t('merchant.pageJump') }}
            </button>
          </form>
        </nav>
      </template>
    </div>
  </div>
</template>

<style scoped>
.shop-page {
  padding: 24px 0 48px;
}

.shop-page__inner {
  max-width: 1080px;
  margin: 0 auto;
  padding: 0 16px;
}

.shop-page__hint {
  color: #707070;
  font-size: 14px;
}

.shop-header {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px;
  padding: 20px;
  border: 1px solid #e5e7eb;
  border-radius: 12px;
  background: #fff;
}

.shop-header__avatar {
  width: 64px;
  height: 64px;
  border-radius: 50%;
  overflow: hidden;
  background: #f2f3f5;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 24px;
  font-weight: 600;
  flex: none;
}

.shop-header__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.shop-header__info {
  flex: 1;
}

.shop-header__info h1 {
  font-size: 20px;
  margin: 0 0 4px;
}

/* C-14：商家名 + 【关注商家】同一行（名称右侧）。 */
.shop-header__name-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.shop-header__name-row h1 {
  margin: 0;
}

.shop-header__follow {
  height: 30px;
  padding: 0 14px;
  border: 1px solid #e1251b;
  border-radius: 999px;
  background: #e1251b;
  color: #fff;
  font: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  white-space: nowrap;
}

.shop-header__follow--active {
  border-color: #d5d5d5;
  background: #fff;
  color: #1a1a1a;
}

.shop-header__follow:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.shop-header__follow:focus-visible {
  outline: 2px solid #1a1a1a;
  outline-offset: 2px;
}

.shop-header__info p {
  margin: 0;
  font-size: 13px;
  color: #707070;
}

.shop-header__metrics {
  display: flex;
  gap: 28px;
  margin: 0;
}

.shop-header__metrics dt {
  font-size: 12px;
  color: #707070;
}

.shop-header__metrics dd {
  margin: 2px 0 0;
  font-size: 20px;
  font-weight: 700;
}

/* 需求 19.5 的【联系商家】入口已按 2026-11-27 用户要求从店铺头移除，
   入口只保留在商品详情页（PDP 右下角）。 */

@media (max-width: 40rem) {
  .shop-header__metrics {
    gap: 20px;
  }
}

.shop-products__title {
  font-size: 16px;
  margin: 24px 0 12px;
}

/* 2026-12-03（第二轮需求 F）：一级品类筛选行——位于「全部上架商品」标题下方，
   采用 /catalog 同款矩形按钮：5px 圆角、白底灰字灰边、12px、padding 8px 14px；
   选中红底白字（沿用本页强调色 #e1251b），hover 红字红边。无胶囊、无数量角标。 */
.shop-categories {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0 0 14px;
}

.shop-categories__chip {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 8px 14px;
  border: 1px solid #e5e7eb;
  border-radius: 5px;
  background: #fff;
  color: #505765;
  font: inherit;
  font-size: 12px;
  line-height: 1.4;
  cursor: pointer;
}

.shop-categories__chip:hover {
  border-color: #e1251b;
  color: #e1251b;
}

.shop-categories__chip.is-active,
.shop-categories__chip.is-active:hover {
  border-color: #e1251b;
  background: #e1251b;
  color: #fff;
}

/* 2026-12-03：分页器（整体居中，不靠左）。 */
.shop-pager {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  justify-content: center;
  gap: 6px;
  margin-top: 26px;
}

.shop-pager__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  box-sizing: border-box;
  width: auto;
  min-width: 36px;
  height: 36px;
  padding: 0 8px;
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  /* 2026-12-04（S3）：数字页码 13px → 14px（跳页按钮单独回 13px）。 */
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

/* 2026-12-04（S3）：上一页/下一页是 18×18 SVG chevron，按钮保持 36×36 方块。 */
.shop-pager__btn--arrow {
  width: 36px;
  padding: 0;
}

.shop-pager__btn--arrow svg {
  display: block;
}

/* 2026-12-03（第二轮需求 F17）：hover 不能影响已选中页码（红底白字必须保持）——
   原规则第 3 级特异度更高，会把圆点压成红字红底。这里显式排除选中项。 */
.shop-pager__btn:hover:not(:disabled):not(.shop-pager__btn--active) {
  border-color: #e1251b;
  color: #e1251b;
}

.shop-pager__btn:disabled {
  cursor: not-allowed;
  opacity: 0.45;
}

.shop-pager__btn--active {
  border-color: #e1251b;
  background: #e1251b;
  color: #fff;
  cursor: default;
}

.shop-pager__ellipsis {
  min-width: 28px;
  text-align: center;
  color: #707070;
}

.shop-pager__jump {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-left: 6px;
}

.shop-pager__input {
  width: 56px;
  height: 36px;
  padding: 0 8px;
  border: 1px solid #e5e7eb;
  border-radius: 6px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 13px;
  text-align: center;
  -moz-appearance: textfield;
}

.shop-pager__btn--jump {
  height: 36px;
  padding: 0 14px;
  font-size: 13px;
}

/* 2026-12-04（S2）：切品类/翻页时旧列表先留着，只轻微降透明度提示「正在换页」。 */
.shop-products--stale {
  opacity: 0.6;
  transition: opacity 0.15s ease;
}

.shop-products {
  display: grid;
  /* 2026-12-03：桌面 5 列 × 2 行 = 10 个/页；窄屏按既有断点降列。 */
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 14px;
  /* 2026-12-03：最后一页商品不足两行时仍预留两行卡片高度，避免分页条被顶上去。
     桌面 5 列卡片实测约 298px（封面 178 + 标题 2 行 + 评分行 + 价格 + 内边距），
     2 × 298 + 14 间距 = 610px；窄屏卡片更高，内容自然撑开，不受这个下限影响。
     2026-12-03（第二轮需求 F16）：补 align-content:start——否则单行时 grid 会把
     行高 stretch 到整个 min-height，卡片被拉高、与两行页高度不一致。 */
  min-height: 610px;
  align-content: start;
}

@media (max-width: 64rem) {
  .shop-products {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
}

@media (max-width: 40rem) {
  .shop-products {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

.shop-product-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 10px;
  border: 1px solid #ececec;
  border-radius: 10px;
  background: #fff;
  text-decoration: none;
  color: inherit;
}

.shop-product-card:hover {
  border-color: #e1251b;
}

.shop-product-card__media {
  aspect-ratio: 1;
  border-radius: 8px;
  overflow: hidden;
  background: #f7f7f7;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #b0b0b0;
}

.shop-product-card__media img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.shop-product-card__name {
  font-size: 13px;
  line-height: 1.4;
  /* 标题最多 2 行，超出省略号。 */
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  word-break: break-word;
}

/* 评分 | 已售行（ADR-0003）：商家页只显示此行，不显示自营徽标。 */
.shop-product-card__meta {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 18px;
  font-size: 12px;
  color: #1a1a1a;
}

.shop-product-card__divider {
  width: 1px;
  height: 12px;
  margin: 0 4px;
  background: #d5d5d5;
}

.shop-product-card__sold {
  color: #666;
}

/* C-16：无评价时用弱化色显示「暂无评价」，与有评分时的实色区分。 */
.shop-product-card__rating--empty {
  color: #9a9ca3;
}

.shop-product-card__price-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: auto;
}

.shop-product-card__price {
  color: #e1251b;
  font-size: 15px;
}
</style>
