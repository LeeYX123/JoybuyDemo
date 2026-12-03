<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import CategoryLevelFilter from '@/components/CategoryLevelFilter.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { apiRequest } from '@/lib/api'
import { categoryFilterParam } from '@/lib/productPoolCategories'

// 活动商品管理（WP-42，文档「二、管理端 → 平台运营管理 → 活动商品管理」）：
// 把商品打上/取消【活动商品】标记。该标记不改变商品原品类，
// 只影响商家端【商品上架中心】的活动商品分类与活动折扣取值。
//
// 列表列结构与【商品池管理】(ProductPoolView.vue) 对齐——同为 /products 列表接口
// （本页只是多带 activity=1 过滤），因此列 = 商品池所有列 −「商家数」列；
// 操作列只保留本页业务（详情 + 活动标记），不含商品池的「编辑」「下架」。

// 商品池的 ACTIVE 表示「可售」，与店铺的「接单中」不是同一个语义。
// [文案, 色调]：可售=绿、已下架=灰、草稿=橙（StatusTag 支持数组形态）。
const PRODUCT_STATUS_LABELS = {
  ACTIVE: ['可售', 'ok'],
  INACTIVE: ['已下架', ''],
  DRAFT: ['草稿', 'warn'],
}

const state = reactive({
  loading: true,
  error: '',
  notice: '',
  q: '',
  view: 'activity',
  // A-08：一级/二级分类，两个 tab 共用同一份筛选条件（切 tab 不清空）。
  categoryParent: '',
  category: '',
  items: [],
  meta: {},
  page: 1,
  busyId: '',
})

// 分类下拉的数据源与商品池一致（/categories：depth=0 一级、depth=1 二级）。
const categories = ref([])

// 批次 5（2026-12-03，用户口径）：本页一级下拉额外提供【派对装饰品】。
// 它在类目树里是「家居生活」下的二级类目，但业务上被当一级用，所以这里合成一个
// 值为 PARTY_PARENT_VALUE 的选项；选中后二级下拉没有候选（自动禁用），
// 请求参数直接用【派对装饰品】自己的类目 id——与「家居生活 + 派对装饰品」完全同参。
// 只在本页生效；商品池等其它页的一级品类数据源不受影响。
const PARTY_PARENT_VALUE = '__party__'
const PARTY_CATEGORY_NAME = '派对装饰品'

const partyCategory = computed(
  () =>
    categories.value.find(
      (item) =>
        item.depth === 1 &&
        String(item.name_zh || item.name_en || item.name || '').trim() === PARTY_CATEGORY_NAME,
    ) || null,
)

const categoryParentExtras = computed(() => {
  const party = partyCategory.value
  if (!party) return []
  return [
    {
      id: PARTY_PARENT_VALUE,
      name_zh: PARTY_CATEGORY_NAME,
      name_en: party.name_en || '',
      // 插在它的真实父类目（家居生活）之后，顺序与类目树一致。
      afterId: party.parent_id || '',
      childId: party.id,
    },
  ]
})

const columns = computed(() =>
  state.view === 'activity' ? '当前活动商品' : '全部商品（可打活动标记）',
)

const detail = ref(null)
const detailLoading = ref(false)

// 详情抽屉画廊：爬虫导入的媒体库画廊在前，手工图片兜底。
const detailGallery = computed(() => {
  if (detail.value?.gallery?.length) return detail.value.gallery
  return detail.value?.images || []
})

// 爬到的商品类目（最多两级），如「厨具餐具 / 锅具」。
const productCategoryText = computed(() =>
  (detail.value?.product_category || []).map((item) => item.name).join(' / '),
)

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({
      page: String(state.page),
      page_size: '10',
      activity: state.view === 'activity' ? '1' : '',
    })
    // A-01：关键字原样上送（去空格归一化由后端统一处理）；空串即无关键词。
    if (state.q) params.set('q', state.q)
    // A-08：与活动、关键词为交集；选了二级用二级，否则用一级（后端按子树匹配）。
    // 批次 5：合成的【派对装饰品】直接用它自己的类目 id（= 家居生活 + 派对装饰品）。
    const categoryParam =
      state.categoryParent === PARTY_PARENT_VALUE
        ? partyCategory.value?.id || ''
        : categoryFilterParam(state.categoryParent, state.category)
    if (categoryParam) params.set('category', categoryParam)
    if (state.view !== 'activity') params.delete('activity')
    const payload = await apiRequest(`/products?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

function switchView(view) {
  // A-08：切 tab 只换 activity 条件，分类/关键词等筛选条件保留。
  state.view = view
  load(true)
}

async function loadCategories() {
  try {
    const payload = await apiRequest('/categories')
    categories.value = payload.items || []
  } catch {
    categories.value = []
  }
}

// 任一分类变化都回第 1 页（与关键词、活动条件取交集）。
function onCategoryChange() {
  load(true)
}

const selectedParent = computed(
  () =>
    categories.value.find((item) => item.id === state.categoryParent) ||
    categoryParentExtras.value.find((item) => item.id === state.categoryParent) ||
    null,
)
const selectedChild = computed(
  () => categories.value.find((item) => item.id === state.category) || null,
)

function categoryName(item) {
  return item?.name_zh || item?.name_en || item?.name || ''
}

// 已选条件逐条展示、单独清除（DC-02：不提供「清除筛选」一键按钮）。
function clearKeyword() {
  state.q = ''
  productPicker.value?.reset()
  load(true)
}

function clearParentCategory() {
  state.categoryParent = ''
  state.category = ''
  load(true)
}

function clearChildCategory() {
  state.category = ''
  load(true)
}

// A-02：点【查询】/回车一律以输入框当前值发请求；连点只发一次。
const productPicker = ref(null)
const searching = ref(false)

// useTyped=true：以输入框草稿为筛选值（点【查询】/回车/清空）；
// useTyped=false：值来自下拉选中项（AppPicker 已回填 modelValue），不能再被草稿覆盖。
async function runSearch(useTyped = true) {
  if (searching.value) return
  searching.value = true
  try {
    if (useTyped) {
      const typed = productPicker.value?.getQuery()
      // 选中候选后 getQuery 为空：不要用空串覆盖已选中的商品编号。
      if (typeof typed === 'string' && (typed || !state.q)) state.q = typed
    }
    await load(true)
  } finally {
    searching.value = false
  }
}

function search() {
  return runSearch(true)
}

// 2026-11-28 可搜索下拉框：筛选改为选商品（名称/UUID 均可搜，服务端分页搜索）。
// 2026-12-03：选中候选只回填输入框，列表查询只由【查询】/回车触发。
// 下拉候选跟随当前视图：活动页签只搜活动商品，全部页签搜全量。
function fetchActivityProductOptions(q, page) {
  const params = new URLSearchParams({ page: String(page) })
  if (state.view === 'activity') params.set('activity', '1')
  if (q) params.set('q', q)
  return apiRequest(`/products?${params.toString()}`)
}

function goPage(page) {
  state.page = page
  load()
}

async function toggleActivity(row) {
  state.busyId = row.id
  state.error = ''
  state.notice = ''
  try {
    await adminWrite(`/products/${row.id}/actions`, {
      action: row.activity ? 'unmark_activity' : 'mark_activity',
    })
    state.notice = row.activity
      ? `已取消「${row.name}」的活动商品标记。`
      : `已把「${row.name}」设为活动商品。`
    await load()
  } catch (error) {
    state.error = error.message
  } finally {
    state.busyId = ''
  }
}

async function openDetail(row) {
  detail.value = null
  detailLoading.value = true
  try {
    const payload = await apiRequest(`/products/${row.id}`)
    detail.value = payload.product
  } catch (error) {
    state.error = error.message
  } finally {
    detailLoading.value = false
  }
}

function closeDetail() {
  detail.value = null
  detailLoading.value = false
}

// 与商品池同一套品类文案规则。
function categoryLabel(category) {
  if (!category) return '未分类'
  return category.name_zh || category.name_en || category.name
}

onMounted(() => {
  loadCategories()
  load()
})
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>活动商品管理</h1>
        <p>
          把商品打上【活动商品】标记。标记不改变商品原品类；商家端上架时活动商品按活动折扣计算成本价。
        </p>
      </div>
      <div class="page-intro__actions">
        <span class="tag">共 {{ state.meta.total || 0 }} 件</span>
      </div>
    </div>

    <p v-if="state.error" class="notice notice--error">{{ state.error }}</p>
    <p v-if="state.notice" class="notice notice--ok">{{ state.notice }}</p>

    <!-- 与【活动卡片】一致的独立 Tab 条（不与搜索同行）。 -->
    <div class="tabs">
      <button
        type="button"
        :class="{ 'is-active': state.view === 'activity' }"
        @click="switchView('activity')"
      >
        活动商品
      </button>
      <button
        type="button"
        :class="{ 'is-active': state.view === 'all' }"
        @click="switchView('all')"
      >
        全部商品
      </button>
    </div>

    <div class="panel">
      <div class="toolbar">
        <h2 class="section-title" style="margin: 0">{{ columns }}</h2>
        <!-- A-08：一级 + 二级分类联动（两个 tab 共用同一套条件）。
             2026-12-03：直接放进 .toolbar（与【商品池管理】同一套容器/间距），
             不再单独占一行贴在最左边。 -->
        <CategoryLevelFilter
          v-model:parent="state.categoryParent"
          v-model:child="state.category"
          :categories="categories"
          :parent-extras="categoryParentExtras"
          @change="onCategoryChange"
        />
        <div class="toolbar__search">
          <!-- A-02：候选只是候选——【查询】读输入框当前值；选中候选只回填，不查询。 -->
          <AppPicker
            ref="productPicker"
            v-model="state.q"
            :fetcher="fetchActivityProductOptions"
            placeholder="选择商品（名称 / 商品编号搜索）"
            :option-meta="(option) => (option.price ? `$ ${option.price}` : '')"
            @submit="search"
          />
          <button type="button" class="btn" :disabled="searching || state.loading" @click="search">
            {{ searching || state.loading ? '查询中…' : '查询' }}
          </button>
        </div>
      </div>

      <!-- 已选条件可见、可单独清除；按 DC-02 不提供「清除筛选」一键按钮。 -->
      <div v-if="state.q || selectedParent || selectedChild" class="filter-chips">
        <span v-if="state.q" class="filter-chip">
          关键词：{{ state.q }}
          <button type="button" aria-label="清除关键词" @click="clearKeyword">×</button>
        </span>
        <span v-if="selectedParent" class="filter-chip">
          一级分类：{{ categoryName(selectedParent) }}
          <button type="button" aria-label="清除一级分类" @click="clearParentCategory">×</button>
        </span>
        <span v-if="selectedChild" class="filter-chip">
          二级分类：{{ categoryName(selectedChild) }}
          <button type="button" aria-label="清除二级分类" @click="clearChildCategory">×</button>
        </span>
      </div>

      <p v-if="state.loading" class="inline-loading">加载中…</p>
      <div v-else class="data-table-wrap">
        <table class="data-table activity-table">
          <thead>
            <tr>
              <th>商品</th>
              <th>品类</th>
              <th>成本价</th>
              <th>零售价</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <!-- 商品池接口是一行一个规格（SKU），同一 SPU 会连续出现多行；
                 key 必须带上 sku_id，否则同商品多行重复 key 会让 Vue 复用错行。 -->
            <tr v-for="row in state.items" :key="row.sku_id ? `${row.id}:${row.sku_id}` : row.id">
              <td class="activity-cell-product">
                <div class="pool-product">
                  <img v-if="row.images?.length" :src="row.images[0]" alt="" class="thumb" />
                  <div class="pool-product__text">
                    <span class="cell-strong" :title="row.name">{{ row.name }}</span>
                    <!-- 2026-11-27 全站编号改造：商品编号（UUID，商品回退 UUID 后）整号展示。 -->
                    <span class="cell-sub"
                      >{{ row.id }}<template v-if="row.activity"> · 活动商品</template></span
                    >
                    <!-- 一行一个规格：同一商品多行时靠这一行区分是哪个规格。 -->
                    <span class="cell-sub">{{ row.spec_label || '无规格' }}</span>
                    <span v-if="row.has_detail" class="pool-badges">
                      <span class="badge-mini">图文 {{ row.section_count }}</span>
                      <span v-if="row.spec_table_count" class="badge-mini"
                        >表格 {{ row.spec_table_count }}</span
                      >
                      <span v-if="row.video_count" class="badge-mini"
                        >视频 {{ row.video_count }}</span
                      >
                    </span>
                  </div>
                </div>
              </td>
              <td>{{ categoryLabel(row.category) }}</td>
              <!-- 价格取规格级（sku_price/sku_cost）：一行一个 SKU，多规格商品
                   每个规格价格不同，用 SPU 建议价会显示成「所有规格同价」。 -->
              <td class="num">{{ row.sku_cost ? `$ ${row.sku_cost}` : '—' }}</td>
              <td class="num">{{ row.sku_price ? `$ ${row.sku_price}` : '—' }}</td>
              <td><StatusTag :value="row.status" :labels="PRODUCT_STATUS_LABELS" /></td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">详情</button>
                  <button
                    type="button"
                    class="btn btn--sm"
                    :disabled="state.busyId === row.id"
                    @click="toggleActivity(row)"
                  >
                    {{ row.activity ? '取消活动标记' : '设为活动商品' }}
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.items.length">
              <td colspan="6" class="data-table__empty">
                {{
                  state.view === 'activity'
                    ? '还没有活动商品，去「全部商品」里挑选并打标。'
                    : '没有匹配的商品。'
                }}
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <AppPager
        :page="state.meta.page || 1"
        :page-size="state.meta.page_size || 10"
        :total="state.meta.total || 0"
        :has-next="state.meta.has_next"
        @change="goPage"
      />
    </div>

    <AppDrawer
      v-if="detail || detailLoading"
      :title="detail ? detail.name : '商品详情'"
      wide
      @close="closeDetail"
    >
      <p v-if="detailLoading" class="inline-loading">加载中…</p>
      <template v-if="detail">
        <div v-if="detailGallery.length" class="thumb-row">
          <img v-for="url in detailGallery" :key="url" :src="url" alt="" class="thumb thumb--lg" />
        </div>
        <dl class="detail-grid" style="margin-top: 16px">
          <div>
            <dt>商品 ID</dt>
            <dd>{{ detail.id }}</dd>
          </div>
          <div>
            <dt>品类</dt>
            <dd>{{ categoryLabel(detail.category) }}</dd>
          </div>
          <div v-if="productCategoryText">
            <dt>商品类目（爬取）</dt>
            <dd>{{ productCategoryText }}</dd>
          </div>
          <div>
            <dt>成本价</dt>
            <dd>{{ detail.cost ? `$ ${detail.cost}` : '—' }}</dd>
          </div>
          <div>
            <dt>零售价</dt>
            <dd>{{ detail.price ? `$ ${detail.price}` : '—' }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd><StatusTag :value="detail.status" :labels="PRODUCT_STATUS_LABELS" /></dd>
          </div>
          <div>
            <dt>活动商品</dt>
            <dd>{{ detail.activity ? '是' : '否' }}</dd>
          </div>
          <div>
            <dt>SKU 数</dt>
            <dd>{{ detail.sku_count ?? detail.skus?.length ?? 0 }}</dd>
          </div>
        </dl>

        <h3 class="section-title">
          图文详情
          <span v-if="detail.content_source === 'manual'" class="badge-mini">
            人工编辑 · 爬虫不覆盖
          </span>
        </h3>
        <div v-if="detail.content_sections?.length" class="pool-content">
          <section
            v-for="(section, si) in detail.content_sections"
            :key="si"
            class="pool-content__section"
          >
            <h4 v-if="section.title">{{ section.title }}</h4>
            <template v-for="(block, bi) in section.blocks" :key="bi">
              <div v-if="block.type === 'heading' && block.text" class="pool-content__heading">
                {{ block.text }}
              </div>
              <p v-else-if="block.text" class="pool-content__paragraph">{{ block.text }}</p>
            </template>
            <div v-if="section.images?.length" class="thumb-row">
              <img
                v-for="url in section.images"
                :key="url"
                :src="url"
                alt=""
                class="thumb thumb--lg"
              />
            </div>
          </section>
        </div>
        <p v-else style="white-space: pre-wrap">{{ detail.description || '暂无描述。' }}</p>
      </template>
    </AppDrawer>
  </section>
</template>

<style scoped>
/* 2026-12-03：间距/内边距全部沿用 admin.css 的 .toolbar（样式与【商品池管理】
   同一套：padding 13px 14px、gap 9px、select 160×33），这里只收窄下边距。 */
.toolbar {
  gap: 9px;
  margin-bottom: 12px;
}

/* 搜索区靠右（分类下拉跟在标题后面，与【商品池管理】同一套控件风格）。 */
.toolbar__search {
  display: flex;
  gap: 8px;
  margin-left: auto;
}

/* 可搜索下拉框占原搜索输入框的宽度。 */
.toolbar__search :deep(.app-picker) {
  flex: 0 1 250px;
  min-width: 210px;
}

/* A-08：已选条件 chips。 */
.filter-chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  /* 与 .panel > .toolbar 的左右留白（20px）对齐，chips 不再贴左边界。 */
  padding: 0 20px;
  margin-bottom: 12px;
}

.filter-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid #dce4ef;
  border-radius: 4px;
  background: #f4f7fb;
  color: #3d5573;
  font-size: 12px;
  line-height: 1.5;
}

.filter-chip button {
  border: 0;
  background: transparent;
  color: #7b899f;
  cursor: pointer;
  font-size: 14px;
  line-height: 1;
  padding: 0 2px;
}

.filter-chip button:hover {
  color: #c63f51;
}

/* 共用的 AppPager 在 390 窄屏下按钮不换行，会把整页撑出横向滚动条，
   本页让它换行（只作用于本页的 pager 根节点，不改共用组件）。 */
.pager {
  flex-wrap: wrap;
}

/* 列宽与【商品池管理】的 .pool-table 一致（只是少一列「商家数」）。
   固定布局 + 名称列换行：全站禁止文字截断，超长名称换行而不是省略号。 */
.activity-table {
  table-layout: fixed;
  /* 窄屏（手机）时让表格在 .data-table-wrap 内横向滚动，而不是把列压扁。 */
  min-width: 860px;
}

.activity-table th,
.activity-table td {
  white-space: nowrap;
  vertical-align: middle;
}

.activity-table th:nth-child(1),
.activity-table td:nth-child(1) {
  width: 42%;
  white-space: normal;
}

.activity-table th:nth-child(2),
.activity-table td:nth-child(2) {
  width: 15%;
  overflow: visible;
  word-break: break-word;
}

.activity-table th:nth-child(3),
.activity-table td:nth-child(3),
.activity-table th:nth-child(4),
.activity-table td:nth-child(4) {
  width: 11%;
}

.activity-table th:nth-child(5),
.activity-table td:nth-child(5) {
  width: 9%;
}

.activity-table th:nth-child(6),
.activity-table td:nth-child(6) {
  width: 190px;
}

.activity-cell-product {
  width: auto;
}

/* 与商品池同一套商品单元：缩略图 + 名称 + 编号 + 详情徽标。 */
.pool-product {
  display: flex;
  gap: 10px;
  align-items: center;
  min-width: 0;
}

.pool-product__text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pool-product__text .cell-strong {
  overflow: visible;
  white-space: normal;
  word-break: break-word;
}

/* 操作列的按钮不换行、不撑宽。 */
.activity-table td:nth-child(6) .row-actions {
  flex-wrap: nowrap;
}
</style>
