<script setup>
import { computed, nextTick, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import ImageUploader from '@/components/ImageUploader.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { apiRequest } from '@/lib/api'
import { formatDisplayTime } from '@/lib/timeDisplay'

// A2-17：活动图改上传（存 Spaces，禁止第三方外链）。提示尺寸以商家端平台活动中心
// 列表实际取图规格为准——商家端卡片图是 width=150 / height=100（3:2），
// 不再是文档里先写的 64×64，这里按实际渲染尺寸提示。
const ACTIVITY_IMAGE_SIZE_HINT = '推荐尺寸 150×100 像素（3:2 等比）；JPG / PNG / WebP，单张 ≤ 10MB'

const TABS = [
  { key: 'activities', label: '平台活动' },
  { key: 'program', label: '返佣规则' },
  // 2026-12-03：原「返佣发放」改为【返佣活动】（不并存），按邀请人分组就地发放。
  { key: 'commissions', label: '返佣活动' },
]

const state = reactive({
  tab: 'activities',
  kind: '',
  state: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
  notice: '',
})

const editorOpen = ref(false)
const editorBusy = ref(false)
const editorError = ref('')
const editorId = ref('')
const editor = reactive({
  title: '',
  kind: 'PERMANENT',
  start: '',
  end: '',
  description: '',
  image: '',
  sort_order: 0,
})

const participations = ref(null)
const participationItems = ref([])

const program = ref(null)
const programBusy = ref(false)
const programError = ref('')
const programForm = reactive({ tiers: [], valid_months: 12 })

// 2026-12-04：返佣三态同 tab 展示（累计中 / 待发放 / 已发放），默认不过滤。
const commissionState = ref('')
const commissionPeriod = ref('')
// A1（2026-12-04）：返佣活动搜索——同时匹配被邀请商家与推荐人（商家编号 / 店铺名）。
// 沿用全域规则：输入只改草稿，点【查询】或回车才发请求（不即时搜）。
const commissionQuery = ref('')
const commissionQueryDraft = ref('')
const calculating = ref(false)

// 2026-12-04：切换 tab 会立刻发新请求，而首屏「平台活动」的慢响应可能后到，
// 把返佣 tab 的 items 覆盖成活动行（row.referee 为空 → 页面报错/行消失）。
// 用递增序号丢弃过期响应，只让最后一次 load 写入状态。
let loadSeq = 0

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  const seq = ++loadSeq
  const tab = state.tab
  state.loading = true
  state.error = ''
  state.notice = ''
  try {
    if (tab === 'activities') {
      const params = new URLSearchParams({ page: String(state.page) })
      if (state.kind) params.set('kind', state.kind)
      if (state.state) params.set('state', state.state)
      const payload = await apiRequest(`/activities?${params}`)
      if (seq !== loadSeq) return
      state.items = payload.items
      state.meta = payload
    } else if (tab === 'commissions') {
      const params = new URLSearchParams({ page: String(state.page) })
      if (commissionState.value) params.set('state', commissionState.value)
      if (commissionPeriod.value) params.set('period', commissionPeriod.value)
      // A1：空 q 不上送（行为与旧版一致）。
      if (commissionQuery.value.trim()) params.set('q', commissionQuery.value.trim())
      const payload = await apiRequest(`/referrals/commissions?${params}`)
      if (seq !== loadSeq) return
      state.items = payload.items
      state.meta = payload
    }
  } catch (error) {
    if (seq !== loadSeq) return
    state.error = error.message
  } finally {
    if (seq === loadSeq) state.loading = false
  }
}

async function loadProgram() {
  try {
    const payload = await apiRequest('/referrals/program')
    program.value = payload.program
    programForm.tiers = (payload.program.tiers || []).map((tier) => ({ ...tier }))
    programForm.valid_months = payload.program.valid_months
  } catch (error) {
    state.error = error.message
  }
}

function switchTab(key) {
  state.tab = key
  state.page = 1
  state.error = ''
  if (key === 'program') {
    loadProgram()
  } else {
    load()
  }
}

function openEditor(row = null) {
  editorId.value = row?.id || ''
  editor.title = row?.title || ''
  editor.kind = row?.kind || 'PERMANENT'
  editor.start = row?.start || new Date().toISOString().slice(0, 10)
  editor.end = row?.end || ''
  editor.description = row?.description || ''
  editor.image = row?.image || ''
  editor.sort_order = row?.sort_order || 0
  editorError.value = ''
  editorOpen.value = true
}

async function saveActivity() {
  editorBusy.value = true
  editorError.value = ''
  const payload = {
    title: editor.title,
    kind: editor.kind,
    start: editor.start,
    end: editor.end || null,
    description: editor.description,
    image: editor.image,
    sort_order: Number(editor.sort_order),
  }
  try {
    if (editorId.value) {
      await adminWrite(`/activities/${editorId.value}`, payload, 'PATCH')
    } else {
      await adminWrite('/activities', payload)
    }
    editorOpen.value = false
    await load()
  } catch (error) {
    editorError.value = error.message
  } finally {
    editorBusy.value = false
  }
}

async function toggleActivity(row) {
  const action = row.state === 'ONGOING' ? 'end' : 'reopen'
  try {
    await adminWrite(`/activities/${row.id}/actions`, { action })
    await load()
  } catch (error) {
    state.error = error.message
  }
}

async function openParticipations(row) {
  participations.value = row
  participationItems.value = []
  try {
    const payload = await apiRequest(`/activities/${row.id}/participations?page_size=50`)
    participationItems.value = payload.items
  } catch (error) {
    state.error = error.message
  }
}

function addTier() {
  programForm.tiers.push({ min: '0', rate: '0' })
}

function removeTier(index) {
  programForm.tiers.splice(index, 1)
}

async function saveProgram() {
  programBusy.value = true
  programError.value = ''
  try {
    await adminWrite(
      '/referrals/program',
      {
        tiers: programForm.tiers,
        valid_months: Number(programForm.valid_months),
      },
      'PUT',
    )
    await loadProgram()
    state.notice = '返佣规则已保存。新规则只影响之后核算的月份。'
  } catch (error) {
    programError.value = error.message
  } finally {
    programBusy.value = false
  }
}

async function calculate() {
  calculating.value = true
  state.error = ''
  try {
    const payload = await adminWrite('/referrals/calculate', {})
    state.notice = `已核算 ${payload.period}，生成 ${payload.count} 条待发放记录。`
    await load()
  } catch (error) {
    state.error = error.message
  } finally {
    calculating.value = false
  }
}

async function payCommission(row) {
  if (payingId.value) return
  payingId.value = row.id
  state.error = ''
  try {
    await adminWrite(`/referrals/commissions/${row.id}/actions`, { action: 'pay' })
    // 只刷新当前 tab 的列表（局部刷新），不跳页、不重置筛选。
    await load()
    // load() 开头会清空 notice，所以成功提示放在刷新之后。
    state.notice = `已发放「${row.referee?.name || '该商家'}」的返佣。`
  } catch (error) {
    state.error = error.message
  } finally {
    payingId.value = null
  }
}

// 2026-12-03【返佣活动】：按邀请人（referrer）分组；月份筛选叠加时再按 period
// 分组，避免同一位邀请人不同月份的记录混在一组里（每行金额都是「当月」口径）。
const commissionGroups = computed(() => {
  const groups = new Map()
  for (const row of state.items || []) {
    const referrerId = row.referrer?.id || row.referrer?.name || 'unknown'
    const key = `${referrerId}|${row.period || ''}`
    let group = groups.get(key)
    if (!group) {
      group = {
        key,
        id: referrerId,
        name: row.referrer?.name || '—',
        period: row.period || '',
        rows: [],
        amount: 0,
        accruing: 0,
        pending: 0,
      }
      groups.set(key, group)
    }
    group.rows.push(row)
    group.amount += Number(row.amount) || 0
    if (row.state === 'ACCRUING') group.accruing += 1
    if (row.state === 'PENDING_PAY') group.pending += 1
  }
  return Array.from(groups.values())
})

const payingId = ref('')

// 2026-12-04：订单级明细（新接口 /referrals/commissions/<id>/orders）。
// 每行独立展开，明细按记录 id 缓存，避免重复请求；失败只影响该行。
const expandedCommissionId = ref('')
const commissionDetails = reactive({})
const detailLoading = ref('')
const detailError = reactive({})

function detailRows(commissionId) {
  const payload = commissionDetails[commissionId]
  if (!payload) return []
  const rows = Array.isArray(payload) ? payload : payload.orders || payload.items || []
  return Array.isArray(rows) ? rows : []
}

async function toggleCommissionDetails(row) {
  if (expandedCommissionId.value === row.id) {
    expandedCommissionId.value = ''
    return
  }
  expandedCommissionId.value = row.id
  detailError[row.id] = ''
  if (commissionDetails[row.id]) return
  detailLoading.value = row.id
  try {
    commissionDetails[row.id] = await apiRequest(
      `/referrals/commissions/${row.id}/orders?page_size=200`,
    )
  } catch (error) {
    detailError[row.id] = error.message
    delete commissionDetails[row.id]
  } finally {
    detailLoading.value = ''
  }
}

function orderNo(row) {
  return row.order_public_id || row.order_id || row.public_id || row.order_no || '—'
}

function orderAmount(row) {
  const value = row.items_total ?? row.amount ?? row.order_amount
  return value == null || value === '' ? '—' : `$ ${value}`
}

function orderRate(row) {
  return row.rate == null || row.rate === '' ? '—' : `${row.rate}%`
}

function orderContribution(row) {
  const value = row.contribution ?? row.commission_amount ?? row.amount
  return value == null || value === '' ? '—' : `$ ${value}`
}

function detailTotal(rows, key) {
  return rows.reduce((sum, row) => {
    const value = Number(
      key === 'contribution'
        ? row.contribution ?? row.commission_amount ?? row.amount
        : row.items_total ?? row.order_amount ?? 0,
    )
    return sum + (Number.isFinite(value) ? value : 0)
  }, 0)
}

// 后端 /orders 会直接给贡献合计与四舍五入差额；优先用它，缺字段时本地累加。
function detailContributionTotal(commissionId, rows) {
  const payload = commissionDetails[commissionId]
  if (payload && !Array.isArray(payload) && payload.contribution_total != null) {
    const value = Number(payload.contribution_total)
    if (Number.isFinite(value)) return value
  }
  return detailTotal(rows, 'contribution')
}

function detailRoundingDiff(commissionId) {
  const payload = commissionDetails[commissionId]
  if (payload && !Array.isArray(payload) && payload.rounding_diff != null) {
    const value = Number(payload.rounding_diff)
    if (Number.isFinite(value)) return value
  }
  return 0
}

// 金额合计与记录金额是否一致（有后端差额字段时以后端为准）。
function detailMatchesRecord(row) {
  const rows = detailRows(row.id)
  if (!rows.length) return true
  const diff = Math.abs(detailRoundingDiff(row.id))
  if (diff > 0) return diff <= 0.02
  return Math.abs(detailContributionTotal(row.id, rows) - Number(row.amount || 0)) <= 0.02
}

// 档位：后端新增 tier_label；未返回时退回比例（不编造档位名）。
function tierText(row) {
  return row.tier_label || (row.rate != null && row.rate !== '' ? `${row.rate}%` : '—')
}

// 发放人：后端若返回 paid_by（姓名或账号）就显示，缺失显示「—」。
function paidByText(row) {
  return row.paid_by_name || row.paid_by || '—'
}

// G-01：时间显示统一走 lib/datetime（locale = 当前界面语言），解析失败原样透传。
function formatTime(value) {
  return formatDisplayTime(value)
}

// A2-17：替换活动图——先清空再唤起选图（ImageUploader 单图模式下有图时隐藏上传按钮）。
const activityImageUploader = ref(null)
async function replaceActivityImage() {
  editor.image = ''
  await nextTick()
  activityImageUploader.value?.pick?.()
}

// A2-10 / X2-02：活动图点击放大（表格内缩略图同样可点）。
const box = reactive({ open: false, images: [], index: 0 })
function openLightbox(images, index = 0) {
  const list = (Array.isArray(images) ? images : [images])
    .map((url) => String(url || '').trim())
    .filter(Boolean)
  if (!list.length) return
  Object.assign(box, { open: true, images: list, index })
}

function goPage(page) {
  state.page = page
  load()
}

// X2-03：空态区分「无数据 / 筛选无结果 / 加载失败」。
const activityHasFilters = computed(() => Boolean(state.kind || state.state))
const commissionHasFilters = computed(() =>
  Boolean(commissionState.value || commissionPeriod.value || commissionQuery.value.trim()),
)

function applyCommissionQuery() {
  // 点【查询】/回车才生效：草稿写入已提交值（trim 后为空 = 不筛选）。
  commissionQuery.value = commissionQueryDraft.value
  load(true)
}

function clearActivityFilters() {
  state.kind = ''
  state.state = ''
  load(true)
}

function clearCommissionFilters() {
  commissionState.value = ''
  commissionPeriod.value = ''
  commissionQuery.value = ''
  commissionQueryDraft.value = ''
  load(true)
}

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>平台活动与推荐返佣</h1>
        <p>创建带图片的活动，维护推荐阶梯并按笔确认发放返佣；核算只生成待发放，不会直接入钱包。</p>
      </div>
      <div class="page-intro__actions">
        <button
          v-if="state.tab === 'activities'"
          type="button"
          class="btn btn--primary"
          @click="openEditor()"
        >
          创建活动
        </button>
        <button
          v-if="state.tab === 'commissions'"
          type="button"
          class="btn"
          :disabled="calculating"
          @click="calculate"
        >
          {{ calculating ? '核算中…' : '核算上月返佣' }}
        </button>
      </div>
    </div>

    <div class="panel">
      <div class="tabs">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          :class="{ 'is-active': state.tab === tab.key }"
          @click="switchTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <p v-if="state.error" class="notice notice--error" style="margin: 16px 20px">
        {{ state.error }}
      </p>
      <p v-if="state.notice" class="notice notice--ok" style="margin: 16px 20px">
        {{ state.notice }}
      </p>

      <template v-if="state.tab === 'activities'">
        <div class="toolbar">
          <select v-model="state.kind" @change="load(true)">
            <option value="">全部类型</option>
            <option value="PERMANENT">常驻活动</option>
            <option value="LIMITED">限时活动</option>
          </select>
          <select v-model="state.state" @change="load(true)">
            <option value="">全部状态</option>
            <option value="ONGOING">进行中</option>
            <option value="ENDED">已结束</option>
          </select>
          <button type="button" class="btn" @click="load(true)">查询</button>
        </div>

        <div class="data-table-wrap">
          <table class="data-table">
            <thead>
              <tr>
                <th>活动</th>
                <th>类型</th>
                <th>活动时间</th>
                <th>参与商家</th>
                <th>状态</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in state.items" :key="row.id">
                <td>
                  <div style="display: flex; gap: 10px; align-items: center">
                    <img
                      v-if="row.image"
                      :src="row.image"
                      alt="活动图片"
                      class="thumb thumb--clickable"
                      @click="openLightbox([row.image])"
                    />
                    <div>
                      <span class="cell-strong">{{ row.title }}</span>
                      <span v-if="row.is_referral" class="cell-sub">推荐返佣常驻活动</span>
                    </div>
                  </div>
                </td>
                <td>{{ row.kind === 'LIMITED' ? '限时活动' : '常驻活动' }}</td>
                <td>{{ row.start }} ~ {{ row.end || '长期有效' }}</td>
                <td class="num">{{ row.participants }}</td>
                <td><StatusTag :value="row.state" /></td>
                <td>
                  <div class="row-actions">
                    <button type="button" class="btn btn--sm" @click="openParticipations(row)">
                      参与记录
                    </button>
                    <button type="button" class="btn btn--sm" @click="openEditor(row)">编辑</button>
                    <button type="button" class="btn btn--sm" @click="toggleActivity(row)">
                      {{ row.state === 'ONGOING' ? '结束' : '重新开放' }}
                    </button>
                  </div>
                </td>
              </tr>
              <tr v-if="!state.loading && state.items.length === 0">
                <td colspan="6">
                  <EmptyState
                    :variant="state.error ? 'error' : activityHasFilters ? 'filtered' : 'empty'"
                    :title="state.error || activityHasFilters ? '' : '还没有创建活动。'"
                    @action="state.error ? load(true) : clearActivityFilters()"
                  />
                </td>
              </tr>
              <tr v-if="state.loading">
                <td colspan="6" class="data-table__empty">加载中…</td>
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
      </template>

      <template v-else-if="state.tab === 'program'">
        <div class="panel__body">
          <p v-if="programError" class="notice notice--error">{{ programError }}</p>
          <p class="field__hint">
            按每位新人的当月已完成订单金额匹配单一档位（不做分段累进）。核算后比例固定为当期快照，后续改规则不追溯。
          </p>
          <div
            v-for="(tier, index) in programForm.tiers"
            :key="index"
            class="form-grid form-grid--tight"
            style="margin-top: 12px"
          >
            <div class="field">
              <label :for="`tier-min-${index}`">档位最低金额（第 {{ index + 1 }} 档）</label>
              <input
                :id="`tier-min-${index}`"
                v-model="tier.min"
                type="number"
                min="0"
                step="0.01"
              />
            </div>
            <div class="field">
              <label :for="`tier-rate-${index}`">返佣比例（%）</label>
              <input
                :id="`tier-rate-${index}`"
                v-model="tier.rate"
                type="number"
                min="0"
                max="100"
                step="0.01"
              />
            </div>
            <div class="field">
              <span class="field__label">&nbsp;</span>
              <button
                type="button"
                class="btn btn--sm"
                :disabled="programForm.tiers.length <= 1"
                @click="removeTier(index)"
              >
                移除
              </button>
            </div>
          </div>
          <button type="button" class="btn btn--sm" style="margin-top: 10px" @click="addTier">
            新增档位
          </button>

          <div class="form-grid" style="margin-top: 16px">
            <div class="field">
              <label for="valid-months">返佣有效月数</label>
              <input
                id="valid-months"
                v-model="programForm.valid_months"
                type="number"
                min="1"
                step="1"
              />
            </div>
          </div>

          <div class="form-actions">
            <button
              type="button"
              class="btn btn--primary"
              :disabled="programBusy"
              @click="saveProgram"
            >
              {{ programBusy ? '保存中…' : '保存规则' }}
            </button>
          </div>
        </div>
      </template>

      <template v-else>
        <div class="toolbar">
          <select v-model="commissionState" @change="load(true)">
            <option value="">全部状态</option>
            <option value="ACCRUING">累计中</option>
            <option value="PENDING_PAY">待发放</option>
            <option value="PAID">已发放</option>
          </select>
          <input
            v-model="commissionPeriod"
            type="month"
            aria-label="核算月份"
            @change="load(true)"
          />
          <!-- A1：搜索被邀请商家 / 推荐人（商家编号精确优先，店铺名模糊）。 -->
          <input
            v-model="commissionQueryDraft"
            type="search"
            class="toolbar__search"
            placeholder="搜索被邀请商家 / 推荐人（编号 / 名称）"
            aria-label="搜索被邀请商家或推荐人"
            @keyup.enter="applyCommissionQuery"
          />
          <button type="button" class="btn btn--primary" @click="applyCommissionQuery">
            {{ state.loading ? '查询中…' : '查询' }}
          </button>
          <button type="button" class="btn" @click="clearCommissionFilters">重置</button>
        </div>

        <div v-if="state.loading" class="data-table__empty">加载中…</div>
        <div v-else-if="!commissionGroups.length" class="commission-empty">
          <EmptyState
            :variant="state.error ? 'error' : commissionHasFilters ? 'filtered' : 'empty'"
            :title="state.error || commissionHasFilters ? '' : '还没有返佣记录。'"
            @action="state.error ? load(true) : clearCommissionFilters()"
          />
        </div>
        <div v-else class="commission-groups">
          <section v-for="group in commissionGroups" :key="group.key" class="commission-group">
            <header class="commission-group__head">
              <div class="commission-group__who">
                <span class="cell-strong">{{ group.name }}</span>
                <span class="cell-sub mono">{{ group.id }}</span>
                <span v-if="!commissionPeriod && group.period" class="cell-sub">
                  {{ group.period }}
                </span>
              </div>
              <div class="commission-group__stats">
                <span>被邀请商家 <b>{{ group.rows.length }}</b></span>
                <span>合计 <b>$ {{ group.amount.toFixed(2) }}</b></span>
                <span v-if="group.accruing" class="commission-group__accruing">
                  累计中 <b>{{ group.accruing }}</b>
                </span>
                <span v-if="group.pending" class="commission-group__pending">
                  待发放 <b>{{ group.pending }}</b>
                </span>
              </div>
            </header>
            <div class="data-table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th>被邀请商家</th>
                    <th>累计订单金额</th>
                    <th>当前档位</th>
                    <th>返佣金额</th>
                    <th>已完成订单数</th>
                    <th>状态</th>
                    <th>发放时间 / 发放人</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  <template v-for="row in group.rows" :key="row.id">
                    <tr>
                      <td>
                        <span class="cell-strong">{{ row.referee?.name || '—' }}</span>
                        <span class="cell-sub mono">{{ row.referee?.id || '' }}</span>
                      </td>
                      <td class="num">$ {{ row.shipped_amount }}</td>
                      <td>{{ tierText(row) }}</td>
                      <td class="num">
                        $ {{ row.amount }}
                        <span v-if="row.state === 'ACCRUING'" class="cell-sub">预估</span>
                      </td>
                      <td class="num">{{ row.order_count == null ? '—' : row.order_count }}</td>
                      <td>
                        <StatusTag
                          :value="row.state"
                          :labels="{ ACCRUING: ['累计中', 'info'], PAID: '已发放' }"
                        />
                      </td>
                      <td>
                        <template v-if="row.state === 'PAID'">
                          <span class="cell-sub">
                            {{ row.paid_at ? formatTime(row.paid_at) : '未发放' }}
                          </span>
                          <span class="cell-sub">发放人：{{ paidByText(row) }}</span>
                        </template>
                        <span v-else class="cell-sub">—</span>
                      </td>
                      <td>
                        <div class="row-actions">
                          <button
                            v-if="row.state === 'PENDING_PAY'"
                            type="button"
                            class="btn btn--sm btn--primary"
                            :disabled="Boolean(payingId)"
                            @click="payCommission(row)"
                          >
                            {{ payingId === row.id ? '发放中…' : '发放' }}
                          </button>
                          <!-- 累计中：只展示预估，不提供发放入口。 -->
                          <span v-else-if="row.state === 'ACCRUING'" class="cell-sub">
                            月底核算
                          </span>
                          <button
                            type="button"
                            class="btn btn--sm"
                            @click="toggleCommissionDetails(row)"
                          >
                            {{ expandedCommissionId === row.id ? '收起明细' : '订单明细' }}
                          </button>
                        </div>
                      </td>
                    </tr>
                    <tr v-if="expandedCommissionId === row.id" class="commission-detail-row">
                      <td colspan="8">
                        <div v-if="detailLoading === row.id" class="cell-sub">明细加载中…</div>
                        <div v-else-if="detailError[row.id]" class="notice notice--error">
                          {{ detailError[row.id] }}
                        </div>
                        <template v-else>
                          <div v-if="!detailRows(row.id).length" class="cell-sub">
                            本月还没有已完成订单。
                          </div>
                          <template v-else>
                            <table class="data-table data-table--nested">
                              <thead>
                                <tr>
                                  <th>订单号</th>
                                  <th>完成时间</th>
                                  <th>订单金额</th>
                                  <th>费率</th>
                                  <th>贡献金额</th>
                                </tr>
                              </thead>
                              <tbody>
                                <tr v-for="order in detailRows(row.id)" :key="orderNo(order)">
                                  <td class="mono">{{ orderNo(order) }}</td>
                                  <td>{{ order.settled_at ? formatTime(order.settled_at) : '—' }}</td>
                                  <td class="num">{{ orderAmount(order) }}</td>
                                  <td>{{ orderRate(order) }}</td>
                                  <td class="num">{{ orderContribution(order) }}</td>
                                </tr>
                                <tr class="commission-detail-row__total">
                                  <td colspan="4">合计（记录金额 $ {{ row.amount }}）</td>
                                  <td class="num">
                                    $ {{ detailContributionTotal(row.id, detailRows(row.id)).toFixed(2) }}
                                  </td>
                                </tr>
                              </tbody>
                            </table>
                            <p v-if="!detailMatchesRecord(row)" class="notice notice--error">
                              订单明细合计与记录金额不一致（差额可能来自逐笔四舍五入）。
                            </p>
                          </template>
                        </template>
                      </td>
                    </tr>
                  </template>
                </tbody>
              </table>
            </div>
          </section>
        </div>

        <AppPager
          :page="state.meta.page || 1"
          :page-size="state.meta.page_size || 20"
          :total="state.meta.total || 0"
          :has-next="state.meta.has_next"
          @change="goPage"
        />
      </template>
    </div>

    <AppDrawer
      v-if="participations"
      :title="`参与记录 · ${participations.title}`"
      @close="participations = null"
    >
      <table v-if="participationItems.length" class="data-table">
        <thead>
          <tr>
            <th>商家</th>
            <th>参与时间</th>
            <th>新增曝光</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in participationItems" :key="row.id">
            <td>{{ row.merchant }}</td>
            <td>{{ formatTime(row.joined_at) }}</td>
            <td class="num">{{ row.exposure_added }}</td>
          </tr>
        </tbody>
      </table>
      <EmptyState v-else title="还没有商家参与该活动。" />
    </AppDrawer>
    <AppModal
      v-if="editorOpen"
      :title="editorId ? '编辑活动' : '创建活动'"
      confirm-text="保存"
      :busy="editorBusy"
      @cancel="editorOpen = false"
      @confirm="saveActivity"
    >
      <p v-if="editorError" class="notice notice--error">{{ editorError }}</p>
      <div class="form-grid">
        <div class="field">
          <label for="activity-title">活动标题</label>
          <input id="activity-title" v-model="editor.title" type="text" maxlength="160" />
        </div>
        <div class="field">
          <label for="activity-kind">活动类型（勾选限时/长期）</label>
          <select id="activity-kind" v-model="editor.kind">
            <option value="PERMANENT">长期（常驻）：创建即生效，不展示时间</option>
            <option value="LIMITED">限时：需设置起止日期，到期自动下架</option>
          </select>
        </div>
        <div v-if="editor.kind === 'LIMITED'" class="field">
          <label for="activity-start">开始日期</label>
          <input id="activity-start" v-model="editor.start" type="date" />
        </div>
        <div v-if="editor.kind === 'LIMITED'" class="field">
          <label for="activity-end">结束日期（到期自动下架）</label>
          <input id="activity-end" v-model="editor.end" type="date" />
        </div>
        <div v-if="editor.kind === 'PERMANENT'" class="field">
          <span class="field__hint">长期活动创建即立即生效，商家端不展示任何时间。</span>
        </div>
        <div class="field">
          <label for="activity-sort">排序</label>
          <input id="activity-sort" v-model="editor.sort_order" type="number" min="0" step="1" />
        </div>
      </div>
      <div class="field" style="margin-top: 12px">
        <span class="field__label">活动图片（上传，不支持填写外链）</span>
        <ImageUploader
          ref="activityImageUploader"
          v-model="editor.image"
          purpose="cms"
          :max-size-mb="10"
          label="活动图片"
          :hint="ACTIVITY_IMAGE_SIZE_HINT"
        />
        <!-- A2-17：已上传时给一个直白的替换入口（先清空再唤起选图）。 -->
        <button
          v-if="editor.image"
          type="button"
          class="btn btn--sm"
          style="margin-top: 8px"
          @click="replaceActivityImage"
        >
          替换图片
        </button>
      </div>
      <div class="field" style="margin-top: 12px">
        <label for="activity-desc">活动说明</label>
        <textarea id="activity-desc" v-model="editor.description" rows="3" />
      </div>
    </AppModal>

    <!-- A2-10 / X2-02：活动图点击放大。 -->
    <ImageLightbox
      v-if="box.open"
      :images="box.images"
      :start-index="box.index"
      @close="box.open = false"
    />
  </section>
</template>

<style scoped>
.thumb--clickable {
  cursor: zoom-in;
}

/* 2026-12-03【返佣活动】：按邀请人分组的卡片式列表。 */
.commission-groups {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 0 20px 20px;
}

.commission-group {
  border: 1px solid #e2e8f0;
  border-radius: 6px;
  overflow: hidden;
  background: #fff;
}

.commission-group__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 16px;
  padding: 10px 14px;
  background: #f7f9fc;
  border-bottom: 1px solid #e2e8f0;
}

.commission-group__who {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 8px;
}

.commission-group__stats {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 12px;
  color: #5b6b82;
}

.commission-group__stats b {
  color: #243751;
}

.commission-group__pending b {
  color: #c31324;
}

.commission-group__accruing b {
  color: #1f6feb;
}

/* 订单级明细（2026-12-04）：嵌套表格 + 合计行。 */
.data-table--nested {
  margin: 8px 0 10px;
  background: #fbfcfe;
}

.data-table--nested th {
  font-size: 12px;
  color: #5b6b82;
}

.commission-detail-row__total td {
  font-weight: 600;
  background: #f4f7fb;
}

.commission-empty {
  padding: 0 20px;
}
</style>
