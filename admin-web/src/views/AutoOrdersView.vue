<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import SearchInput from '@/components/SearchInput.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { apiRequest } from '@/lib/api'
import { formatDisplayTime } from '@/lib/timeDisplay'

// 一键下单（迭代02，整节新增）：向导式创建自动化下单任务。
// 白名单用户 → 商家 → 商品 → 规格 → 数量 → 触发时间（按电脑/服务器时间到点执行）。
// 向导为 C 版布局（用户选版）：左栏步骤导航（已完成可点击回跳）+ 右侧内容 + 底部已选摘要栏。
// 状态徽标：文案 + 色调一次定义。色调语义与资金审核页（FinanceView）同一套：
// 灰橙=待处理、蓝=进行中、绿=成功、红=失败（StatusTag 的 warn/info/ok/danger/gray）。
// 列表与详情共用同一张表，禁止各写一套；未知状态回退 StatusTag 内置映射（不加色）。
const TASK_STATUS_LABELS = {
  PENDING: ['待执行', 'warn'],
  EXECUTING: ['执行中', 'info'],
  EXECUTED: ['已下单', 'ok'],
  PARTIAL_SUCCESS: ['部分成功', 'warn'],
  FAILED: ['下单失败', 'danger'],
  CANCELED: ['已取消', 'gray'],
}

const STEP_LABELS = ['选择买家', '选择商家', '选择商品', '收件人与时间', '支付方式', '确认创建']

// 迭代04 M02：数量上限与购物车单件上限一致（cart.models.MAX_QTY_PER_ITEM）。
const MAX_QTY_PER_ITEM = 99
// 迭代04 M01 / 需求 07 A-03：收件人字段只校验「去空格后非空」+ 长度上限，
// 不再限制字符集（中英文/数字/符号/任意字符均可，如 `---`、`###`、纯数字）。
// 长度上限与后端保持一致：姓名 60（Order.recipient_name max_length=60）、地址 255
// （RECIPIENT_ADDRESS_MAX）——前端放宽会被后端 400 拦住。
const RECIPIENT_NAME_MAX = 60
const RECIPIENT_ADDRESS_MAX = 255

// 2026-11-29：一键下单不再固定余额支付，可选购物端支付页支持的支付方式。
// 12 项 = 余额支付 + Google Pay / PayPal / Klarna + 银行卡 8 品牌，
// 取值直接用订单支付方式枚举（Order.PAYMENT_METHODS）。
const PAYMENT_OPTIONS = [
  { value: 'BALANCE', label: '余额支付' },
  { value: 'GOOGLE_PAY', label: 'Google Pay' },
  { value: 'PAYPAL', label: 'PayPal' },
  { value: 'KLARNA', label: 'Klarna' },
  { value: 'VISA', label: 'Visa' },
  { value: 'MASTERCARD', label: 'Mastercard' },
  { value: 'MAESTRO', label: 'Maestro' },
  { value: 'AMEX', label: 'American Express' },
  { value: 'DINERS', label: 'Diners Club' },
  { value: 'DISCOVER', label: 'Discover' },
  { value: 'JCB', label: 'JCB' },
  { value: 'UNIONPAY', label: '银联' },
]

// 列表/详情展示名（与订单详情同一套文案）。
const PAYMENT_METHOD_LABELS = Object.fromEntries(
  PAYMENT_OPTIONS.map((option) => [option.value, option.label]),
)

const DEFAULT_PAYMENT_METHOD = 'BALANCE'

// 分两组渲染：余额/电子钱包/先买后付（4 项）+ 银行卡品牌（8 项）。
const WALLET_PAYMENT_OPTIONS = PAYMENT_OPTIONS.slice(0, 4)
const CARD_PAYMENT_OPTIONS = PAYMENT_OPTIONS.slice(4)

function paymentMethodLabel(value) {
  if (!value) return '—'
  return PAYMENT_METHOD_LABELS[value] || value
}

// 迭代04 铁律：金额统一 $、两位小数（新增展示不得直接拼字符串）。
function formatMoney(value) {
  if (value === null || value === undefined || value === '') return '—'
  const number = Number(value)
  return Number.isFinite(number) ? `$ ${number.toFixed(2)}` : `$ ${value}`
}

const state = reactive({
  status: 'ALL',
  q: '',
  page: 1,
  items: [],
  meta: {},
  loading: true,
  error: '',
  notice: '',
})

const createOpen = ref(false)
const createBusy = ref(false)
const createError = ref('')
const recipientNotice = ref('')
let itemKeySeed = 0
const wizard = reactive({
  step: 1,
  buyer: null,
  merchant: null,
  product: null,
  pendingOfferId: '',
  pendingQuantity: 1,
  items: [],
  triggerAt: '',
  recipientName: '',
  recipientAddress: '',
  paymentMethod: DEFAULT_PAYMENT_METHOD,
})

// 2026-11-28 可搜索下拉框：向导选 买家/商家 改为 AppPicker 远程搜索，
// 支持按名称与编号（JYU / JYM）查询，下拉项显示名称 + ID 全号。
function fetchWizardBuyers(q) {
  return apiRequest(`/buyers/accounts?whitelisted=1&q=${encodeURIComponent(q)}`)
}

function fetchWizardMerchants(q) {
  return apiRequest(`/merchants?status=ACTIVE&q=${encodeURIComponent(q)}`)
}

// 步骤 3【选择商品】恢复旧版版式：顶部搜索 + 下方该商家已上架商品卡片区。
// 卡片区走服务端分页（每页 PRODUCT_PAGE_SIZE 件，不整店全量拉取）；
// 顶部搜索与卡片列表共用同一数据源 /auto-orders/options（q 在服务端过滤）。
const PRODUCT_PAGE_SIZE = 8
const productState = reactive({
  q: '',
  page: 1,
  items: [],
  meta: {},
  loading: false,
  error: '',
})

function productParams() {
  const params = new URLSearchParams({
    merchant_id: wizard.merchant ? wizard.merchant.id : '',
    page: String(productState.page),
    page_size: String(PRODUCT_PAGE_SIZE),
  })
  // A-01：关键字原样上送（归一化由后端统一处理），空串即无关键词。
  if (productState.q) params.set('q', productState.q)
  return params
}

async function loadWizardProducts(resetPage = false) {
  if (!wizard.merchant) {
    productState.items = []
    productState.meta = {}
    return
  }
  if (resetPage) productState.page = 1
  productState.loading = true
  productState.error = ''
  try {
    const payload = await apiRequest(`/auto-orders/options?${productParams()}`)
    productState.items = payload.items || []
    productState.meta = payload
  } catch (error) {
    productState.error = error.message
    productState.items = []
    productState.meta = {}
  } finally {
    productState.loading = false
  }
}

// A-02：商品搜索框已换成 <SearchInput>（内部自带 300ms 防抖 + 回车立即查询），
// 不再需要页面自己的输入防抖定时器。

function goProductPage(page) {
  productState.page = page
  loadWizardProducts()
}

function resetProductState() {
  productState.q = ''
  productState.page = 1
  productState.items = []
  productState.meta = {}
  productState.error = ''
}

function onBuyerPicked(option) {
  wizard.buyer = option || null
}

function onMerchantPicked(option) {
  wizard.merchant = option || null
  // 换商家后清空商品/规格选择与已选明细，并把商品区重置（第一页、清空搜索词）。
  wizard.product = null
  wizard.pendingOfferId = ''
  wizard.items = []
  resetProductState()
}

function pickProductCard(row) {
  wizard.product = row
  // 只有唯一规格时自动选中；多规格在下方手动选择后点【添加到明细】。
  wizard.pendingOfferId = row.offers.length === 1 ? row.offers[0].offer_id : ''
  wizard.pendingQuantity = 1
}

// ===== 迭代04 M02：商品明细（多商品多规格、每行独立数量） =====
function nextItemKey() {
  itemKeySeed += 1
  return `auto-order-item-${itemKeySeed}`
}

const pendingOffer = computed(() => {
  if (!wizard.product) return null
  return wizard.product.offers.find((offer) => offer.offer_id === wizard.pendingOfferId) || null
})

function normalizeQuantity(value) {
  const number = Number.parseInt(value, 10)
  return Number.isFinite(number) && number >= 1 ? number : 1
}

function addWizardItem() {
  createError.value = ''
  if (!wizard.product) {
    createError.value = '请先选择一个商品。'
    return
  }
  const offer = pendingOffer.value
  if (!offer) {
    createError.value = '请选择一个商品规格。'
    return
  }
  const quantity = normalizeQuantity(wizard.pendingQuantity)
  // 同一 offer 重复添加 → 数量累加到该行（不新增重复行）。
  const existing = wizard.items.find((item) => item.offerId === offer.offer_id)
  if (existing) {
    existing.quantity += quantity
  } else {
    wizard.items.push({
      key: nextItemKey(),
      offerId: offer.offer_id,
      productTitle: wizard.product.title,
      spuId: wizard.product.id,
      specification: offer.specification || {},
      unitPrice: Number(offer.price),
      quantity,
      inventory: offer.inventory,
    })
  }
  wizard.pendingQuantity = 1
}

function removeWizardItem(key) {
  wizard.items = wizard.items.filter((item) => item.key !== key)
}

function onItemQuantityInput(item, event) {
  item.quantity = normalizeQuantity(event.target.value)
  event.target.value = String(item.quantity)
}

function itemSubtotal(item) {
  return item.unitPrice * item.quantity
}

const itemTotalQuantity = computed(() =>
  wizard.items.reduce((total, item) => total + Number(item.quantity || 0), 0),
)
const itemTotalAmount = computed(() =>
  wizard.items.reduce((total, item) => total + itemSubtotal(item), 0),
)

function itemQuantityHint(item) {
  if (item.quantity > MAX_QTY_PER_ITEM) {
    return `单件上限 ${MAX_QTY_PER_ITEM} 件，提交时会被拒绝。`
  }
  if (item.quantity > item.inventory) {
    return `该规格库存仅 ${item.inventory} 件，提交时可能不可售。`
  }
  return ''
}

// ===== 迭代04 M01：收件人手填（超长截断并提示） =====
function onRecipientInput(field, max, event) {
  const raw = event.target.value || ''
  let value = raw
  let message = ''
  if (raw.length > max) {
    value = raw.slice(0, max)
    message = `${field === 'recipientName' ? '收件人姓名' : '收件人地址'}最多 ${max} 个字符，已截断。`
  }
  wizard[field] = value
  // 受控输入：截断后把 DOM 值同步回去（AppPicker 踩过的坑）。
  event.target.value = value
  recipientNotice.value = message
}

function validateRecipient() {
  // A-03：只判「去空格后非空」与长度；不校验字符集、不要求含中英文或数字。
  const name = wizard.recipientName.trim()
  const address = wizard.recipientAddress.trim()
  if (!name) return '请填写收件人姓名。'
  if (name.length > RECIPIENT_NAME_MAX) {
    return `收件人姓名不能超过 ${RECIPIENT_NAME_MAX} 个字符。`
  }
  if (!address) return '请填写收件人地址。'
  if (address.length > RECIPIENT_ADDRESS_MAX) {
    return `收件人地址不能超过 ${RECIPIENT_ADDRESS_MAX} 个字符。`
  }
  return ''
}

// 列表行兼容：新任务用 items 快照；历史任务回退到旧单条字段。
function rowItems(row) {
  return row.items?.length
    ? row.items
    : [
        {
          product_title: row.product_title,
          specification: row.specification,
          quantity: row.quantity,
          unit_price: row.unit_price,
          subtotal: null,
        },
      ]
}

function firstRowItem(row) {
  return rowItems(row)[0] || {}
}

// AppPicker 的清空按钮只发 update:modelValue（空值），这里同步清理向导状态。
function onWizardBuyerCleared(id) {
  if (!id) wizard.buyer = null
}

function onWizardMerchantCleared(id) {
  if (!id) {
    wizard.merchant = null
    wizard.product = null
    wizard.pendingOfferId = ''
    wizard.items = []
    resetProductState()
  }
}

const detail = reactive({ open: false, value: null, loading: false })
const cancelTarget = ref(null)
const cancelBusy = ref(false)

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    if (state.status && state.status !== 'ALL') params.set('status', state.status)
    // A-01：关键字原样上送（归一化由后端统一处理），空串即无关键词。
    if (state.q) params.set('q', state.q)
    const payload = await apiRequest(`/auto-orders?${params}`)
    state.items = sortByCreatedDesc(payload.items)
    state.meta = payload
  } catch (error) {
    state.error = error.message
    state.items = []
  } finally {
    state.loading = false
  }
}

function selectStatus(key) {
  state.status = key
  load(true)
}

// A-02：点【查询】/回车一律以输入框当前值发请求；连点只发一次（按钮同时置灰）。
const searching = ref(false)

async function search() {
  if (searching.value) return
  searching.value = true
  try {
    await load(true)
  } finally {
    searching.value = false
  }
}

function goPage(page) {
  state.page = page
  load()
}

function openCreate() {
  Object.assign(wizard, {
    step: 1,
    buyer: null,
    merchant: null,
    product: null,
    pendingOfferId: '',
    pendingQuantity: 1,
    items: [],
    triggerAt: '',
    recipientName: '',
    recipientAddress: '',
    paymentMethod: DEFAULT_PAYMENT_METHOD,
  })
  createError.value = ''
  recipientNotice.value = ''
  createOpen.value = true
}

// 步骤导航：已完成步骤可点击回跳（只能往后，不能跳步往前——doc02 流程约束）。
function goBackStep(n) {
  if (n < wizard.step) wizard.step = n
}
function prevStep() {
  if (wizard.step > 1) wizard.step--
}
function nextStep() {
  createError.value = ''
  if (wizard.step === 1 && !wizard.buyer) {
    createError.value = '请先选择一个白名单用户。'
    return
  }
  if (wizard.step === 2 && !wizard.merchant) {
    createError.value = '请先选择一个商家。'
    return
  }
  if (wizard.step === 3 && !wizard.items.length) {
    createError.value = '请至少添加一个商品明细。'
    return
  }
  if (wizard.step === 4) {
    const recipientError = validateRecipient()
    if (recipientError) {
      createError.value = recipientError
      return
    }
    if (!wizard.triggerAt) {
      createError.value = '请设置任务触发时间。'
      return
    }
  }
  if (wizard.step === 5 && !wizard.paymentMethod) {
    createError.value = '请选择支付方式。'
    return
  }
  const previousStep = wizard.step
  wizard.step++
  // 进入【选择商品】时按已选商家拉第一页卡片（换商家时已在 onMerchantPicked 重置）。
  if (previousStep === 2) {
    if (!productState.items.length && !productState.loading) loadWizardProducts(true)
  }
}

const footSummary = computed(() => {
  const parts = []
  if (wizard.buyer) parts.push(wizard.buyer.account || wizard.buyer.name)
  if (wizard.merchant) parts.push(wizard.merchant.name)
  if (wizard.items.length) {
    parts.push(`${wizard.items.length} 个明细（${itemTotalQuantity.value} 件）`)
  }
  if (wizard.recipientName.trim()) parts.push(`收件人 ${wizard.recipientName.trim()}`)
  if (wizard.step > 5) parts.push(paymentMethodLabel(wizard.paymentMethod))
  if (wizard.triggerAt) parts.push(`触发 ${wizard.triggerAt.replace('T', ' ')}`)
  return parts.length ? `已选：${parts.join(' · ')}` : '未选择买家'
})

const wizardSummary = computed(() => ({
  buyer: wizard.buyer?.account || '—',
  merchant: wizard.merchant?.name || '—',
  recipientName: wizard.recipientName.trim() || '—',
  recipientAddress: wizard.recipientAddress.trim() || '—',
  items: wizard.items,
  totalQuantity: itemTotalQuantity.value,
  total: itemTotalAmount.value,
  paymentMethod: paymentMethodLabel(wizard.paymentMethod),
  triggerAt: wizard.triggerAt.replace('T', ' ') || '—',
}))

function specText(offer) {
  const spec = offer.specification || {}
  const entries = Object.entries(spec)
  return entries.length ? entries.map(([key, value]) => `${key}:${value}`).join(' / ') : '默认规格'
}

function merchantInitial(row) {
  return (row.name || '?').slice(0, 1)
}

// 商品卡缩略图：后端不同版本给的字段名不一致（image / image_url / images[0] /
// offers[].image / offers[].image_url / sku.image），这里按优先级兜底取第一张；
// 全部为空才判「无图」（不用占位图掩盖真实缺失）。
function productImage(row) {
  if (!row) return ''
  const candidates = [
    row.image,
    row.image_url,
    Array.isArray(row.images) ? row.images[0] : row.images,
    row.sku?.image,
    row.sku?.image_url,
    row.offers?.[0]?.image,
    row.offers?.[0]?.image_url,
    Array.isArray(row.offers?.[0]?.images) ? row.offers[0].images[0] : row.offers?.[0]?.images,
  ]
  const found = candidates.find((url) => typeof url === 'string' && url.trim())
  return found ? found.trim() : ''
}

async function submitCreate() {
  createBusy.value = true
  createError.value = ''
  try {
    const recipientError = validateRecipient()
    if (recipientError) {
      createError.value = recipientError
      return
    }
    // 触发时间按平台时区（Europe/London）的 naive 字符串原样提交，后端按平台时区
    // 解释；不用 new Date().toISOString()（那会按浏览器时区换算，跨时区会错时）。
    const triggerAt = wizard.triggerAt || undefined
    await adminWrite('/auto-orders', {
      account_id: wizard.buyer.id,
      merchant_id: wizard.merchant.id,
      items: wizard.items.map((item) => ({
        offer_id: item.offerId,
        quantity: Number(item.quantity),
      })),
      recipient_name: wizard.recipientName.trim(),
      recipient_address: wizard.recipientAddress.trim(),
      trigger_at: triggerAt,
      payment_method: wizard.paymentMethod,
    })
    createOpen.value = false
    state.notice = '任务已创建，到触发时间将自动下单。'
    await load(true)
  } catch (error) {
    createError.value = error.message
  } finally {
    createBusy.value = false
  }
}

function openDetail(row) {
  // 列表 payload 已含明细/收件人快照，直接用当前行渲染（不再按标题反查列表）。
  detail.open = true
  detail.loading = false
  detail.value = row
}

function askCancel(row) {
  cancelTarget.value = row
}

async function confirmCancel() {
  if (!cancelTarget.value) return
  cancelBusy.value = true
  try {
    await adminWrite(`/auto-orders/${cancelTarget.value.id}/actions`, { action: 'cancel' })
    cancelTarget.value = null
    await load()
  } catch (error) {
    state.error = error.message
  } finally {
    cancelBusy.value = false
  }
}

// G-01：时间显示统一走 lib/datetime（locale = 当前界面语言），解析失败原样透传。
function formatTime(value) {
  return formatDisplayTime(value)
}

// A2-03 / X2-01：任务列表只展示子订单编号（父订单号不对外展示）。
// 一个任务拆多个子单时全部列出，悬浮可见完整列表；未执行显示「—」。
function childOrderNos(row) {
  const raw =
    row.child_order_nos ||
    row.child_order_no ||
    row.child_orders?.map((item) => item?.id).filter(Boolean) ||
    row.merchant_order_nos ||
    []
  const list = Array.isArray(raw) ? raw : [raw]
  return list.filter(Boolean).map((item) => (typeof item === 'string' ? item : String(item)))
}

function childOrderTitle(row) {
  const list = childOrderNos(row)
  return list.length ? list.join('、') : ''
}

function sortByCreatedDesc(items) {
  // A2-04：默认创建时间倒序（最新在最前）；筛选/翻页后仍然保持。
  return [...(items || [])].sort((left, right) =>
    String(right.created_at || '').localeCompare(String(left.created_at || '')),
  )
}

// X2-03：空态三态（无数据 / 筛选无结果 / 加载失败），加载中不显示空态。
const emptyVariant = computed(() => {
  if (state.error) return 'error'
  if (state.status !== 'ALL' || state.q.trim()) return 'filtered'
  return 'empty'
})

function resetFilters() {
  state.status = 'ALL'
  state.q = ''
  load(true)
}

// A2-10：图片查看器（商品图点击放大；加载失败仍可点开看失败原因）。
const lightbox = reactive({ open: false, images: [], index: 0, title: '' })

function openLightbox(url, title = '商品图片') {
  if (!url) return
  lightbox.images = [url]
  lightbox.index = 0
  lightbox.title = title
  lightbox.open = true
}

const brokenImages = ref(new Set())

function markImageBroken(url) {
  brokenImages.value = new Set([...brokenImages.value, url])
}

function isImageBroken(url) {
  return brokenImages.value.has(url)
}

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>一键下单</h1>
        <p>
          创建自动化下单任务：选择白名单用户、商家、商品规格与数量，到触发时间（电脑时间）自动下单；状态流转与正常购买完全一致。
        </p>
      </div>
      <div class="page-intro__actions">
        <button type="button" class="btn btn--primary" @click="openCreate">新建任务</button>
      </div>
    </div>

    <p v-if="state.notice" class="notice notice--ok">{{ state.notice }}</p>
    <p v-if="state.error" class="notice notice--error">{{ state.error }}</p>

    <div class="panel">
      <div class="toolbar">
        <div class="tabs">
          <button
            v-for="tab in [
              { key: 'ALL', label: '全部' },
              { key: 'PENDING', label: '待执行' },
              { key: 'EXECUTED', label: '已下单' },
              { key: 'FAILED', label: '下单失败' },
              { key: 'CANCELED', label: '已取消' },
            ]"
            :key="tab.key"
            type="button"
            :class="{ 'is-active': state.status === tab.key }"
            @click="selectStatus(tab.key)"
          >
            {{ tab.label }}
          </button>
        </div>
        <!-- A-02：草稿与已提交值分离；回车/点【查询】都读输入框当前值。 -->
        <SearchInput
          v-model="state.q"
          placeholder="商品 / 买家 / 商家"
          :loading="searching || state.loading"
          @search="search"
        />
      </div>

      <p v-if="state.loading" class="inline-loading">加载中…</p>
      <div v-else class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>买家</th>
              <th>商家 / 商品</th>
              <th>规格</th>
              <th>数量</th>
              <th>收件人</th>
              <th>支付方式</th>
              <th>触发时间</th>
              <th>创建时间</th>
              <th>状态</th>
              <!-- A2-03 / X2-01：只展示子订单编号，父订单号不展示。 -->
              <th>订单号</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <b>{{ row.buyer.name }}</b>
                <span v-if="row.status === 'FAILED'" class="cell-sub" style="color: var(--red)">
                  {{ row.failure_reason }}
                </span>
              </td>
              <td>
                <b>{{ row.merchant.name }}</b>
                <span class="cell-sub">
                  {{ firstRowItem(row).product_title }}
                  <template v-if="row.item_count > 1">
                    等（共 {{ row.item_count }} 个明细）</template
                  >
                </span>
              </td>
              <td>
                {{ specText({ specification: firstRowItem(row).specification }) }}
                <span v-if="row.item_count > 1" class="cell-sub">等 {{ row.item_count }} 项</span>
              </td>
              <td class="num">
                {{ row.quantity_total ?? row.quantity }}
                <span v-if="row.item_count > 1" class="cell-sub">{{ row.item_count }} 个明细</span>
                <span v-if="row.total" class="cell-sub">{{ formatMoney(row.total) }}</span>
              </td>
              <td>
                <b>{{ row.recipient_name || '—' }}</b>
                <span v-if="row.recipient_address" class="cell-sub">{{
                  row.recipient_address
                }}</span>
              </td>
              <td>{{ paymentMethodLabel(row.payment_method) }}</td>
              <td>{{ formatTime(row.trigger_at) }}</td>
              <td>{{ formatTime(row.created_at) }}</td>
              <td>
                <StatusTag :value="row.status" :labels="TASK_STATUS_LABELS" />
              </td>
              <td class="mono">
                <template v-if="childOrderNos(row).length">
                  <span
                    v-for="orderNo in childOrderNos(row)"
                    :key="orderNo"
                    class="cell-sub mono order-no"
                    :title="childOrderTitle(row)"
                    >{{ orderNo }}</span
                  >
                </template>
                <span v-else>{{ row.order_no_display || '—' }}</span>
              </td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">详情</button>
                  <button
                    v-if="row.status === 'PENDING'"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="askCancel(row)"
                  >
                    取消任务
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.items.length">
              <td colspan="11">
                <EmptyState
                  :variant="emptyVariant"
                  :title="emptyVariant === 'error' ? state.error : ''"
                  :description="
                    emptyVariant === 'empty' ? '点右上角「新建任务」创建一键下单任务。' : ''
                  "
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

    <!-- ===== C 版向导：左栏步骤导航 + 右侧内容 + 底部已选摘要栏 ===== -->
    <AppDrawer :open="createOpen" title="新建一键下单任务" wide @close="createOpen = false">
      <div class="wizard-rail">
        <nav class="rail-nav" aria-label="创建步骤">
          <button
            v-for="(label, index) in STEP_LABELS"
            :key="label"
            type="button"
            class="rail-item"
            :class="{
              'is-active': wizard.step === index + 1,
              'is-done': wizard.step > index + 1,
              'is-locked': wizard.step < index + 1,
            }"
            :disabled="wizard.step < index + 1"
            @click="goBackStep(index + 1)"
          >
            <span class="n">{{ wizard.step > index + 1 ? '✓' : index + 1 }}</span>
            <span>{{ label }}</span>
          </button>
        </nav>

        <div class="rail-body">
          <p v-if="createError" class="notice notice--error">{{ createError }}</p>

          <!-- 步骤 1：选择买家（可搜索下拉框 + 已选卡片） -->
          <template v-if="wizard.step === 1">
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-buyer">白名单用户</label>
              <AppPicker
                input-id="wizard-buyer"
                :model-value="wizard.buyer?.id || ''"
                :fetcher="fetchWizardBuyers"
                placeholder="输入买家邮箱 / 用户名 / 用户编号搜索"
                @update:model-value="onWizardBuyerCleared"
                @change="onBuyerPicked"
              />
              <p class="field__hint">只能选择白名单用户的账号；选中卡片显示用户编号。</p>
            </div>
            <div v-if="wizard.buyer" class="pick-list">
              <div class="pick-item is-sel">
                <span class="ava ava--buyer">{{
                  (wizard.buyer.account || '?').slice(0, 1).toUpperCase()
                }}</span>
                <span class="meta">
                  <b>{{ wizard.buyer.account || wizard.buyer.name }}</b>
                  <span class="sub">
                    <span class="mono">{{ wizard.buyer.id }}</span>
                  </span>
                </span>
                <span class="pick-check" aria-hidden="true">✓</span>
              </div>
            </div>
          </template>

          <!-- 步骤 2：选择商家（可搜索下拉框 + 已选卡片） -->
          <template v-else-if="wizard.step === 2">
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-merchant">商家</label>
              <AppPicker
                input-id="wizard-merchant"
                :model-value="wizard.merchant?.id || ''"
                :fetcher="fetchWizardMerchants"
                placeholder="输入商家名称或店铺编号搜索"
                :option-meta="(option) => `信誉分 ${option.credit_score ?? '—'}`"
                @update:model-value="onWizardMerchantCleared"
                @change="onMerchantPicked"
              />
              <p class="field__hint">仅接单中的商家可被选择；编号 JYM 开头，可整号或部分号搜索。</p>
            </div>
            <div v-if="wizard.merchant" class="pick-list">
              <div class="pick-item is-sel">
                <span class="ava" title="点击放大图片" @click.stop="openLightbox(wizard.merchant.avatar, wizard.merchant.name)">
                  <img
                    v-if="wizard.merchant.avatar && !isImageBroken(wizard.merchant.avatar)"
                    :src="wizard.merchant.avatar"
                    alt=""
                    @error="markImageBroken(wizard.merchant.avatar)"
                  />
                  <template v-else>{{ merchantInitial(wizard.merchant) }}</template>
                </span>
                <span class="meta">
                  <b>{{ wizard.merchant.name }}</b>
                  <span class="sub">
                    <span class="mono">ID {{ wizard.merchant.id }}</span>
                    <span>{{
                      wizard.merchant.status === 'ACTIVE' ? '接单中' : wizard.merchant.status
                    }}</span>
                    <span>信誉分 {{ wizard.merchant.credit_score ?? '—' }}</span>
                  </span>
                </span>
                <span class="pick-check" aria-hidden="true">✓</span>
              </div>
            </div>
          </template>

          <!-- 步骤 3：选择商品（顶部搜索 + 下方该商家已上架商品卡片区，服务端分页） -->
          <template v-else-if="wizard.step === 3">
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-product"
                >商品（{{ wizard.merchant?.name }}）</label
              >
              <!-- A-02：边输边搜（300ms 防抖），回车立即查询；草稿与已提交值分离。 -->
              <SearchInput
                v-model="productState.q"
                input-id="wizard-product"
                placeholder="输入商品名称或商品编号搜索"
                :debounce="300"
                :loading="productState.loading"
                :show-button="false"
                @search="loadWizardProducts(true)"
              />
              <p class="field__hint">
                下方为该商家已上架的可售商品（已下架不展示）；点卡片选中，共
                {{ productState.meta.total ?? 0 }} 件。
              </p>
            </div>

            <p v-if="productState.error" class="notice notice--error">{{ productState.error }}</p>
            <p v-if="productState.loading" class="inline-loading">加载中…</p>
            <div v-else class="product-grid">
              <button
                v-for="row in productState.items"
                :key="row.id"
                type="button"
                class="product-card"
                :class="{ 'is-sel': wizard.product && wizard.product.id === row.id }"
                @click="pickProductCard(row)"
              >
                <span
                  class="thumb"
                  title="点击放大图片"
                  @click.stop="openLightbox(productImage(row), row.title)"
                >
                  <img
                    v-if="productImage(row) && !isImageBroken(productImage(row))"
                    :src="productImage(row)"
                    alt=""
                    @error="markImageBroken(productImage(row))"
                  />
                  <span v-else class="thumb-empty">{{
                    productImage(row) ? '图片加载失败' : '无图'
                  }}</span>
                </span>
                <span class="cardbody">
                  <b>{{ row.title }}</b>
                  <span class="cell-sub mono">{{ row.id }}</span>
                  <span class="spec-chips">
                    <span
                      v-for="(offer, index) in row.offers.slice(0, 3)"
                      :key="index"
                      class="spec-chip"
                    >
                      {{ specText(offer) }}
                    </span>
                    <span v-if="row.offers.length > 3" class="spec-chip"
                      >+{{ row.offers.length - 3 }}</span
                    >
                  </span>
                  <span class="card-foot">
                    <span class="price">{{ formatMoney(row.price) }}</span>
                    <span class="sub">{{ row.offers.length }} 个规格可选</span>
                  </span>
                </span>
                <span class="pick-check" aria-hidden="true">✓</span>
              </button>
              <p v-if="!productState.items.length" class="empty-state">
                {{ productState.q.trim() ? '没有匹配的商品。' : '该商家没有可售商品。' }}
              </p>
            </div>

            <AppPager
              :page="productState.meta.page || 1"
              :page-size="productState.meta.page_size || PRODUCT_PAGE_SIZE"
              :total="productState.meta.total || 0"
              :has-next="productState.meta.has_next"
              @change="goProductPage"
            />

            <!-- 迭代04 M02：选中卡片后选规格 + 数量 → 添加到明细（同一 offer 自动累加） -->
            <div v-if="wizard.product" class="add-panel">
              <div class="add-panel__head">
                <b>{{ wizard.product.title }}</b>
                <span class="cell-sub mono">{{ wizard.product.id }}</span>
              </div>
              <span class="wizard-field__label">选择规格</span>
              <label
                v-for="offer in wizard.product.offers"
                :key="offer.offer_id"
                class="spec-row"
                :class="{ 'is-sel': wizard.pendingOfferId === offer.offer_id }"
              >
                <input
                  v-model="wizard.pendingOfferId"
                  type="radio"
                  :value="offer.offer_id"
                  name="wizard-pending-offer"
                />
                <span class="spec-text">
                  {{ specText(offer) }}
                  <em>{{ formatMoney(offer.price) }}</em>
                  <em class="muted">库存 {{ offer.inventory }}</em>
                </span>
              </label>
              <div class="add-panel__qty">
                <label class="wizard-field__label" for="wizard-pending-qty">数量</label>
                <input
                  id="wizard-pending-qty"
                  v-model.number="wizard.pendingQuantity"
                  type="number"
                  min="1"
                  step="1"
                />
                <button type="button" class="btn btn--primary btn--sm" @click="addWizardItem">
                  添加到明细
                </button>
              </div>
              <p class="field__hint">
                同一商品可添加多个规格；同一规格重复添加时数量累加到该行（单件上限
                {{ MAX_QTY_PER_ITEM }} 件）。
              </p>
            </div>

            <div class="wizard-field">
              <span class="wizard-field__label"
                >已选明细（{{ wizard.items.length }} 项 /
                {{ itemTotalQuantity }} 件，仅限同一商家）</span
              >
              <p v-if="!wizard.items.length" class="field__hint">
                还没有明细：选商品 → 选规格 → 填数量 → 点【添加到明细】，可连续添加多个商品。
              </p>
              <div v-else class="item-list">
                <div v-for="item in wizard.items" :key="item.key" class="item-row">
                  <span class="item-main">
                    <b>{{ item.productTitle }}</b>
                    <span class="cell-sub">{{
                      specText({ specification: item.specification })
                    }}</span>
                  </span>
                  <span class="item-price">{{ formatMoney(item.unitPrice) }}</span>
                  <input
                    class="item-qty"
                    type="number"
                    min="1"
                    step="1"
                    :value="item.quantity"
                    aria-label="数量"
                    @input="onItemQuantityInput(item, $event)"
                  />
                  <span class="item-sub">{{ formatMoney(itemSubtotal(item)) }}</span>
                  <button
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="removeWizardItem(item.key)"
                  >
                    删除
                  </button>
                  <span v-if="itemQuantityHint(item)" class="item-hint">{{
                    itemQuantityHint(item)
                  }}</span>
                </div>
                <div class="item-total">
                  任务合计：<b>{{ formatMoney(itemTotalAmount) }}</b>
                </div>
              </div>
            </div>
          </template>

          <!-- 步骤 4：收件人（手填快照，不写地址簿）+ 触发时间 -->
          <template v-else-if="wizard.step === 4">
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-recipient-name">收件人姓名</label>
              <input
                id="wizard-recipient-name"
                :value="wizard.recipientName"
                type="text"
                placeholder="必填，最多 60 个字符"
                @input="onRecipientInput('recipientName', RECIPIENT_NAME_MAX, $event)"
              />
              <p class="field__hint">
                {{ wizard.recipientName.length }}/{{ RECIPIENT_NAME_MAX }} · 必填，字符不限
              </p>
            </div>
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-recipient-address">收件人地址</label>
              <input
                id="wizard-recipient-address"
                :value="wizard.recipientAddress"
                type="text"
                placeholder="必填，最多 255 个字符"
                @input="onRecipientInput('recipientAddress', RECIPIENT_ADDRESS_MAX, $event)"
              />
              <p class="field__hint">
                {{ wizard.recipientAddress.length }}/{{ RECIPIENT_ADDRESS_MAX }} · 必填，字符不限
              </p>
              <p v-if="recipientNotice" class="notice notice--error">{{ recipientNotice }}</p>
              <p class="field__hint">收件人只在任务执行下单时写入订单快照，不写入买家地址簿。</p>
            </div>
            <div class="wizard-field">
              <label class="wizard-field__label" for="wizard-trigger"
                >触发时间（按电脑/服务器时间）</label
              >
              <input id="wizard-trigger" v-model="wizard.triggerAt" type="datetime-local" />
              <p class="field__hint">到触发时间自动下单；规格已失效时任务标记失败并给出原因。</p>
            </div>
          </template>

          <!-- 步骤 5：支付方式（余额 / Google Pay / PayPal / Klarna + 银行卡 8 品牌，共 12 项） -->
          <template v-else-if="wizard.step === 5">
            <div class="wizard-field">
              <span class="wizard-field__label">支付方式</span>
              <p class="field__hint">
                与购物端支付页支持的支付方式一致；到点自动下单时以该方式记录订单，默认余额支付。
              </p>
            </div>
            <div class="pay-group">
              <p class="pay-group__title">余额 / 电子钱包 / 先买后付</p>
              <div class="pay-grid">
                <button
                  v-for="option in WALLET_PAYMENT_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="pay-card"
                  :class="{ 'is-sel': wizard.paymentMethod === option.value }"
                  @click="wizard.paymentMethod = option.value"
                >
                  <span class="pay-name">{{ option.label }}</span>
                  <span class="pick-check" aria-hidden="true">✓</span>
                </button>
              </div>
            </div>
            <div class="pay-group">
              <p class="pay-group__title">银行卡</p>
              <div class="pay-grid">
                <button
                  v-for="option in CARD_PAYMENT_OPTIONS"
                  :key="option.value"
                  type="button"
                  class="pay-card"
                  :class="{ 'is-sel': wizard.paymentMethod === option.value }"
                  @click="wizard.paymentMethod = option.value"
                >
                  <span class="pay-name">{{ option.label }}</span>
                  <span class="pick-check" aria-hidden="true">✓</span>
                </button>
              </div>
            </div>
          </template>

          <!-- 步骤 6：确认创建 -->
          <template v-else>
            <dl class="detail-grid">
              <div>
                <dt>买家</dt>
                <dd>{{ wizardSummary.buyer }}</dd>
              </div>
              <div>
                <dt>商家</dt>
                <dd>{{ wizardSummary.merchant }}</dd>
              </div>
              <div>
                <dt>收件人</dt>
                <dd>{{ wizardSummary.recipientName }}</dd>
              </div>
              <div>
                <dt>收件人地址</dt>
                <dd>{{ wizardSummary.recipientAddress }}</dd>
              </div>
              <div>
                <dt>支付方式</dt>
                <dd>{{ wizardSummary.paymentMethod }}</dd>
              </div>
              <div>
                <dt>触发时间</dt>
                <dd>{{ wizardSummary.triggerAt }}</dd>
              </div>
            </dl>
            <div class="wizard-field">
              <span class="wizard-field__label"
                >商品明细（{{ wizardSummary.items.length }} 项 /
                {{ wizardSummary.totalQuantity }} 件）</span
              >
              <div class="item-list">
                <div v-for="item in wizardSummary.items" :key="item.key" class="item-row">
                  <span class="item-main">
                    <b>{{ item.productTitle }}</b>
                    <span class="cell-sub">{{
                      specText({ specification: item.specification })
                    }}</span>
                  </span>
                  <span class="item-price">{{ formatMoney(item.unitPrice) }}</span>
                  <span class="item-qty-text">× {{ item.quantity }}</span>
                  <span class="item-sub">{{ formatMoney(itemSubtotal(item)) }}</span>
                </div>
                <div class="item-total">
                  任务合计：<b>{{ formatMoney(wizardSummary.total) }}</b>
                </div>
              </div>
            </div>
            <p class="hint-text">
              触发时间按电脑（服务器）时间判定；到点自动生成一个订单（多条明细）。若任一规格已失效或库存不足，任务会标记失败并给出原因。
            </p>
          </template>
        </div>
      </div>

      <template #footer>
        <!-- 底部已选摘要栏 + 上一步/下一步：固定在抽屉底栏，随步骤内容滚动时不移动 -->
        <div class="wizard-foot">
          <span class="foot-sum" :title="footSummary">{{ footSummary }}</span>
          <div class="foot-actions">
            <button type="button" class="btn" :disabled="wizard.step === 1" @click="prevStep">
              ← 上一步
            </button>
            <button
              v-if="wizard.step < STEP_LABELS.length"
              type="button"
              class="btn btn--primary"
              @click="nextStep"
            >
              下一步 →
            </button>
            <button
              v-else
              type="button"
              class="btn btn--primary"
              :disabled="createBusy"
              @click="submitCreate"
            >
              {{ createBusy ? '创建中…' : '创建任务' }}
            </button>
          </div>
        </div>
      </template>
    </AppDrawer>

    <AppDrawer :open="detail.open" title="任务详情" @close="detail.open = false">
      <p v-if="detail.loading" class="inline-loading">加载中…</p>
      <template v-else-if="detail.value">
        <dl class="detail-grid">
          <div>
            <dt>买家</dt>
            <dd>{{ detail.value.buyer.name }}（{{ detail.value.buyer.id }}）</dd>
          </div>
          <div>
            <dt>商家</dt>
            <dd>{{ detail.value.merchant.name }}</dd>
          </div>
          <div>
            <dt>收件人</dt>
            <dd>{{ detail.value.recipient_name || '—' }}</dd>
          </div>
          <div>
            <dt>收件人地址</dt>
            <dd>{{ detail.value.recipient_address || '—' }}</dd>
          </div>
          <div>
            <dt>支付方式</dt>
            <dd>{{ paymentMethodLabel(detail.value.payment_method) }}</dd>
          </div>
          <div>
            <dt>触发时间</dt>
            <dd>{{ formatTime(detail.value.trigger_at) }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd>
              <StatusTag :value="detail.value.status" :labels="TASK_STATUS_LABELS" />
            </dd>
          </div>
          <div v-if="detail.value.failure_reason">
            <dt>失败原因</dt>
            <dd>{{ detail.value.failure_reason }}</dd>
          </div>
          <div v-if="childOrderNos(detail.value).length">
            <dt>生成子订单</dt>
            <dd class="mono">
              <span
                v-for="orderNo in childOrderNos(detail.value)"
                :key="orderNo"
                class="order-no"
                >{{ orderNo }}</span
              >
            </dd>
          </div>
        </dl>
        <div class="wizard-field">
          <span class="wizard-field__label"
            >商品明细（{{ rowItems(detail.value).length }} 项 /
            {{ detail.value.quantity_total ?? detail.value.quantity }} 件）</span
          >
          <div class="item-list">
            <div v-for="(item, index) in rowItems(detail.value)" :key="index" class="item-row">
              <span class="item-main">
                <b>{{ item.product_title }}</b>
                <span class="cell-sub">{{ specText({ specification: item.specification }) }}</span>
              </span>
              <span class="item-price">{{ formatMoney(item.unit_price) }}</span>
              <span class="item-qty-text">× {{ item.quantity }}</span>
              <span class="item-sub">{{
                formatMoney(
                  item.subtotal ??
                    (item.unit_price === null || item.unit_price === undefined
                      ? null
                      : Number(item.unit_price) * item.quantity),
                )
              }}</span>
            </div>
            <div class="item-total">
              任务合计：<b>{{ formatMoney(detail.value.total) }}</b>
            </div>
          </div>
        </div>
      </template>
    </AppDrawer>

    <AppModal
      v-if="cancelTarget"
      title="取消任务"
      confirm-text="确认取消"
      :busy="cancelBusy"
      @cancel="cancelTarget = null"
      @confirm="confirmCancel"
    >
      <p>
        取消后该任务不会再自动下单（{{ cancelTarget.item_count || 1 }} 个明细，触发时间
        {{ formatTime(cancelTarget.trigger_at) }}）。已执行/失败的任务无法取消。
      </p>
    </AppModal>

    <!-- A2-10：图片查看器（点击放大、滚轮缩放、拖拽平移、Esc 关闭）。 -->
    <ImageLightbox
      v-if="lightbox.open"
      :images="lightbox.images"
      :start-index="lightbox.index"
      :title="lightbox.title"
      :downloadable="true"
      @close="lightbox.open = false"
    />
  </section>
</template>

<style scoped>
.toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}

/* A2-03：一个任务多个子单时逐行列出（列窄，不挤成一行）。 */
.order-no {
  display: block;
}

/* A2-10：缩略图点击放大（失败占位同样可点开看原因）。 */
.product-card .thumb,
.pick-item .ava {
  cursor: zoom-in;
}

.toolbar input[type='search'] {
  min-width: 220px;
}

/* ===== C 版向导：左栏步骤导航 ===== */
.wizard-rail {
  display: flex;
  min-height: 0;
}

.rail-nav {
  width: 190px;
  border-right: 1px solid var(--border, #e2e8f0);
  padding: 4px 10px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: none;
}

.rail-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 9px 10px;
  border-radius: 5px;
  color: var(--muted, #78869a);
  text-align: left;
}

.rail-item .n {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  display: grid;
  place-items: center;
  font-size: 11px;
  background: #eef1f6;
  flex: none;
}

.rail-item.is-active {
  background: var(--primary-soft, #eaf1fd);
  color: var(--primary, #2563eb);
  font-weight: 600;
}

.rail-item.is-active .n {
  background: var(--primary, #2563eb);
  color: #fff;
}

.rail-item.is-done {
  color: var(--ink, #18263b);
  cursor: pointer;
}

.rail-item.is-done:hover {
  background: var(--primary-soft, #eaf1fd);
}

.rail-item.is-done .n {
  background: var(--green, #16856a);
  color: #fff;
}

.rail-item.is-locked {
  opacity: 0.55;
  cursor: not-allowed;
}

.rail-body {
  flex: 1;
  min-width: 0;
  padding: 2px 4px 14px 16px;
}

/* ===== 向导字段：全宽 + 可见 label ===== */
.wizard-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 14px;
}

.wizard-field__label {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink, #18263b);
}

.wizard-field input {
  width: 100%;
  min-height: 34px;
  padding: 7px 10px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 3px;
  background: #fff;
  font: inherit;
  font-size: 13px;
  color: var(--ink, #18263b);
}

.wizard-field input:focus {
  outline: 0;
  border-color: var(--primary, #2563eb);
  box-shadow: 0 0 0 2px rgb(37 99 235 / 12%);
}

/* ===== 选项卡片 ===== */
.pick-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.pick-item {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #fff;
  text-align: left;
}

.pick-item:hover {
  border-color: var(--primary, #2563eb);
}

.pick-item.is-sel {
  border-color: var(--primary, #2563eb);
  background: var(--primary-soft, #eaf1fd);
}

.ava {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  overflow: hidden;
  display: grid;
  place-items: center;
  color: #fff;
  font-weight: 600;
  font-size: 14px;
  background: var(--primary, #2563eb);
  flex: none;
}

.ava img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.meta {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.meta b {
  font-size: 13px;
}

.meta .sub {
  color: var(--muted, #78869a);
  font-size: 12px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pick-check {
  margin-left: auto;
  color: var(--primary, #2563eb);
  opacity: 0;
}

.product-card .pick-check {
  position: absolute;
  top: 8px;
  right: 8px;
  margin: 0;
}

.pick-item.is-sel .pick-check {
  opacity: 1;
}

/* ===== 商品卡片（已选商品展示） ===== */
.product-grid {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

/* 左图右规格的横向卡片 */
.product-card {
  position: relative;
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #fff;
  text-align: left;
}

.product-card:hover {
  border-color: var(--primary, #2563eb);
}

.product-card.is-sel {
  border-color: var(--primary, #2563eb);
  background: var(--primary-soft, #eaf1fd);
}

.product-card .thumb {
  width: 72px;
  height: 72px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 4px;
  overflow: hidden;
  background: #f2f5f9;
  color: var(--muted, #78869a);
}

.product-card .thumb-empty {
  font-size: 12px;
}

.product-card .thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.product-card .cardbody {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  flex: 1;
  padding-right: 18px;
}

.product-card .cardbody b {
  font-size: 13px;
  overflow: visible;

  white-space: normal;
  word-break: break-word;
}

/* 右侧规格标签 */
.spec-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
}

.spec-chip {
  max-width: 100%;
  padding: 1px 7px;
  border-radius: 10px;
  background: #f0f4f9;
  color: var(--muted, #78869a);
  font-size: 11px;
  overflow: visible;

  white-space: normal;
  word-break: break-word;
}

.product-card .card-foot {
  display: flex;
  align-items: baseline;
  gap: 8px;
}

.product-card .price {
  color: var(--red, #dc2638);
  font-weight: 600;
}

.product-card .sub {
  color: var(--muted, #78869a);
  font-size: 12px;
}

/* ===== 规格行 ===== */
.spec-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  margin-bottom: 6px;
  cursor: pointer;
}

.spec-row.is-sel {
  border-color: var(--primary, #2563eb);
  background: var(--primary-soft, #eaf1fd);
}

.spec-row .spec-text {
  display: flex;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.spec-row em {
  font-style: normal;
  color: var(--red, #dc2638);
  font-weight: 600;
}

.spec-row em.muted {
  color: var(--muted, #78869a);
  font-weight: 400;
}

/* ===== 支付方式选择（步骤 5） ===== */
.pay-group {
  margin-bottom: 16px;
}

.pay-group__title {
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--muted, #78869a);
}

.pay-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 8px;
}

.pay-card {
  position: relative;
  display: flex;
  align-items: center;
  min-height: 44px;
  padding: 10px 12px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #fff;
  text-align: left;
  font-size: 13px;
  color: var(--ink, #18263b);
}

.pay-card:hover {
  border-color: var(--primary, #2563eb);
}

.pay-card.is-sel {
  border-color: var(--primary, #2563eb);
  background: var(--primary-soft, #eaf1fd);
  font-weight: 600;
  color: var(--primary, #2563eb);
}

.pay-card .pay-name {
  min-width: 0;
  overflow-wrap: anywhere;
}

.pay-card .pick-check {
  margin-left: auto;
  padding-left: 6px;
}

.pay-card.is-sel .pick-check {
  opacity: 1;
}

/* ===== 迭代04 M02：明细添加面板与已选明细 ===== */
.add-panel {
  margin-top: 14px;
  padding: 12px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #f8fafc;
}

.add-panel__head {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-bottom: 10px;
}

.add-panel__qty {
  display: flex;
  align-items: flex-end;
  gap: 8px;
  margin-top: 10px;
}

.add-panel__qty input {
  width: 90px;
  min-height: 32px;
  padding: 5px 8px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 3px;
  font: inherit;
  font-size: 13px;
}

.item-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.item-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 90px 64px 90px auto;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 6px;
  background: #fff;
}

.item-main {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.item-main b {
  font-size: 13px;
  overflow-wrap: anywhere;
}

.item-price,
.item-sub {
  font-size: 13px;
  color: var(--ink, #18263b);
  text-align: right;
  white-space: nowrap;
}

.item-sub {
  font-weight: 600;
}

.item-qty,
.item-qty-text {
  width: 64px;
  min-height: 30px;
  padding: 4px 6px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 3px;
  font: inherit;
  font-size: 13px;
  text-align: center;
}

.item-qty-text {
  display: inline-block;
  border: 0;
  background: transparent;
}

.item-hint {
  grid-column: 1 / -1;
  color: var(--red, #dc2638);
  font-size: 12px;
}

.item-total {
  padding: 6px 10px;
  text-align: right;
  color: var(--muted, #78869a);
  font-size: 13px;
}

.item-total b {
  color: var(--ink, #18263b);
  font-size: 14px;
}

/* ===== 底部已选摘要栏 + 上一步/下一步 ===== */
.wizard-foot {
  display: flex;
  flex: 1;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-width: 0;
}

.foot-sum {
  flex: 1;
  min-width: 0;
  color: var(--muted, #78869a);
  font-size: 12px;
  overflow: visible;

  white-space: normal;
  word-break: break-word;
}

.foot-actions {
  display: flex;
  gap: 8px;
  flex: none;
}
</style>
