<script setup>
// 全站【客服】入口（需求 21 / 批次 Y；需求 23.3 / 批次 AB 按真站重做）。
//
// 迭代文档04 C09（2026-11-29）：点右下角【客服】直接进入会话视图 —— 不再有
// 会话列表页（列表 UI/入口/返回按钮一并移除）；打开即对话（头像 + 欢迎语 +
// 三条常见问题 +【发送订单】+ 输入框）。
// 24 小时清空：后端在「距上一条消息 > 24h」时开启新会话（只前推
// SupportChatThread.session_started_at，不删历史；管理端仍可查全量），前端
// GET /messages 只拿到当前会话消息，自然就是空对话区 + 欢迎语。
//
// 真站实测（var/cs_sync_panel_20261123/findings.md C2/C3）：面板 375 宽、
// 80% 高（max 720）、right 84 / bottom 104.5、#F5F6FA 底、8px 圆角、
// #F0F1F2 边框、0 2px 16px rgba(0,0,0,.078)、z-index 1200；header 60px 白底，
// 左【清除】16 / 中【客服】24px700 / 右【×】16。
// 会话内首屏真站未实测（需登录），按需求 23.3 + 用户描述实现（推定）。
//
// 数据仍走买家 ↔ 平台客服接口 /api/v1/account/support-chat/*（批次 X）；
// 保留 5s 轮询（打开面板即启用）、2000 字上限、乐观发送、失败重试、发送中禁用。
//
// 迭代文档05 本轮改动（2026-12-01）：
//   · C2-03 未登录也可联系客服（游客身份）：不再点【客服】就跳登录页；游客请求
//     统一带 `X-Guest-Id`（同设备刷新后会话可续接，且**不并入账号**）。
//   · C2-06 客服对话支持发图：添加图片 / 拖拽 / 粘贴截图，校验与进度见
//     composables/useChatUpload；图片点开走 X2-02 查看器。
//   · C2-10 去掉【发送订单】按钮与弹窗（已发送过的订单文本消息照常展示）。
//   · C2-11 24h 清理：以**服务端时间**判定（utils/chatSession），只清展示不删数据。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useState } from '#imports'

import { useBuyerAuth } from '../composables/useBuyerAuth'
import { useChatUpload } from '../composables/useChatUpload'
import { useChatUnread } from '../composables/useChatUnread'
import { ensureGuestId } from '../composables/useGuestIdentity'
import { useLocale } from '../composables/useLocale'
import { useUiToast } from '../composables/useUiToast'
import { messageImageUrls } from '../utils/chatMedia'
import { filterSupportMessages, resolveServerClock } from '../utils/chatSession'
import { imageSyncChanges, isSessionGone, removedMessages } from '../utils/chatSync'
import { noAutofill } from '../utils/noAutofill'

import ImageLightbox from './chat/ImageLightbox.vue'

const MAX_LENGTH = 2000
const POLL_INTERVAL_MS = 5000
const TITLE_ID = 'support-chat-title'
const INPUT_ID = 'support-chat-input'
const BASE = '/api/v1/account/support-chat'

const { t, localeCode } = useLocale()
const { show: showToast } = useUiToast()
const { isAuthenticated } = useBuyerAuth()
const route = useRoute()

// 2026-12-01 修复：客服回复后右下角【客服】入口要显示未读数红标。
// 数据来自轻量聚合接口（只读、不碰已读状态），与【联系商家】入口共用一份
// 状态与同一个 45s 轮询（见 composables/useChatUnread）。
const { supportBadge, markSupportRead, refresh: refreshUnread } = useChatUnread()

// 开合状态放在 useState：全站唯一实例（布局里只挂一次），登录页【修改密码】
// 弹框的【联系客服】需要直接唤起这一个实例，不能再 new 一个挂件（C03）。
const open = useState('support-chat-open', () => false)
// 文档 04 C09：不再有会话列表，打开面板即直入对话视图。
const threadId = ref('')
const messages = ref([])
const loading = ref(false)
const loadError = ref(false)
const authRequired = ref(false)
const sending = ref(false)
const composeError = ref('')
const draft = ref('')
// 文档07 S-32：会话是否已被 Crisp 侧删除（只提示一次，见 endSession）。
const sessionEnded = ref(false)

// 轮询游标独立于 messages：点【清除】清屏后游标不回退，否则下一轮又会把
// 后端历史拉回来。
const cursor = ref('')

// 迭代05 C2-06：图片附件（校验/进度/重试统一在 composable 里，与商家会话同一套）。
const upload = useChatUpload()
const { attachments, notice: uploadNotice, readyUrls, canAddMore } = upload
const fileInputEl = ref(null)

// X2-02 图片查看器：同一消息内多图可左右切换。
const lightboxOpen = ref(false)
const lightboxImages = ref([])
const lightboxIndex = ref(0)

function openImages(urls, index = 0) {
  lightboxImages.value = urls
  lightboxIndex.value = index
  lightboxOpen.value = true
}

const listEl = ref(null)
const closeButton = ref(null)
const inputEl = ref(null)

// fix6（2026-12-01 问题 1）：会话应停在最新一条（贴底）。
// 「贴底」是用户意图状态：距底 60px 内视为贴底（图片异步加载会撑高内容，容差
// 放宽避免误判）；用户上翻即脱离贴底，之后轮询到新消息不再强行拉回底部。
const listPinned = ref(true)
const PIN_BOTTOM_TOLERANCE_PX = 60

function onListScroll() {
  const el = listEl.value
  if (!el) return
  listPinned.value = el.scrollHeight - el.scrollTop - el.clientHeight <= PIN_BOTTOM_TOLERANCE_PX
}

// C2-06：消息气泡里的图片没有固定占位高，异步加载完成后会撑高消息区——
// 若原本贴底则再贴底一次（用户已上翻时不强拉）。
function onMessageImageLoad() {
  scrollToBottom()
}

let pollTimer = null
let pollInFlight = false

const faqs = computed(() => [t('support.faq1'), t('support.faq2'), t('support.faq3')])

const showFaq = computed(
  () => !messages.value.length && !loading.value && !loadError.value && !authRequired.value,
)

const canClear = computed(() => messages.value.length > 0)

const canSend = computed(
  () =>
    (Boolean(draft.value.trim()) || readyUrls.value.length > 0) &&
    draft.value.trim().length <= MAX_LENGTH &&
    !sending.value &&
    !loading.value &&
    !loadError.value &&
    Boolean(threadId.value),
)

// 游客身份：所有客服请求都带同一个 X-Guest-Id（已登录时后端忽略）。
const guestId = computed(() => ensureGuestId())

function guestHeaders() {
  return guestId.value ? { 'X-Guest-Id': guestId.value } : {}
}

function loginUrl() {
  const next = route.fullPath || '/'
  return `/auth/login?next=${encodeURIComponent(next)}`
}

async function csrfToken() {
  try {
    const session = await $fetch('/api/v1/auth/buyer/session', {
      credentials: 'include',
      ignoreResponseError: true,
    })
    return session?.csrf_token || ''
  } catch {
    return ''
  }
}

async function postJson(path, body) {
  const token = await csrfToken()
  return $fetch(`${BASE}${path}`, {
    method: 'POST',
    body,
    credentials: 'include',
    headers: {
      'X-CSRFToken': token,
      'Content-Type': 'application/json',
      ...guestHeaders(),
    },
    ignoreResponseError: true,
  })
}

// 轮询/对账专用：带回 HTTP 状态码。S-32 后已删会话的详情接口返回 **404**，
// 必须按「该会话已结束」处理（不当通用错误重试、也不弹加载失败）。
async function getJsonWithStatus(path) {
  let httpStatus = 0
  const payload = await $fetch(`${BASE}${path}`, {
    credentials: 'include',
    headers: guestHeaders(),
    ignoreResponseError: true,
    onResponse: (context) => {
      httpStatus = context?.response?.status || 0
    },
  })
  return { payload, httpStatus }
}

function handleAccessError(payload) {
  if (payload?.error?.code === 'BUYER_AUTH_REQUIRED') {
    authRequired.value = true
    stopPolling()
    return true
  }
  return false
}

function makeClientId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `local-${Date.now()}-${Math.random().toString(36).slice(2)}`
}

function serverMessage(raw, clientId = '') {
  return {
    key: `srv-${raw.id}`,
    clientId,
    serverId: raw.id,
    mine: raw.sender_kind === 'buyer',
    body: raw.body || '',
    // C2-06：一条消息可带多图（image_urls），兼容老的单图字段 image_url。
    imageUrls: messageImageUrls(raw),
    created_at: raw.created_at || '',
    pending: false,
    failed: false,
  }
}

function messageIdentity(message) {
  if (message.serverId) return `srv:${message.serverId}`
  return message.clientId ? `cli:${message.clientId}` : ''
}

function removeMessage(message) {
  messages.value = messages.value.filter((item) => item !== message)
}

function pruneDuplicateMessages() {
  const seen = new Set()
  const next = []
  for (const message of messages.value) {
    const identity = messageIdentity(message)
    if (identity && seen.has(identity)) continue
    if (identity) seen.add(identity)
    next.push(message)
  }
  if (next.length !== messages.value.length) messages.value = next
}

// 轮询/POST 返回同一条消息时只保留一条：优先「认领」本地乐观气泡（原地补
// serverId），绝不额外 append。
function applyServerMessage(raw) {
  if (raw?.id === undefined || raw?.id === null) return false
  if (messages.value.some((message) => message.serverId === raw.id)) return false
  const optimistic =
    raw.sender_kind === 'buyer'
      ? messages.value.find(
          (message) =>
            !message.serverId &&
            Boolean(message.clientId) &&
            message.mine &&
            message.body === (raw.body || '') &&
            (message.imageUrls?.length || 0) === messageImageUrls(raw).length,
        )
      : null
  if (optimistic) {
    Object.assign(optimistic, serverMessage(raw, optimistic.clientId))
  } else {
    messages.value.push(serverMessage(raw))
  }
  pruneDuplicateMessages()
  return true
}

function mergeMessages(incoming) {
  if (!Array.isArray(incoming) || !incoming.length) return false
  let changed = false
  for (const raw of incoming) changed = applyServerMessage(raw) || changed
  return changed
}

function bumpCursor(value) {
  if (!value) return
  const next = Date.parse(value)
  if (Number.isNaN(next)) return
  const current = Date.parse(cursor.value)
  if (!cursor.value || Number.isNaN(current) || next >= current) cursor.value = value
}

function syncCursor() {
  let bestTs = 0
  let bestValue = ''
  for (const message of messages.value) {
    if (!message.created_at) continue
    const ts = Date.parse(message.created_at)
    if (Number.isNaN(ts)) continue
    if (ts >= bestTs) {
      bestTs = ts
      bestValue = message.created_at
    }
  }
  if (bestValue) cursor.value = bestValue
}

async function init() {
  threadId.value = ''
  messages.value = []
  cursor.value = ''
  loading.value = true
  loadError.value = false
  authRequired.value = false
  composeError.value = ''
  sessionEnded.value = false
  try {
    // 幂等 get-or-create：同一买家永远拿到同一个平台客服会话。
    // 文档 04 C09：后端在这里判断「距上一条消息 > 24h」并开新会话，
    // 因此随后 GET /messages 只会返回当前会话（或无消息 → 欢迎语）。
    const created = await postJson('/thread', {})
    if (created?.error) {
      if (!handleAccessError(created)) loadError.value = true
      return
    }
    const id = created?.thread?.id || ''
    if (!id) {
      loadError.value = true
      return
    }
    threadId.value = id
    const { payload, httpStatus } = await getJsonWithStatus('/messages')
    // S-32：404 = 会话已被删除 → 按「已结束」处理，不显示加载失败。
    if (isSessionGone(payload, httpStatus)) {
      endSession()
      return
    }
    if (payload?.error) {
      if (!handleAccessError(payload)) loadError.value = true
      return
    }
    // C2-11：以**服务端时间**判定 >24h 空闲 → 清空显示回欢迎语初始态。
    // 只清展示不删数据（客服工作台仍可见全部历史）；缺服务端时间字段时不清，
    // 避免拿本地时钟误清。
    const clock = resolveServerClock(payload)
    const raws = (payload?.messages || []).map((raw) => serverMessage(raw))
    messages.value = filterSupportMessages(raws, clock)
    // 打开会话即已读（后端 GET /messages 已清零 buyer_unread）：本地红标同步归 0。
    markSupportRead()
    syncCursor()
    startPolling()
    listPinned.value = true
  } catch {
    loadError.value = true
  } finally {
    // 问题 1 根因：会话列表在 v-else 里，loading 翻 false 之前 listEl 不存在，
    // 在这里贴底是空操作（打开会话一直停在顶部）。滚动/聚焦必须等 loading
    // 翻 false、列表真正渲染之后。
    loading.value = false
    if (threadId.value && !loadError.value && !authRequired.value) {
      await scrollToBottom({ force: true })
      await nextTick()
      inputEl.value?.focus?.()
    }
  }
}

async function deliver(message) {
  message.pending = true
  message.failed = false
  composeError.value = ''
  try {
    const payload = await postJson('/messages', {
      body: message.body,
      // C2-06：图片以 URL 数组随同一条消息发送（不把 Base64 塞进文本）。
      image_urls: message.imageUrls || [],
      ...(guestId.value && !isAuthenticated.value ? { guest_id: guestId.value } : {}),
    })
    if (payload?.error) {
      handleAccessError(payload)
      if (!message.serverId) {
        message.pending = false
        message.failed = true
      }
      composeError.value = t('support.sendFailed')
      return
    }
    const raw = payload?.message
    if (raw?.id !== undefined && raw?.id !== null) {
      const existing = messages.value.find((item) => item.serverId === raw.id)
      const target = messages.value.find((item) => item.clientId === message.clientId) || message
      if (existing && existing !== target) {
        removeMessage(target)
        Object.assign(existing, serverMessage(raw, existing.clientId))
      } else {
        Object.assign(target, serverMessage(raw, target.clientId))
      }
      pruneDuplicateMessages()
      bumpCursor(raw.created_at || message.created_at)
    } else if (!message.serverId) {
      message.pending = false
    }
  } catch {
    if (!message.serverId) {
      message.pending = false
      message.failed = true
    }
    composeError.value = t('support.sendFailed')
  }
}

// FAQ 文本走这里：与手动输入完全同一条发送链路（乐观气泡 + 失败重试）。
async function sendText(rawBody, imageUrls = []) {
  const body = String(rawBody || '').trim()
  const images = Array.isArray(imageUrls) ? imageUrls.filter(Boolean) : []
  if ((!body && !images.length) || !threadId.value || sending.value) return
  if (body.length > MAX_LENGTH) {
    composeError.value = t('support.tooLong', { max: MAX_LENGTH })
    return
  }
  sending.value = true
  const clientId = makeClientId()
  const optimistic = {
    key: `local-${clientId}`,
    clientId,
    serverId: null,
    mine: true,
    body,
    imageUrls: images,
    created_at: new Date().toISOString(),
    pending: true,
    failed: false,
  }
  messages.value.push(optimistic)
  // 问题 1：用户主动发送 → 永远滚到底部（不看贴底状态）。
  await scrollToBottom({ force: true })
  try {
    await deliver(optimistic)
  } finally {
    sending.value = false
  }
}

// 发送：文字与图片可同一条（图片在前、文字在后）；图片还没传完时**不阻塞**
// 文字——只发已就绪的图片，未完成的上传由用户在托盘里重试或移除。
async function send() {
  if (!canSend.value) return
  const body = draft.value.trim()
  const images = [...readyUrls.value]
  draft.value = ''
  upload.clear()
  await sendText(body, images)
}

async function retry(message) {
  if (!message || sending.value || !threadId.value) return
  sending.value = true
  try {
    await deliver(message)
  } finally {
    sending.value = false
  }
}

// 文档07 S-32/S-33（2026-12-02）：Crisp 侧删除会话/单条消息后我方记录被物理删除，
// WS 事件未上线 → 每次轮询再做一次全量对账（utils/chatSync）：
//   · 本地有、服务端快照没有的已确认气泡 → 移除（滚动位置保持不变）；
//   · 会话整体消失（THREAD_NOT_FOUND）→ 关闭面板并提示「该会话已结束」。
// 幂等：已结束只处理一次，反复 diff 不重复提示。

function endSession() {
  if (sessionEnded.value) return
  sessionEnded.value = true
  stopPolling()
  threadId.value = ''
  messages.value = []
  cursor.value = ''
  open.value = false
  showToast(t('chat.sessionEnded'))
}

async function reconcile() {
  if (!threadId.value) return
  const { payload, httpStatus } = await getJsonWithStatus('/messages')
  if (isSessionGone(payload, httpStatus)) {
    endSession()
    return
  }
  if (payload?.error) return
  const snapshot = payload?.messages || []
  const el = listEl.value
  const previousScrollTop = el ? el.scrollTop : 0
  const wasPinned = listPinned.value

  // S-33 image_index：消息 id 不变、只少了某一张图 → 只摘掉那张图，气泡保留。
  const imageChanges = imageSyncChanges(messages.value, snapshot)
  for (const change of imageChanges) change.message.imageUrls = [...change.imageUrls]

  const removed = removedMessages(messages.value, snapshot)
  if (!removed.length) {
    if (imageChanges.length) await nextTick()
    return
  }
  messages.value = messages.value.filter((message) => !removed.includes(message))
  await nextTick()
  if (!el) return
  if (wasPinned) el.scrollTop = el.scrollHeight
  else el.scrollTop = previousScrollTop
}

async function poll() {
  if (!threadId.value || pollInFlight || typeof document === 'undefined' || document.hidden) return
  pollInFlight = true
  try {
    const after = cursor.value
    const query = after ? `?after=${encodeURIComponent(after)}` : ''
    const { payload, httpStatus } = await getJsonWithStatus(`/messages${query}`)
    if (isSessionGone(payload, httpStatus)) {
      endSession()
      return
    }
    if (payload?.error) {
      handleAccessError(payload)
      return
    }
    const incoming = payload?.messages || []
    if (mergeMessages(incoming)) {
      // 面板开着 → 新消息已经看到（后端也随 GET /messages 清零了未读）。
      markSupportRead()
      const last = incoming[incoming.length - 1]
      if (last) bumpCursor(last.created_at)
      await scrollToBottom()
    } else if (incoming.length) {
      bumpCursor(incoming[incoming.length - 1].created_at)
    }
    await reconcile()
  } catch {
    // 轮询失败静默，下一轮再试。
  } finally {
    pollInFlight = false
  }
}

function startPolling() {
  stopPolling()
  pollTimer = setInterval(poll, POLL_INTERVAL_MS)
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

async function scrollToBottom({ force = false } = {}) {
  await nextTick()
  const el = listEl.value
  if (!el) return
  // 问题 1：默认只在「原本贴底」时贴底；打开面板/主动发送用 force 强制到底。
  if (!force && !listPinned.value) return
  el.scrollTop = el.scrollHeight
}

function formatTime(value) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  try {
    return new Intl.DateTimeFormat(localeCode.value, {
      hour: '2-digit',
      minute: '2-digit',
    }).format(date)
  } catch {
    return ''
  }
}

// ---------------------------- 会话 ----------------------------

// Q4：【清除】只清用户侧显示——本地把已渲染消息清空，游标不回退（轮询不会
// 把历史重新拉回来）；不调后端、不删数据库。重新打开面板时会重新拉当前会话。
// C09 的 24h 清空由后端判定「新会话」，与本按钮互不影响。
function clearConversation() {
  if (!canClear.value) return
  messages.value = []
  composeError.value = ''
}

// ---------------------------- 发图（C2-06） ----------------------------

function pickImages() {
  fileInputEl.value?.click?.()
}

function onImagesChosen(event) {
  const files = event?.target?.files
  upload.addFiles(files)
  // 允许重复选择同一张图（否则第二次 change 不触发）。
  if (event?.target) event.target.value = ''
}

function onComposerPaste(event) {
  upload.onPaste(event)
}

function onComposerDrop(event) {
  upload.onDrop(event)
}

// ---------------------------- 开关与键盘 ----------------------------

// C2-03：未登录也能直接进对话（游客身份，不再弹登录拦截）。
function toggle() {
  open.value = !open.value
}

function close() {
  open.value = false
}

function onKeydown(event) {
  if (event.key !== 'Escape' || !open.value) return
  // 看图（X2-02）时 Esc 只关查看器，不关面板。
  if (lightboxOpen.value) return
  event.preventDefault()
  close()
}

// Enter 发送、Shift+Enter 换行；输入法合成中的 Enter 不发送。
function onComposerKeydown(event) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return
  event.preventDefault()
  send()
}

function onVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden && open.value) {
    poll()
  }
}

watch(open, async (isOpen) => {
  if (typeof document === 'undefined') return
  if (isOpen) {
    // 文档 04 C09：打开即对话（无列表首屏）。init 内会按 24h 判定新会话。
    await nextTick()
    closeButton.value?.focus?.()
    init()
    return
  }
  stopPolling()
  threadId.value = ''
  messages.value = []
  cursor.value = ''
  listPinned.value = true
  loading.value = false
  loadError.value = false
  authRequired.value = false
  composeError.value = ''
  sessionEnded.value = false
  draft.value = ''
  upload.clear()
  lightboxOpen.value = false
  // 关闭面板后立刻对一次未读数（会话期间对方可能又发了消息）。
  refreshUnread()
})

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  stopPolling()
})
</script>

<template>
  <div class="support-chat">
    <button
      class="support-chat__launcher"
      type="button"
      data-testid="support-chat-launcher"
      :aria-expanded="open"
      aria-controls="support-chat-panel"
      :aria-label="t('support.launcher')"
      @click="toggle"
    >
      <!-- 真站右下角【客服】图标（joybuy-icons U+E601）：头戴式耳机 + 笑脸。 -->
      <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
        <path
          d="M4.2 13.6v-1.2a7.8 7.8 0 0 1 15.6 0v1.2"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
        />
        <path
          d="M4.2 13.2a1.6 1.6 0 0 1 3.2 0v4.2a1.6 1.6 0 0 1-3.2 0v-4.2Zm12.4 0a1.6 1.6 0 0 1 3.2 0v4.2a1.6 1.6 0 0 1-3.2 0v-4.2Z"
          fill="currentColor"
        />
        <path
          d="M9.3 14.2c1.6 1.7 3.8 1.7 5.4 0"
          fill="none"
          stroke="currentColor"
          stroke-width="1.7"
          stroke-linecap="round"
        />
      </svg>
      <span class="support-chat__label">{{ t('support.launcher') }}</span>
      <!-- 2026-12-01：客服/商家回复后的未读红标（0 不渲染，>99 显示 99+）。
           2026-12-03：面板开着时不再挂红标 —— 打开即读（markSupportRead），
           此时再显示数字会自相矛盾（会话都摊在眼前了还提示未读）。 -->
      <span
        v-if="supportBadge && !open"
        class="support-chat__badge"
        data-testid="support-chat-unread-badge"
        :aria-label="supportBadge"
        >{{ supportBadge }}</span
      >
    </button>

    <Transition name="support-chat-pop">
      <section
        v-if="open"
        id="support-chat-panel"
        class="support-chat__panel"
        role="dialog"
        aria-modal="false"
        :aria-labelledby="TITLE_ID"
        data-testid="support-chat-panel"
      >
        <!-- 真站 header：60px 白底，左【清除】/ 中【客服】24px700 / 右【×】。 -->
        <header class="support-chat__head">
          <button
            class="support-chat__icon-btn support-chat__icon-btn--left"
            type="button"
            data-testid="support-chat-clear"
            :disabled="!canClear"
            :aria-label="t('support.clear')"
            :title="t('support.clear')"
            @click="clearConversation"
          >
            <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
              <path
                d="M4.6 15.2 13.1 6.7a2 2 0 0 1 2.8 0l1.4 1.4a2 2 0 0 1 0 2.8l-8.5 8.5H4.6v-4.2Z"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linejoin="round"
              />
              <path d="M13 20h6.4" fill="none" stroke="currentColor" stroke-width="1.6" />
            </svg>
          </button>
          <h2 :id="TITLE_ID" class="support-chat__title">{{ t('support.headerTitle') }}</h2>
          <button
            ref="closeButton"
            class="support-chat__icon-btn support-chat__icon-btn--right"
            type="button"
            data-testid="support-chat-close"
            :aria-label="t('support.close')"
            @click="close"
          >
            <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
              <path
                d="m6 6 12 12M18 6 6 18"
                fill="none"
                stroke="currentColor"
                stroke-width="1.6"
                stroke-linecap="round"
              />
            </svg>
          </button>
        </header>

        <!-- 文档 04 C09：无会话列表，打开即对话视图；加载/未登录/失败态也
             直接占位在对话区上方（同一实例，不新开页面）。 -->
        <div class="support-chat__body">
          <p v-if="loading" class="support-chat__status" role="status">
            {{ t('support.loading') }}
          </p>
          <div v-else-if="authRequired" class="support-chat__notice" role="alert">
            <p>{{ t('support.signInRequired') }}</p>
            <NuxtLink class="support-chat__link" :to="loginUrl()" @click="close">
              {{ t('header.signIn') }}
            </NuxtLink>
          </div>
          <div v-else-if="loadError" class="support-chat__notice" role="alert">
            <p>{{ t('support.loadFailed') }}</p>
            <button class="support-chat__retry" type="button" @click="init">
              {{ t('support.retry') }}
            </button>
          </div>
          <div v-else class="support-chat__conversation" data-testid="support-chat-conversation">
            <div
              ref="listEl"
              class="support-chat__messages"
              role="log"
              aria-live="polite"
              :aria-label="t('support.messagesAria')"
              @scroll.passive="onListScroll"
            >
              <div class="support-chat__welcome" data-testid="support-chat-welcome">
                <span class="support-chat__welcome-avatar" aria-hidden="true">
                  <svg viewBox="0 0 24 24" width="34" height="34">
                    <path
                      d="M4 13a8 8 0 0 1 16 0v3.5A2.5 2.5 0 0 1 17.5 19H16v-6h4M4 13v3.5A2.5 2.5 0 0 0 6.5 19H8v-6H4"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.5"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    />
                  </svg>
                </span>
                <p class="support-chat__welcome-text">{{ t('support.welcome') }}</p>
                <div v-if="showFaq" class="support-chat__faqs">
                  <button
                    v-for="faq in faqs"
                    :key="faq"
                    class="support-chat__faq"
                    type="button"
                    data-testid="support-chat-faq"
                    :disabled="sending"
                    @click="sendText(faq)"
                  >
                    {{ faq }}
                  </button>
                </div>
              </div>

              <div
                v-for="message in messages"
                :key="message.key"
                class="support-chat__row"
                :class="{ 'support-chat__row--mine': message.mine }"
              >
                <div
                  class="support-chat__bubble"
                  :class="{
                    'support-chat__bubble--mine': message.mine,
                    'support-chat__bubble--pending': message.pending,
                    'support-chat__bubble--failed': message.failed,
                  }"
                >
                  <!-- C2-06：图片在气泡内等比缩放（限最大宽高），点击进大图查看器。 -->
                  <div v-if="message.imageUrls?.length" class="support-chat__images">
                    <button
                      v-for="(url, imageIndex) in message.imageUrls"
                      :key="url"
                      class="support-chat__image-btn"
                      type="button"
                      :aria-label="t('media.imageLabel')"
                      @click="openImages(message.imageUrls, imageIndex)"
                    >
                      <img
                        class="support-chat__image"
                        :src="url"
                        :alt="t('media.imageLabel')"
                        loading="lazy"
                        @load="onMessageImageLoad"
                      />
                    </button>
                  </div>
                  <p v-if="message.body" class="support-chat__text">{{ message.body }}</p>
                  <p class="support-chat__meta">
                    <span>{{ formatTime(message.created_at) }}</span>
                    <button
                      v-if="message.failed"
                      class="support-chat__retry support-chat__retry--inline"
                      type="button"
                      @click="retry(message)"
                    >
                      {{ t('support.sendFailed') }}
                    </button>
                  </p>
                </div>
              </div>
            </div>

            <!-- C2-10：【发送订单】按钮与弹窗已移除；已发送过的订单文本消息照常展示。 -->
            <footer
              class="support-chat__compose"
              @dragover.prevent
              @drop.prevent="onComposerDrop"
              @paste="onComposerPaste"
            >
              <!-- C2-06：待发图片托盘（点击选择 / 拖拽入框 / 粘贴截图都会落在这里）；
                   上传中显示占位 + 百分比，失败可点重试，**不阻塞**文字发送。 -->
              <div v-if="attachments.length" class="support-chat__tray" data-testid="support-chat-tray">
                <figure
                  v-for="item in attachments"
                  :key="item.id"
                  class="support-chat__thumb"
                  :class="{ 'support-chat__thumb--error': item.status === 'error' }"
                >
                  <img v-if="item.previewUrl" :src="item.previewUrl" alt="" />
                  <span v-if="item.status === 'uploading'" class="support-chat__thumb-progress">
                    {{ item.progress }}%
                  </span>
                  <button
                    v-if="item.status === 'error'"
                    class="support-chat__thumb-retry"
                    type="button"
                    @click="upload.retryAttachment(item.id)"
                  >
                    {{ t('media.uploadFailed') }}
                  </button>
                  <button
                    class="support-chat__thumb-remove"
                    type="button"
                    :aria-label="t('media.removeImage')"
                    @click="upload.removeAttachment(item.id)"
                  >
                    ×
                  </button>
                </figure>
              </div>
              <div class="support-chat__toolbar">
                <button
                  class="support-chat__order-btn"
                  type="button"
                  data-testid="support-chat-image-open"
                  :disabled="!canAddMore || loading || !threadId"
                  :aria-label="t('media.addImage')"
                  :title="t('media.addImage')"
                  @click="pickImages"
                >
                  <svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
                    <rect
                      x="1.5"
                      y="2.5"
                      width="13"
                      height="11"
                      rx="1.6"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.3"
                    />
                    <path
                      d="m2.6 11.4 3.3-3.3 2.4 2.4 2-2 3.1 3.1"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.3"
                      stroke-linejoin="round"
                    />
                    <circle cx="10.7" cy="5.6" r="1.1" fill="currentColor" />
                  </svg>
                  <span>{{ t('media.addImage') }}</span>
                </button>
              </div>
              <input
                ref="fileInputEl"
                class="visually-hidden"
                type="file"
                accept="image/jpeg,image/png,image/webp"
                multiple
                data-testid="support-chat-image-input"
                @change="onImagesChosen"
              />
              <label class="visually-hidden" :for="INPUT_ID">{{ t('support.messageAria') }}</label>
              <div class="support-chat__field">
                <textarea
                  :id="INPUT_ID"
                  ref="inputEl"
                  v-model="draft"
                  class="support-chat__input"
                  v-bind="noAutofill"
                  data-testid="support-chat-input"
                  rows="1"
                  :maxlength="MAX_LENGTH"
                  :placeholder="t('support.placeholder')"
                  @keydown="onComposerKeydown"
                ></textarea>
                <!-- 发送图标在输入框内右侧（需求 23.3）。 -->
                <button
                  class="support-chat__send"
                  type="button"
                  data-testid="support-chat-send"
                  :aria-label="t('support.send')"
                  :title="t('support.send')"
                  :disabled="!canSend"
                  @click="send"
                >
                  <svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true">
                    <path
                      d="M3 10 17 3l-4.2 14-3.1-5.1L3 10Z"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.5"
                      stroke-linejoin="round"
                    />
                  </svg>
                </button>
              </div>
              <p v-if="draft.length > MAX_LENGTH - 200" class="support-chat__count">
                {{ draft.length }}/{{ MAX_LENGTH }}
              </p>
              <p v-if="composeError" class="support-chat__error" role="alert">{{ composeError }}</p>
              <!-- 图片校验/上传失败的即时提示（超格式、超 10MB、超 9 张、游客限流）。 -->
              <p v-if="uploadNotice" class="support-chat__error" role="alert" data-testid="support-chat-upload-notice">
                {{ uploadNotice }}
              </p>
            </footer>
          </div>
        </div>

      </section>
    </Transition>

    <!-- X2-02：图片查看器（滚轮缩放 0.5x–5x、双击复位、拖拽、←/→ 切换、Esc 关闭）。 -->
    <ImageLightbox
      :open="lightboxOpen"
      :images="lightboxImages"
      :index="lightboxIndex"
      @update:index="lightboxIndex = $event"
      @close="lightboxOpen = false"
    />
  </div>
</template>

<style scoped>
/* 需求 22.2（2026-11-22 真站实测）：Joybuy 首页右下角 floating toolbar 的
   【客服】入口 —— 贴右边缘（right 0）、距底 100px，80×60（min-height 48 +
   padding 8/5），白底、1px rgba(0,0,0,.059) 左边框（右边框无）、圆角
   8px 0 0 8px，图标 24px 在上、文字 12px 在下，hover 仅文字下划线。
   实测值来源 var/z2_support_account_20261122/real_toolbar_measure.json +
   CSS bundle ea4701f5901099fe.css（.FloatingToolBarBtn_floatingBtn__7gO95）。 */
.support-chat__launcher {
  position: fixed;
  right: 0;
  bottom: 100px;
  z-index: 1100;
  box-sizing: border-box;
  display: inline-flex;
  width: 80px;
  min-height: 48px;
  height: 60px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 4px;
  padding: 8px 5px;
  border: 1px solid rgb(0 0 0 / 5.9%);
  border-right: none;
  border-radius: 8px 0 0 8px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 12px;
  line-height: 16px;
  cursor: pointer;
  transition: bottom 160ms ease;
}

.support-chat__launcher:hover {
  background: #fff;
  text-decoration: underline;
}

.support-chat__label {
  font-size: 12px;
  line-height: 16px;
}

.support-chat__launcher svg {
  flex: none;
}

/* 未读红标（2026-12-01）：与站头购物车角标同口径——红底(--colour-accent)白字、
   胶囊圆角、10px/700；贴在按钮右上角，不遮挡图标与文字。 */
.support-chat__badge {
  position: absolute;
  top: 3px;
  right: 7px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 18px;
  height: 18px;
  padding: 0 4px;
  border-radius: 999px;
  background: var(--colour-accent);
  color: #fff;
  font-size: 10px;
  font-weight: 700;
  line-height: 1;
  font-variant-numeric: tabular-nums;
  pointer-events: none;
}

/* 2026-11-27：PDP【联系商家】已改成与本按钮同款（贴右 80 宽、60 高以上），
   两者改为纵向堆叠：【客服】仍在 bottom 100（顶边 160），【联系商家】底边 168
   （8px gap），互不重叠。因此 body.pdp-merchant-contact 不再需要上移客服按钮，
   也不要再给两者加相互位移规则（改宽度/高度时同步改 PDP 的 .detail__contact）。 */

/* 真站客服面板（findings C2）：375 宽、80% 高（max 720）、right 84 /
   bottom 104.5、#F5F6FA 底、8px 圆角、#F0F1F2 边框、
   0 2px 16px rgba(0,0,0,.078)、z-index 1200。 */
.support-chat__panel {
  position: fixed;
  right: 84px;
  bottom: 104.5px;
  z-index: 1200;
  display: flex;
  box-sizing: border-box;
  width: 375px;
  height: 80%;
  max-height: 720px;
  flex-direction: column;
  border: 1px solid #f0f1f2;
  border-radius: 8px;
  background: #f5f6fa;
  box-shadow: 0 2px 16px 0 rgb(0 0 0 / 7.8%);
  overflow: hidden;
}

/* 面板底边与按钮底边对齐即可：面板 right 84，与贴右的 80 宽按钮不横向相交。 */

/* header：60px 白底，标题 24px/700 #1a1a1a，左右图标 24px 距边 16px。 */
.support-chat__head {
  position: relative;
  display: flex;
  height: 60px;
  flex: none;
  align-items: center;
  justify-content: center;
  border-top-left-radius: 8px;
  border-top-right-radius: 8px;
  background: #fff;
}

.support-chat__title {
  margin: 0;
  color: #1a1a1a;
  font-size: 24px;
  font-weight: 700;
  line-height: 32px;
  text-align: center;
}

.support-chat__icon-btn {
  position: absolute;
  top: 50%;
  display: inline-flex;
  width: 24px;
  height: 24px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  background: transparent;
  color: #1a1a1a;
  cursor: pointer;
  transform: translateY(-50%);
}

.support-chat__icon-btn--left {
  left: 16px;
}

.support-chat__icon-btn--right {
  right: 16px;
}

.support-chat__icon-btn:disabled {
  color: #c4c6cc;
  cursor: not-allowed;
}

.support-chat__body {
  display: flex;
  flex: 1;
  flex-direction: column;
  overflow-y: auto;
  background: #f5f6fa;
}

.support-chat__status {
  margin: 16px 0;
  color: #505259;
  font-size: 14px;
  text-align: center;
}

.support-chat__notice {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  margin: 16px;
  padding: 20px 12px;
  border-radius: 8px;
  background: #fff;
  color: #505259;
  font-size: 14px;
  text-align: center;
}

.support-chat__notice p {
  margin: 0;
}

.support-chat__link {
  color: var(--colour-accent);
  font-weight: 500;
  text-decoration: none;
}

.support-chat__link:hover {
  text-decoration: underline;
}

.support-chat__retry {
  padding: 6px 16px;
  border: 1px solid #d9dee5;
  border-radius: 4px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.support-chat__retry:hover {
  border-color: var(--colour-accent);
  color: var(--colour-accent);
}

.support-chat__retry--inline {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--colour-error);
  font-size: 11px;
  text-decoration: underline;
}

/* 会话视图：白底（真站 .style_wrapper-type-0 实测 #fff）。 */
.support-chat__conversation {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  background: #fff;
}

.support-chat__messages {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 12px;
  overflow-y: auto;
  padding: 16px;
}

/* 首屏：客服头像居中靠上 + 欢迎语 + 三条常见问题（推定，真站未实测）。 */
.support-chat__welcome {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  padding: 8px 0 4px;
}

.support-chat__welcome-avatar {
  display: inline-flex;
  width: 64px;
  height: 64px;
  align-items: center;
  justify-content: center;
  border-radius: 100%;
  background: #eef0f6;
  color: #1a1a1a;
}

.support-chat__welcome-text {
  max-width: 300px;
  margin: 0;
  color: #505259;
  font-size: 14px;
  line-height: 1.6;
  text-align: center;
}

.support-chat__faqs {
  display: flex;
  width: 100%;
  flex-direction: column;
  gap: 8px;
}

.support-chat__faq {
  width: 100%;
  min-height: 40px;
  padding: 9px 14px;
  border: 1px solid #e7e8ea;
  border-radius: 8px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  line-height: 20px;
  text-align: center;
  cursor: pointer;
}

.support-chat__faq:hover:not(:disabled) {
  background: rgb(0 16 71 / 6%);
}

.support-chat__faq:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.support-chat__row {
  display: flex;
  justify-content: flex-start;
}

.support-chat__row--mine {
  justify-content: flex-end;
}

.support-chat__bubble {
  max-width: 82%;
  padding: 9px 12px;
  border-radius: 12px 12px 12px 4px;
  background: #f5f6fa;
  color: #1a1a1a;
}

.support-chat__bubble--mine {
  border-radius: 12px 12px 4px;
  background: var(--colour-accent);
  color: #fff;
}

.support-chat__bubble--pending {
  opacity: 0.65;
}

.support-chat__bubble--failed {
  background: var(--colour-error-soft);
  color: #1a1a1a;
}

.support-chat__text {
  margin: 0;
  font-size: 14px;
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.support-chat__meta {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  margin: 4px 0 0;
  color: #8a8d94;
  font-size: 11px;
}

.support-chat__bubble--mine .support-chat__meta {
  color: rgb(255 255 255 / 75%);
}

.support-chat__bubble--failed .support-chat__meta {
  color: #8a8d94;
}

.support-chat__compose {
  flex-shrink: 0;
  padding: 8px 12px 12px;
  border-top: 1px solid #f0f1f2;
  background: #fff;
}

.support-chat__toolbar {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}

.support-chat__order-btn {
  display: inline-flex;
  height: 32px;
  align-items: center;
  gap: 6px;
  padding: 0 12px;
  border: 1px solid #e7e8ea;
  border-radius: 16px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}

.support-chat__order-btn:hover:not(:disabled) {
  border-color: #1a1a1a;
}

.support-chat__order-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* 输入框：单行圆角框，发送图标在框内右侧。 */
.support-chat__field {
  position: relative;
  display: flex;
}

.support-chat__input {
  box-sizing: border-box;
  width: 100%;
  min-height: 40px;
  max-height: 92px;
  padding: 10px 46px 10px 14px;
  border: 1px solid #e7e8ea;
  border-radius: 20px;
  background: #f5f6fa;
  resize: none;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  line-height: 20px;
}

.support-chat__input:focus {
  border-color: #1a1a1a;
  background: #fff;
  outline: none;
}

.support-chat__send {
  position: absolute;
  top: 50%;
  right: 5px;
  display: inline-flex;
  width: 32px;
  height: 32px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: var(--colour-accent);
  color: #fff;
  cursor: pointer;
  transform: translateY(-50%);
}

.support-chat__send:hover:not(:disabled) {
  background: var(--colour-accent-dark);
}

.support-chat__send:disabled {
  background: #d5d7dc;
  cursor: not-allowed;
}

.support-chat__count {
  margin: 4px 0 0;
  color: #8a8d94;
  font-size: 11px;
  text-align: right;
}

.support-chat__error {
  margin: 6px 0 0;
  color: var(--colour-error);
  font-size: 13px;
}

/* C2-06 气泡内图片：等比缩放、限最大宽高，多图两列排布。 */
.support-chat__images {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-bottom: 4px;
}

.support-chat__image-btn {
  padding: 0;
  border: 0;
  background: none;
  cursor: zoom-in;
}

.support-chat__image {
  display: block;
  max-width: 180px;
  max-height: 180px;
  border-radius: 6px;
  object-fit: cover;
}

/* C2-06 待发图片托盘：缩略图 + 上传进度 + 失败重试 + 单张移除。 */
.support-chat__tray {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}

.support-chat__thumb {
  position: relative;
  width: 64px;
  height: 64px;
  margin: 0;
  overflow: hidden;
  border: 1px solid #f0f1f2;
  border-radius: 6px;
  background: #f5f6fa;
}

.support-chat__thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.support-chat__thumb--error {
  border-color: var(--colour-error);
}

.support-chat__thumb-progress {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgb(0 0 0 / 45%);
  color: #fff;
  font-size: 12px;
}

.support-chat__thumb-retry {
  position: absolute;
  inset: auto 0 0;
  padding: 2px 0;
  border: 0;
  background: rgb(0 0 0 / 60%);
  color: #fff;
  font: inherit;
  font-size: 10px;
  line-height: 1.3;
  cursor: pointer;
}

.support-chat__thumb-remove {
  position: absolute;
  top: 0;
  right: 0;
  width: 18px;
  height: 18px;
  border: 0;
  border-radius: 0 0 0 6px;
  background: rgb(0 0 0 / 55%);
  color: #fff;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
}

/* 【发送订单】弹层：覆盖在面板内，白底卡片。 */
.support-chat__overlay {
  position: absolute;
  inset: 0;
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  background: rgb(0 0 0 / 45%);
}

.support-chat__sheet {
  display: flex;
  width: 100%;
  max-height: 100%;
  flex-direction: column;
  padding: 16px;
  border-radius: 12px;
  background: #fff;
  box-shadow: 0 8px 24px rgb(0 0 0 / 18%);
  overflow-y: auto;
}

.support-chat__sheet-title {
  margin: 0;
  color: #1a1a1a;
  font-size: 16px;
  font-weight: 600;
  line-height: 24px;
}

.support-chat__sheet-desc {
  margin: 4px 0 12px;
  color: #505259;
  font-size: 13px;
  line-height: 18px;
}

.support-chat__sheet-error {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  color: #505259;
  font-size: 13px;
}

.support-chat__sheet-error p {
  margin: 0;
}

.support-chat__orders {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.support-chat__order-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid #e7e8ea;
  border-radius: 8px;
  cursor: pointer;
}

.support-chat__order-item:hover {
  background: #f5f6fa;
}

.support-chat__order-item input {
  width: 16px;
  height: 16px;
  flex: none;
  accent-color: var(--colour-accent);
}

.support-chat__order-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.support-chat__order-id {
  color: #1a1a1a;
  font-size: 14px;
  font-weight: 600;
  line-height: 20px;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.support-chat__order-meta {
  color: #505259;
  font-size: 12px;
  line-height: 18px;
}

.support-chat__sheet-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
}

.support-chat__sheet-btn {
  height: 34px;
  padding: 0 16px;
  border: 1px solid #d9dee5;
  border-radius: 17px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.support-chat__sheet-btn--primary {
  border-color: var(--colour-accent);
  background: var(--colour-accent);
  color: #fff;
}

.support-chat__sheet-btn--primary:hover:not(:disabled) {
  background: var(--colour-accent-dark);
}

.support-chat__sheet-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.support-chat__launcher:focus-visible,
.support-chat__icon-btn:focus-visible,
.support-chat__faq:focus-visible,
.support-chat__order-btn:focus-visible,
.support-chat__send:focus-visible,
.support-chat__retry:focus-visible,
.support-chat__link:focus-visible,
.support-chat__input:focus-visible,
.support-chat__sheet-btn:focus-visible {
  outline: 2px solid var(--colour-focus-ring);
  outline-offset: 2px;
}

.support-chat-pop-enter-active,
.support-chat-pop-leave-active {
  transition:
    opacity 160ms ease,
    transform 160ms ease;
}

.support-chat-pop-enter-from,
.support-chat-pop-leave-to {
  opacity: 0;
  transform: translateY(12px);
}

@media (max-width: 40rem) {
  /* 小屏沿用真站贴边形态（right 0），仅把距底抬高避让移动端浏览器工具条。 */
  .support-chat__launcher {
    bottom: 84px;
    width: 72px;
  }

  .support-chat__panel {
    right: 8px;
    bottom: 152px;
    width: calc(100vw - 16px);
    height: calc(100vh - 240px);
    max-height: none;
  }

  /* 手机版（MobilePDP）没有【联系商家】入口，客服按钮保持 bottom 84 不动。 */
}

@media (prefers-reduced-motion: reduce) {
  .support-chat-pop-enter-active,
  .support-chat-pop-leave-active {
    transition: none;
  }
}
</style>
