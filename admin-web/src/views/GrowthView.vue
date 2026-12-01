<script setup>
import { onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { usePickerSearch } from '@/composables/usePickerSearch'
import { apiRequest } from '@/lib/api'

const state = reactive({
  q: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
  notice: '',
})

// 2026-11-28 可搜索下拉框：筛选改为选商家（名称/编号均可搜）。
// 数据源就是本页的 /growth 接口（权限一致）。
function fetchGrowthMerchantOptions(q) {
  return apiRequest(`/growth?q=${encodeURIComponent(q)}`)
}

// 每个商家单独的调整记录抽屉（不再和列表同屏展示）。
const recordDrawer = reactive({ open: false, merchant: null, items: [], loading: false, error: '' })

const target = ref(null)
const kind = ref('')
const busy = ref(false)
const formError = ref('')
const form = reactive({ count: '' })

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    // A-01：关键字原样上送（归一化由后端统一处理）。
    if (state.q) params.set('q', state.q)
    const payload = await apiRequest(`/growth?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

async function openRecords(row) {
  recordDrawer.open = true
  recordDrawer.merchant = row
  recordDrawer.items = []
  recordDrawer.error = ''
  recordDrawer.loading = true
  try {
    const payload = await apiRequest(`/growth/records?page_size=50&merchant=${row.id}`)
    recordDrawer.items = payload.items
  } catch (error) {
    recordDrawer.error = error.message
  } finally {
    recordDrawer.loading = false
  }
}

function openAction(row, action) {
  target.value = row
  kind.value = action
  form.count = ''
  formError.value = ''
}

async function submit() {
  if (!target.value) return
  busy.value = true
  formError.value = ''
  try {
    const adjustedId = target.value.id
    await adminWrite(`/growth/${adjustedId}/actions`, {
      action: kind.value,
      count: Number(form.count),
    })
    target.value = null
    state.notice = '调整已完成，商家看板会同步刷新。'
    // 列表按入驻时间固定排序，调整后顺序不变；只刷新数值。
    await load()
    // 该商家的记录抽屉开着时同步刷新记录。
    if (recordDrawer.open && recordDrawer.merchant?.id === adjustedId) {
      await openRecords(recordDrawer.merchant)
    }
  } catch (error) {
    formError.value = error.message
  } finally {
    busy.value = false
  }
}

function formatTime(value) {
  return value ? value.replace('T', ' ').slice(0, 16) : '—'
}

function actionLabel(action) {
  return action === 'MERCHANT_FOLLOWERS_ADDED' ? '新增关注' : '调整曝光'
}

function resetFilters() {
  state.q = ''
  merchantPicker.value?.reset()
  load(true)
}

// A-02：点【查询】一律以输入框当前值为准；选中候选由 change 立即查询；连点只发一次。
const merchantPicker = ref(null)
const { searching, submit: submitSearch } = usePickerSearch({
  readTyped: () => merchantPicker.value?.getQuery(),
  applyTyped: (text) => {
    state.q = text
  },
  run: () => load(true),
})

function goPage(page) {
  state.page = page
  load()
}

onMounted(() => {
  load()
})
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>商家关注与曝光</h1>
        <p>只做增量调整：关注同时累加总量与当天增量，曝光只增不减，均写审计记录。</p>
      </div>
    </div>

    <p v-if="state.notice" class="notice notice--ok" style="margin-bottom: 14px">
      {{ state.notice }}
    </p>
    <p v-if="state.error" class="notice notice--error" style="margin-bottom: 14px">
      {{ state.error }}
    </p>

    <div class="panel">
      <div class="toolbar">
        <AppPicker
          ref="merchantPicker"
          v-model="state.q"
          :fetcher="fetchGrowthMerchantOptions"
          placeholder="选择商家（名称 / 编号搜索）"
          :option-meta="(option) => `关注 ${option.followers}`"
          @submit="submitSearch"
          @change="load(true)"
        />
        <button type="button" class="btn" :disabled="searching || state.loading" @click="submitSearch">
          {{ searching || state.loading ? '查询中…' : '查询' }}
        </button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>店铺</th>
              <th>总关注</th>
              <th>当日增量</th>
              <th>总曝光度</th>
              <th>今日曝光度</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <b>{{ row.name }}</b>
                <!-- 2026-11-27 全站编号改造：商家编号 JYM+10 位整号展示。 -->
                <span class="cell-sub">{{ row.id }}</span>
              </td>
              <td class="num">{{ row.followers }}</td>
              <td class="num">
                <span v-if="row.follow_delta" class="tag tag--ok">+{{ row.follow_delta }}</span>
                <span v-else class="cell-sub">—</span>
              </td>
              <td class="num">{{ row.exposure }}</td>
              <td class="num">{{ row.exposure_delta ?? 0 }}</td>
              <td>
                <span class="tag" :class="row.status === 'ACTIVE' ? 'tag--ok' : 'tag--gray'">
                  {{ row.status === 'ACTIVE' ? '接单中' : row.status }}
                </span>
              </td>
              <td>
                <div class="row-actions">
                  <button
                    type="button"
                    class="btn btn--sm"
                    @click="openAction(row, 'add_followers')"
                  >
                    新增关注
                  </button>
                  <button
                    type="button"
                    class="btn btn--sm"
                    @click="openAction(row, 'add_exposure')"
                  >
                    调整曝光
                  </button>
                  <button type="button" class="btn btn--sm" @click="openRecords(row)">
                    调整记录
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.loading && state.items.length === 0">
              <td colspan="7" class="data-table__empty">没有匹配的店铺。</td>
            </tr>
          </tbody>
        </table>
      </div>

      <AppPager
        :page="state.meta.page || 1"
        :page-size="state.meta.page_size || 20"
        :total="state.meta.total || 0"
        :has-next="state.meta.has_next"
        @change="goPage"
      />
    </div>

    <AppDrawer
      :open="recordDrawer.open"
      :title="`调整记录 · ${recordDrawer.merchant?.name || ''}`"
      @close="recordDrawer.open = false"
    >
      <p v-if="recordDrawer.loading" class="inline-loading">加载中…</p>
      <p v-else-if="recordDrawer.error" class="notice notice--error">{{ recordDrawer.error }}</p>
      <template v-else>
        <div class="record-shop">
          <b>{{ recordDrawer.merchant?.name }}</b>
          <span class="mono">{{ recordDrawer.merchant?.id }}</span>
        </div>
        <div v-if="recordDrawer.items.length" class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>时间</th>
                <th>操作人</th>
                <th>动作</th>
                <th>调整前</th>
                <th>调整后</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in recordDrawer.items" :key="row.id">
                <td>{{ formatTime(row.occurred_at) }}</td>
                <td>{{ row.operator }}</td>
                <td>{{ actionLabel(row.action) }}</td>
                <td class="mono">
                  关注 {{ row.before?.followers ?? '—' }} / 曝光 {{ row.before?.exposure ?? '—' }}
                </td>
                <td class="mono">
                  关注 {{ row.after?.followers ?? '—' }} / 曝光 {{ row.after?.exposure ?? '—' }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-else class="empty-state">还没有对该商家的调整记录。</p>
      </template>
    </AppDrawer>

    <AppModal
      v-if="target"
      :title="kind === 'add_followers' ? '新增关注' : '调整曝光'"
      confirm-text="确认"
      :busy="busy"
      @cancel="target = null"
      @confirm="submit"
    >
      <p v-if="formError" class="notice notice--error">{{ formError }}</p>
      <p>{{ target.name }} · 当前总关注 {{ target.followers }}，曝光量 {{ target.exposure }}</p>
      <div class="field">
        <label for="growth-count">本次新增数量（正整数）</label>
        <input id="growth-count" v-model="form.count" type="number" min="1" step="1" />
        <span class="field__hint">
          {{
            kind === 'add_followers'
              ? '同时累加总关注与当天增量；增量次日 0 点隐藏，总量不回退。'
              : '只支持正向累加，不支持负数调整。'
          }}
        </span>
      </div>
    </AppModal>
  </section>
</template>

<style scoped>
.record-shop {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-bottom: 12px;
}

.record-shop .mono {
  font-size: 11px;
  color: var(--muted, #78869a);
}
</style>
