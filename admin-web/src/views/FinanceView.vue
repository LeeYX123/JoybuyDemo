<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { refreshWithdrawalBadge } from '@/composables/useWithdrawalBadge'
import { apiRequest } from '@/lib/api'
import { formatUsd } from '@/lib/money'
import { formatDisplayTime } from '@/lib/timeDisplay'

const TABS = [
  { key: 'withdrawals', label: '提现审核' },
  { key: 'ledger', label: '资金流水' },
]

const WITHDRAWAL_STATES = [
  { key: 'PENDING', label: '待审核' },
  { key: 'APPROVED', label: '审核通过' },
  { key: 'TRANSFERRING', label: '转账中' },
  // 迭代04 M03：管理端与商家端统一显示【转账成功】（旧文案「已到账」作废）。
  { key: 'PAID', label: '转账成功' },
  { key: 'REJECTED', label: '已打回' },
  { key: 'FAILED', label: '转账失败' },
]

// 提现状态标签只在资金审核页覆盖 PAID 文案，不动全局 StatusTag（返佣等仍用「已到账」）。
// 值用 [文案, 色调] 数组：待审核=橙、审核通过/转账中=蓝、到账=绿、打回/失败=红；
// 与一键下单页（AutoOrdersView）同一套语义色（灰橙待处理 / 蓝进行中 / 绿成功 / 红失败），
// 列表状态列与详情状态块共用这一张表，保证同状态同色。
const WITHDRAWAL_TAG_LABELS = {
  PENDING: ['待审核', 'warn'],
  APPROVED: ['审核通过', 'info'],
  TRANSFERRING: ['转账中', 'info'],
  PAID: ['转账成功', 'ok'],
  REJECTED: ['已打回', 'danger'],
  FAILED: ['转账失败', 'danger'],
}

const LEDGER_KINDS = [
  { key: 'RECHARGE', label: '充值入账' },
  { key: 'WITHDRAWAL', label: '提现申请' },
  { key: 'ORDER_SHIPPING', label: '订单发货' },
  { key: 'ORDER_SETTLEMENT', label: '订单回款' },
  { key: 'REFERRAL_COMMISSION', label: '推荐返佣' },
  { key: 'ADJUSTMENT', label: '余额调整' },
]

const state = reactive({
  tab: 'withdrawals',
  // A2-05：进入提现审核页默认【全部状态】，且不记忆上次选择（刷新后仍回全部）。
  // 待审核数量不靠默认筛选保证——统计卡与侧边徽标一直在。
  wdState: '',
  ledgerKind: '',
  // 资金流水页的商家筛选（商家 public_id，服务端按 ID / 名称模糊匹配）。
  ledgerMerchant: '',
  q: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
})

const summary = ref(null)

const actionTarget = ref(null)
const actionKind = ref('')
const actionBusy = ref(false)
const actionError = ref('')
const actionForm = reactive({ fee: '0.00', reference: '', reason: '' })

const rechargeOpen = ref(false)
const rechargeBusy = ref(false)
const rechargeError = ref('')
const rechargeForm = reactive({ merchantId: '', amount: '', note: '' })
// 二次确认（迭代04 M07）：确认框展示商家名称、充值金额、充值后余额预估。
const rechargeConfirmOpen = ref(false)
const rechargeMerchant = ref(null)

// 资金流水页商家筛选的已选项（保留名称 + 全 ID 供列表头部展示）。
const ledgerMerchantOption = ref(null)

// 资金流水详情抽屉（迭代04 M09）：状态时间节点 + 时间可编辑。
const ledgerDetail = ref(null)
const ledgerNodes = ref([])
const ledgerNodesLoading = ref(false)
const ledgerNodesError = ref('')
const editingNodeCode = ref('')
const editingNodeTime = ref('')
const nodeSaving = ref(false)
const nodeError = ref('')

// 2026-11-28 可搜索下拉框：充值选商家 / 资金流水筛商家共用（名称/编号均可查）。
function fetchMerchants(q) {
  return apiRequest(`/finance/merchants?q=${encodeURIComponent(q)}`)
}

// 2026-12-03 用户口径：资金流水不再展示内部【备注】，改为展示【状态】，且状态
// **必须与上游业务对象自己的状态词一致**（提现完成后是「转账成功」，不是「已完成」）。
// 文案/色调由后端按流水类型逐条算出（status_label / status_tone / status_source），
// 前端只负责展示，不再自己维护一套统一枚举。
const LEDGER_STATUS_SOURCE_LABELS = {
  WITHDRAWAL: '提现单状态',
  MERCHANT_ORDER: '商家子单状态',
  REFERRAL_COMMISSION: '返佣单状态',
  WALLET_ENTRY: '充值单状态',
}
const LEDGER_STATUS_MISSING_HINT = '该流水没有可追溯的上游单据（历史/演示数据），按「—」展示。'

function ledgerStatusTone(row) {
  return row?.status_tone ? `tag--${row.status_tone}` : 'tag--gray'
}

function ledgerStatusTitle(row) {
  const source = LEDGER_STATUS_SOURCE_LABELS[row?.status_source]
  return source ? `状态来源：${source}` : LEDGER_STATUS_MISSING_HINT
}

async function loadSummary() {
  try {
    const payload = await apiRequest('/finance/summary')
    summary.value = payload.summary
  } catch (error) {
    state.error = error.message
  }
}

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    let path = '/finance/withdrawals'
    if (state.tab === 'ledger') {
      path = '/finance/ledger'
      if (state.ledgerKind) params.set('kind', state.ledgerKind)
      if (state.ledgerMerchant) params.set('merchant', state.ledgerMerchant)
    } else if (state.wdState) {
      params.set('state', state.wdState)
    }
    if (state.q.trim()) params.set('q', state.q.trim())
    const payload = await apiRequest(`${path}?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

function switchTab(key) {
  state.tab = key
  state.q = ''
  state.page = 1
  state.ledgerMerchant = ''
  ledgerMerchantOption.value = null
  load()
}

function openAction(row, kind) {
  actionTarget.value = row
  actionKind.value = kind
  actionError.value = ''
  actionForm.fee = kind === 'approve' ? '0.00' : ''
  actionForm.reference = ''
  actionForm.reason = ''
}

// 两步流转（2026-11-28）：审核通过 → 转账中；转账中 → 转账成功 / 转账失败（必填原因）。
const ACTION_TITLES = {
  approve: '审核通过（进入转账中）',
  reject: '打回提现',
  start_transfer: '开始转账',
  mark_paid: '确认转账成功',
  mark_failed: '确认转账失败',
}

// 详情抽屉（列表/详情都能看到失败或打回原因）。
const detail = ref(null)

// A2-06：提现审核详情展示三个状态时间节点。
// 正式契约（be-ops 已实现）：payload 直接给 `nodes[{code,label,time,state,note}]`
// （state: done|failed|pending）以及 `review_status`/`transfer_status`/`applied_at`/
// `reviewed_at`/`review_reason`。旧字段（created_at/approved_at/state/reason）只做兜底。
const withdrawalNodes = computed(() => {
  const row = detail.value
  if (!row) return []
  if (Array.isArray(row.nodes) && row.nodes.length) {
    return row.nodes.map((node, index) => {
      const failed = node.state === 'failed'
      // 后端第 3 节点文案固定为「转账成功（已到账）」，失败时前端改显示「转账失败」。
      const label = failed && String(node.label || '').includes('转账成功') ? '转账失败' : node.label
      return {
        code: node.code || `node_${index}`,
        label: label || '—',
        time: node.time ?? null,
        tone: failed ? 'error' : node.state === 'done' ? 'ok' : 'pending',
        note: node.note || '',
      }
    })
  }
  // —— 旧 payload 兜底：按 state 推导（PASSED/APPROVED 视为审核通过） ——
  const reviewStatus =
    row.review_status ||
    (row.state === 'REJECTED' ? 'REJECTED' : row.state === 'PENDING' ? 'PENDING' : 'PASSED')
  const transferStatus =
    row.transfer_status ||
    { PAID: 'PASSED', FAILED: 'FAILED', TRANSFERRING: 'IN_PROGRESS' }[row.state] ||
    'PENDING'
  const applied = row.applied_at ?? row.created_at ?? null
  const reviewed = row.reviewed_at ?? row.approved_at ?? null
  const reason = row.review_reason || row.reason || ''
  const nodes = [{ code: 'APPLIED', label: '商家申请', time: applied, tone: 'done', note: '' }]

  if (reviewStatus === 'REJECTED') {
    nodes.push({
      code: 'REJECTED',
      label: '已打回',
      time: reviewed,
      tone: 'error',
      note: reason ? `原因：${reason}` : '',
    })
    return nodes
  }
  nodes.push({
    code: 'APPROVED',
    label: '审核通过',
    time: reviewed,
    tone: reviewed ? 'ok' : 'pending',
    note: '',
  })
  if (transferStatus === 'PASSED') {
    nodes.push({
      code: 'PAID',
      label: '转账成功（已到账）',
      time: row.paid_at ?? null,
      tone: 'ok',
      note: '',
    })
  } else if (transferStatus === 'FAILED') {
    nodes.push({
      code: 'PAID',
      label: '转账失败',
      time: row.paid_at ?? null,
      tone: 'error',
      note: reason ? `原因：${reason}` : '',
    })
  } else {
    nodes.push({
      code: 'PAID',
      label: '转账成功（已到账）',
      time: null,
      tone: 'pending',
      note: '',
    })
  }
  return nodes
})

// X2-03：列表空态分三态（无数据 / 筛选无结果 / 加载失败），加载中不显示空态。
const withdrawalEmptyVariant = computed(() => {
  if (state.error) return 'error'
  if (state.wdState || state.q.trim()) return 'filtered'
  return 'empty'
})
const ledgerEmptyVariant = computed(() => {
  if (state.error) return 'error'
  if (state.ledgerKind || state.q.trim() || state.ledgerMerchant) return 'filtered'
  return 'empty'
})

// X2-01：资金流水只展示子订单号；父订单号不对外展示。
// 字段口径（与商家端统一，be-finance 确认）：merchant_order_no（别名 merchant_order_id），
// 充值/调整/提现等无子单的流水为 null —— 此时整块不渲染，绝不回落到父订单号 order_id。
const ledgerChildOrderNo = computed(() => {
  const row = ledgerDetail.value
  if (!row) return ''
  return (
    row.merchant_order_no || row.merchant_order_id || row.child_order_no || row.order_no || ''
  )
})

// 提现单号：与商家端统一用 withdrawal_no（WD+YYYYMMDD+6 位）；无该字段时回退申请 ID。
function withdrawalNo(row) {
  return row?.withdrawal_no || row?.id || '—'
}

function openDetail(row) {
  detail.value = row
}

async function refreshAfterAction() {
  // 列表 + 顶部统计 + 侧边导航徽标一起刷新（审核后徽标应立刻 -1）。
  await Promise.all([load(), loadSummary(), refreshWithdrawalBadge()])
}

async function submitAction() {
  if (!actionTarget.value) return
  const needsReason = ['reject', 'mark_failed'].includes(actionKind.value)
  if (needsReason) {
    const reason = actionForm.reason.trim()
    if (!reason) {
      actionError.value =
        actionKind.value === 'mark_failed' ? '请填写转账失败原因。' : '请填写打回原因。'
      return
    }
    if (reason.length > 100) {
      actionError.value = '原因不能超过 100 个字。'
      return
    }
  }
  actionBusy.value = true
  actionError.value = ''
  try {
    await adminWrite(`/finance/withdrawals/${actionTarget.value.id}/actions`, {
      action: actionKind.value,
      fee: actionKind.value === 'approve' ? actionForm.fee : undefined,
      reference:
        actionKind.value === 'start_transfer' || actionKind.value === 'mark_paid'
          ? actionForm.reference || undefined
          : undefined,
      reason: needsReason ? actionForm.reason.trim() : undefined,
    })
    actionTarget.value = null
    await refreshAfterAction()
  } catch (error) {
    actionError.value = error.message
  } finally {
    actionBusy.value = false
  }
}

// ---------------------------------------------------------------------------
// M07 钱包充值：表单 → 二次确认（商家名称 / 充值金额 / 充值后余额预估）→ 提交
// ---------------------------------------------------------------------------

const rechargeAmount = computed(() => Number(rechargeForm.amount))
const rechargeAmountValid = computed(
  () =>
    rechargeForm.amount !== '' &&
    Number.isFinite(rechargeAmount.value) &&
    rechargeAmount.value > 0 &&
    /^\d+(\.\d{1,2})?$/.test(String(rechargeForm.amount).trim()),
)
const rechargeAfterBalance = computed(() => {
  if (!rechargeMerchant.value || !rechargeAmountValid.value) return null
  const before = Number(rechargeMerchant.value.wallet_balance || 0)
  return before + rechargeAmount.value
})

function onRechargeMerchantChange(option) {
  rechargeMerchant.value = option
  rechargeError.value = ''
}

function openRechargeConfirm() {
  rechargeError.value = ''
  if (!rechargeForm.merchantId) {
    rechargeError.value = '请先选择一个商家。'
    return
  }
  if (!rechargeMerchant.value) {
    rechargeError.value = '请从下拉候选中选择商家（不要只输入文字）。'
    return
  }
  if (!rechargeAmountValid.value) {
    rechargeError.value = '充值金额必须大于 0，且最多两位小数。'
    return
  }
  rechargeConfirmOpen.value = true
}

function cancelRechargeConfirm() {
  if (rechargeBusy.value) return
  rechargeConfirmOpen.value = false
}

async function submitRecharge() {
  if (rechargeBusy.value) return
  // 二次确认框里的信息必须与实际提交一致：提交前再校验一次。
  if (!rechargeForm.merchantId || !rechargeAmountValid.value) {
    rechargeConfirmOpen.value = false
    rechargeError.value = '商家或充值金额已变更，请重新确认。'
    return
  }
  rechargeBusy.value = true
  rechargeError.value = ''
  try {
    await adminWrite('/finance/recharges', {
      merchant_id: rechargeForm.merchantId,
      amount: rechargeForm.amount,
      note: rechargeForm.note,
    })
    rechargeConfirmOpen.value = false
    rechargeOpen.value = false
    rechargeForm.merchantId = ''
    rechargeForm.amount = ''
    rechargeForm.note = ''
    rechargeMerchant.value = null
    await Promise.all([load(), loadSummary()])
  } catch (error) {
    rechargeError.value = error.message
  } finally {
    rechargeBusy.value = false
  }
}

// ---------------------------------------------------------------------------
// M08 资金流水商家筛选
// ---------------------------------------------------------------------------

function onLedgerMerchantChange(option) {
  ledgerMerchantOption.value = option || null
  state.ledgerMerchant = option ? String(option.id) : ''
  // 2026-12-03：选中候选只回填，列表查询交给【查询】/回车。
}

function clearLedgerMerchant() {
  ledgerMerchantOption.value = null
  state.ledgerMerchant = ''
  load(true)
}

// ---------------------------------------------------------------------------
// M09 资金流水详情：状态时间节点展示 / 编辑
// ---------------------------------------------------------------------------

// 后端返回平台时区（Europe/London）的 ISO：编辑框原样截取墙上时间回填，
// 不用 new Date() 转浏览器时区；保存时也提交同形状的 naive 字符串（= 平台时间）。
function toLocalInput(value) {
  if (!value) return ''
  const match = String(value).match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})/)
  return match ? `${match[1]}T${match[2]}:${match[3]}` : ''
}

async function openLedgerDetail(row) {
  ledgerDetail.value = { ...row }
  ledgerNodes.value = []
  ledgerNodesError.value = ''
  editingNodeCode.value = ''
  nodeError.value = ''
  ledgerNodesLoading.value = true
  try {
    const payload = await apiRequest(`/finance/ledger/${row.id}/nodes`)
    ledgerNodes.value = payload.nodes || []
    ledgerDetail.value = payload.entry || ledgerDetail.value
  } catch (error) {
    ledgerNodesError.value = error.message
  } finally {
    ledgerNodesLoading.value = false
  }
}

function closeLedgerDetail() {
  ledgerDetail.value = null
  ledgerNodes.value = []
  editingNodeCode.value = ''
  nodeError.value = ''
}

function startEditNode(node) {
  editingNodeCode.value = node.code
  editingNodeTime.value = toLocalInput(node.occurred_at)
  nodeError.value = ''
}

function cancelEditNode() {
  editingNodeCode.value = ''
  editingNodeTime.value = ''
  nodeError.value = ''
}

async function saveNodeTime(node) {
  if (!ledgerDetail.value || !editingNodeTime.value) {
    nodeError.value = '请选择节点时间。'
    return
  }
  nodeSaving.value = true
  nodeError.value = ''
  try {
    const payload = await adminWrite(
      `/finance/ledger/${ledgerDetail.value.id}/nodes/${node.code}`,
      { occurred_at: editingNodeTime.value },
      'PATCH',
    )
    ledgerNodes.value = payload.nodes || ledgerNodes.value
    ledgerDetail.value = payload.entry || ledgerDetail.value
    editingNodeCode.value = ''
    editingNodeTime.value = ''
    // 列表时间列同步用新值（后端已回写 occurred_at）。
    await load()
  } catch (error) {
    // 优先展示后端 details.detail（节点冲突的具体提示），其次 ApiError.message。
    const detail = error?.details?.detail
    nodeError.value =
      (typeof detail === 'string' && detail.trim() ? detail.trim() : '') ||
      error.message ||
      '节点时间保存失败，请重试。'
  } finally {
    nodeSaving.value = false
  }
}

// G-01：时间显示统一走 lib/datetime（locale = 当前界面语言），解析失败原样透传。
function formatTime(value) {
  return formatDisplayTime(value)
}

function exportLedger() {
  window.open('/api/v1/admin/finance/ledger/export', '_blank')
}

function goPage(page) {
  state.page = page
  load()
}

function resetFilters() {
  state.q = ''
  state.wdState = ''
  state.ledgerKind = ''
  state.ledgerMerchant = ''
  ledgerMerchantOption.value = null
  load(true)
}

onMounted(() => {
  loadSummary()
  load()
  // 进入本页即对齐一次导航徽标（商家新申请时点进来就能看到最新数字）。
  refreshWithdrawalBadge()
})
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>资金审核</h1>
        <p>手动建立商家钱包充值，处理提现审核与出款。金额与流水同事务落库。</p>
      </div>
      <div class="page-intro__actions">
        <button type="button" class="btn" @click="exportLedger">导出资金流水</button>
        <button type="button" class="btn btn--primary" @click="rechargeOpen = true">
          新建钱包充值
        </button>
      </div>
    </div>

    <div class="stat-row">
      <div class="stat-card">
        <div class="stat-card__label">待审提现</div>
        <div class="stat-card__value">{{ summary?.pending_withdrawal_count ?? '—' }}</div>
        <div class="stat-card__hint">
          申请金额合计 {{ formatUsd(summary?.pending_withdrawal_amount ?? '0.00') }}
        </div>
      </div>
      <div class="stat-card">
        <div class="stat-card__label">累计充值成功</div>
        <div class="stat-card__value">{{ formatUsd(summary?.recharge_total ?? '0.00') }}</div>
      </div>
      <div class="stat-card">
        <div class="stat-card__label">累计提现到账</div>
        <div class="stat-card__value">
          {{ formatUsd(summary?.withdrawal_paid_total ?? '0.00') }}
        </div>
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

      <div class="toolbar">
        <template v-if="state.tab === 'withdrawals'">
          <select v-model="state.wdState" @change="load(true)">
            <option value="">全部状态</option>
            <option v-for="item in WITHDRAWAL_STATES" :key="item.key" :value="item.key">
              {{ item.label }}
            </option>
          </select>
          <input
            v-model="state.q"
            type="search"
            placeholder="商家 / 收款人 / 卡号"
            @keyup.enter="load(true)"
          />
        </template>
        <template v-else>
          <!-- M08：商家搜索框在【全部类型】左侧，与类型筛选取交集。 -->
          <AppPicker
            v-model="state.ledgerMerchant"
            input-id="ledger-merchant"
            :fetcher="fetchMerchants"
            placeholder="按商家 ID / 名称搜索"
            :option-meta="(option) => `余额 ${formatUsd(option.wallet_balance)}`"
            @change="onLedgerMerchantChange"
          />
          <select v-model="state.ledgerKind" @change="load(true)">
            <option value="">全部类型</option>
            <option v-for="item in LEDGER_KINDS" :key="item.key" :value="item.key">
              {{ item.label }}
            </option>
          </select>
          <!-- 迭代04 S08：充值单号（RC…）/ 备注 / 关联订单号搜索，复用服务端 q 参数。 -->
          <input
            v-model="state.q"
            type="search"
            placeholder="按充值单号搜索"
            title="支持充值单号（RC…）/ 备注 / 关联订单号"
            @keyup.enter="load(true)"
          />
        </template>
        <button type="button" class="btn" @click="load(true)">查询</button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
        <div v-if="state.tab === 'ledger' && ledgerMerchantOption" class="filter-chip">
          <span>已选商家：{{ ledgerMerchantOption.name }}</span>
          <span class="mono">{{ ledgerMerchantOption.id }}</span>
          <button type="button" class="btn btn--sm" @click="clearLedgerMerchant">清除</button>
        </div>
      </div>

      <p v-if="state.error" class="notice notice--error" style="margin: 16px 20px">
        {{ state.error }}
      </p>

      <div v-if="state.tab === 'withdrawals'" class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>申请号</th>
              <th>商家</th>
              <th>收款方式</th>
              <th>申请金额</th>
              <th>手续费 / 到账</th>
              <th>状态</th>
              <th>提交时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td class="mono">{{ withdrawalNo(row) }}</td>
              <td>{{ row.merchant.name }}</td>
              <td>
                <span v-if="row.method === 'BANK'">
                  {{ row.bank.name }}
                  <span class="cell-sub">{{ row.bank.account }} · {{ row.bank.holder }}</span>
                </span>
                <span v-else>
                  {{ row.chain.coin }} · {{ row.chain.network }}
                  <span class="cell-sub">{{ row.chain.address }}</span>
                </span>
              </td>
              <td class="num">{{ formatUsd(row.amount) }}</td>
              <td class="num">
                {{ formatUsd(row.fee) }}
                <span class="cell-sub">到账 {{ formatUsd(row.net_amount) }}</span>
              </td>
              <td>
                <StatusTag :value="row.state" :labels="WITHDRAWAL_TAG_LABELS" />
                <span v-if="row.reason" class="cell-sub state-reason">{{ row.reason }}</span>
              </td>
              <td>{{ formatTime(row.created_at) }}</td>
              <td>
                <!-- 两步流转：待审核 →【审核】【打回】；转账中 →【转账成功】【转账失败】；
                     已完成态只读，仅保留【详情】。 -->
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">详情</button>
                  <button
                    v-if="row.state === 'PENDING'"
                    type="button"
                    class="btn btn--sm btn--primary"
                    @click="openAction(row, 'approve')"
                  >
                    审核
                  </button>
                  <button
                    v-if="row.state === 'PENDING'"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="openAction(row, 'reject')"
                  >
                    打回
                  </button>
                  <button
                    v-if="row.state === 'APPROVED'"
                    type="button"
                    class="btn btn--sm btn--primary"
                    @click="openAction(row, 'start_transfer')"
                  >
                    开始转账
                  </button>
                  <button
                    v-if="row.state === 'TRANSFERRING'"
                    type="button"
                    class="btn btn--sm btn--primary"
                    @click="openAction(row, 'mark_paid')"
                  >
                    转账成功
                  </button>
                  <button
                    v-if="row.state === 'TRANSFERRING'"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="openAction(row, 'mark_failed')"
                  >
                    转账失败
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="8" class="data-table__empty">加载中…</td>
            </tr>
            <tr v-else-if="!state.items.length">
              <td colspan="8">
                <EmptyState
                  :variant="withdrawalEmptyVariant"
                  :title="withdrawalEmptyVariant === 'error' ? state.error : '暂无提现申请'"
                  @action="withdrawalEmptyVariant === 'error' ? load() : resetFilters()"
                />
              </td>
            </tr>
          </tbody>
        </table>
      </div>

      <div v-else class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>业务单号</th>
              <th>商家</th>
              <th>类型</th>
              <th>金额</th>
              <th>变动前</th>
              <th>变动后</th>
              <th>状态</th>
              <th>发生时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <!-- 迭代04 S08：充值流水显示充值单号（RC…），其余类型回退流水 ID。 -->
              <td>
                <span class="mono">{{ row.serial || row.id }}</span>
                <span v-if="row.serial" class="cell-sub mono">流水 ID：{{ row.id }}</span>
              </td>
              <td>{{ row.merchant.name }}</td>
              <td><StatusTag :value="row.kind" /></td>
              <td
                class="num"
                :style="{ color: Number(row.amount) < 0 ? 'var(--red)' : 'var(--green)' }"
              >
                {{ formatUsd(row.amount) }}
              </td>
              <td class="num">{{ formatUsd(row.balance_before) }}</td>
              <td class="num">{{ formatUsd(row.balance_after) }}</td>
              <!-- 2026-12-03：原【备注】列改为【状态】（上游业务对象的状态词）。 -->
              <td>
                <span class="tag" :class="ledgerStatusTone(row)" :title="ledgerStatusTitle(row)">
                  {{ row.status_label || '—' }}
                </span>
              </td>
              <td>{{ formatTime(row.occurred_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openLedgerDetail(row)">
                    详情
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="9" class="data-table__empty">加载中…</td>
            </tr>
            <tr v-else-if="!state.items.length">
              <td colspan="9">
                <EmptyState
                  :variant="ledgerEmptyVariant"
                  :title="ledgerEmptyVariant === 'error' ? state.error : '暂无资金流水'"
                  @action="ledgerEmptyVariant === 'error' ? load() : resetFilters()"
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
      :title="ACTION_TITLES[actionKind]"
      :busy="actionBusy"
      @cancel="actionTarget = null"
      @confirm="submitAction"
    >
      <p v-if="actionError" class="notice notice--error">{{ actionError }}</p>
      <p>
        {{ actionTarget.merchant.name }} · 申请金额 {{ formatUsd(actionTarget.amount) }}
        <template v-if="actionTarget.method === 'BANK'"
          >（{{ actionTarget.bank.account }}）</template
        >
      </p>
      <div class="form-grid">
        <div v-if="actionKind === 'approve'" class="field">
          <label for="fee">手续费（审核通过后展示）</label>
          <input id="fee" v-model="actionForm.fee" type="number" min="0" step="0.01" />
          <span class="field__hint"
            >通过后状态直接变为【转账中】；商家端不展示手续费，实际到账 = 申请金额 - 手续费。</span
          >
        </div>
        <div v-if="actionKind === 'mark_paid'" class="field">
          <label for="paid-reference">转账凭证 / 流水号（选填）</label>
          <input id="paid-reference" v-model="actionForm.reference" type="text" maxlength="160" />
          <span class="field__hint">确认后状态变为【转账成功】，商家端同步显示该状态。</span>
        </div>
        <div v-if="actionKind === 'reject' || actionKind === 'mark_failed'" class="field">
          <label for="wd-reason">
            {{ actionKind === 'reject' ? '打回原因' : '转账失败原因' }}（必填，1–100 字）
          </label>
          <input
            id="wd-reason"
            v-model="actionForm.reason"
            type="text"
            maxlength="100"
            required
            placeholder="例如：收款账户状态异常，请核对后重新提交"
          />
          <span class="field__hint">
            {{ actionKind === 'reject' ? '打回' : '转账失败' }}会立即把
            {{ formatUsd(actionTarget.amount) }}
            退回商家钱包余额，原因会同时记入审计日志与商家端资金明细。
          </span>
        </div>
      </div>
    </AppModal>

    <!-- 提现申请详情（列表与详情都能看到失败/打回原因） -->
    <AppDrawer v-if="detail" title="提现申请详情" wide @close="detail = null">
      <dl class="detail-grid">
        <div>
          <dt>申请号</dt>
          <dd class="mono">{{ withdrawalNo(detail) }}</dd>
        </div>
        <div>
          <dt>商家</dt>
          <dd>
            {{ detail.merchant.name }}
            <span class="cell-sub mono">{{ detail.merchant.id }}</span>
          </dd>
        </div>
        <div>
          <dt>状态</dt>
          <dd><StatusTag :value="detail.state" :labels="WITHDRAWAL_TAG_LABELS" /></dd>
        </div>
        <div>
          <dt>申请金额</dt>
          <dd>{{ formatUsd(detail.amount) }}</dd>
        </div>
        <div>
          <dt>手续费 / 到账</dt>
          <dd>{{ formatUsd(detail.fee) }} / {{ formatUsd(detail.net_amount) }}</dd>
        </div>
        <div>
          <dt>收款方式</dt>
          <dd>
            <template v-if="detail.method === 'BANK'">
              {{ detail.bank.name }} · {{ detail.bank.account }} · {{ detail.bank.holder }}
            </template>
            <template v-else>
              {{ detail.chain.coin }} · {{ detail.chain.network }} · {{ detail.chain.address }}
            </template>
          </dd>
        </div>
        <div v-if="detail.reference">
          <dt>转账凭证 / 流水号</dt>
          <dd class="mono">{{ detail.reference }}</dd>
        </div>
      </dl>

      <!-- A2-06：三个状态时间节点，缺失显示「—」；打回的单不展示第 3 个节点。 -->
      <h3 class="section-title">状态时间节点</h3>
      <ul class="node-list">
        <li
          v-for="node in withdrawalNodes"
          :key="node.code"
          class="node-item"
          :class="{
            'is-ok': node.tone === 'ok' || node.tone === 'done',
            'is-error': node.tone === 'error',
            'is-pending': node.tone === 'pending',
          }"
        >
          <div class="node-item__main">
            <span class="node-item__label">{{ node.label }}</span>
            <span class="mono" :class="{ 'node-time--missing': !node.time }">
              {{ formatTime(node.time) }}
            </span>
            <span
              v-if="node.tone === 'error' && !node.label.includes('打回')"
              class="tag tag--danger"
              >失败</span
            >
            <span v-if="node.note" class="cell-sub state-reason">{{ node.note }}</span>
          </div>
        </li>
      </ul>
      <template v-if="detail.reason">
        <h3 class="section-title">
          {{ detail.state === 'FAILED' ? '转账失败原因' : '打回原因' }}
        </h3>
        <p class="notice notice--error" style="white-space: pre-wrap">{{ detail.reason }}</p>
      </template>
    </AppDrawer>

    <!-- 资金流水详情（迭代04 M09）：状态时间节点 + 时间可编辑（写审计）。 -->
    <AppDrawer v-if="ledgerDetail" title="资金流水详情" wide @close="closeLedgerDetail">
      <dl class="detail-grid">
        <div>
          <dt>业务单号</dt>
          <dd>
            <span class="mono">{{ ledgerDetail.serial || ledgerDetail.id }}</span>
            <span v-if="ledgerDetail.serial" class="cell-sub mono">
              流水 ID：{{ ledgerDetail.id }}
            </span>
          </dd>
        </div>
        <div>
          <dt>商家</dt>
          <dd>
            {{ ledgerDetail.merchant.name }}
            <span class="cell-sub mono">{{ ledgerDetail.merchant.id }}</span>
          </dd>
        </div>
        <div>
          <dt>类型</dt>
          <dd><StatusTag :value="ledgerDetail.kind" /></dd>
        </div>
        <div>
          <dt>金额</dt>
          <dd>{{ formatUsd(ledgerDetail.amount) }}</dd>
        </div>
        <div>
          <dt>变动前 / 变动后</dt>
          <dd>
            {{ formatUsd(ledgerDetail.balance_before) }} /
            {{ formatUsd(ledgerDetail.balance_after) }}
          </dd>
        </div>
        <div v-if="ledgerChildOrderNo">
          <dt>关联订单</dt>
          <dd class="mono">{{ ledgerChildOrderNo }}</dd>
        </div>
        <div>
          <dt>状态</dt>
          <dd>
            <span
              class="tag"
              :class="ledgerStatusTone(ledgerDetail)"
              :title="ledgerStatusTitle(ledgerDetail)"
            >
              {{ ledgerDetail.status_label || '—' }}
            </span>
          </dd>
        </div>
        <div>
          <dt>发生时间</dt>
          <dd>{{ formatTime(ledgerDetail.occurred_at) }}</dd>
        </div>
      </dl>

      <h3 class="section-title">状态时间节点</h3>
      <p v-if="ledgerNodesLoading" class="inline-loading">加载中…</p>
      <p v-else-if="ledgerNodesError" class="notice notice--error">{{ ledgerNodesError }}</p>
      <template v-else>
        <p v-if="nodeError" class="notice notice--error">{{ nodeError }}</p>
        <ul class="node-list">
          <li v-for="node in ledgerNodes" :key="node.code" class="node-item">
            <div class="node-item__main">
              <span class="node-item__label">{{ node.label }}</span>
              <span class="mono">{{ formatTime(node.occurred_at) }}</span>
              <span class="cell-sub">操作人：{{ node.operator?.name || '—' }}</span>
              <span v-if="node.edited" class="tag">时间已修改</span>
            </div>
            <div v-if="editingNodeCode === node.code" class="node-item__edit">
              <input v-model="editingNodeTime" type="datetime-local" step="60" />
              <button
                type="button"
                class="btn btn--sm btn--primary"
                :disabled="nodeSaving"
                @click="saveNodeTime(node)"
              >
                {{ nodeSaving ? '保存中…' : '保存' }}
              </button>
              <button
                type="button"
                class="btn btn--sm"
                :disabled="nodeSaving"
                @click="cancelEditNode"
              >
                取消
              </button>
            </div>
            <button v-else type="button" class="btn btn--sm" @click="startEditNode(node)">
              ✎ 修改时间
            </button>
          </li>
        </ul>
        <p class="field__hint">
          修改时间会写入审计日志（字段、原值、新值、操作人、IP、时间）；节点顺序不可倒挂，后一节点不能早于上一阶段节点的时间。
        </p>
      </template>
    </AppDrawer>

    <AppModal
      v-if="rechargeOpen"
      title="新建钱包充值"
      confirm-text="确认充值"
      :busy="rechargeBusy"
      @cancel="rechargeOpen = false"
    >
      <p v-if="rechargeError" class="notice notice--error">{{ rechargeError }}</p>
      <div class="form-grid">
        <div class="field">
          <label for="recharge-merchant">商家（输入名称或编号搜索）</label>
          <AppPicker
            v-model="rechargeForm.merchantId"
            input-id="recharge-merchant"
            :fetcher="fetchMerchants"
            placeholder="输入店铺名称或编号"
            :option-meta="(option) => `余额 ${formatUsd(option.wallet_balance)}`"
            @change="onRechargeMerchantChange"
          />
        </div>
        <div class="field">
          <label for="recharge-amount">充值金额（$）</label>
          <input
            id="recharge-amount"
            v-model="rechargeForm.amount"
            type="number"
            min="0.01"
            step="0.01"
          />
          <span v-if="rechargeForm.amount !== '' && !rechargeAmountValid" class="field__hint">
            充值金额必须大于 0，且最多两位小数。
          </span>
        </div>
        <div class="field">
          <label for="recharge-note">备注（选填）</label>
          <input id="recharge-note" v-model="rechargeForm.note" type="text" maxlength="255" />
        </div>
      </div>
      <template #footer>
        <button type="button" class="btn" :disabled="rechargeBusy" @click="rechargeOpen = false">
          取消
        </button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="!rechargeAmountValid || rechargeBusy"
          @click="openRechargeConfirm"
        >
          确认充值
        </button>
      </template>
    </AppModal>

    <!-- M07 二次确认：确认框信息与实际提交一致，取消不发请求。 -->
    <AppModal
      v-if="rechargeConfirmOpen"
      title="确认充值"
      confirm-text="确认充值"
      :busy="rechargeBusy"
      @cancel="cancelRechargeConfirm"
      @confirm="submitRecharge"
    >
      <p v-if="rechargeError" class="notice notice--error">{{ rechargeError }}</p>
      <dl class="detail-grid">
        <div>
          <dt>商家名称</dt>
          <dd>
            {{ rechargeMerchant?.name || '—' }}
            <span class="cell-sub mono">{{ rechargeMerchant?.id }}</span>
          </dd>
        </div>
        <div>
          <dt>充值金额</dt>
          <dd>{{ formatUsd(rechargeAmount) }}</dd>
        </div>
        <div>
          <dt>当前余额</dt>
          <dd>{{ formatUsd(rechargeMerchant?.wallet_balance) }}</dd>
        </div>
        <div>
          <dt>充值后余额预估</dt>
          <dd>{{ formatUsd(rechargeAfterBalance) }}</dd>
        </div>
      </dl>
      <p class="field__hint">确认后立即入账并生成一条充值流水，不可撤销。</p>
    </AppModal>
  </section>
</template>

<style scoped>
/* M08 已选商家筛选条（名称 + 全 ID + 清除）。 */
.filter-chip {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 5px 10px;
  border: 1px solid var(--panel-subtle-border);
  border-radius: 3px;
  background: #ffffff;
  font-size: 12px;
  color: #263b59;
}

.filter-chip .mono {
  color: #7b8aa0;
}

/* 提现失败/打回原因：整段展示、折行不截断（商家端同源文案）。 */
.state-reason {
  display: block;
  margin-top: 4px;
  white-space: normal;
  overflow-wrap: anywhere;
}

/* M09 状态时间节点列表。 */
.node-list {
  margin: 12px 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--panel-subtle-border);
  border-radius: 3px;
}

.node-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 11px 14px;
  border-top: 1px solid #e7edf5;
  font-size: 12px;
}

.node-item:first-child {
  border-top: 0;
}

.node-item__main {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}

.node-item__label {
  min-width: 64px;
  font-weight: 600;
  color: #203555;
}

.node-item__edit {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.node-item__edit input {
  min-height: 33px;
  padding: 6px 10px;
  border: 1px solid #d7e0ec;
  border-radius: 3px;
}

/* A2-06：缺失的节点时间仍要占位（不隐藏、不显示 1970），弱化显示。 */
.node-time--missing {
  color: #a9b6c8;
}

/* 节点配色与列表状态列同一套：到账/通过=绿、失败/打回=红、未到=灰。
   左侧色条让三个节点一眼看出走到哪一步。 */
.node-item.is-ok {
  border-left: 3px solid #168066;
  background: #f7fcf9;
}

.node-item.is-error {
  border-left: 3px solid #c63f51;
  background: #fff7f8;
}

.node-item.is-pending {
  border-left: 3px solid #d7e0ec;
}

.node-item.is-ok .node-item__label {
  color: #168066;
}

.node-item.is-error .node-item__label {
  color: #c63f51;
}

.node-item.is-pending .node-item__label {
  color: #7b899f;
}
</style>
