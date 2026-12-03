<script setup>
import { onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import AppToast from '@/components/AppToast.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { usePickerSearch } from '@/composables/usePickerSearch'
import { useToast } from '@/composables/useToast'
import { apiRequest } from '@/lib/api'
import { uniqueSpuOptions } from '@/lib/productOptions'

const { notify } = useToast()

// 2026-11-29 多规格一致化（R3）：列表改为**一行 = 一个商家 × 一个商品（SPU）**，
// 用后端聚合参数 group=spu。旧的一行一 Offer 视图与单条下架入口已移除：
// 需求只保留【上架】【下架】两个整批按钮（Q11/Q12），不新增规格级按钮。
const TABS = [
  { key: '', label: '全部商家商品' },
  { key: 'LISTED', label: '有在售规格' },
  { key: 'REMOVED', label: '全部规格已下架' },
]

// 行状态（后端 status）：LISTED=全部规格在售、PARTIAL=部分在售、REMOVED=无在售。
const ROW_STATUS_LABELS = {
  LISTED: ['已上架', 'ok'],
  PARTIAL: ['部分在售', 'warn'],
  REMOVED: ['已下架', ''],
}

// 规格明细状态（variants[].status）：这里也是唯一展示「平台已下架」规格的地方。
const VARIANT_STATUS_LABELS = {
  LISTED: ['在售', 'ok'],
  PLATFORM_REMOVED: ['平台已下架', 'warn'],
  UNLISTED: ['未上架', ''],
}

const state = reactive({
  status: '',
  merchantQuery: '',
  productQuery: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 12, has_next: false },
  loading: false,
  error: '',
})

const detail = ref(null)
const pending = ref(null) // { row, action: 'list' | 'unlist' }
const acting = ref(false)
const actionError = ref('')

// 2026-11-28 可搜索下拉框：两个筛选改为 AppPicker——
// 商家候选走 /merchant-options（选中传商家编号，后端按编号精确匹配）；
// 商品候选走 /products（名称/UUID 搜索，选中传商品 UUID 精确匹配）。
function fetchListingMerchantOptions(q) {
  return apiRequest(`/merchant-options?q=${encodeURIComponent(q)}`)
}

function fetchListingProductOptions(q, page) {
  const params = new URLSearchParams({ page: String(page) })
  if (q.trim()) params.set('q', q.trim())
  // 池接口一行一个规格：按 SPU 去重后再给选择器（同商品不重复出项）。
  return apiRequest(`/products?${params.toString()}`).then(uniqueSpuOptions)
}

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    // group=spu：服务端分页的聚合行（dev 约 2.2 万行，150ms），不要在前端全量拉。
    const params = new URLSearchParams({ page: String(state.page), group: 'spu' })
    if (state.status) params.set('status', state.status)
    // A-01：关键字原样上送（归一化由后端统一处理）。
    if (state.merchantQuery) params.set('merchant', state.merchantQuery)
    if (state.productQuery) params.set('product', state.productQuery)
    const payload = await apiRequest(`/merchant-listings?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

function askBatchAction(row, action) {
  actionError.value = ''
  pending.value = { row, action }
}

async function confirmBatchAction() {
  const target = pending.value
  if (!target) return
  acting.value = true
  actionError.value = ''
  try {
    const payload = await adminWrite(`/merchant-listings/${target.row.product.id}/actions`, {
      action: target.action,
      merchant_id: target.row.merchant.id,
    })
    notify(batchActionMessage(payload, target.action), skippedTone(payload))
    pending.value = null
    const openKey = detail.value?.id
    await load()
    // 详情抽屉开着且正是这一行时刷新，规格状态要跟着变。
    if (openKey) {
      const fresh = state.items.find((item) => item.id === openKey)
      if (fresh) detail.value = fresh
    }
  } catch (error) {
    actionError.value = error.message
  } finally {
    acting.value = false
  }
}

function skippedTone(payload) {
  return (payload?.skipped?.length ?? 0) > 0 ? 'warn' : 'ok'
}

// 验收 C4 / R3.3：上架整批、跳过平台已下架；文案明确给出两个数字。
function batchActionMessage(payload, action) {
  const productName = payload?.product?.name || '该商品'
  if (action === 'unlist') {
    const removed = payload?.removed_offers ?? 0
    return removed
      ? `已下架「${productName}」的 ${removed} 个在售规格（整批，报价记录保留可恢复）。`
      : `「${productName}」当前没有在售规格，未产生改动。`
  }
  // skipped 里混着两种原因（ALREADY_LISTED / REMOVED_BY_PLATFORM），
  // 文案必须分开说，不能把「已在售」也报成「平台已下架」。
  const skipped = payload?.skipped || []
  const removed = skipped.filter((item) => item.reason === 'REMOVED_BY_PLATFORM').length
  const already = skipped.length - removed
  const listed = payload?.listed ?? 0
  const parts = []
  if (listed) parts.push(`已上架 ${listed} 个规格`)
  if (removed) parts.push(`跳过 ${removed} 个平台已下架规格`)
  if (already) parts.push(`${already} 个规格已在售`)
  if (parts.length) return `${parts.join('，')}。`
  return `「${productName}」没有可上架的规格。`
}

const pendingTitle = () =>
  pending.value?.action === 'unlist'
    ? '整批下架（该商家的全部在售规格）'
    : '整批上架（该商家的全部可售规格）'

function formatTime(value) {
  if (!value) return '—'
  return value.replace('T', ' ').slice(0, 16)
}

function formatMoney(value) {
  return value === null || value === undefined || value === '' ? '—' : `$ ${value}`
}

// 价格 / 成本区间：单值时只显示一个价（不写「8.00 – 8.00」）。
function formatRange(min, max) {
  if (min === null || min === undefined || min === '') return '—'
  if (max === null || max === undefined || max === '' || max === min) return `$ ${min}`
  return `$ ${min} – $ ${max}`
}

function productImage(row) {
  return row?.product?.image || row?.product?.images?.[0] || ''
}

function categoryText(row) {
  const category = row?.product?.category
  if (!category) return '未分类'
  return category.name_zh || category.name_en || category.name || '未分类'
}

function goPage(page) {
  state.page = page
  load()
}

function selectStatus(key) {
  state.status = key
  load(true)
}

function resetFilters() {
  state.merchantQuery = ''
  state.productQuery = ''
  state.status = ''
  merchantPicker.value?.reset()
  productPicker.value?.reset()
  load(true)
}

// A-02：两个下拉的「当前输入」都参与提交——点【查询】不会因为只输入没选候选而丢条件。
const merchantPicker = ref(null)
const productPicker = ref(null)
const { searching, submit: submitSearch } = usePickerSearch({
  readTyped: () => ({
    merchant: merchantPicker.value?.getQuery(),
    product: productPicker.value?.getQuery(),
  }),
  applyTyped: ({ merchant, product }) => {
    // 选中候选后 getQuery 为空：不要用空串覆盖已选中的商家/商品。
    if (typeof merchant === 'string' && (merchant || !state.merchantQuery)) {
      state.merchantQuery = merchant
    }
    if (typeof product === 'string' && (product || !state.productQuery)) {
      state.productQuery = product
    }
  },
  run: () => load(true),
})

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>商家商品管理</h1>
        <p>定位指定商家的指定商品并整批上架 / 平台下架；状态只作用于店铺关系，不改商品池主档。</p>
        <p class="page-intro__note">
          列表<strong>一行 = 一个商家 × 一个商品</strong>：同一商品的多个规格合并为一行，
          在售规格数看括号里的分母；每个规格的在售 / 平台已下架状态见「详情」。
        </p>
      </div>
    </div>

    <div class="panel">
      <div class="tabs">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          :class="{ 'is-active': state.status === tab.key }"
          @click="selectStatus(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="toolbar">
        <AppPicker
          ref="merchantPicker"
          v-model="state.merchantQuery"
          :fetcher="fetchListingMerchantOptions"
          placeholder="选择商家（名称 / 编号搜索）"
          @submit="submitSearch"
        />
        <AppPicker
          ref="productPicker"
          v-model="state.productQuery"
          :fetcher="fetchListingProductOptions"
          placeholder="选择商品（名称 / 商品编号搜索）"
          :option-meta="(option) => (option.price ? `$ ${option.price}` : '')"
          @submit="submitSearch"
        />
        <button type="button" class="btn" :disabled="searching || state.loading" @click="submitSearch">
          {{ searching || state.loading ? '查询中…' : '查询' }}
        </button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <p v-if="state.error" class="notice notice--error" style="margin: 16px 20px">
        {{ state.error }}
      </p>

      <div class="data-table-wrap">
        <table class="data-table listing-table">
          <colgroup>
            <col class="listing-col-product" />
            <col class="listing-col-merchant" />
            <col class="listing-col-specs" />
            <col class="listing-col-price" />
            <col class="listing-col-status" />
            <col class="listing-col-time" />
            <col class="listing-col-actions" />
          </colgroup>
          <thead>
            <tr>
              <th>商品</th>
              <th>商家</th>
              <th>在售规格数</th>
              <th>价格区间</th>
              <th>状态</th>
              <th>最近更新</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td class="listing-cell-product">
                <div class="listing-product">
                  <img v-if="productImage(row)" :src="productImage(row)" alt="" class="thumb" />
                  <div class="listing-product__text">
                    <span class="cell-strong">{{ row.product.name }}</span>
                    <!-- 2026-11-27 全站编号改造：商品编号（UUID）整号展示。 -->
                    <span class="cell-sub">{{ row.product.id }}</span>
                    <span class="cell-sub">{{ categoryText(row) }}</span>
                  </div>
                </div>
              </td>
              <td>
                <span class="cell-strong">{{ row.merchant.name }}</span>
                <span class="cell-sub">{{ row.merchant.id }}</span>
              </td>
              <td>
                <span class="cell-strong">{{ row.listed_spec_count }}</span>
                <span class="cell-sub">共 {{ row.total_spec_count }} 个规格</span>
              </td>
              <td>
                <span>{{ formatRange(row.price_min, row.price_max) }}</span>
                <span class="cell-sub">成本 {{ formatRange(row.cost_min, row.cost_max) }}</span>
              </td>
              <td><StatusTag :value="row.status" :labels="ROW_STATUS_LABELS" /></td>
              <td>{{ formatTime(row.updated_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="detail = row">详情</button>
                  <button
                    v-if="row.status !== 'LISTED'"
                    type="button"
                    class="btn btn--sm"
                    @click="askBatchAction(row, 'list')"
                  >
                    上架
                  </button>
                  <button
                    v-if="row.listed_spec_count > 0"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="askBatchAction(row, 'unlist')"
                  >
                    下架
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.loading && state.items.length === 0">
              <td colspan="7" class="data-table__empty">没有匹配的商家商品关系。</td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="7" class="data-table__empty">加载中…</td>
            </tr>
          </tbody>
        </table>
      </div>

      <AppPager
        :page="state.meta.page || 1"
        :page-size="state.meta.page_size || 12"
        :total="state.meta.total || 0"
        :has-next="state.meta.has_next"
        @change="goPage"
      />
    </div>

    <AppDrawer v-if="detail" title="店铺商品详情" wide @close="detail = null">
      <div v-if="detail.product.images?.length" class="thumb-row">
        <img
          v-for="url in detail.product.images"
          :key="url"
          :src="url"
          alt=""
          class="thumb thumb--lg"
        />
      </div>
      <dl class="detail-grid" style="margin-top: 16px">
        <div>
          <dt>商家</dt>
          <dd>{{ detail.merchant.name }}（{{ detail.merchant.id }}）</dd>
        </div>
        <div>
          <dt>商品名称</dt>
          <dd>{{ detail.product.name }}</dd>
        </div>
        <div>
          <dt>商品 ID</dt>
          <dd>{{ detail.product.id }}</dd>
        </div>
        <div>
          <dt>品类</dt>
          <dd>{{ categoryText(detail) }}</dd>
        </div>
        <div>
          <dt>在售规格数</dt>
          <dd>{{ detail.listed_spec_count }} / 共 {{ detail.total_spec_count }} 个规格</dd>
        </div>
        <div>
          <dt>价格区间</dt>
          <dd>{{ formatRange(detail.price_min, detail.price_max) }}</dd>
        </div>
        <div>
          <dt>成本区间</dt>
          <dd>{{ formatRange(detail.cost_min, detail.cost_max) }}</dd>
        </div>
        <div>
          <dt>状态</dt>
          <dd><StatusTag :value="detail.status" :labels="ROW_STATUS_LABELS" /></dd>
        </div>
        <div>
          <dt>最近上架时间</dt>
          <dd>{{ formatTime(detail.listed_at) }}</dd>
        </div>
        <div>
          <dt>最近更新时间</dt>
          <dd>{{ formatTime(detail.updated_at) }}</dd>
        </div>
      </dl>

      <!-- R3.2 / 验收 C2：详情列出**全部**规格，逐个标注在售 / 平台已下架 / 未上架。 -->
      <h3 class="section-title">规格明细（全部 {{ detail.variants?.length || 0 }} 个）</h3>
      <div v-if="detail.variants?.length" class="data-table-wrap listing-variant-table">
        <table class="data-table">
          <thead>
            <tr>
              <th>规格</th>
              <th>状态</th>
              <th>零售价</th>
              <th>成本价</th>
              <th>上架时间</th>
              <th>下架时间</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="variant in detail.variants" :key="variant.sku_id">
              <td>
                <span class="cell-strong">{{ variant.spec_label || '—' }}</span>
                <span class="cell-sub">规格编号 {{ variant.sku_id }}</span>
              </td>
              <td>
                <StatusTag :value="variant.status" :labels="VARIANT_STATUS_LABELS" />
                <span v-if="variant.removed_by_platform" class="cell-sub">平台下架</span>
              </td>
              <td>{{ formatMoney(variant.price) }}</td>
              <td>{{ formatMoney(variant.cost) }}</td>
              <td>{{ formatTime(variant.listed_at) }}</td>
              <td>{{ formatTime(variant.removed_at) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else class="empty-state">该商品没有可展示的规格（SPU 下没有启用的 SKU）。</p>

      <template #footer>
        <div class="listing-drawer-foot">
          <span class="listing-drawer-foot__hint">
            上架 /
            下架都是<strong>整批</strong>：作用于该商家的该商品全部规格；平台已下架的规格在上架时自动跳过。
          </span>
          <span class="listing-drawer-foot__buttons">
            <button
              v-if="detail.status !== 'LISTED'"
              type="button"
              class="btn"
              @click="askBatchAction(detail, 'list')"
            >
              整批上架
            </button>
            <button
              v-if="detail.listed_spec_count > 0"
              type="button"
              class="btn btn--danger"
              @click="askBatchAction(detail, 'unlist')"
            >
              整批下架
            </button>
          </span>
        </div>
      </template>
    </AppDrawer>

    <AppModal
      v-if="pending"
      :title="pendingTitle()"
      :confirm-text="pending.action === 'unlist' ? '确认下架' : '确认上架'"
      :busy="acting"
      @cancel="pending = null"
      @confirm="confirmBatchAction"
    >
      <p v-if="actionError" class="notice notice--error">{{ actionError }}</p>
      <p>商家「{{ pending.row.merchant.name }}」· 商品「{{ pending.row.product?.name }}」。</p>
      <p v-if="pending.action === 'unlist'" class="cell-sub" style="margin-top: 8px">
        将把该商家的该商品<strong>全部 {{ pending.row.listed_spec_count }} 个在售规格</strong
        >一次性平台下架。 报价记录保留、状态可恢复；不影响其他商家，也不改商品池主档。
      </p>
      <p v-else class="cell-sub" style="margin-top: 8px">
        将一次性上架该商家该商品的<strong>全部可售规格</strong>；平台已下架的规格自动跳过并在提示里给出跳过数量。
      </p>
    </AppModal>

    <AppToast />
  </section>
</template>

<style scoped>
/* 一行 = 商家 × SPU：列宽写在 colgroup 上，表格固定布局避免长标题挤压列。 */
.listing-table {
  table-layout: fixed;
  min-width: 1080px;
}

.listing-table th,
.listing-table td {
  /* 全站禁止文字截断：长商品名 / 编号换行展示。 */
  white-space: normal;
  word-break: break-word;
  vertical-align: middle;
}

.listing-col-product {
  width: 30%;
}

.listing-col-merchant {
  width: 14%;
}

.listing-col-specs {
  width: 9%;
}

.listing-col-price {
  width: 13%;
}

.listing-col-status {
  width: 8%;
}

.listing-col-time {
  width: 10%;
}

.listing-col-actions {
  width: 150px;
}

.listing-product {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  min-width: 0;
}

.listing-product__text {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.listing-table td .row-actions {
  flex-wrap: wrap;
}

.page-intro__note {
  max-width: 860px;
  line-height: 1.7;
}

/* 详情抽屉底栏：左说明 + 右整批按钮，保证与列表行内按钮同语义同文案。 */
.listing-drawer-foot {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}

.listing-drawer-foot__hint {
  flex: 1 1 320px;
  font-size: 11px;
  line-height: 1.6;
  color: #6f8098;
  text-align: left;
}

.listing-drawer-foot__buttons {
  display: flex;
  gap: 7px;
}

/* 规格明细行多时抽屉内滚动，避免把抽屉撑出屏幕。 */
.listing-variant-table {
  max-height: 340px;
  overflow-y: auto;
}
</style>
