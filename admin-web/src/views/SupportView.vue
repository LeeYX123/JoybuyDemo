<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'

import AppModal from '@/components/AppModal.vue'
import AppPager from '@/components/AppPager.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { useStaffAuth } from '@/composables/useStaffAuth'
import { apiRequest } from '@/lib/api'

// ┄┄ 聊天图片输入区（X2-06 6.2）：本页自包含，不依赖 src/lib 的归属文件 ┄┄
const CHAT_API_BASE = import.meta.env.VITE_API_BASE_URL || '/api/v1/admin'
const CHAT_IMAGE_MAX_COUNT = 9
const CHAT_IMAGE_MAX_MB = 10
const CHAT_IMAGE_ACCEPT = 'image/jpeg,image/png,image/webp'
const CHAT_IMAGE_FORMAT_HINT = 'JPG / PNG / WebP，单张不超过 10MB，单条最多 9 张'
const CHAT_IMAGE_TYPES = ['image/jpeg', 'image/png', 'image/webp']

const { session: staffSession } = useStaffAuth()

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

// 要显示上传进度，用 XHR（fetch 无上传进度），同时带 CSRF 与 cookie。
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

// purpose 默认 chat；后端用途未放开（用途不正确 / 403）时降级 review。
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

  return {
    items,
    error,
    uploading,
    failed,
    done,
    addFiles,
    remove,
    retry,
    onDrop,
    onPaste,
    prepare,
    reset,
  }
}

function messageImages(message) {
  const list = Array.isArray(message?.images) ? message.images : []
  return list.map((url) => String(url || '').trim()).filter(Boolean)
}

const TABS = [
  { key: '', label: '全部会话' },
  { key: 'PENDING', label: '待回复' },
  { key: 'PROCESSING', label: '处理中' },
  { key: 'RESOLVED', label: '已解决' },
]

// 需求 21（批次 Y）：客服中心两条并列的来信线——商家来信（原有
// SupportConversation 逻辑不动）+ 买家咨询（SupportChatThread，全站【客服】）。
const GROUP_TABS = [
  { key: 'merchant', label: '商家来信' },
  { key: 'buyer', label: '买家咨询' },
]

const group = ref('merchant')

const state = reactive({
  state: '',
  kind: '',
  q: '',
  items: [],
  loading: false,
  error: '',
})

const current = ref(null)
const currentLoading = ref(false)
const replyText = ref('')
const replyBusy = ref(false)
const replyError = ref('')

// X2-06：客服工作台两处回复框（会话回复 / 工单详情回复）都支持发图，规则统一。
const merchantComposer = useChatImageComposer({ purpose: 'chat', fallbackPurpose: 'review' })
const buyerComposer = useChatImageComposer({ purpose: 'chat', fallbackPurpose: 'review' })

// A2-10 / X2-02：图片统一查看器；客服侧可下载（6.4-4）。
const box = reactive({ open: false, images: [], index: 0, downloadable: true })
function openLightbox(images, index = 0) {
  const list = (Array.isArray(images) ? images : [images])
    .map((url) => String(url || '').trim())
    .filter(Boolean)
  if (!list.length) return
  Object.assign(box, { open: true, images: list, index })
}

// 买家咨询：分页列表 + 手动/5s 轮询刷新的会话详情。
const buyerList = reactive({
  items: [],
  page: 1,
  pageSize: 20,
  total: 0,
  hasNext: false,
  loading: false,
  error: '',
})
const buyerCurrent = ref(null)
const buyerCurrentLoading = ref(false)
const buyerReply = ref('')
const buyerBusy = ref(false)
const buyerReplyError = ref('')

let pollTimer = null
let pollInFlight = false

const groupCounts = computed(() => ({
  merchant: state.items.length,
  buyer: buyerList.total,
}))

const createOpen = ref(false)
const createBusy = ref(false)
const createError = ref('')
const createForm = reactive({ merchantId: '' })

// 2026-11-28 可搜索下拉框：发起会话选店铺改为 AppPicker 远程搜索。
function fetchSupportMerchants(q) {
  return apiRequest(`/notifications/merchants?q=${encodeURIComponent(q)}`)
}

async function load() {
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page_size: '50' })
    if (state.state) params.set('state', state.state)
    if (state.kind) params.set('kind', state.kind)
    if (state.q.trim()) params.set('q', state.q.trim())
    const payload = await apiRequest(`/support/conversations?${params}`)
    state.items = payload.items
    if (!current.value && payload.items.length) await openConversation(payload.items[0])
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

async function openConversation(row) {
  currentLoading.value = true
  try {
    const payload = await apiRequest(`/support/conversations/${row.id}`)
    current.value = payload.conversation
    replyText.value = ''
    replyError.value = ''
    merchantComposer.reset()
    await load()
  } catch (error) {
    state.error = error.message
  } finally {
    currentLoading.value = false
  }
}

async function sendReply() {
  if (!current.value) return
  const text = replyText.value.trim()
  const prepared = merchantComposer.prepare()
  if (!text && !prepared.urls.length) return
  replyError.value = ''
  if (prepared.uploading) {
    replyError.value = '图片还在上传中，请稍候再发送。'
    return
  }
  replyBusy.value = true
  try {
    await adminWrite(`/support/conversations/${current.value.id}`, {
      action: 'reply',
      text,
      images: prepared.urls,
    })
    replyText.value = ''
    merchantComposer.reset()
    await openConversation({ id: current.value.id })
  } catch (error) {
    replyError.value = error.message
  } finally {
    replyBusy.value = false
  }
}

async function resolve() {
  if (!current.value) return
  try {
    await adminWrite(`/support/conversations/${current.value.id}`, { action: 'resolve' })
    await openConversation({ id: current.value.id })
  } catch (error) {
    state.error = error.message
  }
}

async function submitCreate() {
  createBusy.value = true
  createError.value = ''
  if (!createForm.merchantId) {
    createError.value = '请先选择一个店铺。'
    createBusy.value = false
    return
  }
  try {
    const payload = await adminWrite('/support/conversations', {
      merchant_id: createForm.merchantId,
    })
    createOpen.value = false
    current.value = payload.conversation
    await load()
  } catch (error) {
    createError.value = error.message
  } finally {
    createBusy.value = false
  }
}

function formatTime(value) {
  return value ? value.replace('T', ' ').slice(5, 16) : '—'
}

// ---------------------------------------------------------------- 买家咨询
// 列表：GET /support-chat/threads（买家昵称 / 摘要 / 未读 / 时间）。
// 详情：GET /support-chat/threads/<uuid>/messages（打开即清零客服未读）。
// 回复：POST 同路径 body={body}。
// 刷新策略：5s 轮询（列表 + 当前打开的会话）；切到其它分组、页面隐藏或
// 组件卸载即停。手动「刷新」按钮同样可用。
const BUYER_POLL_MS = 5000

async function loadBuyerThreads(page = buyerList.page) {
  buyerList.loading = true
  buyerList.error = ''
  try {
    const params = new URLSearchParams({
      page: String(page),
      page_size: String(buyerList.pageSize),
    })
    const payload = await apiRequest(`/support-chat/threads?${params}`)
    buyerList.items = payload.items || []
    buyerList.page = payload.page || page
    buyerList.pageSize = payload.page_size || buyerList.pageSize
    buyerList.total = payload.total || 0
    buyerList.hasNext = Boolean(payload.has_next)
  } catch (error) {
    buyerList.error = error.message
  } finally {
    buyerList.loading = false
  }
}

async function openBuyerThread(row) {
  buyerCurrentLoading.value = true
  buyerList.error = ''
  buyerReplyError.value = ''
  buyerComposer.reset()
  try {
    const payload = await apiRequest(`/support-chat/threads/${row.id}/messages`)
    buyerCurrent.value = {
      id: row.id,
      buyer: payload.thread?.buyer || row.buyer,
      status: payload.thread?.status || row.status,
      messages: payload.messages || [],
    }
    buyerReply.value = ''
    // 打开会话后服务端已清零未读，本地同步掉角标（不重新整页拉取）。
    const local = buyerList.items.find((item) => item.id === row.id)
    if (local) local.unread = 0
  } catch (error) {
    buyerList.error = error.message
  } finally {
    buyerCurrentLoading.value = false
  }
}

async function sendBuyerReply() {
  if (!buyerCurrent.value) return
  const text = buyerReply.value.trim()
  const prepared = buyerComposer.prepare()
  if (!text && !prepared.urls.length) return
  buyerReplyError.value = ''
  if (prepared.uploading) {
    buyerReplyError.value = '图片还在上传中，请稍候再发送。'
    return
  }
  buyerBusy.value = true
  buyerList.error = ''
  try {
    // 6.4：文字 + 多图同一条消息；图片 URL 数组随消息体提交。
    const payload = await adminWrite(`/support-chat/threads/${buyerCurrent.value.id}/messages`, {
      body: text,
      images: prepared.urls,
    })
    buyerCurrent.value.messages.push(payload.message)
    const local = buyerList.items.find((item) => item.id === buyerCurrent.value.id)
    if (local) {
      local.last_message = prepared.urls.length
        ? `［图片${prepared.urls.length > 1 ? ` ×${prepared.urls.length}` : ''}］${text ? ` ${text}` : ''}`
        : payload.message.body
      local.last_message_kind = payload.message.sender_kind
      local.last_message_at = payload.message.created_at
      local.unread = 0
    }
    buyerReply.value = ''
    buyerComposer.reset()
  } catch (error) {
    buyerReplyError.value = error.message
  } finally {
    buyerBusy.value = false
  }
}

// 轮询：只在「买家咨询」分组且页面可见时执行；当前打开的会话按最后一条
// 消息 id 判断是否需要替换，避免无谓重渲染/滚动跳动。
async function pollBuyer() {
  if (group.value !== 'buyer' || pollInFlight) return
  if (typeof document !== 'undefined' && document.hidden) return
  pollInFlight = true
  try {
    const params = new URLSearchParams({
      page: String(buyerList.page),
      page_size: String(buyerList.pageSize),
    })
    const payload = await apiRequest(`/support-chat/threads?${params}`)
    const activeId = buyerCurrent.value?.id || ''
    buyerList.items = (payload.items || []).map((item) => {
      const unread = item.id === activeId ? 0 : item.unread
      return { ...item, unread }
    })
    buyerList.total = payload.total || 0
    buyerList.hasNext = Boolean(payload.has_next)
    if (!activeId) return
    const detail = await apiRequest(`/support-chat/threads/${activeId}/messages`)
    const incoming = detail.messages || []
    const previous = buyerCurrent.value.messages || []
    if (
      incoming.length !== previous.length ||
      incoming[incoming.length - 1]?.id !== previous[previous.length - 1]?.id
    ) {
      buyerCurrent.value.messages = incoming
    }
  } catch {
    // 轮询失败静默，手动刷新可重试。
  } finally {
    pollInFlight = false
  }
}

function selectGroup(key) {
  if (group.value === key) return
  group.value = key
  state.error = ''
  buyerList.error = ''
  if (key === 'buyer') {
    buyerCurrent.value = null
    buyerReply.value = ''
    loadBuyerThreads(1)
  } else {
    load()
  }
}

function goBuyerPage(page) {
  loadBuyerThreads(page)
}

function selectBuyerThread(row) {
  openBuyerThread(row)
}

// X2-03：筛选后无结果与真的没有数据要区分开。
const merchantHasFilters = computed(() => Boolean(state.state || state.kind || state.q.trim()))

function resetMerchantFilters() {
  state.state = ''
  state.kind = ''
  state.q = ''
  load()
}

function statusLabel(status) {
  return status === 'CLOSED' ? '已关闭' : '进行中'
}

onMounted(() => {
  load()
  pollTimer = setInterval(pollBuyer, BUYER_POLL_MS)
})

onBeforeUnmount(() => {
  if (pollTimer) clearInterval(pollTimer)
  pollTimer = null
})
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>客服中心</h1>
        <p>
          接待商家来信并跟进充值、保证金、解封等问题；买家经全站【客服】发来的咨询在「买家咨询」中单独列出，两者不混在一起。
        </p>
      </div>
      <div v-if="group === 'merchant'" class="page-intro__actions">
        <button type="button" class="btn btn--primary" @click="createOpen = true">
          发起客服会话
        </button>
      </div>
    </div>

    <div class="tabs">
      <button
        v-for="tab in GROUP_TABS"
        :key="tab.key"
        type="button"
        :class="{ 'is-active': group === tab.key }"
        @click="selectGroup(tab.key)"
      >
        {{ tab.label }}
        <span class="support-tab-count">{{ groupCounts[tab.key] ?? 0 }}</span>
      </button>
    </div>

    <p
      v-if="group === 'merchant' && state.error"
      class="notice notice--error"
      style="margin-bottom: 14px"
    >
      {{ state.error }}
    </p>

    <p
      v-if="group === 'buyer' && buyerList.error"
      class="notice notice--error"
      style="margin-bottom: 14px"
    >
      {{ buyerList.error }}
    </p>

    <div v-if="group === 'merchant'" class="support-layout">
      <div class="panel support-list">
        <div class="support-filter">
          <select v-model="state.state" @change="load">
            <option v-for="tab in TABS" :key="tab.key" :value="tab.key">{{ tab.label }}</option>
          </select>
          <select v-model="state.kind" @change="load">
            <option value="">全部类型</option>
            <option value="PLATFORM_SUPPORT">平台客服</option>
            <option value="BUYER">买家咨询</option>
          </select>
          <input v-model="state.q" type="search" placeholder="商家名称" @keyup.enter="load" />
        </div>
        <ul class="conversation-list">
          <li
            v-for="row in state.items"
            :key="row.id"
            :class="{ active: current?.id === row.id }"
            @click="openConversation(row)"
          >
            <div class="conversation-item">
              <div>
                <b>{{ row.merchant.name }}</b>
                <span class="cell-sub">
                  {{ row.kind === 'PLATFORM_SUPPORT' ? '平台客服' : '买家咨询' }} ·
                  {{
                    row.state === 'PENDING'
                      ? '待回复'
                      : row.state === 'PROCESSING'
                        ? '处理中'
                        : '已解决'
                  }}
                </span>
              </div>
              <div class="conversation-meta">
                <span>{{ formatTime(row.last_message_at) }}</span>
                <span v-if="row.unread" class="tag tag--warn">{{ row.unread }}</span>
              </div>
            </div>
            <p class="conversation-preview">{{ row.last_message || '（暂无消息）' }}</p>
          </li>
          <li v-if="!state.loading && state.items.length === 0" class="support-empty">
            <EmptyState
              :variant="state.error ? 'error' : merchantHasFilters ? 'filtered' : 'empty'"
              :title="merchantHasFilters || state.error ? '' : '暂无会话。'"
              @action="merchantHasFilters ? resetMerchantFilters() : load()"
            />
          </li>
        </ul>
      </div>

      <div class="panel support-chat">
        <p v-if="currentLoading" class="inline-loading">加载中…</p>
        <template v-else-if="current">
          <div class="panel__head">
            <h2>{{ current.merchant.name }}</h2>
            <div class="panel__actions">
              <span class="tag" :class="current.state === 'RESOLVED' ? 'tag--ok' : 'tag--warn'">
                {{
                  current.state === 'RESOLVED'
                    ? '已解决'
                    : current.state === 'PENDING'
                      ? '待回复'
                      : '处理中'
                }}
              </span>
              <button
                type="button"
                class="btn btn--sm"
                :disabled="current.state === 'RESOLVED'"
                @click="resolve"
              >
                标记已解决
              </button>
            </div>
          </div>

          <div v-if="current.product" class="support-product">
            <img
              v-if="current.product.image"
              :src="current.product.image"
              alt="咨询来源商品"
              class="thumb thumb--clickable"
              @click="openLightbox([current.product.image])"
            />
            <div>
              <b>{{ current.product.name }}</b>
              <span class="cell-sub">咨询来源商品 · {{ current.product.id }}</span>
            </div>
          </div>

          <div class="chat-body">
            <div
              v-for="message in current.messages"
              :key="message.id"
              class="chat-bubble"
              :class="message.sender === 'PLATFORM' ? 'mine' : ''"
            >
              <!-- X2-06 6.2-5：图片在气泡内等比缩放，点击进大图，多图可左右切换。 -->
              <div v-if="messageImages(message).length" class="chat-images">
                <img
                  v-for="(url, index) in messageImages(message)"
                  :key="url"
                  :src="url"
                  alt="聊天图片"
                  class="chat-image"
                  @click="openLightbox(messageImages(message), index)"
                />
              </div>
              <div v-if="message.text" class="chat-text">{{ message.text }}</div>
              <div class="chat-time">
                {{
                  message.sender === 'PLATFORM'
                    ? '平台'
                    : message.sender === 'MERCHANT'
                      ? '商家'
                      : '买家'
                }}
                · {{ message.author || '—' }} · {{ formatTime(message.created_at) }}
              </div>
            </div>
            <EmptyState v-if="!current.messages.length" compact title="还没有消息。" />
          </div>

          <div
            class="chat-input"
            @dragover.prevent
            @drop.prevent="merchantComposer.onDrop"
            @paste="merchantComposer.onPaste"
          >
            <div class="chat-composer">
              <ul v-if="merchantComposer.items.length" class="chat-attachments">
                <li v-for="item in merchantComposer.items" :key="item.id" class="chat-attachment">
                  <img :src="item.preview" :alt="item.name" />
                  <span v-if="item.status === 'uploading'" class="chat-attachment__mask">
                    {{ item.progress }}%
                  </span>
                  <button
                    v-else-if="item.status === 'error'"
                    type="button"
                    class="chat-attachment__mask chat-attachment__mask--error"
                    :title="item.errorMessage"
                    @click="merchantComposer.retry(item.id)"
                  >
                    重试
                  </button>
                  <button
                    type="button"
                    class="chat-attachment__remove"
                    aria-label="移除图片"
                    @click="merchantComposer.remove(item.id)"
                  >
                    ×
                  </button>
                </li>
              </ul>
              <p v-if="merchantComposer.error.value" class="notice notice--error chat-composer__error">
                {{ merchantComposer.error.value }}
              </p>
              <p v-if="replyError" class="notice notice--error chat-composer__error">
                {{ replyError }}
              </p>
              <div class="chat-composer__row">
                <input
                  v-model="replyText"
                  type="text"
                  placeholder="输入回复内容，按 Enter 或点击发送"
                  @keyup.enter="sendReply"
                />
                <label class="btn chat-composer__upload" :title="CHAT_IMAGE_FORMAT_HINT">
                  <input
                    type="file"
                    :accept="CHAT_IMAGE_ACCEPT"
                    multiple
                    hidden
                    @change="
                      merchantComposer.addFiles($event.target.files);
                      $event.target.value = ''
                    "
                  />
                  添加图片
                </label>
                <button
                  type="button"
                  class="btn btn--primary"
                  :disabled="replyBusy || (!replyText.trim() && !merchantComposer.items.length)"
                  @click="sendReply"
                >
                  发送
                </button>
              </div>
              <p class="chat-composer__hint">
                {{ CHAT_IMAGE_FORMAT_HINT }}；可点击选择、拖拽或粘贴截图（{{
                  merchantComposer.items.length
                }}/{{ CHAT_IMAGE_MAX_COUNT }}）
              </p>
            </div>
          </div>
        </template>
        <EmptyState v-else title="从左侧选择一个会话。" />
      </div>
    </div>

    <!-- 买家咨询：全站【客服】入口的买家来信（SupportChatThread）。 -->
    <div v-else class="support-layout">
      <div class="panel support-list">
        <div class="support-filter support-filter--buyer">
          <span>买家经全站【客服】发来的咨询独立成组；打开会话即清零未读。</span>
          <button
            type="button"
            class="btn btn--sm"
            :disabled="buyerList.loading"
            @click="loadBuyerThreads(buyerList.page)"
          >
            {{ buyerList.loading ? '刷新中…' : '刷新（每 5 秒自动）' }}
          </button>
        </div>
        <ul class="conversation-list">
          <li
            v-for="row in buyerList.items"
            :key="row.id"
            :class="{ active: buyerCurrent?.id === row.id }"
            @click="selectBuyerThread(row)"
          >
            <div class="conversation-item">
              <div>
                <b>{{ row.buyer?.display_name || '买家' }}</b>
                <span class="cell-sub">
                  买家咨询 ·
                  {{ row.last_message_kind === 'support' ? '客服已回复' : '等待回复' }} ·
                  {{ statusLabel(row.status) }}
                </span>
              </div>
              <div class="conversation-meta">
                <span>{{ formatTime(row.last_message_at) }}</span>
                <span v-if="row.unread" class="tag tag--warn">{{ row.unread }}</span>
              </div>
            </div>
            <p class="conversation-preview">{{ row.last_message || '（暂无消息）' }}</p>
          </li>
          <li v-if="!buyerList.loading && buyerList.items.length === 0" class="support-empty">
            <EmptyState
              :variant="buyerList.error ? 'error' : 'empty'"
              :title="buyerList.error ? '' : '还没有买家咨询。'"
              @action="loadBuyerThreads(1)"
            />
          </li>
        </ul>
        <AppPager
          :page="buyerList.page"
          :page-size="buyerList.pageSize"
          :total="buyerList.total"
          :has-next="buyerList.hasNext"
          @change="goBuyerPage"
        />
      </div>

      <div class="panel support-chat">
        <p v-if="buyerCurrentLoading" class="inline-loading">加载中…</p>
        <template v-else-if="buyerCurrent">
          <div class="panel__head">
            <h2>{{ buyerCurrent.buyer?.display_name || '买家' }}</h2>
            <div class="panel__actions">
              <span class="tag tag--ok">{{ statusLabel(buyerCurrent.status) }}</span>
              <span v-if="buyerCurrent.buyer?.email" class="cell-sub">
                {{ buyerCurrent.buyer.email }}
              </span>
            </div>
          </div>

          <div class="chat-body">
            <div
              v-for="message in buyerCurrent.messages"
              :key="message.id"
              class="chat-bubble"
              :class="message.sender_kind === 'support' ? 'mine' : ''"
            >
              <div v-if="messageImages(message).length" class="chat-images">
                <img
                  v-for="(url, index) in messageImages(message)"
                  :key="url"
                  :src="url"
                  alt="聊天图片"
                  class="chat-image"
                  @click="openLightbox(messageImages(message), index)"
                />
              </div>
              <div v-if="message.body" class="chat-text">{{ message.body }}</div>
              <div class="chat-time">
                {{
                  message.sender_kind === 'support'
                    ? '客服'
                    : buyerCurrent.buyer?.display_name || '买家'
                }}
                · {{ formatTime(message.created_at) }}
              </div>
            </div>
            <EmptyState v-if="!buyerCurrent.messages.length" compact title="还没有消息。" />
          </div>

          <div
            class="chat-input"
            @dragover.prevent
            @drop.prevent="buyerComposer.onDrop"
            @paste="buyerComposer.onPaste"
          >
            <div class="chat-composer">
              <ul v-if="buyerComposer.items.length" class="chat-attachments">
                <li v-for="item in buyerComposer.items" :key="item.id" class="chat-attachment">
                  <img :src="item.preview" :alt="item.name" />
                  <span v-if="item.status === 'uploading'" class="chat-attachment__mask">
                    {{ item.progress }}%
                  </span>
                  <button
                    v-else-if="item.status === 'error'"
                    type="button"
                    class="chat-attachment__mask chat-attachment__mask--error"
                    :title="item.errorMessage"
                    @click="buyerComposer.retry(item.id)"
                  >
                    重试
                  </button>
                  <button
                    type="button"
                    class="chat-attachment__remove"
                    aria-label="移除图片"
                    @click="buyerComposer.remove(item.id)"
                  >
                    ×
                  </button>
                </li>
              </ul>
              <p v-if="buyerComposer.error.value" class="notice notice--error chat-composer__error">
                {{ buyerComposer.error.value }}
              </p>
              <p v-if="buyerReplyError" class="notice notice--error chat-composer__error">
                {{ buyerReplyError }}
              </p>
              <div class="chat-composer__row">
                <input
                  v-model="buyerReply"
                  type="text"
                  maxlength="2000"
                  placeholder="回复买家，按 Enter 或点击发送"
                  @keyup.enter="sendBuyerReply"
                />
                <label class="btn chat-composer__upload" :title="CHAT_IMAGE_FORMAT_HINT">
                  <input
                    type="file"
                    :accept="CHAT_IMAGE_ACCEPT"
                    multiple
                    hidden
                    @change="
                      buyerComposer.addFiles($event.target.files);
                      $event.target.value = ''
                    "
                  />
                  添加图片
                </label>
                <button
                  type="button"
                  class="btn btn--primary"
                  :disabled="buyerBusy || (!buyerReply.trim() && !buyerComposer.items.length)"
                  @click="sendBuyerReply"
                >
                  发送
                </button>
              </div>
              <p class="chat-composer__hint">
                {{ CHAT_IMAGE_FORMAT_HINT }}；可点击选择、拖拽或粘贴截图（{{
                  buyerComposer.items.length
                }}/{{ CHAT_IMAGE_MAX_COUNT }}）
              </p>
            </div>
          </div>
        </template>
        <EmptyState v-else title="从左侧选择一个买家会话。" />
      </div>
    </div>

    <AppModal
      v-if="createOpen"
      title="发起客服会话"
      confirm-text="创建"
      :busy="createBusy"
      @cancel="createOpen = false"
      @confirm="submitCreate"
    >
      <p v-if="createError" class="notice notice--error">{{ createError }}</p>
      <div class="field">
        <label for="support-merchant">店铺（输入名称或编号搜索）</label>
        <AppPicker
          v-model="createForm.merchantId"
          input-id="support-merchant"
          :fetcher="fetchSupportMerchants"
          placeholder="输入店铺名称或编号"
        />
        <span class="field__hint">每个商家只有一条平台客服会话，重复创建会直接复用。</span>
      </div>
    </AppModal>

    <!-- A2-10 / X2-02：统一图片查看器（客服侧可下载，X2-06 6.4-4）。 -->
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
.support-layout {
  display: grid;
  gap: 14px;
  grid-template-columns: 320px 1fr;
  align-items: start;
}

.support-list {
  overflow: hidden;
}

.support-tab-count {
  display: inline-block;
  min-width: 18px;
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 9px;
  background: #eef2f8;
  color: #6a7990;
  font-size: 10px;
  line-height: 18px;
  text-align: center;
}

.tabs button.is-active .support-tab-count {
  background: #dfe9fb;
  color: var(--primary);
}

.support-filter {
  display: grid;
  gap: 8px;
  padding: 12px;
  border-bottom: 1px solid var(--panel-subtle-border);
  background: var(--panel-subtle);
}

.support-filter--buyer {
  grid-template-columns: 1fr auto;
  align-items: center;
  color: #6a7990;
  font-size: 11px;
  line-height: 1.5;
}

.support-filter select,
.support-filter input {
  min-height: 32px;
  padding: 6px 10px;
  border: 1px solid #d7e0ec;
  border-radius: 3px;
  background: #ffffff;
  font-size: 12px;
}

.conversation-list {
  margin: 0;
  padding: 0;
  list-style: none;
  max-height: 620px;
  overflow-y: auto;
}

.conversation-list li {
  padding: 12px 14px;
  border-bottom: 1px solid #eef2f7;
  border-left: 3px solid transparent;
  cursor: pointer;
}

.conversation-list li:hover {
  background: #f7f9fc;
}

.conversation-list li.active {
  background: #eaf1fd;
  border-left-color: var(--primary);
}

.conversation-item {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 8px;
  font-size: 12px;
}

.conversation-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  color: #8493a9;
  font-size: 11px;
  white-space: nowrap;
}

.conversation-preview {
  margin: 6px 0 0;
  font-size: 11px;
  color: #8493a9;
  overflow: visible;

  white-space: normal;
  word-break: break-word;
}

.support-chat {
  display: flex;
  flex-direction: column;
  min-height: 480px;
}

.support-product {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 12px 20px 0;
  padding: 10px 12px;
  border: 1px solid var(--panel-subtle-border);
  border-radius: 3px;
  background: var(--panel-subtle);
  font-size: 12px;
}

.chat-body {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px 20px;
  max-height: 460px;
  overflow-y: auto;
}

.chat-bubble {
  align-self: flex-start;
  max-width: 78%;
}

.chat-bubble.mine {
  align-self: flex-end;
}

.chat-text {
  padding: 9px 12px;
  border: 1px solid #e4eaf2;
  border-radius: 4px;
  background: #f7f9fc;
  font-size: 12px;
  line-height: 1.6;
  white-space: pre-wrap;
}

.chat-bubble.mine .chat-text {
  background: #eaf1fd;
  border-color: #d4e1f7;
}

.chat-time {
  margin-top: 3px;
  font-size: 10px;
  color: #8493a9;
}

.chat-bubble.mine .chat-time {
  text-align: right;
}

.chat-input {
  display: flex;
  gap: 8px;
  padding: 12px 20px 16px;
  border-top: 1px solid var(--panel-subtle-border);
}

.chat-input input {
  flex: 1;
  min-height: 33px;
  padding: 7px 10px;
  border: 1px solid #d7e0ec;
  border-radius: 3px;
  font-size: 12px;
}

/* X2-06：气泡内图片 + 输入区待发图片 */
.chat-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 4px;
}

.chat-image {
  max-width: 160px;
  max-height: 160px;
  border: 1px solid #dde5ef;
  border-radius: 4px;
  object-fit: contain;
  background: #fff;
  cursor: zoom-in;
}

.thumb--clickable {
  cursor: zoom-in;
}

.chat-composer {
  flex: 1;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.chat-composer__row {
  display: flex;
  gap: 8px;
  align-items: center;
}

.chat-composer__row input {
  flex: 1;
}

.chat-composer__upload {
  white-space: nowrap;
  cursor: pointer;
}

.chat-composer__hint {
  margin: 0;
  font-size: 11px;
  color: #8493a9;
}

.chat-composer__error {
  margin: 0;
}

.chat-attachments {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.chat-attachment {
  position: relative;
  width: 56px;
  height: 56px;
  border: 1px solid var(--border, #e2e8f0);
  border-radius: 4px;
  overflow: hidden;
  background: #f4f7fb;
}

.chat-attachment img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.chat-attachment__mask {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
  border: none;
  background: rgb(12 24 43 / 62%);
  color: #fff;
  font-size: 11px;
}

.chat-attachment__mask--error {
  cursor: pointer;
  background: rgb(176 42 42 / 76%);
}

.chat-attachment__remove {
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

.support-empty {
  border-bottom: none !important;
  cursor: default !important;
}

@media (max-width: 1000px) {
  .support-layout {
    grid-template-columns: 1fr;
  }
}
</style>
