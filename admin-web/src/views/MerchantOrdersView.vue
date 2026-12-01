<script setup>
// 管理端订单管理（需求 05 A2-11 ~ A2-16 / X2-01 / X2-03 / X2-04）。
//
// 本页核心是「节点时间就地编辑 + 暂存 + 统一提交」：
//   - 改时间只改内存并打「未保存」标记，不调接口（A2-15 第 2 条）；
//   - 底部【保存】把所有暂存一次性原子提交，失败保留暂存态并定位出错节点；
//   - 有未保存修改时，关闭 / 刷新 / 遮罩 / Esc / 切单 / 切路由 / 关标签页
//     都要先问「当前有修改未保存，是否要保存？」；没有修改时绝不打扰（A2-15 第 6 条）。
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppToast from '@/components/AppToast.vue'
import EmptyState from '@/components/EmptyState.vue'
import SearchInput from '@/components/SearchInput.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { useToast } from '@/composables/useToast'
import { isRegionCode, stripRegionCode } from '@/lib/address'
import { apiRequest } from '@/lib/api'
import { formatUsd } from '@/lib/money'
import { formatDisplayTime } from '@/lib/timeDisplay'
import {
  buildLegacyTimePatch,
  buildTimePatch,
  hasStagedChanges,
  ONLY_COMPLETED_HINT,
  ONLY_SHIPPED_HINT,
  PROGRESS_CONFLICT_TEXT,
  PROGRESS_END_HINT,
  stagedNodeCodes,
  toInputValue,
  UNSAVED_CONFIRM_TEXT,
  validateNodeChain,
  validateNodeEdit,
} from '@/lib/nodeTimes'

const router = useRouter()
const { notify } = useToast()

const TABS = [
  { key: '', label: '全部订单' },
  // 2026-11-28 统一三态口径：待发货 / 已发货 / 已完成（与买家端、商家端一致，
  // 详见 backend/orders/order_views.py::_order_state）。
  { key: 'PENDING', label: '待发货' },
  { key: 'SHIPPED', label: '已发货' },
  { key: 'COMPLETED', label: '已完成' },
]

// 对外三态（待发货 / 已发货 / 已完成）由后端 payload 的 `state` 直接给出
// （backend/merchant_ops/views_orders.py::_three_state），前端不再按 progress 本地推导。
const STATE_LABELS = {
  TO_SHIP: ['待发货', 'warn'],
  SHIPPED: ['已发货', 'info'],
  COMPLETED: ['已完成', 'ok'],
}

function threeState(row) {
  if (!row) return ''
  // 三态**只吃后端字段**（backend/merchant_ops/views_orders.py::_three_state，
  // 已改为 status=SHIPPED 即「已发货」）。旧版本这里用 progress>=1 本地推导，
  // 会把「商家已点发货但仍在待出库」的子单误判成待发货，已删除。
  if (row.state) return row.state
  if (row.status === 'COMPLETED') return 'COMPLETED'
  if (row.status === 'SHIPPED') return 'SHIPPED'
  return 'TO_SHIP'
}

// 收货地址整串（详情）：优先后端 shipping_address 结构化字段，其次历史
// recipient_address 字符串；都没有显示「未填写」——不再用 recipient_region 冒充。
// G-03：系统拼接在国家/地区后面的两位码（`, GB` / `UK`）一律不展示，
// 用户自己写的国家名（`London, United Kingdom`）原样保留。
function shippingAddressText(row) {
  const address = row?.shipping_address
  if (address && typeof address === 'object') {
    const country = address.country_code || address.country
    const parts = [
      address.full_name || address.name || address.recipient_name,
      address.phone || address.phone_e164,
      [address.line1, address.line2].filter(Boolean).join(' '),
      [address.city, address.county || address.district, address.postcode]
        .filter(Boolean)
        .join(' '),
      // 两位码是系统拼接值，直接不参与拼接；国名保留。
      isRegionCode(country) ? '' : country,
    ].filter((part) => typeof part === 'string' && part.trim())
    if (parts.length) return stripRegionCode(parts.join('，'))
  } else if (typeof address === 'string' && address.trim()) {
    return stripRegionCode(address)
  }
  const legacy = row?.recipient_address
  if (typeof legacy === 'string' && legacy.trim()) return stripRegionCode(legacy)
  return ''
}

// 订单商品 ID：后端优先给 spu_public_id（OrderItem.spu_public_id），
// 兼容 product_id / sku_public_id 两种历史命名。
function itemProductId(item) {
  return item?.spu_public_id || item?.product_id || item?.sku_public_id || ''
}

// 复制商品 ID：navigator.clipboard 不可用（http / 旧内核）时退到隐藏 textarea
// + execCommand('copy')，两者都失败返回 false 由调用方提示「请手动复制」。
async function copyText(text) {
  if (!text) return false
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return true
    }
  } catch {
    // 落到下面的降级方案
  }
  try {
    const area = document.createElement('textarea')
    area.value = text
    area.setAttribute('readonly', '')
    area.style.position = 'fixed'
    area.style.opacity = '0'
    document.body.appendChild(area)
    area.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(area)
    return ok
  } catch {
    return false
  }
}

async function copyProductId(item) {
  const id = itemProductId(item)
  if (!id) {
    notify('该商品没有商品 ID，无法复制', 'warn')
    return
  }
  const ok = await copyText(id)
  notify(ok ? '已复制商品 ID' : '复制失败，请手动复制商品 ID', ok ? 'ok' : 'warn')
}

// 8 个节点：0 待出库 → 6 已签收 → 7 用户确认收货。
// A2-14 的「单步推进」只覆盖 0–6；第 7 个节点由既有确认收货/一键完成链路处理。
const NODE_LABELS = [
  '待出库',
  '已出库',
  '已揽收',
  '运输中',
  '到达目的地网点',
  '派送中',
  '已签收',
  '用户确认收货',
]
const LAST_ADVANCE_INDEX = 6

const state = reactive({
  status: '',
  q: '',
  start: '',
  end: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
})

const detail = ref(null)
const detailLoading = ref(false)
const actionError = ref('')
const busy = ref(false)

// —— 节点时间暂存区（A2-12 / A2-16） ——
const timeState = reactive({ created: '', baselineCreated: '', nodes: [] })
const editingKey = ref('')
const editingValue = ref('')
const timeError = ref('')
const errorNodeCode = ref('')
const nodeRefs = new Map()

const confirmComplete = ref(false)

// —— 未保存拦截（A2-15） ——
const guard = reactive({ open: false, busy: false })
const guardCancelRef = ref(null)
let pendingTask = null
let pendingRoute = ''
let allowRouteLeave = false

// 后端 `node_time_fields.created_at` / `progress_update` 直接驱动禁用态与推进面板。
const createdEditable = ref(false)
const createdHint = ref('(仅已完成可改)')
const createdDisabledReason = ref(ONLY_COMPLETED_HINT)
const progressState = ref(null)
// 后端 `node_time_fields.rule.message_template`：节点倒挂提示的模板由后端下发，
// 本地模板只做兜底（后端改文案后前端无需再跟改）。
const ruleMessageTemplate = ref('')

const dirty = computed(() =>
  hasStagedChanges({
    created: timeState.created,
    baselineCreated: timeState.baselineCreated,
    nodes: timeState.nodes,
  }),
)
const stagedCodes = computed(() => stagedNodeCodes(timeState.nodes))
const stagedCreated = computed(() => timeState.created !== timeState.baselineCreated)
const canEditCreated = computed(() => {
  if (!detail.value) return false
  return createdEditable.value
})

// —— A2-14 单步推进（数据来自后端 progress_update，前端只兜底推导） ——
const advanceNext = computed(() => {
  if (!detail.value) return null
  if (progressState.value) {
    const next = progressState.value.next
    return next ? { index: Number(next.index), name: next.label, code: `node_${next.index}` } : null
  }
  const progress = Number(detail.value.progress)
  if (!Number.isFinite(progress) || progress < 0) return null
  const nextIndex = progress + 1
  if (nextIndex > LAST_ADVANCE_INDEX) return null
  const node = (detail.value.nodes || [])[nextIndex]
  return { index: nextIndex, name: node?.name || NODE_LABELS[nextIndex], code: node?.code || '' }
})
// 只有「已发货」（内部 status=SHIPPED）可推进；待发货 / 已完成 / 已取消都不可操作。
const advanceAllowed = computed(() => {
  if (progressState.value) return Boolean(progressState.value.allowed && advanceNext.value)
  return detail.value?.status === 'SHIPPED' && Boolean(advanceNext.value)
})
const advanceHint = computed(() => {
  if (!detail.value) return ''
  if (progressState.value) {
    const state = progressState.value
    if (state.blocked_reason) return state.blocked_reason
    if (!state.next) return state.finished_hint || PROGRESS_END_HINT
    return ''
  }
  if (detail.value.status !== 'SHIPPED') return ONLY_SHIPPED_HINT
  if (!advanceNext.value) return PROGRESS_END_HINT
  return ''
})
const currentNodeName = computed(() => {
  if (!detail.value) return '—'
  if (progressState.value) {
    const current = progressState.value.current
    return current ? current.label : '尚未发货'
  }
  const progress = Number(detail.value.progress)
  if (!Number.isFinite(progress) || progress < 0) return '尚未发货'
  return (detail.value.nodes || [])[progress]?.name || NODE_LABELS[progress] || '—'
})

const emptyVariant = computed(() => {
  if (state.error) return 'error'
  if (state.status || state.q.trim() || state.start || state.end) return 'filtered'
  return 'empty'
})

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    if (state.status) params.set('status', state.status)
    // A-01：关键字原样上送（去空格归一化由后端统一处理），空串即无关键词。
    if (state.q) params.set('q', state.q)
    if (state.start) params.set('start', state.start)
    if (state.end) params.set('end', state.end)
    const payload = await apiRequest(`/merchant-orders?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

// A-02：点【查询】/回车一律以输入框当前值发请求；连点只发一次（按钮同时置灰）。
const searching = ref(false)

async function submitSearch() {
  if (searching.value) return
  searching.value = true
  try {
    await load(true)
  } finally {
    searching.value = false
  }
}

// 详情 → 可编辑节点列表。
// 正式契约（be-ops 已实现）：`node_time_fields`（含 rule/每节点 editable+disabled_reason）
// + 平铺的 `nodes[]`；更早的 payload 只有 `node_times` 下标数组。三者按优先级吃下。
function buildEditorNodes(order) {
  const labels =
    Array.isArray(order.node_labels) && order.node_labels.length ? order.node_labels : NODE_LABELS
  const fields =
    order.node_time_fields && Array.isArray(order.node_time_fields.nodes)
      ? order.node_time_fields
      : null
  const source = fields?.nodes?.length ? fields.nodes : order.nodes
  if (Array.isArray(source) && source.length) {
    return source.map((node, index) => {
      const value = toInputValue(node.occurred_at ?? node.value)
      return {
        code: node.code || `node_${index}`,
        name: node.name || node.label || labels[index] || `节点 ${index + 1}`,
        value,
        baseline: value,
        editable: node.editable === undefined ? Boolean(value) : Boolean(node.editable),
        disabledReason: node.disabled_reason || '节点尚未发生，不能设置时间',
      }
    })
  }
  const times = Array.isArray(order.node_times) ? order.node_times : []
  return labels.map((label, index) => {
    const value = toInputValue(times[index])
    return {
      code: `node_${index}`,
      name: label,
      value,
      baseline: value,
      editable: Boolean(value),
      disabledReason: '节点尚未发生，不能设置时间',
    }
  })
}

function applyDetail(order) {
  detail.value = order
  const fields = order?.node_time_fields
  timeState.nodes = buildEditorNodes(order)
  timeState.created = toInputValue(fields?.created_at?.value ?? order.created_at)
  timeState.baselineCreated = timeState.created
  // 禁用态/提示直接吃后端 `node_time_fields`，不再自行推导。
  createdEditable.value =
    fields?.created_at?.editable === undefined
      ? order.status === 'COMPLETED'
      : Boolean(fields.created_at.editable)
  createdHint.value = fields?.created_at?.hint || '(仅已完成可改)'
  createdDisabledReason.value =
    fields?.created_at?.disabled_reason || ONLY_COMPLETED_HINT
  progressState.value = order?.progress_update || null
  ruleMessageTemplate.value = fields?.rule?.message_template || ''
  editingKey.value = ''
  editingValue.value = ''
  // 切换订单 / 保存成功后重填详情：上一单的提示必须一起清掉（A-04 第 2/4 条）。
  clearTimeError()
}

async function loadDetail(row) {
  detailLoading.value = true
  actionError.value = ''
  clearTimeError()
  try {
    const payload = await apiRequest(`/merchant-orders/${row.id}`)
    applyDetail(payload.order)
  } catch (error) {
    actionError.value = error.message
    if (!detail.value) state.error = error.message
  } finally {
    detailLoading.value = false
  }
}

function openDetail(row) {
  if (detail.value && String(detail.value.id) === String(row.id)) return
  requestGuard(() => loadDetail(row))
}

function closeDetail() {
  detail.value = null
  detailLoading.value = false
  actionError.value = ''
  clearTimeError()
  editingKey.value = ''
  editingValue.value = ''
  timeState.nodes = []
  timeState.created = ''
  timeState.baselineCreated = ''
  progressState.value = null
  createdEditable.value = false
  createdHint.value = '(仅已完成可改)'
  createdDisabledReason.value = ONLY_COMPLETED_HINT
  nodeRefs.clear()
}

// ---------------------------------------------------------------------------
// 就地编辑：只改内存（A2-12 / A2-16）
// ---------------------------------------------------------------------------

function onEditInput(event) {
  editingValue.value = event.target.value
}

function startEditNode(node) {
  if (!node.editable) return
  editingKey.value = node.code
  editingValue.value = node.value
  clearTimeError()
}

function startEditCreated() {
  if (!canEditCreated.value) return
  editingKey.value = 'created_at'
  editingValue.value = timeState.created
  clearTimeError()
}

function cancelEdit() {
  editingKey.value = ''
  editingValue.value = ''
  // A-04 第 2 条：点【取消】/收起选择器即清空提示。
  clearTimeError()
}

// ---- A-04：时间错误提示的生命周期 -------------------------------------------
// 规则（需求 07 A-04）：
//   1. 文案由 validateNodeEdit 给出具体对比对象（如「…（待发货 2026-12-01 17:06）」）；
//   2. 可消失：重新提交 / 点【取消】/ 3 秒后自动淡出，另带手动关闭 ×；
//   3. 不再「值未改动就保留提示」——该分支同样清空；
//   4. 同一时刻只允许一条：连续触发是替换，不是叠加；
//   5. 只走页内红条（可持久可见），不再同时弹同一句话的 toast。
const TIME_ERROR_FADE_MS = 3000
let timeErrorTimer = null

function clearTimeError() {
  if (timeErrorTimer) {
    clearTimeout(timeErrorTimer)
    timeErrorTimer = null
  }
  timeError.value = ''
  errorNodeCode.value = ''
}

function showTimeError(message, code) {
  clearTimeError()
  timeError.value = message
  errorNodeCode.value = code || ''
  timeErrorTimer = setTimeout(() => {
    timeErrorTimer = null
    timeError.value = ''
    errorNodeCode.value = ''
  }, TIME_ERROR_FADE_MS)
}

function reject(value, code) {
  showTimeError(value, code)
}

function commitEdit() {
  const key = editingKey.value
  if (!key) return
  const value = toInputValue(editingValue.value)
  // 每次重新提交（无论成功失败）都是新的一轮：先清掉上一条提示（A-04 第 2/4 条）。
  clearTimeError()
  if (!value) {
    // 清空输入等于放弃本次改动（节点时间不允许被抹掉）。
    cancelEdit()
    return
  }
  if (key === 'created_at') {
    if (value === timeState.created) {
      // 没改动（例如刚被拦回原值）：收起选择器并清空提示，不再保留旧红条（A-04 第 3 条）。
      editingKey.value = ''
      editingValue.value = ''
      return
    }
    const check = validateNodeEdit({
      code: 'created_at',
      created: value,
      nodes: timeState.nodes,
      ruleTemplate: ruleMessageTemplate.value,
    })
    if (!check.ok) {
      reject(check.message, check.code)
      editingValue.value = timeState.created
      return
    }
    timeState.created = value
    editingKey.value = ''
    editingValue.value = ''
    return
  }
  const node = timeState.nodes.find((item) => item.code === key)
  if (!node) return
  if (value === node.value) {
    editingKey.value = ''
    editingValue.value = ''
    return
  }
  const check = validateNodeEdit({
    code: key,
    created: timeState.created,
    nodes: timeState.nodes.map((item) => (item.code === key ? { ...item, value } : item)),
    ruleTemplate: ruleMessageTemplate.value,
  })
  if (!check.ok) {
    // 暂存时就拦：非法值不写入，原值保留（A2-12 验收第 1 条）。
    reject(check.message, check.code)
    editingValue.value = node.value
    return
  }
  node.value = value
  editingKey.value = ''
  editingValue.value = ''
}

function isStaged(node) {
  return stagedCodes.value.has(node.code)
}

function setNodeRef(code, element) {
  if (element) nodeRefs.set(code, element)
  else nodeRefs.delete(code)
}

function focusNode(code) {
  if (!code) return
  nextTick(() => {
    const element = nodeRefs.get(code)
    if (element?.scrollIntoView) element.scrollIntoView({ block: 'center', behavior: 'smooth' })
  })
}

// ---------------------------------------------------------------------------
// 统一提交（A2-15 第 3 条）
// ---------------------------------------------------------------------------

function matchNodeCodeFromMessage(message) {
  const text = String(message || '')
  const hit = timeState.nodes.find((node) => node.name && text.includes(node.name))
  return hit?.code || ''
}

// 后端错误文案：优先 `details.detail`（`_node_error` 把节点冲突的完整提示放在这里），
// 其次 ApiError.message，最后给通用兜底。
function serverErrorMessage(error) {
  const detail = error?.details?.detail
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  return error?.message || PROGRESS_CONFLICT_TEXT
}

async function submitStagedChanges() {
  if (!detail.value) return true
  const patch = buildTimePatch({
    created: timeState.created,
    baselineCreated: timeState.baselineCreated,
    nodes: timeState.nodes,
  })
  if (!patch) {
    notify('没有需要保存的修改')
    return true
  }
  // 提交前把整条链再校验一次（防止多处修改叠加后倒挂）。
  const check = validateNodeChain({
    created: timeState.created,
    nodes: timeState.nodes,
    ruleTemplate: ruleMessageTemplate.value,
  })
  if (!check.ok) {
    reject(check.message, check.code)
    focusNode(check.code)
    return false
  }
  busy.value = true
  clearTimeError()
  const path = `/merchant-orders/${detail.value.id}`
  const legacy = buildLegacyTimePatch({
    created: timeState.created,
    baselineCreated: timeState.baselineCreated,
    nodes: timeState.nodes,
  })
  try {
    let response
    try {
      response = await adminWrite(path, patch, 'PATCH')
    } catch (error) {
      // 只有「后端不认 nodes 写法」才退回旧的 8 位下标数组；其余 400 是真正的业务错误。
      if (!legacy || error?.code !== 'NODE_TIMES_INVALID') throw error
      response = await adminWrite(path, legacy, 'PATCH')
    }
    // 老后端会把未知的 nodes 键静默忽略（updated 为空）——此时补一次旧写法提交。
    if (
      legacy &&
      Array.isArray(response?.updated) &&
      response.updated.length === 0 &&
      Array.isArray(patch.nodes) &&
      patch.nodes.length > 0
    ) {
      await adminWrite(path, legacy, 'PATCH')
    }
    const payload = await apiRequest(path)
    applyDetail(payload.order)
    notify('节点时间已保存')
    await load()
    return true
  } catch (error) {
    // 失败保留暂存态（不能丢用户改的内容），并定位到出错节点。
    // 文案优先吃后端 `error.details.detail`（后端模板已改白话），本地只兜底。
    const code = error?.details?.node_code || matchNodeCodeFromMessage(error.message)
    reject(serverErrorMessage(error), code)
    focusNode(code)
    return false
  } finally {
    busy.value = false
  }
}

// ---------------------------------------------------------------------------
// A2-14 更新订单进度：只做单步正向推进
// ---------------------------------------------------------------------------

function isProgressConflict(error) {
  if (!error) return false
  if (error.status === 409) return true
  if (
    ['PROGRESS_CHANGED', 'ORDER_PROGRESS_CHANGED', 'PROGRESS_CONFLICT'].includes(error.code)
  ) {
    return true
  }
  return String(error.message || '').includes('进度已变更')
}

async function doAdvance() {
  if (!detail.value || !advanceAllowed.value) return
  busy.value = true
  actionError.value = ''
  const target = advanceNext.value
  const currentProgress = Number(detail.value.progress)
  try {
    // A2-14 正式契约：action=advance（advance_progress 是别名）；
    // current_progress 当作乐观锁，进度被人抢先后端回 409 ORDER_PROGRESS_CHANGED。
    const payload = await adminWrite(`/merchant-orders/${detail.value.id}/actions`, {
      action: 'advance',
      node_index: target.index,
      node_code: target.code,
      current_progress: Number.isFinite(currentProgress) ? currentProgress : undefined,
    })
    if (payload?.order) applyDetail(payload.order)
    else await loadDetail({ id: detail.value.id })
    notify('订单进度已更新')
    await load()
  } catch (error) {
    actionError.value = isProgressConflict(error) ? PROGRESS_CONFLICT_TEXT : error.message
    notify(actionError.value, 'warn')
    // 进度已被别人改动：拉一次最新详情，让节点时间与可推进项立刻对齐。
    if (isProgressConflict(error)) await loadDetail({ id: detail.value.id })
  } finally {
    busy.value = false
  }
}

async function completeAll() {
  if (!detail.value) return
  busy.value = true
  actionError.value = ''
  try {
    const payload = await adminWrite(`/merchant-orders/${detail.value.id}/actions`, {
      action: 'complete_all',
    })
    if (payload?.order) applyDetail(payload.order)
    else await loadDetail({ id: detail.value.id })
    confirmComplete.value = false
    notify('已推进到用户确认收货')
    await load()
  } catch (error) {
    actionError.value = error.message
    notify(error.message, 'warn')
  } finally {
    busy.value = false
  }
}

// ---------------------------------------------------------------------------
// 未保存拦截（A2-15 第 4–7 条）
// ---------------------------------------------------------------------------

function openGuard() {
  guard.open = true
  nextTick(() => guardCancelRef.value?.focus())
}

function requestGuard(task) {
  if (!dirty.value) return task()
  pendingTask = task
  openGuard()
  return null
}

async function resolveGuard(choice) {
  if (guard.busy) return
  if (choice === 'cancel') {
    // 默认焦点就在【取消】：误触不丢数据。
    guard.open = false
    pendingTask = null
    pendingRoute = ''
    return
  }
  const task = pendingTask
  const route = pendingRoute
  if (choice === 'save') {
    guard.busy = true
    const ok = await submitStagedChanges()
    guard.busy = false
    if (!ok) {
      // 保存失败：留在当前页，暂存态仍保留。
      guard.open = false
      pendingTask = null
      pendingRoute = ''
      return
    }
  }
  guard.open = false
  pendingTask = null
  pendingRoute = ''
  if (task) await task()
  if (route) {
    allowRouteLeave = true
    router.push(route)
  }
}

function refreshDetail() {
  if (!detail.value) return
  const id = detail.value.id
  requestGuard(() => loadDetail({ id }))
}

function handleBeforeUnload(event) {
  if (!dirty.value) return
  // 浏览器文案不可自定义，属预期行为（A2-15 第 4 条）。
  event.preventDefault()
  event.returnValue = ''
}

function handleKeydown(event) {
  if (event.key !== 'Escape') return
  if (guard.open) {
    event.stopPropagation()
    resolveGuard('cancel')
    return
  }
  if (confirmComplete.value) {
    confirmComplete.value = false
    return
  }
  if (editingKey.value) {
    cancelEdit()
    return
  }
  if (!detail.value) return
  requestGuard(closeDetail)
}

onBeforeRouteLeave((to) => {
  if (allowRouteLeave || !dirty.value) {
    allowRouteLeave = false
    return true
  }
  pendingTask = null
  pendingRoute = to.fullPath
  openGuard()
  return false
})

onMounted(() => {
  load()
  window.addEventListener('beforeunload', handleBeforeUnload)
  document.addEventListener('keydown', handleKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', handleBeforeUnload)
  document.removeEventListener('keydown', handleKeydown)
  if (timeErrorTimer) clearTimeout(timeErrorTimer)
})

function exportCsv() {
  const params = new URLSearchParams()
  if (state.status) params.set('status', state.status)
  if (state.q) params.set('q', state.q)
  if (state.start) params.set('start', state.start)
  if (state.end) params.set('end', state.end)
  window.open(`/api/v1/admin/merchant-orders/export?${params}`, '_blank')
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
  state.q = ''
  state.start = ''
  state.end = ''
  state.status = ''
  load(true)
}

// 支付方式展示（2026-11-28）：卡品牌直记值 → 友好文案。
const PAYMENT_METHOD_LABELS = {
  BALANCE: '余额支付',
  CARD: '银行卡',
  VISA: 'Visa',
  MASTERCARD: 'Mastercard',
  AMEX: 'American Express',
  UNIONPAY: '银联',
  GOOGLE_PAY: 'Google Pay',
  APPLE_PAY: 'Apple Pay',
  WECHAT_PAY: '微信支付',
  KLARNA: 'Klarna',
  PAYPAL: 'PayPal',
  REVOLUT_PAY: 'Revolut Pay',
  NEW_PAY: 'NewPay',
  MAESTRO: 'Maestro',
  JCB: 'JCB',
  DISCOVER: 'Discover',
  DINERS: 'Diners Club',
}

function formatPaymentMethod(value) {
  if (!value) return '—'
  return PAYMENT_METHOD_LABELS[value] || value
}
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>订单管理</h1>
        <p>按商家子单维护物流节点；推进到「用户确认收货」时一次性回款，重复提交不会重复入账。</p>
      </div>
      <div class="page-intro__actions">
        <button type="button" class="btn" @click="exportCsv">导出订单</button>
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
        <!-- A-02：输入框草稿与已提交值分离，【查询】/回车一律读输入框当前值。 -->
        <SearchInput
          v-model="state.q"
          placeholder="子单号 / 订单号 / 商家 / 商品"
          :loading="searching || state.loading"
          @search="submitSearch"
        />
        <input v-model="state.start" type="date" aria-label="下单开始日期" />
        <span class="cell-sub">至</span>
        <input v-model="state.end" type="date" aria-label="下单结束日期" />
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <!-- X2-01：只展示子单号，父订单号不对外展示。 -->
              <th>子单号</th>
              <th>商家</th>
              <th>成交金额</th>
              <th>发货成本</th>
              <th>盈利</th>
              <th>状态</th>
              <th>当前节点</th>
              <th>下单时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <span class="cell-strong mono">{{ row.id }}</span>
              </td>
              <td>{{ row.merchant.name }}</td>
              <td class="num">{{ formatUsd(row.items_total) }}</td>
              <td class="num">{{ formatUsd(row.cost_total) }}</td>
              <td
                class="num"
                :style="{ color: Number(row.profit) < 0 ? 'var(--colour-error)' : 'var(--green)' }"
              >
                {{ formatUsd(row.profit) }}
              </td>
              <!-- 状态列只展示对外三态（待发货/已发货/已完成）与节点中文名，
                   不露出内部子单状态的英文码。 -->
              <td>
                <StatusTag :value="threeState(row)" :labels="STATE_LABELS" />
              </td>
              <td>
                {{ row.progress >= 0 ? NODE_LABELS[row.progress] : '未发货' }}
                <span v-if="row.settled" class="cell-sub">已回款</span>
              </td>
              <td>{{ formatDisplayTime(row.created_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">详情</button>
                </div>
              </td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="9" class="data-table__empty">加载中…</td>
            </tr>
            <tr v-else-if="!state.items.length">
              <td colspan="9">
                <EmptyState
                  :variant="emptyVariant"
                  :title="emptyVariant === 'error' ? state.error : ''"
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

    <AppDrawer
      v-if="detail || detailLoading"
      :title="detail ? `订单 ${detail.id}` : '订单详情'"
      wide
      @close="requestGuard(closeDetail)"
    >
      <p v-if="detailLoading" class="inline-loading">加载中…</p>
      <template v-if="detail">
        <p v-if="actionError" class="notice notice--error">{{ actionError }}</p>
        <!-- A-04：同一时刻只有一条时间错误提示；可手动关闭，3 秒后自动淡出。 -->
        <Transition name="time-error-fade">
          <div v-if="timeError" class="notice notice--error time-error" role="alert">
            <span class="time-error__text">{{ timeError }}</span>
            <button
              type="button"
              class="time-error__close"
              aria-label="关闭时间提示"
              @click="clearTimeError"
            >
              ×
            </button>
          </div>
        </Transition>

        <div class="stat-row">
          <div class="stat-card">
            <div class="stat-card__label">订单金额</div>
            <div class="stat-card__value">{{ formatUsd(detail.items_total) }}</div>
          </div>
          <div class="stat-card">
            <div class="stat-card__label">发货成本合计</div>
            <div class="stat-card__value" style="color: var(--red)">
              {{ formatUsd(detail.cost_total) }}
            </div>
          </div>
          <div class="stat-card">
            <div class="stat-card__label">{{ detail.settled ? '盈利' : '回款后预估盈利' }}</div>
            <div class="stat-card__value">{{ formatUsd(detail.profit) }}</div>
          </div>
        </div>

        <dl class="detail-grid">
          <div>
            <dt>商家</dt>
            <dd>{{ detail.merchant.name }}</dd>
          </div>
          <div>
            <dt>买家</dt>
            <dd>{{ detail.buyer?.name || '—' }}</dd>
          </div>
          <div>
            <dt>支付方式</dt>
            <dd>{{ formatPaymentMethod(detail.payment_method) }}</dd>
          </div>
          <div>
            <dt>收货地址</dt>
            <dd>{{ shippingAddressText(detail) || '未填写' }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd>
              <StatusTag :value="threeState(detail)" :labels="STATE_LABELS" />
              <span class="cell-sub">
                {{ detail.progress >= 0 ? NODE_LABELS[detail.progress] : '未发货' }}
              </span>
            </dd>
          </div>
          <div>
            <!-- A2-16：下单时间就地可改，但仅【已完成】可编辑（禁用但可见）。 -->
            <dt>下单时间 <span class="flag-inline">{{ createdHint }}</span></dt>
            <dd>
              <div class="time-line">
                <template v-if="editingKey === 'created_at'">
                  <input
                    class="time-input"
                    type="datetime-local"
                    step="60"
                    :value="editingValue"
                    @input="onEditInput"
                    @change="commitEdit"
                  />
                  <button type="button" class="btn btn--sm btn--primary" @click="commitEdit">
                    确定
                  </button>
                  <button type="button" class="btn btn--sm" @click="cancelEdit">取消</button>
                </template>
                <span v-else class="mono" :class="{ 'time-staged': stagedCreated }">
                  {{ formatDisplayTime(timeState.created) }}
                </span>
                <span v-if="stagedCreated" class="time-badge">未保存</span>
                <button
                  v-if="editingKey !== 'created_at'"
                  type="button"
                  class="link-btn"
                  :disabled="!canEditCreated"
                  :title="canEditCreated ? '修改下单时间' : createdDisabledReason"
                  @click="startEditCreated"
                >
                  ✎ 修改时间
                </button>
              </div>
            </dd>
          </div>
          <div>
            <dt>发货时间</dt>
            <dd>{{ formatDisplayTime(detail.shipped_at) }}</dd>
          </div>
        </dl>

        <!-- 编号模块：只展示三类单号本身（带状态/金额的副信息一律不展示）。 -->
        <h3 class="section-title">支付 / 退款 / 物流编号</h3>
        <dl
          v-if="detail.payments?.length || detail.refunds?.length || detail.shipments?.length"
          class="detail-grid"
        >
          <div v-for="payment in detail.payments || []" :key="payment.public_id">
            <dt>支付单号</dt>
            <dd class="mono">{{ payment.public_id }}</dd>
          </div>
          <div v-for="refund in detail.refunds || []" :key="refund.public_id">
            <dt>退款单号</dt>
            <dd class="mono">{{ refund.public_id }}</dd>
          </div>
          <div v-for="shipment in detail.shipments || []" :key="shipment.public_id">
            <dt>物流单号</dt>
            <dd class="mono">{{ shipment.public_id }}</dd>
          </div>
        </dl>
        <p v-else class="field__hint">暂无支付 / 退款 / 物流记录。</p>

        <h3 class="section-title">订单商品</h3>
        <table class="data-table">
          <thead>
            <tr>
              <th>商品 ID</th>
              <th>商品</th>
              <th>数量</th>
              <th>成交单价</th>
              <th>单位成本</th>
              <th>金额</th>
              <th>成本合计</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(item, index) in detail.items" :key="`${item.title}-${index}`">
              <td>
                <button
                  type="button"
                  class="btn btn--sm btn--ghost"
                  :title="itemProductId(item) ? `复制商品 ID：${itemProductId(item)}` : '该商品没有商品 ID'"
                  @click="copyProductId(item)"
                >
                  复制商品 ID
                </button>
              </td>
              <td>{{ item.title }}</td>
              <td class="num">{{ item.quantity }}</td>
              <td class="num">{{ formatUsd(item.unit_price) }}</td>
              <td class="num">{{ item.unit_cost ? formatUsd(item.unit_cost) : '—' }}</td>
              <td class="num">{{ formatUsd(item.amount) }}</td>
              <td class="num">{{ formatUsd(item.cost_amount) }}</td>
            </tr>
          </tbody>
        </table>

        <h3 class="section-title">物流进度</h3>
        <ol class="timeline">
          <li
            v-for="(node, index) in timeState.nodes"
            :key="node.code"
            :ref="(element) => setNodeRef(node.code, element)"
            :class="{
              'is-done': index < Number(detail.progress),
              'is-current': index === Number(detail.progress),
              'is-error': errorNodeCode === node.code,
            }"
          >
            <div class="node-head">
              <span class="timeline__title">{{ node.name }}</span>
              <span v-if="isStaged(node)" class="time-badge">未保存</span>
              <button
                v-if="node.editable && editingKey !== node.code"
                type="button"
                class="link-btn"
                @click="startEditNode(node)"
              >
                ✎ 修改时间
              </button>
            </div>
            <div v-if="editingKey === node.code" class="time-line">
              <input
                class="time-input"
                type="datetime-local"
                step="60"
                :value="editingValue"
                @input="onEditInput"
                @change="commitEdit"
              />
              <button type="button" class="btn btn--sm btn--primary" @click="commitEdit">
                确定
              </button>
              <button type="button" class="btn btn--sm" @click="cancelEdit">取消</button>
            </div>
            <div
              v-else
              class="timeline__time"
              :class="{ 'time-staged': isStaged(node) }"
              :title="node.editable ? '' : node.disabledReason"
            >
              {{ formatDisplayTime(node.value) }}
            </div>
          </li>
        </ol>
        <p class="field__hint">
          点击「修改时间」就地调整；改动先暂存（带「未保存」标记），点底部【保存】一次性提交。
          任一节点时间不得早于上一阶段节点的时间（允许相同）；下单时间是最早节点，仅【已完成】订单可改。
        </p>

        <h3 class="section-title">更新订单进度</h3>
        <div class="form-grid form-grid--tight">
          <div class="field">
            <label for="node-current">当前节点</label>
            <input id="node-current" type="text" :value="currentNodeName" readonly />
          </div>
          <div class="field">
            <label for="node-select">推进到（只可前进一个节点）</label>
            <select id="node-select" :disabled="!advanceAllowed" :value="advanceNext ? 'next' : ''">
              <option v-if="advanceNext" value="next">{{ advanceNext.name }}</option>
              <option v-else value="">—</option>
            </select>
          </div>
          <div class="field">
            <span class="field__label">&nbsp;</span>
            <button
              type="button"
              class="btn btn--primary"
              :disabled="busy || !advanceAllowed"
              @click="requestGuard(doAdvance)"
            >
              推进节点
            </button>
          </div>
        </div>
        <p v-if="advanceHint" class="field__hint">{{ advanceHint }}</p>
      </template>

      <template v-if="detail" #footer>
        <button
          type="button"
          class="btn"
          style="margin-right: auto"
          :disabled="detail.progress >= 7"
          @click="requestGuard(() => (confirmComplete = true))"
        >
          一键完成全部节点
        </button>
        <button type="button" class="btn" :disabled="busy" @click="refreshDetail">刷新</button>
        <button type="button" class="btn btn--primary" :disabled="busy" @click="submitStagedChanges">
          {{ busy ? '保存中…' : '保存' }}
        </button>
      </template>
    </AppDrawer>

    <!-- 未保存拦截：三选项，默认焦点在【取消】 -->
    <AppModal v-if="guard.open" title="未保存的修改" @cancel="resolveGuard('cancel')">
      <p>{{ UNSAVED_CONFIRM_TEXT }}</p>
      <template #footer>
        <button
          ref="guardCancelRef"
          type="button"
          class="btn"
          :disabled="guard.busy"
          @click="resolveGuard('cancel')"
        >
          取消
        </button>
        <button
          type="button"
          class="btn btn--danger"
          :disabled="guard.busy"
          @click="resolveGuard('discard')"
        >
          不保存
        </button>
        <button
          type="button"
          class="btn btn--primary"
          :disabled="guard.busy"
          @click="resolveGuard('save')"
        >
          {{ guard.busy ? '保存中…' : '保存' }}
        </button>
      </template>
    </AppModal>

    <AppModal
      v-if="confirmComplete"
      title="确认完成全部节点"
      confirm-text="确认完成并回款"
      :busy="busy"
      @cancel="confirmComplete = false"
      @confirm="completeAll"
    >
      <p>
        将把当前订单推进到「用户确认收货」，订单状态改为已完成，并按订单金额一次性回款到商家钱包。
        该操作只影响当前这一笔，且不会重复入账。
      </p>
    </AppModal>

    <AppToast />
  </section>
</template>

<style scoped>
/* A-04：时间错误提示条（可手动关闭 + 自动淡出），同一时刻只渲染一条。 */
.time-error {
  display: flex;
  align-items: flex-start;
  gap: 8px;
}

.time-error__text {
  flex: 1;
}

.time-error__close {
  flex: none;
  padding: 0 2px;
  border: 0;
  background: none;
  color: var(--colour-error, #d63b3b);
  font-size: 15px;
  line-height: 1.2;
  cursor: pointer;
}

.time-error-fade-leave-active {
  transition: opacity 0.3s ease;
}

.time-error-fade-leave-to {
  opacity: 0;
}

/* 就地编辑时间的行内布局（列表窄屏会换行，不撑破详情栅格）。 */
.time-line {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.time-input {
  min-height: 30px;
  padding: 4px 8px;
  border: 1px solid #d7e0ec;
  border-radius: 3px;
  font-size: 12px;
}

/* 文本型按钮：修改时间入口（铅笔 + 文字）。 */
.link-btn {
  padding: 0;
  border: 0;
  background: none;
  color: var(--primary);
  font-size: 12px;
  cursor: pointer;
}

.link-btn:disabled {
  color: #a9b6c8;
  cursor: not-allowed;
}

/* 暂存但未提交：文字变主色 + 「未保存」小标签。 */
.time-staged {
  color: var(--primary);
  font-weight: 600;
}

.time-badge {
  padding: 1px 6px;
  border-radius: 9px;
  background: #2563eb1a;
  color: var(--primary);
  font-size: 10px;
  line-height: 16px;
}

.flag-inline {
  color: #9aa8bb;
  font-weight: 400;
}

.node-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* 出错节点：整行左侧加红色描边，配合自动滚动定位。 */
.timeline li.is-error {
  background: #fff4f4;
}

.timeline li.is-error::before {
  background: var(--colour-error, #d63b3b);
}
</style>
