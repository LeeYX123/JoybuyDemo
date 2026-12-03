<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { usePickerSearch } from '@/composables/usePickerSearch'
import { apiRequest } from '@/lib/api'
import { formatUsd } from '@/lib/money'
import { formatDisplayTime } from '@/lib/timeDisplay'

const state = reactive({
  q: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
})

// 2026-11-28 可搜索下拉框：筛选改为选商家（名称/编号均可搜），
// 选中即按该商家编号过滤。数据源就是本页的 /deposits 接口（权限一致）。
function fetchDepositMerchantOptions(q) {
  return apiRequest(`/deposits?q=${encodeURIComponent(q)}`)
}

const actionTarget = ref(null)
const actionKind = ref('')
const actionBusy = ref(false)
const actionError = ref('')
const actionForm = reactive({ amount: '', balance: '' })

const entries = ref([])
const entriesMerchant = ref(null)

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    // A-01：关键字原样上送（归一化由后端统一处理）。
    if (state.q) params.set('q', state.q)
    const payload = await apiRequest(`/deposits?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

function openAction(row, kind) {
  actionTarget.value = row
  actionKind.value = kind
  actionError.value = ''
  actionForm.amount = ''
  actionForm.balance = row.balance
}

async function submitAction() {
  if (!actionTarget.value) return
  actionBusy.value = true
  actionError.value = ''
  try {
    await adminWrite(`/deposits/${actionTarget.value.id}/actions`, {
      action: actionKind.value,
      amount: actionKind.value === 'recharge' ? actionForm.amount : undefined,
      balance: actionKind.value === 'adjust' ? actionForm.balance : undefined,
    })
    actionTarget.value = null
    await load()
  } catch (error) {
    actionError.value = error.message
  } finally {
    actionBusy.value = false
  }
}

async function openEntries(row) {
  entriesMerchant.value = row
  entries.value = []
  try {
    const payload = await apiRequest(`/deposits/${row.id}/entries?page_size=50`)
    entries.value = payload.items
  } catch (error) {
    state.error = error.message
  }
}

// G-01：时间显示统一走 lib/datetime（locale = 当前界面语言），解析失败原样透传。
function formatTime(value) {
  return formatDisplayTime(value)
}

function goPage(page) {
  state.page = page
  load()
}

function resetFilters() {
  state.q = ''
  merchantPicker.value?.reset()
  load(true)
}

// A-02：点【查询】一律以输入框当前值为准发请求（下拉候选不拦截提交）；
// 选中候选时由 change 立即查询；查询期间按钮置灰，连点只发一次。
const merchantPicker = ref(null)
const { searching, submit: submitSearch } = usePickerSearch({
  readTyped: () => merchantPicker.value?.getQuery(),
  applyTyped: (text) => {
    // 选中候选后 getQuery 为空：不要用空串覆盖已选中的商家。
    if (text || !state.q) state.q = text
  },
  run: () => load(true),
})

// X2-03：无数据 / 筛选无结果 / 加载失败三态分开；加载中不显示空态。
const emptyVariant = computed(() => {
  if (state.error) return 'error'
  if (state.q.trim()) return 'filtered'
  return 'empty'
})

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>保证金管理</h1>
        <p>
          仅对入驻审核选择需缴保证金的商家生效；首次缴足应缴额后自动转为接单中，余额调整为负也不会封店。
        </p>
      </div>
    </div>

    <div class="panel">
      <div class="toolbar">
        <AppPicker
          ref="merchantPicker"
          v-model="state.q"
          :fetcher="fetchDepositMerchantOptions"
          placeholder="选择商家（名称 / 编号搜索）"
          :option-meta="(option) => `保证金 ${formatUsd(option.balance)}`"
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
        <table class="data-table">
          <thead>
            <tr>
              <th>店铺</th>
              <th>应缴金额</th>
              <th>保证金余额</th>
              <th>待缴金额</th>
              <th>首次缴足</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <span class="cell-strong">{{ row.name }}</span>
                <!-- 2026-11-27 全站编号改造：商家编号 JYM+10 位整号展示。 -->
                <span class="cell-sub">{{ row.id }}</span>
              </td>
              <td class="num">{{ formatUsd(row.required_amount) }}</td>
              <td class="num">{{ formatUsd(row.balance) }}</td>
              <td class="num">{{ row.pending_amount ? formatUsd(row.pending_amount) : '已缴足' }}</td>
              <td>{{ row.initial_paid ? '是' : '否' }}</td>
              <td><StatusTag :value="row.status" /></td>
              <td>
                <div class="row-actions">
                  <button
                    type="button"
                    class="btn btn--sm btn--primary"
                    @click="openAction(row, 'recharge')"
                  >
                    充值保证金
                  </button>
                  <button type="button" class="btn btn--sm" @click="openAction(row, 'adjust')">
                    调整余额
                  </button>
                  <button type="button" class="btn btn--sm" @click="openEntries(row)">记录</button>
                </div>
              </td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="7" class="data-table__empty">加载中…</td>
            </tr>
            <tr v-else-if="!state.items.length">
              <td colspan="7">
                <EmptyState
                  :variant="emptyVariant"
                  :title="emptyVariant === 'error' ? state.error : '没有启用保证金的商家'"
                  @action="emptyVariant === 'error' ? load() : resetFilters()"
                />
              </td>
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

    <AppModal
      v-if="actionTarget"
      :title="actionKind === 'recharge' ? '充值保证金' : '调整保证金余额'"
      :busy="actionBusy"
      @cancel="actionTarget = null"
      @confirm="submitAction"
    >
      <p v-if="actionError" class="notice notice--error">{{ actionError }}</p>
      <p>
        {{ actionTarget.name }} · 当前保证金 {{ formatUsd(actionTarget.balance) }}，应缴
        {{ formatUsd(actionTarget.required_amount) }}
      </p>
      <div v-if="actionKind === 'recharge'" class="field">
        <label for="deposit-amount">本次充值金额</label>
        <input
          id="deposit-amount"
          v-model="actionForm.amount"
          type="number"
          min="0.01"
          step="0.01"
        />
      </div>
      <div v-else class="field">
        <label for="deposit-balance">调整后的保证金余额</label>
        <input id="deposit-balance" v-model="actionForm.balance" type="number" step="0.01" />
        <span class="field__hint">支持填 0 或负数；系统按差额记一条调整记录，不要求填写说明。</span>
      </div>
    </AppModal>

    <AppDrawer
      v-if="entriesMerchant"
      :title="`保证金记录 · ${entriesMerchant.name}`"
      @close="entriesMerchant = null"
    >
      <table v-if="entries.length" class="data-table">
        <thead>
          <tr>
            <th>时间</th>
            <th>类型</th>
            <th>金额</th>
            <th>余额</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="entry in entries" :key="entry.id">
            <td>{{ formatTime(entry.occurred_at) }}</td>
            <td><StatusTag :value="entry.kind" /></td>
            <td
              class="num"
              :style="{ color: Number(entry.amount) < 0 ? 'var(--red)' : 'var(--green)' }"
            >
              {{ formatUsd(entry.amount) }}
            </td>
            <td class="num">{{ formatUsd(entry.balance_after) }}</td>
          </tr>
        </tbody>
      </table>
      <EmptyState v-else variant="empty" title="暂无保证金记录" compact />
    </AppDrawer>
  </section>
</template>
