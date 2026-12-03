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
// 2026-12-03：调整曝光 / 新增关注改为「时间窗内随机分摊」——不再一次性写库，
// 而是建一个 growth campaign，由 apply_growth_slices 在窗口内分批入账，
// 商家端看到的是持续增长（不是一次跳变）。默认 2 小时窗口。
const form = reactive({ count: '', window_hours: '2' })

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
  form.window_hours = '2'
  formError.value = ''
}

async function submit() {
  if (!target.value) return
  const total = Number(form.count)
  const hours = Number(form.window_hours)
  if (!Number.isFinite(total) || total <= 0) {
    formError.value = '请填写正整数数量。'
    return
  }
  if (!Number.isFinite(hours) || hours <= 0) {
    formError.value = '请填写大于 0 的时间窗（小时）。'
    return
  }
  busy.value = true
  formError.value = ''
  try {
    const merchantId = target.value.id
    // 旧入口 POST /growth/<id>/actions（立即写入）保留给其它调用方，本弹窗不再使用。
    await adminWrite('/growth/campaigns', {
      merchant: merchantId,
      metric: kind.value === 'add_followers' ? 'FOLLOWER' : 'EXPOSURE',
      target_total: total,
      window_hours: hours,
    })
    target.value = null
    state.notice = `已创建 ${hours} 小时分摊活动（共 ${total}），系统会在窗口内随机分批到账，商家看板会逐步增长。`
    await Promise.all([load(), loadCampaigns()])
    if (recordDrawer.open && recordDrawer.merchant?.id === merchantId) {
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
    // 选中候选后 getQuery 为空：不要用空串覆盖已选中的商家。
    if (text || !state.q) state.q = text
  },
  run: () => load(true),
})

function goPage(page) {
  state.page = page
  load()
}

// ===== A-05（2026-12-02）：时间窗内随机分摊活动 =====
// 后端 /admin/growth/campaigns：新建即生成分摊计划，命令 apply_growth_slices 按片入账。
const CAMPAIGN_STATUS = {
  SCHEDULED: '待开始',
  RUNNING: '进行中',
  DONE: '已完成',
  TERMINATED: '已终止',
}
const METRIC_LABEL = { EXPOSURE: '曝光量', FOLLOWER: '关注量' }

const campaigns = reactive({ items: [], loading: false, error: '' })
const createOpen = ref(false)
const createBusy = ref(false)
const createError = ref('')
const createForm = reactive({
  merchant: '',
  metric: 'EXPOSURE',
  target_total: '',
  window_hours: '',
  start_at: '',
  seed: '',
})
const detail = reactive({ open: false, row: null, slices: [], loading: false, error: '' })
const terminating = ref(null)
const terminateBusy = ref(false)
const terminateError = ref('')

async function loadCampaigns() {
  campaigns.loading = true
  campaigns.error = ''
  try {
    const payload = await apiRequest('/growth/campaigns?page=1&page_size=20')
    campaigns.items = payload.items || []
  } catch (error) {
    campaigns.error = error.message
  } finally {
    campaigns.loading = false
  }
}

function openCreate() {
  createForm.merchant = ''
  createForm.metric = 'EXPOSURE'
  createForm.target_total = ''
  createForm.window_hours = ''
  createForm.start_at = ''
  createForm.seed = ''
  createError.value = ''
  createOpen.value = true
}

async function submitCreate() {
  createBusy.value = true
  createError.value = ''
  try {
    const payload = {
      merchant: createForm.merchant,
      metric: createForm.metric,
      target_total: Number(createForm.target_total),
      window_hours: Number(createForm.window_hours),
    }
    if (createForm.start_at) payload.start_at = createForm.start_at.replace('T', ' ')
    if (createForm.seed !== '') payload.seed = Number(createForm.seed)
    await adminWrite('/growth/campaigns', payload)
    createOpen.value = false
    state.notice = '分摊活动已创建，按片自动入账；商家端曲线会逐步上升。'
    await loadCampaigns()
  } catch (error) {
    createError.value = error.message
  } finally {
    createBusy.value = false
  }
}

async function openDetail(row) {
  detail.open = true
  detail.row = row
  detail.slices = []
  detail.error = ''
  detail.loading = true
  try {
    const payload = await apiRequest(`/growth/campaigns/${row.id}`)
    detail.slices = payload.slices || []
    detail.row = { ...row, ...payload.campaign }
  } catch (error) {
    detail.error = error.message
  } finally {
    detail.loading = false
  }
}

async function confirmTerminate() {
  if (!terminating.value) return
  terminateBusy.value = true
  terminateError.value = ''
  try {
    await adminWrite(`/growth/campaigns/${terminating.value.id}/actions`, { action: 'terminate' })
    terminating.value = null
    state.notice = '活动已终止；已发放部分不回滚，后续不再增长。'
    await loadCampaigns()
  } catch (error) {
    terminateError.value = error.message
  } finally {
    terminateBusy.value = false
  }
}

function progressOf(row) {
  const total = Number(row.target_total) || 0
  if (!total) return '0%'
  return `${Math.min(100, Math.round((Number(row.applied_total) / total) * 100))}%`
}

onMounted(() => {
  load()
  loadCampaigns()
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
          在下面的时间窗内随机分批到账（不是一次性写入），商家端看到的是持续增长；
          <template v-if="kind === 'add_followers'">总关注与当天增量同步累加，</template>
          <template v-else>曝光只增不减，</template>
          累计不超过本次数量。
        </span>
      </div>
      <div class="field" style="margin-top: 12px">
        <label for="growth-window">时间窗（小时）</label>
        <input
          id="growth-window"
          v-model="form.window_hours"
          type="number"
          min="0.1"
          step="0.5"
        />
        <span class="field__hint">
          默认 2 小时；窗口越长节奏越平缓（系统按随机权重切分成多个时间片）。
          提交后可在页面下方「时间窗分摊活动」里查看进度与每一片的计划时刻。
        </span>
      </div>
    </AppModal>

    <!-- A-05：时间窗分摊活动 -->
    <div class="panel" style="margin-top: 18px">
      <div class="panel__head">
        <div>
          <h2 class="panel__title">时间窗分摊活动</h2>
          <p class="panel__hint">
            设定「目标量 + 时间窗」，系统按随机权重切到多个时间片逐步入账；累计单调不减、不超过目标量，重复执行不重复加。
          </p>
        </div>
        <button type="button" class="btn btn--primary" @click="openCreate">新建分摊活动</button>
      </div>

      <p v-if="campaigns.error" class="notice notice--error">{{ campaigns.error }}</p>
      <p v-else-if="campaigns.loading" class="inline-loading">加载中…</p>
      <div v-else class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>商家</th>
              <th>指标</th>
              <th>目标量</th>
              <th>时间窗</th>
              <th>已发放</th>
              <th>进度</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in campaigns.items" :key="row.id">
              <td>
                <b>{{ row.merchant?.name }}</b>
                <span class="cell-sub">{{ row.merchant?.id }}</span>
              </td>
              <td>{{ METRIC_LABEL[row.metric] || row.metric }}</td>
              <td class="num">{{ row.target_total }}</td>
              <td class="num">{{ Number(row.window_hours) }} 小时 / {{ row.slices_total }} 片</td>
              <td class="num">{{ row.applied_total }}</td>
              <td class="num">{{ progressOf(row) }}</td>
              <td>
                <span class="tag" :class="row.status === 'RUNNING' ? 'tag--ok' : 'tag--gray'">
                  {{ CAMPAIGN_STATUS[row.status] || row.status }}
                </span>
              </td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">分摊明细</button>
                  <button
                    v-if="row.status === 'RUNNING' || row.status === 'SCHEDULED'"
                    type="button"
                    class="btn btn--sm"
                    @click="terminating = row; terminateError = ''"
                  >
                    终止
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="campaigns.items.length === 0">
              <td colspan="8" class="data-table__empty">还没有分摊活动。</td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <AppModal
      v-if="createOpen"
      title="新建分摊活动"
      confirm-text="创建"
      :busy="createBusy"
      @cancel="createOpen = false"
      @confirm="submitCreate"
    >
      <p v-if="createError" class="notice notice--error">{{ createError }}</p>
      <div class="field">
        <label for="campaign-merchant">商家</label>
        <AppPicker
          id="campaign-merchant"
          v-model="createForm.merchant"
          :fetcher="fetchGrowthMerchantOptions"
          placeholder="搜索商家（名称 / 编号）"
          :option-meta="(option) => `关注 ${option.followers}`"
        />
      </div>
      <div class="field">
        <label for="campaign-metric">指标</label>
        <select id="campaign-metric" v-model="createForm.metric">
          <option value="EXPOSURE">曝光量</option>
          <option value="FOLLOWER">关注量</option>
        </select>
      </div>
      <div class="field">
        <label for="campaign-target">目标量</label>
        <input id="campaign-target" v-model="createForm.target_total" type="number" min="1" step="1" />
        <span class="field__hint">时间窗结束后累计恰好等于该值。</span>
      </div>
      <div class="field">
        <label for="campaign-window">时间窗（小时）</label>
        <input id="campaign-window" v-model="createForm.window_hours" type="number" min="1" step="1" />
        <span class="field__hint">按「时间窗 / 20」切片（2 小时 → 6 分钟/片）。</span>
      </div>
      <div class="field">
        <label for="campaign-start">开始时间（留空 = 立即）</label>
        <input id="campaign-start" v-model="createForm.start_at" type="datetime-local" />
      </div>
      <div class="field">
        <label for="campaign-seed">随机种子（留空 = 按时间戳）</label>
        <input id="campaign-seed" v-model="createForm.seed" type="number" step="1" />
        <span class="field__hint">填固定值便于复现同一套分摊曲线（测试/验收用）。</span>
      </div>
    </AppModal>

    <AppModal
      v-if="terminating"
      title="终止分摊活动"
      confirm-text="终止"
      :busy="terminateBusy"
      @cancel="terminating = null"
      @confirm="confirmTerminate"
    >
      <p v-if="terminateError" class="notice notice--error">{{ terminateError }}</p>
      <p>
        将立即停止「{{ terminating.merchant?.name }}」后续时间片的发放。<b>已发放部分不回滚</b>，可继续观察已有数据。
      </p>
    </AppModal>

    <AppDrawer
      :open="detail.open"
      :title="`分摊明细 · ${detail.row?.merchant?.name || ''}`"
      @close="detail.open = false"
    >
      <p v-if="detail.loading" class="inline-loading">加载中…</p>
      <p v-else-if="detail.error" class="notice notice--error">{{ detail.error }}</p>
      <template v-else>
        <p class="cell-sub" style="margin-bottom: 10px">
          目标 {{ detail.row?.target_total }} · 已发放 {{ detail.row?.applied_total }} ·
          共 {{ detail.slices.length }} 片
        </p>
        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>#</th>
                <th>计划量</th>
                <th>计划时间</th>
                <th>已入账</th>
                <th>入账时间</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="slice in detail.slices" :key="slice.index">
                <td class="num">{{ slice.index + 1 }}</td>
                <td class="num">{{ slice.planned }}</td>
                <td>{{ formatTime(slice.scheduled_at) }}</td>
                <td>{{ slice.applied ? '是' : '否' }}</td>
                <td>{{ formatTime(slice.applied_at) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </template>
    </AppDrawer>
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
