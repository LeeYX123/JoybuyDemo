<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import ImageUploader from '@/components/ImageUploader.vue'
import AppPager from '@/components/AppPager.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { useStaffAuth } from '@/composables/useStaffAuth'
import { apiRequest } from '@/lib/api'
import { formatDisplayTime } from '@/lib/timeDisplay'

// ┄┄ 聊天图片输入区（X2-06 6.2 / A2-08）：本页自包含，不依赖 src/lib 的归属文件 ┄┄
const CHAT_API_BASE = import.meta.env.VITE_API_BASE_URL || '/api/v1/admin'
const CHAT_IMAGE_MAX_COUNT = 9
const CHAT_IMAGE_MAX_MB = 10
const CHAT_IMAGE_ACCEPT = 'image/jpeg,image/png,image/webp'
const CHAT_IMAGE_FORMAT_HINT = 'JPG / PNG / WebP，单张不超过 10MB，单条最多 9 张'
const CHAT_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp']

const { session: staffSession } = useStaffAuth()

// 超限 / 超格式统一文案（与 S2-12 / C2-06 同一套规则）。
function chatImageRejectReason(file, currentCount) {
  if (!file) return '无法读取该图片。'
  if (!CHAT_IMAGE_TYPES.includes(String(file.type || '').toLowerCase())) {
    return `${file.name}：只支持 JPG / PNG / WebP 格式`
  }
  if (file.size > CHAT_IMAGE_MAX_MB * 1024 * 1024) {
    return `${file.name}：图片不能超过 ${CHAT_IMAGE_MAX_MB}MB`
  }
  if (currentCount >= CHAT_IMAGE_MAX_COUNT) return `单条消息最多 ${CHAT_IMAGE_MAX_COUNT} 张图片`
  return ''
}

function isChatPurposeError(error) {
  return (
    error?.code === 'UPLOAD_PURPOSE_INVALID' ||
    /用途/.test(error?.message || '') ||
    error?.status === 403
  )
}

// 要显示上传进度，这里用 XHR（fetch 没有上传进度），同时带 CSRF 与 cookie。
function chatUploadOnce(form, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open('POST', `${CHAT_API_BASE}/media`)
    xhr.withCredentials = true
    xhr.setRequestHeader('Accept', 'application/json')
    const csrf = staffSession.value?.csrf_token || ''
    if (csrf) xhr.setRequestHeader('X-CSRFToken', csrf)
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable || typeof onProgress !== 'function') return
      onProgress(Math.min(99, Math.round((event.loaded / event.total) * 100)))
    }
    xhr.onload = () => {
      let payload
      try {
        payload = JSON.parse(xhr.responseText)
      } catch {
        payload = null
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        // 后端实际返回 {"media": {"url": ...}}；契约里也允许直接返回 {"url": ...}。
        const url = payload?.media?.url || payload?.url || ''
        if (!url) {
          reject(
            Object.assign(new Error('上传返回缺少图片地址。'), {
              code: 'UPLOAD_BAD_RESPONSE',
              status: xhr.status,
            }),
          )
          return
        }
        resolve(url)
        return
      }
      const error = payload?.error || {}
      reject(
        Object.assign(new Error(error.message || '图片上传失败，请重试。'), {
          code: error.code || 'UPLOAD_FAILED',
          status: xhr.status,
        }),
      )
    }
    xhr.onerror = () =>
      reject(
        Object.assign(new Error('图片上传失败，请检查网络后重试。'), { code: 'NETWORK_ERROR' }),
      )
    xhr.send(form)
  })
}

// purpose 默认 chat；万一后端用途未放开（用途不正确 / 403），降级 review 保证可用。
async function uploadChatImage(file, purpose, fallbackPurpose, onProgress) {
  const send = (target) => {
    const form = new FormData()
    form.append('file', file)
    form.append('purpose', target)
    return chatUploadOnce(form, onProgress)
  }
  try {
    return await send(purpose)
  } catch (error) {
    if (!fallbackPurpose || fallbackPurpose === purpose || !isChatPurposeError(error)) throw error
    return send(fallbackPurpose)
  }
}

let chatImageSeed = 0

// 输入区图片状态机：uploading → done / error；error 可重试，done 才有 URL。
function useChatImageComposer({ purpose = 'chat', fallbackPurpose = 'review' } = {}) {
  const items = reactive([])
  const error = ref('')

  const uploading = computed(() => items.some((item) => item.status === 'uploading'))
  const failed = computed(() => items.filter((item) => item.status === 'error'))
  const done = computed(() => items.filter((item) => item.status === 'done'))

  async function run(item) {
    item.status = 'uploading'
    item.progress = 0
    try {
      item.url = await uploadChatImage(item.file, purpose, fallbackPurpose, (percent) => {
        item.progress = percent
      })
      item.status = 'done'
      item.progress = 100
    } catch (uploadError) {
      item.status = 'error'
      item.errorMessage = uploadError.message
      error.value = `图片上传失败：${uploadError.message}`
    }
  }

  function addFiles(fileList) {
    const files = Array.from(fileList || [])
    if (!files.length) return
    error.value = ''
    const rejections = []
    for (const file of files) {
      const reason = chatImageRejectReason(file, items.length)
      if (reason) {
        rejections.push(reason)
        continue
      }
      chatImageSeed += 1
      const item = {
        id: `chat-image-${chatImageSeed}`,
        name: file.name,
        file,
        preview: URL.createObjectURL(file),
        url: '',
        progress: 0,
        status: 'uploading',
        errorMessage: '',
      }
      items.push(item)
      run(item)
    }
    if (rejections.length) error.value = rejections.join('；')
  }

  function remove(id) {
    const index = items.findIndex((item) => item.id === id)
    if (index < 0) return
    const [removed] = items.splice(index, 1)
    if (removed?.preview) URL.revokeObjectURL(removed.preview)
  }

  function retry(id) {
    const item = items.find((entry) => entry.id === id)
    if (!item || item.status === 'uploading') return
    error.value = ''
    run(item)
  }

  function onDrop(event) {
    const files = event?.dataTransfer?.files
    if (files?.length) addFiles(files)
  }

  // 只有真带文件时才接管粘贴，普通文本粘贴不受影响。
  function onPaste(event) {
    const files = event?.clipboardData?.files
    if (!files?.length) return
    event.preventDefault()
    addFiles(files)
  }

  // 发送前收敛：先丢掉失败项（不阻塞文字），仍在上传则由调用方提示稍候。
  function prepare() {
    for (const item of [...failed.value]) remove(item.id)
    return { urls: done.value.map((item) => item.url).filter(Boolean), uploading: uploading.value }
  }

  function reset() {
    for (const item of items) {
      if (item.preview) URL.revokeObjectURL(item.preview)
    }
    items.splice(0, items.length)
    error.value = ''
  }

  return { items, error, uploading, failed, done, addFiles, remove, retry, onDrop, onPaste, prepare, reset }
}

// 消息体里的图片数组 → 气泡/缩略图渲染用的 URL 列表。
function messageImages(message) {
  const list = Array.isArray(message?.images) ? message.images : []
  return list.map((url) => String(url || '').trim()).filter(Boolean)
}

const TABS = [
  { key: '', label: '全部记录' },
  { key: 'NORMAL', label: '普通通知' },
  { key: 'REVIEW', label: '商品好评' },
]

const state = reactive({
  kind: '',
  read: '',
  q: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
})

const detail = ref(null)
const detailLoading = ref(false)
const replyText = ref('')
const replyBusy = ref(false)
const replyError = ref('')

// A2-08：好评通知回复支持发图（规则同 S2-12 / X2-06）。
const composer = useChatImageComposer({ purpose: 'chat', fallbackPurpose: 'review' })

// A2-10 / X2-02：所有图片位统一走图片查看器；客服侧可下载（X2-06 6.4-4）。
const box = reactive({ open: false, images: [], index: 0, downloadable: false })
function openLightbox(images, index = 0, downloadable = false) {
  const list = (Array.isArray(images) ? images : [images])
    .map((url) => String(url || '').trim())
    .filter(Boolean)
  if (!list.length) return
  Object.assign(box, { open: true, images: list, index, downloadable })
}

// A2-09：好评通知详情补齐商品信息（标题/规格/数量/金额/图片），不展示商品 ID。
// 商品规格可能是字符串（历史快照）或对象（SKU specification），统一拍平成可读文本。
function formatSpec(value) {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'string') return value
  if (Array.isArray(value)) {
    const parts = value
      .map((item) => (typeof item === 'string' ? item : item?.value || item?.name || ''))
      .filter(Boolean)
    return parts.length ? parts.join(' / ') : '—'
  }
  if (typeof value === 'object') {
    const parts = Object.entries(value)
      .filter(([, item]) => item !== null && item !== undefined && item !== '')
      .map(([key, item]) => `${key}：${typeof item === 'object' ? JSON.stringify(item) : item}`)
    return parts.length ? parts.join(' / ') : '—'
  }
  return String(value)
}

const productInfo = computed(() => {
  const product = detail.value?.product
  if (!product) return null
  const image = product.image_url || product.image || ''
  const title = product.title || product.name || ''
  // 快照为空对象时不留空壳面板。
  if (!title && !image && product.quantity == null) return null
  return {
    title: title || '—',
    spec: formatSpec(product.specification ?? product.spec ?? product.spec_text),
    quantity: product.quantity ?? '—',
    amount: product.amount ?? product.unit_price ?? '—',
    image,
  }
})

const composeOpen = ref(false)
const composeBusy = ref(false)
const composeError = ref('')
const compose = reactive({
  kind: 'NORMAL',
  target: 'ALL',
  merchantId: '',
  productId: '',
  title: '',
  content: '',
  rating: 5,
  images: '',
})

// 2026-11-28 可搜索下拉框：推送选店铺/店铺订单改为 AppPicker 远程搜索。
function fetchComposeMerchants(q) {
  return apiRequest(`/notifications/merchants?q=${encodeURIComponent(q)}`)
}

// 店铺订单数据源：依赖已选店铺；未选店铺时返回空列表。
async function fetchComposeOrders(q) {
  if (!compose.merchantId) return { items: [] }
  return apiRequest(
    `/notifications/orders?merchant_id=${encodeURIComponent(compose.merchantId)}&q=${encodeURIComponent(q)}`,
  )
}

function onComposeMerchantPicked(option) {
  if (!option) return
  // 换店铺后旧订单选择失效。
  compose.productId = ''
}

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    if (state.kind) params.set('kind', state.kind)
    if (state.read) params.set('read', state.read)
    if (state.q.trim()) params.set('q', state.q.trim())
    const payload = await apiRequest(`/notifications?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

async function openDetail(row) {
  detail.value = null
  detailLoading.value = true
  replyText.value = ''
  replyError.value = ''
  composer.reset()
  try {
    const payload = await apiRequest(`/notifications/${row.id}`)
    detail.value = payload.notification
  } catch (error) {
    state.error = error.message
  } finally {
    detailLoading.value = false
  }
}

async function sendReply() {
  if (!detail.value) return
  const content = replyText.value.trim()
  const prepared = composer.prepare()
  if (!content && !prepared.urls.length) return
  replyError.value = ''
  if (prepared.uploading) {
    replyError.value = '图片还在上传中，请稍候再发送。'
    return
  }
  replyBusy.value = true
  try {
    // 6.4-1：文字 + 多图同一条消息，图片以 URL 数组提交（图片在前、文字在后）。
    await adminWrite(`/notifications/${detail.value.id}/replies`, {
      content,
      images: prepared.urls,
    })
    replyText.value = ''
    composer.reset()
    await openDetail({ id: detail.value.id })
    await load()
  } catch (error) {
    replyError.value = error.message
  } finally {
    replyBusy.value = false
  }
}

// 迭代02：好评推送选【店铺订单】（已完成 + 未评价），AppPicker 按订单号/商品名搜索。
function onComposeOrderPicked(option) {
  if (option && !compose.title) compose.title = '您收到一个商品好评'
}

async function submitCompose() {
  composeBusy.value = true
  composeError.value = ''
  // 下拉框化后保留原必填语义：指定店铺/好评推送必须先选店铺，好评还需选订单。
  if ((compose.kind === 'REVIEW' || compose.target === 'ONE') && !compose.merchantId) {
    composeError.value = '请先选择店铺。'
    composeBusy.value = false
    return
  }
  if (compose.kind === 'REVIEW' && !compose.productId) {
    composeError.value = '请先选择店铺订单。'
    composeBusy.value = false
    return
  }
  try {
    if (compose.kind === 'REVIEW') {
      await adminWrite('/notifications', {
        kind: 'REVIEW',
        merchant_id: compose.merchantId,
        order_id: compose.productId,
        title: compose.title,
        content: compose.content,
        rating: Number(compose.rating),
        images: (Array.isArray(compose.images) ? compose.images.join('\n') : compose.images)
          .split('\n')
          .map((line) => line.trim())
          .filter(Boolean)
          .slice(0, 5),
      })
    } else {
      await adminWrite('/notifications', {
        kind: 'NORMAL',
        target: compose.target,
        merchant_id: compose.target === 'ONE' ? compose.merchantId : undefined,
        title: compose.title,
        content: compose.content,
      })
    }
    composeOpen.value = false
    Object.assign(compose, {
      kind: 'NORMAL',
      target: 'ALL',
      merchantId: '',
      productId: '',
      title: '',
      content: '',
      rating: 5,
      images: '',
    })
    await load(true)
  } catch (error) {
    composeError.value = error.message
  } finally {
    composeBusy.value = false
  }
}

// G-01：时间显示统一走 lib/datetime（locale = 当前界面语言），解析失败原样透传。
function formatTime(value) {
  return formatDisplayTime(value)
}

function selectTab(key) {
  state.kind = key
  load(true)
}

function resetFilters() {
  state.q = ''
  state.read = ''
  state.kind = ''
  load(true)
}

function goPage(page) {
  state.page = page
  load()
}

function closeDetail() {
  detail.value = null
  detailLoading.value = false
  composer.reset()
}

// X2-03：无数据 / 筛选无结果 / 加载失败三态分明，加载中不显示空态。
const hasFilters = computed(() => Boolean(state.kind || state.read || state.q.trim()))
const emptyVariant = computed(() => {
  if (state.error) return 'error'
  return hasFilters.value ? 'filtered' : 'empty'
})
const emptyTitle = computed(() => (emptyVariant.value === 'empty' ? '还没有推送过通知。' : ''))

function onEmptyAction() {
  if (emptyVariant.value === 'error') {
    load(true)
    return
  }
  resetFilters()
}

onMounted(load)
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>平台通知推送</h1>
        <p>推送普通通知或指定店铺的商品好评，并可与商家在同一记录里多轮回复。</p>
      </div>
      <div class="page-intro__actions">
        <button type="button" class="btn btn--primary" @click="composeOpen = true">新建推送</button>
      </div>
    </div>

    <div class="panel">
      <div class="tabs">
        <button
          v-for="tab in TABS"
          :key="tab.key"
          type="button"
          :class="{ 'is-active': state.kind === tab.key }"
          @click="selectTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="toolbar">
        <select v-model="state.read" @change="load(true)">
          <option value="">全部阅读状态</option>
          <option value="0">未读</option>
          <option value="1">已读</option>
        </select>
        <input
          v-model="state.q"
          type="search"
          placeholder="标题 / 正文 / 店铺"
          @keyup.enter="load(true)"
        />
        <button type="button" class="btn" @click="load(true)">查询</button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <p v-if="state.error" class="notice notice--error" style="margin: 0 20px 14px">
        {{ state.error }}
      </p>

      <div class="data-table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>类型</th>
              <th>标题</th>
              <th>接收店铺</th>
              <th>阅读</th>
              <th>回复</th>
              <th>发送时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in state.items" :key="row.id">
              <td>
                <span class="tag" :class="row.kind === 'REVIEW' ? 'tag--info' : 'tag--gray'">
                  {{ row.kind === 'REVIEW' ? '商品好评' : '普通通知' }}
                </span>
              </td>
              <td>
                <b>{{ row.title }}</b>
                <!-- 2026-11-27 去截断：通知正文完整展示（不再只取前 40 字）。 -->
                <span class="cell-sub">{{ row.content }}</span>
              </td>
              <td>{{ row.merchant.name }}</td>
              <td>
                <span class="tag" :class="row.read ? 'tag--ok' : 'tag--warn'">
                  {{ row.read ? '已读' : '未读' }}
                </span>
              </td>
              <td class="num">{{ row.reply_count }}</td>
              <td>{{ formatTime(row.created_at) }}</td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(row)">
                    详情 / 回复
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.loading && state.items.length === 0">
              <td colspan="7">
                <EmptyState
                  :variant="emptyVariant"
                  :title="emptyTitle"
                  @action="onEmptyAction"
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
      :title="detail ? detail.title : '通知详情'"
      wide
      @close="closeDetail"
    >
      <p v-if="detailLoading" class="inline-loading">加载中…</p>
      <template v-if="detail">
        <dl class="detail-grid">
          <div>
            <dt>类型</dt>
            <dd>{{ detail.kind === 'REVIEW' ? '商品好评' : '普通通知' }}</dd>
          </div>
          <div>
            <dt>接收店铺</dt>
            <dd>{{ detail.merchant.name }}</dd>
          </div>
          <div>
            <dt>阅读状态</dt>
            <dd>{{ detail.read ? '已读' : '未读' }}</dd>
          </div>
          <div>
            <dt>发送时间</dt>
            <dd>{{ formatTime(detail.created_at) }}</dd>
          </div>
        </dl>

        <!-- A2-09 / S2-10：好评通知只展示商品标题、规格、数量、金额、图片；不展示商品 ID。 -->
        <div v-if="productInfo" class="panel" style="margin-bottom: 16px">
          <div class="panel__body notification-product">
            <img
              v-if="productInfo.image"
              :src="productInfo.image"
              alt="商品图片"
              class="thumb thumb--lg notification-product__img"
              @click="openLightbox([productInfo.image], 0, true)"
            />
            <div>
              <b>{{ productInfo.title }}</b>
              <div class="cell-sub">规格：{{ productInfo.spec }}</div>
              <div class="cell-sub">
                数量 {{ productInfo.quantity }} · 金额 {{ productInfo.amount }}
              </div>
            </div>
          </div>
        </div>

        <h3 class="section-title">通知正文</h3>
        <p style="white-space: pre-wrap">{{ detail.content || '（无正文）' }}</p>

        <template v-if="detail.kind === 'REVIEW'">
          <h3 class="section-title">评价内容</h3>
          <p>
            <span class="tag tag--warn">{{ '★'.repeat(detail.rating || 5) }}</span>
          </p>
          <p style="white-space: pre-wrap">{{ detail.content }}</p>
          <div v-if="detail.images?.length" class="thumb-row">
            <img
              v-for="(url, index) in detail.images"
              :key="url"
              :src="url"
              alt="评价图片"
              class="thumb thumb--lg thumb--clickable"
              @click="openLightbox(detail.images, index, true)"
            />
          </div>
        </template>

        <h3 class="section-title">对话记录</h3>
        <ol v-if="detail.replies?.length" class="timeline">
          <li
            v-for="reply in detail.replies"
            :key="reply.id"
            :class="reply.role === 'PLATFORM' ? 'is-current' : 'is-done'"
          >
            <div class="timeline__title">
              {{ reply.role === 'PLATFORM' ? '平台' : '商家' }} · {{ reply.author || '—' }}
            </div>
            <div class="timeline__time">{{ formatTime(reply.created_at) }}</div>
            <!-- A2-08：已发送的回复图片以缩略图展示，可点击放大（X2-02）。 -->
            <div v-if="messageImages(reply).length" class="thumb-row" style="margin-top: 6px">
              <img
                v-for="(url, index) in messageImages(reply)"
                :key="url"
                :src="url"
                alt="回复图片"
                class="thumb thumb--lg thumb--clickable"
                @click="openLightbox(messageImages(reply), index, true)"
              />
            </div>
            <p v-if="reply.content" style="margin: 6px 0 0; font-size: 12px">
              {{ reply.content }}
            </p>
          </li>
        </ol>
        <EmptyState v-else compact title="商家还没有回复。" />
      </template>

      <template v-if="detail" #footer>
        <!-- A2-08 / X2-06：文字 + 图片同一条消息（图片在前、文字在后）。 -->
        <div class="reply-box" @dragover.prevent @drop.prevent="composer.onDrop" @paste="composer.onPaste">
          <ul v-if="composer.items.length" class="reply-attachments">
            <li v-for="item in composer.items" :key="item.id" class="reply-attachment">
              <img :src="item.preview" :alt="item.name" />
              <span v-if="item.status === 'uploading'" class="reply-attachment__mask">
                {{ item.progress }}%
              </span>
              <button
                v-else-if="item.status === 'error'"
                type="button"
                class="reply-attachment__mask reply-attachment__mask--error"
                :title="item.errorMessage"
                @click="composer.retry(item.id)"
              >
                失败，重试
              </button>
              <button
                type="button"
                class="reply-attachment__remove"
                aria-label="移除图片"
                @click="composer.remove(item.id)"
              >
                ×
              </button>
            </li>
          </ul>
          <p v-if="composer.error.value" class="notice notice--error reply-box__error">
            {{ composer.error.value }}
          </p>
          <p v-if="replyError" class="notice notice--error reply-box__error">{{ replyError }}</p>
          <div class="reply-box__row">
            <input
              v-model="replyText"
              type="text"
              maxlength="1000"
              placeholder="输入平台回复，最多 1000 字"
              class="reply-box__input"
            />
            <label class="btn reply-box__upload" :title="CHAT_IMAGE_FORMAT_HINT">
              <input
                type="file"
                :accept="CHAT_IMAGE_ACCEPT"
                multiple
                hidden
                @change="
                  composer.addFiles($event.target.files);
                  $event.target.value = ''
                "
              />
              添加图片
            </label>
            <button
              type="button"
              class="btn btn--primary"
              :disabled="replyBusy || (!replyText.trim() && !composer.items.length)"
              @click="sendReply"
            >
              发送回复
            </button>
          </div>
          <p class="reply-box__hint">
            {{ CHAT_IMAGE_FORMAT_HINT }}；可点击选择、拖拽或直接粘贴截图。
            （{{ composer.items.length }}/{{ CHAT_IMAGE_MAX_COUNT }}）
          </p>
        </div>
      </template>
    </AppDrawer>

    <AppModal
      v-if="composeOpen"
      title="新建推送"
      confirm-text="发送"
      :busy="composeBusy"
      @cancel="composeOpen = false"
      @confirm="submitCompose"
    >
      <p v-if="composeError" class="notice notice--error">{{ composeError }}</p>

      <div class="form-grid">
        <div class="field">
          <label for="compose-kind">类型</label>
          <select id="compose-kind" v-model="compose.kind">
            <option value="NORMAL">普通通知</option>
            <option value="REVIEW">商品好评</option>
          </select>
        </div>
        <div v-if="compose.kind === 'NORMAL'" class="field">
          <label for="compose-target">接收范围</label>
          <select id="compose-target" v-model="compose.target">
            <option value="ALL">全部接单商家</option>
            <option value="ONE">指定店铺</option>
          </select>
        </div>
      </div>

      <div
        v-if="compose.kind === 'REVIEW' || compose.target === 'ONE'"
        class="field"
        style="margin-top: 12px"
      >
        <label for="compose-merchant">店铺（输入名称或编号搜索）</label>
        <AppPicker
          v-model="compose.merchantId"
          input-id="compose-merchant"
          :fetcher="fetchComposeMerchants"
          placeholder="输入店铺名称或编号"
          @change="onComposeMerchantPicked"
        />
      </div>

      <div v-if="compose.kind === 'REVIEW'" class="field" style="margin-top: 12px">
        <label for="compose-order">店铺订单（已完成且未评价，可按订单号/商品搜索）</label>
        <AppPicker
          v-model="compose.productId"
          input-id="compose-order"
          :fetcher="fetchComposeOrders"
          :placeholder="compose.merchantId ? '输入订单号或商品名搜索' : '请先选择店铺'"
          :option-label="(option) => `${option.order_no} · ${option.product}`"
          :option-meta="(option) => `${option.buyer} · $ ${option.amount}`"
          @change="onComposeOrderPicked"
        />
        <span class="field__hint"
          >只能推送该店已完成且未评价的订单；星级默认五星，可另选；图片最多 5 张。</span
        >
      </div>

      <div class="field" style="margin-top: 12px">
        <label for="compose-title">标题</label>
        <input id="compose-title" v-model="compose.title" type="text" maxlength="200" />
      </div>
      <div class="field" style="margin-top: 12px">
        <label for="compose-content">{{
          compose.kind === 'REVIEW' ? '评论内容' : '通知正文'
        }}</label>
        <textarea id="compose-content" v-model="compose.content" rows="3" />
      </div>

      <div v-if="compose.kind === 'REVIEW'" class="form-grid" style="margin-top: 12px">
        <div class="field">
          <label for="compose-rating">星级</label>
          <select id="compose-rating" v-model="compose.rating">
            <option v-for="value in [5, 4, 3, 2, 1]" :key="value" :value="value">
              {{ value }} 星
            </option>
          </select>
        </div>
      </div>
      <div v-if="compose.kind === 'REVIEW'" class="field" style="margin-top: 12px">
        <ImageUploader
          v-model="compose.images"
          purpose="review"
          multiple
          :max="5"
          :max-size-mb="1"
          label="评论图片"
        />
      </div>
    </AppModal>

    <!-- A2-10 / X2-02：统一图片查看器（点击放大 / 滚轮缩放 / 拖拽 / Esc）。 -->
    <ImageLightbox
      v-if="box.open"
      :images="box.images"
      :start-index="box.index"
      :downloadable="box.downloadable"
      @close="box.open = false"
    />
  </section>
</template>

<style scoped>
.notification-product {
  display: flex;
  gap: 12px;
  align-items: center;
}

.notification-product__img {
  cursor: zoom-in;
}

.thumb--clickable {
  cursor: zoom-in;
}

/* 回复框：图片预览 + 文字同一行发送 */
.reply-box {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.reply-box__row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.reply-box__input {
  flex: 1;
  min-height: 33px;
  padding: 7px 10px;
  border: 1px solid #d7e0ec;
  border-radius: 3px;
}

.reply-box__upload {
  white-space: nowrap;
  cursor: pointer;
}

.reply-box__hint {
  margin: 0;
  color: var(--muted, #78869a);
  font-size: 11px;
}

.reply-box__error {
  margin: 0;
}

.reply-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.reply-attachment {
  position: relative;
  width: 56px;
  height: 56px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 4px;
  overflow: hidden;
  background: #f4f7fb;
}

.reply-attachment img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.reply-attachment__mask {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  background: rgb(12 24 43 / 62%);
  color: #fff;
  font-size: 11px;
  border: none;
}

.reply-attachment__mask--error {
  cursor: pointer;
  background: rgb(176 42 42 / 76%);
}

.reply-attachment__remove {
  position: absolute;
  top: 0;
  right: 0;
  width: 18px;
  height: 18px;
  border: none;
  border-radius: 0 0 0 4px;
  background: rgb(12 24 43 / 62%);
  color: #fff;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
}
</style>
