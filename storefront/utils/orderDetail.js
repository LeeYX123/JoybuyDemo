// G-01：节点时间统一走 docs/datetime-format.md 的实现（禁止就地截断）。
import { formatDateTime } from './datetime'

// 订单详情页展示计算（2026-11-29 按设计稿 `商城订单详情-网页版.html` 复刻）。
//
// 只做纯函数：状态文案 / 支付方式人话 / 三节点进度。抽出来是为了能单测，
// 页面里只负责渲染（与 utils/display.js 的分层口径一致）。
//
// 三态口径与列表页、后端 `_order_state` 完全同源：TO_SHIP / SHIPPED / COMPLETED
// （未付款、取消单沿用后端原值，仅在三态兜底里显示为「待发货」）。


/** 状态码 → 文案 key（含未付款 / 历史取消单的兜底）。 */
export const ORDER_STATE_LABEL_KEYS = {
  TO_SHIP: 'orders.statusToShip',
  SHIPPED: 'orders.statusShipped',
  COMPLETED: 'orders.statusCompleted',
  PAID: 'orders.statusPaid',
  PENDING_PAYMENT: 'orders.statusPendingPayment',
}

/** 状态码 → 状态说明（设计稿 hero 区标题下的一行小字）。 */
const ORDER_STATE_NOTE_KEYS = {
  TO_SHIP: 'orders.statusNoteToShip',
  SHIPPED: 'orders.statusNoteShipped',
  COMPLETED: 'orders.statusNoteCompleted',
  PENDING_PAYMENT: 'orders.statusNotePendingPayment',
}

/** 三节点进度（设计稿固定三格）。 */
const STEP_LABEL_KEYS = ['orders.statusToShip', 'orders.statusShipped', 'orders.statusCompleted']

export function orderStateOf(order) {
  const value = String(order?.state || order?.status || '')
    .trim()
    .toUpperCase()
  return value || 'TO_SHIP'
}

export function orderStatusLabelKey(order) {
  return ORDER_STATE_LABEL_KEYS[orderStateOf(order)] || ORDER_STATE_LABEL_KEYS.TO_SHIP
}

export function orderStatusNoteKey(order) {
  return ORDER_STATE_NOTE_KEYS[orderStateOf(order)] || ORDER_STATE_NOTE_KEYS.TO_SHIP
}

// 支付方式：后端存的是 `Order.PAYMENT_METHODS` 枚举码（BALANCE / VISA / GOOGLE_PAY…），
// 详情页必须显示人话（HANDOFF 2026-11-29「支付方式真实值」）。品牌名不翻译，
// 少数需要本地化的（余额 / 银行卡 / 银联）走 i18n key。
const PAYMENT_LABEL_KEYS = {
  BALANCE: 'checkout.balancePay',
  CARD: 'orders.payCard',
  UNIONPAY: 'orders.payUnionPay',
}

const PAYMENT_LABEL_LITERALS = {
  VISA: 'Visa',
  MASTERCARD: 'Mastercard',
  AMEX: 'American Express',
  MAESTRO: 'Maestro',
  JCB: 'JCB',
  DISCOVER: 'Discover',
  DINERS: 'Diners Club',
  GOOGLE_PAY: 'Google Pay',
  APPLE_PAY: 'Apple Pay',
  PAYPAL: 'PayPal',
  KLARNA: 'Klarna',
  REVOLUT_PAY: 'Revolut Pay',
  NEW_PAY: 'New Pay',
  WECHAT_PAY: 'WeChat Pay',
}

export function paymentMethodLabel(code, t) {
  const key = String(code || '')
    .trim()
    .toUpperCase()
  if (!key) return ''
  if (PAYMENT_LABEL_KEYS[key]) return t(PAYMENT_LABEL_KEYS[key])
  return PAYMENT_LABEL_LITERALS[key] || key
}

function shipmentRows(order) {
  return (Array.isArray(order?.shipments) ? order.shipments : []).filter(Boolean)
}

function earliest(values) {
  const usable = values
    .filter(Boolean)
    .map((value) => String(value))
    .sort()
  return usable[0] || ''
}

function latest(values) {
  const usable = values
    .filter(Boolean)
    .map((value) => String(value))
    .sort()
  return usable.length ? usable[usable.length - 1] : ''
}

/**
 * 三个节点的状态与时间。
 *
 * - 只有 current 节点带时间（设计稿只给当前节点加 `<time>`）；
 * - 待发货取付款时间，已发货取最早发货时间，已完成取最晚签收时间；
 *   `shipments` 缺失时留空，页面就不渲染 `<time>`。
 */
export function buildOrderSteps(order, t) {
  const state = orderStateOf(order)
  const currentIndex = state === 'COMPLETED' ? 2 : state === 'SHIPPED' ? 1 : 0
  const rows = shipmentRows(order)
  const times = [
    order?.paid_at || order?.created_at || '',
    earliest(rows.map((row) => row.shipped_at)),
    latest(rows.map((row) => row.delivered_at)),
  ]

  return STEP_LABEL_KEYS.map((key, index) => ({
    key,
    label: t(key),
    state: index < currentIndex ? 'done' : index === currentIndex ? 'current' : 'upcoming',
    at: index === currentIndex ? times[index] || '' : '',
  }))
}

/**
 * 订单节点时间（G-01 全站口径）：`2026-11-30T20:05:29+00:00`
 * → zh `2026-11-30 20:05:29` / en `30/11/2026 20:05:29`。
 *
 * 2026-12-02 修正：原先用紧凑写法 `11-30 20:05`（设计稿状态卡口径），
 * 与 G-01「按界面语言区分格式」不一致 —— 页面出现"同一页两套时间格式"，
 * 用户实测指出订单详情的 Shipped 时间没跟着语言变。现统一走 formatDateTime。
 */
export function formatStepTime(value, locale) {
  return formatDateTime(value, locale)
}

/** 商品金额 = Σ 单价 × 数量（按分取整，避免浮点尾差）。 */
export function itemsSubtotal(order) {
  const rows = Array.isArray(order?.items) ? order.items : []
  const cents = rows.reduce((total, item) => {
    const unit = Number(item?.unit_price)
    const quantity = Number(item?.quantity)
    if (!Number.isFinite(unit) || !Number.isFinite(quantity)) return total
    return total + Math.round(unit * 100) * quantity
  }, 0)
  return (cents / 100).toFixed(2)
}
