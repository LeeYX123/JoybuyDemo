<script setup>
// 用户 ↔ 商家会话面板（需求 19 / 批次 V3）。
//
// 入口只在「已登录 + purchase_whitelisted」时由店铺页渲染；面板自身负责
// get-or-create 会话（POST threads）→ 拉消息 → 5s 轮询增量。403
// NOT_WHITELISTED 会在面板内提示并把 blocked 事件抛给父级隐藏入口。
//
// 交互/无障碍沿用 AddressDrawer：右侧抽屉 + backdrop、Escape 关闭、Tab 焦点
// 闭环、打开时锁 body 滚动、关闭后把焦点还给触发按钮。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'

import { useChatUpload } from '../composables/useChatUpload'
import { useChatUnread } from '../composables/useChatUnread'
import { useLocale } from '../composables/useLocale'
import { useUiToast } from '../composables/useUiToast'
import { messageImageUrls } from '../utils/chatMedia'
import { filterClearedMessages, readClearedAt, writeClearedAt } from '../utils/chatSession'
import { imageSyncChanges, isSessionGone, removedMessages } from '../utils/chatSync'
import { noAutofill } from '../utils/noAutofill'

import ImageLightbox from './chat/ImageLightbox.vue'

// 迭代文档05 本轮改动（2026-12-01）：
//   · C2-06/X2-06 买家会话支持发图（此前只有客服会话能发）：添加图片 / 拖拽 /
//     粘贴截图，校验与进度与平台客服完全同一套（composables/useChatUpload）。
//   · C2-11 商家会话**永不按时间自动清理**；新增【更多 → 清除】（二次确认），
//     语义=仅清除消费者侧显示（软隐藏），商家端与售后取证不受影响。

const props = defineProps({
  open: { type: Boolean, default: false },
  merchant: { type: Object, default: null },
  // 需求 3：买家当前正在看的商品（SPU public_id）。打开面板和每次发消息都带上，
  // 服务端覆盖式更新会话的商品上下文，商家端据此切换「当前沟通的是哪件商品」。
  product: { type: String, default: '' },
})

const emit = defineEmits(['close', 'blocked'])

const { t, localeCode } = useLocale()
const { show: showToast } = useUiToast()

// 2026-12-01 修复：商家/客服回复后【联系商家】入口要显示未读数红标。
// 与【客服】入口共用同一份未读数据与同一个轮询（composables/useChatUnread）。
//
// 2026-12-03 修正：红标必须**按商家维度**。此前用全局总和，导致在商家 A 店内收到
// A 的回复后，切到商家 B 的商品详情页角标还挂着，点进去却是与 B 的空会话。
// 现在只认 `merchantUnreadFor(当前商家 slug)`；已读也只清自己的那一条。
const { merchantUnreadFor, markMerchantRead, refresh: refreshUnread } = useChatUnread()

/** 当前面板对应的商家 slug（PDP 传进来的 chatMerchant.slug）。 */
const merchantSlug = computed(() => String(props.merchant?.slug || ''))

const MAX_LENGTH = 2000
const POLL_INTERVAL_MS = 5000
const TITLE_ID = 'merchant-chat-title'
const INPUT_ID = 'merchant-chat-input'

const threadId = ref('')
const messages = ref([])
const loading = ref(false)
const loadError = ref(false)
const blocked = ref(false)
const authRequired = ref(false)
const sending = ref(false)
const composeError = ref('')
const draft = ref('')
// 文档07 S-32：会话是否已被 Crisp 侧删除（只提示一次，见 endSession）。
const sessionEnded = ref(false)

// C2-06 图片附件（与平台客服同一套 composable）。
const upload = useChatUpload()
const { attachments, notice: uploadNotice, readyUrls, canAddMore } = upload
const fileInputEl = ref(null)

// X2-02 图片查看器。
const lightboxOpen = ref(false)
const lightboxImages = ref([])
const lightboxIndex = ref(0)

function openImages(urls, index = 0) {
  lightboxImages.value = urls
  lightboxIndex.value = index
  lightboxOpen.value = true
}

// C2-11 手动清除：仅清消费者侧显示（软隐藏，按「清除时刻」过滤）。
const clearedAt = ref(0)
const moreOpen = ref(false)
const clearDialogOpen = ref(false)
const clearNotice = ref('')

function clearStorageKey() {
  return `merchant:${String(props.merchant?.slug || '')}`
}

const visibleMessages = computed(() => filterClearedMessages(messages.value, clearedAt.value))

function openMore() {
  moreOpen.value = !moreOpen.value
}

function openClearDialog() {
  moreOpen.value = false
  clearDialogOpen.value = true
}

function cancelClear() {
  clearDialogOpen.value = false
}

function confirmClear() {
  const now = Date.now()
  clearedAt.value = now
  writeClearedAt(clearStorageKey(), now)
  clearDialogOpen.value = false
  clearNotice.value = t('chat.clearDone')
}

const panel = ref(null)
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
let previousActiveElement = null
let previousBodyOverflow = ''
let scrollLocked = false

const canSend = computed(
  () =>
    (Boolean(draft.value.trim()) || readyUrls.value.length > 0) &&
    draft.value.trim().length <= MAX_LENGTH &&
    !sending.value &&
    !loading.value &&
    !loadError.value &&
    !blocked.value &&
    !authRequired.value &&
    Boolean(threadId.value),
)

// 轮询游标 = 最后一条「已确认服务端消息」或「正在发送的乐观消息」的时间。
// 首发慢 POST（真实 Crisp 约 3.7s）时游标不能为空，否则轮询会拉全量历史，
// 与本地乐观气泡撞出重复；失败的乐观气泡不推进游标（避免时钟偏差吞消息）。
const pollCursor = computed(() => {
  let bestTs = 0
  let bestValue = ''
  for (const message of messages.value) {
    if (!message.created_at) continue
    if (!message.serverId && !message.pending) continue
    const ts = Date.parse(message.created_at)
    if (Number.isNaN(ts)) continue
    if (ts >= bestTs) {
      bestTs = ts
      bestValue = message.created_at
    }
  }
  return bestValue
})

function chatUrl(path) {
  return `/api/v1/account/merchant-chat${path}`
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
  return $fetch(chatUrl(path), {
    method: 'POST',
    body,
    credentials: 'include',
    headers: { 'X-CSRFToken': token, 'Content-Type': 'application/json' },
    ignoreResponseError: true,
  })
}

// 轮询/对账专用：同时带回 HTTP 状态码。S-32 之后详情接口对已删会话返回 **404**，
// 需要按「该会话已结束」处理（而不是当通用错误重试/弹加载失败）。
async function getJsonWithStatus(path) {
  let httpStatus = 0
  const payload = await $fetch(chatUrl(path), {
    credentials: 'include',
    ignoreResponseError: true,
    onResponse: (context) => {
      httpStatus = context?.response?.status || 0
    },
  })
  return { payload, httpStatus }
}

// 401/403 是账号状态问题，不是网络错误：分别落到登录提示 / 白名单提示。
function handleAccessError(payload) {
  const code = payload?.error?.code
  if (code === 'NOT_WHITELISTED') {
    blocked.value = true
    stopPolling()
    emit('blocked')
    return true
  }
  if (code === 'BUYER_AUTH_REQUIRED') {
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
    // 批次 AA：平台客服在 Crisp 的人工回复回传为 sender_kind=support，单独标记。
    support: raw.sender_kind === 'support',
    body: raw.body || '',
    // 需求 2：商家端可以发图片，买家侧同步展示（图片消息可能没有文字）。
    // C2-06：本条消息可带多图（image_urls），兼容老的单图字段 image_url。
    imageUrls: messageImageUrls(raw),
    created_at: raw.created_at || '',
    pending: false,
    failed: false,
  }
}

// 去重键：已确认消息用服务端 id，乐观气泡用客户端 id（需求 19 修复）。
function messageIdentity(message) {
  if (message.serverId) return `srv:${message.serverId}`
  return message.clientId ? `cli:${message.clientId}` : ''
}

function removeMessage(message) {
  messages.value = messages.value.filter((item) => item !== message)
}

// 同一 serverId 只保留一条（轮询/POST 返回同时到达时的兜底）。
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

// 轮询拿到服务端消息时：已存在跳过；否则若与某条乐观气泡同文且同为买家
// 发出，则「认领」该气泡（原地补 serverId），绝不额外 append 一条。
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
  for (const raw of incoming) {
    changed = applyServerMessage(raw) || changed
  }
  return changed
}

async function init() {
  const slug = String(props.merchant?.slug || '')
  threadId.value = ''
  messages.value = []
  loading.value = true
  loadError.value = false
  blocked.value = false
  authRequired.value = false
  composeError.value = ''
  sessionEnded.value = false
  if (!slug) {
    loading.value = false
    loadError.value = true
    return
  }
  try {
    // 幂等 get-or-create：同一买家对同一商家永远拿到同一个会话。
    const created = await postJson('/threads', { merchant: slug, product: props.product || '' })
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
    const { payload, httpStatus } = await getJsonWithStatus(`/threads/${id}/messages`)
    // S-32：接口返回 404 = 这条会话已被删除 → 按「已结束」处理，不弹加载失败。
    if (isSessionGone(payload, httpStatus)) {
      endSession()
      return
    }
    if (payload?.error) {
      if (!handleAccessError(payload)) loadError.value = true
      return
    }
    messages.value = (payload?.messages || []).map(serverMessage)
    // 打开会话即已读（后端 GET /messages 已清零 buyer_unread）：红标同步归 0。
    // 只清当前商家（别的商家未读不受影响，切回去仍各自显示）。
    markMerchantRead(merchantSlug.value)
    // C2-11：商家会话**不按时间自动清理**，只应用「用户手动清除」的软隐藏标记。
    clearedAt.value = readClearedAt(clearStorageKey())
    clearNotice.value = ''
    startPolling()
    // 问题 1：打开会话直接停在最新一条（贴底），图片 onload 后还会再贴一次。
    listPinned.value = true
    await scrollToBottom({ force: true })
    await nextTick()
    if (!blocked.value && !authRequired.value) inputEl.value?.focus?.()
  } catch {
    loadError.value = true
  } finally {
    loading.value = false
  }
}

// 发送（含失败重试）共用：POST 返回优先按 serverId 找到已有气泡（轮询可能
// 先到并已认领），否则按 clientId 原地替换该乐观气泡——绝不再 append 一条。
async function deliver(message) {
  message.pending = true
  message.failed = false
  composeError.value = ''
  try {
    const payload = await postJson(`/threads/${threadId.value}/messages`, {
      body: message.body,
      product: props.product || '',
      // C2-06：图片以 URL 数组随同一条消息发送。
      image_urls: message.imageUrls || [],
    })
    if (payload?.error) {
      handleAccessError(payload)
      if (!message.serverId) {
        message.pending = false
        message.failed = true
      }
      composeError.value = t('chat.sendFailed')
      return
    }
    const raw = payload?.message
    if (raw?.id !== undefined && raw?.id !== null) {
      const existing = messages.value.find((item) => item.serverId === raw.id)
      const target = messages.value.find((item) => item.clientId === message.clientId) || message
      if (existing && existing !== target) {
        // 轮询已经渲染了这条服务端消息：丢弃本地占位，只保留一条。
        removeMessage(target)
        Object.assign(existing, serverMessage(raw, existing.clientId))
      } else {
        Object.assign(target, serverMessage(raw, target.clientId))
      }
      pruneDuplicateMessages()
    } else if (!message.serverId) {
      message.pending = false
    }
  } catch {
    if (!message.serverId) {
      message.pending = false
      message.failed = true
    }
    composeError.value = t('chat.sendFailed')
  }
}

async function send() {
  const body = draft.value.trim()
  // C2-06：图片也可单独成条（图片在前、文字在后）。
  const images = [...readyUrls.value]
  if ((!body && !images.length) || !threadId.value || sending.value) return
  if (body.length > MAX_LENGTH) {
    composeError.value = t('chat.tooLong', { max: MAX_LENGTH })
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
  draft.value = ''
  upload.clear()
  // 问题 1：用户主动发送 → 永远滚到底部（不看贴底状态）。
  await scrollToBottom({ force: true })
  try {
    await deliver(optimistic)
  } finally {
    sending.value = false
  }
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
// WS 事件未上线 → 每次轮询再做一次**全量对账**（见 utils/chatSync）：
//   · 本地有、服务端快照没有的已确认气泡 → 移除（保持滚动位置不跳）；
//   · 会话整体消失（THREAD_NOT_FOUND）→ 关闭面板并提示「该会话已结束」。
// 幂等：会话已结束标记只消费一次（反复 diff 不重复提示）。

function endSession() {
  if (sessionEnded.value) return
  sessionEnded.value = true
  stopPolling()
  threadId.value = ''
  messages.value = []
  emit('close')
  showToast(t('chat.sessionEnded'))
}

async function reconcile() {
  const id = threadId.value
  if (!id) return
  const { payload, httpStatus } = await getJsonWithStatus(`/threads/${id}/messages`)
  // S-32：详情 404（会话被物理删除）→ 关面板 + 提示一次。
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
  // 保持滚动不跳：原本贴底就继续贴底，用户上翻过就恢复原位置。
  if (!el) return
  if (wasPinned) el.scrollTop = el.scrollHeight
  else el.scrollTop = previousScrollTop
}

async function poll() {
  if (!threadId.value || pollInFlight || typeof document === 'undefined' || document.hidden) return
  pollInFlight = true
  try {
    const after = pollCursor.value
    const query = after ? `?after=${encodeURIComponent(after)}` : ''
    const { payload, httpStatus } = await getJsonWithStatus(
      `/threads/${threadId.value}/messages${query}`,
    )
    if (isSessionGone(payload, httpStatus)) {
      endSession()
      return
    }
    if (payload?.error) {
      if (payload.error.code === 'NOT_WHITELISTED') handleAccessError(payload)
      return
    }
    if (mergeMessages(payload?.messages || [])) {
      // 面板开着就是"看过了"：后端也随 GET /messages 清零了未读。
      markMerchantRead(merchantSlug.value)
      await scrollToBottom()
    }
    await reconcile()
  } catch {
    // 轮询失败静默，下一轮再试，避免每 5s 弹一次错误。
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
  // 问题 1：默认只在「原本贴底」时贴底；打开会话/主动发送用 force 强制到底。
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

function close() {
  emit('close')
}

function lockScroll() {
  if (typeof document === 'undefined' || scrollLocked) return
  previousBodyOverflow = document.body.style.overflow
  document.body.style.overflow = 'hidden'
  scrollLocked = true
}

function unlockScroll() {
  if (typeof document === 'undefined' || !scrollLocked) return
  document.body.style.overflow = previousBodyOverflow
  scrollLocked = false
}

function restoreFocus() {
  const target = previousActiveElement
  previousActiveElement = null
  if (target && typeof target.focus === 'function' && document.contains(target)) {
    target.focus()
  }
}

function onKeydown(event) {
  if (!props.open) return
  if (event.key === 'Escape') {
    // 看图（X2-02）时 Esc 只关查看器，不关面板。
    if (lightboxOpen.value) return
    event.preventDefault()
    if (clearDialogOpen.value) {
      clearDialogOpen.value = false
      return
    }
    if (moreOpen.value) {
      moreOpen.value = false
      return
    }
    close()
    return
  }
  if (event.key !== 'Tab' || !panel.value) return
  const focusable = [
    ...panel.value.querySelectorAll(
      'a[href], button:not([disabled]), textarea:not([disabled]), input:not([disabled])',
    ),
  ]
  if (!focusable.length) return
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

// Enter 发送、Shift+Enter 换行；输入法合成中的 Enter 不发送。
function onComposerKeydown(event) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return
  event.preventDefault()
  send()
}

function onVisibilityChange() {
  if (typeof document !== 'undefined' && !document.hidden && props.open) poll()
}

watch(
  () => props.open,
  async (isOpen) => {
    if (typeof document === 'undefined') return
    if (isOpen) {
      previousActiveElement = document.activeElement
      lockScroll()
      await nextTick()
      closeButton.value?.focus?.()
      init()
      return
    }
    stopPolling()
    unlockScroll()
    restoreFocus()
    threadId.value = ''
    messages.value = []
    listPinned.value = true
    loading.value = false
    loadError.value = false
    blocked.value = false
    authRequired.value = false
    composeError.value = ''
    sessionEnded.value = false
    draft.value = ''
    moreOpen.value = false
    clearDialogOpen.value = false
    lightboxOpen.value = false
    upload.clear()
    // 关闭后对一次未读数（会话期间商家可能又发了消息）。
    refreshUnread()
  },
  { immediate: true },
)

// ---------------------------- 入口未读红标（2026-12-01） ----------------------------
// 【联系商家】按钮的标记由 PDP 页面渲染（不在本次改动范围），所以这里不复制一份
// 按钮，只把未读数写到它的 `data-unread` 上，再用本 SFC 的非 scoped 样式把红标
// 画在按钮右上角（按钮自身 position: fixed，绝对定位的 ::after 天然贴合）。
const ENTRY_SELECTOR = '[data-testid="pdp-contact-seller"]'
let entryObserver = null
let entrySyncTimer = null

function applyEntryBadge() {
  entrySyncTimer = null
  if (typeof document === 'undefined') return
  const entry = document.querySelector(ENTRY_SELECTOR)
  if (!entry) return
  // 只取当前页面商家的未读：切到别的商家 → 0 → 角标消失；切回 A → 恢复 A 的数字。
  // （无障碍文案由 PDP 自己的 computed 渲染，这里不重复写 aria-label，避免双写打架。）
  const count = merchantUnreadFor(merchantSlug.value)
  if (count > 0) {
    entry.setAttribute('data-unread', count > 99 ? '99+' : String(count))
  } else {
    entry.removeAttribute('data-unread')
  }
}

// 合并同一帧内的多次触发（子节点变动 / 数字变化都可能连续来几发）。
function scheduleEntryBadgeSync() {
  if (typeof document === 'undefined' || entrySyncTimer) return
  entrySyncTimer = setTimeout(applyEntryBadge, 0)
}

// 未读数字变了、或者页面换到另一个商家（slug 变化）都要重画一次角标。
watch([() => merchantUnreadFor(merchantSlug.value), merchantSlug], scheduleEntryBadgeSync)

// 入口随商品详情异步出现（`v-if="canContactSeller"`）→ 监听 body 新增节点补齐；
// 只观察 childList（不观察 attributes），设置属性不会引发回调死循环。
function watchEntryBadge() {
  if (typeof document === 'undefined') return
  applyEntryBadge()
  if (typeof MutationObserver === 'undefined') return
  entryObserver = new MutationObserver(scheduleEntryBadgeSync)
  entryObserver.observe(document.body, { childList: true, subtree: true })
}

function releaseEntryBadge() {
  entryObserver?.disconnect()
  entryObserver = null
  if (entrySyncTimer) {
    clearTimeout(entrySyncTimer)
    entrySyncTimer = null
  }
  if (typeof document !== 'undefined') {
    const entry = document.querySelector(ENTRY_SELECTOR)
    entry?.removeAttribute('data-unread')
  }
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  document.addEventListener('visibilitychange', onVisibilityChange)
  watchEntryBadge()
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  stopPolling()
  unlockScroll()
  releaseEntryBadge()
})
</script>

<template>
  <Transition name="chat-drawer">
    <div v-if="open" class="merchant-chat">
      <div class="merchant-chat__backdrop" @click="close"></div>
      <section
        ref="panel"
        class="merchant-chat__panel"
        role="dialog"
        aria-modal="true"
        :aria-labelledby="TITLE_ID"
      >
        <header class="merchant-chat__head">
          <span class="merchant-chat__avatar">
            <img
              v-if="merchant?.avatar_url"
              :src="merchant.avatar_url"
              :alt="merchant.display_name || ''"
            />
            <template v-else>{{ String(merchant?.display_name || '?').slice(0, 1) }}</template>
          </span>
          <div class="merchant-chat__head-text">
            <h2 :id="TITLE_ID">{{ merchant?.display_name || t('chat.title') }}</h2>
            <p>{{ t('chat.subtitle') }}</p>
          </div>
          <!-- C2-11：【更多】里放【清除】（仅清消费者侧显示，二次确认）。 -->
          <div class="merchant-chat__more">
            <button
              class="merchant-chat__more-btn"
              type="button"
              :aria-label="t('chat.more')"
              :aria-expanded="moreOpen"
              data-testid="merchant-chat-more"
              @click="openMore"
            >
              ⋯
            </button>
            <div v-if="moreOpen" class="merchant-chat__more-menu" role="menu">
              <button
                class="merchant-chat__more-item"
                type="button"
                role="menuitem"
                data-testid="merchant-chat-clear"
                @click="openClearDialog"
              >
                {{ t('chat.clear') }}
              </button>
            </div>
          </div>
          <button
            ref="closeButton"
            class="merchant-chat__close"
            type="button"
            :aria-label="t('chat.close')"
            @click="close"
          >
            <svg viewBox="0 0 20 20" width="20" height="20" aria-hidden="true">
              <path
                d="m5.832 5.833 8.333 8.334m-8.333 0 8.333-8.334"
                fill="none"
                stroke="currentColor"
                stroke-width="1.5"
                stroke-linecap="round"
              />
            </svg>
          </button>
        </header>

        <div
          ref="listEl"
          class="merchant-chat__messages"
          role="log"
          aria-live="polite"
          :aria-label="t('chat.messagesAria')"
          @scroll.passive="onListScroll"
        >
          <p v-if="loading" class="merchant-chat__status" role="status">
            {{ t('chat.loading') }}
          </p>
          <div v-else-if="blocked" class="merchant-chat__notice" role="alert">
            {{ t('chat.notWhitelisted') }}
          </div>
          <div v-else-if="authRequired" class="merchant-chat__notice" role="alert">
            <p>{{ t('chat.signInRequired') }}</p>
            <NuxtLink class="merchant-chat__link" to="/auth/login" @click="close">
              {{ t('header.signIn') }}
            </NuxtLink>
          </div>
          <div v-else-if="loadError" class="merchant-chat__notice" role="alert">
            <p>{{ t('chat.loadFailed') }}</p>
            <button class="merchant-chat__retry" type="button" @click="init">
              {{ t('chat.retry') }}
            </button>
          </div>
          <template v-else>
            <p v-if="!visibleMessages.length" class="merchant-chat__status" role="status">
              {{ t('chat.empty') }}
            </p>
            <p v-if="clearNotice" class="merchant-chat__status" role="status">
              {{ clearNotice }}
            </p>
            <div
              v-for="message in visibleMessages"
              :key="message.key"
              class="merchant-chat__row"
              :class="{ 'merchant-chat__row--mine': message.mine }"
            >
              <div
                class="merchant-chat__bubble"
                :class="{
                  'merchant-chat__bubble--mine': message.mine,
                  'merchant-chat__bubble--support': message.support,
                  'merchant-chat__bubble--pending': message.pending,
                  'merchant-chat__bubble--failed': message.failed,
                }"
              >
                <p v-if="message.support" class="merchant-chat__tag">
                  {{ t('chat.supportLabel') }}
                </p>
                <!-- C2-06：图片消息在气泡内等比缩放，点击进大图查看器（多图可切换）。 -->
                <div v-if="message.imageUrls?.length" class="merchant-chat__images">
                  <button
                    v-for="(url, imageIndex) in message.imageUrls"
                    :key="url"
                    class="merchant-chat__image-btn"
                    type="button"
                    :aria-label="t('media.imageLabel')"
                    @click="openImages(message.imageUrls, imageIndex)"
                  >
                    <img
                      class="merchant-chat__image"
                      :src="url"
                      :alt="t('media.imageLabel')"
                      loading="lazy"
                      @load="onMessageImageLoad"
                    />
                  </button>
                </div>
                <p v-if="message.body" class="merchant-chat__text">{{ message.body }}</p>
                <p class="merchant-chat__meta">
                  <span>{{ formatTime(message.created_at) }}</span>
                  <button
                    v-if="message.failed"
                    class="merchant-chat__retry merchant-chat__retry--inline"
                    type="button"
                    @click="retry(message)"
                  >
                    {{ t('chat.sendFailed') }}
                  </button>
                </p>
              </div>
            </div>
          </template>
        </div>

        <footer
          v-if="!blocked && !authRequired"
          class="merchant-chat__compose"
          @dragover.prevent
          @drop.prevent="upload.onDrop($event)"
          @paste="upload.onPaste($event)"
        >
          <!-- C2-06：待发图片托盘（点击选择 / 拖拽入框 / 粘贴截图）；上传中显示进度，
               失败可重试，不阻塞文字发送。 -->
          <div v-if="attachments.length" class="merchant-chat__tray" data-testid="merchant-chat-tray">
            <figure
              v-for="item in attachments"
              :key="item.id"
              class="merchant-chat__thumb"
              :class="{ 'merchant-chat__thumb--error': item.status === 'error' }"
            >
              <img v-if="item.previewUrl" :src="item.previewUrl" alt="" />
              <span v-if="item.status === 'uploading'" class="merchant-chat__thumb-progress">
                {{ item.progress }}%
              </span>
              <button
                v-if="item.status === 'error'"
                class="merchant-chat__thumb-retry"
                type="button"
                @click="upload.retryAttachment(item.id)"
              >
                {{ t('media.uploadFailed') }}
              </button>
              <button
                class="merchant-chat__thumb-remove"
                type="button"
                :aria-label="t('media.removeImage')"
                @click="upload.removeAttachment(item.id)"
              >
                ×
              </button>
            </figure>
          </div>
          <label class="visually-hidden" :for="INPUT_ID">{{ t('chat.messageAria') }}</label>
          <textarea
            :id="INPUT_ID"
            ref="inputEl"
            v-model="draft"
            class="merchant-chat__input"
            v-bind="noAutofill"
            rows="2"
            :maxlength="MAX_LENGTH"
            :placeholder="t('chat.placeholder')"
            @keydown="onComposerKeydown"
          ></textarea>
          <div class="merchant-chat__compose-row">
            <button
              class="merchant-chat__image-add"
              type="button"
              :disabled="!canAddMore || loading || !threadId"
              :aria-label="t('media.addImage')"
              :title="t('media.addImage')"
              data-testid="merchant-chat-image-open"
              @click="fileInputEl?.click?.()"
            >
              {{ t('media.addImage') }}
            </button>
            <input
              ref="fileInputEl"
              class="visually-hidden"
              type="file"
              accept="image/jpeg,image/png,image/webp"
              multiple
              data-testid="merchant-chat-image-input"
              @change="upload.addFiles($event.target.files); $event.target.value = ''"
            />
            <span class="merchant-chat__count">{{ draft.length }}/{{ MAX_LENGTH }}</span>
            <button class="merchant-chat__send" type="button" :disabled="!canSend" @click="send">
              {{ sending ? t('chat.sending') : t('chat.send') }}
            </button>
          </div>
          <p v-if="composeError" class="merchant-chat__error" role="alert">{{ composeError }}</p>
          <p v-if="uploadNotice" class="merchant-chat__error" role="alert" data-testid="merchant-chat-upload-notice">
            {{ uploadNotice }}
          </p>
        </footer>
      </section>

      <!-- C2-11：清除二次确认（说清「仅清除你这边看到的记录，商家侧不受影响」）。 -->
      <div
        v-if="clearDialogOpen"
        class="merchant-chat__dialog"
        role="dialog"
        aria-modal="true"
        data-testid="merchant-chat-clear-dialog"
        @click.self="cancelClear"
      >
        <div class="merchant-chat__dialog-card">
          <h3 class="merchant-chat__dialog-title">{{ t('chat.clearTitle') }}</h3>
          <p class="merchant-chat__dialog-text">{{ t('chat.clearBody') }}</p>
          <div class="merchant-chat__dialog-actions">
            <button type="button" data-testid="merchant-chat-clear-cancel" @click="cancelClear">
              {{ t('chat.clearCancel') }}
            </button>
            <button
              type="button"
              class="merchant-chat__dialog-danger"
              data-testid="merchant-chat-clear-confirm"
              @click="confirmClear"
            >
              {{ t('chat.clearConfirm') }}
            </button>
          </div>
        </div>
      </div>

      <!-- X2-02：图片查看器。 -->
      <ImageLightbox
        :open="lightboxOpen"
        :images="lightboxImages"
        :index="lightboxIndex"
        @update:index="lightboxIndex = $event"
        @close="lightboxOpen = false"
      />
    </div>
  </Transition>
</template>

<style scoped>
.merchant-chat {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  justify-content: flex-end;
}

.merchant-chat__backdrop {
  position: absolute;
  inset: 0;
  background: rgb(0 0 0 / 50%);
}

/* 右侧抽屉：与 AddressDrawer 同一动效/阴影口径，宽度收窄到聊天场景。 */
.merchant-chat__panel {
  position: relative;
  display: flex;
  flex-direction: column;
  width: min(28rem, 100%);
  height: 100%;
  background: var(--colour-surface);
  box-shadow:
    rgb(0 0 0 / 20%) 0 8px 10px -5px,
    rgb(0 0 0 / 14%) 0 16px 24px 2px,
    rgb(0 0 0 / 12%) 0 6px 30px 5px;
}

.merchant-chat__head {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-shrink: 0;
  padding: 16px 12px 16px 24px;
  border-bottom: 1px solid var(--colour-surface-soft);
}

.merchant-chat__avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 44px;
  height: 44px;
  flex: none;
  overflow: hidden;
  border-radius: 50%;
  background: var(--colour-surface-muted);
  color: var(--colour-text-secondary);
  font-size: 18px;
  font-weight: var(--font-weight-semibold);
}

.merchant-chat__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.merchant-chat__head-text {
  flex: 1;
  min-width: 0;
}

.merchant-chat__head-text h2 {
  margin: 0;
  overflow: visible;
  color: var(--colour-text);
  font-size: var(--font-size-lg);
  font-weight: var(--font-weight-semibold);
  line-height: 1.3;

  white-space: normal;
  word-break: break-word;
}

.merchant-chat__head-text p {
  margin: 2px 0 0;
  color: var(--colour-muted);
  font-size: var(--font-size-xs);
}

.merchant-chat__close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  flex: none;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--colour-text);
  cursor: pointer;
}

.merchant-chat__close:hover {
  background: var(--colour-hover);
}

.merchant-chat__messages {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 12px;
  overflow-y: auto;
  padding: 20px 24px;
}

.merchant-chat__status {
  margin: 16px 0;
  color: var(--colour-muted);
  font-size: var(--font-size-md);
  text-align: center;
}

.merchant-chat__notice {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  margin: auto 0;
  padding: 24px 16px;
  border-radius: var(--radius-md);
  background: var(--colour-surface-soft);
  color: var(--colour-text-secondary);
  font-size: var(--font-size-md);
  text-align: center;
}

.merchant-chat__notice p {
  margin: 0;
}

.merchant-chat__link {
  color: var(--colour-accent);
  font-weight: var(--font-weight-medium);
  text-decoration: none;
}

.merchant-chat__link:hover {
  text-decoration: underline;
}

.merchant-chat__retry {
  padding: 6px 16px;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-sm);
  cursor: pointer;
}

.merchant-chat__retry:hover {
  border-color: var(--colour-accent);
  color: var(--colour-accent);
}

.merchant-chat__retry--inline {
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--colour-error);
  font-size: var(--font-size-xs);
  text-decoration: underline;
}

.merchant-chat__row {
  display: flex;
  justify-content: flex-start;
}

.merchant-chat__row--mine {
  justify-content: flex-end;
}

.merchant-chat__bubble {
  max-width: 82%;
  padding: 10px 12px;
  border-radius: 12px 12px 12px 4px;
  background: var(--colour-surface-soft);
  color: var(--colour-text);
}

.merchant-chat__bubble--mine {
  border-radius: 12px 12px 4px;
  background: var(--colour-accent);
  color: var(--colour-white);
}

/* 批次 AA：平台客服（Crisp 人工回复）气泡——与"商家本人"区分开，浅底 + 左侧色条。 */
.merchant-chat__bubble--support {
  background: var(--colour-surface);
  border-left: 3px solid var(--colour-accent);
  color: var(--colour-text);
}

.merchant-chat__tag {
  margin: 0 0 4px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--colour-accent);
}

.merchant-chat__bubble--pending {
  opacity: 0.65;
}

.merchant-chat__bubble--failed {
  background: var(--colour-error-soft);
  color: var(--colour-text);
}

.merchant-chat__image {
  display: block;
  max-width: min(220px, 100%);
  max-height: 200px;
  border-radius: 8px;
  object-fit: contain;
}

/* C2-06：多图排布 + 点击放大按钮（按钮只包住图片，不改变原有气泡留白）。 */
.merchant-chat__images {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.merchant-chat__image-btn {
  padding: 0;
  border: 0;
  background: none;
  cursor: zoom-in;
}

.merchant-chat__image + .merchant-chat__text {
  margin-top: 6px;
}

.merchant-chat__text {
  margin: 0;
  font-size: var(--font-size-md);
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.merchant-chat__meta {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 6px;
  margin: 4px 0 0;
  color: var(--colour-muted);
  font-size: 11px;
}

.merchant-chat__bubble--mine .merchant-chat__meta {
  color: rgb(255 255 255 / 75%);
}

.merchant-chat__bubble--failed .merchant-chat__meta {
  color: var(--colour-muted);
}

.merchant-chat__compose {
  flex-shrink: 0;
  padding: 12px 24px 20px;
  border-top: 1px solid var(--colour-surface-soft);
}

.merchant-chat__input {
  box-sizing: border-box;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  resize: none;
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-md);
  line-height: 1.5;
}

.merchant-chat__input:focus {
  border-color: var(--colour-text);
  outline: none;
}

.merchant-chat__compose-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 8px;
}

/* C2-06：【添加图片】按钮 + 待发缩略图托盘（上传进度/失败重试/单张移除）。 */
.merchant-chat__image-add {
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-sm);
  cursor: pointer;
}

.merchant-chat__image-add:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.merchant-chat__tray {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 8px;
}

.merchant-chat__thumb {
  position: relative;
  width: 64px;
  height: 64px;
  margin: 0;
  overflow: hidden;
  border: 1px solid var(--colour-border);
  border-radius: 6px;
  background: var(--colour-surface-muted);
}

.merchant-chat__thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}

.merchant-chat__thumb--error {
  border-color: var(--colour-error);
}

.merchant-chat__thumb-progress {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgb(0 0 0 / 45%);
  color: #fff;
  font-size: 12px;
}

.merchant-chat__thumb-retry {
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

.merchant-chat__thumb-remove {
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

/* C2-11：头部【更多 → 清除】与其二次确认弹层。 */
.merchant-chat__more {
  position: relative;
  margin-left: auto;
}

.merchant-chat__more-btn {
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--colour-text-secondary);
  font-size: 20px;
  line-height: 1;
  cursor: pointer;
}

.merchant-chat__more-btn:hover {
  background: var(--colour-hover);
}

.merchant-chat__more-menu {
  position: absolute;
  top: 36px;
  right: 0;
  z-index: 3;
  min-width: 120px;
  padding: 4px;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  box-shadow: 0 8px 24px rgb(0 0 0 / 12%);
}

.merchant-chat__more-item {
  width: 100%;
  padding: 8px 12px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  color: var(--colour-text);
  font: inherit;
  font-size: var(--font-size-md);
  text-align: left;
  cursor: pointer;
}

.merchant-chat__more-item:hover {
  background: var(--colour-hover);
}

.merchant-chat__dialog {
  position: absolute;
  inset: 0;
  z-index: 4;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  background: rgb(0 0 0 / 45%);
}

.merchant-chat__dialog-card {
  width: min(360px, 100%);
  padding: 20px;
  border-radius: var(--radius-md);
  background: var(--colour-surface);
}

.merchant-chat__dialog-title {
  margin: 0 0 8px;
  font-size: var(--font-size-lg);
}

.merchant-chat__dialog-text {
  margin: 0 0 16px;
  color: var(--colour-text-secondary);
  font-size: var(--font-size-sm);
  line-height: 1.5;
}

.merchant-chat__dialog-actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
}

.merchant-chat__dialog-actions button {
  min-height: 36px;
  padding: 0 16px;
  border: 1px solid var(--colour-border-strong, #9a9ca3);
  border-radius: var(--radius-sm);
  background: var(--colour-surface);
  color: var(--colour-text);
  font: inherit;
  cursor: pointer;
}

.merchant-chat__dialog-danger {
  border-color: var(--colour-error) !important;
  color: var(--colour-error) !important;
}

.merchant-chat__count {
  color: var(--colour-muted);
  font-size: var(--font-size-xs);
}

.merchant-chat__send {
  min-width: 96px;
  height: 36px;
  padding: 0 20px;
  border: 0;
  border-radius: var(--radius-sm);
  background: var(--colour-accent);
  color: var(--colour-white);
  font: inherit;
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-medium);
  cursor: pointer;
}

.merchant-chat__send:hover:not(:disabled) {
  background: var(--colour-accent-dark);
}

.merchant-chat__send:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.merchant-chat__error {
  margin: 8px 0 0;
  color: var(--colour-error);
  font-size: var(--font-size-sm);
}

.merchant-chat__close:focus-visible,
.merchant-chat__retry:focus-visible,
.merchant-chat__link:focus-visible,
.merchant-chat__input:focus-visible,
.merchant-chat__send:focus-visible {
  outline: 2px solid var(--colour-focus-ring);
  outline-offset: 2px;
}

.chat-drawer-enter-active,
.chat-drawer-leave-active {
  transition: opacity 225ms cubic-bezier(0.4, 0, 0.2, 1);
}

.chat-drawer-enter-active .merchant-chat__panel,
.chat-drawer-leave-active .merchant-chat__panel {
  transition: transform 225ms cubic-bezier(0, 0, 0.2, 1);
}

.chat-drawer-enter-from,
.chat-drawer-leave-to {
  opacity: 0;
}

.chat-drawer-enter-from .merchant-chat__panel,
.chat-drawer-leave-to .merchant-chat__panel {
  transform: translateX(100%);
}

@media (max-width: 48rem) {
  .merchant-chat__panel {
    width: 100%;
  }

  .merchant-chat__head {
    padding: 12px 8px 12px 16px;
  }

  .merchant-chat__messages {
    padding: 16px;
  }

  .merchant-chat__compose {
    padding: 12px 16px 16px;
  }
}

@media (prefers-reduced-motion: reduce) {
  .chat-drawer-enter-active,
  .chat-drawer-leave-active,
  .chat-drawer-enter-active .merchant-chat__panel,
  .chat-drawer-leave-active .merchant-chat__panel {
    transition: none;
  }
}
</style>

<style>
/* 2026-12-01 修复：PDP 右下角【联系商家】入口的未读红标。
   【联系商家】按钮由 pages/p/[id].vue 渲染（本次改动范围外），所以本组件只把
   未读数写到按钮的 `data-unread` 上，由这条非 scoped 样式在按钮右上角画角标
   （按钮自身 position: fixed，绝对定位的 ::after 天然贴着它）。样式与站头购物车
   角标、【客服】角标同口径：红底白字、胶囊圆角、10px/700。 */
[data-testid='pdp-contact-seller'][data-unread]::after {
  content: attr(data-unread);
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
</style>
