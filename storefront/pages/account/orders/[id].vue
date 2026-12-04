<script setup>
import { computed, ref } from 'vue'
import { useFetch, useRequestHeaders, useRouter, useRuntimeConfig } from '#imports'

import { useLocale } from '../../../composables/useLocale'
import { useMobileView } from '../../../composables/useMobileView'
import { streetAddressText } from '../../../utils/addressText'
import { formatDateTime } from '../../../utils/datetime'
import { formatDisplayPrice } from '../../../utils/display'
import { orderDisplayNumber } from '../../../utils/orderNumbers'
import {
  buildOrderSteps,
  formatStepTime,
  itemsSubtotal,
  orderStatusLabelKey,
  orderStatusNoteKey,
  paymentMethodLabel,
} from '../../../utils/orderDetail'

// 订单详情（2026-11-29 按设计稿 `商城订单详情-网页版.html` 的详情区域复刻）：
// 标题区（订单号 + 复制 + 下单时间）→ 状态卡（三节点进度 + 确认收货）→
// 左「商品清单」/ 右「收货信息 + 付款明细」。
// 存在未完成商家子单时显示【确认收货】——点击即全部完成并回款商家。
const route = useRoute()
const router = useRouter()
const { t, locale } = useLocale()
const config = useRuntimeConfig()
// ADR 0001: on the m. host the same payload renders the mobile order detail
// (docs/20 §5.2); the desktop template below is untouched.
const { isMobileHost } = useMobileView()

const publicId = computed(() => String(route.params.id || ''))

const detailUrl = computed(() =>
  import.meta.server
    ? `${config.apiBaseInternal}/orders/${publicId.value}`
    : `/api/v1/orders/${publicId.value}`,
)

const { data, status, error, refresh } = await useFetch(detailUrl, {
  key: `buyer-order-${publicId.value}`,
  headers: {
    cookie: useRequestHeaders(['cookie']).cookie || '',
  },
})

const order = computed(() => data.value || null)
const merchantOrders = computed(() =>
  Array.isArray(order.value?.merchant_orders) ? order.value.merchant_orders : [],
)
const allCompleted = computed(
  () => merchantOrders.value.length > 0 && merchantOrders.value.every((m) => m.progress >= 7),
)

// 2026-11-27 全站编号改造：订单详情内嵌 payments / shipments（后端阶段 2 已直出
// public_id），这里只做展示，不截断——JYPAY/JYLOG + 日期 + 6 位必须整号可见。
const paymentNumbers = computed(() =>
  (Array.isArray(order.value?.payments) ? order.value.payments : [])
    .map((payment) => String(payment.public_id || ''))
    .filter(Boolean),
)
const shipmentNumbers = computed(() =>
  (Array.isArray(order.value?.shipments) ? order.value.shipments : [])
    .map((shipment) => String(shipment.public_id || ''))
    .filter(Boolean),
)

// X2-01（2026-12-01）：详情页展示**子订单号**（多子单按逗号并列），父单号只用于
// 路由与接口关联，不出现在界面上；缺子单号的老 payload 退回父单号。
const orderNumber = computed(() => orderDisplayNumber(order.value))
// G-01：下单时间按界面语言重排（含秒），字符串截断一律不再就地写。
const placedAt = computed(() => formatDateTime(order.value?.created_at, locale.value))

const statusLabel = computed(() => t(orderStatusLabelKey(order.value)))
const statusNote = computed(() => t(orderStatusNoteKey(order.value)))
const steps = computed(() => buildOrderSteps(order.value, t))

const subtotal = computed(() => formatDisplayPrice(itemsSubtotal(order.value)))
const amountPaid = computed(() => formatDisplayPrice(order.value?.total))
const payMethod = computed(() => paymentMethodLabel(order.value?.payment_method, t))

// 状态卡的【确认收货】：已付款且还有未完成子单（与列表口径一致）。
const showConfirm = computed(() => !allCompleted.value && order.value?.status === 'PAID')

// 2026-12-05 用户口径（三端统一）：收货地址只展示 line1（line2 仅保存不展示，
// line1 为空才回退），不再拼城市/郡/邮编（city / county / postcode）。姓名与
// 电话在模板里单独展示。历史订单的结构化快照同样有 line1/line2，因此走同一
// 路径；只有整串地址、没有结构化字段时（本接口目前不下发）不在这里拆分，
// 避免误删真实地址。
const addressLines = computed(() => {
  const shipping = order.value?.shipping_address
  if (!shipping) return []
  const place = streetAddressText(shipping)
  return place ? [place] : []
})

// 设计稿的【复制】：优先剪贴板；不可用时退化为选中订单号（与设计稿同款兜底）。
const numberEl = ref(null)
const copyFeedback = ref('')
let copyTimer = null

async function copyOrderNumber() {
  if (!orderNumber.value) return
  try {
    await navigator.clipboard.writeText(orderNumber.value)
    copyFeedback.value = t('orders.copied')
  } catch {
    const node = numberEl.value
    if (node && typeof window !== 'undefined') {
      const selection = window.getSelection()
      const range = document.createRange()
      range.selectNodeContents(node)
      selection?.removeAllRanges()
      selection?.addRange(range)
    }
    copyFeedback.value = t('orders.copySelected')
  }
  if (copyTimer) clearTimeout(copyTimer)
  copyTimer = setTimeout(() => {
    copyFeedback.value = ''
  }, 2400)
}

const confirming = ref(false)
const confirmError = ref('')

async function confirmReceipt() {
  confirming.value = true
  confirmError.value = ''
  try {
    const session = await $fetch(
      import.meta.server
        ? `${config.apiBaseInternal}/auth/buyer/session`
        : '/api/v1/auth/buyer/session',
      { credentials: 'include' },
    )
    const response = await $fetch(`/api/v1/orders/${publicId.value}/confirm-receipt`, {
      method: 'POST',
      headers: { 'X-CSRFToken': session?.csrf_token || '' },
      credentials: 'include',
      ignoreResponseError: true,
    })
    if (response?.error) {
      confirmError.value = response.error.message || 'Could not confirm the receipt.'
    } else {
      await refresh()
    }
  } catch (err) {
    confirmError.value = err?.message || 'Could not confirm the receipt.'
  } finally {
    confirming.value = false
  }
}

// 设计稿用原生 <dialog>：点【确认收货】先弹二次确认，点遮罩/Esc 不触发任何请求。
const confirmDialog = ref(null)

function openConfirmDialog() {
  confirmError.value = ''
  const node = confirmDialog.value
  if (node?.showModal) node.showModal()
  else confirmReceipt()
}

function cancelConfirmDialog() {
  confirmDialog.value?.close('cancel')
}

function submitConfirmDialog() {
  confirmDialog.value?.close('confirmed')
}

function onConfirmDialogClosed() {
  if (confirmDialog.value?.returnValue !== 'confirmed') return
  confirmReceipt()
}

// Mobile detail view model (docs/20 §5.2): status card / address / items /
// amounts / payment method; confirm-receipt flags reuse the desktop logic.
const mobileOrder = computed(() => {
  if (!order.value) return null
  const shipping = order.value.shipping_address
  return {
    // X2-01：手机端标题同样只展示子订单号。
    number: orderDisplayNumber(order.value),
    statusLabel: statusLabel.value,
    placedAt: formatDateTime(order.value.created_at, locale.value),
    paymentMethod: order.value.payment_method || '',
    total: formatDisplayPrice(order.value.total),
    // C-03：手机端地址同样去掉结尾两位国家码（如 `, GB`）。
    // 2026-12-05：只展示 line1（line2 仅保存不展示，line1 为空才回退），
    // 不再拼城市/郡/邮编。
    address: shipping
      ? [shipping.full_name, streetAddressText(shipping)].filter(Boolean).join(' · ')
      : '',
    items: (Array.isArray(order.value.items) ? order.value.items : []).map((item) => ({
      title: item.title,
      qty: item.quantity,
      price: formatDisplayPrice(item.unit_price),
      image: item.image_path || '',
    })),
    showConfirm: !allCompleted.value && order.value.status === 'PAID',
    completed: allCompleted.value,
    paymentNumbers: paymentNumbers.value,
    shipmentNumbers: shipmentNumbers.value,
  }
})

useHead(() => ({
  title: order.value ? `${t('orders.orderNumber')} #${orderNumber.value}` : t('orders.orderNumber'),
}))
</script>

<template>
  <!-- ADR 0001: mobile host renders the docs/20 §5.2 mobile order detail;
       the desktop template below is untouched. -->
  <MobileOrderDetail
    v-if="isMobileHost"
    :loading="status === 'pending'"
    :not-found="Boolean(error)"
    :order="mobileOrder"
    :confirming="confirming"
    @back="router.back()"
    @confirm="confirmReceipt"
  />
  <AppContainer v-else>
    <section class="order" aria-labelledby="order-title">
      <NuxtLink to="/account/orders" class="order__back">{{ t('orders.backToOrders') }}</NuxtLink>

      <p v-if="status === 'pending'" class="order__hint">{{ t('common.loading') }}</p>
      <p v-else-if="error" class="order__hint">{{ t('order.notFound') }}</p>

      <template v-else-if="order">
        <!-- 标题区：订单号 + 复制 + 下单时间 -->
        <div class="order__heading">
          <h1 id="order-title">{{ t('orders.detailTitle') }}</h1>
          <div class="order__meta">
            <p class="order__meta-line">
              {{ t('orders.orderNoLabel') }}
              <span ref="numberEl" class="order__number">{{ orderNumber }}</span>
              <button type="button" class="order__copy" @click="copyOrderNumber">
                {{ t('orders.copy') }}
              </button>
              <span class="order__copy-feedback" role="status">{{ copyFeedback }}</span>
            </p>
            <p class="order__muted">
              {{ t('orders.placedAt') }}
              <time :datetime="order.created_at || ''">{{ placedAt }}</time>
            </p>
          </div>
        </div>

        <!-- 状态卡：当前状态 + 说明 + 确认收货 + 三节点进度 -->
        <section class="order-hero" aria-labelledby="order-status">
          <div class="order-hero__top">
            <div>
              <h2 id="order-status">{{ statusLabel }}</h2>
              <p class="order__muted">{{ statusNote }}</p>
            </div>
            <button
              v-if="showConfirm"
              type="button"
              class="order-button order-button--primary"
              :disabled="confirming"
              @click="openConfirmDialog"
            >
              {{ confirming ? t('order.confirming') : t('order.confirmReceipt') }}
            </button>
          </div>
          <p v-if="confirmError" class="order__error" role="alert">{{ confirmError }}</p>
          <ol class="order-steps" :aria-label="t('orders.progressAria')">
            <li
              v-for="step in steps"
              :key="step.key"
              :class="`order-steps__item order-steps__item--${step.state}`"
              :aria-current="step.state === 'current' ? 'step' : undefined"
            >
              {{ step.label }}
              <time v-if="step.state === 'current' && step.at" :datetime="step.at">
                {{ formatStepTime(step.at, locale) }}
              </time>
            </li>
          </ol>
        </section>

        <div class="order-layout">
          <div class="order-stack">
            <section class="order-panel">
              <h2>{{ t('orders.itemsTitle') }}</h2>
              <div v-for="(item, index) in order.items" :key="index" class="order-item">
                <img
                  v-if="item.image_path"
                  class="order-item__thumb"
                  :src="item.image_path"
                  :alt="item.title"
                  loading="lazy"
                />
                <span v-else class="order-item__thumb order-item__thumb--empty" aria-hidden="true">
                  <svg viewBox="0 0 24 24" width="22" height="22">
                    <path
                      d="M12 2 3 7v10l9 5 9-5V7l-9-5Zm0 2.3L18.6 8 12 11.7 5.4 8 12 4.3ZM5 9.7l6 3.3v6.4l-6-3.3V9.7Zm8 9.7V13l6-3.3v6.4l-6 3.3Z"
                      fill="currentColor"
                    />
                  </svg>
                </span>
                <div class="order-item__body">
                  <strong>{{ item.title }}</strong>
                </div>
                <div class="order-item__money">
                  <strong>{{ formatDisplayPrice(item.unit_price) }}</strong>
                  <span class="order__muted">× {{ item.quantity }}</span>
                </div>
              </div>
            </section>
          </div>

          <aside class="order-stack" :aria-label="t('orders.receivingTitle')">
            <section v-if="addressLines.length" class="order-panel order-address">
              <h2>{{ t('orders.receivingTitle') }}</h2>
              <p class="order-address__person">
                <strong>{{ order.shipping_address.full_name }}</strong>
                <span v-if="order.shipping_address.phone" class="order__muted">{{
                  order.shipping_address.phone
                }}</span>
              </p>
              <p class="order__muted">{{ addressLines.join(' · ') }}</p>
            </section>

            <section class="order-panel">
              <h2>{{ t('orders.paymentTitle') }}</h2>
              <dl class="order-facts">
                <div>
                  <dt>{{ t('orders.itemsSubtotal') }}</dt>
                  <dd class="order-facts__money">{{ subtotal }}</dd>
                </div>
                <div v-if="payMethod">
                  <dt>{{ t('orders.payment') }}</dt>
                  <dd>{{ payMethod }}</dd>
                </div>
                <div v-for="number in paymentNumbers" :key="number">
                  <dt>{{ t('orders.paymentNumber') }}</dt>
                  <dd class="order-facts__reference">{{ number }}</dd>
                </div>
                <div v-for="number in shipmentNumbers" :key="number">
                  <dt>{{ t('orders.shipmentNumber') }}</dt>
                  <dd class="order-facts__reference">{{ number }}</dd>
                </div>
                <div class="order-facts__total">
                  <dt>{{ t('orders.amountPaid') }}</dt>
                  <dd class="order-facts__money">{{ amountPaid }}</dd>
                </div>
              </dl>
            </section>
          </aside>
        </div>
      </template>
    </section>

    <!-- 二次确认（设计稿原生 dialog）：Esc / 取消都不发请求。 -->
    <dialog
      ref="confirmDialog"
      class="order-dialog"
      aria-labelledby="order-confirm-title"
      @close="onConfirmDialogClosed"
    >
      <h2 id="order-confirm-title">{{ t('order.confirmReceipt') }}</h2>
      <p class="order__muted">{{ t('orders.confirmNote') }}</p>
      <div class="order-dialog__actions">
        <button type="button" class="order-button" autofocus @click="cancelConfirmDialog">
          {{ t('orders.dialogCancel') }}
        </button>
        <button
          type="button"
          class="order-button order-button--primary"
          @click="submitConfirmDialog"
        >
          {{ t('order.confirmReceipt') }}
        </button>
      </div>
    </dialog>
  </AppContainer>
</template>

<style scoped>
/* 设计稿详情区域：1120px 内容宽，居中；15px 正文。 */
.order {
  width: 100%;
  max-width: 70rem; /* 1120px */
  margin-inline: auto;
  margin-block: var(--space-8) var(--space-12);
  font-size: 0.9375rem;
  line-height: 1.6;
  color: var(--colour-text);
}

.order__back {
  display: inline-block;
  margin-bottom: var(--space-4);
  color: var(--colour-muted);
  font-size: var(--font-size-sm);
  text-decoration: none;
}

.order__back:hover {
  color: var(--colour-accent);
}

.order__hint {
  color: var(--colour-muted);
}

.order__error {
  margin-top: var(--space-3);
  color: var(--colour-error);
}

.order__muted {
  color: var(--colour-muted);
  font-size: var(--font-size-md);
}

/* ---- 标题区 ---- */
.order__heading {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  justify-content: space-between;
  gap: var(--space-3);
  margin-bottom: var(--space-5);
}

.order__heading h1 {
  margin: 0;
  font-size: var(--font-size-3xl);
  line-height: var(--line-height-tight);
}

.order__meta {
  display: grid;
  gap: 2px;
  color: var(--colour-muted);
  font-size: var(--font-size-md);
}

.order__meta-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-2);
}

.order__number {
  font-variant-numeric: tabular-nums;
}

.order__copy {
  min-height: 36px;
  padding: 4px 10px;
  border: 1px solid var(--colour-border);
  border-radius: 7px;
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-sm);
  cursor: pointer;
}

.order__copy:hover {
  background: var(--colour-accent-soft);
}

.order__copy:focus-visible {
  outline: 2px solid var(--colour-accent);
  outline-offset: 3px;
}

.order__copy-feedback {
  color: var(--colour-success);
  font-size: var(--font-size-sm);
}

/* ---- 状态卡 ---- */
.order-hero {
  margin-bottom: var(--space-5);
  padding: 24px 28px;
  border: 1px solid var(--colour-border);
  border-top: 3px solid var(--colour-accent);
  border-radius: 12px;
  background: var(--colour-surface);
}

.order-hero__top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-4);
}

.order-hero h2 {
  margin: 0 0 2px;
  font-size: var(--font-size-2xl);
  line-height: var(--line-height-normal);
}

/* ---- 三节点进度 ---- */
.order-steps {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  margin: 22px 0 0;
  padding: 0;
  list-style: none;
}

.order-steps__item {
  position: relative;
  min-width: 0;
  padding: 22px 5px 0 0;
  color: var(--colour-muted);
  font-size: var(--font-size-md);
}

.order-steps__item::before {
  position: absolute;
  top: 5px;
  left: 0;
  z-index: 1;
  width: 11px;
  height: 11px;
  border-radius: 50%;
  background: var(--colour-border);
  content: '';
}

.order-steps__item:not(:last-child)::after {
  position: absolute;
  top: 9px;
  right: 0;
  left: 0;
  height: 2px;
  background: var(--colour-border);
  content: '';
}

/* 已完成节点：圆点与「到下一节点」的连线都变品牌色。
   连线规则必须带上 :not(:last-child) —— 否则被上面的具体度更高的
   `.order-steps__item:not(:last-child)::after`（灰线）压掉。 */
.order-steps__item--done::before,
.order-steps__item--current::before,
.order-steps__item--done:not(:last-child)::after {
  background: var(--colour-accent);
}

.order-steps__item--current {
  color: var(--colour-accent);
  font-weight: var(--font-weight-bold);
}

.order-steps__item--current::before {
  box-shadow: 0 0 0 4px var(--colour-accent-soft);
}

.order-steps__item time {
  display: block;
  color: var(--colour-muted);
  font-size: var(--font-size-xs);
  font-weight: var(--font-weight-regular);
}

/* ---- 两栏布局 ---- */
.order-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(275px, 335px);
  align-items: start;
  gap: var(--space-5);
}

.order-stack {
  display: grid;
  gap: var(--space-5);
}

.order-panel {
  padding: 20px 22px;
  border: 1px solid var(--colour-border);
  border-radius: 10px;
  background: var(--colour-surface);
}

.order-panel h2 {
  margin: 0 0 14px;
  font-size: 1.125rem;
}

/* ---- 商品清单 ---- */
.order-item {
  display: grid;
  grid-template-columns: 60px minmax(0, 1fr) auto;
  gap: 14px;
  align-items: center;
  padding: 12px 0;
  border-top: 1px solid var(--colour-border);
}

.order-item:last-child {
  padding-bottom: 0;
}

.order-item__thumb {
  display: grid;
  width: 58px;
  height: 58px;
  place-items: center;
  border-radius: 7px;
  background: var(--colour-surface-muted);
  color: var(--colour-border-strong);
  object-fit: cover;
}

.order-item__body strong {
  display: block;
  font-weight: var(--font-weight-semibold);
  overflow-wrap: anywhere;
}

.order-item__money {
  display: grid;
  justify-items: end;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.order-item__money strong {
  display: block;
}

/* ---- 收货信息 ---- */
.order-address {
  overflow-wrap: anywhere;
}

/* 姓名与电话之间的空隙用 gap 给，避免模板换行被 Vue 压成 0 间距。 */
.order-address__person {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-2);
}

.order-address p + p {
  margin-top: 5px;
}

/* ---- 付款明细 ---- */
.order-facts > div {
  display: flex;
  justify-content: space-between;
  gap: var(--space-3);
  padding: 5px 0;
}

.order-facts dt {
  flex-shrink: 0;
  color: var(--colour-muted);
}

.order-facts dd {
  margin: 0;
  text-align: right;
}

.order-facts__money {
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.order-facts__reference {
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}

.order-facts__total {
  align-items: center;
  margin-top: 10px;
  padding-top: 12px;
  border-top: 1px solid var(--colour-border);
}

.order-facts__total dd {
  color: var(--colour-accent);
  font-size: var(--font-size-2xl);
  font-weight: var(--font-weight-bold);
}

/* ---- 按钮（设计稿：7px 圆角矩形，非全站胶囊） ---- */
.order-button {
  min-height: 44px;
  padding: 8px 14px;
  border: 1px solid var(--colour-border);
  border-radius: 7px;
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  cursor: pointer;
}

.order-button:hover:not(:disabled) {
  background: var(--colour-accent-soft);
}

.order-button:focus-visible {
  outline: 2px solid var(--colour-accent);
  outline-offset: 3px;
}

.order-button:disabled {
  cursor: progress;
  opacity: 0.6;
}

.order-button--primary {
  border-color: var(--colour-accent);
  background: var(--colour-accent);
  color: var(--colour-white);
  font-weight: var(--font-weight-semibold);
}

.order-button--primary:hover:not(:disabled) {
  background: var(--colour-accent-dark);
}

/* ---- 二次确认弹窗 ---- */
.order-dialog {
  width: min(410px, calc(100% - 32px));
  padding: 24px;
  border: 1px solid var(--colour-border);
  border-radius: 12px;
  background: var(--colour-surface);
  color: var(--colour-text);
}

.order-dialog::backdrop {
  background: rgb(25 30 43 / 44%);
}

.order-dialog h2 {
  margin: 0;
  font-size: 1.125rem;
}

.order-dialog p {
  margin: 10px 0 18px;
}

.order-dialog__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-2);
}

@media (max-width: 47.99rem) {
  .order-layout {
    grid-template-columns: 1fr;
  }

  .order-hero,
  .order-panel {
    padding: var(--space-4);
  }
}

@media (max-width: 23.125rem) {
  .order-steps__item time {
    display: none;
  }

  .order-item {
    grid-template-columns: 45px minmax(0, 1fr) auto;
    gap: var(--space-2);
  }

  .order-item__thumb {
    width: 42px;
    height: 48px;
  }
}
</style>
