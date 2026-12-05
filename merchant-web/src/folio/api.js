/* eslint-disable no-irregular-whitespace */
// ---------------------------------------------------------------------------
// folio/api.js — 商家端手机版（folio 静态稿直copy 架构）的数据层。
//
// 渲染代码 = 静态稿原码（base-1..4.js + merchant-mobile.js）。本文件只做两件事：
// 1. 把真实 API 响应映射成静态稿全局状态对象的同构字段（products/orders/
//    conversations/systemNotices/withdrawals/balance/...）；
// 2. 用真实 API 版本覆盖静态稿的「动作函数」与「演示持久化」（save/persistV2/
//    OrderLifecycle 模拟轮询/PBKDF2 本地哈希/CSV 导出/演示审核件）。
// 渲染函数与模板字符串除「数据槽位」外一行未动。
// ---------------------------------------------------------------------------
import {
  apiRequest,
  merchantWrite,
  merchantUpload,
  setCurrentShop,
  getCurrentShop,
} from '../lib/api.js'
// G-01：时间显示统一口径（docs/datetime-format.md §2）。本模块同时把
// window.formatDateTime / window.formatDate 挂好，供 folio 经典脚本取用。
import { formatDate, formatDateTime, formatTimeHM } from './datetime.js'
import { streetAddressOf } from './address.js'

// 商城（storefront）地址：单一来源。
// 优先级：构建期 VITE_STOREFRONT_URL > 按 host 推导 > 兜底产线 www。
// 使用点：①头部「切换去商城」redirect_url 缺字段时的兜底；②未登录/登出/
// 空店铺回商城（商家端不再提供登录表单，进商家端唯一入口是购物端
// 【切换商家端】→ POST /account/merchant-console-session 签发 staff 会话）。
export function storefrontUrl() {
  const configured = String(import.meta.env.VITE_STOREFRONT_URL || '').trim().replace(/\/+$/, '')
  if (configured) return configured
  if (typeof location !== 'undefined') {
    const host = location.hostname.toLowerCase()
    // 本地开发：与商家端同 host 的 :3000（storefront dev 端口；m.localhost 手机壳同理）。
    if (host === 'localhost' || host === '127.0.0.1' || host === '[::1]' || host.endsWith('.localhost')) {
      return `${location.protocol}//${location.hostname}:3000`
    }
    // 产线：merchant.joyfumi.com / m.joyfumi.com 都回 www 商城。
    if (host.endsWith('joyfumi.com')) return 'https://www.joyfumi.com'
    // dev server 下的其它 host（手机经局域网 IP 访问 vite，如 192.168.1.165:5174）：
    // 回同 host 的 :3000 商城，不能落到产线 www（2026-12-05：未登录被踢到产线商城）。
    if (import.meta.env.DEV) return `${location.protocol}//${location.hostname}:3000`
  }
  return 'https://www.joyfumi.com'
}
const STOREFRONT_URL = storefrontUrl()

// C2-07：无论后端 redirect_url 指向哪个来源页，切回购物端一律落首页 '/'，
// 只保留 handoff 查询参数（购物端首页负责兑换登录态）。
function storefrontHomeUrl(redirectUrl) {
  const fallback = STOREFRONT_URL
  const raw = String(redirectUrl || fallback || '').trim()
  if (!raw) return '/'
  try {
    const url = new URL(raw, typeof location === 'undefined' ? fallback : location.href)
    url.pathname = '/'
    url.hash = ''
    return url.toString()
  } catch {
    return fallback
  }
}

// 静态稿会把演示数据写进 localStorage；启动时全部清掉并停用写入口。
const DEMO_STORAGE_KEYS = [
  'balance', 'listed', 'joined', 'sent', 'read',
  'withdrawalsV2', 'chatsV2', 'readNoticesV2', 'merchantV2Seed',
  'followerStateV1', 'followerPreview30V1', 'shipmentDatesV1',
  'reviewRepliesV1', 'supportMessagesV1', 'walletSecurityV1', 'shopProfileV1',
  'afterRowsV2', 'afterAuditV2', 'resetRequestV2', 'passwordGuardV2',
  'payoutExamplesV2', 'followerAuditV2', 'shippingAuditV2',
  'platformProductReviewsV1', 'merchantOrderSyncV2', 'orderLifecycleV3',
  'merchantOrderSubmissionsV3', 'merchantReferralRecords', 'merchantReferralRules',
  'merchantReferralBindings', 'merchantReferralCodeDirectoryV1',
  'appliedReferralReceipts', 'merchantLastActiveV1',
]

function wipeDemoStorage() {
  for (const key of Object.keys(window.localStorage)) {
    if (DEMO_STORAGE_KEYS.includes(key) || key.startsWith('confirmationReceiptsV2_') || key.startsWith('appliedConfirmationReceiptsV2_')) {
      window.localStorage.removeItem(key)
    }
  }
}

// ---------------------------------------------------------------------------
// 内部数据仓库
// ---------------------------------------------------------------------------
// 列表分页口径与静态稿一致：商品/店铺商品/钱包流水每页 8 条，订单每页 8 条。
// 所有列表都由服务端 page/page_size 驱动，本地不再切片（pageWindow 只负责页码窗口）。
const PAGE_SIZE = 8
const ORDERS_PAGE_SIZE = 8

function emptyPage() {
  return { items: [], total: 0, page: 1, size: PAGE_SIZE, loading: false, stale: false }
}

const state = {
  merchant: null,
  shops: [],
  overview: null,
  charts: { week: null, month: null },
  wallet: null,
  entries: [],
  withdrawalsApi: [],
  withdrawalsDraft: [],
  deposit: null,
  depositItems: [],
  catalogPage: { ...emptyPage(), q: '', category: '全部品类' },
  listingsPage: { ...emptyPage(), q: '', category: '全部品类' },
  ordersPage: {
    ...emptyPage(),
    size: ORDERS_PAGE_SIZE,
    counts: {},
    q: '',
    status: '全部订单',
    start: '',
    end: '',
  },
  entriesPage: { ...emptyPage(), kindLabel: '全部类型' },
  catalogMode: 'catalog',
  catalogCount: 0,
  afterSales: [],
  // 售后中心的加载/失败态：失败要渲染 error 空态 + 【重新加载】，不能当成「暂无数据」。
  afterSalesError: '',
  afterSalesLoading: false,
  activities: [],
  notifications: [],
  conversations: [],
  // 需求 3（2026-11-29）：买家↔商家会话（/merchant/chats）与平台客服会话
  // （/merchant/conversations）分开拉；商家端消息中心两者合并成一个列表。
  chatThreads: [],
  supportConvId: '',
  // 平台客服会话未读数（/merchant/conversations 里 PLATFORM_SUPPORT 那一条）。
  supportUnread: 0,
  // /merchant/conversations 顶层 support_unread（null = 后端未提供，回落行内 unread）。
  supportUnreadApi: null,
  referral: null,
  referralRecords: [],
  reviews: [],
  productIds: [],
  convLoaded: {},
  // 多规格一致化（2026-11-29 R1）：上架中心卡片的「N 个规格」徽标数据源。
  // 后端契约下发 listable_sku_count / sku_total 时直接用；接口尚未升级时
  // 用详情接口兜底一次并缓存在这里（只对当页缺字段的商品发请求）。
  specCounts: {},
  specCountsLoading: {},
  // 当前详情弹层对应的商品 id（异步规格回填时防止写进别的商品弹层）。
  detailFor: '',
  // 需求 3：买家↔商家会话当前已加载的会话 id（切换会话即重拉，刷新商品上下文）。
  threadLoadedFor: '',
  reviewDetailLoaded: {},
  // batch4（2026-12-03 用户实测）：当前打开的高评详情对应的图片草稿 key。
  // 关闭弹窗即丢弃该条待发草稿（文字由 closeModal 清空，图片/上传态在这里清）。
  activeReviewKey: '',
  // 关闭详情时被丢弃的草稿 key：晚到的上传回包会再次 push 到同一数组，
  // 下次打开该条详情时再清一次，保证重开一定是干净状态。
  reviewDiscardKey: '',
  categories: [],
  // 文档05：订单详情（GET /merchant/orders/<子单号>）按单缓存，页面切换不重复拉。
  orderDetails: {},
  // 详情缓存写入时间（2026-12-01）：管理端推进物流节点后，商家端不能一直吃
  // 老缓存（现场症状：管理端已到【网点】，商家端还显示【待出库】）。超过
  // ORDER_DETAIL_TTL_MS 再次进入详情页就强制重拉，且切 tab 回到详情页必拉。
  orderDetailFetchedAt: {},
  orderDetailLoading: {},
  orderDetailError: {},
  // 文档05：发货失败原因按订单暂存，重渲染后仍显示在按钮旁（不只靠 toast）。
  shipErrors: {},
  // 文档05 S2-05：资金明细合并行的展开态（按服务端行 id 记，重新渲染后保持）。
  openEntries: new Set(),
  // 2026-12-01 用户实测：订单列表「商品」列的展开态（按子单号记）。
  // 交互与样式复用资金明细合并行（.wallet-entry-toggle / .wallet-detail-row）。
  openOrderItems: new Set(),
  // 订单商品总件数缓存：列表接口没给 total_quantity 时，用详情 items 求和后回填，
  // 保证「点过展开/进过详情」的行之后数量列一直是对的（不必等后端发版）。
  orderQty: {},
  // 左侧导航切页时间戳（每个 route 一次）：30s 内切回复用缓存，超时重新拉数。
  pageLoadedAt: {},
  // 文档05 S2-12：聊天待发送图片（单条 ≤9 张；每项 {key,file,url,localUrl,busy,failed}）。
  chatDrafts: [],
  // 消息中心进入态（2026-12-01 体验修复）：切到消息中心时先渲染 loading 骨架，
  // 会话/消息数据重拉完成后再一次性渲染真实内容，避免「先闪空/旧消息再排好」。
  chatEntering: false,
  // batch4（2026-12-03）：手机壳的「打开会话」标记（shell.dataset.view='thread'）是在
  // render 之后才由 merchant-mobile.js 写入的，api.js 的 maybeLoadThread 先跑会误判为
  // 列表态 → 不拉详情（用户实测：切会话先只看到最后一条，过一会儿才补齐历史）。
  // 这里用显式意图标记，点会话即置 true，离开消息中心复位。
  chatThreadWanted: false,
  // S-32（2026-12-02）：当前打开的会话在 Crisp 里被删掉后，聊天区显示「该会话已结束」
  // 空态并退回会话列表（不自动落到别的会话、不留空白页）；点任意会话即清除。
  chatNoSelection: false,
  // 消息发送锁定（2026-12-01 体验修复）：sendChat 进行中为 true，按钮禁用 + 「发送中…」，
  // 上传中/投递中都不允许重复点击。
  chatSending: false,
}

// 这些全局变量由静态稿 base-3.js 的分页模板读取（页码窗口/总数/加载态）。
// 模块是严格模式，必须显式挂到 window 上，classic script 才能按标识符解析。
window.cataloguePages = 1
window.catalogueTotal = 0
window.catalogueCount = 0
window.catalogueLoading = false
window.shopPages = 1
window.shopTotal = 0
window.shopLoading = false
window.ordersPages = 1
window.ordersTotal = 0
window.ordersPageNo = 1
window.ordersLoading = false
window.ordersPageSize = 8
window.walletPages = 1
window.walletTotal = 0
window.walletLoading = false
window.walletPageSize = 8

// ---------------------------------------------------------------------------
// 格式化工具
// ---------------------------------------------------------------------------
// 2026-12-01：时间展示统一按平台时区（后端 TIME_ZONE=Europe/London）。后端返回
// 平台时区的 ISO，展示一律字符串切片（fmtDT），不得用 new Date() 转浏览器时区；
// 少数「演示用当前时间」也只按平台时区格式化。
const PLATFORM_TIME_ZONE = 'Europe/London'

const num = (v) => {
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}

// G-01（2026-12-02，docs/datetime-format.md §2/§4）：时间只**重排格式**，不做
// 时区换算——后端 iso() 给的是平台时区（Europe/London）墙上时间。zh/ja/ko →
// `YYYY-MM-DD HH:mm`，其它语言 → `DD/MM/YYYY HH:mm`；解析不出原样透传。
// 2026-12-04（用户口径）：展示一律到分钟，**不显示秒**。
// 界面语言取 localStorage['joybuy.merchant.locale']（商家端语言键），缺失退回 <html lang>。
function uiLocale() {
  try {
    return window.localStorage.getItem('joybuy.merchant.locale') || document.documentElement.lang || 'zh-CN'
  } catch {
    return 'zh-CN'
  }
}

function fmtDT(iso) {
  if (!iso) return ''
  const s = String(iso)
  // 幂等：已经是本口径产物的字符串直接透传。否则 fmtDT(fmtDT(x)) 会把
  // `DD/MM/YYYY` 再当 Date 解析一次（JS 按美式 MM/DD 处理），日/月被对调。
  // 2026-12-04：只透传到分钟的产物；带秒的旧串交给 formatDateTime 重新排版（去秒）。
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(s) || /^\d{2}\/\d{2}\/\d{4} \d{2}:\d{2}$/.test(s)) return s
  return formatDateTime(iso, uiLocale())
}
// 供 folio 经典脚本（base-*.js）渲染本地时间串时复用同一个入口，禁止再写就地截断。
if (typeof window !== 'undefined') window.fmtDT = fmtDT

// 2026-12-03（第二轮需求 D）：聊天消息气泡时间只显示 HH:mm。渲染层调用，
// 不改变各数据源里保存的完整时间（其它页面仍用 fmtDT）。
function fmtHM(value) {
  if (!value) return ''
  return formatTimeHM(value)
}

// 活动起止日期的单侧文案（2026-12-03 用户实测：英文界面显示 `2026.11.21 — 2026.12.05`）。
// 口径按 docs/datetime-format.md §4：zh/ja/ko → `YYYY.MM.DD`（保持原样），
// 其它语言 → `DD/MM/YYYY`；带时分时时间部分原样保留（如 `21/11/2026 10:00`）。
function activityDateText(raw) {
  const s = String(raw == null ? '' : raw)
  if (!s) return ''
  if (/^(zh|ja|ko)/i.test(String(uiLocale() || 'zh'))) return s.replace(/-/g, '.')
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/)
  if (!m) return s
  const time = m[4] ? ` ${m[4]}:${m[5]}` : ''
  return `${m[3]}/${m[2]}/${m[1]}${time}`
}

// 平台时区的「此刻」（Europe/London 墙上时间），交给 fmtDT 统一重排。
// 只用于本地刚发出的消息（后端回包前占位），不参与跨时区换算。
function platformNowText() {
  const wall = new Intl.DateTimeFormat('sv-SE', {
    timeZone: PLATFORM_TIME_ZONE,
    hourCycle: 'h23',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(new Date())
  return fmtDT(wall)
}

function todayStr() {
  // 平台时区的今天（YYYY-MM-DD），不随浏览器时区跨日漂移。
  return new Intl.DateTimeFormat('sv-SE', { timeZone: PLATFORM_TIME_ZONE }).format(new Date())
}

function fmtDateCN(date = new Date()) {
  // 顶部日期标签按平台时区取年月日与星期，不用 getFullYear() 之类浏览器字段。
  const [year, month, day] = new Intl.DateTimeFormat('sv-SE', {
    timeZone: PLATFORM_TIME_ZONE,
  })
    .format(date)
    .split('-')
    .map(Number)
  const weekday = new Intl.DateTimeFormat('zh-CN', {
    timeZone: PLATFORM_TIME_ZONE,
    weekday: 'long',
  }).format(date)
  return `${year}年${month}月${day}日　${weekday}`
}

function moneyNumber(n) {
  // 2026-11-29 用户拍板：商家端金额符号与设计稿一致，统一 `$`（与购物端「全站 $」同口径）。
  return '$ ' + num(n).toLocaleString('en-US', { minimumFractionDigits: 2 })
}

// 无图商品 → 静态稿 art() 八款示意 SVG 的类型映射（现成函数，只喂类型）。
const ART_RULES = [
  [/耳机|电竞耳机/, 'headphones'],
  [/手表|血氧|健康|按摩/, 'watch'],
  [/灯|台灯|电热/, 'lamp'],
  [/音箱|手柄|鼠标|键盘|拓展坞|电脑|笔记本|数码|电子/, 'speaker'],
  [/鞋|靴/, 'shoe'],
  [/杯|壶|奶瓶|护肤|口红|保湿|化妆|美妆|瓶/, 'bottle'],
  [/包|袋|丝巾|开衫|连衣裙|衬衫|夹克|行李箱|箱|收纳|服|宠|猫|狗|婴/, 'bag'],
  [/礼盒|套装|装饰/, 'cup'],
]

function artTypeOf(name) {
  const s = String(name || '')
  for (const [re, type] of ART_RULES) if (re.test(s)) return type
  return 'bag'
}

const WD_STATE = {
  PENDING: '待审核',
  REJECTED: '已打回',
  APPROVED: '审核通过',
  TRANSFERRING: '转账中',
  FAILED: '转账失败',
  // 2026-11-28 用户口径：管理端点【转账成功】后商家端显示「转账成功」（原「已到账」）。
  // 推荐返佣的「已到账」是另一套状态（REF_STATE），不受影响。
  PAID: '转账成功',
}

// 提现「占用余额」的原始枚举（不再拿中文状态做条件判断，避免文案调整后错位）。
const WD_OPEN_STATES = ['PENDING', 'APPROVED', 'TRANSFERRING']

const AFTER_STATE = {
  PENDING: '待处理',
  PROCESSING: '处理中',
  PLATFORM: '平台介入中',
  COMPLETED: '已完成',
  REJECTED: '已驳回',
}

// 支付方式代码 → 展示文案（与 admin-web MerchantOrdersView 同一套口径）。
// 需求 4：订单详情【支付方式】展示真实值；后端 /merchant/orders 回传
// orders.Order.PAYMENT_METHODS 里的代码（BALANCE/VISA/PAYPAL…）。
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
  PAYPAL: 'PayPal',
  REVOLUT_PAY: 'Revolut Pay',
  NEW_PAY: 'NewPay',
  KLARNA: 'Klarna',
  MAESTRO: 'Maestro',
  JCB: 'JCB',
  DISCOVER: 'Discover',
  DINERS: 'Diners Club',
}

// ---------------------------------------------------------------------------
// FolioData — 渲染模板中的「数据槽位」读取口（base-2 的数据位改造指向这里）
// ---------------------------------------------------------------------------
window.FolioData = {
  stats: { today_order_count: 0, credit_score: '0', today_exposure: 0 },
  counts: { pending: 0, pendingShipment: 0, unread: 0 },
  deposit: { balance: 0, statusLabel: '正常', statusHint: '无需补缴' },

  dateLabel() {
    return fmtDateCN(new Date())
  },

  // 设计稿钱包四卡：今日回款 / 店铺总收益（后端 /merchant/wallet 的聚合字段）。
  settlementToday() {
    return num((state.wallet || {}).settlement_today)
  },

  storeProfitTotal() {
    return num((state.wallet || {}).shipping_profit_total)
  },

  // —— 顶部导航徽标（每次 render 现读，不再用首屏快照）——
  // 订单管理 = 未发货订单数（后端 counts.PENDING：已付款且 progress<1）；
  // 消息中心 = 未读会话数合计（打开会话时 base 层清零 + 服务端标记已读）。
  navPendingCount() {
    const counts = (state.ordersPage && state.ordersPage.counts) || {}
    return num(counts.PENDING)
  },

  navUnreadCount() {
    const support = num(state.supportUnread)
    let list = []
    try {
      // base 脚本里的全局 conversations 才是「打开会话即清零」的那份数据；
      // 用 try/catch 兜住脚本尚未加载时的 TDZ。
      if (Array.isArray(conversations)) list = conversations
    } catch {
      // 首帧 base 脚本还没执行，退回接口返回值
    }
    // 平台客服会话不在 conversations 里（置顶单独渲染），单独加它的未读数。
    if (list.length) return list.reduce((sum, c) => sum + num(c.unread), 0) + support
    // 首帧退回接口数据：平台客服会话 + 买家会话（需求 3 后买家会话在 chatThreads）。
    const convs = state.conversations
      .filter((c) => c.kind !== 'PLATFORM_SUPPORT')
      .reduce((sum, c) => sum + num(c.unread), 0)
    const threads = state.chatThreads
      .reduce((sum, t) => sum + num(t.merchant_unread == null ? t.unread : t.merchant_unread), 0)
    return convs + threads + support
  },

  // 平台客服会话未读（手机壳底部模块徽标用，打开会话后归零）。
  supportUnreadCount() {
    return num(state.supportUnread)
  },

  // batch4（2026-12-03）：活动参与记录的真实参与时间。
  // 中文 = YYYY-MM-DD，其余语言 = DD/MM/YYYY（docs/datetime-format.md §4）。
  // 取后端 joined_at；老数据/未参与回落「—」。
  activityJoinedAt(index) {
    let list
    try {
      list = Array.isArray(activityItems) ? activityItems : []
    } catch {
      list = []
    }
    const item = list[index]
    const raw = item && item.joinedAt ? String(item.joinedAt) : ''
    if (!raw) return '—'
    return formatDate(raw, uiLocale())
  },

  // 顶部「平台通知」红标：普通通知看 readNotices，商品好评看 reviews[].merchantRead，
  // 同样每次 render 现读——点开一条通知 / 全部已读后立刻反映。
  navNoticeUnread() {
    let notices = null
    let readIdx = null
    try {
      if (Array.isArray(systemNotices)) notices = systemNotices
      if (Array.isArray(readNotices)) readIdx = readNotices
    } catch {
      // 首帧 base 脚本还没执行，退回接口返回值
    }
    // 2026-12-02：与通知中心 tab 的未读数量共用后端 counts（一套口径），
    // 保证「顶部有角标、tab 没数字」不会发生；只有拿不到 counts 时才本地推算。
    if (state.noticeCounts && state.noticeCounts.UNREAD != null) {
      return Math.max(0, num(state.noticeCounts.UNREAD))
    }
    const normalTotal = notices ? notices.length : state.notifications.filter((n) => n.kind !== 'REVIEW').length
    const normalRead = readIdx
      ? readIdx.length
      : state.notifications.filter((n) => n.kind !== 'REVIEW' && n.read).length
    const reviewUnread = (state.reviews || []).filter((r) => !r.merchantRead).length
    return Math.max(0, normalTotal - normalRead) + reviewUnread
  },

  // 需求 4：支付方式展示文案；未知代码原样返回，空值由调用方显示「未提供」。
  paymentLabel(code) {
    const value = String(code || '').trim()
    return PAYMENT_METHOD_LABELS[value] || value
  },

  // 需求 2：聊天图片上传（走后端 /merchant/media，purpose=chat；返回站内 /media/ URL）。
  // fix6：timeoutMs（毫秒）——单图上传 30s 超时，超时由 lib/api.js 真正中止请求。
  async uploadChatImage(file, timeoutMs = 0) {
    const up = await merchantUpload(file, 'chat', timeoutMs)
    const url = up.url || (up.media && up.media.url) || ''
    if (!url) throw new Error('图片上传失败，请重试')
    return url
  },

  bars(key, month) {
    const chart = state.charts[month ? 'month' : 'week']
    if (!chart || !Array.isArray(chart.order_bars) || !chart.order_bars.length) {
      return [0, 0, 0, 0, 0, 0, 0]
    }
    const size = month ? Math.min(30, chart.order_bars.length) : Math.min(7, chart.order_bars.length)
    const days = chart.order_bars.slice(-size)
    if (key === 'orders') return days.map((b) => num(b.count))
    const byDate = new Map((chart.exposure_trend || []).map((r) => [r.date, num(r.exposure)]))
    return days.map((b) => byDate.get(b.date) || 0)
  },

  barMax(key, month) {
    // 取「能被 4 整除的整数刻度上限」，让 y 轴四档刻度都是整数（原型固定 160/8000）。
    const nums = this.bars(key, month)
    const max = Math.max(1, ...nums)
    const digit = Math.pow(10, Math.floor(Math.log10(max)))
    const candidates = [digit, 2 * digit, 4 * digit, 5 * digit, 8 * digit, 10 * digit]
    const nice = candidates.find((c) => c >= max && c % 4 === 0)
    return nice || Math.max(4, Math.ceil(max / 4) * 4)
  },

  dayDate(i, month) {
    const chart = state.charts[month ? 'month' : 'week']
    const dates = (chart && chart.order_bars ? chart.order_bars.map((b) => b.date) : []) || []
    const raw = dates[i] || dates[dates.length - 1] || todayStr()
    return new Date(raw + 'T00:00:00Z')
  },

  categoryPie(month) {
    const chart = state.charts[month ? 'month' : 'week']
    const rows = (chart && chart.category_share ? chart.category_share : []).slice(0, 4)
    const totalSum = rows.reduce((s, r) => s + num(r.count), 0)
    // 无订单时按设计稿的四个品类占位为 0%，避免出现 4 行「其他 0%」的占位噪音。
    if (!rows.length || totalSum === 0) {
      return {
        names: ['电子产品', '家居生活', '活动商品', '户外运动'],
        vals: [0, 0, 0, 0],
        total: '0',
      }
    }
    const names = []
    const vals = []
    let assigned = 0
    rows.forEach((r) => {
      names.push(r.category || '其他')
      const pct = Math.round((num(r.count) / totalSum) * 100)
      vals.push(pct)
      assigned += pct
    })
    // 百分比取整后可能不等于 100，差额补到第一个非零片，保证 conic-gradient 闭合。
    const drift = 100 - assigned
    const idx = vals.findIndex((v) => v > 0)
    if (idx >= 0) vals[idx] = Math.max(0, vals[idx] + drift)
    return { names, vals, total: totalSum.toLocaleString() }
  },

  orderTotal(range) {
    const chart = state.charts[range === 'month' ? 'month' : 'week']
    const sum = chart && chart.order_bars
      ? chart.order_bars.reduce((s, b) => s + num(b.count), 0)
      : 0
    return `近${range === 'month' ? '一月' : '一周'}累计 ${sum.toLocaleString()} 笔`
  },

  exposureTotal(range) {
    const chart = state.charts[range === 'month' ? 'month' : 'week']
    const sum = chart && chart.exposure_trend
      ? chart.exposure_trend.reduce((s, r) => s + num(r.exposure), 0)
      : 0
    return `近${range === 'month' ? '一月' : '一周'}累计 ${sum.toLocaleString()} 次`
  },

  exposureToday() {
    return num(this.stats.today_exposure).toLocaleString()
  },

  depositRows() {
    return state.depositItems.map((e) => [
      fmtDT(e.occurred_at),
      e.kind_label || e.kind || '—',
      e.related_id || '—',
      (num(e.amount) >= 0 ? '+ ' : '− ') + moneyNumber(Math.abs(num(e.amount))),
      moneyNumber(e.balance_after),
      // 备注是后台录入的自由文本（如「平台充值保证金」），英文界面保持原样。
      e.note ? `<span data-i18n-skip>${esc(e.note)}</span>` : '',
    ])
  },

  productId(i) {
    return state.productIds[i] || '—'
  },
}

// ---------------------------------------------------------------------------
// 拉数
// ---------------------------------------------------------------------------
async function safe(promise, fallback) {
  try {
    return await promise
  } catch (error) {
    console.warn('[folio] 数据加载失败:', error && error.message)
    return fallback
  }
}

function pageQuery(size) {
  return `page=1&page_size=${size}`
}

// 只重拉会话列表（轻量），把客服中心的 id 换成库里最新的那条。
// 2026-12-03：客服会话被 Crisp 删过之后后端会重建一条新的（public_id 变了），
// 旧的 id 一发消息就 404「会话不存在或不属于当前店铺」，这里负责跟上新 id。
async function refreshSupportConversationId() {
  const payload = await safe(apiRequest(`/merchant/conversations?${pageQuery(30)}`), null)
  if (!payload) return state.supportConvId || ''
  state.conversations = payload.items || []
  state.supportUnreadApi = payload.support_unread == null ? null : num(payload.support_unread)
  const support = state.conversations.find((c) => c.kind === 'PLATFORM_SUPPORT')
  state.supportConvId = support ? support.id : ''
  return state.supportConvId
}

async function fetchOverview(range) {
  const payload = await apiRequest(`/merchant/overview?range=${range}`)
  state.charts[range] = payload.charts || null
  if (range === 'week') state.overview = payload
  return payload
}

// 店铺状态（封店/解封、能否接单、店名、头像）最近一次成功落到全局的时间戳；0 = 未知。
// populateGlobals / refreshMerchantState 成功后刷新。【申请提现】的封店判定用它判断手里的
// 状态是不是旧快照（见下方 S-18 的 withdrawModal 包装）。
function merchantStateAge() {
  return state.merchantStateAt ? Date.now() - state.merchantStateAt : Infinity
}

// 2026-12-05（手机实测「店铺解封后进钱包点【提现】仍提示封店」）：封店判定读的是
// documentElement.dataset.merchantStatus / sealed，这两个只在首屏 fetchAll 和回到看板
// （refreshRouteData(0)）时更新；停在别的模块期间店铺被封 / 解封，界面一直是旧状态。
// 这里单独重拉店铺状态并原地更新全局，不跑整个 populateGlobals（那会顺带清掉
// resetRequest / passwordGuard 等页内临时态）。拉不到（无权限 / 断网）就保留旧状态。
//   * /merchant/profile 最轻；没有 store.manage 权限的角色回退经营概览里的 merchant。
//   * 返回是否拿到了新状态（调用方据此决定要不要补渲染）。
async function refreshMerchantState() {
  const profile = await safe(apiRequest('/merchant/profile'), null)
  let merchant = (profile && profile.merchant) || null
  if (!merchant) {
    const overview = await safe(apiRequest('/merchant/overview?range=week'), null)
    merchant = (overview && overview.merchant) || null
  }
  if (!merchant || typeof merchant !== 'object') return false
  state.merchant = merchant
  if (state.overview) state.overview.merchant = merchant
  sealed = !(merchant.can_operate ?? true)
  immutableShopId = merchant.id || ''
  document.documentElement.dataset.merchantId = merchant.id || ''
  document.documentElement.dataset.merchantStatus = merchant.status || ''
  shopProfile = { name: merchant.name || '商家店铺', avatar: merchant.avatar || '' }
  state.merchantStateAt = Date.now()
  return true
}

function merchantStateSignature() {
  const merchant = state.merchant || {}
  return [merchant.id, merchant.status, merchant.can_operate, merchant.name, merchant.avatar].join('|')
}

// 售后中心列表拉取：失败时记下错误文案（页面渲染 error 态 + 【重新加载】），
// 成功则清空错误。首屏与【重新加载】共用同一条路径。
async function loadAfterSalesData() {
  try {
    const payload = await apiRequest(`/merchant/after-sales?${pageQuery(50)}`)
    state.afterSales = payload.items || []
    state.afterSalesError = ''
    return payload
  } catch (error) {
    state.afterSalesError = (error && error.message) || '售后记录加载失败，请稍后重试'
    throw error
  }
}

async function fetchAll() {
  // 每个模块独立容错：单个模块失败降级为空数据（页面显示空态），不阻断整个引擎。
  // 商品池/店铺商品/订单/钱包流水一律按服务端分页拉第 1 页，本地不再一次取 100 条。
  const [
    overview, wallet, entries, withdrawals, deposit,
    catalog, listings, orders, afterSales, activities, notifications,
    conversations, chatThreads, referral,
  ] = await Promise.all([
    // S05（2026-11-29）：看板三卡只保留近一周，前端不再请求月数据。
    safe(fetchOverview('week'), null),
    safe(apiRequest('/merchant/wallet'), null),
    safe(apiRequest(`/merchant/wallet/entries?page=1&page_size=${PAGE_SIZE}&kind=ALL`), { items: [], total: 0 }),
    safe(apiRequest('/merchant/wallet/withdrawals?page=1&page_size=100'), { items: [] }),
    safe(apiRequest(`/merchant/deposit?${pageQuery(50)}`), { deposit: null, items: [] }),
    safe(apiRequest(`/merchant/catalog/products?page=1&page_size=${PAGE_SIZE}`), { items: [], total: 0 }),
    safe(apiRequest(`/merchant/listings?page=1&page_size=${PAGE_SIZE}&group=spu`), { items: [], total: 0 }),
    safe(apiRequest(`/merchant/orders?page=1&page_size=${ORDERS_PAGE_SIZE}`), { items: [], total: 0, counts: {} }),
    safe(loadAfterSalesData(), { items: [] }),
    safe(apiRequest(`/merchant/activities?${pageQuery(50)}`), { items: [] }),
    safe(apiRequest(`/merchant/notifications?${pageQuery(50)}`), { items: [] }),
    safe(apiRequest(`/merchant/conversations?${pageQuery(30)}`), { items: [] }),
    safe(apiRequest('/merchant/chats'), { items: [] }),
    safe(apiRequest('/merchant/referral'), null),
  ])
  if (!overview) throw new Error('商家数据加载失败，请刷新重试。')
  state.overview = overview
  state.charts.week = overview.charts
  state.merchant = overview.merchant
  state.wallet = wallet
  state.withdrawalsApi = withdrawals.items || []
  state.deposit = deposit.deposit
  state.depositItems = deposit.items || []
  state.afterSales = afterSales.items || []
  state.activities = activities.items || []
  state.notifications = notifications.items || []
  // tab 数量与后端 counts 同源（与顶部「平台通知」角标共用一份，避免两套口径）。
  state.noticeCounts = notifications.counts
    ? {
      ALL: num(notifications.counts.ALL),
      UNREAD: num(notifications.counts.UNREAD),
      READ: num(notifications.counts.READ),
    }
    : null
  state.conversations = conversations.items || []
  // 客服中心总未读：后端顶层 support_unread；缺失时 buildConversations 回落行内 unread。
  state.supportUnreadApi = conversations.support_unread == null ? null : num(conversations.support_unread)
  state.chatThreads = chatThreads.items || []
  state.referral = referral

  // 列表分页状态归零（切店/首次进入）：全部回到第 1 页、默认筛选。
  Object.assign(state.catalogPage, {
    items: catalog.items || [], total: num(catalog.total), page: 1,
    loading: false, stale: false, q: '', category: '全部品类',
  })
  Object.assign(state.listingsPage, {
    items: listings.items || [], total: num(listings.total), page: 1,
    loading: false, stale: false, q: '', category: '全部品类',
  })
  Object.assign(state.ordersPage, {
    items: orders.items || [], total: num(orders.total), page: 1,
    loading: false, stale: false, counts: orders.counts || {},
    q: '', status: '全部订单', start: '', end: '',
  })
  Object.assign(state.entriesPage, {
    items: entries.items || [], total: num(entries.total), page: 1,
    loading: false, stale: false, kindLabel: '全部类型',
  })
  state.entries = entries.items || []

  // 派生数据
  const support = state.conversations.find((c) => c.kind === 'PLATFORM_SUPPORT')
  state.supportConvId = support ? support.id : ''
  state.withdrawalsDraft = state.withdrawalsApi.map((w) => draftWithdrawal(w))
  state.reviews = state.notifications
    .filter((n) => n.kind === 'REVIEW')
    .map((n) => reviewFromNotification(n))
}

function draftWithdrawal(w) {
  const bank = w.bank || null
  const chain = w.chain || null
  return {
    id: w.id,
    // 可读申请单号（后端 WD+日期+序号）；旧接口无该字段时退回 UUID。
    serial: w.serial || w.id,
    amount: num(w.amount),
    method: w.method === 'CHAIN' || chain ? '数字货币链上转账' : '银行卡',
    account: (bank && bank.account) || (chain && chain.address) || '',
    state: WD_STATE[w.state] || w.state,
    reason: w.reason || '',
    date: fmtDT(w.created_at),
    network: chain ? String(chain.network || '') : '',
    coin: chain ? String(chain.coin || '') : '',
    bank: bank
      ? { name: bank.name || '', holder: bank.holder || '', branch: bank.branch || '', code: bank.code || '' }
      : null,
    fee: num(w.fee),
    net: num(w.net_amount),
    // 未完结的提现申请占用可用余额，钱包页「冻结金额」直接汇总这个字段。
    // 用原始枚举判断（勿改回中文比较：PAID 文案已改为「转账成功」）。
    frozen: WD_OPEN_STATES.includes(w.state) ? num(w.amount) : 0,
    history: (w.history || []).map(
      // G-01：提现节点时间与其它地方同口径（yyyy-MM-dd HH:mm:ss / dd/MM/yyyy HH:mm:ss），
      // 不再用 slice(5,16) 截断（截断在英文格式下会切出半个日期）。
      (h) => `${fmtDT(h.at)} ${h.action}${h.note ? '，' + h.note : ''}`,
    ),
  }
}

// 规格字段既可能是「Colour: Camel · Size: M」这种字符串，也可能是 {Colour:'Camel'} 对象
// （后端 sku.specification 是 JSONField）。统一转一行可读文案，绝不让 [object Object] 上屏。
function specTextOf(value) {
  if (value == null) return ''
  if (typeof value === 'string') return value.trim()
  if (Array.isArray(value)) return value.map((item) => specTextOf(item)).filter(Boolean).join(' · ')
  if (typeof value === 'object') {
    return Object.keys(value)
      .map((key) => {
        const raw = value[key]
        if (raw == null) return ''
        const text = String(raw).trim()
        return text ? `${key}: ${text}` : ''
      })
      .filter(Boolean)
      .join(' · ')
  }
  return String(value)
}

function reviewFromNotification(n) {
  const p = n.product || {}
  return {
    id: n.id,
    title: n.title,
    content: n.content,
    createdAt: fmtDT(n.created_at),
    merchantRead: Boolean(n.read),
    images: Array.isArray(n.images) ? n.images : [],
    // 文档05 S2-10：好评通知要展示 商品标题 / 规格 / 数量 / 金额 / 商品图，
    // 且**不展示商品 ID**。字段名按契约取，缺字段留空由 UI 兜底。
    product: {
      name: p.name || p.title || n.product_title || '',
      id: p.id || '', // 仅用于内部比对，模板不再渲染
      category: p.category || '',
      price: num(p.price ?? p.amount ?? n.amount),
      spec: specTextOf(p.spec || p.specification || p.spec_label || n.spec),
      quantity: num(p.quantity ?? p.qty ?? n.quantity),
      image: p.image || p.image_url || n.product_image || (Array.isArray(p.images) ? p.images[0] : '') || '',
    },
    replies: [],
  }
}

// ---------------------------------------------------------------------------
// 状态对象映射（渲染函数消费的同构字段）
// ---------------------------------------------------------------------------
// 规格数取值：按优先级取第一个有效非负整数；全都没有时返回 null（卡片不渲染徽标）。
function firstCount(...values) {
  for (const value of values) {
    if (value === null || value === undefined || value === '') continue
    const n = Number(value)
    if (Number.isFinite(n) && n >= 0) return n
  }
  return null
}

// 上架中心（商品池）的可上架规格数：
// 契约字段 listable_sku_count（排除平台已下架）→ sku_total → 详情兜底缓存
// → total_sku_count / sku_count（旧接口遗留字段）。
function catalogSpecCounts(item) {
  const cached = state.specCounts[item.product_id || item.id] || null
  const listable = firstCount(
    item.listable_sku_count,
    item.sku_total,
    cached && cached.listable,
    item.total_sku_count,
    item.sku_count,
    cached && cached.total,
  )
  const total = firstCount(
    item.sku_total,
    item.total_sku_count,
    item.sku_count,
    cached && cached.total,
    listable,
  )
  return { listable, total }
}

function ensureProductIndex(built, { id, name, category, price, cost, image, specCount, specTotal, costText, priceText, activity }) {
  if (id && built.byId.has(id)) return built.byId.get(id)
  const idx = built.products.length
  // 第 6 位（p[5]）是商品真实图 URL（后端 image_url，/media/...）；空串时静态稿回退 art() SVG。
  // p[6]/p[7] = 可上架规格数 / 规格总数（上架中心卡片徽标）；p[8]/p[9] = 成本价/零售价文案。
  // p[10] = 是否活动商品（S-36：后端字段 `activity` = Spu.is_activity）。
  built.products.push([
    name || '平台商品',
    // S12（2026-11-29）：不允许隐式兜底到「家居生活」，类目为空一律显示未分类。
    category || '未分类',
    num(price),
    num(cost),
    artTypeOf(name),
    image || '',
    specCount == null ? null : specCount,
    specTotal == null ? null : specTotal,
    costText || '',
    priceText || '',
    activity === true,
  ])
  built.ids.push(id || '')
  if (id) built.byId.set(id, idx)
  return idx
}

const ORDER_STATUS = {
  全部订单: '',
  // 2026-11-28 三态口径：列表筛选用「待发货」，对应后端子单状态 PENDING
  // （progress<1，含未发货与仅到「待出库」）。
  待发货: 'PENDING',
  已发货: 'SHIPPED',
  已完成: 'COMPLETED',
}

const WALLET_KIND = {
  全部类型: 'ALL',
  提现申请: 'WITHDRAWAL',
  充值入账: 'RECHARGE',
  订单发货: 'ORDER_SHIPPING',
  订单回款: 'ORDER_SETTLEMENT',
  推荐返佣: 'REFERRAL_COMMISSION',
}

const WALLET_TYPE = {
  RECHARGE: '充值入账',
  ORDER_SHIPPING: '订单发货',
  ORDER_SETTLEMENT: '订单回款',
  REFERRAL_COMMISSION: '推荐返佣',
  WITHDRAWAL: '提现申请',
  ADJUSTMENT: '余额调整',
}

function pageCountOf(page) {
  return Math.max(1, Math.ceil(num(page.total) / page.size))
}

// 静态稿 base-3.js 的分页模板读这几个全局：页数/总数/加载态（页码窗口本身不变）。
function syncPagerGlobals() {
  window.cataloguePages = pageCountOf(state.catalogPage)
  window.catalogueTotal = num(state.catalogPage.total)
  window.catalogueCount = state.catalogCount
  window.catalogueLoading = Boolean(state.catalogPage.loading)
  window.shopPages = pageCountOf(state.listingsPage)
  window.shopTotal = num(state.listingsPage.total)
  window.shopLoading = Boolean(state.listingsPage.loading)
  window.ordersPages = pageCountOf(state.ordersPage)
  window.ordersTotal = num(state.ordersPage.total)
  window.ordersLoading = Boolean(state.ordersPage.loading)
  window.ordersPageSize = ORDERS_PAGE_SIZE
  window.walletPages = pageCountOf(state.entriesPage)
  window.walletTotal = num(state.entriesPage.total)
  window.walletLoading = Boolean(state.entriesPage.loading)
  window.walletPageSize = PAGE_SIZE
}

// 当前页码回写静态稿的全局变量（历史栈 viewState 依赖它们）。
function syncPageNumbers() {
  listingPage = state.catalogPage.page
  shopProductPage = state.listingsPage.page
  window.ordersPageNo = state.ordersPage.page
  merchantWalletPage = state.entriesPage.page
}

// ---------------------------------------------------------------------------
// S-36（迭代 07，2026-12-02）：活动商品标记。
//
// 2026-12-02（用户加急、明确要求）：**不得展示任何"折扣待补 / 口径解释"类提示**。
// 原来这里的 DISCOUNT_PENDING_TEXT（「待补折扣」）与 discountFlagOf /
// merchantDiscountMissing / itemDiscountMissing 全部删除；成本价缺失就显示「—」。

// 2026-12-04（用户实测「英文遗漏」）：`it.category` 是后端 `_category_payload`
// （name / name_zh / name_en / path）。原来这里固定取 name_zh，英文模式即使接口
// 带了 name_en 也永远显示中文 —— 按当前界面语言取，zh 时口径不变。
function categoryFallbackName(cat) {
  if (!cat) return ''
  const en = /^en/i.test(String(uiLocale() || 'zh'))
  const value = en ? cat.name_en || cat.name_zh || cat.name : cat.name_zh || cat.name
  return String(value || '').trim()
}

function buildProductRow(it, mode) {
  // 商品管理按 SPU 聚合后没有单一 price/cost，用价区间端值兜底（订单/其他模板只读单值）。
  // 2026-12-01：规格级 sku_price/sku_cost 优先（管理端改价后商家端即时可见），缺失回落旧字段。
  const price = firstPrice(it.sku_price, it.price) ?? (it.price_max == null ? it.price_min : it.price_max)
  const cost = firstPrice(it.sku_cost, it.cost) ?? (it.cost_min == null ? it.cost_max : it.cost_min)
  const spec = mode === 'shop'
    ? { listable: firstCount(it.listed_count, it.sku_count), total: firstCount(it.total_sku_count, it.sku_count) }
    : catalogSpecCounts(it)
  // 多规格商品的价区间：规格级字段（sku_price_min/max → sku_price）优先，
  // 没给时回落整品 min/max，再退回整品单值（无任何价格显示 —）。
  const costText = priceTextWithSku(it, 'sku_cost', 'cost')
  const priceText = priceTextWithSku(it, 'sku_price', 'price')
  return {
    id: it.product_id || it.id || '',
    name: it.name,
    category: it.merchant_category_label || categoryFallbackName(it.category) || '未分类',
    price,
    cost,
    image: it.image_url || it.image || '',
    listed: mode === 'shop' ? true : Boolean(it.listed),
    specCount: spec.listable,
    specTotal: spec.total,
    costText,
    priceText,
    // S-36：后端字段名就是 `activity`（= Spu.is_activity），旧数据可能给 is_activity。
    activity: it.activity === true || it.is_activity === true,
  }
}

// 渲染模板只认 products/orders/listed 三个全局数组；这里把它们重建成：
// [当前页商品] + [当前页订单引用的商品]。上架/订单分页都只换这一层数据。
function rebuildProducts() {
  const mode = current === 1 ? 'shop' : 'catalog'
  state.catalogMode = mode
  const page = mode === 'shop' ? state.listingsPage : state.catalogPage
  const built = { products: [], ids: [], byId: new Map() }
  const listedIdx = []
  for (const it of page.items || []) {
    const row = buildProductRow(it, mode)
    const idx = ensureProductIndex(built, row)
    if (row.listed) listedIdx.push(idx)
  }
  state.catalogCount = built.products.length
  const builtOrders = buildOrders(built)
  products.splice(0, products.length, ...built.products)
  orders.splice(0, orders.length, ...builtOrders)
  // 切换筛选/翻页会重建订单行，orderMeta 全部重置；已缓存的详情要立刻回填，
  // 否则收货人/地址/进度/商品明细会在重新进入详情时一起丢失（P0）。
  for (const orderId of Object.keys(state.orderDetails || {})) {
    const cached = state.orderDetails[orderId]
    if (cached) applyOrderDetail(cached)
  }
  state.productIds = built.ids
  listed = listedIdx
  syncPagerGlobals()
}

async function ensureCategories() {
  if (state.categories.length) return state.categories
  const payload = await safe(apiRequest('/merchant/catalog/categories'), { items: [] })
  state.categories = payload.items || []
  return state.categories
}

async function resolveCategoryId(category) {
  if (!category || category === '全部品类') return ''
  const categories = await ensureCategories()
  const hit = categories.find((c) => c.name === category || c.id === category)
  return hit ? hit.id : ''
}

// 2026-12-04（用户实测「英文遗漏」）：上架中心的品类筛选按钮来自 base-3 里写死
// 的中文 `platformCategories`。商家端接口已按请求语言下发品类名
// （/merchant/catalog/categories），这里把按钮文案同步成同一套名字——否则英文
// 模式下卡片是英文、按钮是中文，点筛选还会失效（base-3 用 `p[1]===category`
// 比较，英文卡片名对不上中文按钮名）。
// 顺序沿用 base-3 的固定口径：第 2 项固定「电子产品」（英文即 Electronics）。
async function syncPlatformCategories() {
  let items = []
  try {
    items = await ensureCategories()
  } catch {
    return
  }
  const names = items
    .map((item) => String((item && item.name) || '').trim())
    .filter(Boolean)
  if (!names.length) return
  const pinned = pinnedCategoryName()
  const ordered = pinned && names.includes(pinned)
    ? [pinned, ...names.filter((name) => name !== pinned)]
    : names
  if (typeof platformCategories === 'undefined') return
  platformCategories.splice(0, platformCategories.length, ...ordered)
}

function revertCatalogGlobals() {
  const page = state.catalogPage
  search = page.q
  category = page.category
  listingPage = page.page
}

function revertListingsGlobals() {
  const page = state.listingsPage
  search = page.q
  category = page.category
  shopProductPage = page.page
}

function revertOrdersGlobals() {
  const page = state.ordersPage
  orderFilter = page.status
  queryOrder = page.q
  orderFrom = page.start
  orderTo = page.end
  window.ordersPageNo = page.page
}

function revertEntriesGlobals() {
  merchantWalletType = state.entriesPage.kindLabel
  merchantWalletPage = state.entriesPage.page
}

// ---------------------------------------------------------------------------
// 服务端分页取数（三类列表 + 钱包流水）
// ---------------------------------------------------------------------------
async function loadCatalogPage({ page, q, category: catLabel } = {}) {
  const target = state.catalogPage
  // S-22：切页/连续查询用递增序号丢弃旧响应（旧请求回来不覆盖新列表，也不抢渲染）。
  const seq = (target.seq = (target.seq || 0) + 1)
  const desired = {
    page: Math.max(1, Math.floor(Number(page) || 1)),
    q: String(q == null ? target.q : q).trim(),
    category: catLabel || target.category || '全部品类',
  }
  target.loading = true
  syncPagerGlobals()
  render()
  try {
    const params = new URLSearchParams({ page: String(desired.page), page_size: String(target.size) })
    if (desired.q) params.set('q', desired.q)
    const categoryId = await resolveCategoryId(desired.category)
    if (categoryId) params.set('category', categoryId)
    let payload = await apiRequest(`/merchant/catalog/products?${params}`)
    if (seq !== target.seq) return
    let pages = Math.max(1, Math.ceil(num(payload.total) / target.size))
    if (desired.page > pages) {
      params.set('page', String(pages))
      payload = await apiRequest(`/merchant/catalog/products?${params}`)
      if (seq !== target.seq) return
      target.page = pages
    } else {
      target.page = desired.page
    }
    target.items = payload.items || []
    target.total = num(payload.total)
    target.q = desired.q
    target.category = desired.category
    target.stale = false
    search = target.q
    category = target.category
    listingPage = target.page
  } catch (error) {
    if (seq !== target.seq) return
    toast(error.message || '商品查询失败，请稍后重试')
    revertCatalogGlobals()
  } finally {
    if (seq === target.seq) {
      target.loading = false
      syncPagerGlobals()
      rebuildProducts()
      render()
      // 后端给 listable_sku_count / sku_total 时这里是 no-op（零额外请求）；
      // 旧接口没有规格数字段时按当页商品兜底拉一次详情，补上卡片徽标。
      warmCatalogSpecCounts(target.items)
    }
  }
}

// 上架中心卡片徽标的兜底：仅对「列表接口完全没给规格数」的当页商品拉一次详情，
// 结果缓存在 state.specCounts（同一商品翻页回来不再请求）。
async function warmCatalogSpecCounts(items) {
  const missing = (items || []).filter((item) => {
    const id = item.product_id || item.id
    if (!id || state.specCounts[id] || state.specCountsLoading[id]) return false
    return firstCount(item.listable_sku_count, item.sku_total, item.total_sku_count, item.sku_count) == null
  })
  if (!missing.length) return
  let changed = false
  for (const item of missing) {
    const id = item.product_id || item.id
    if (state.specCountsLoading[id]) continue
    state.specCountsLoading[id] = true
    try {
      const payload = await apiRequest(`/merchant/catalog/products/${id}`)
      const detail = payload.product || payload || {}
      const rows = listableSkus(detail)
      state.specCounts[id] = {
        listable: firstCount(detail.listable_sku_count, rows.length),
        total: firstCount(detail.sku_total, detail.sku_count, rows.length),
      }
      changed = true
    } catch {
      // 详情拿不到就保持无徽标：不在卡片上编造规格数。
    } finally {
      delete state.specCountsLoading[id]
    }
  }
  if (changed && state.catalogMode === 'catalog') {
    rebuildProducts()
    render()
  }
}

// 规格行：默认全部可售；接口若标注了平台下架/不可售则剔除（R1.3 行数 = 徽标数）。
function listableSkus(detail) {
  const skus = Array.isArray(detail && detail.skus) ? detail.skus : []
  return skus.filter((sku) => {
    if (!sku || typeof sku !== 'object') return false
    if (sku.removed_by_platform === true) return false
    if (sku.listable === false) return false
    if (sku.available === false) return false
    if (sku.status === 'PLATFORM_REMOVED') return false
    return true
  })
}

async function loadListingsPage({ page, q, category: catLabel } = {}) {
  const target = state.listingsPage
  // S-22：切页/连续查询用递增序号丢弃旧响应（旧请求回来不覆盖新列表，也不抢渲染）。
  const seq = (target.seq = (target.seq || 0) + 1)
  const desired = {
    page: Math.max(1, Math.floor(Number(page) || 1)),
    q: String(q == null ? target.q : q).trim(),
    category: catLabel || target.category || '全部品类',
  }
  target.loading = true
  syncPagerGlobals()
  render()
  try {
    const params = new URLSearchParams({
      page: String(desired.page),
      page_size: String(target.size),
      status: 'ACTIVE',
      // 2026-11-29（用户口径）：商家商品管理按商品（SPU）一行，规格收进详情，
      // 与购物端店铺页同口径。后端不带 group 时仍是逐 Offer（旧前端兼容）。
      group: 'spu',
    })
    if (desired.q) params.set('q', desired.q)
    const categoryId = await resolveCategoryId(desired.category)
    if (categoryId) params.set('category', categoryId)
    let payload = await apiRequest(`/merchant/listings?${params}`)
    if (seq !== target.seq) return
    let pages = Math.max(1, Math.ceil(num(payload.total) / target.size))
    if (desired.page > pages) {
      params.set('page', String(pages))
      payload = await apiRequest(`/merchant/listings?${params}`)
      if (seq !== target.seq) return
      target.page = pages
    } else {
      target.page = desired.page
    }
    target.items = payload.items || []
    target.total = num(payload.total)
    target.q = desired.q
    target.category = desired.category
    target.stale = false
    search = target.q
    category = target.category
    shopProductPage = target.page
  } catch (error) {
    if (seq !== target.seq) return
    toast(error.message || '店铺商品加载失败，请稍后重试')
    revertListingsGlobals()
  } finally {
    if (seq === target.seq) {
      target.loading = false
      syncPagerGlobals()
      rebuildProducts()
      render()
    }
  }
}

async function loadOrdersPage({ page, q, status, start, end } = {}) {
  const target = state.ordersPage
  // S-22：切页/连续查询用递增序号丢弃旧响应（旧请求回来不覆盖新列表，也不抢渲染）。
  const seq = (target.seq = (target.seq || 0) + 1)
  const desired = {
    page: Math.max(1, Math.floor(Number(page) || 1)),
    q: String(q == null ? target.q : q).trim(),
    status: status || target.status || '全部订单',
    start: String(start == null ? target.start : start).slice(0, 10),
    end: String(end == null ? target.end : end).slice(0, 10),
  }
  target.loading = true
  syncPagerGlobals()
  render()
  try {
    const params = new URLSearchParams({ page: String(desired.page), page_size: String(target.size) })
    if (desired.q) params.set('q', desired.q)
    const statusCode = ORDER_STATUS[desired.status] || ''
    if (statusCode) params.set('status', statusCode)
    if (desired.start) params.set('start', desired.start)
    if (desired.end) params.set('end', desired.end)
    let payload = await apiRequest(`/merchant/orders?${params}`)
    if (seq !== target.seq) return
    let pages = Math.max(1, Math.ceil(num(payload.total) / target.size))
    if (desired.page > pages) {
      params.set('page', String(pages))
      payload = await apiRequest(`/merchant/orders?${params}`)
      if (seq !== target.seq) return
      target.page = pages
    } else {
      target.page = desired.page
    }
    target.items = payload.items || []
    target.total = num(payload.total)
    target.counts = payload.counts || {}
    target.q = desired.q
    target.status = desired.status
    target.start = desired.start
    target.end = desired.end
    target.stale = false
    orderFilter = target.status
    queryOrder = target.q
    orderFrom = target.start
    orderTo = target.end
    window.ordersPageNo = target.page
    // 侧栏/首页的待处理徽标始终用响应里的聚合计数，不是当前页条数。
    window.FolioData.counts.pending = num((target.counts || {}).PENDING)
  } catch (error) {
    if (seq !== target.seq) return
    toast(error.message || '订单加载失败，请稍后重试')
    revertOrdersGlobals()
  } finally {
    if (seq === target.seq) {
      target.loading = false
      syncPagerGlobals()
      rebuildProducts()
      render()
    }
  }
}

async function loadEntriesPage({ page, kindLabel } = {}) {
  const target = state.entriesPage
  // S-22：切页/连续查询用递增序号丢弃旧响应（旧请求回来不覆盖新列表，也不抢渲染）。
  const seq = (target.seq = (target.seq || 0) + 1)
  const desired = {
    page: Math.max(1, Math.floor(Number(page) || 1)),
    kindLabel: kindLabel || target.kindLabel || '全部类型',
  }
  target.loading = true
  syncPagerGlobals()
  render()
  try {
    const params = new URLSearchParams({ page: String(desired.page), page_size: String(target.size) })
    const kind = WALLET_KIND[desired.kindLabel] || 'ALL'
    if (kind !== 'ALL') params.set('kind', kind)
    let payload = await apiRequest(`/merchant/wallet/entries?${params}`)
    if (seq !== target.seq) return
    let pages = Math.max(1, Math.ceil(num(payload.total) / target.size))
    if (desired.page > pages) {
      params.set('page', String(pages))
      payload = await apiRequest(`/merchant/wallet/entries?${params}`)
      if (seq !== target.seq) return
      target.page = pages
    } else {
      target.page = desired.page
    }
    target.items = payload.items || []
    target.total = num(payload.total)
    target.kindLabel = desired.kindLabel
    target.stale = false
    state.entries = target.items
    merchantWalletType = target.kindLabel
    merchantWalletPage = target.page
  } catch (error) {
    if (seq !== target.seq) return
    toast(error.message || '资金明细加载失败，请稍后重试')
    revertEntriesGlobals()
  } finally {
    if (seq === target.seq) {
      target.loading = false
      syncPagerGlobals()
      render()
    }
  }
}

// 上架中心筛选（merchant-mobile 的搜索/分类 sheet 调用）：回第 1 页重新请求。
async function refreshCatalog({ q = '', category: catLabel = '全部品类' } = {}) {
  return loadCatalogPage({ page: 1, q, category: catLabel })
}

async function refreshListings({ q = '', category: catLabel = '全部品类' } = {}) {
  return loadListingsPage({ page: 1, q, category: catLabel })
}

// S-28（2026-12-02）：店铺管理「商品品类」下拉 = 【全部品类】+ 本店在售商品用到的品类
// 去重集合（某品类全部下架后自动消失）。后端没有品类统计接口，这里一次拉本店在售
// SPU（page_size 取大值，只读 1 页）在本地去重；失败时保留上一次结果，不清空下拉。
let listedCategories = []

async function refreshListedCategories() {
  try {
    const payload = await apiRequest('/merchant/listings?group=spu&status=ACTIVE&page=1&page_size=200')
    const seen = []
    for (const item of payload.items || []) {
      const label = String(item.merchant_category_label || '').trim()
      if (label && !seen.includes(label)) seen.push(label)
    }
    listedCategories = seen
  } catch {
    // 拉不到就沿用旧集合（下拉不至于忽然只剩「全部品类」）。
  }
  return listedCategories
}

// 订单「商品总数量」：所有商品行数量之和（买 3 件就是 3，多商品订单是各行之和）。
// 数据来源优先级（逐个兼容，缺就退下一个，绝不假装 1）：
//   ① 后端列表直出 items_quantity_total（2026-12-01 契约字段，等价 total_quantity）
//   ② 列表行自带 items[]（轻量版含 quantity）求和
//   ③ **数组订单的元数据 orderMeta.qty**（buildOrders 存的商品总件数，见 api.js
//      buildOrders 的 ord.orderMeta.qty）——数组订单的数量挂在 orderMeta 上，
//      别在数组本身（o.items / o.total_quantity / o.quantity）上找，找不到。
//   ④ 本地缓存：该单详情已拉过时用 items 求和（state.orderQty）
//   ⑤ 旧字段 quantity（只有首行数量，单商品订单是对的）
//   ⑥ 都没有才回落到 1
// 注意：任何一环取到 0 / NaN / 非正数都视为「缺失」继续往下退，绝不返回 0。
function orderTotalQuantityOf(o) {
  if (!o) return 1
  const direct = firstCount(o.items_quantity_total, o.total_quantity, o.total_qty)
  if (direct != null && direct > 0) return direct
  const rows = Array.isArray(o.items) ? o.items : []
  if (rows.length) {
    const sum = rows.reduce((total, it) => total + (num(it && (it.quantity ?? it.qty)) || 1), 0)
    if (sum > 0) return sum
  }
  // 列表行是数组 [id, pIdx, 时间, 单价, '']，件数等元数据只存在 orderMeta 上。
  const meta = o.orderMeta || null
  if (meta) {
    const metaQty = firstCount(meta.qty, meta.quantity)
    if (metaQty != null && metaQty > 0) return metaQty
  }
  const cached = num(state.orderQty[o.id])
  if (cached > 0) return cached
  const single = num(o.quantity)
  return single > 0 ? single : 1
}

function buildOrders(built) {
  const list = []
  for (const o of (state.ordersPage && state.ordersPage.items) || []) {
    // 2026-12-01 用户实测：列表「数量」列原来取 o.quantity（后端只给首行数量），
    // 多商品订单（2 行 × 1 件）显示 1。改为商品总件数；单价/成本按总件数摊，
    // 保证 totalPrice = unitPrice × qty = items_total 的口径不变。
    const qtyN = Math.max(1, orderTotalQuantityOf(o))
    const unitPrice = Math.round((num(o.items_total) / qtyN) * 100) / 100
    const unitCost = Math.round((num(o.cost_total) / qtyN) * 100) / 100
    const pIdx = ensureProductIndex(built, {
      id: '',
      name: o.title || '平台商品',
      category: '未分类',
      price: unitPrice,
      cost: unitCost,
    })
    // 进度节点与详情页同一函数、同一口径（后端 progress 优先）。
    const step = progressIndexOf(o)
    const progress = step == null
      ? (o.status === 'PENDING' ? -1 : o.status === 'COMPLETED' ? 7 : num(o.progress))
      : step
    const ord = [o.id, pIdx, fmtDT(o.created_at), unitPrice, '']
    // 列表行自带的商品明细（后端给了就直接用，没给由展开动作按需拉详情）。
    const rowItems = Array.isArray(o.items) ? orderItemsOf(o) : []
    ord.orderMeta = {
      progress,
      // 列表行也带上 progress_update（后端有才给），列表/详情/手机壳读同一份。
      progressUpdate: progressUpdateOf(o),
      nodeLabels: Array.isArray(o.node_labels) ? o.node_labels.slice() : null,
      nodeTimes: (o.node_times || []).map((t) => fmtDT(t)),
      date: fmtDT(o.created_at),
      unitPrice,
      unitCost,
      qty: qtyN,
      paymentMethod: o.payment_method || '',
      region: o.recipient_region || '',
      // 文档05：详情页金额以服务端为准，列表页也留住同一口径做兜底。
      itemsTotal: num(o.items_total),
      costTotal: num(o.cost_total),
      statusCode: o.status || '',
      canShip: o.can_ship === true,
      title: o.title || '',
      quantity: qtyN,
      // 列表行给得出多商品明细时先存着，展开无需再请求（契约：轻量版 items）。
      items: rowItems.length ? rowItems : null,
      itemCount: firstCount(o.items_count, rowItems.length),
      buyerId: null,
      settledAt: o.settled_at || '',
      autoRevision: 0,
    }
    list.push(ord)
  }
  return list
}

// 图片消息字段兼容：images[] / image_urls[] / image_url，单图也归一成数组。
// crisp 客服回复的图片走这里（会话气泡 + 列表预览共用）。
function messageImageUrls(payload) {
  if (!payload) return []
  const list = []
  if (Array.isArray(payload.images)) list.push(...payload.images)
  if (Array.isArray(payload.image_urls)) list.push(...payload.image_urls)
  if (payload.image_url) list.push(payload.image_url)
  return list
    .map((url) => String(url == null ? '' : url).trim())
    .filter(Boolean)
    // images / image_urls / image_url 常同时给同一张图，去重避免「图片 ×3」。
    .filter((url, index, all) => all.indexOf(url) === index)
}

function buildConversations() {
  const colors = ['#dfe8f4', '#ede3d9', '#e3e9de', '#efe1e6']
  const convs = []
  let supportMsgs = null
  let supportUnread = 0
  // 2026-12-03（用户实测）：客服会话在库里被重建后 public_id 会变（Crisp 删过整段
  // → 后端物理删除 → `_ensure_support_conversation` 重新建一条），而原来
  // supportConvId 只在首屏 bootstrap 里赋一次，切 tab 回来还拿着旧 id →
  // 发消息报「会话不存在或不属于当前店铺」。这里跟着每次重建列表同步刷新。
  state.supportConvId = ''
  // 平台客服会话（SupportConversation）：置顶那一条，走 /merchant/conversations/*。
  // 历史上买家商品咨询也落这张表（spu 外键），现在真实买家咨询走 /merchant/chats，
  // 这里保留列表兼容旧数据（chatKind=CONVERSATION，纯文字）。
  for (const c of state.conversations) {
    if (c.kind === 'PLATFORM_SUPPORT') {
      // 客服中心的会话 id 以列表为准（后端重建后 id 会变，见函数开头注释）。
      state.supportConvId = c.id
      // 后端顶层给 support_unread（客服中心总未读），没有才退回该行 unread/merchant_unread。
      supportUnread = state.supportUnreadApi == null
        ? num(c.unread == null ? c.merchant_unread : c.unread)
        : num(state.supportUnreadApi)
      const images = messageImageUrls({
        images: c.last_message_images || c.last_images,
        // 后端 2026-12-01 新增 last_message_image_urls（与 last_message_images 同值），一并兼容。
        image_urls: c.last_message_image_urls || c.last_image_urls,
        image_url: c.last_message_image,
      })
      supportMsgs = [['them', c.last_message || '', fmtDT(c.last_message_at), images[0] || '', images]]
      continue
    }
    const images = messageImageUrls({
      images: c.last_message_images || c.last_images,
      image_urls: c.last_message_image_urls || c.last_image_urls,
      image_url: c.last_message_image,
    })
    convs.push({
      id: c.id,
      chatKind: 'CONVERSATION',
      name: c.peer_name || '买家',
      region: '',
      order: '',
      color: colors[convs.length % colors.length],
      initial: (c.peer_name || '客').slice(0, 1),
      unread: num(c.unread),
      // 旧数据也可能带商品快照（后端 c.product），照常渲染商品上下文条。
      contextProduct: c.product || null,
      messages: [
        (c.last_message || images.length)
          ? ['them', c.last_message || '', fmtDT(c.last_message_at), images[0] || '', images]
          : ['them', '（暂无消息）', ''],
      ],
    })
  }
  // 买家↔商家会话（MerchantChatThread）：真实「联系商家」入口，走 /merchant/chats/*。
  // 商品上下文随买家最近一次发消息切换（context_product，覆盖式快照）。
  for (const t of state.chatThreads) {
    const buyer = t.buyer || {}
    const images = messageImageUrls({
      images: t.last_message_images || t.last_message_image_urls,
      image_urls: t.last_message_image_urls,
      image_url: t.last_message_image,
    })
    const preview = t.last_message || (images.length ? '' : '（暂无消息）')
    convs.push({
      id: t.id,
      chatKind: 'THREAD',
      name: buyer.display_name || '买家',
      // S-11：买家有真实头像（buyer.avatar）时优先用，没有则回落购物端默认头像。
      avatar: buyer.avatar || buyer.avatar_url || '',
      region: '',
      order: '',
      color: colors[convs.length % colors.length],
      initial: (buyer.display_name || '客').slice(0, 1),
      // 契约：买家会话每行给 merchant_unread；缺失时回落 unread。
      unread: num(t.merchant_unread == null ? t.unread : t.merchant_unread),
      contextProduct: t.context_product || null,
      messages: [['them', preview, fmtDT(t.last_message_at), images[0] || '', images]],
    })
  }
  if (!supportMsgs) supportMsgs = [['them', '您好，欢迎来到客服中心。充值、保证金、店铺及订单问题，都可以在这里咨询。', '09:00']]
  return { convs, supportMsgs, supportUnread }
}

// 售后列表：接口数据 → 静态稿全局行（afterRows）+ 处理记录缓存（afterAudit）。
// 首屏由 populateGlobals 调用；【重新加载】走 reloadAfterSales 再次调用。
function syncAfterRows() {
  afterRows = (state.afterSales || []).map((a) => ({
    id: a.id,
    // X2-01：售后列表的「关联订单」只展示**子单号**。后端字段兼容
    // merchant_order_id / merchant_order_no / sub_order_id，缺省才退回父单号。
    order: a.merchant_order_id || a.merchant_order_no || a.sub_order_id || a.order_id,
    type: a.kind === 'RETURN' ? '退货订单' : '用户投诉',
    issue: a.issue || '',
    state: AFTER_STATE[a.state] || a.state,
    progress: a.progress || '',
  }))
  const audit = {}
  for (const a of state.afterSales || []) {
    audit[a.id] = {
      // 已加载过的处理记录不因重新加载而丢（详情接口回填的历史）。
      history: (afterAudit && afterAudit[a.id] && afterAudit[a.id].history) || [],
      proof: (a.proof || []).map((url, j) => ({ name: `凭证${j + 1}`, data: url })),
      result: a.result || '',
    }
  }
  afterAudit = audit
}

function buildNotices() {
  const notices = []
  const readIdx = []
  state.notifications.forEach((n) => {
    if (n.kind === 'REVIEW') return
    const entry = ['平台通知', n.title, n.content, fmtDT(n.created_at), '']
    entry.__nid = n.id
    notices.push(entry)
    if (n.read) readIdx.push(notices.length - 1)
  })
  return { notices, readIdx }
}

function populateGlobals() {
  const stats = (state.overview && state.overview.stats) || {}
  const merchant = state.merchant || {}
  const wallet = state.wallet || {}
  const deposit = state.deposit || {}
  const ordersCounts = (state.ordersPage && state.ordersPage.counts) || {}

  window.FolioData.stats = {
    today_order_count: num(stats.today_order_count),
    credit_score: String(stats.credit_score || '0'),
    today_exposure: num(stats.today_exposure),
  }
  window.FolioData.counts = {
    pending: num(ordersCounts.PENDING),
    pendingShipment: num(stats.pending_shipment_count),
    unread: state.conversations.filter((c) => c.kind !== 'PLATFORM_SUPPORT').reduce((s, c) => s + num(c.unread), 0)
      + num(state.supportUnread),
  }
  const pending = num(deposit.pending)
  window.FolioData.deposit = {
    balance: num(deposit.balance),
    statusLabel: pending > 0 ? '待补缴' : '正常',
    statusHint: pending > 0 ? '余额不足，请联系客服补缴' : '无需补缴',
  }

  const { convs, supportMsgs, supportUnread } = buildConversations()
  const { notices, readIdx } = buildNotices()

  // —— 全局状态对象（base 脚本声明的 let/const 绑定）——
  balance = num(wallet.balance)
  sealed = !(merchant.can_operate ?? true)
  state.merchantStateAt = Date.now()
  enabled = Boolean(deposit.enabled)
  immutableShopId = merchant.id || ''
  // 2026-11-27 全站编号改造：静态稿里不属于本模块作用域的编号展示（base-1 店铺状态
  // 页、base-2 账号弹窗）从 dataset 读数据槽，避免再写死演示用 MER 号。
  document.documentElement.dataset.merchantId = merchant.id || ''
  // 文档04 M06：封店判定要看真实状态（SUSPENDED），不能只看 can_operate——
  // 保证金未缴也是 can_operate=False，提示语不同（见 merchantSuspended）。
  document.documentElement.dataset.merchantStatus = merchant.status || ''
  shopProfile = { name: merchant.name || '商家店铺', avatar: merchant.avatar || '' }
  walletSecurity = wallet.wallet_password_configured ? { remote: true } : null
  passwordGuard = {
    failures: 0,
    until: wallet.wallet_password_locked_until ? Date.parse(wallet.wallet_password_locked_until) : 0,
  }
  resetRequest = null
  opsScenario = '接单中'
  followerState = {
    total: num(stats.follower_total),
    delta: num(stats.follower_delta),
    day: todayStr(),
  }

  // products/orders/listed 由当前页数据重建（上架中心第 1 页 + 订单第 1 页）。
  rebuildProducts()
  const realNodeLabels = (((state.ordersPage && state.ordersPage.items) || [])[0] || {}).node_labels
  milestones.splice(0, milestones.length, ...(Array.isArray(realNodeLabels) && realNodeLabels.length ? realNodeLabels : milestones))

  joined = state.activities
    .map((a, i) => (a.joined ? i : -1))
    .filter((i) => i >= 0)
  sent = []
  read = []

  conversations = convs
  supportMessages = supportMsgs
  // 平台客服会话的未读不在 conversations 里（它被置顶单独渲染），单独存一份。
  state.supportUnread = supportUnread
  activeConversation = -1

  systemNotices.splice(0, systemNotices.length, ...notices)
  readNotices = readIdx
  noticeType = '全部通知'

  withdrawals = state.withdrawalsDraft
  payoutExamples = []
  // 钱包页「今日新增收益」→ 后端 overview.stats.shipping_profit_today（真实值），
  // 不再用静态稿基于演示发货日期的本地推算。
  // S07（2026-11-29）两段式：今日新增收益 = 当日回款 − 当日回款订单成本，后端 /merchant/wallet
  // 直出 profit_today；overview.stats.shipping_profit_today 为同口径兜底。
  function merchantProfitToday() {
    const wallet = state.wallet || {}
    if (wallet.profit_today != null) return num(wallet.profit_today)
    return num(((state.overview || {}).stats || {}).shipping_profit_today)
  }
  todayProfit = () => merchantProfitToday()
  merchantWalletType = state.entriesPage.kindLabel
  merchantWalletPage = state.entriesPage.page
  fundKind = '全部类型'
  fundQuery = ''
  fundFrom = ''
  fundTo = ''

  syncAfterRows()
  afterFilter = '全部售后'

  activityItems.splice(0, activityItems.length, ...state.activities.map((a) => {
    const timeRange = a.kind === 'PERMANENT' || !a.start
      ? '长期有效'
      : `${activityDateText(a.start)} — ${activityDateText(a.end)}`
    const item = [
      a.title || '平台活动',
      a.kind === 'LIMITED' ? '限时活动' : '常驻活动',
      timeRange,
      a.description || '',
      // 卡片主图占位取活动名前 4 字；先剥掉演示前缀，避免出现「[dem」这种半截标签。
      String(a.title || '活动').replace(/^\[\s*demo\s*\]\s*/i, '').slice(0, 4) || '活动',
    ]
    item.__id = a.id
    // 活动真实配图（后端 image_url）；为空时 activityV2 回退到设计稿外置卡图。
    item.image = typeof a.image === 'string' ? a.image : ''
    // batch4：参与记录用后端真实参与时间（joined_at），不再写死 2026-11-01。
    item.joinedAt = typeof a.joined_at === 'string' ? a.joined_at : ''
    return item
  }))
  activityCategory = '全部'

  // 检索/筛选类纯 UI 状态归零（列表分页状态已在 fetchAll 里重置为第 1 页）
  search = state.catalogPage.q
  category = state.catalogPage.category
  orderFilter = state.ordersPage.status
  selected = 0
  queryOrder = state.ordersPage.q
  orderFrom = state.ordersPage.start
  orderTo = state.ordersPage.end
  listingPage = state.catalogPage.page
  shopProductPage = state.listingsPage.page
  shopProductFilterKey = ''
  withdrawTab = '银行卡'
  pendingListing = null
  pendingWithdrawal = null
  avatarDraft = ''
  syncPageNumbers()
  syncPagerGlobals()
}

function applyAfterDetail(index, detail) {
  const r = afterRows[index]
  if (!r || !detail) return
  r.state = AFTER_STATE[detail.state] || detail.state
  r.progress = detail.progress || ''
  r.result = detail.result || ''
  afterAudit[r.id] = {
    history: (detail.events || []).map((e) => [fmtDT(e.created_at), e.action || '', e.content || '']),
    proof: (detail.proof || []).map((url, j) => ({ name: `凭证${j + 1}`, data: url })),
    result: detail.result || '',
  }
}

// 订单进度节点下标：**一律以后端字段为准**（2026-12-01 用户实测：
// 管理端把节点推进到【到达目的地网点】后商家端还停在【待出库】）。
// 口径优先级：
//   ① 后端 ``progress``（管理端推进写的就是 MerchantOrder.progress，两端同源）；
//   ② ``progress_update.current.index``（管理端推进面板的当前节点，接口有才用）；
//   ③ 两个字段都没有的旧接口才按 status 兜底（COMPLETED=7 / PENDING=-1 / 已发货=0）。
// 绝不用 node_times 或 status 自行推导覆盖后端 progress —— 否则管理端改了进度，
// 商家端会拿本地推导值把它盖回去（这正是本次「进度不一致」的现场）。
function progressIndexOf(od) {
  if (!od) return null
  const raw = od.progress
  if (raw !== null && raw !== undefined && raw !== '') {
    const n = Number(raw)
    if (Number.isFinite(n)) return Math.max(-1, Math.min(7, Math.round(n)))
  }
  const update = od.progress_update || null
  const currentIndex = update && update.current ? Number(update.current.index) : NaN
  if (Number.isFinite(currentIndex)) return Math.max(-1, Math.min(7, Math.round(currentIndex)))
  const code = String(od.status || '').trim().toUpperCase()
  if (code === 'COMPLETED') return 7
  if (code === 'PENDING' || code === 'CANCELED' || code === 'CANCELLED') return -1
  return code ? 0 : null
}

// 「当前节点 / 下一节点」展示用（progress_update 有就给，没有返回 null）。
function progressUpdateOf(od) {
  const update = od && od.progress_update
  if (!update || typeof update !== 'object') return null
  const pick = (node) => (node && Number.isFinite(Number(node.index))
    ? { index: Number(node.index), label: String(node.label || '') }
    : null)
  return { current: pick(update.current), next: pick(update.next) }
}

function applyOrderDetail(od) {
  if (!od) return
  const ord = orders.find((x) => x[0] === od.id)
  const detailItems = orderItemsOf(od)
  // 详情一拉到就记下商品总件数（列表接口没给 total_quantity 时的兜底来源）。
  const totalQty = detailItems.reduce((sum, it) => sum + (num(it.quantity) || 1), 0)
  if (totalQty > 0) state.orderQty[od.id] = totalQty
  if (!ord || !ord.orderMeta) return
  const step = progressIndexOf(od)
  ord.orderMeta.progress = step == null ? num(ord.orderMeta.progress) : step
  // progress_update 的当前节点文案（后端有就给）：详情页标题/列表共用同一口径。
  ord.orderMeta.progressUpdate = progressUpdateOf(od)
  ord.orderMeta.nodeTimes = (od.node_times || []).map((t) => fmtDT(t))
  ord.orderMeta.settledAt = od.settled_at || ''
  // 文档05 S2-03/S2-04：详情页要完整收货地址、收货人姓名与逐行商品明细。
  ord.orderMeta.detail = od
  ord.orderMeta.recipient = recipientNameOf(od) || ord.orderMeta.recipient || ''
  ord.orderMeta.address = addressOf(od) || ord.orderMeta.address || ''
  ord.orderMeta.items = detailItems
  if (detailItems.length) {
    ord.orderMeta.itemCount = detailItems.length
    ord.orderMeta.qty = totalQty || ord.orderMeta.qty
    // 数量口径变了，单价/成本要按新总件数重算，否则 金额 = 单价 × 数量 会对不上。
    if (num(ord.orderMeta.itemsTotal)) {
      ord.orderMeta.unitPrice = Math.round((num(ord.orderMeta.itemsTotal) / ord.orderMeta.qty) * 100) / 100
      ord[3] = ord.orderMeta.unitPrice
    }
    if (num(ord.orderMeta.costTotal)) {
      ord.orderMeta.unitCost = Math.round((num(ord.orderMeta.costTotal) / ord.orderMeta.qty) * 100) / 100
    }
  }
  // 三态只信后端 status（2026-12-01）：发货后后端给 SHIPPED，前端不再按 progress 猜。
  ord.orderMeta.status = od.status || ''
  ord.orderMeta.statusCode = od.status || ord.orderMeta.statusCode || ''
  ord.orderMeta.canShip = od.can_ship === true
}

// 收货人：兼容多种后端字段（姓名字段优先，账号/邮箱一律不用）。
function recipientNameOf(od) {
  const candidates = [
    od.recipient_name,
    od.contact_name,
    od.receiver_name,
    od.shipping_name,
    od.recipient && od.recipient.name,
    od.address && od.address.name,
    od.shipping_address && od.shipping_address.name,
    od.buyer && (od.buyer.name || od.buyer.display_name),
  ]
  for (const value of candidates) {
    const text = String(value == null ? '' : value).trim()
    if (text) return text
  }
  return ''
}

// 收货地址（2026-12-05 用户口径，三端统一）：只展示 line1（line2 仅保存不展示、
// 不拼接；line1 为空才回退），不再拼城市/郡/邮编。结构化快照优先；只有历史整串
// 地址时原样展示（无法可靠拆分城市/邮编，不能误删真实地址）。姓名/电话由
// 「收货人」一行单独展示。
function addressOf(od) {
  return streetAddressOf(od)
}

// 商品明细：契约 items[] 含图/标题/规格/数量/单价/小计；字段名做兼容。
function orderItemsOf(od) {
  const rows = Array.isArray(od.items) ? od.items : []
  return rows.map((it) => {
    const qty = num(it.quantity ?? it.qty) || 1
    const unitPrice = num(it.unit_price ?? it.price ?? it.unitPrice)
    const amount = num(it.amount ?? it.subtotal ?? it.line_total ?? it.total ?? unitPrice * qty)
    const rawSpec = it.spec || it.specification || it.spec_label || it.spec_text || it.sku_spec || ''
    let spec
    if (rawSpec && typeof rawSpec === 'object') {
      spec = Object.entries(rawSpec)
        .filter(([, value]) => value !== null && value !== undefined && String(value) !== '')
        .map(([key, value]) => `${key}: ${value}`)
        .join(' · ')
    } else {
      spec = String(rawSpec || '')
    }
    const image = it.image_url || it.image || it.thumbnail || (Array.isArray(it.images) ? it.images[0] : '') || ''
    return {
      title: it.title || it.name || it.product_title || '商品',
      spec: spec || it.sku_label || '标准款',
      quantity: qty,
      unitPrice,
      amount,
      image,
      cost: num(it.unit_cost ?? it.cost),
    }
  })
}

// 详情缓存的保鲜期：超过这个时间再次进详情页就重拉（物流节点由管理端推进，
// 缓存不能当事实源）。
const ORDER_DETAIL_TTL_MS = 20_000

async function loadOrderDetail(orderId, { force = false } = {}) {
  if (!orderId) return null
  const fetchAt = num(state.orderDetailFetchedAt[orderId])
  const fresh = fetchAt > 0 && Date.now() - fetchAt < ORDER_DETAIL_TTL_MS
  if (!force && state.orderDetails[orderId] && fresh) {
    // 缓存命中也要回填当前行：列表重建后 orderMeta 是新的空对象。
    applyOrderDetail(state.orderDetails[orderId])
    return state.orderDetails[orderId]
  }
  if (!force && state.orderDetailError[orderId]) return null
  if (state.orderDetailLoading[orderId]) return null
  state.orderDetailLoading[orderId] = true
  try {
    const payload = await apiRequest(`/merchant/orders/${encodeURIComponent(orderId)}`)
    const od = payload.order || payload
    state.orderDetails[orderId] = od
    state.orderDetailFetchedAt[orderId] = Date.now()
    applyOrderDetail(od)
    delete state.orderDetailError[orderId]
    return od
  } catch (error) {
    state.orderDetailError[orderId] = (error && error.message) || '订单详情加载失败，请稍后重试'
    return null
  } finally {
    delete state.orderDetailLoading[orderId]
    if (current === 4) render()
  }
}


async function refreshWallet() {
  const payload = await safe(apiRequest('/merchant/wallet'), null)
  if (payload) {
    state.wallet = payload
    // 资金明细列表的页码/总数由 entriesPage 维护，这里只刷新余额与安全状态，
    // 不用 /merchant/wallet 自带的「第 1 页」覆盖当前页数据。
    balance = num(payload.balance)
    walletSecurity = payload.wallet_password_configured ? { remote: true } : null
    passwordGuard = {
      failures: 0,
      until: payload.wallet_password_locked_until ? Date.parse(payload.wallet_password_locked_until) : 0,
    }
  }
}

// 2026-12-04（用户实测「切回钱包管理，提现记录的数字没变」）：提现申请记录原来只在
// 首屏 fetchAll 拉一次（state.withdrawalsDraft 是 boot 快照），切页重拉只刷了余额与
// 资金明细 —— 管理端改了提现状态/原因/金额后，商家端「提现申请记录」和资金明细里的
// 提现行状态一直是旧的。这里补一条单独的提现列表刷新，并入 route 5 的切页重拉。
async function refreshWithdrawals() {
  const payload = await safe(apiRequest('/merchant/wallet/withdrawals?page=1&page_size=100'), null)
  if (!payload) return
  state.withdrawalsApi = payload.items || []
  const drafts = state.withdrawalsApi.map((w) => draftWithdrawal(w))
  // 原地替换：base-2/base-3 的全局 `withdrawals` 与 state.withdrawalsDraft 是同一个
  // 数组引用（populateGlobals 里赋值），整体赋新数组会让经典脚本读到旧列表。
  state.withdrawalsDraft.splice(0, state.withdrawalsDraft.length, ...drafts)
  withdrawals = state.withdrawalsDraft
}

// ---------------------------------------------------------------------------
// 商家端「店铺管理」= 商家商品管理：按商品（SPU）一行（2026-11-29 用户口径）
//
// 与购物端店铺页同口径：一套商品一行，规格（SKU）收进详情抽屉里看；
// 「上架」= 该商品全部在售规格一起上（POST /merchant/listings）。
// 商家端不提供下架：用户口径「商家端不允许下架商品，上架之后想下架只能找系统
// 客服」——卡片/详情里没有下架入口，详情只给「联系平台客服」的说明；后端
// /merchant/listings/unpublish 同样固定 403 UNLIST_VIA_SUPPORT。
// 数据来自 GET /merchant/listings?group=spu（见 loadListingsPage 的 group 参数）。
// ---------------------------------------------------------------------------
const SHOP_ITEM_STATUS_LABEL = {
  LISTED: '已上架',
  PARTIAL: '部分上架',
  UNLISTED: '未上架',
}

function shopPageItems() {
  return (state.listingsPage && state.listingsPage.items) || []
}

function shopItemByProductId(productId) {
  return shopPageItems().find((item) => String(item.product_id) === String(productId)) || null
}

// 价格区间文案：单值就显示单值，区间用 en dash（与卡片其它文案同一套 money 格式）。
function priceRangeText(min, max) {
  const lo = min == null || min === '' ? null : num(min)
  const hi = max == null || max === '' ? null : num(max)
  if (lo === null && hi === null) return '—'
  if (lo !== null && hi !== null && Math.abs(lo - hi) > 0.004) return `${money(lo)} – ${money(hi)}`
  return money(lo === null ? hi : lo)
}

function specText(spec) {
  if (!spec || typeof spec !== 'object') return '标准款'
  const parts = Object.entries(spec)
    .filter(([, value]) => value !== null && value !== undefined && String(value) !== '')
    .map(([key, value]) => `${key}: ${value}`)
  return parts.length ? parts.join(' · ') : '标准款'
}

// ---------------------------------------------------------------------------
// 规格级价格（2026-12-01）：后端在商家商品列表/详情的 SKU 上新增 sku_price /
// sku_cost 字段，管理端改价后商家端立刻能看出分规格价格。展示一律「规格级
// 字段优先，缺失回落旧字段」：
//   · SPU 行：sku_price_min/sku_price_max（区间）→ sku_price（单值）→ price_min/max → price
//   · SKU 行/规格表：sku.sku_price → sku.price（旧）；成本同理 sku_cost → cost
// ---------------------------------------------------------------------------
function firstPrice(...values) {
  for (const v of values) {
    if (v !== null && v !== undefined && v !== '') return v
  }
  return null
}

// 带 _min/_max 后缀的价格区间文案（prefix='sku_price' 读 sku_price_min/max）；
// 没有任何该组字段时返回 ''（由调用方回落）。
function skuPriceRangeText(item, prefix) {
  if (!item || typeof item !== 'object') return ''
  const lo = firstPrice(item[`${prefix}_min`])
  const hi = firstPrice(item[`${prefix}_max`])
  if (lo != null && hi != null) return priceRangeText(lo, hi)
  const single = firstPrice(item[prefix], hi, lo)
  return single == null ? '' : priceRangeText(single, single)
}

// 商品卡/详情的价格文案：规格级（skuPrice）优先，缺失回落整品（basePrice），再回落 '—'。
function priceTextWithSku(item, skuPrefix, basePrefix) {
  return skuPriceRangeText(item, skuPrefix) || skuPriceRangeText(item, basePrefix) || '—'
}

// 商品名截断（2026-12-01 用户要求）：展开明细里的商品名最多 35 字符，其余省略号；
// CSS 单行 ellipsis 保留作容器宽度兜底，title 属性始终给全名。
const PRODUCT_NAME_CLIP = 35
function productNameClip(name) {
  const s = String(name == null ? '' : name)
  return s.length > PRODUCT_NAME_CLIP ? `${s.slice(0, PRODUCT_NAME_CLIP)}…` : s
}

function shopThumbHtml(item) {
  // productThumb 读 p[5]（真实图 URL）与 p[4]（无图时的 SVG 类型）。
  return productThumb([
    item.name || '商品', '', 0, 0, artTypeOf(item.name), item.image_url || item.image || '',
  ])
}

// 本店在售规格（多规格一致化 2026-11-29 R2/Q9）：后端契约下 variants 只返回在售
// 规格；旧接口仍可能带 UNLISTED / PLATFORM_REMOVED，这里再过滤一次，保证
// 「平台已下架」规格不出现在商家端（只在管理端商家商品管理详情可见）。
function listedShopVariants(item) {
  const variants = Array.isArray(item.variants) ? item.variants : []
  return variants.filter((variant) => !variant || !variant.status || variant.status === 'LISTED')
}

function shopListedCount(item, variants) {
  return firstCount(
    item.listed_count,
    item.sku_count,
    variants ? variants.length : null,
  ) || 0
}

function shopCardHtml(item, index) {
  const status = item.status || 'LISTED'
  const statusLabel = SHOP_ITEM_STATUS_LABEL[status] || '已上架'
  const listedCount = shopListedCount(item, listedShopVariants(item))
  const buttons = [action('查看详情', `productDetail(${index})`)]
  if (status !== 'LISTED') {
    // 未上架 / 部分上架：一次补齐该商品全部在售规格（后端幂等，已上架的会跳过）。
    buttons.push(action('上架商品', `listProductFromShop('${item.product_id}')`, true))
  }
  // 商家端不提供「下架」：上架后想下架只能联系平台客服（2026-11-29 用户口径）。
  // 卡片显示「在售规格数」（Q3：只给数量，不显示 N/M 分数）。
  // S-36：活动商品在品类行尾加【活动】。
  const costHtml = priceTextWithSku(item, 'sku_cost', 'cost')
  return `<article class="card product"><button class="product-image" onclick="productDetail(${index})" aria-label="查看${esc(item.name || '商品')}详情">${shopThumbHtml(item)}</button><div class="body"><button class="product-name" onclick="productDetail(${index})">${esc(item.name || '平台商品')}</button><p class="small">${esc(item.merchant_category_label || '平台商品')}　·　${listedCount} 个规格　${tag(statusLabel)}${activityTagHtml(item)}</p><div class="product-prices"><div><label>${costPriceLabelHtml()}</label><b>${costHtml}</b></div><div><label>零售价</label><b class="red">${priceTextWithSku(item, 'sku_price', 'price')}</b></div></div><div class="actions">${buttons.join('')}</div></div></article>`
}

// S-35：表头「成本价」+ 口径 tooltip（hover / 键盘聚焦都能看，title 兜底）。
function costPriceLabelHtml() {
  // 2026-12-02（用户加急、明确要求）：**不得展示成本价口径说明**（公式/折扣比例）。
  // 原来这里的 ⓘ 悬停气泡已整体移除，只保留「成本价」三个字。
  return '成本价'
}

// S-36：活动商品标记（既有活动色 = .tag orange；无活动不显示）。
function activityTagHtml(item) {
  const active = item && (item.activity === true || item.is_activity === true)
  return active ? '<span class="tag orange" style="margin-left:6px">活动</span>' : ''
}

// S-37（2026-12-02）：「全部品类」下拉的固定顺序 —— 第 1 项「全部品类」、
// 第 2 项「电子产品」，其余保持既有顺序。排序固定在前端，不依赖接口返回顺序。
// 2026-12-04：品类名由接口按请求语言下发，英文模式下第 2 项是 `Electronics`
// （从 /merchant/catalog/categories 取），不能再用写死的中文名。
const CATEGORY_PINNED_SECOND = '电子产品'

function pinnedCategoryName() {
  const hit = (state.categories || []).find((item) => item && item.id === 'ELECTRONICS')
  return (hit && String(hit.name || '').trim()) || CATEGORY_PINNED_SECOND
}

function orderedCategoryOptions(names) {
  const pinned = pinnedCategoryName()
  const rest = []
  for (const name of names || []) {
    const label = String(name == null ? '' : name).trim()
    if (!label || label === '全部品类' || label === pinned) continue
    if (!rest.includes(label)) rest.push(label)
  }
  return ['全部品类', pinned, ...rest]
}


function shopCatalogueHtml() {
  const items = shopPageItems()
  // S-28：只列本店在售商品用到的品类；集合尚未就绪时用当前页商品兜底。
  const fallback = items.map((item) => String(item.merchant_category_label || '').trim()).filter(Boolean)
  const source = listedCategories.length ? listedCategories : fallback
  // S-37：第 1 项【全部品类】、第 2 项【电子产品】，其余按既有顺序（前端固定）。
  const categories = orderedCategoryOptions(source)
  const select = `<select onchange="category=this.value;shopProductPage=1;render()">${categories
    .map((name) => `<option${category === name ? ' selected' : ''}>${esc(name)}</option>`)
    .join('')}</select>`
  const toolbar = `<section class="card" style="margin-bottom:22px"><div class="toolbar" style="margin-bottom:0"><label class="small">商品品类</label>${select}<input id="query" placeholder="输入商品名称搜索" value="${esc(search)}"${inputGuard()}><button class="primary" onclick="search=document.getElementById('query').value;shopProductPage=1;render()">查询</button><button onclick="search='';category='全部品类';shopProductPage=1;render()">重置</button></div></section>`
  const pager = `<div class="${pagerClass(window.shopPages, shopProductPage)}"><div>${action('上一页', 'shopProductPage--;render()', false, shopProductPage === 1 || window.shopLoading)}${pageWindow(window.shopPages, shopProductPage, (page) => action(String(page), `shopProductPage=${page};render()`, shopProductPage === page, window.shopLoading))}${action('下一页', 'shopProductPage++;render()', false, shopProductPage === window.shopPages || window.shopLoading)}</div></div>`
  return head('店铺管理', '管理本店已上架商品，查看商品信息与销售价格。', action('前往选品上架', 'go(2)', true))
    + toolbar
    + `<div class="section-label"><b>本店商品</b><span>共 ${num(window.shopTotal)} 件商品</span></div>`
    + `<div class="products">${items.map(shopCardHtml).join('')}</div>`
    + (items.length ? '' : '<div class="card empty-state">暂无符合条件的商品，请调整筛选或前往上架中心选品。</div>')
    + pager
}

// 规格表外层的限高：桌面端 .tablewrap 自带滚动，46vh 让长表在弹窗里再套一层内滚动。
// 手机壳的样式把 .tablewrap 设成 overflow:visible（表格整表铺开随页面滚动），限高只会让
// 表格从容器里溢出到滚动区之外——规格一多，弹窗的可滚动高度远超内容流高度，吸底的【关闭】
// 被带出视口（2026-12-05 手机实测「规格过多时【关闭】跟着滑走」，34 规格商品可复现）。
// 手机壳不写限高，整表随弹窗滚动，sticky 操作栏照常吸底。
function specTableLimitStyle() {
  return window.__JOYPLAY_MOBILE__ ? '' : ' style="max-height:46vh"'
}

// 规格表（店铺管理）：只列在售规格，列为 规格 / 零售价 / 成本价（与上架中心详情同口径）。
// 2026-12-01：规格级 sku_price/sku_cost 优先，缺失回落旧 price/cost。
function shopVariantTableHtml(variants) {
  if (!variants.length) return '<p class="small">暂无在售规格</p>'
  const rows = variants.map((variant) => {
    const price = firstPrice(variant.sku_price, variant.price)
    const cost = firstPrice(variant.sku_cost, variant.cost)
    return `<tr><td>${esc(specText(variant.specification))}</td><td>${moneyOrDash(price)}</td><td>${moneyOrDash(cost)}</td></tr>`
  }).join('')
  return `<div class="tablewrap"${specTableLimitStyle()}><table><thead><tr><th>规格</th><th>零售价</th><th>${costPriceLabelHtml()}</th></tr></thead><tbody>${rows}</tbody></table></div>`
}

function moneyOrDash(value) {
  if (value === null || value === undefined || value === '') return '—'
  return money(num(value))
}

function openShopProductDetail(index) {
  const item = shopItemByProductId((state.productIds || [])[index])
  if (!item) return
  const variants = listedShopVariants(item)
  const listedCount = shopListedCount(item, variants)
  const buttons = []
  if (item.status !== 'LISTED') {
    buttons.push(action('上架全部规格', `listProductFromShop('${item.product_id}')`, true))
  }
  // 商家端没有「下架该商品」：下架需联系平台客服（2026-11-29 用户口径）。
  // 注意：base-3 的 modal 会跑 compactCopy()，它会把 <div class="rule"> 整块按白名单
  // 过滤掉（规格表会被吃掉）。规格区因此用 <p class="small"> + .tablewrap，不用 .rule。
  const body = `<div class="product-detail-art">${shopThumbHtml(item)}</div><h3>${esc(item.name || '平台商品')}</h3><div class="info"><div><label>商品ID</label>${esc(item.product_id)}</div><div><label>商品品类</label>${esc(item.merchant_category_label || '—')}${activityTagHtml(item)}</div><div><label>零售价</label><b class="red">${priceTextWithSku(item, 'sku_price', 'price')}</b></div><div><label>在售规格</label>${listedCount}</div></div><p class="small" style="margin-top:14px"><b>本店规格（${variants.length} 个）</b></p>${shopVariantTableHtml(variants)}<p class="small" style="margin-top:10px">上架时该商品全部在售规格一起上架。</p><p class="small" style="margin-top:6px">如需下架商品，请联系平台客服。</p>`
  // 2026-12-05（手机实测）：标题只留「商品详情」——统一弹窗的圆形色调图标不要（看着像
  // 感叹号），标题里的商品名也不要（正文 <h3> 已有商品名，重复）。上架中心详情同样处理。
  window.__JOYBUY_MODAL_NO_ICON__ = true
  try {
    modal('商品详情', body, buttons.join(''))
  } finally {
    window.__JOYBUY_MODAL_NO_ICON__ = false
  }
}

async function refreshShopListings() {
  // 写操作后只重拉「店铺管理」当前页（保持页码与筛选），其它模块不重绘。
  state.listingsPage.stale = true
  state.catalogPage.stale = true
  if (current === 1) {
    await loadListingsPage({
      page: state.listingsPage.page,
      q: search,
      category,
    })
    render()
  } else {
    render()
  }
}

// ---------------------------------------------------------------------------
// 演示逻辑停用 + 动作函数真实化
// ---------------------------------------------------------------------------
function overrideActions() {
  // 1) 演示持久化与模拟器全部停用（渲染函数不动）。
  save = () => {}
  persistV2 = () => {}
  syncReferralReceipts = () => {}
  recordMerchantOnline = () => {}
  auditShipping = () => {}
  runMerchantAutoProgress = () => false
  merchantAutoProgressTimer = () => {}
  syncConfirmedOrders = () => {}
  scheduleFollowerMidnight = () => {}
  normalizeFollowers = () => followerState
  payoutExamples = []

  // 2) 资金明细 / 提现记录 → 真实数据
  // 资金明细 → 当前服务端页（含 WITHDRAWAL 的占款/退回流水，它本身就是资金变动）。
  allFundRows = () => state.entries.map((e) => {
    const withdrawal = e.kind === 'WITHDRAWAL' && e.withdrawal_id
      ? state.withdrawalsDraft.find((w) => w.id === e.withdrawal_id)
      : null
    const rawState = withdrawal
      ? withdrawal.state
      : e.state === 'COMPLETED' ? '已完成' : e.state === 'FAILED' ? '失败' : '处理中'
    // 2026-11-28 用户要求：转账失败/打回原因要能在【资金明细】里直接看到。
    // 优先取提现单 reason；提现单不在当前缓存页时从流水 note 兜底
    // （后端退回流水写法为「提现退回 XXXXXXXX：原因」）。
    const noteReason = /^提现退回[^：]*：([\s\S]+)$/.exec(String(e.note || ''))
    const reason = withdrawal ? String(withdrawal.reason || '') : noteReason ? noteReason[1] : ''
    return {
      time: fmtDT(e.occurred_at),
      type: WALLET_TYPE[e.kind] || e.kind,
      id: e.id,
      // S08：充值单号（RC…），与管理端资金流水同一个号。
      serial: e.serial || '',
      // X2-01：资金流水「关联单号」只展示子单号（父单号仅后台关联用）。
      order: e.merchant_order_no || e.merchant_order_id || e.sub_order_id || e.order_id || '—',
      amount: num(e.amount),
      state: rawState,
      // 仅提现类且确有原因的行带值；无原因保持空串（列表不占位）。
      reason,
      // 提现申请只在本页能查到对应提现单时才接到「提现处理明细」。
      payout: withdrawal ? withdrawal.id : null,
    }
  })
  opsPayouts = () => state.withdrawalsDraft

  // 3) 发货 → POST /merchant/orders/{id}/ship
  //    文档05 S2-01/S2-02：校验顺序 ①状态不可发货 ②已封店 ③余额不足；
  //    失败必须就近提示（详情页 #shipError / 列表页 toast），不允许「点了没反应」。
  function shipErrorText(message) {
    return String(message || '').trim() || '发货失败，请稍后重试'
  }
  function showShipError(message, orderId) {
    const text = shipErrorText(message)
    if (orderId) state.shipErrors[orderId] = text
    const inline = document.getElementById('shipError')
    if (inline) inline.textContent = text
    toast(text, /成功/.test(text) ? 'success' : 'danger')
  }
  ship = async function (i) {
    const o = orders[i]
    if (!o || !o.orderMeta) return
    if (o.orderMeta.progress >= 0) { toast('该订单已发货，请勿重复提交', 'info'); return }
    // ② 封店优先于余额（后端同样校验；这里先给文案，避免无谓请求）。
    if (merchantSuspended()) {
      closeModal()
      showShipError('您当前店铺状态是已封店，无法发货，如需发货请联系客服。', o[0])
      return
    }
    const onList = current === 3
    try {
      const payload = await merchantWrite(`/merchant/orders/${o[0]}/ship`, {})
      applyOrderDetail(payload.order)
      closeModal()
      delete state.shipErrors[o[0]]
      toast('发货成功，订单进入待出库阶段', 'success')
      // 成功即刷新：列表状态 → 已发货；资金明细出现 −成本 一条。
      state.ordersPage.stale = true
      state.entriesPage.stale = true
      delete state.orderDetails[o[0]]
      if (onList) {
        await loadOrdersPage({
          page: state.ordersPage.page,
          q: queryOrder,
          status: orderFilter,
          start: orderFrom,
          end: orderTo,
        })
      } else {
        if (current === 4) await loadOrderDetail(o[0], { force: true })
        else render()
      }
      await refreshWallet()
    } catch (error) {
      // 业务码：余额不足 / 已封店 / 已发货 —— 后端 message 原样提示。
      showShipError(error && error.message, o[0])
      if (current === 4) render()
    }
  }

  // 4) 上架 → POST /merchant/listings（确认弹层沿用原码结构）
  const prevListProduct = listProduct
  listProduct = function (i) {
    // 文档04 M06：封店只拦新增上架（含商品池 publish），提示语按文档统一。
    if (merchantSuspended()) { toast('店铺已封店，请联系平台'); return }
    if (listed.includes(i)) { toast('该商品已上架'); return }
    if (!products[i]) return
    prevListProduct(i)
  }
  // 上架结果提示（多规格一致化 R1.4）：后端整批处理，返回 listed（真正上架的数量）
  // 与 skipped[]（reason=REMOVED_BY_PLATFORM 为平台已下架、ALREADY_LISTED 为原本在售）。
  function listingResultToast(payload) {
    const listedCount = num(payload && payload.listed)
    const skipped = Array.isArray(payload && payload.skipped) ? payload.skipped : []
    const removed = skipped.filter((row) => row && row.reason === 'REMOVED_BY_PLATFORM').length
    if (removed) toast(`已上架 ${listedCount} 个规格，跳过 ${removed} 个平台已下架规格`)
    else if (listedCount) toast(`已上架 ${listedCount} 个规格`)
    else toast('该商品已在您的店铺在售')
  }
  confirmListing = async function (i) {
    if (merchantSuspended()) { closeModal(); toast('店铺已封店，请联系平台'); return }
    if (pendingListing !== i) return
    pendingListing = null
    const productId = state.productIds[i]
    if (!productId) { toast('商品数据缺失，无法上架'); return }
    try {
      const payload = await merchantWrite('/merchant/listings', { product_id: productId })
      closeModal()
      listingResultToast(payload)
      // 写操作只刷新受影响的那一页：保持当前页码与筛选，重拉后 listed 标记随之下发。
      state.listingsPage.stale = true
      state.catalogPage.stale = true
      if (current === 2) {
        await loadCatalogPage({
          page: state.catalogPage.page,
          q: search,
          category,
        })
      } else if (current === 1) {
        await loadListingsPage({
          page: state.listingsPage.page,
          q: search,
          category,
        })
      } else {
        render()
      }
    } catch (error) {
      closeModal()
      toast(error.message || '上架失败')
    }
  }

  // 4b) 店铺管理（商家商品管理）→ 每个商品（SPU）一行，规格在详情里看/选
  //     （2026-11-29 用户口径：与购物端店铺页同一套商品、规格在详情里选）。
  const baseCatalogue = catalogue
  catalogue = function (own) {
    return own ? shopCatalogueHtml() : baseCatalogue(false)
  }
  const baseProductDetail = productDetail
  productDetail = function (i) {
    if (state.catalogMode === 'shop') {
      openShopProductDetail(i)
      return
    }
    if (state.catalogMode === 'catalog') {
      openCatalogProductDetail(i)
      return
    }
    return baseProductDetail(i)
  }

  // 4c) 上架中心详情（多规格一致化 R1.2/R1.3）：实时拉
  //     GET /merchant/catalog/products/<uuid>，渲染 规格 / 零售价 / 成本价 三列表；
  //     行数 = 卡片徽标数（只列可售规格）。
  function openCatalogProductDetail(index) {
    const productId = state.productIds[index]
    const p = products[index]
    if (!p) return
    const specCount = p[6]
    const isListed = listed.includes(index)
    // S-36：活动商品在品类后加【活动】；S-35：成本价列表头带口径 tooltip。
    const info = `<div class="info"><div><label>商品ID</label>${esc(productId || '—')}</div><div><label>商品品类</label>${esc(p[1])}${p[10] ? '<span class="tag orange" style="margin-left:6px">活动</span>' : ''}</div><div><label>${costPriceLabelHtml()}</label><b>${p[8] || money(p[3])}</b></div><div><label>零售价</label><b class="red">${p[9] || money(p[2])}</b></div></div>`
    const specBlock = `<p class="small" style="margin-top:14px"><b id="catalogSpecTitle">商品规格${specCount != null ? `（${specCount} 个）` : ''}</b></p><div id="catalogSpecTable"><p class="small">规格加载中…</p></div>`
    const body = `<div class="product-detail-art">${productThumb(p)}</div><h3>${esc(p[0])}</h3>${info}${specBlock}<p class="small" style="margin-top:10px">上架时该商品全部在售规格一起上架。</p><p class="small" style="margin-top:6px">如需下架商品，请联系平台客服。</p>`
    const buttons = isListed ? '' : action('上架至我的店铺', `listProduct(${index})`, true)
    // 2026-12-05（手机实测）：上架中心详情弹窗标题左侧不要色调图标（与店铺商品详情一致）。
    window.__JOYBUY_MODAL_NO_ICON__ = true
    try {
      modal('商品详情', body, buttons)
    } finally {
      window.__JOYBUY_MODAL_NO_ICON__ = false
    }
    state.detailFor = productId || ''
    if (!productId) {
      const table = document.getElementById('catalogSpecTable')
      if (table) table.innerHTML = '<p class="small">暂无规格</p>'
      return
    }
    apiRequest(`/merchant/catalog/products/${productId}`).then((payload) => {
      const detail = (payload && payload.product) || payload || {}
      const rows = listableSkus(detail)
      const count = firstCount(detail.listable_sku_count, rows.length, specCount)
      if (productId && count != null) {
        // 列表接口没给规格数时用详情回填缓存，卡片徽标与详情行数保持一致。
        state.specCounts[productId] = {
          listable: count,
          total: firstCount(detail.sku_total, detail.sku_count, rows.length),
        }
      }
      if (state.detailFor !== productId) return
      const table = document.getElementById('catalogSpecTable')
      const title = document.getElementById('catalogSpecTitle')
      if (table) table.innerHTML = catalogSpecTableHtml(detail)
      if (title && count != null) title.textContent = `商品规格（${count} 个）`
      if (specCount == null) {
        rebuildProducts()
        render()
      }
    }).catch(() => {
      if (state.detailFor !== productId) return
      const table = document.getElementById('catalogSpecTable')
      if (table) table.innerHTML = '<p class="small red">规格加载失败，请稍后重试。</p>'
    })
  }

  function specLabelOf(sku) {
    const label = sku.spec_label || sku.specLabel || sku.label
    if (label) return String(label)
    return specText(sku.specification)
  }

  function catalogSpecTableHtml(detail) {
    const rows = listableSkus(detail)
    if (!rows.length) return '<p class="small">暂无规格</p>'
    // S-35：折扣待补的商家不展示「等于零售价」的假成本价。
    const body = rows.map((sku) => {
      // 规格级价格：后端新契约的 skus[].sku_price/sku_cost 优先（管理端改价后
      // 商家端立刻能看出分规格价格）；缺失回落旧 price/cost，再回落整品价。
      const price = firstPrice(sku.sku_price, sku.price, sku.retail_price, sku.current_price, detail.price)
      const cost = firstPrice(sku.sku_cost, sku.cost, sku.cost_price, detail.cost)
      return `<tr><td>${esc(specLabelOf(sku))}</td><td>${moneyOrDash(price)}</td><td>${moneyOrDash(cost)}</td></tr>`
    }).join('')
    return `<div class="tablewrap"${specTableLimitStyle()}><table><thead><tr><th>规格</th><th>零售价</th><th>${costPriceLabelHtml()}</th></tr></thead><tbody>${body}</tbody></table></div>`
  }

  // 上架：确认后一次上架该商品全部在售规格（后端按 SKU 幂等，已上架的跳过）。
  window.listProductFromShop = function (productId) {
    // 商品池整品/全部规格上架（批量上架）：封店时同样拒绝，提示语按文档。
    if (merchantSuspended()) { toast('店铺已封店，请联系平台'); return }
    const item = shopItemByProductId(productId)
    if (!item) { toast('商品数据缺失，无法上架'); return }
    modal(
      esc(`确认上架 · ${item.name || ''}`),
      `<div class="review-product"><div class="review-product-art">${shopThumbHtml(item)}</div><div><h3>${esc(item.name || '')}</h3><p class="small">${esc(item.merchant_category_label || '')}　·　共 ${num(item.total_sku_count)} 个规格</p></div></div><div class="info"><div><label>零售价</label><b class="red">${priceTextWithSku(item, 'sku_price', 'price')}</b></div><div><label>上架规格</label>${num(item.total_sku_count)} 个（全部在售规格）</div></div><p class="small" style="margin-top:14px">确认将该商品的全部在售规格上架至您的店铺？平台已下架的规格不会被上架。</p>`,
      action('确认上架', `confirmShopListing('${item.product_id}')`, true),
    )
  }
  window.confirmShopListing = async function (productId) {
    if (merchantSuspended()) { closeModal(); toast('店铺已封店，请联系平台'); return }
    try {
      const payload = await merchantWrite('/merchant/listings', { product_id: productId })
      closeModal()
      listingResultToast(payload)
      await refreshShopListings()
    } catch (error) {
      closeModal()
      toast(error.message || '上架失败')
    }
  }

  // 商家端不提供自助下架（2026-11-29 用户口径）：原来的 unlistProduct /
  // confirmShopUnpublish（POST /merchant/listings/unpublish）整块删除。后端该路由
  // 现在固定 403 UNLIST_VIA_SUPPORT，商家需要下架只能联系平台客服处理。

  // 5) 钱包密码 → POST /merchant/wallet/password（弹层结构沿用原码）
  // 0mf-d：若本次设置是由「申请提现」在未设密码时引导出来的（__wpinThenWithdraw
  // 意图标记），设置成功后自动接回申请提现弹层；轻量重拉 wallet 保证 balance /
  // wallet_password_configured 最新。意图在 closeModal 里兜底清除（取消即作废）。
  saveWalletPassword = async function () {
    if (passwordBusy) return
    const pass = document.getElementById('newWpin').value
    const confirm = document.getElementById('confirmWpin').value
    const error = document.getElementById('passwordError')
    if (!/^\d{6}$/.test(pass)) { error.textContent = '钱包密码必须为6位数字'; return }
    if (pass !== confirm) { error.textContent = '两次输入的密码不一致'; return }
    passwordBusy = true
    const button = document.getElementById('passwordSaveButton')
    button.disabled = true
    try {
      const body = { new_password: pass, confirm_password: confirm }
      if (walletSecurity) body.old_password = document.getElementById('oldWpin').value
      await merchantWrite('/merchant/wallet/password', body)
      walletSecurity = { remote: true }
      const thenWithdraw = window.__wpinThenWithdraw === true
      window.__wpinThenWithdraw = false
      closeModal()
      render()
      toast('钱包密码已设置')
      if (thenWithdraw) {
        await refreshWallet()
        withdrawModal()
      }
    } catch (err) {
      error.textContent = err.message || '密码保存失败，请重试'
    } finally {
      passwordBusy = false
      button.disabled = false
    }
  }

  // 6) 提现验证弹层（去掉示例手续费/示例报价卡）+ 提交 → POST withdrawals
  verifyWithdrawalModal = function () {
    const w = pendingWithdrawal
    if (!w) return
    modal(
      '验证钱包密码',
      `<p class="small">本次申请提现</p><h2 class="red" style="margin:15px 0">${money(w.amount)}</h2>` +
      `<p class="small">收款方式：${w.method}　${esc(maskAccount(w))}</p>` +
      (w.coin ? `<p class="small">币种：${esc(w.coin)}　链类型：${esc(w.network)}</p>` : '') +
      // 0mf-d：钱包密码输入防浏览器自动填充/保存（同 base-3 setWalletPassword 组合）。
      `<form id="withdrawPasswordForm" onsubmit="event.preventDefault();confirmWithdrawal()"><label class="field-label" for="withdrawWpin">钱包密码</label><input id="withdrawWpin" data-wpin="1" type="text" minlength="6" maxlength="6" inputmode="numeric" pattern="[0-9]{6}" placeholder="请输入钱包密码" required${inputGuard('new-password')} style="width:100%;-webkit-text-security:disc"><p id="withdrawPasswordError" class="small red" role="alert"></p></form>`,
      '<button class="primary" id="withdrawConfirmButton" type="submit" form="withdrawPasswordForm">确认提现</button>',
    )
    wpinGuard()
  }
  confirmWithdrawal = async function () {
    if (passwordBusy || !pendingWithdrawal) return
    const error = document.getElementById('withdrawPasswordError')
    const pass = document.getElementById('withdrawWpin').value
    const button = document.getElementById('withdrawConfirmButton')
    if (!/^\d{6}$/.test(pass)) { error.textContent = '钱包密码必须为6位数字'; return }
    passwordBusy = true
    button.disabled = true
    try {
      const w = pendingWithdrawal
      if (num(w.amount) > num(balance)) { error.textContent = '可用余额已变更，请重新申请'; return }
      const body = { method: w.bank ? 'BANK' : 'CHAIN', amount: w.amount, wallet_password: pass }
      if (w.bank) {
        body.bank = { name: w.bank.name, account: w.account, holder: w.bank.holder, branch: w.bank.branch, code: w.bank.code }
      } else {
        body.chain = { coin: w.coin || 'USDT', network: w.network || 'TRC-20', address: w.account }
      }
      const payload = await merchantWrite('/merchant/wallet/withdrawals', body)
      state.withdrawalsDraft.unshift(draftWithdrawal(payload.withdrawal))
      withdrawals = state.withdrawalsDraft
      pendingWithdrawal = null
      closeModal()
      await refreshWallet()
      // 新提现会在钱包流水里生成一条 WITHDRAWAL 占款记录：原地刷新当前页。
      if (current === 5) {
        await loadEntriesPage({ page: state.entriesPage.page, kindLabel: merchantWalletType })
      } else {
        state.entriesPage.stale = true
        render()
      }
      modal(
        '提现申请成功',
        `<div class="success-icon">✓</div><p style="text-align:center">${money(w.amount)} 的提现申请已提交</p>` +
        '<div class="rule">钱包密码验证通过。申请状态：待审核。您可以在提现申请记录中查看处理进度。</div>',
      )
    } catch (err) {
      error.textContent = err.message || '验证失败，请重试'
    } finally {
      passwordBusy = false
      button.disabled = false
    }
  }

  // 7) 钱包密码找回：无对应后端流程，改为联系客服引导（原演示提交流程删除）。
  requestWalletReset = function () {
    modal(
      '找回钱包密码',
      `<div class="info"><div><label>店铺名称</label><span data-i18n-skip>${esc(shopProfile.name)}</span></div><div><label>店铺 ID</label>${esc(immutableShopId)}</div></div>` +
      '<div class="rule">钱包密码找回需联系平台客服，核实店铺资料后由客服重置。</div>',
      action('联系客服', 'support()', true),
    )
  }
  submitResetRequest = () => {}
  completeWalletReset = () => {}

  // 8) 消息发送
  //    - 买家↔商家会话（chatKind=THREAD）→ POST /merchant/chats/{id}/messages，
  //      需求 2：body + image_url 一起发（文字与图片至少一个）；
  //    - 平台客服/旧买家咨询（SupportConversation）→ POST /merchant/conversations/{id}/messages，纯文字。
  sendChat = async function () {
    const el = document.getElementById('chatInput')
    const v = el.value.trim()
    let image = ''
    try {
      if (chatImageUploading) { toast('图片还在上传，请稍后再发送'); return }
      if (chatImageDraft && chatImageDraft.conversation === activeConversation) image = chatImageDraft.url
    } catch { /* base 脚本尚未加载（理论上不会走到） */ }
    if (!v && !image) { toast('请输入消息内容或添加图片'); return }
    const conv = activeConversation === -1 ? null : conversations[activeConversation]
    const convId = conv ? conv.id : state.supportConvId
    if (!convId) { toast('会话尚未就绪，请稍后再试'); return }
    const isThread = Boolean(conv && conv.chatKind === 'THREAD')
    try {
      let msg
      if (isThread) {
        const payload = await merchantWrite(`/merchant/chats/${convId}/messages`, { body: v, image_url: image })
        const sent = payload.message || {}
        msg = ['me', sent.body || '', fmtDT(sent.created_at), sent.image_url || '']
        chatImageDraft = null
        chatImageUploading = false
        if (conv && payload.thread && payload.thread.context_product) conv.contextProduct = payload.thread.context_product
      } else {
        const payload = await merchantWrite(`/merchant/conversations/${convId}/messages`, { text: v })
        msg = ['me', payload.message.text, fmtDT(payload.message.created_at)]
      }
      if (conv) conv.messages.push(msg)
      else supportMessages.push(msg)
      // 发送成功才清空输入框（渲染层会恢复草稿，这里必须先清）。
      if (el) el.value = ''
      chatDraftText = ''
      scrollChatToBottomNext()
      render()
      document.getElementById('chatInput').focus()
      const h = document.getElementById('chatHistory')
      h.scrollTop = h.scrollHeight
    } catch (error) {
      toast(error.message || '发送失败')
    }
  }

  // 9) 会话详情懒加载（列表只带最后一条，进线程再取全量；打开即已读）。
  //    需求 3：买家↔商家会话每次「切换到这个会话」都重拉一次详情，顺带刷新
  //    context_product——买家换了商品，商家端切回会话即可看到 B 商品。
  const folioRender = render
  let threadLoading = false
  render = function () {
    folioRender()
    maybeLoadThread()
  }
  function maybeLoadThread() {
    if (current !== 9 || threadLoading) return
    // S-32：会话已结束的空态下不预取任何会话正文。
    if (state.chatNoSelection === true) return
    const shell = document.querySelector('.chat-shell')
    if (!shell) return
    // dataset.view === 'thread' 是手机壳（merchant-mobile.js）的打开态标记；
    // 桌面版没有这个壳，选中会话即视为打开（__FOLIO_DESKTOP__ 守卫，手机路径零影响）。
    // batch4：手机壳的 dataset.view 在 render() 之后才写，必须同时认显式点击标记，
    // 否则首帧不会拉详情 → 先只渲染列表自带的最后一条预览，过一会儿才补齐历史。
    const wantsThread = shell.dataset.view === 'thread'
      || window.__FOLIO_DESKTOP__ === true
      || state.chatThreadWanted === true
    if (!wantsThread) return
    const conv = activeConversation === -1 ? null : conversations[activeConversation]
    const convId = conv ? conv.id : state.supportConvId
    if (!convId) return
    const isThread = Boolean(conv && conv.chatKind === 'THREAD')
    if (isThread) {
      if (state.threadLoadedFor === convId) return
    } else if (state.convLoaded[convId]) {
      return
    }
    threadLoading = true
    // 买家会话没有单独的详情接口：/messages 同时返回 thread（含商品上下文）+ messages。
    const path = isThread ? `/merchant/chats/${convId}/messages` : `/merchant/conversations/${convId}`
    apiRequest(path).then((payload) => {
      const rows = isThread ? (payload.messages || []) : ((payload.conversation || {}).messages || [])
      const msgs = rows.map((m) => {
        // crisp / 买家图片消息：images[] / image_urls[] / image_url 单图都归一。
        const images = messageImageUrls(m)
        const role = m.sender === 'MERCHANT' || m.sender_kind === 'merchant' ? 'me' : 'them'
        const text = isThread ? (m.body || '') : (m.text || '')
        return [role, text, fmtDT(m.created_at), images[0] || '', images]
      })
      if (conv) {
        conv.messages = msgs.length ? msgs : conv.messages
        conv.unread = 0
        if (isThread && payload.thread) conv.contextProduct = payload.thread.context_product || conv.contextProduct || null
      } else {
        supportMessages = msgs.length ? msgs : supportMessages
        // 平台客服会话的未读红标只在商家主动点开会话时清零（openSupportConversation）；
        // 这里的详情拉取是首帧预取，不能顺手把红标抹掉。
      }
      if (isThread) state.threadLoadedFor = convId
      else state.convLoaded[convId] = true
      threadLoading = false
      // 会话正文首帧到位后贴底（打开会话要停在最新消息）。
      scrollChatToBottomNext()
      render()
    }).catch(() => {
      threadLoading = false
      // S-12：详情拉取失败也要撤掉骨架，否则消息区会永远停在 loading。
      if (isThread) state.threadLoadedFor = convId
      else state.convLoaded[convId] = true
      render()
    })
  }

  // 10) 通知：详情懒加载 + 已读 + 回复 → /merchant/notifications/*
  viewNotice = async function (i) {
    const n = systemNotices[i]
    if (!n) return
    if (n.__nid && !readNotices.includes(i)) {
      await safe(apiRequest(`/merchant/notifications/${n.__nid}`), null)
      readNotices.push(i)
      if (typeof window.markNoticeReadLocally === 'function') window.markNoticeReadLocally(n.__nid)
    }
    render()
    // 2026-12-03（第二轮需求 C）：通知详情不展示时间。
    // 2026-12-04 i18n 审计：通知标题 / 正文都是后台录入的数据，加 data-i18n-skip
    // 让本地化层保持原文（弹窗标题是通知类型，仍需翻译）。
    modal(n[0], `<h3 data-i18n-skip>${n[1]}</h3><p data-i18n-skip>${n[2]}</p>`)
  }
  markAllPushedNoticesRead = async function () {
    await safe(merchantWrite('/merchant/notifications/mark-all-read', {}), null)
    readNotices = systemNotices.map((_, i) => i)
    state.reviews.forEach((r) => { r.merchantRead = true })
    state.notifications.forEach((n) => { n.read = true })
    if (state.noticeCounts) {
      state.noticeCounts.UNREAD = 0
      state.noticeCounts.READ = num(state.noticeCounts.ALL)
    }
    render()
  }
  merchantProductReviews = () => state.reviews
  saveMerchantReviewChange = (id, fn) => {
    const r = state.reviews.find((item) => item.id === id)
    if (!r) return null
    fn(r)
    return r
  }
  const prevOpenPushedProductReview = openPushedProductReview
  openPushedProductReview = async function (id) {
    const r = state.reviews.find((item) => item.id === id)
    // 2026-12-03（用户实测）：**每次打开都重拉详情**。原来只在首次打开时拉，
    // 关掉再打开就复用本地对象；一旦列表轮询把 replies 清空，就会"只看到通知正文、
    // 后续回复全没了"，而且此时发回复也渲染不出来（列表对象已不是详情那份）。
    if (r) {
      const payload = await safe(apiRequest(`/merchant/notifications/${id}`), null)
      if (payload && payload.notification) {
        const detail = payload.notification
        r.images = Array.isArray(detail.images) ? detail.images : r.images
        r.replies = (detail.replies || []).map((x) => ({
          id: x.id,
          role: String(x.role || '').toLowerCase(),
          author: x.author || '',
          content: x.content,
          // S-24：后端回复也会带图片（平台回复 + 商家自己发过的图）。
          images: Array.isArray(x.images) ? x.images : [],
          time: fmtDT(x.created_at),
        }))
        r.merchantRead = true
        state.reviewDetailLoaded[id] = true
      }
    }
    prevOpenPushedProductReview(id)
  }
  replyPushedProductReview = async function (id) {
    const content = document.getElementById('pushedReviewReply').value.trim()
    const errEl = document.getElementById('pushedReviewError')
    // S-24：图片与文字同为回复内容，可只发图；两条都空才拦。
    const images = (reviewImages(`pushed:${id}`) || []).filter(Boolean)
    if (!content && !images.length) { errEl.textContent = '请输入回复内容或添加图片'; return }
    if (content.length > 1000) { errEl.textContent = '请输入1至1000字回复'; return }
    try {
      const payload = await merchantWrite(`/merchant/notifications/${id}/replies`, { content, images })
      const r = state.reviews.find((item) => item.id === id)
      if (r) {
        const saved = (payload && payload.reply) || {}
        r.replies.push({
          id: saved.id,
          role: 'merchant',
          author: saved.author || '',
          content: saved.content || content,
          images: Array.isArray(saved.images) && saved.images.length ? saved.images : images,
          time: fmtDT(saved.created_at),
        })
        r.merchantRead = true
      }
      reviewImages(`pushed:${id}`).length = 0
      // 已发送：清掉输入框，否则弹窗重建时会被「输入草稿回填」原样填回来。
      const replyBox = document.getElementById('pushedReviewReply')
      if (replyBox) replyBox.value = ''
      // 以服务端返回为准重拉一次详情（本地 push 只用于兜底），避免"提示发送成功
      // 但对话记录里看不到新行"。
      openPushedProductReview(id)
      toast('回复已发送')
    } catch (error) {
      errEl.textContent = error.message || '回复失败'
    }
  }

  // 11) 售后：详情懒加载 + 进度/平台介入/完成/凭证 → /merchant/after-sales/*
  // batch4（2026-12-03 用户实测）：关闭商品好评详情即丢弃该条回复草稿——
  // 文字由 base-1 closeModal 清空，这里补清待发图片与上传中计数，重开是干净状态。
  // 不碰「发送成功后清空」的既有逻辑（发送成功不关弹窗，只重建内容），
  // 也不碰消息中心的聊天草稿（chatDrafts 独立维护）。
  if (typeof window.closeModal === 'function' && !window.__JOYBUY_CLOSE_MODAL_PATCHED__) {
    const prevCloseModal = window.closeModal
    window.closeModal = function (...args) {
      const key = state.activeReviewKey
      state.activeReviewKey = ''
      if (key) {
        state.reviewDiscardKey = key
        try {
          const list = typeof reviewImages === 'function' ? reviewImages(key) : null
          if (Array.isArray(list)) list.length = 0
        } catch {
          /* base 脚本未就绪时忽略 */
        }
      }
      return prevCloseModal.apply(this, args)
    }
    window.__JOYBUY_CLOSE_MODAL_PATCHED__ = true
  }

  const prevHandleAfter = handleAfter
  handleAfter = async function (i) {
    const r = afterRows[i]
    if (r && !r.__detailLoaded) {
      const payload = await safe(apiRequest(`/merchant/after-sales/${r.id}`), null)
      if (payload && payload.after_sale) {
        applyAfterDetail(i, payload.after_sale)
        r.__detailLoaded = true
      }
    }
    prevHandleAfter(i)
  }
  updateAfter = async function (i, done) {
    const v = document.getElementById('afterReply').value.trim()
    const errEl = document.getElementById('afterError')
    if (!v) { errEl.textContent = '请填写处理说明'; return }
    const r = afterRows[i]
    try {
      const payload = await merchantWrite(
        `/merchant/after-sales/${r.id}/actions`,
        done ? { action: 'complete', result: v } : { action: 'progress', progress: v },
      )
      applyAfterDetail(i, payload.after_sale)
      r.__detailLoaded = true
      closeModal()
      render()
      toast(done ? '售后已完成' : '售后进度已更新')
      handleAfter(i)
    } catch (error) {
      errEl.textContent = error.message || '更新失败'
    }
  }
  escalateAfter = async function (i) {
    const v = document.getElementById('afterReply').value.trim()
    const errEl = document.getElementById('afterError')
    if (!v) { errEl.textContent = '请填写申请介入的原因'; return }
    const r = afterRows[i]
    try {
      const payload = await merchantWrite(`/merchant/after-sales/${r.id}/actions`, { action: 'escalate', note: v })
      applyAfterDetail(i, payload.after_sale)
      r.__detailLoaded = true
      closeModal()
      render()
      toast('已申请平台介入')
      handleAfter(i)
    } catch (error) {
      errEl.textContent = error.message || '申请失败'
    }
  }
  addAfterProof = function (i, input) {
    const f = input.files && input.files[0]
    if (!f) return
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(f.type) || f.size > 10 * 1024 * 1024) {
      toast('请选择10MB以内的 JPG、PNG 或 WebP 图片'); return
    }
    const r = afterRows[i]
    merchantUpload(f, 'review').then((up) => {
      const url = up.url || (up.media && up.media.url) || ''
      return merchantWrite(`/merchant/after-sales/${r.id}/actions`, { action: 'proof', images: [url] })
    }).then((payload) => {
      applyAfterDetail(i, payload.after_sale)
      r.__detailLoaded = true
      handleAfter(i)
      toast('凭证已上传')
    }).catch((error) => {
      toast(error.message || '凭证上传失败')
    })
  }

  // 12) 活动 → POST /merchant/activities/{id}/join
  // S-28（2026-12-02 用户实测）：平台活动中心的弹窗标题左侧不要那个圆形图标
  // （统一弹窗的色调图标在别处保留，这里只对活动中心的活动详情关掉）。
  const prevActivityDetail = window.activityDetail
  window.activityDetail = function (...args) {
    window.__JOYBUY_MODAL_NO_ICON__ = true
    try {
      const ret = typeof prevActivityDetail === 'function' ? prevActivityDetail(...args) : undefined
      // 2026-12-04 i18n 审计：活动名是后台录入的数据，弹窗标题保持原文。
      const title = document.querySelector('#overlay .modal > h2')
      if (title) title.setAttribute('data-i18n-skip', '')
      return ret
    } finally {
      window.__JOYBUY_MODAL_NO_ICON__ = false
    }
  }
  // 参与成功后的「✓ 已记录参与意向」改为**一次性提示**：只在本次点击后显示 4 秒随即消失，
  // 不写 localStorage / sessionStorage，刷新页面不会再出现（卡片模板里已不再渲染这行）。
  function showActivityJoinedHint(i) {
    const name = String((activityItems[i] || [])[0] || '')
    if (!name) return
    let card = null
    for (const node of document.querySelectorAll('#app article.activity')) {
      const h2 = node.querySelector('.content h2')
      if (h2 && h2.textContent.trim() === name) { card = node; break }
    }
    if (!card) return
    if (card.querySelector('.activity-joined-hint')) return
    const hint = document.createElement('p')
    hint.className = 'green small activity-joined-hint'
    hint.setAttribute('role', 'status')
    hint.textContent = '✓ 已记录参与意向，可在下方记录中查看'
    const anchor = card.querySelector('.content p.small')
    if (anchor) anchor.after(hint)
    else (card.querySelector('.content') || card).appendChild(hint)
    window.setTimeout(() => { hint.remove() }, 4000)
  }

  joinV2 = async function (i) {
    if (joined.includes(i)) return
    const a = activityItems[i]
    if (!a || !a.__id) return
    try {
      await merchantWrite(`/merchant/activities/${a.__id}/join`, {})
      joined.push(i)
      render()
      showActivityJoinedHint(i)
      toast('已记录活动参与意向')
    } catch (error) {
      toast(error.message || '参与失败')
    }
  }

  // 13) 推荐返佣 modal 数据源 → /merchant/referral
  currentMerchantReferralCode = () => (state.referral && state.referral.referral_code) || ''
  merchantReferralRules = () => ({
    tiers: (state.referral && state.referral.tiers) || [],
    months: (state.referral && state.referral.valid_months) || 12,
    day: 1,
  })
  // 推荐返佣弹层沿用静态稿字段名：后端 referrals/commissions 需映射一次，
  // 否则「我推荐的新商家 / 推荐与返佣明细」两张表会渲染成 undefined。
  // 2026-12-04：状态机新增 ACCRUING（累计中），PAID 在返佣页展示为「已发放」；
  // `status` 仍保留旧文案「已到账」，因为钱包流水/详情按它筛选（不能回退）。
  const REF_STATE = {
    ACCRUING: '累计中',
    PENDING_CALC: '待核算',
    CALCULATING: '待核算',
    PENDING_PAY: '待发放',
    PAID: '已到账',
  }
  const REF_STATE_LABEL = { ACCRUING: '累计中', PENDING_PAY: '待发放', PAID: '已发放' }
  const referralRefereeName = (value) =>
    (value && typeof value === 'object' ? value.name || value.display_name || '' : value) || '—'
  const referralRefereeId = (value) =>
    (value && typeof value === 'object' ? value.id || value.merchant_id || '' : '') || ''
  ownReferralRecords = () => ((state.referral && state.referral.commissions) || []).map((c) => ({
    id: c.id,
    month: c.period,
    name: referralRefereeName(c.referee),
    refereeId: c.referee_id || referralRefereeId(c.referee),
    newMerchant: '',
    shipped: num(c.shipped_amount),
    rate: num(c.rate),
    rateText: c.rate == null || c.rate === '' ? '—' : `${c.rate}%`,
    tierLabel: c.tier_label || '',
    orderCount: c.order_count == null ? null : Number(c.order_count),
    amount: num(c.amount),
    rawState: c.state,
    stateLabel: REF_STATE_LABEL[c.state] || REF_STATE[c.state] || c.state || '—',
    status: REF_STATE[c.state] || c.state,
    calculatedAt: fmtDT(c.calculated_at),
    paidAt: c.paid_at ? fmtDT(c.paid_at) : '',
    settledAt: c.paid_at ? fmtDT(c.paid_at) : '—',
  }))
  ownBoundReferralMerchants = () => ((state.referral && state.referral.referrals) || []).map((r) => ({
    newMerchantName: r.name,
    newMerchant: r.merchant_id,
    code: r.code_used,
    approvedAt: fmtDT(r.joined_at),
  }))

  // ---------------------------------------------------------------------
  // 2026-12-04 推荐返佣页改版（M2/M4/M5，用户口径见
  // docs/26-2026-12-04-optimization-batch.md）：
  // ① 本月概览只保留两块——「邀请新商家本月累计发货金额」（文案改，取数仍为
  //    已完成订单 items_total、按 settled_at 归月）与「预估返佣」；
  // ② 概览右侧新增【历史返佣记录】按钮 → 弹窗（M3，只含 PAID，按 period 汇总）；
  // ③ 删除「当前档位」「已完成订单 x 笔」「按当前档位实时预估」；
  // ④ 整块删除「月度返佣记录」与「订单级明细（仅已完成订单）」（后端数据保留）。
  // 渲染仍复用静态稿的 modal 骨架（推荐码复制、返佣规则、推荐关系）。
  // ---------------------------------------------------------------------
  function referralOverviewHtml() {
    const month = (state.referral && state.referral.current_month) || null
    if (!month) return ''
    const amount = month.accrued_total == null ? '—' : money(num(month.accrued_total))
    const estimate = month.estimated_amount == null ? '—' : money(num(month.estimated_amount))
    return '<div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin:18px 0 10px">'
      + '<h3 style="margin:0">本月概览</h3>'
      + '<button type="button" onclick="openReferralHistory()">历史返佣记录</button>'
      + '</div>'
      + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:8px">'
      + `<div class="card stat"><label>邀请新商家本月累计发货金额</label><strong>${amount}</strong></div>`
      + `<div class="card stat"><label>预估返佣</label><strong>${estimate}</strong></div>`
      + '</div>'
  }

  // M3：历史返佣记录弹窗。数据 = GET /merchant/referral 的 history（服务端已把
  // PAID 记录按 period 汇总、月份倒序最多 12 行；ACCRUING/PENDING_PAY 不出现）。
  // 右上角关闭按钮；不翻页。
  window.openReferralHistory = function () {
    const history = (state.referral && Array.isArray(state.referral.history))
      ? state.referral.history
      : []
    const rows = history.map((row) => [
      esc(row.period || '—'),
      money(num(row.amount)),
      money(num(row.commission)),
    ])
    const body = '<button type="button" class="modal-close-x" aria-label="关闭" onclick="closeModal()">×</button>'
      + (rows.length
        ? table(['月份', '邀请新商家本月累计发货金额', '返佣金额'], rows)
        : '<p class="small">暂无历史返佣记录</p>')
    window.__JOYBUY_MODAL_NO_ICON__ = true
    try {
      modal('历史返佣记录', body)
    } finally {
      window.__JOYBUY_MODAL_NO_ICON__ = false
    }
  }


  function enhanceReferralModal() {
    const overlay = document.getElementById('overlay')
    const modal = overlay && overlay.querySelector('.modal')
    if (!modal) return
    // 概览：插在「我的推荐码」区块之后（不动原区块与其复制按钮）。
    if (!modal.querySelector('[data-referral-overview]')) {
      const codeLabel = Array.from(modal.querySelectorAll('label')).find(
        (el) => el.textContent.trim() === '我的推荐码',
      )
      const codeSection = codeLabel && codeLabel.closest('section')
      const overview = referralOverviewHtml()
      if (codeSection && overview) {
        codeSection.insertAdjacentHTML('afterend', `<div data-referral-overview>${overview}</div>`)
      } else if (overview) {
        modal.insertAdjacentHTML('beforeend', `<div data-referral-overview>${overview}</div>`)
      }
    }
    // M5：静态稿里若还残留旧「推荐与返佣明细」标题/表格，一并移除（月度记录与
    // 订单级明细已整块删除，这里只做防御性清理）。
    const heading = Array.from(modal.querySelectorAll('h3')).find(
      (el) => el.textContent.trim() === '推荐与返佣明细',
    )
    if (heading) {
      const next = heading.nextElementSibling
      heading.remove()
      if (next && next.classList && next.classList.contains('tablewrap')) next.remove()
    }
  }

  // S-28（2026-12-02 用户实测：邀请人侧看不到被邀请的商家）：
  // ① `state.referral` 只在首屏 fetchAll 拉一次，新商家审核通过后不刷新就一直是空的；
  // ② 打开弹窗时先按缓存渲染（点击有反馈），再静默重拉 /merchant/referral 并重绘弹窗。
  const prevReferralMerchantActivity = window.referralMerchantActivity
  window.referralMerchantActivity = async function (...args) {
    if (typeof prevReferralMerchantActivity !== 'function') return
    // 平台活动中心的弹窗不带标题图标（同上一条 S-28）。
    window.__JOYBUY_MODAL_NO_ICON__ = true
    try {
      prevReferralMerchantActivity(...args)
    } finally {
      window.__JOYBUY_MODAL_NO_ICON__ = false
    }
    enhanceReferralModal()
    const payload = await safe(apiRequest('/merchant/referral'), null)
    if (!payload) return
    state.referral = payload
    const overlay = document.getElementById('overlay')
    if (overlay && overlay.innerHTML.trim()) {
      window.__JOYBUY_MODAL_NO_ICON__ = true
      try {
        prevReferralMerchantActivity(...args)
      } finally {
        window.__JOYBUY_MODAL_NO_ICON__ = false
      }
      enhanceReferralModal()
    }
  }

  // 14) 店铺资料编辑 → /merchant/media 上传 + PATCH /merchant/profile
  chooseShopAvatar = function (input) {
    const f = input.files && input.files[0]
    if (!f) return
    const error = document.getElementById('shopProfileError')
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(f.type) || f.size > 10 * 1024 * 1024) {
      error.textContent = '请选择10MB以内的 JPG、PNG 或 WebP 图片'
      input.value = ''
      return
    }
    pendingAvatarFile = f
    const reader = new FileReader()
    reader.onload = () => {
      avatarDraft = reader.result
      document.getElementById('avatarPreview').innerHTML = `<span class="shop-avatar"><img src="${esc(avatarDraft)}" alt="新头像预览"></span>`
      error.textContent = ''
    }
    reader.readAsDataURL(f)
  }
  saveShopProfile = async function () {
    const name = document.getElementById('shopName').value.trim()
    const error = document.getElementById('shopProfileError')
    if (!name || name.length > 30) { error.textContent = '请输入1至30字的店铺名称'; return }
    try {
      let avatar
      if (pendingAvatarFile && avatarDraft) {
        const up = await merchantUpload(pendingAvatarFile, 'avatar')
        avatar = up.url || (up.media && up.media.url) || ''
      } else if (!avatarDraft) {
        avatar = ''
      } else {
        avatar = shopProfile.avatar
      }
      const payload = await merchantWrite('/merchant/profile', { name, avatar }, 'PATCH')
      shopProfile = { name: payload.merchant.name, avatar: payload.merchant.avatar || '' }
      pendingAvatarFile = null
      avatarDraft = ''
      closeModal()
      render()
      toast('店铺资料已更新')
    } catch (err) {
      error.textContent = err.message || '保存失败'
    }
  }

  // 15) 逐页服务端拉取：静态稿的分页/筛选按钮只改全局页码与筛选变量，
  //     这里在每次 render 前对比「页面当前数据」和「全局筛选状态」，不一致就
  //     按当前页码/筛选重新请求，请求回来后再渲染。页码窗口 pageWindow 不动。
  function syncRouteData() {
    if (current === 2) {
      const page = state.catalogPage
      if (page.loading) return
      if (page.stale) {
        // 写操作后的补拉必须跟随「当前 UI 筛选/页码」，不能用写操作前的旧筛选。
        loadCatalogPage({ page: listingPage, q: search, category })
        return
      }
      if (
        search !== page.q ||
        category !== page.category ||
        listingPage !== page.page
      ) {
        loadCatalogPage({ page: listingPage, q: search, category })
      }
    } else if (current === 1) {
      const page = state.listingsPage
      if (page.loading) return
      if (page.stale) {
        loadListingsPage({ page: shopProductPage, q: search, category })
        return
      }
      if (
        search !== page.q ||
        category !== page.category ||
        shopProductPage !== page.page
      ) {
        loadListingsPage({ page: shopProductPage, q: search, category })
      }
    } else if (current === 3) {
      const page = state.ordersPage
      if (page.loading) return
      if (page.stale) {
        loadOrdersPage({
          page: window.ordersPageNo,
          q: queryOrder,
          status: orderFilter,
          start: orderFrom,
          end: orderTo,
        })
        return
      }
      if (
        queryOrder !== page.q ||
        orderFilter !== page.status ||
        orderFrom !== page.start ||
        orderTo !== page.end ||
        window.ordersPageNo !== page.page
      ) {
        // 筛选变化必须回第 1 页；只有纯翻页才沿用当前页码。
        const filtersDiffer =
          queryOrder !== page.q ||
          orderFilter !== page.status ||
          orderFrom !== page.start ||
          orderTo !== page.end
        loadOrdersPage({
          page: filtersDiffer ? 1 : window.ordersPageNo,
          q: queryOrder,
          status: orderFilter,
          start: orderFrom,
          end: orderTo,
        })
      }
    } else if (current === 5) {
      const page = state.entriesPage
      if (page.loading) return
      if (page.stale) {
        loadEntriesPage({
          page: merchantWalletPage,
          kindLabel: merchantWalletType,
        })
        return
      }
      if (
        merchantWalletType !== page.kindLabel ||
        merchantWalletPage !== page.page
      ) {
        loadEntriesPage({
          page: merchantWalletPage,
          kindLabel: merchantWalletType,
        })
      }
    }
  }

  // S-02（RK-02 根治，2026-12-02）：免保证金商家的【保证金管理】菜单不再靠「渲染后删 DOM」
  // —— 那会被每页重建导航覆盖（必复发）。真正的过滤在 base-2 的 navEntryVisible()：
  // 导航数据在建 DOM 前就按 enabled / admissionPolicy.depositEnabled 过滤。
  // 这里只保留「直接访问 /deposit」的无权限兜底（不回退成可点菜单，也不删 DOM 项）。
  function hideDepositEntryWhenExempt() {
    const deposit = state.deposit || {}
    if (deposit.enabled) return
    // 纯路由守卫：侧栏项已由 base-2 建导航时过滤（navEntryVisible），这里只拦「直接访问
    // /deposit」——提示后回到经营看板。不改任何 DOM（不删节点、不替换 innerHTML）。
    if (current !== 6) return
    if (window.history && window.history.replaceState) {
      window.history.replaceState(null, '', '/dashboard')
    }
    toast('该店铺无需缴纳保证金，无法访问保证金管理', 'danger')
    go(0)
  }

  const pagingInnerRender = render
  render = function () {
    // 店铺商品/上架中心共用 products 数组：路由切换后按当前页重建一次，
    // 保证商品卡与订单引用的商品下标不错位。
    const mode = current === 1 ? 'shop' : 'catalog'
    if (mode !== state.catalogMode) rebuildProducts()
    syncRouteData()
    pagingInnerRender()
    hideDepositEntryWhenExempt()
  }

  // 16) 文档05：《功能需求迭代文档05》第三章商家端 S2-01 ~ S2-18（含 C2-07 / X2-01）
  installDoc05()
}

// ---------------------------------------------------------------------------
// 文档05：商家端迭代覆盖层（S2-01 ~ S2-18 / C2-07 / X2-01）
//
// 渲染仍是静态稿模板（base-1..3），本段只替换「有冲突」的页面函数与动作：
//   pages[4] 订单详情（S2-03 收货信息 / S2-04 逐行商品 / X2-01 子单号）
//   pages[5] 钱包管理（S2-05 合并行 / S2-06 口径文案 / S2-07 删除两段式说明）
//   pages[9] 消息中心（S2-12 两个会话都能发图 / S2-13 图片查看器）
//   好评详情（S2-10 去掉商品 ID + 图片可放大）
//   店铺资料（S2-18 店铺信息栏 + 10MB 头像 + 三处同步）
//   空态（S2-15）、弹窗（S2-14，见 joybuy-ui.js）
// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// 消息中心：滚动定位 + 聊天草稿保护（2026-12-01 用户实测）
//
// 现象 1：会话内容长的时候，每次点开会话都停在最顶部，看不到最新消息。
//   根因：静态稿每次 render 都整块重写 #app.innerHTML → #chatHistory 是新节点，
//   scrollTop 归零；而详情/消息是异步懒加载后再次 render，所以「看到最新」
//   必须由渲染层自己保证。
// 现象 2：先输入文字再点【发送图片】上传，输入框文字被清空。
//   根因同上：上传过程中任何一次 render（会话正文懒加载完成、角标刷新等）都会
//   重建 textarea，用户输入只存在于旧 DOM 里，于是被清掉。
// 处理：render 前后做一次「聊天区快照」——
//   · 先记下滚动位置/是否贴底 + 输入框内容与光标；
//   · 渲染后按规则恢复：首帧/切换会话/自己发送/原本贴底 → 贴底，否则恢复原位置；
//   · 输入框内容原样写回（只有【发送】成功才显式清空）。
// ---------------------------------------------------------------------------
let chatForceBottom = true
let chatUiMemo = { convKey: null, atBottom: true }
// 聊天草稿的「影子副本」：输入即写（oninput），渲染后据此回填。
// 这是 #7 的兜底 —— 任何一次 re-render（上传完成、会话正文到位、角标刷新）
// 都不会再把用户已经敲进去的文字弄丢；只有【发送】成功才清空。
let chatDraftText = ''

window.jyChatDraftChange = (value) => {
  chatDraftText = String(value == null ? '' : value)
}

// S-10（2026-12-02）：Enter 发送、Shift+Enter 换行；中文输入法组词期间按 Enter
// 只上屏不发送（isComposing / keyCode 229 两个判断都做，兼容 Safari 与旧 Chromium）。
window.jyChatKeydown = function (event) {
  if (!event || event.key !== 'Enter' || event.shiftKey) return
  if (event.isComposing || event.keyCode === 229 || event.which === 229) return
  event.preventDefault()
  sendChat()
}

function clearChatDraft() {
  chatDraftText = ''
  const input = document.getElementById('chatInput')
  if (input) input.value = ''
}

// 选图/上传路径结束后把草稿按回输入框（**绝不反向清空**）。
function pinChatDraft() {
  const input = document.getElementById('chatInput')
  if (!input) return
  if (!input.value && chatDraftText) input.value = chatDraftText
}

function chatActiveKey() {
  try {
    return String(activeConversation)
  } catch {
    return ''
  }
}

function scrollChatToBottomNext() {
  chatForceBottom = true
}

// ---------------------------------------------------------------------------
// S-09（迭代 07）：聊天 WebSocket —— 连接生命周期在 folio/chat-ws.js（经典脚本），
// 本模块只决定「何时连/断」并处理收到的消息数据。
//   · 进入消息中心（current === 9）connect，离开 disconnect，切会话不重建连接；
//   · 45s 未读轮询在 WS 已连接时暂停（chatWsLive，pollNavCounts 读）。
// ---------------------------------------------------------------------------
let chatWsLive = false

function chatWsThread() {
  try {
    return activeConversation === -1 ? 'support' : 'merchant'
  } catch {
    return 'support'
  }
}

function routeIsChat() {
  try {
    return current === 9
  } catch {
    return false
  }
}

function connectChatWs() {
  const socket = window.jyChatSocket
  if (socket && typeof socket.connect === 'function') socket.connect()
}

function disconnectChatWs() {
  const socket = window.jyChatSocket
  if (socket && typeof socket.disconnect === 'function') socket.disconnect()
  chatWsLive = false
  hideChatNewMessagePill()
}

// 降级轮询的启停钩子：定时器与轮询实现都在 installDoc05 作用域内，这里只留一个
// 注入点（installDoc05 末尾赋值），保证模块级路由守卫也能控制它。
let chatFallbackSyncHook = null

// 路由守卫：每条渲染路径都调用一次，幂等。
// S-09（本次修复）：降级轮询的启停跟「路由」绑定，而不是只跟 WS 的 closed 事件绑定。
// 之前只有 status==='degraded' 才启动轮询，而网关挂住 Upgrade 时状态会永远停在
// connecting（既无 open 也无 close）→ 既不实时也不轮询；另外离开再回来时 connect()
// 直接 early-return、不再 report，轮询也起不来。这里改为：在消息中心且 WS 未 open
// 就一定跑 10s 轮询，离开消息中心一定停。
function syncChatSocketRoute() {
  const onChat = routeIsChat()
  if (onChat) connectChatWs()
  else disconnectChatWs()
  if (chatFallbackSyncHook) chatFallbackSyncHook(onChat)
}

function subscribeChatWsThread() {
  const socket = window.jyChatSocket
  if (socket && typeof socket.subscribe === 'function') socket.subscribe(chatWsThread())
}

// 「有新消息」浮标（只在用户上滚、不贴底时出现）。
window.jyDismissChatNewMessage = function () {
  const history = document.getElementById('chatHistory')
  if (history) history.scrollTop = history.scrollHeight
  hideChatNewMessagePill()
}

function showChatNewMessagePill() {
  if (document.getElementById('chatNewMessagePill')) return
  const pill = document.createElement('button')
  pill.type = 'button'
  pill.id = 'chatNewMessagePill'
  pill.textContent = '有新消息'
  pill.setAttribute('aria-label', '有新消息，点击查看最新')
  pill.style.cssText = 'position:fixed;right:32px;bottom:180px;z-index:30;border:0;border-radius:999px;background:#df2636;color:#fff;font-size:13px;padding:9px 18px;box-shadow:0 8px 20px rgba(223,38,54,.28);cursor:pointer'
  pill.onclick = window.jyDismissChatNewMessage
  document.body.appendChild(pill)
}

function hideChatNewMessagePill() {
  const pill = document.getElementById('chatNewMessagePill')
  if (pill) pill.remove()
}

function captureChatUi() {
  try {
    if (current !== 9) return null
  } catch {
    return null
  }
  const history = document.getElementById('chatHistory')
  const input = document.getElementById('chatInput')
  if (!history && !input) return null
  const max = history ? Math.max(0, history.scrollHeight - history.clientHeight) : 0
  const top = history ? history.scrollTop : 0
  return {
    convKey: chatActiveKey(),
    top,
    atBottom: !history || (max - top) <= 24,
    // DOM 值优先；DOM 刚被重建（值为空）时用影子副本，避免中间态丢字。
    value: input ? (input.value || chatDraftText) : chatDraftText,
    start: input ? input.selectionStart : 0,
    end: input ? input.selectionEnd : 0,
    focused: Boolean(input && document.activeElement === input),
    forceBottom: chatForceBottom,
  }
}

function restoreChatUi(snap) {
  if (!snap) return
  const key = chatActiveKey()
  const convChanged = chatUiMemo.convKey != null && key !== chatUiMemo.convKey
  const input = document.getElementById('chatInput')
  const history = document.getElementById('chatHistory')
  // 输入框：内容与光标原样恢复（选图/上传/重渲染都不该动草稿）。
  if (input) {
    if (snap.value && input.value !== snap.value) {
      input.value = snap.value
      try { input.setSelectionRange(snap.start, snap.end) } catch { /* ignore */ }
    }
    if (!input.value && chatDraftText) input.value = chatDraftText
    if (snap.value) chatDraftText = snap.value
    if (snap.focused && document.activeElement !== input) {
      try { input.focus({ preventScroll: true }) } catch { /* ignore */ }
    }
  }
  if (history) {
    const max = Math.max(0, history.scrollHeight - history.clientHeight)
    const toBottom = snap.forceBottom || convChanged || snap.atBottom
    history.scrollTop = toBottom ? max : Math.min(snap.top, max)
    chatUiMemo = { convKey: key, atBottom: toBottom }
  } else {
    chatUiMemo = { convKey: key, atBottom: snap.atBottom }
  }
  chatForceBottom = false
}

// 会话切换（列表点开 / 客服中心置顶会话）与「发送图片」入口都走这里。
window.jyScrollChatBottom = scrollChatToBottomNext

function installDoc05() {
  // 桌面壳与手机壳共用同一套页面覆盖：手机壳（merchant-mobile.js）在 base 渲染后
  // 再做卡片化改造，这里的模板只要保持它依赖的选择器（.chat-shell / #chatInput /
  // sendChat() / #merchantWalletFilter / .tablewrap / .empty-state）即可两端一致。
  const desktop = window.__FOLIO_DESKTOP__ === true
  const money2 = (v) => money(num(v))

  // ---------- 三态判定只信后端 status（2026-12-01 用户实测：发货后仍显示待发货） ----------
  // 根因：静态稿 base-3.js:340 用 progress 推三态（progress>=1 才算已发货），
  // 而后端 ship_merchant_order 发货后是 status=SHIPPED / progress=0（待出库），
  // 于是商家发完货回列表还是【待发货】。这里按后端 status 枚举直接映射：
  //   PENDING → 待发货 / SHIPPED → 已发货 / COMPLETED → 已完成
  // 后端没给 status（老接口）时才回落到原来的 progress 推导。
  const BACKEND_STATUS_LABEL = {
    PENDING: '待发货',
    SHIPPED: '已发货',
    COMPLETED: '已完成',
    CANCELED: '已取消',
    CANCELLED: '已取消',
  }
  const statusBeforeBackend = status
  // 注意：window.status 是历史遗留的可写字符串属性，这里必须显式改全局绑定
  // （function 声明已在 base-1 落地为可写全局函数），加 no-global-assign 豁免。
  status = function (o) { // eslint-disable-line no-global-assign
    const code = String((o && o.orderMeta && o.orderMeta.statusCode) || '').trim().toUpperCase()
    if (code && BACKEND_STATUS_LABEL[code]) return BACKEND_STATUS_LABEL[code]
    return statusBeforeBackend(o)
  }

  // 已完成同样只信后端：status=COMPLETED 即已完成（progress 仅作旧接口兜底）。
  const orderIsConfirmedBeforeBackend = orderIsConfirmed
  orderIsConfirmed = function (o) {
    const code = String((o && o.orderMeta && o.orderMeta.statusCode) || '').trim().toUpperCase()
    if (code) return code === 'COMPLETED'
    return orderIsConfirmedBeforeBackend(o)
  }

  // 能否发货 = 后端还是 PENDING；后端给了 can_ship 时以它为准（封店/can_ship=false
  // 仍保留按钮给文案，所以这里只用来判断「已发货」不再显示发货入口）。
  const unshippedBeforeBackend = unshipped
  unshipped = function (o) {
    const code = String((o && o.orderMeta && o.orderMeta.statusCode) || '').trim().toUpperCase()
    if (code) return code === 'PENDING'
    return unshippedBeforeBackend(o)
  }

  // ---------- S2-03 / S2-04 / X2-01：订单详情 ----------
  function orderStatusLabel(o) {
    // 文案统一走 status()（后端 status 优先，见上方覆盖），不再本地按 progress 推导。
    return status(o)
  }

  function itemThumbHtml(item) {
    if (item && item.image) {
      return `<span class="order-item-thumb"><img src="${esc(item.image)}" alt="${esc(item.title || '商品图片')}" style="width:100%;height:100%;object-fit:cover"></span>`
    }
    // 无图统一占位图（不空着、不破图）。
    return '<span class="order-item-thumb" aria-label="商品暂无图片">▦</span>'
  }

  function itemsSectionHtml(o, items, itemsSum, orderTotal, loading) {
    if (!items.length) {
      // 加载中不显示空态；已加载但确实没有明细才显示统一空态（S2-15 三态分明）。
      if (loading) {
        return '<div class="card" style="border:0;box-shadow:none"><p class="small">订单商品明细加载中…</p></div>'
      }
      return window.emptyState({ kind: 'empty', text: '暂无商品明细' })
    }
    const mismatch = Math.abs(itemsSum - orderTotal) > 0.01
    const rows = items.map((item) => `<tr>
      <td>${itemThumbHtml(item)}</td>
      <td><div class="order-item-title"><div><h4>${esc(item.title || '商品')}</h4><p class="small">${esc(item.spec || '标准款')}</p></div></div></td>
      <td class="num">× ${num(item.quantity)}</td>
      <td class="num">${money2(item.unitPrice)}</td>
      <td class="num">${money2(item.amount)}</td>
    </tr>`).join('')
    const warn = mismatch
      ? `<p class="order-amount-warn-note">明细小计合计 ${money2(itemsSum)} 与订单商品金额 ${money2(orderTotal)} 不一致，金额以服务端订单金额为准。</p>`
      : ''
    return `<div class="tablewrap" style="margin-top:14px"><table class="order-items"><thead><tr><th style="width:70px">图片</th><th>商品</th><th class="num">数量</th><th class="num">单价</th><th class="num">小计</th></tr></thead><tbody>${rows}</tbody></table></div>${warn}`
  }

  function orderDetailHtml() {
    const o = orders[selected]
    if (!o) {
      return `<section class="card">${window.emptyState({ kind: 'empty', text: '订单不存在或已取消', hint: '请返回订单列表刷新后再试。', action: { label: '返回订单列表', onclick: 'go(3)' } })}</section>`
    }
    const meta = o.orderMeta || {}
    const orderId = o[0]
    const detail = state.orderDetails[orderId] || meta.detail || null
    // 商品明细优先取详情接口（state.orderDetails 缓存），列表行 meta.items 只作兜底：
    // 切换筛选会重建 orders 行，orderMeta 变成空对象，此时只有详情缓存里还有 items。
    const detailItems = detail ? orderItemsOf(detail) : []
    const items = detailItems.length ? detailItems : (Array.isArray(meta.items) ? meta.items : [])
    const itemsSum = items.reduce((sum, item) => sum + num(item.amount), 0)
    // 金额以服务端为准：优先详情 items_total，退回列表 items_total，最后才用列表单价×数量。
    const orderTotal = num(
      (detail && detail.items_total != null && detail.items_total !== '')
        ? detail.items_total
        : (meta.itemsTotal != null ? meta.itemsTotal : totalPrice(o)),
    )
    const costTotal = num(
      (detail && detail.cost_total != null && detail.cost_total !== '')
        ? detail.cost_total
        : (meta.costTotal != null ? meta.costTotal : totalCost(o)),
    )
    const profit = orderTotal - costTotal
    const confirmed = orderIsConfirmed(o)
    // 封店也保留【发货】按钮：点击后按 S2-02 给出封店文案（而不是把按钮藏起来）。
    const canShip = unshipped(o)
    const loading = Boolean(state.orderDetailLoading[orderId])
    const failed = state.orderDetailError[orderId] || ''

    if (!detail && (loading || failed)) {
      const block = loading
        ? '<div class="card"><p class="small">订单详情加载中…</p></div>'
        : `<section class="card">${window.emptyState({ kind: 'error', text: failed, action: { label: '重新加载', onclick: `loadOrderDetailForce('${esc(orderId)}')` } })}</section>`
      return head('订单详情', '', action('返回订单列表', 'go(3)')) + block
    }

    const addressText = detail ? addressOf(detail) : (meta.address || '')
    const recipientText = detail ? recipientNameOf(detail) : (meta.recipient || '')
    const identity = `<section class="card web-order-item"><h2>订单与商品信息</h2><dl class="od-fields">
      <div><dt>订单编号</dt><dd>${esc(orderId)}</dd></div>
      <div><dt>下单时间</dt><dd>${esc(meta.date || '—')}</dd></div>
      <div><dt>支付方式</dt><dd>${esc(paymentLabelOf(meta.paymentMethod))}</dd></div>
      <div><dt>收货人</dt><dd>${recipientText ? esc(recipientText) : '<span class="od-muted">未填写</span>'}</dd></div>
      <div><dt>收货地址</dt><dd class="od-address">${addressText ? esc(addressText) : '<span class="od-muted">未填写</span>'}</dd></div>
    </dl>${itemsSectionHtml(o, items, itemsSum, orderTotal, loading)}</section>`

    const amounts = `<section class="card web-order-amounts"><h2>订单金额</h2><dl>
      <div><dt>订单金额</dt><dd>${money2(orderTotal)}</dd></div>
      <div><dt>发货成本（合计）</dt><dd>${money2(costTotal)}</dd></div>
      <div class="net"><dt>${confirmed ? '订单收益' : '预计订单收益'}</dt><dd>${money2(profit)}</dd></div>
    </dl></section>`

    const summary = `<section class="card web-order-summary">
      <div><span class="small">订单状态</span><p>${tag(orderStatusLabel(o))}</p></div>
      <div><span class="small">订单金额</span><strong>${money2(orderTotal)}</strong></div>
      ${canShip ? action('发货', 'confirmShip()', true) : ''}</section>
      <p id="shipError" class="order-amount-warn-note" role="alert">${esc(state.shipErrors[orderId] || '')}</p>`

    return head('订单详情', '', action('返回订单列表', 'go(3)'))
      + summary
      + `<div class="web-order-layout"><div class="web-order-main">${identity}${merchantProgressCard(o)}</div>${amounts}</div>`
  }

  function paymentLabelOf(code) {
    const value = String(code || '').trim()
    if (!value) return '未提供'
    return (window.FolioData && typeof window.FolioData.paymentLabel === 'function')
      ? window.FolioData.paymentLabel(value)
      : value
  }

  window.loadOrderDetailForce = function (orderId) {
    delete state.orderDetailError[orderId]
    delete state.orderDetails[orderId]
    loadOrderDetail(orderId, { force: true })
  }

  pages[4] = orderDetailHtml

  // ---------- 订单管理列表（2026-12-01 用户实测修复） ----------
  // 1)「数量」列 = 该订单所有商品数量之和（见 orderTotalQuantityOf）；
  // 2)「商品」列 = 首商品名 + 「等 N 件」摘要 + 【展开明细 ▼】，展开行在同一 table 内，
  //    交互/样式复用钱包管理-资金明细的合并行（.wallet-entry-toggle / .wallet-detail-*）；
  // 3) 明细数据优先用列表行自带 items（契约：轻量版 {title, quantity, spu_public_id}，
  //    无图片/无单价/无小计），列表没给时才点一次按需拉该单详情（不逐单预取）。
  function orderItemsFor(o) {
    const meta = o.orderMeta || {}
    if (Array.isArray(meta.items) && meta.items.length) return meta.items
    const cached = state.orderDetails[o[0]]
    if (cached) {
      const rows = orderItemsOf(cached)
      if (rows.length) return rows
    }
    return []
  }

  // 商品行数：契约 items_count 优先（列表没带 items 时也能显示「等 N 件」）。
  function orderItemCount(o) {
    const items = orderItemsFor(o)
    const declared = num((o.orderMeta || {}).itemCount)
    if (declared > 0) return declared
    return items.length || 1
  }

  window.toggleOrderItems = async function (orderId) {
    if (!orderId) return
    if (state.openOrderItems.has(orderId)) {
      state.openOrderItems.delete(orderId)
      render()
      return
    }
    state.openOrderItems.add(orderId)
    render()
    // 列表没给明细就按需拉一次详情（只针对被点开的这一单，绝不批量预取）。
    const o = orders.find((x) => x[0] === orderId)
    if (o && !orderItemsFor(o).length) {
      await loadOrderDetail(orderId)
      render()
    }
  }

  function orderItemsDetailRow(o, colspan) {
    const items = orderItemsFor(o)
    if (!items.length) {
      return `<tr class="wallet-detail-row order-list-detail"><td colspan="${colspan}"><span class="small">商品明细加载中…</span></td></tr>`
    }
    const rows = items.map((item) => {
      const qtyN = num(item.quantity) || 1
      const spec = String(item.spec || '').trim()
      const amount = num(item.amount)
      const name = String(item.title || '商品')
      // 2026-12-01 用户实测：长商品名会把展开行撑成两行、行高跳动。
      // 用户口径（fix6）：商品名最多显示 35 个字符，其余省略号（按字符数截断，
      // 而不是按容器宽度截断）；CSS 单行 ellipsis 保留作兜底，title 给全名。
      const nameHtml = `<b class="order-detail-title" title="${esc(name)}">${esc(productNameClip(name))}</b>`
      // 契约里的列表 items 是轻量版（只有 title/quantity），没有单价与小计 —— 有才渲染。
      if (!amount) return `<li class="is-lite">${nameHtml}<span>× ${qtyN}</span></li>`
      return `<li>${nameHtml}<span class="small">${esc(spec || '标准款')}</span><span>× ${qtyN}</span><span class="num">${money2(amount)}</span></li>`
    }).join('')
    return `<tr class="wallet-detail-row order-list-detail"><td colspan="${colspan}"><ul class="wallet-detail-list">${rows}</ul></td></tr>`
  }

  function orderListHtml() {
    const rows = orders.slice()
    const headers = ['订单号', '商品名称', '数量', '下单时间', '订单金额', '成本价', '订单状态', '操作']
    const body = rows.map((o) => {
      const dt = o.orderMeta ? String(o.orderMeta.date) : ''
      const listItems = orderItemsFor(o)
      // 摘要商品名：契约 items[0].title 优先，其次列表行的首商品名。
      const title = (listItems[0] && listItems[0].title) || (products[o[1]] && products[o[1]][0]) || '平台商品'
      const count = orderItemCount(o)
      const open = state.openOrderItems.has(o[0])
      // 展开入口常驻：列表行没带明细时点一下按需拉该单详情（用户主动触发，不是预取）；
      // 单商品订单展开也只有一行，信息与摘要一致，不会误导。
      const moreLabel = count > 1 ? `<span class="order-goods-more">等 ${count} 件</span>` : ''
      const summary = `<span class="cell-ellipsis" title="${esc(title)}">${esc(title)}</span>${moreLabel}` +
        `<button type="button" class="wallet-entry-toggle" aria-expanded="${open ? 'true' : 'false'}" onclick="event.stopPropagation();toggleOrderItems('${esc(o[0])}')">${open ? '收起明细 ▲' : '展开明细 ▼'}</button>`
      const main = `<tr class="order-list-row${open ? ' is-open' : ''}">
        <td><span class="mono">${esc(o[0])}</span></td>
        <td>${summary}</td>
        <td>${qty(o)}</td>
        <td>${esc(dt).replace(' ', '<br>')}</td>
        <td>${money(totalPrice(o))}</td>
        <td>${money(totalCost(o))}</td>
        <td>${opsTag(orderGroup(o))}</td>
        <td><div class="table-actions">${action('查看详情', `selected=${orders.indexOf(o)};go(4)`)}${unshipped(o) ? action('发货', `selected=${orders.indexOf(o)};confirmShip()`, true) : ''}</div></td>
      </tr>`
      if (!open) return main
      return main + orderItemsDetailRow(o, headers.length)
    }).join('')
    const tableHtml = `<div class="tablewrap"><table class="orders-table"><thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead><tbody>${body}</tbody></table></div>`
    return head('订单管理', '')
      + `<section class="card">${chips(['全部订单', '待发货', '已发货', '已完成'], orderFilter, (i) => `orderFilter=['全部订单','待发货','已发货','已完成'][${i}];ordersPageNo=1;render()`)}`
      + `<div class="toolbar"><input id="opsOrderSearch" placeholder="搜索订单号 / 商品名称" value="${esc(queryOrder)}"${inputGuard()}>${action('查询', "queryOrder=document.getElementById('opsOrderSearch').value.trim();ordersPageNo=1;render()", true)}${action('重置', "queryOrder='';orderFilter='全部订单';ordersPageNo=1;render()")}</div>`
      + tableHtml
      + (rows.length ? '' : '<p class="empty-state">暂无匹配订单</p>')
      + pagerFoot(window.ordersTotal, window.ordersPageSize, window.ordersPageNo, window.ordersPages, window.ordersLoading, 'ordersPageNo--;render()', 'ordersPageNo++;render()')
      + '</section>'
  }

  orderPage = orderListHtml
  pages[3] = orderListHtml

  // 发货确认：封店优先（S2-02 文案原文），其余交给真实发货动作。
  const prevConfirmShip = confirmShip
  confirmShip = function (retry) {
    if (merchantSuspended()) {
      modal('无法发货', '<p>您当前店铺状态是已封店，无法发货，如需发货请联系客服。</p>', action('联系客服', 'support()', true))
      return
    }
    const o = orders[selected]
    if (!o || !o.orderMeta) {
      prevConfirmShip()
      return
    }
    if (!unshipped(o)) { toast('该订单已发货'); return }
    // 2026-12-01：弹窗里的商品数量也必须是商品总件数（原来是首行数量）。
    // 注意：base-3 的 compactCopy() 用非贪婪正则 `<div class="rule">[\s\S]*?</div>` 过滤
    // 弹窗正文，.rule 里**不能嵌 <div>**（会在第一个 </div> 处截断、整块被丢）。
    // 所以多商品明细放在 .rule 之外。
    const cost = totalCost(o)
    const items = orderItemsFor(o)
    // S-03（2026-12-02）：弹窗不再列商品行（名称/图/规格/单价），只保留一行
    // 「本单共 N 件商品」——件数 = 多 SKU 合计（后端 items_quantity_total /
    // total_quantity 优先，缺失时前端按明细累加）。
    // batch4（2026-12-03）：件数不能放在 <b> 里——文本被拆成「本单共 」「N」「 件商品」
    // 三个节点，i18n 精确词条/正则都匹配不到（用户实测英文态漏译）。整句放进同一个
    // 文本节点，交给 PATTERNS::/^本单共 (\d+) 件商品$/ 翻译。
    const totalQty = orderTotalQuantityOf(o)
    const rule = `<div class="rule"><b>本单共 ${totalQty} 件商品</b><br>本次发货扣款：<b class="red">${money(cost)}</b><br>扣款后钱包余额：${money(balance - cost)}</div>`
    const body = `<p>订单 ${esc(o[0])}</p>${rule}`
    // 列表行拿不到明细时按需拉一次详情再开弹窗（只这一单，且只重试一次，避免死循环）。
    if (!items.length && !retry) {
      loadOrderDetail(o[0]).then(() => confirmShip(true)).catch(() => {})
      return
    }
    modal('确认发货', body, action('确认发货', `ship(${selected})`, true))
  }

  // ---------- S2-05 / S2-06 / S2-07：钱包管理 ----------
  function entryStateLabel(entry) {
    const raw = entry.status || entry.state || ''
    // 后端定稿：status 为原始枚举，state_label 为中文兜底；枚举映射优先，
    // 保证 PAID 仍显示【转账成功】（而不是「已到账」）。
    return WD_STATE[raw] || String(entry.state_label || '').trim() || raw || '—'
  }

  // 打回/转账失败才需要向商家解释原因；其它状态只显示状态本身。
  // 注意：后端流水的 note 是内部备注（「提现申请 8D772880 占用余额」），
  // 里面带提现单 UUID 前 8 位，对商家没有意义，绝不能回落到状态列展示。
  const WALLET_FAILED_RE = /打回|拒绝|失败|REJECT|FAIL|DENIED/i

  function walletFailureReason(entry, stateLabel) {
    const rawStatus = String(entry.status || entry.state || '')
    if (!WALLET_FAILED_RE.test(`${rawStatus} ${stateLabel}`)) return ''
    const direct = String(entry.reason || entry.review_reason || '').trim()
    if (direct) return direct
    // 合并行的 reason 由提现单维护，按提现单号回查（不读 note）。
    const serial = entry.withdrawal_no || entry.serial || ''
    const hit = (state.withdrawalsDraft || []).find((w) => w.id === entry.withdrawal_id || (serial && w.serial === serial))
    return hit ? String(hit.reason || '').trim() : ''
  }

  function withdrawalReasonOf(entry) {
    const serial = entry.withdrawal_no || entry.serial || ''
    const hit = (state.withdrawalsDraft || []).find((w) => w.id === entry.withdrawal_id || (serial && w.serial === serial))
    return hit ? String(hit.reason || '').trim() : ''
  }

  function entryRowsOf() {
    return (state.entries || []).map((e) => {
      const details = Array.isArray(e.details) ? e.details : []
      const withdrawalNo = e.withdrawal_no || e.serial || ''
      const kind = e.kind || e.type || ''
      // 后端定稿：合并行显式给 merged:true + amount_note（如「原 −100.00 已退回」）。
      const merged = e.merged === true
        || details.length > 1
        || (kind === 'WITHDRAWAL' && details.length > 0 && Math.abs(num(e.amount)) < 0.005)
      const original = details.length ? num(details[0].amount) : num(e.amount)
      const amountNote = String(e.amount_note || '').trim()
      const stateLabel = entryStateLabel(e)
      return {
        id: e.id || `${e.occurred_at}-${withdrawalNo}`,
        time: fmtDT(e.occurred_at),
        // kind_label 优先后端文案（提现申请 / 订单发货 / 订单回款 …）。
        type: String(e.kind_label || '').trim() || (merged ? '提现申请' : (WALLET_TYPE[kind] || kind || '—')),
        serial: withdrawalNo || e.merchant_order_no || e.merchant_order_id || e.sub_order_id || e.order_id || '—',
        amount: num(e.amount),
        original,
        amountNote,
        merged,
        details,
        stateLabel,
        reason: walletFailureReason(e, stateLabel),
        // 退回行的原因：优先流水行自带 reason（后端 2026-12-01 补充，提现行才有值），
        // 缺失才按提现单回查；两者都没有就显示「—」。
        refundReason: String(e.reason || e.review_reason || '').trim() || withdrawalReasonOf(e),
      }
    })
  }

  window.toggleWalletEntry = function (rowId) {
    if (state.openEntries.has(rowId)) state.openEntries.delete(rowId)
    else state.openEntries.add(rowId)
    render()
  }

  function walletEntryTable(rows) {
    if (!rows.length) {
      return window.emptyState({
        kind: hasActiveWalletFilter() ? 'filtered' : 'empty',
        text: hasActiveWalletFilter() ? '没有符合条件的数据' : '暂无资金明细',
        action: hasActiveWalletFilter() ? { label: '清除筛选', onclick: 'clearFilters()' } : null,
      })
    }
    const body = rows.map((row) => {
      const open = state.openEntries.has(row.id)
      // 合并行：金额变动 0.00（原 −100 已退回），状态「已打回/转账失败」。
      const refundNote = row.amountNote || `原 ${row.original < 0 ? '−' : '+'}${money2(Math.abs(row.original))} 已退回`
      const amountHtml = row.merged
        ? `<span class="wallet-amount-zero">${money2(0)}<em>（${esc(refundNote)}）</em></span>`
        : `<span class="${row.amount > 0 ? 'green' : row.amount < 0 ? 'red' : ''}">${row.amount > 0 ? '+' : row.amount < 0 ? '−' : ''}${money2(Math.abs(row.amount))}</span>`
      const toggle = row.merged
        ? `<button type="button" class="wallet-entry-toggle" aria-expanded="${open ? 'true' : 'false'}" onclick="event.stopPropagation();toggleWalletEntry('${esc(row.id)}')">${open ? '收起明细 ▲' : '展开明细 ▼'}</button>`
        : ''
      const reason = row.reason
        ? `<div class="small red" data-i18n-skip style="margin-top:6px;white-space:normal;overflow-wrap:anywhere">${esc(row.reason)}</div>`
        : ''
      const main = `<tr class="wallet-entry-row${open ? ' is-open' : ''}"${row.merged ? ` onclick="toggleWalletEntry('${esc(row.id)}')"` : ''}>
        <td>${esc(row.time)}</td>
        <td>${esc(row.type)}${toggle}</td>
        <td><b class="mono">${esc(row.serial)}</b></td>
        <td>${amountHtml}</td>
        <td>${opsTag(row.stateLabel)}${reason}</td>
      </tr>`
      if (!row.merged || !open) return main
      const detailRows = row.details.map((d) => {
        const amount = num(d.amount)
        const label = d.type === 'WITHDRAWAL' || /WITHDRAW/i.test(String(d.type || ''))
          ? '提现申请'
          : (d.type === 'ADJUSTMENT' ? '提现退回' : (WALLET_TYPE[d.type] || d.type || '—'))
        const refund = label === '提现退回'
        const tone = amount > 0 ? 'green' : amount < 0 ? 'red' : ''
        // 退回行在时间右侧显示打回原因；申请行不需要原因。
        const reasonText = refund
          ? (String(d.reason || d.review_reason || '').trim() || row.refundReason || '—')
          : ''
        const reasonHtml = refund
          ? `<span class="wallet-detail-reason" style="white-space:normal;overflow-wrap:anywhere">原因：<span data-i18n-skip>${esc(reasonText)}</span></span>`
          : ''
        return `<li><b>${label}</b><span class="${tone}">${amount > 0 ? '+' : amount < 0 ? '−' : ''}${money2(Math.abs(amount))}</span><span class="wallet-detail-time">${esc(fmtDT(d.occurred_at || d.time))}</span>${reasonHtml}</li>`
      }).join('')
      return main + `<tr class="wallet-detail-row"><td colspan="5"><ul class="wallet-detail-list">${detailRows}</ul></td></tr>`
    }).join('')
    return `<div class="tablewrap"><table><thead><tr><th>时间</th><th>交易类型</th><th>单号</th><th>金额变动</th><th>状态</th></tr></thead><tbody>${body}</tbody></table></div>`
  }

  function hasActiveWalletFilter() {
    return merchantWalletType !== '全部类型'
  }

  function merchantWalletPageDoc05() {
    const rows = entryRowsOf()
    const payouts = state.withdrawalsDraft || []
    const securityCard = `<section class="card wallet-security"><span class="security-icon">♧</span><div><h3>钱包密码 <span class="tag ${walletSecurity ? '' : 'orange'}">${walletSecurity ? '已设置' : '未设置'}</span></h3><p class="small">${walletSecurity ? '提现前需验证钱包密码，保护资金操作。' : '您尚未设置钱包密码，请先设置后再申请提现。'}</p></div>${action(walletSecurity ? '修改钱包密码' : '设置钱包密码', 'setWalletPassword()', !walletSecurity)}</section>`
    // S2-06：只展示口径，不做「余额 = 累计收益」的暗示（总收益只算已完成订单）。
    const stats = `<div class="stats web-wallet-stats">${stat('当前钱包余额', money(balance))}${stat('今日回款', money(window.FolioData.settlementToday()))}${stat('今日新增收益', money(todayProfit()))}${stat('店铺总收益', money(window.FolioData.storeProfitTotal()))}</div>`
    const withdrawTable = payouts.length
      ? table(
        ['申请单号 / 时间', '提现方式', '收款信息', '提现金额', '状态', '操作'],
        payouts.map((w) => [
          `${esc(w.serial || w.id)}<br><span class="small">${esc(w.date)}</span>`,
          esc(w.method),
          `<span data-i18n-skip>${esc(maskAccount(w))}</span>`,
          money(w.amount),
          opsTag(w.state) + (w.reason ? `<div class="small red" data-i18n-skip style="margin-top:6px;white-space:normal;overflow-wrap:anywhere">${esc(w.reason)}</div>` : ''),
          action('处理明细', `payoutDetail('${esc(w.id)}')`),
        ]),
      )
      : window.emptyState({ kind: 'empty', text: '暂无提现申请记录' })

    // S2-07：两段式记账说明整句删除（只删文案，记账口径不变）。
    // S-17：去掉「您当前店铺状态是已封店，无法提现！」常驻提示（页面不留空白）；
    // S-18：【申请提现】封店时仍可点击（不 disabled、不置灰），点击才弹提示（见 withdrawModal）。
    return head('钱包管理', '', `<div class="table-actions">${action('联系客服充值', 'support()')}${action('申请提现', 'withdrawModal()', true)}</div>`)
      + securityCard
      + stats
      + `<section class="card" style="margin-bottom:22px"><div class="cardhead"><h2>提现申请记录</h2></div>${withdrawTable}</section>`
      + `<section class="card"><div class="cardhead"><h2>资金明细</h2><select id="merchantWalletFilter" aria-label="资金类型" onchange="merchantWalletType=this.value;merchantWalletPage=1;render()">${['全部类型', '提现申请', '充值入账', '推荐返佣'].map((t) => `<option${merchantWalletType === t ? ' selected' : ''}>${t}</option>`).join('')}</select></div>${walletEntryTable(rows)}${pagerFoot(window.walletTotal, window.walletPageSize, merchantWalletPage, window.walletPages, window.walletLoading, 'merchantWalletPage--;render()', 'merchantWalletPage++;render()')}</section>`
  }

  pages[5] = merchantWalletPageDoc05

  // ---------- S2-15 / X2-03：售后中心（全部售后 / 用户投诉 / 退货订单）三态 ----------
  // 原设计稿在列表为空时整块白板；这里统一：无数据 → 按 tab 区分的空态；
  // 筛选后为空 → 「没有符合条件的数据」+【清除筛选】；加载失败 → error 态 +【重新加载】。
  const AFTER_TABS = ['全部售后', '用户投诉', '退货订单']
  const AFTER_EMPTY_TEXT = {
    全部售后: '暂无售后记录',
    用户投诉: '暂无用户投诉',
    退货订单: '暂无退货订单',
  }

  function afterSalesPageDoc05() {
    const all = Array.isArray(afterRows) ? afterRows : []
    const tab = afterFilter
    const rows = all
      .map((r, i) => [r, i])
      .filter(([r]) => tab === '全部售后' || r.type === tab)
    const chipsHtml = chips(AFTER_TABS, tab, (i) => `afterFilter=${JSON.stringify(AFTER_TABS).replace(/"/g, "'")}[${i}];render()`)
    let body
    if (state.afterSalesLoading) {
      body = '<p class="small" role="status">售后记录加载中…</p>'
    } else if (state.afterSalesError) {
      body = window.emptyState({
        kind: 'error',
        text: state.afterSalesError,
        hint: '售后记录暂时无法读取，请稍后重试。',
        action: { label: '重新加载', onclick: 'reloadAfterSales()' },
      })
    } else if (!rows.length) {
      const filtered = all.length > 0
      body = window.emptyState({
        kind: filtered ? 'filtered' : 'empty',
        text: filtered ? '没有符合条件的数据' : (AFTER_EMPTY_TEXT[tab] || '暂无售后记录'),
        hint: filtered ? '' : '用户投诉与退货订单会显示在这里。',
        action: filtered ? { label: '清除筛选', onclick: 'clearFilters()' } : null,
      })
    } else {
      body = table(
        ['售后单号', '关联订单', '类型 / 问题', '售后状态', '当前处理进度', '操作'],
        rows.map(([r, i]) => [
          esc(r.id),
          esc(r.order || '—'),
          `${esc(r.type)}<br><span class="small">${esc(r.issue)}</span>`,
          tag(r.state),
          esc(r.progress || '—'),
          action(r.state === '已完成' ? '查看详情' : '处理售后', `handleAfter(${i})`, r.state !== '已完成'),
        ]),
      )
    }
    return head('售后中心', '集中处理用户投诉与退货订单，持续跟进处理进度。')
      + '<div class="banner">ⓘ　收货成功后不可发起退货类售后，商家可继续跟进投诉和咨询。</div>'
      + `<section class="card">${chipsHtml}${body}</section>`
  }

  window.reloadAfterSales = async function () {
    state.afterSalesLoading = true
    state.afterSalesError = ''
    render()
    try {
      await loadAfterSalesData()
      syncAfterRows()
    } catch {
      // loadAfterSalesData 已写入错误文案，交给 error 空态渲染。
    } finally {
      state.afterSalesLoading = false
      render()
    }
  }

  pages[7] = afterSalesPageDoc05

  // S-18：封店时【申请提现】仍可点击，点击后弹提示（原文），关闭弹窗留在原页，不发起提现请求。
  const prevWithdrawModal = withdrawModal
  withdrawModal = async function (...args) {
    // 2026-12-05（手机实测「店铺解封后点【提现】仍提示封店」）：封店判定可能是进模块时
    // 的旧快照。手里的状态 15s 内刷新过就直接拦；否则先重拉一次店铺状态再定，解封了就
    // 正常弹申请框。重拉失败同样按现有状态给提示（不卡住、不循环重试）。
    if (merchantSuspended() && merchantStateAge() >= 15000) await refreshMerchantState()
    if (merchantSuspended()) {
      modal('无法提现', '<p>您当前店铺状态是已封店，无法提现！</p>', action('我知道了', 'closeModal()', true))
      return
    }
    prevWithdrawModal(...args)
  }

  // ---------- S2-10：好评通知详情（不含商品 ID，图可放大） ----------
  // S-23（2026-12-02 用户实测）：平台通知中心的好评卡片只显示「标题 + 数量」，
  // 缺商品图 / 金额 / 规格。整页改由这里渲染（普通通知保持原样），好评卡片给出
  // 缩略图（可点开大图）+ 规格 + 数量 + 金额；规格为空时整行不渲染。
  function noticeReviewMetaHtml(p) {
    // 2026-12-04 i18n 审计：前缀（规格/数量/金额）是界面文案，值才是数据。
    // 每个部分单独成 span，本地化层才能逐条按 PATTERN 翻前缀（整段一个文本
    // 节点时「规格：…　·　数量：× 1」会被正则整段当成值，前缀漏中文）。
    const parts = [
      p.spec ? `<span>规格：${esc(p.spec)}</span>` : '',
      p.quantity ? `<span>数量：× ${num(p.quantity)}</span>` : '',
      p.price ? `<span>金额：${money2(p.price)}</span>` : '',
    ].filter(Boolean)
    return parts.length ? `<p class="small notice-review-meta">${parts.join('　·　')}</p>` : ''
  }

  function noticeReviewThumbHtml(p) {
    if (p.image) {
      return `<button type="button" class="notice-review-thumb" onclick="openImageViewer(['${esc(p.image)}'],0)" aria-label="查看商品图" style="flex:0 0 auto;padding:0;border:0;background:none;cursor:zoom-in"><img src="${esc(p.image)}" alt="${esc(p.name || '商品图')}" style="width:56px;height:56px;object-fit:cover;border-radius:6px;display:block"></button>`
    }
    return '<span class="order-item-thumb" aria-label="商品暂无图片" style="flex:0 0 auto">▦</span>'
  }

  function noticeReviewCardHtml(r) {
    const p = r.product || {}
    // 2026-12-03（第二轮需求 C）：通知中心一律不展示时间（排序仍按 created_at，见 noticePageDoc05）。
    return `<div class="system-notice ${r.merchantRead ? 'isread' : ''}"><div style="display:flex;gap:12px;align-items:flex-start;min-width:0">${noticeReviewThumbHtml(p)}<div style="min-width:0"><div class="notification-title">${r.merchantRead ? '' : '<i class="dot" style="background:#df2636"></i>'}<b>${esc(r.title)}</b></div><p>${esc(p.name || '商品')}</p>${noticeReviewMetaHtml(p)}<p class="small" style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(r.content)}</p></div></div>${action('查看详情', `openPushedProductReview('${r.id}')`)}</div>`
  }

  // ---------- M10 通知中心（2026-12-02 补派）：tab 数量红标 + 切 tab 重新请求 ----------
  // 用户实测：管理端推一条好评通知到商家端后，通知中心各 tab 右侧没有数量，点别的 tab
  // 再回来也不请求（`state.notifications` 只在首屏 fetchAll 拉过一次），只有硬刷新才看到。
  // 这里每个 tab 都带数量（与后端 `counts: {ALL, UNREAD, READ}` 同源），点击即按
  // `state=ALL|READ|UNREAD` 重新拉一页，并把 header 的平台通知角标一起更新。
  const NOTICE_TABS = ['全部通知', '已读', '未读']
  const NOTICE_STATE_OF_TAB = { 全部通知: 'ALL', 已读: 'READ', 未读: 'UNREAD' }
  let noticeLoading = false

  function noticeTabCount(tab) {
    const counts = state.noticeCounts || null
    if (!counts) return null
    const value = tab === '未读' ? counts.UNREAD : tab === '已读' ? counts.READ : counts.ALL
    return value == null ? null : num(value)
  }

  function noticeTabBadgeHtml(tab) {
    const count = noticeTabCount(tab)
    if (count == null) return ''
    const hot = tab === '未读' && count > 0
    const style = hot
      ? 'background:#df2636;color:#fff'
      : 'background:#eef0f3;color:#5b6472'
    return `<span class="notice-tab-count" data-count="${count}" style="margin-left:6px;min-width:18px;height:18px;line-height:18px;padding:0 5px;border-radius:9px;display:inline-block;font-size:11px;font-weight:600;text-align:center;${style}">${count}</span>`
  }

  // M1（2026-12-04 用户实测）：切 tab 时右侧不再出现「加载中…」。旧列表继续挂在
  // 页面上（state.notifications 只在拿回 payload 后才替换），所以这里不渲染任何
  // 加载文本；noticeLoading 仍保留用于防重入与「首次无数据」判定。
  function noticeTabsHtml() {
    return `<div class="tabs">${NOTICE_TABS.map((tab) => `<button class="${noticeType === tab ? 'selected' : ''}" onclick="setNoticeTab('${tab}')">${tab}${noticeTabBadgeHtml(tab)}</button>`).join('')}</div>`
  }

  // 把接口返回写成通知相关的全局（只重建通知，不动其它模块数据）。
  function applyNotifications(payload) {
    state.notifications = (payload && payload.items) || []
    const built = buildNotices()
    systemNotices.splice(0, systemNotices.length, ...built.notices)
    readNotices = built.readIdx
    // 2026-12-03（用户实测）：列表轮询会重建 state.reviews，而 reviewFromNotification
    // 固定给 replies: []，于是「关闭详情 → 轮询一次 → 再打开」回复全被清空，
    // 且 reviewDetailLoaded 仍是 true 导致详情不再重拉 ⇒ 只剩通知正文。
    // 这里按 id 把本地已拉到的回复/已读/图片并回去（真正的权威仍以详情接口为准）。
    const previousReviews = new Map(
      (Array.isArray(state.reviews) ? state.reviews : []).map((item) => [String(item.id), item]),
    )
    state.reviews = state.notifications
      .filter((n) => n.kind === 'REVIEW')
      .map((n) => {
        const fresh = reviewFromNotification(n)
        const old = previousReviews.get(String(fresh.id))
        if (!old) return fresh
        if (Array.isArray(old.replies) && old.replies.length) fresh.replies = old.replies
        // 已读态**必须听服务端的**：之前这里把本地 merchantRead=true 合并回去，
        // 导致平台回复把通知重新置未读后，列表仍显示已读（红点不出现、未读 tab 也筛不到）。
        if (Array.isArray(old.images) && old.images.length && !fresh.images.length) {
          fresh.images = old.images
        }
        return fresh
      })
    if (payload && payload.counts) {
      state.noticeCounts = {
        ALL: num(payload.counts.ALL),
        UNREAD: num(payload.counts.UNREAD),
        READ: num(payload.counts.READ),
      }
    }
  }

  // pollNoticeCounts 在模块顶层，拿不到这里的 loadNotices/noticeType，挂个桥。
  window.__joybuyReloadNotices = () => loadNotices(noticeType)

  async function loadNotices(tab = noticeType) {
    const stateParam = NOTICE_STATE_OF_TAB[tab] || 'ALL'
    // 与 ensureNoticesLoaded 共用时间戳：避免"路由刷新 + 首屏补齐"各拉一次。
    noticeLastLoadedAt = Date.now()
    noticeLoading = true
    refreshNoticesView()
    const payload = await safe(apiRequest(`/merchant/notifications?state=${stateParam}&${pageQuery(50)}`), null)
    noticeLoading = false
    if (payload) applyNotifications(payload)
    refreshNoticesView()
  }

  function refreshNoticesView() {
    if (current !== 10) return
    render()
    paintChatWsBadge()
  }

  window.setNoticeTab = function (tab) {
    const next = NOTICE_TABS.includes(tab) ? tab : '全部通知'
    noticeType = next
    loadNotices(next)
  }

  // 打开详情后本地已读：tab 数量与顶部角标同步减一（口径仍以服务端 counts 为准）。
  function markNoticeReadLocally(id) {
    const counts = state.noticeCounts
    if (!counts) return
    const hit = (state.notifications || []).find((n) => n.id === id)
    if (!hit || hit.read) return
    counts.UNREAD = Math.max(0, num(counts.UNREAD) - 1)
    counts.READ = num(counts.ALL) - counts.UNREAD
  }
  window.markNoticeReadLocally = markNoticeReadLocally

  // 首次进入通知中心必须主动拉一次：tab 红标依赖服务端 counts，
  // 而首屏只有 fetchAll 的列表、没有 counts → 三个 tab 都是空的
  // （用户实测「顶部有角标、tab 没数字，切 tab 才拉到」）。
  // 30s 节流，避免 render 重入造成的请求风暴。
  let noticeLastLoadedAt = 0
  function ensureNoticesLoaded() {
    if (current !== 10) return
    if (noticeLoading) return
    if (Date.now() - noticeLastLoadedAt < 30000) return
    noticeLastLoadedAt = Date.now()
    loadNotices(noticeType)
  }

  function noticePageDoc05() {
    ensureNoticesLoaded()
    const matched = (read) => noticeType === '全部通知' || (noticeType === '已读' ? read : !read)
    // 2026-12-03（用户口径）：全部通知按**时间倒序**混排，不再「普通通知在前、好评在后」。
    const createdAtById = new Map(
      (state.notifications || []).map((n) => [String(n.id), String(n.created_at || '')]),
    )
    const rows = []
    systemNotices
      .map((n, i) => ({ n, i }))
      .filter(({ i }) => matched(readNotices.includes(i)))
      .forEach(({ n, i }) => {
        rows.push({
          ts: createdAtById.get(String(n.__nid || '')) || '',
          // 2026-12-03（第二轮需求 C）：列表不展示时间；ts 仅用于 created_at 倒序排序。
          html: `<div class="system-notice ${readNotices.includes(i) ? 'isread' : ''}"><div><div class="notification-title">${readNotices.includes(i) ? '' : '<i class="dot" style="background:#df2636"></i>'}<b>${n[1]}</b></div><p>${n[2]}</p></div>${action('查看详情', `viewNotice(${i})`)}</div>`,
        })
      })
    ;(state.reviews || [])
      .filter((r) => matched(r.merchantRead))
      .forEach((r) => {
        rows.push({ ts: createdAtById.get(String(r.id)) || '', html: noticeReviewCardHtml(r) })
      })
    rows.sort((a, b) => (a.ts === b.ts ? 0 : a.ts < b.ts ? 1 : -1))
    const body = rows.map((row) => row.html).join('')
    // M1：切换 tab 请求期间不渲染「加载中」，也不闪空态（旧列表为空时先留白，
    // 新数据回来再一次性替换）；只有「不在加载」且确实没有行时才显示空态。
    const empty = `<div class="empty-state">暂无${noticeType === '全部通知' ? '' : noticeType}通知</div>`
    return head('平台通知中心', '', action('全部标记已读', 'markAllPushedNoticesRead()'))
      + `<section class="card">${noticeTabsHtml()}${body || (noticeLoading ? '' : empty)}</section>`
  }

  pages[10] = noticePageDoc05

  // ---------- S-23：回复署名（team-lead 2026-12-02 定案）----------
  // 按后端 role 精确映射，三种取值：
  //   MERCHANT（自己）  → 「商家回复」
  //   BUYER（好评线程里平台代回的买家侧发言）→ 「买家回复」
  //   PLATFORM（平台真实发言，非好评类通知）→ 「平台回复」
  // 未知 / 空 role 一律兜底「买家回复」（这条会话的对端是买家，旧代码把它写成
  // 「平台回复」正是用户实测报的错）；另外保留「作者名 == 本店店名 → 商家回复」
  // 兜底，保证自家回复永远不被标成对方。
  function reviewReplyLabel(reply) {
    const role = String((reply && reply.role) || '').toLowerCase()
    if (role === 'merchant') return '商家回复'
    if (role === 'buyer') return '买家回复'
    if (role === 'platform') return '平台回复'
    const author = String((reply && reply.author) || '').trim()
    const shop = String((typeof shopProfile !== 'undefined' && shopProfile && shopProfile.name) || '').trim()
    if (author && shop && author === shop) return '商家回复'
    return '买家回复'
  }

  function reviewProductHtml(r) {
    const p = r.product || {}
    const imageButton = p.image
      ? `<button type="button" onclick="openImageViewer(['${esc(p.image)}'],0)" aria-label="查看商品图"><img src="${esc(p.image)}" alt="${esc(p.name || '商品图')}" style="width:64px;height:64px;object-fit:cover;border-radius:6px"></button>`
      : '<span class="order-item-thumb" aria-label="商品暂无图片">▦</span>'
    const meta = [
      p.spec ? `<span>规格：${esc(p.spec)}</span>` : '',
      p.quantity ? `<span>数量：× ${num(p.quantity)}</span>` : '',
      p.price ? `<span>金额：${money2(p.price)}</span>` : '',
    ].filter(Boolean).join('　·　')
    return `<div class="review-product">${imageButton}<div><h3>${esc(p.name || '商品')}</h3><p class="small">${meta || '商品信息未提供'}</p></div></div>`
  }

  openPushedProductReview = async function (id) {
    const r = state.reviews.find((item) => item.id === id)
    if (!r) return
    if (!state.reviewDetailLoaded[id]) {
      const payload = await safe(apiRequest(`/merchant/notifications/${id}`), null)
      const detail = payload && (payload.notification || payload)
      if (detail) {
        const p = detail.product || {}
        r.images = Array.isArray(detail.images) ? detail.images : r.images
        r.product = {
          ...r.product,
          name: p.name || p.title || r.product.name,
          spec: specTextOf(p.spec || p.specification || p.spec_label) || r.product.spec,
          quantity: num(p.quantity ?? p.qty) || r.product.quantity,
          price: num(p.price ?? p.amount) || r.product.price,
          image: p.image || p.image_url || r.product.image,
        }
        r.replies = (detail.replies || []).map((x) => ({
          id: x.id,
          role: String(x.role || '').toLowerCase(),
          author: x.author || '',
          content: x.content,
          // S-24：后端回复也会带图片（平台回复 + 商家自己发过的图）。
          images: Array.isArray(x.images) ? x.images : [],
          time: fmtDT(x.created_at),
        }))
        state.reviewDetailLoaded[id] = true
      }
    }
    r.merchantRead = true
    // tab 数量 / 顶部角标同步减一（详情接口已把该通知标记为已读）。
    markNoticeReadLocally(id)
    if (current === 10) render()
    const images = Array.isArray(r.images) ? r.images : []
    const imageBlock = images.length
      ? `<div class="review-product-images">${images.map((src, i) => `<button type="button" onclick="openImageViewer(${JSON.stringify(images).replace(/"/g, '&quot;')},${i})" aria-label="查看评论图片${i + 1}"><img src="${esc(src)}" alt="评论图片${i + 1}"></button>`).join('')}</div>`
      : ''
    // S-24：继续回复支持图片（≤9 张、单张 ≤10MB），已发图片缩略图可点开大图。
    const imageKey = `pushed:${id}`
    reviewReopen[imageKey] = () => openPushedProductReview(id)
    // batch4：记下当前详情对应的草稿 key，closeModal 时据此丢弃未发送的图片草稿。
    if (state.reviewDiscardKey === imageKey) {
      // 上次关闭时丢弃的草稿：上传回包可能又把 URL push 回来，这里再清一次。
      state.reviewDiscardKey = ''
      try {
        const list = reviewImages(imageKey)
        if (Array.isArray(list)) list.length = 0
      } catch {
        /* ignore */
      }
    }
    state.activeReviewKey = imageKey
    // 2026-12-03（第二轮需求 C）：好评详情与每条回复都不展示时间。
    const replyHtml = (r.replies || []).map((x) => {
      const replyImages = Array.isArray(x.images) ? x.images : []
      return `<div class="review-reply"><b>${reviewReplyLabel(x)}</b><p style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(x.content)}</p>${replyImages.length ? reviewImageThumbs(replyImages, '') : ''}</div>`
    }).join('')
    const body = `${reviewProductHtml(r)}<div class="review-content"><span class="review-stars">★★★★★</span><p class="review-text" style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(r.content)}</p>${imageBlock}</div><h3 style="margin:18px 0">回复记录</h3>${replyHtml}<label class="field-label" for="pushedReviewReply">继续回复</label><textarea id="pushedReviewReply" maxlength="1000" rows="3" style="width:100%"${inputGuard()}></textarea>${reviewImageControls(imageKey)}<div id="pushedReviewError" class="small red" role="alert"></div>`
    modal('商品好评详情', body, action('发送回复', `replyPushedProductReview('${id}')`, true))
  }

  // ---------- S2-18：店铺信息栏 + 编辑店铺资料 ----------
  function shopProfileBarHtml() {
    const name = String((shopProfile && shopProfile.name) || '')
    const shopId = immutableShopId || document.documentElement.dataset.merchantId || ''
    return `<section class="card shop-profile-bar">${profileAvatar()}`
      + `<div><h2 title="${esc(name)}">${esc(name)}</h2>`
      + `<p class="profile-meta">店铺 ID：${esc(shopId || '—')}<button type="button" class="profile-id-copy" onclick="copyShopId()">复制ID</button></p></div>`
      + `${action('编辑店铺资料', 'editShopProfile()')}</section>`
  }

  // 店铺管理页（catalogue own=true）顶部栏：注入在商品筛选工具栏之前。
  const baseShopCatalogueHtml = shopCatalogueHtml
  window.__JOYBUY_SHOP_CATALOGUE__ = function () {
    return shopProfileBarHtml() + baseShopCatalogueHtml()
  }
  // 覆盖 catalogue 的 own 分支：先渲染【店铺信息】栏（S2-18 A），再是筛选栏与商品列表。
  // own=false（商品上架中心）保持原实现不变。
  const prevCatalogueDoc05 = catalogue
  catalogue = function (own) {
    if (own) return shopProfileBarHtml() + baseShopCatalogueHtml()
    return prevCatalogueDoc05(false)
  }

  function defaultAvatarLetter() {
    const name = String((shopProfile && shopProfile.name) || '店')
    return name.trim().slice(0, 1) || '店'
  }

  function avatarPreviewHtml(url) {
    return url
      ? `<span class="shop-avatar"><img src="${esc(url)}" alt="店铺头像预览"></span>`
      : `<span class="shop-avatar">${esc(defaultAvatarLetter())}</span>`
  }

  editShopProfile = function () {
    avatarDraft = (shopProfile && shopProfile.avatar) || ''
    const shopId = immutableShopId || document.documentElement.dataset.merchantId || ''
    modal(
      '编辑店铺资料',
      `<form id="shopProfileForm" class="shop-profile-form" onsubmit="event.preventDefault();saveShopProfile()">`
      + `<label class="field-label">店铺头像</label><div class="avatar-editor"><span id="avatarPreview">${avatarPreviewHtml(avatarDraft)}</span><div>`
      + `<input type="file" id="shopAvatarInput" accept="image/png,image/jpeg,image/webp" onchange="chooseShopAvatar(this)" hidden${inputGuard()}>`
      // 2026-12-05（手机实测）：【上传头像】【恢复默认】必须是 type="button"。action() 生成的
      // 按钮没有 type（默认 submit），落在 #shopProfileForm 里一点就触发 onsubmit →
      // saveShopProfile()：还没选图、没点【保存】就 PATCH 了店铺资料并弹「店铺资料已更新」。
      + `<button type="button" onclick="document.getElementById('shopAvatarInput').click()">上传头像</button><button type="button" onclick="resetShopAvatar()">恢复默认</button>`
      + '<p class="hint">支持 JPG、PNG、WebP 格式，单张不超过 10MB</p></div></div>'
      + '<label class="field-label" for="shopName">店铺名称</label>'
      + `<input id="shopName" value="${esc((shopProfile && shopProfile.name) || '')}" maxlength="30" placeholder="请输入店铺名称"${inputGuard('new-password')} style="width:100%">`
      + '<label class="field-label" for="shopId">店铺 ID</label>'
      + `<input id="shopId" value="${esc(shopId)}" readonly aria-readonly="true" tabindex="-1"${inputGuard()} style="width:100%;background:#f4f5f7;color:#929aa6;cursor:not-allowed">`
      + '<p class="readonly-note">店铺 ID 由平台分配，不可修改 <button type="button" class="profile-id-copy" onclick="copyShopId()">复制ID</button></p>'
      + '<p id="shopProfileError" class="shop-profile-error" role="alert"></p></form>',
      '<button class="primary" type="submit" id="shopProfileSave" form="shopProfileForm">保存修改</button>',
    )
  }

  window.resetShopAvatar = function () {
    avatarDraft = ''
    pendingAvatarFile = null
    const preview = document.getElementById('avatarPreview')
    if (preview) preview.innerHTML = avatarPreviewHtml('')
    const error = document.getElementById('shopProfileError')
    if (error) error.textContent = ''
  }

  chooseShopAvatar = function (input) {
    const file = input.files && input.files[0]
    if (!file) return
    const error = document.getElementById('shopProfileError')
    // 拍板 6：所有图片用途统一 10MB（覆盖设计稿的 2MB）。
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) {
      if (error) error.textContent = '仅支持 JPG、PNG、WebP 格式的图片'
      input.value = ''
      return
    }
    if (file.size > 10 * 1024 * 1024) {
      if (error) error.textContent = '图片不能超过 10MB，请重新选择'
      input.value = ''
      return
    }
    pendingAvatarFile = file
    const reader = new FileReader()
    reader.onload = () => {
      avatarDraft = reader.result
      const preview = document.getElementById('avatarPreview')
      if (preview) preview.innerHTML = avatarPreviewHtml(avatarDraft)
      if (error) error.textContent = ''
    }
    reader.readAsDataURL(file)
  }

  saveShopProfile = async function () {
    const nameInput = document.getElementById('shopName')
    const error = document.getElementById('shopProfileError')
    const button = document.getElementById('shopProfileSave')
    const name = String(nameInput ? nameInput.value : '').trim()
    if (!name) { if (error) error.textContent = '请填写店铺名称'; if (nameInput) nameInput.focus(); return }
    if (name.length > 30) { if (error) error.textContent = '店铺名称不能超过 30 个字'; return }
    if (button && button.disabled) return
    if (error) error.textContent = ''
    if (button) {
      button.disabled = true
      button.dataset.label = button.textContent
      button.textContent = '保存中…'
    }
    try {
      let avatar
      if (pendingAvatarFile && avatarDraft) {
        const up = await merchantUpload(pendingAvatarFile, 'avatar')
        avatar = up.url || (up.media && up.media.url) || ''
        if (!avatar) throw new Error('头像上传失败，请重试')
      } else if (!avatarDraft) {
        avatar = ''
      } else {
        avatar = shopProfile.avatar
      }
      const payload = await merchantWrite('/merchant/profile', { name, avatar }, 'PATCH')
      const saved = (payload && (payload.merchant || payload.profile)) || {}
      shopProfile = { name: saved.name || name, avatar: saved.avatar || avatar || '' }
      if (state.merchant) {
        state.merchant.name = shopProfile.name
        state.merchant.avatar = shopProfile.avatar
      }
      pendingAvatarFile = null
      avatarDraft = ''
      closeModal()
      // S2-18 C：本页栏位 + 顶栏（render→paintTopright）+ 左上角品牌区名称同时刷新。
      render()
      toast('店铺资料已更新', 'success')
    } catch (err) {
      if (error) error.textContent = (err && err.message) || '保存失败，请稍后重试'
    } finally {
      if (button) {
        button.disabled = false
        button.textContent = button.dataset.label || '保存修改'
      }
    }
  }

  // 手机壳顶栏身份区（S2-17 移动端）：`林先生 ⌄` 换成当前店铺头像 + 名称，
  // 无下拉、无浮层，长名省略 + title 看全称。
  function syncMobileHeaderIdentity() {
    const header = document.querySelector('body > header')
    if (!header) return
    const name = String((shopProfile && shopProfile.name) || '')
    const avatarSrc = (shopProfile && shopProfile.avatar) || ''
    const avatarHtml = avatarSrc
      ? `<img src="${esc(avatarSrc)}" alt="${esc(name || '店铺头像')}" style="width:100%;height:100%;object-fit:cover;border-radius:50%">`
      : esc(name.slice(0, 1) || '店')
    const account = header.querySelector('.topright .account')
    if (account) {
      account.textContent = name
      account.setAttribute('title', name)
      account.classList.add('topright-shop-name')
      const avatar = header.querySelector('.topright .avatar')
      if (avatar) avatar.innerHTML = avatarHtml
      return
    }
    // base-3 给手机壳顶栏写过「店名 ⌄」按钮（点击开编辑弹窗）：S2-17 要求无箭头、
    // 无点击动作，这里换成纯静态名称（编辑入口保留在店铺信息栏与首页身份区）。
    const legacy = header.querySelector('.topright button[onclick="editShopProfile()"]')
    if (legacy) {
      const staticName = document.createElement('span')
      staticName.className = 'topright-shop-name'
      staticName.textContent = name
      staticName.setAttribute('title', name)
      legacy.replaceWith(staticName)
      const avatar = header.querySelector('.topright .avatar')
      if (avatar) avatar.innerHTML = avatarHtml
      return
    }
    // 手机壳会重建 header（没有账号区）：补一个纯静态「头像 + 名称」，无点击、无下拉。
    let identity = header.querySelector('.topright-static-identity')
    if (!identity) {
      identity = document.createElement('span')
      identity.className = 'topright-static-identity'
      const tools = header.querySelector('.shell-tools') || header
      tools.appendChild(identity)
    }
    identity.innerHTML = `<span class="avatar" aria-hidden="true">${avatarHtml}</span><span class="topright-shop-name"></span>`
    const nameNode = identity.querySelector('.topright-shop-name')
    nameNode.textContent = name
    nameNode.setAttribute('title', name)
  }

  // S-25（2026-12-02）：左上角不再显示商家名（也不再补 GLOBAL MERCHANT 副标题）。
  // 品牌名「Joybuy商家端」固定在顶栏水平居中（见 index.html + boot.css .topbar-brand）；
  // 这里只负责清掉历史会话里可能残留的旧节点。
  function syncBrandShopName() {
    document.querySelectorAll('.brand-shop-name').forEach((node) => node.remove())
  }

  // ---------- S2-12 / S2-13：消息中心（平台客服 + 买家咨询都能发图） ----------
  const CHAT_IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/webp']
  const CHAT_MAX_IMAGES = 9
  const CHAT_MAX_BYTES = 10 * 1024 * 1024
  // fix6（2026-12-01）：单图上传 30s / 消息投递 15s 超时，超时中止并提示可重试。
  const CHAT_UPLOAD_TIMEOUT_MS = 30_000
  const CHAT_SEND_TIMEOUT_MS = 15_000

  function isTimeoutError(error) {
    return Boolean(error) && (error.code === 'TIMEOUT' || error.name === 'TimeoutError')
  }

  // 发送按钮锁定：进入「发送中…」禁用态（上传中与消息投递中都不允许再次点击）。
  function setChatSendBusy(on) {
    state.chatSending = Boolean(on)
    const button = document.getElementById('chatSendButton')
    if (button) {
      button.disabled = state.chatSending
      if (state.chatSending) button.setAttribute('aria-busy', 'true')
      else button.removeAttribute('aria-busy')
      button.textContent = state.chatSending ? '发送中…' : '发送消息'
    }
  }
  // 手机壳（merchant-mobile.js improveChat）读取发送中状态，避免覆盖「发送中…」文案。
  window.__JOYBUY_MERCHANT_CHAT_SENDING__ = () => state.chatSending === true

  function chatImageListOf(message) {
    const list = []
    if (Array.isArray(message && message[4])) list.push(...message[4])
    else if (message && message[3]) list.push(message[3])
    return list.filter((url) => typeof url === 'string' && (/^\/\S+$/.test(url) || /^https?:\/\//.test(url) || /^data:image\//.test(url)))
  }

  // S-05（2026-12-02）：内容与图片都为空的消息**不渲染**（不是渲染成空气泡）。
  // 首条消息 content 为空 / 只有空白时接口与静态稿欢迎语拼接会出现空记录，
  // 这里在渲染前统一拦掉；真实图片消息仍然保留。
  function chatMessageHasBody(message) {
    if (!message) return false
    if (String((message && message[1]) || '').trim()) return true
    return chatImageListOf(message).length > 0
  }

  // S-06 / S-11 / S-14（2026-12-02）头像资源：
  //   · 客服侧 = 商家端品牌 Logo（与顶栏同一个本地资源 favicon.svg）；
  //   · 买家侧 = 购物端默认头像（storefront/public 同款，本地复制到 merchant-web/public）；
  //   · 商家自己 = 店铺已上传头像 shopProfile.avatar，未上传回落品牌 Logo。
  const MERCHANT_LOGO_SRC = '/favicon.svg'
  const BUYER_AVATAR_SRC = '/images/merchant/buyer-avatar.svg'

  // service 必须由调用方显式传入：列表渲染时 activeConversation 可能还是「客服中心」，
  // 用全局判断会把所有买家行都画成品牌 Logo。
  function chatPartyAvatarHtml(isMine, conv, service) {
    if (isMine) {
      // S-14：换头像后 shopProfile 已更新，render 即同步（无需重新登录）。
      const shopAvatar = (typeof shopProfile !== 'undefined' && shopProfile && shopProfile.avatar) || ''
      return `<img src="${esc(shopAvatar || MERCHANT_LOGO_SRC)}" alt="店铺头像">`
    }
    if (service) return `<img src="${MERCHANT_LOGO_SRC}" alt="客服中心">`
    const buyerAvatar = (typeof conv !== 'undefined' && conv && conv.avatar) || ''
    // alt 留空：昵称就在同一行，避免本地化层把用户昵称当界面文案翻译。
    return `<img src="${esc(buyerAvatar || BUYER_AVATAR_SRC)}" alt="">`
  }

  function chatMessageHtml(message) {
    const images = chatImageListOf(message)
    const text = String((message && message[1]) || '')
    const imageHtml = images.length
      ? `<div class="chat-bubble-images">${images.map((src, i) => `<img src="${esc(src)}" alt="会话图片${i + 1}" role="button" tabindex="0" aria-label="放大查看图片${i + 1}" onclick="openChatMessageImages(event,'${esc(message && message[5] || '')}',${i})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openChatMessageImages(event,'${esc(message && message[5] || '')}',${i})}">`).join('')}</div>`
      : ''
    return `${imageHtml}${text ? `<span style="white-space:pre-wrap;overflow-wrap:anywhere">${esc(text)}</span>` : ''}`
  }

  // 同一消息内的多图：把 URL 列表挂到 window（避免把长 base64 塞进 onclick）。
  const chatImageRegistry = new Map()
  window.__JOYBUY_CHAT_IMAGES__ = chatImageRegistry
  function registerChatImages(id, list) {
    if (!id) return
    chatImageRegistry.set(id, list)
  }
  // S-08：气泡图片 → 全屏查看器（joybuy-ui.js 的 openImageViewer，S-24 售后/好评图共用同一套）。
  // 同一消息的多图可左右切换、Esc/点遮罩关闭、关闭后回到原滚动位置。
  // registry 缺失（例如 DOM 早于本次 render 生成）时回落到被点的单张图，绝不静默失败。
  window.openChatMessageImages = function (event, key, index) {
    const list = chatImageRegistry.get(key) || []
    if (list.length) {
      openImageViewer(list, index)
      return
    }
    const node = (event && (event.currentTarget || event.target)) || null
    if (node && node.tagName === 'IMG' && node.currentSrc) openImageViewer([node.currentSrc], 0)
  }

  function chatDraftHtml() {
    return state.chatDrafts.map((draft, index) => {
      const src = draft.localUrl || draft.url || ''
      const cls = `attachment${draft.busy ? ' is-busy' : ''}${draft.failed ? ' is-failed' : ''}`
      const retry = draft.failed ? ` onclick="retryChatDraft(${index})"` : ''
      // 2026-12-05（手机实测「【X】占据了图片三分之二的区域」）：手机壳的触控尺寸规则
      // （.chat-composer button{min-width:64px;min-height:44px} / .chat-attachment button{min-height:32px}）
      // 会压过这里的 20×20，移除按钮被撑到 64×44。行内钉死最小尺寸 = 图标本身大小，贴缩略图右上角。
      return `<span class="${cls}"${retry}><img src="${esc(src)}" alt="待发送图片${index + 1}"><button type="button" aria-label="移除图片" style="min-width:20px;min-height:20px;border-radius:50%" onclick="event.stopPropagation();removeChatDraft(${index})">✕</button></span>`
    }).join('')
  }

  window.removeChatDraft = function (index) {
    const draft = state.chatDrafts[index]
    if (draft && draft.localUrl) { try { URL.revokeObjectURL(draft.localUrl) } catch { /* ignore */ } }
    state.chatDrafts.splice(index, 1)
    updateChatAttachment()
  }
  window.retryChatDraft = function (index) {
    const draft = state.chatDrafts[index]
    if (!draft || !draft.file) return
    draft.failed = false
    draft.busy = true
    updateChatAttachment()
    uploadChatDraft(draft)
  }

  function updateChatAttachment() {
    const host = document.getElementById('chatAttachment')
    const counter = document.querySelector('.chat-attachment-count')
    if (counter) counter.textContent = `${state.chatDrafts.length}/${CHAT_MAX_IMAGES}`
    if (!host) return
    host.innerHTML = chatDraftHtml()
    host.hidden = !state.chatDrafts.length
    const button = document.getElementById('chatImageButton')
    // fix6：发送中不允许再追加图片（追加的草稿会被成功清空逻辑误吞）。
    if (button) button.disabled = state.chatDrafts.length >= CHAT_MAX_IMAGES || state.chatSending
    // 2026-12-01（P0）：上传/选图**绝不触碰**输入框内容；若渲染刚好把
    // textarea 重建过（DOM 值为空），这里把草稿按回去，只加不减。
    pinChatDraft()
  }

  function uploadChatDraft(draft) {
    Promise.resolve()
      .then(() => window.FolioData.uploadChatImage(draft.file, CHAT_UPLOAD_TIMEOUT_MS))
      .then((url) => {
        draft.url = url
        draft.busy = false
        draft.failed = false
      })
      .catch((error) => {
        draft.busy = false
        draft.failed = true
        // fix6：单图上传超 30s → 中止（lib/api.js AbortController）+ 失败态，
        // 缩略图保留重试入口（点击即 retryChatDraft 重新上传）。
        toast(isTimeoutError(error) ? '发送超时，请重试' : ((error && error.message) || '图片上传失败，请重试'), 'danger')
      })
      .then(() => updateChatAttachment())
  }

  function acceptChatImage(file) {
    if (!file) return
    if (!CHAT_IMAGE_TYPES.includes(file.type)) {
      toast('仅支持 JPG、PNG、WebP 格式的图片', 'danger')
      return
    }
    if (file.size > CHAT_MAX_BYTES) {
      toast('图片不能超过 10MB', 'danger')
      return
    }
    if (state.chatDrafts.length >= CHAT_MAX_IMAGES) {
      toast(`单条消息最多发送 ${CHAT_MAX_IMAGES} 张图片`, 'danger')
      return
    }
    const draft = {
      file,
      url: '',
      localUrl: URL.createObjectURL(file),
      busy: true,
      failed: false,
    }
    state.chatDrafts.push(draft)
    updateChatAttachment()
    uploadChatDraft(draft)
  }

  window.selectChatImages = function (input) {
    const files = Array.from(input.files || [])
    input.value = ''
    for (const file of files) acceptChatImage(file)
  }

  window.handleChatPaste = function (event) {
    const data = event.clipboardData
    if (!data) return
    const files = []
    for (const item of Array.from(data.items || [])) {
      if (item.kind === 'file' && CHAT_IMAGE_TYPES.includes(item.type)) {
        const file = item.getAsFile()
        if (file) files.push(file)
      }
    }
    if (!files.length) return
    event.preventDefault()
    for (const file of files) acceptChatImage(file)
  }

  window.jyChatDragOver = function (event) {
    event.preventDefault()
    const box = event.currentTarget
    if (box && box.classList) box.classList.add('drag-over')
  }
  window.jyChatDragLeave = function (event) {
    const box = event.currentTarget
    if (box && box.classList) box.classList.remove('drag-over')
  }
  window.jyChatDrop = function (event) {
    event.preventDefault()
    const box = event.currentTarget
    if (box && box.classList) box.classList.remove('drag-over')
    const files = Array.from((event.dataTransfer && event.dataTransfer.files) || [])
    for (const file of files) acceptChatImage(file)
  }

  // 会话列表红标：与站点其它角标同一套 .unread 样式，>99 显示 99+。
  function unreadBadgeHtml(count) {
    const value = num(count)
    if (value <= 0) return ''
    const text = value > 99 ? '99+' : String(value)
    return `<span class="unread${text.length > 2 ? ' is-wide' : ''}" aria-label="${value} 条未读">${text}</span>`
  }

  // 后端对纯图片消息会给 "[图片]" 占位文案；有图时统一改成「［图片 ×N］」。
  const CHAT_IMAGE_PLACEHOLDER = /^\[图片\]$|^［图片(?: ×\d+)?］$/

  function chatPreviewOf(message) {
    const images = chatImageListOf(message)
    const text = String((message && message[1]) || '').trim()
    if (text && !(images.length && CHAT_IMAGE_PLACEHOLDER.test(text))) return text
    if (images.length) return `［图片 ×${images.length}］`
    return ''
  }

  function chatConversationListHtml() {
    const items = conversations.map((v, i) => ({ conv: v, index: i }))
    const rows = items.map(({ conv, index }) => {
      const last = conv.messages[conv.messages.length - 1]
      const preview = chatPreviewOf(last)
      // S-11 / S-15：买家头像统一用购物端默认头像（真实头像优先），44px 圆头像；
      // 昵称单行省略 + title，避免长昵称把列表挤成两行（S-15）。
      const name = String(conv.name || '买家')
      return `<button class="conversation ${!state.chatNoSelection && index === activeConversation ? 'chosen' : ''}" onclick="jyChatSelect(${index})"><span class="user-avatar">${chatPartyAvatarHtml(false, conv, false)}</span><span class="conversation-text"><b title="${esc(name)}">${esc(name)}</b><small>${esc(preview)}</small></span>${unreadBadgeHtml(conv.unread)}</button>`
    }).join('')
    // 平台客服会话置顶：未读红标 + 图片消息预览（crisp 客服回复的图）。
    let supportLast = null
    try {
      if (Array.isArray(supportMessages) && supportMessages.length) supportLast = supportMessages[supportMessages.length - 1]
    } catch { /* base 脚本尚未加载 */ }
    const supportImages = chatImageListOf(supportLast)
    const supportPreview = supportImages.length
      ? `［图片 ×${supportImages.length}］`
      : (String((supportLast && supportLast[1]) || '').trim() || '平台专属客服 · 单独联系')
    // S-06：客服侧头像改为商家端品牌 Logo（与顶栏同一个本地资源），不再用「客」字红底。
    return `<button class="conversation pinned ${!state.chatNoSelection && activeConversation === -1 ? 'chosen' : ''}" onclick="openSupportConversation()"><span class="user-avatar support-avatar"><img src="${MERCHANT_LOGO_SRC}" alt="客服中心"></span><span class="conversation-text"><b title="客服中心">客服中心</b><small>${esc(supportPreview)}</small></span>${unreadBadgeHtml(state.supportUnread)}</button>${rows}`
  }

  // 打开平台客服会话：清零未读红标（服务端已读由会话详情接口顺带完成）。
  window.openSupportConversation = function () {
    activeConversation = -1
    state.chatNoSelection = false
    state.chatThreadWanted = true
    state.supportUnread = 0
    hideChatNewMessagePill()
    scrollChatToBottomNext()
    render()
  }

    // S-32：点开任一买家会话（原来的内联 onclick 逻辑原样搬进来，多清一个「会话已结束」空态）。
  // 手机壳按 `.conversation[onclick]` 是否存在判断可点，属性保留，交互不变。
  window.jyChatSelect = function (index) {
    state.chatNoSelection = false
    state.chatThreadWanted = true
    scrollChatToBottomNext()
    activeConversation = index
    try {
      if (conversations[index]) conversations[index].unread = 0
    } catch { /* base 脚本尚未就绪 */ }
    persistV2()
    render()
  }

  // 消息中心进入态骨架（fix6）：布局占位与最终聊天区一致（标题条 + 历史 + 输入区），
  // 数据就绪前只显示骨架行，不先渲染空/旧消息，避免进入时闪动后重排。
  function chatSkeletonHtml(service) {
    const rows = [75, 40, 60, 50, 75]
    const items = rows.map((w, i) => `<div class="chat-skeleton-row${i % 2 ? ' mine' : ''}"><span class="chat-skeleton-avatar"></span><span class="chat-skeleton-bubble w${w}"></span></div>`).join('')
    return `<div class="chat-history chat-history-loading" id="chatHistory" aria-busy="true"><div class="chat-date">${service ? '平台客服专属沟通记录' : '用户会话记录'}</div><div class="chat-skeleton-body" role="status" aria-label="消息加载中">${items}</div></div>`
  }

  // S-12（2026-12-02）：正文没到位之前一律先给骨架，数据到达后一次替换，
  // 不允许「先渲染 0 条 / 旧列表，再塞满」造成高度跳动。
  //   · state.chatEntering：切 tab 重拉期间；
  //   · 会话详情（/merchant/chats/{id}/messages 或 /merchant/conversations/{id}）未加载。
  function chatDetailPending(service, conv) {
    if (state.chatEntering === true) return true
    const convId = service ? state.supportConvId : (conv && conv.id)
    if (!convId) return false
    if (service) return !state.convLoaded[convId]
    if (conv && conv.chatKind === 'THREAD') return state.threadLoadedFor !== convId
    return !state.convLoaded[convId]
  }

  function chatPageDoc05() {
    const service = activeConversation === -1
    const conv = service ? null : conversations[activeConversation]
    if (!service && !conv) { activeConversation = -1; return chatPageDoc05() }
    // S-32：当前会话在 Crisp 里被删掉后，右侧显示「该会话已结束」，左侧列表照常可点。
    if (state.chatNoSelection === true) {
      return head('消息中心', '')
        + `<div class="chat-shell"><section class="conversation-pane"><div class="conversation-head"><b>会话列表</b><span class="small">${conversations.length + 1} 个会话</span></div>${chatConversationListHtml()}</section><section class="chat-pane chat-pane-ended"><div class="chat-ended-pane"><b>该会话已结束</b><p class="small">请从左侧选择其他会话。</p></div></section></div>`
    }
    const current = service
      ? { name: '客服中心', initial: '客', messages: supportMessages }
      : conv
    const context = service ? null : conv.contextProduct
    const pending = chatDetailPending(service, conv)
    const productBar = (!service && context && !pending)
      ? `<div class="chat-product-context"><div class="chat-product-art">${context.image ? `<img src="${esc(context.image)}" alt="${esc(context.name)}" style="width:100%;height:100%;object-fit:cover;border-radius:5px">` : art('bag')}</div><div><span class="small">用户通过此商品联系商家</span><h3>${esc(context.name)}</h3><p class="small">${context.category ? esc(context.category) : '商品咨询'}</p></div><div class="chat-product-price"><b class="red">${context.price ? money(Number(context.price)) : '—'}</b><span class="small">零售价</span></div></div>`
      : ''
    const messageHtml = (current.messages || []).filter(chatMessageHasBody).map((m, index) => {
      const images = chatImageListOf(m)
      const key = `msg-${activeConversation}-${index}`
      registerChatImages(key, images)
      m[5] = key
      return `<div class="chat-message ${m[0] === 'me' ? 'mine' : ''}"><span class="chat-miniavatar">${chatPartyAvatarHtml(m[0] === 'me', conv, service)}</span><div><div class="bubble">${chatMessageHtml(m)}</div><time>${esc(fmtHM(m[2]))}</time></div></div>`
    }).join('')
    // S2-12：两个会话（平台客服 / 买家咨询）都提供【发送图片】，支持点击/拖拽/粘贴。
    // S-10：Enter 直接发送（Shift+Enter 换行、输入法组词期间的 Enter 不发送），输入框无 placeholder。
    // batch4（2026-12-03）：待发送图片缩略图放在输入框**上方**（原来在 textarea 之后，
    // 一上传就把发送按钮顶下去）。容器与输入框同宽，始终在 composer 顶部。
    const composer = `<div class="chat-composer" id="chatComposer" ondragover="jyChatDragOver(event)" ondragleave="jyChatDragLeave(event)" ondrop="jyChatDrop(event)"><div id="chatAttachment" class="chat-attachment" ${state.chatDrafts.length ? '' : 'hidden'}>${chatDraftHtml()}</div><textarea id="chatInput" rows="3" aria-label="回复内容"${inputGuard()} oninput="jyChatDraftChange(this.value)" onkeydown="jyChatKeydown(event)" onpaste="handleChatPaste(event)"></textarea><div class="chat-attachment-controls"><input id="chatImageInput" type="file" accept="image/png,image/jpeg,image/webp" multiple onchange="selectChatImages(this)" hidden${inputGuard()}><button type="button" id="chatImageButton" onclick="document.getElementById('chatImageInput').click()">添加图片</button><span class="chat-attachment-count">${state.chatDrafts.length}/${CHAT_MAX_IMAGES}</span>${state.chatSending ? '<button type="button" class="primary" id="chatSendButton" disabled aria-busy="true">发送中…</button>' : '<button type="button" class="primary" id="chatSendButton" onclick="sendChat()">发送消息</button>'}</div></div>`
    // S-07：客服会话标题区不再显示「服务时间：09:00–21:00」，只留会话标题 + Logo 头像（S-06）。
    // S-09：渲染时同步订阅当前 tab（merchant/support），切会话只发 subscribe，不重建连接。
    subscribeChatWsThread()
    return head('消息中心', '')
      + `<div class="chat-shell" data-chat-pending="${pending ? '1' : '0'}"><section class="conversation-pane"><div class="conversation-head"><b>会话列表</b><span class="small">${conversations.length + 1} 个会话</span></div>${chatConversationListHtml()}</section><section class="chat-pane"><div class="chat-title"><div class="chat-title-main">${service ? `<span class="chat-title-avatar"><img src="${MERCHANT_LOGO_SRC}" alt="客服中心"></span>` : ''}<div><b>${esc(current.name)}</b><p class="small">${service ? '平台客服专属会话' : '商品咨询会话'}</p></div></div></div>${service ? '' : productBar}${pending ? chatSkeletonHtml(service) : `<div class="chat-history" id="chatHistory"><div class="chat-date">${service ? '平台客服专属沟通记录' : '用户会话记录'}</div>${messageHtml}</div>`}${composer}</section></div>`
  }

  pages[9] = chatPageDoc05

  // ---------- S-09（迭代 07）：实时消息落到静态稿数据 / 局部 DOM ----------
  // chat-ws.js 只发「连接状态 + 原始 payload」，这里负责：
  //   · 按 message.id 去重；会话内按 seq 升序插入；
  //   · 会话预览 / 未读数 / 侧栏 badge 同步；
  //   · 已打开会话只追加气泡（不整页 render，保留输入框草稿与滚动位置）；
  //   · 重连 / 回前台走 REST 全量补拉（按 id 去重）。
  const wsSeenMessageIds = new Set()
  const wsPendingSelf = []
  let chatFallbackTimer = null

  function wsMarkSeen(id) {
    if (id == null) return false
    const key = String(id)
    if (wsSeenMessageIds.has(key)) return true
    wsSeenMessageIds.add(key)
    // 只留最近 500 个 id（Set 保持插入顺序，删最早的即可）。
    while (wsSeenMessageIds.size > 500) {
      const oldest = wsSeenMessageIds.values().next().value
      wsSeenMessageIds.delete(oldest)
    }
    return false
  }

  function chatImageSignature(message) {
    return chatImageListOf(message).join('|')
  }

  function noteSelfSent(convId, message) {
    wsPendingSelf.push({
      convId: String(convId || ''),
      text: String((message && message[1]) || ''),
      images: chatImageSignature(message),
      at: Date.now(),
    })
    if (wsPendingSelf.length > 20) wsPendingSelf.shift()
  }

  function chatTupleFromRow(row) {
    const message = row || {}
    const images = messageImageUrls(message)
    const role = message.sender === 'MERCHANT' || message.sender_kind === 'merchant' ? 'me' : 'them'
    const text = message.body != null ? message.body : (message.text || '')
    const tuple = [role, String(text || ''), fmtDT(message.created_at), images[0] || '', images]
    if (message.id != null) tuple.__id = message.id
    if (message.seq != null) tuple.__seq = message.seq
    return tuple
  }

  function messageListHasId(list, id) {
    if (id == null) return false
    return (list || []).some((m) => m && m.__id != null && String(m.__id) === String(id))
  }

  // 会话内按 seq 升序插入：没有 seq 的历史消息（REST 补拉 / 首帧）保持在前面。
  function insertWsMessage(list, tuple) {
    if (messageListHasId(list, tuple.__id)) return false
    const seq = tuple.__seq
    if (seq == null) {
      list.push(tuple)
      return true
    }
    let at = list.length
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const prevSeq = list[i] && list[i].__seq
      if (prevSeq == null) continue
      if (num(prevSeq) > num(seq)) at = i
      else break
    }
    list.splice(at, 0, tuple)
    return true
  }

  function mergeRestAndLocal(local, rest) {
    const ids = new Set()
    rest.forEach((m) => { if (m && m.__id != null) ids.add(String(m.__id)) })
    const extra = (local || []).filter((m) => m && m.__id != null && !ids.has(String(m.__id)))
    return extra.length ? rest.concat(extra) : rest
  }

  // 2026-12-02（与后端核对后确认）：WS 事件里的 `thread_id` 是后端**内部 int 自增主键**
  // （`publish_message(thread_id=thread.pk)`），而 REST `/merchant/chats` 行的 `id` 是
  // `public_id`（UUID）—— 两者不同源，之前用 `c.id === thread_id` 比对永远匹配不上，
  // `message` 事件全部落到 refreshChatFromRest 兜底（功能对但「实时插气泡」没生效）。
  // 后端在 `chat.message` / `chat.removal` 额外下发 `thread_public_id`（UUID）；
  // 这里优先用它，`thread_id` 仅作为旧服务端兜底（兼容）。
  function wsThreadKeyOf(payload) {
    if (!payload) return ''
    const direct = payload.thread_public_id || payload.threadPublicId
    if (direct) return String(direct)
    const nested = payload.payload && (payload.payload.thread_public_id || payload.payload.threadPublicId)
    if (nested) return String(nested)
    return payload.thread_id == null ? '' : String(payload.thread_id)
  }

  // S-32/S-33：后端删除推送（Crisp 删整个对话 / 删单条消息 / 只删一张图）。
  // payload = {type:'removed', event:'conversation:removed'|'message:removed',
  //            thread:'merchant'|'support', thread_id, thread_public_id,
  //            payload:{message_id, image_index}}。
  // 先用 thread_public_id 定位会话（正打开的直接走「已结束」），再统一走一次 REST 差集：
  // 会话/消息/图片的删除逻辑只有一份，不在这里另写实现，避免实时与轮询两条路径分叉。
  function applyWsRemoval(payload) {
    const event = String((payload && payload.event) || '')
    const convId = wsThreadKeyOf(payload)
    if (event === 'conversation:removed' && convId) {
      let openId = ''
      try {
        openId = activeConversation >= 0 && conversations[activeConversation]
          ? String(conversations[activeConversation].id)
          : ''
      } catch { /* base 脚本尚未就绪 */ }
      if (openId && openId === convId) {
        handleConversationRemoved(convId)
        render()
      }
    }
    refreshChatFromRest({ render: routeIsChat() })
  }

  function wsTargetOf(thread, threadId) {
    if (thread === 'support') return { service: true, conv: null }
    let list
    try {
      list = Array.isArray(conversations) ? conversations : null
    } catch {
      return null
    }
    if (!list) return null
    let idx = list.findIndex((c) => c && c.chatKind === 'THREAD' && String(c.id) === String(threadId))
    if (idx < 0) idx = list.findIndex((c) => c && String(c.id) === String(threadId))
    if (idx < 0) return null
    return { service: false, conv: list[idx], index: idx }
  }

  function chatOpenForWs(target) {
    if (!routeIsChat()) return false
    const shell = document.querySelector('.chat-shell')
    if (shell && shell.dataset && shell.dataset.view && shell.dataset.view !== 'thread' && window.__FOLIO_DESKTOP__ !== true) {
      return false
    }
    if (target.service) return activeConversation === -1
    const opened = conversations[activeConversation]
    return Boolean(opened && String(opened.id) === String(target.conv.id))
  }

  function paintChatWsBadge() {
    let total
    try {
      total = window.FolioData.navUnreadCount()
      window.FolioData.counts.unread = total
    } catch {
      total = 0
    }
    paintNavBadge(9, total)
  }

  function paintChatListPane() {
    if (!routeIsChat()) return
    const pane = document.querySelector('.conversation-pane')
    if (!pane) return
    let count
    try {
      count = conversations.length + 1
    } catch {
      count = 0
    }
    pane.innerHTML = `<div class="conversation-head"><b>会话列表</b><span class="small">${count} 个会话</span></div>${chatConversationListHtml()}`
  }

  function appendWsBubble(target, tuple) {
    if (state.chatEntering === true) return
    const history = document.getElementById('chatHistory')
    if (!history || history.classList.contains('chat-history-loading')) return
    const key = `ws-${tuple.__id != null ? tuple.__id : Date.now()}`
    registerChatImages(key, chatImageListOf(tuple))
    tuple[5] = key
    const row = document.createElement('div')
    row.className = 'chat-message' + (tuple[0] === 'me' ? ' mine' : '')
    row.innerHTML = `<span class="chat-miniavatar">${chatPartyAvatarHtml(tuple[0] === 'me', target.service ? null : target.conv, target.service)}</span><div><div class="bubble">${chatMessageHtml(tuple)}</div><time>${esc(fmtHM(tuple[2]))}</time></div>`
    history.appendChild(row)
    history.dataset.lastMessageId = tuple.__id != null ? String(tuple.__id) : ''
    const atBottom = history.scrollHeight - history.scrollTop - history.clientHeight < 40
    if (atBottom) {
      history.scrollTop = history.scrollHeight
      hideChatNewMessagePill()
    } else {
      showChatNewMessagePill()
    }
  }

  function applyWsMessage(payload) {
    try {
      if (!payload) return
      // S-32/S-33（2026-12-02）：后端删除推送（Crisp 删整个对话 / 删单条消息 / 只删一张图）。
      // payload = {type:'removed', event:'conversation:removed'|'message:removed',
      //            thread:'merchant'|'support', thread_id, payload:{message_id, image_index}}。
      // 统一走一次 REST 差集（会话/消息/图片的删除逻辑只有一份），轮询照旧兜底；
      // 不在这里另写一套删除实现，避免实时与轮询两条路径行为分叉。
      if (payload.type === 'removed') {
        applyWsRemoval(payload)
        return
      }
      if (payload.type !== 'message') return
      const thread = payload.thread === 'merchant' ? 'merchant' : 'support'
      const raw = payload.message || {}
      if (wsMarkSeen(raw.id)) return
      const target = wsTargetOf(thread, wsThreadKeyOf(payload))
      if (!target) {
        // 新买家会话不在当前列表：静默 REST 补拉一次（不重置已打开的会话）。
        refreshChatFromRest({ render: routeIsChat() })
        return
      }
      const tuple = chatTupleFromRow(raw)
      // S-33：记下 WS 到达时间。轮询做「服务端少了哪些消息」的差集时，15s 内的实时
      // 消息不参与删除（REST 快照可能晚于推送落库，避免把刚收到的消息误删）。
      tuple.__wsAt = Date.now()
      const mine = tuple[0] === 'me'
      const open = chatOpenForWs(target)
      const list = target.service ? supportMessages : target.conv.messages
      // 自己刚发自 REST 的消息被 WS 回推：只补 id/seq，避免重复气泡。
      if (mine && wsPendingSelf.length) {
        const convKey = target.service ? String(state.supportConvId) : String(target.conv.id)
        const hit = wsPendingSelf.findIndex((p) => p.convId === convKey && p.text === tuple[1] && p.images === chatImageSignature(tuple))
        if (hit >= 0) {
          wsPendingSelf.splice(hit, 1)
          for (let i = list.length - 1; i >= 0; i -= 1) {
            if (list[i] && list[i][0] === 'me' && list[i].__id == null && String(list[i][1] || '') === tuple[1]) {
              list[i].__id = tuple.__id
              list[i].__seq = tuple.__seq
              break
            }
          }
          paintChatListPane()
          paintChatWsBadge()
          return
        }
      }
      insertWsMessage(list, tuple)
      if (target.service) {
        state.supportUnread = open ? 0 : num(state.supportUnread) + (mine ? 0 : 1)
      } else {
        target.conv.unread = open ? 0 : num(target.conv.unread) + (mine ? 0 : 1)
      }
      paintChatListPane()
      paintChatWsBadge()
      if (open) appendWsBubble(target, tuple)
    } catch (error) {
      console.warn('[folio] WS 消息处理失败（忽略）:', error && error.message)
    }
  }

  // 用最新 REST 列表重建静态稿会话数组，但保留已打开会话的消息正文与选中态，
  // 避免重连补拉 / 回前台刷新把用户正在看的会话重置成客服中心。
  function syncChatListsPreservingOpen() {
    const built = buildConversations()
    let list
    let supports
    try {
      list = Array.isArray(conversations) ? conversations : null
      supports = Array.isArray(supportMessages) ? supportMessages : null
    } catch {
      return
    }
    if (!list || !supports) return
    const oldMap = new Map()
    list.forEach((c) => oldMap.set(`${c.chatKind}:${c.id}`, c))
    const openId = activeConversation >= 0 && list[activeConversation] ? String(list[activeConversation].id) : ''
    built.convs.forEach((fresh) => {
      const old = oldMap.get(`${fresh.chatKind}:${fresh.id}`)
      if (!old) return
      // 只保留「当前打开会话」的正文（详情由 reloadOpenChatDetailQuietly 增量补拉）；
      // 其它会话的正文就是后端 last_message 的预览，必须跟着刷新，否则左侧列表
      // 永远停在用户上次点开时的旧文案（S-09 实测：列表不刷新）。
      if (String(fresh.id) === openId && old.messages && old.messages.length) fresh.messages = old.messages
      fresh.contextProduct = fresh.contextProduct || old.contextProduct || null
    })
    const supportOpen = routeIsChat() && activeConversation === -1
    if (openId) {
      const fresh = built.convs.find((c) => String(c.id) === openId)
      if (fresh) fresh.unread = 0
    }
    list.splice(0, list.length, ...built.convs)
    const nextSupport = supports.length > 1 ? supports.slice() : built.supportMsgs
    supports.splice(0, supports.length, ...nextSupport)
    const openIndex = openId ? list.findIndex((c) => String(c.id) === openId) : -1
    activeConversation = openIndex
    state.supportUnread = supportOpen ? 0 : built.supportUnread
  }

  async function reloadOpenChatDetailQuietly() {
    // S-32：「该会话已结束」空态下没有正在打开的会话，不预取任何正文。
    if (state.chatNoSelection === true) return false
    const service = activeConversation === -1
    const conv = service ? null : conversations[activeConversation]
    const convId = service ? state.supportConvId : (conv && conv.id)
    if (!convId) return false
    const isThread = Boolean(conv && conv.chatKind === 'THREAD')
    const path = isThread ? `/merchant/chats/${convId}/messages` : `/merchant/conversations/${convId}`
    let payload
    try {
      payload = await apiRequest(path)
    } catch (error) {
      // S-32：会话已不存在时后端给 404（THREAD_NOT_FOUND / CONVERSATION_NOT_FOUND），
      // 不是空数组。按「该会话已结束」处理，等下一次列表轮询把列表项也刷掉。
      if (error && error.status === 404) {
        handleConversationRemoved(convId)
        return true
      }
      console.warn('[folio] 会话详情补拉失败（忽略）:', error && error.message)
      return false
    }
    if (!payload) return false
    const rows = isThread ? (payload.messages || []) : ((payload.conversation || {}).messages || [])
    const fresh = rows.map((row) => chatTupleFromRow(row))
    // S-33（2026-12-02）：Crisp 里删掉单条消息 → 我方库物理删除 → 服务端不再下发。
    // 这里按「本地有、服务端没有」的 message id 做差集，直接从气泡区移除；
    // 移除后由 render 前后的 captureChatUi/restoreChatUi 保住滚动位置（不跳）。
    const local = conv ? conv.messages : supportMessages
    pruneDeletedChatMessages(local, fresh)
    // S-33 补充：Crisp 只删某条消息里的第 i 张图时消息 id 不变（后端移除 image_urls[i]），
    // 差集识别不到 —— 这里按服务端返回值刷新每条消息的图片数组，有变化就重渲染。
    const imagesChanged = syncChatMessageImages(local, fresh)
    if (!fresh.length) {
      // 服务端已经一条都不剩（整段被删）：本地也被 prune 清空，别再用旧数据盖回去。
      if (conv) conv.unread = 0
      return imagesChanged
    }
    if (conv) {
      conv.messages = mergeRestAndLocal(conv.messages, fresh)
      conv.unread = 0
      if (isThread && payload.thread) conv.contextProduct = payload.thread.context_product || conv.contextProduct || null
      state.threadLoadedFor = convId
    } else {
      supportMessages = mergeRestAndLocal(supportMessages, fresh)
      state.convLoaded[convId] = true
      if (activeConversation === -1) state.supportUnread = 0
    }
    return imagesChanged
  }

  // -------------------------------------------------------------------------
  // S-32 / S-33（迭代 07，2026-12-02）：Crisp 侧「删对话 / 删单条消息」的商家端联动
  //
  // 后端新增的 Crisp webhook 会把我方库里的对应记录**物理删除**（不留痕），
  // 所以本端只能靠「服务端少了什么」来同步。dev 环境 WS 没开，走 5s/10s 轮询 diff：
  //   · 会话：本地有、服务端没有的 id → 从列表移除；正打开该会话 → 提示「该会话已结束」
  //     并退回会话列表（选中态清空，不留空白页），未读角标随列表重算自动减少；
  //   · 消息：同上按 message id 差集移除气泡（见 pruneDeletedChatMessages）；
  //   · 幂等：同一会话只提示一次；比较基线每次轮询按当前状态重算，切换会话即重置。
  // -------------------------------------------------------------------------
  const chatEndedNotified = new Set()

  function conversationIdSet(rows) {
    const set = new Set()
    for (const row of rows || []) {
      if (row && row.id != null) set.add(String(row.id))
    }
    return set
  }

  // 本次轮询前后「会话/线程 id 集合」的差集 = 在 Crisp 里被删掉的会话。
  function droppedConversationIds(prevThreadIds, prevConvIds) {
    const dropped = new Set()
    const nextThreadIds = conversationIdSet(state.chatThreads)
    const nextConvIds = conversationIdSet(state.conversations)
    for (const id of prevThreadIds) if (!nextThreadIds.has(id)) dropped.add(id)
    for (const id of prevConvIds) if (!nextConvIds.has(id)) dropped.add(id)
    return dropped
  }

  // 消息差集：本地有、服务端没有的 message id 直接移除。
  // 刚通过 WS 推来的消息可能晚于本次 REST 快照落库，15s 内不参与删除（防误删实时消息）。
  function pruneDeletedChatMessages(list, fresh, windowMs = 15_000) {
    if (!Array.isArray(list) || !Array.isArray(fresh)) return 0
    const serverIds = new Set()
    fresh.forEach((m) => { if (m && m.__id != null) serverIds.add(String(m.__id)) })
    const now = Date.now()
    let removed = 0
    for (let i = list.length - 1; i >= 0; i -= 1) {
      const m = list[i]
      if (!m || m.__id == null) continue
      if (serverIds.has(String(m.__id))) continue
      if (m.__wsAt && now - m.__wsAt < windowMs) continue
      list.splice(i, 1)
      removed += 1
    }
    return removed
  }

  // 图片差集（Crisp 只删某条消息的第 i 张图）：消息 id 不变，只把该消息的图片数组
  // 按服务端最新值重写。返回是否有变化（有变化要重渲染，否则签名不变会被跳过）。
  function syncChatMessageImages(list, fresh) {
    if (!Array.isArray(list) || !Array.isArray(fresh)) return false
    const byId = new Map()
    fresh.forEach((m) => { if (m && m.__id != null) byId.set(String(m.__id), m) })
    let changed = false
    for (const m of list) {
      if (!m || m.__id == null) continue
      const next = byId.get(String(m.__id))
      if (!next) continue
      const before = chatImageListOf(m)
      const after = chatImageListOf(next)
      if (before.length === after.length && before.every((url, i) => url === after[i])) continue
      m[3] = next[3] || ''
      m[4] = Array.isArray(next[4]) ? next[4].slice() : after
      m.__wsAt = 0
      changed = true
    }
    return changed
  }

  // 当前打开的会话被删：提示一次「该会话已结束」，清掉选中态回到会话列表。
  // 不保留任何该会话的本地状态（草稿/待发图片/已加载标记），避免发给不存在的会话。
  function handleConversationRemoved(convId) {
    const id = String(convId || '')
    if (!id || chatEndedNotified.has(id)) return
    chatEndedNotified.add(id)
    delete state.convLoaded[id]
    if (String(state.threadLoadedFor) === id) state.threadLoadedFor = ''
    state.chatThreadWanted = false
    state.chatDrafts = []
    chatDraftText = ''
    hideChatNewMessagePill()
    activeConversation = -1
    // 聊天区切到「该会话已结束」空态（不留空白页，也不自动切到别的会话），列表照常可点。
    state.chatNoSelection = true
    if (typeof toast === 'function') toast('该会话已结束', 'info')
  }

  // 渲染签名：轮询回来若列表 / 未读 / 当前会话正文都没变，就不整页 render
  // （render 会重建输入框，中文输入法组词中途被打断；也避免 10s 一次的闪动）。
  function chatRenderSignature() {
    const sig = []
    try {
      for (const c of state.conversations || []) {
        sig.push(`c${c.id}|${c.unread}|${c.kind || ''}|${c.last_message || ''}|${c.last_message_at || ''}`)
      }
      for (const t of state.chatThreads || []) {
        sig.push(`t${t.id}|${t.merchant_unread}|${t.last_message || ''}|${t.last_message_at || ''}`)
      }
      const conv = activeConversation === -1 ? null : conversations[activeConversation]
      const msgs = conv ? conv.messages : supportMessages
      const body = (msgs || []).filter(chatMessageHasBody)
      const last = body.length ? body[body.length - 1] : null
      sig.push(`open=${activeConversation}|n=${body.length}|last=${last ? (last.__id != null ? last.__id : String(last[1] || '')) : ''}`)
    } catch {
      /* 静态稿 base 脚本尚未就绪 */
    }
    return sig.join('\n')
  }

  function refreshChatFromRest(options = {}) {
    return refreshChatFromRestInner(options)
  }

  async function refreshChatFromRestInner(options = {}) {
    // 进入消息中心的骨架重拉期间让位给 refreshRouteData(9)，避免两路数据互相覆盖。
    if (state.chatEntering === true) return
    const before = chatRenderSignature()
    // S-32：轮询前的会话 id 基线（差集 = 在 Crisp 里被删掉的会话）。
    const prevThreadIds = conversationIdSet(state.chatThreads)
    const prevConvIds = conversationIdSet(state.conversations)
    const openConvId = activeConversation >= 0 && conversations[activeConversation]
      ? String(conversations[activeConversation].id)
      : ''
    try {
      const [convPayload, threadsPayload] = await Promise.all([
        safe(apiRequest(`/merchant/conversations?${pageQuery(30)}`), null),
        safe(apiRequest('/merchant/chats'), null),
      ])
      if (convPayload) {
        state.conversations = convPayload.items || []
        state.supportUnreadApi = convPayload.support_unread == null ? null : num(convPayload.support_unread)
      }
      if (threadsPayload) state.chatThreads = threadsPayload.items || []
      if (convPayload || threadsPayload) {
        // S-32：正打开的会话被删 → 先提示并清选中态，再按服务端列表重建（该项自然消失）。
        const dropped = droppedConversationIds(prevThreadIds, prevConvIds)
        if (openConvId && dropped.has(openConvId)) handleConversationRemoved(openConvId)
        syncChatListsPreservingOpen()
      }
    } catch (error) {
      console.warn('[folio] 聊天 REST 补拉失败（忽略）:', error && error.message)
    }
    if (routeIsChat()) {
      const detailChanged = await reloadOpenChatDetailQuietly()
      // 左侧列表的最后一条 / 未读徽标即使不整页重绘也要同步（局部重绘会话列表）。
      if (chatFallbackTimer) paintChatListPane()
      // detailChanged：图片数组被删过（消息 id 不变）或会话已 404 —— 签名看不出来，必须重绘。
      if (options.render !== false && (detailChanged || chatRenderSignature() !== before)) render()
    }
    paintChatWsBadge()
  }

  function startChatFallbackPolling() {
    if (chatFallbackTimer) return
    chatFallbackTimer = window.setInterval(() => {
      if (document.hidden) return
      refreshChatFromRest({ render: routeIsChat() })
    }, 10_000)
    refreshChatFromRest({ render: routeIsChat() })
  }

  function stopChatFallbackPolling() {
    if (!chatFallbackTimer) return
    window.clearInterval(chatFallbackTimer)
    chatFallbackTimer = null
  }

  // 在消息中心且实时通道未 open → 跑 10s 轮询；其余情况一律停。
  function syncChatFallbackPolling() {
    if (routeIsChat() && chatWsLive !== true) startChatFallbackPolling()
    else stopChatFallbackPolling()
  }

  function handleChatWsStatus(update) {
    const status = update && update.status
    if (!status) return
    chatWsLive = status === 'open'
    syncChatFallbackPolling()
  }

  // 2026-12-03（用户明确要求）：进入/退出兜底轮询、断线重连**全程零提示**——
  // 不弹 toast / 不改标题 / 不加横幅，用户完全无感；只保留内部重试逻辑。
  // 唯一还会提示的是会话失效（auth-expired），那是真实状态，不属于兜底。
  function notifyChatWs(kind) {
    if (typeof window.toast !== 'function') return
    if (kind === 'auth-expired') window.toast('登录状态已失效，请重新登录', 'danger')
  }

  window.jyChatSocketBridge = {
    apply: applyWsMessage,
    refresh: () => refreshChatFromRest({ render: routeIsChat() }),
    status: handleChatWsStatus,
    notify: notifyChatWs,
    currentThread: chatWsThread,
  }

  // 把 installDoc05 作用域内的降级轮询接到模块级路由守卫上（见 syncChatSocketRoute）。
  chatFallbackSyncHook = function (onChat) {
    if (onChat) syncChatFallbackPolling()
    else stopChatFallbackPolling()
  }


  sendChat = async function () {
    // fix6：整段发送锁定 —— 点击后直到消息真正发出去（或失败/超时）期间，
    // 按钮为「发送中…」禁用态，不允许重复点击（纯文本同样锁定）。
    if (state.chatSending) {
      toast('正在发送，请稍候', 'info')
      return
    }
    const input = document.getElementById('chatInput')
    const text = input ? input.value.trim() : ''
    const ready = state.chatDrafts.filter((d) => d.url && !d.busy)
    const busy = state.chatDrafts.some((d) => d.busy)
    const urls = ready.map((d) => d.url).slice(0, CHAT_MAX_IMAGES)
    if (!text && !urls.length) {
      toast('请输入消息内容或添加图片', 'info')
      return
    }
    // fix6：上传中与投递中都不允许发送 —— 多图全部 done 才允许点发送。
    if (busy) {
      toast('图片还在上传，请稍后再发送', 'info')
      return
    }
    const service = activeConversation === -1
    const conv = service ? null : conversations[activeConversation]
    const convId = conv ? conv.id : state.supportConvId
    if (!convId) { toast('会话尚未就绪，请稍后再试', 'danger'); return }
    const isThread = Boolean(conv && conv.chatKind === 'THREAD')
    const now = platformNowText()
    setChatSendBusy(true)
    try {
      let message
      let payload
      try {
        payload = isThread
          ? await merchantWrite(`/merchant/chats/${convId}/messages`, { body: text, image_url: urls[0] || '', image_urls: urls }, 'POST', CHAT_SEND_TIMEOUT_MS)
          : await merchantWrite(`/merchant/conversations/${convId}/messages`, { text, image_url: urls[0] || '', image_urls: urls }, 'POST', CHAT_SEND_TIMEOUT_MS)
      } catch (error) {
        // 2026-12-03（用户实测）：客服会话在 Crisp 里被删过之后，后端会重建一条新的
        // （public_id 变了），前端手里的 id 就成了历史值 → 接口 404
        // CONVERSATION_NOT_FOUND（「会话不存在或不属于当前店铺」）。
        // 这里静默重拉一次会话列表拿最新 id 再发一次，用户不需要知道中间发生了什么；
        // 买家会话（THREAD）不存在就是真没了，不重试、照常报错。
        if (isThread || !error || error.status !== 404) throw error
        const freshId = await refreshSupportConversationId()
        if (!freshId || freshId === convId) throw error
        payload = await merchantWrite(`/merchant/conversations/${freshId}/messages`, { text, image_url: urls[0] || '', image_urls: urls }, 'POST', CHAT_SEND_TIMEOUT_MS)
      }
      if (isThread) {
        const sent = (payload && payload.message) || {}
        message = ['me', sent.body || text, now, urls[0] || sent.image_url || '', urls.length ? urls : (sent.image_url ? [sent.image_url] : [])]
        if (conv && payload && payload.thread && payload.thread.context_product) conv.contextProduct = payload.thread.context_product
      } else {
        // 平台客服会话：文字 + 图片一起发（后端未支持 image_url 时自动忽略，不阻塞文字）。
        message = ['me', (payload && payload.message && payload.message.text) || text, now, urls[0] || '', urls]
      }
      if (conv) conv.messages.push(message)
      else supportMessages.push(message)
      // S-09：记下「自己刚发出」的签名，WS 回推同一条时只补 id/seq，不重复追加气泡。
      noteSelfSent(convId, message)
      state.chatDrafts = []
      // 只有【发送】成功后才清空输入框与待发图片；渲染阶段草稿由 captureChatUi 保护，
      // 这里必须先清空（含影子副本），否则会被「草稿恢复」原样写回去。
      clearChatDraft()
      scrollChatToBottomNext()
      // 先解锁再渲染：composer 重绘时才会是可点的「发送消息」态。
      setChatSendBusy(false)
      render()
      const history = document.getElementById('chatHistory')
      if (history) history.scrollTop = history.scrollHeight
      const next = document.getElementById('chatInput')
      if (next) next.focus()
    } catch (error) {
      // fix6：超时/失败保留输入框与待发图片（重试入口 = 直接再点一次发送）。
      toast(isTimeoutError(error) ? '发送超时，请重试' : ((error && error.message) || '发送失败'), 'danger')
    } finally {
      setChatSendBusy(false)
    }
  }

  // 已读/会话详情懒加载后，消息里的图片列表需要重建（render 时已重建）。
  // ---------- S2-15：统一空态（经营看板除外） ----------
  window.clearFilters = function () {
    if (current === 1) { search = ''; category = '全部品类'; shopProductPage = 1 }
    if (current === 2) { search = ''; category = '全部品类'; listingPage = 1 }
    if (current === 3) { queryOrder = ''; orderFilter = '全部订单'; orderFrom = ''; orderTo = ''; window.ordersPageNo = 1 }
    if (current === 5) { merchantWalletType = '全部类型'; merchantWalletPage = 1 }
    if (current === 7) { afterFilter = '全部售后' }
    if (current === 10) { noticeType = '全部通知' }
    render()
  }

  function pageIsLoading() {
    if (current === 2) return Boolean(state.catalogPage.loading)
    if (current === 1) return Boolean(state.listingsPage.loading)
    if (current === 3) return Boolean(state.ordersPage.loading)
    if (current === 5) return Boolean(state.entriesPage.loading)
    return false
  }

  // 切 tab 重新拉数时只显示一条「细进度条」，旧列表留在原地（不闪空）。
  function syncRouteLoadingBar() {
    const on = pageIsLoading() ? '1' : '0'
    if (document.documentElement.dataset.pageLoading !== on) {
      document.documentElement.dataset.pageLoading = on
    }
  }

  function polishEmptyStates() {
    // 经营看板保留 0 值展示，不做空态替换。
    if (current === 0 || pageIsLoading()) return
    const app = document.getElementById('app')
    if (!app) return
    app.querySelectorAll('.empty-state').forEach((node) => {
      const raw = String(node.textContent || '').trim()
      if (!raw) return
      // 加载中 / 加载失败是独立状态，不落到空态上。
      if (/加载中|加载失败|正在加载|读取中/.test(raw)) return
      const filtered = /没有符合条件|暂无符合条件|没有匹配|无匹配|暂无匹配/.test(raw)
      const text = filtered ? '没有符合条件的数据' : raw.split('\n')[0].replace(/<[^>]*>/g, '').trim()
      node.classList.add('jy-empty-host')
      node.innerHTML = window.emptyState({
        kind: filtered ? 'filtered' : 'empty',
        text: text.length > 40 ? `${text.slice(0, 40)}…` : text,
        action: filtered ? { label: '清除筛选', onclick: 'clearFilters()' } : null,
      })
    })
  }

  // ---------- 左侧导航切页重新拉数（2026-12-01 用户实测：切 tab 后还是旧数据） ----------
  // 规则（本轮用户拍板：取消"30s 内切回复用缓存"）：
  //   · **每次切到不同 tab 都重新拉该页数据**（订单/钱包/售后/消息/看板/店铺商品/商品池/保证金/活动/通知）；
  //   · 同一页面内重复点当前 tab 不刷（下面 target === prev 直接返回）；
  //   · 刷新时不清空 items，只置 loading + 顶部细进度条，旧列表留在原地（不闪空）。
  //   —— 「30s 缓存」会把管理端刚改过的订单时间/物流进度吞掉，已彻底移除。

  // 2026-12-05（手机实测「切模块后数据和状态没刷新，解封后仍提示封店」）：模块数据之外，
  // 切模块时把店铺状态一起重拉——与本模块数据并行，状态真的变了（封店/解封/店名/头像）
  // 才补渲染一次，避免每次切页都多渲染一遍把刚点进去的输入框焦点冲掉。
  // 看板（0）自己的 overview 就带 merchant，走原路径不重复请求。
  async function refreshRouteData(route) {
    if (route === 0) return refreshRouteDataInner(route)
    const before = merchantStateSignature()
    const [, refreshed] = await Promise.all([refreshRouteDataInner(route), refreshMerchantState()])
    if (refreshed && merchantStateSignature() !== before) render()
  }

  async function refreshRouteDataInner(route) {
    if (route === 3) {
      state.ordersPage.stale = true
      await loadOrdersPage({
        page: window.ordersPageNo,
        q: queryOrder,
        status: orderFilter,
        start: orderFrom,
        end: orderTo,
      })
      return
    }
    if (route === 5) {
      state.entriesPage.stale = true
      await Promise.all([
        refreshWallet(),
        // 提现申请记录 / 资金明细里的提现行状态也来自服务端：不重拉会一直停在
        // 进入商家端时的快照（余额与明细已刷新，提现记录却不动 = 用户看到的
        // 「钱包没刷新」）。
        refreshWithdrawals(),
        loadEntriesPage({
          page: merchantWalletPage,
          kindLabel: merchantWalletType,
        }),
      ])
      render()
      return
    }
    if (route === 1) {
      state.listingsPage.stale = true
      await Promise.all([
        loadListingsPage({ page: shopProductPage, q: search, category }),
        refreshListedCategories(),
      ])
      // S-28：当前筛选的品类若已全部下架（不在集合里），回落【全部品类】并重查一次。
      if (category !== '全部品类' && !listedCategories.includes(category)) {
        category = '全部品类'
        shopProductPage = 1
        await loadListingsPage({ page: 1, q: search, category: '全部品类' })
      }
      render()
      return
    }
    if (route === 2) {
      state.catalogPage.stale = true
      await loadCatalogPage({ page: listingPage, q: search, category })
      return
    }
    if (route === 4) {
      const o = orders[selected]
      if (!o) return
      await loadOrderDetail(o[0], { force: true })
      render()
      return
    }
    if (route === 6) {
      const payload = await safe(apiRequest(`/merchant/deposit?${pageQuery(50)}`), null)
      if (payload) {
        state.deposit = payload.deposit
        state.depositItems = payload.items || []
      }
      populateGlobals()
      render()
      return
    }
    if (route === 7) {
      await window.reloadAfterSales()
      return
    }
    if (route === 8) {
      const payload = await safe(apiRequest(`/merchant/activities?${pageQuery(50)}`), null)
      if (payload) state.activities = payload.items || []
      populateGlobals()
      // 活动页的筛选是纯 UI 态，重拉后回到「全部」，避免停在一个已无数据的分类上。
      activityCategory = '全部'
      render()
      return
    }
    if (route === 9) {
      const [conversationsPayload, threadsPayload] = await Promise.all([
        safe(apiRequest(`/merchant/conversations?${pageQuery(30)}`), null),
        safe(apiRequest('/merchant/chats'), null),
      ])
      if (conversationsPayload) {
        state.conversations = conversationsPayload.items || []
        state.supportUnreadApi = conversationsPayload.support_unread == null ? null : num(conversationsPayload.support_unread)
      }
      if (threadsPayload) state.chatThreads = threadsPayload.items || []
      // 会话正文按会话懒加载：切回消息中心时清掉「已加载」标记，重新拉一次最新消息。
      state.convLoaded = {}
      state.threadLoadedFor = ''
      populateGlobals()
      // fix6：数据就绪后再撤 loading 骨架并一次性渲染真实内容（聊天框不再闪动）。
      state.chatEntering = false
      render()
      return
    }
    if (route === 10) {
      // 2026-12-02：切回通知中心按当前 tab 重新拉（原来只拉 ALL 且不更新 counts）。
      const noticeState = NOTICE_STATE_OF_TAB[noticeType] || 'ALL'
      const payload = await safe(apiRequest(`/merchant/notifications?state=${noticeState}&${pageQuery(50)}`), null)
      if (payload) applyNotifications(payload)
      populateGlobals()
      render()
      return
    }
    // 0 = 经营看板：概览 + 钱包余额（侧栏徽标/统计卡都从这里来）。
    const [overview, wallet] = await Promise.all([
      safe(fetchOverview('week'), null),
      safe(apiRequest('/merchant/wallet'), null),
    ])
    if (overview) {
      state.overview = overview
      state.charts.week = overview.charts
      state.merchant = overview.merchant
    }
    if (wallet) state.wallet = wallet
    populateGlobals()
    render()
  }

  const navGoInner = go
  // fix6（2026-12-01 用户再报「切 tab 后还是没刷新」）：每次切到**不同 tab** 时，
  // 该页查询状态（页码/筛选词/日期）全部重置回默认再拉数——钱包管理把资金明细切到
  // 第 2 页后切走再切回，必须回第 1 页/默认筛选，否则用户感知就是「没刷新」。
  // 同 tab 重复点击不刷的规则保留（target === prev 直接返回）。
  // 手机壳返回键回栈恢复视图（restoreView）时不清，由 __JOYBUY_RESTORE_VIEW__ 标记门控。
  function resetRouteQueryState(target) {
    if (window.__JOYBUY_RESTORE_VIEW__) return
    if (target === 1) { search = ''; category = '全部品类'; shopProductPage = 1 }
    if (target === 2) { search = ''; category = '全部品类'; listingPage = 1 }
    if (target === 3) { queryOrder = ''; orderFilter = '全部订单'; orderFrom = ''; orderTo = ''; window.ordersPageNo = 1; state.openOrderItems.clear() }
    if (target === 5) { merchantWalletType = '全部类型'; merchantWalletPage = 1; state.openEntries.clear() }
    if (target === 7) { afterFilter = '全部售后' }
    if (target === 10) { noticeType = '全部通知' }
  }
  go = function (route) {
    const prev = current
    const target = Number(route)
    const switching = Number.isFinite(target) && target !== Number(prev)
    // batch4：切页即复位「打开会话」意图；进入消息中心先按列表态判断，点会话再置 true。
    if (switching) state.chatThreadWanted = false
    // 进入消息中心：重拉期间右侧聊天区显示 loading 骨架（fix6 聊天框闪动修复）。
    if (switching && target === 9) state.chatEntering = true
    if (switching) resetRouteQueryState(target)
    navGoInner(route)
    // S-09：进入消息中心建连、离开断开（幂等，实际以 render 收尾的 sync 为准）。
    syncChatSocketRoute()
    // 同一页面重复点当前 tab 不刷。
    if (!switching) return
    // 进入消息中心：首帧贴底（打开会话要停在最新消息）。
    if (target === 9) scrollChatToBottomNext()
    state.pageLoadedAt[target] = Date.now()
    Promise.resolve(refreshRouteData(target)).catch((error) => {
      if (target === 9) state.chatEntering = false // 骨架兜底撤离，别把页面卡在 loading
      console.warn('[folio] 切页刷新失败:', error && error.message)
    })
  }
  // 首屏数据已由 bootEngine 的 fetchAll 拉过，记一次时间戳。
  state.pageLoadedAt[current] = Date.now()

  // ---------- render 收尾：详情预取 / 品牌同步 / 空态统一 ----------
  const doc05InnerRender = render
  render = function () {
    // 消息中心：先记快照，再渲染，最后恢复滚动位置与草稿（见 captureChatUi）。
    const chatSnap = captureChatUi()
    doc05InnerRender()
    restoreChatUi(chatSnap)
    if (current === 4) {
      const o = orders[selected]
      if (o && !state.orderDetails[o[0]] && !state.orderDetailLoading[o[0]] && !state.orderDetailError[o[0]]) {
        loadOrderDetail(o[0])
      }
    }
    syncBrandShopName()
    if (!desktop) syncMobileHeaderIdentity()
    polishEmptyStates()
    syncRouteLoadingBar()
    // S-09：渲染收尾统一校验实时通道（进入消息中心连接 / 离开断开）。
    syncChatSocketRoute()
  }
}

let pendingAvatarFile = null

// ---------------------------------------------------------------------------
// 空态 / 引导（登录表单已移除：商家端无登录页，未登录一律回商城 storefrontUrl()）
// ---------------------------------------------------------------------------
export async function logoutRequest() {
  try {
    await merchantWrite('/merchant/logout', {}, 'POST')
  } catch (error) {
    console.warn('[folio] 登出请求失败（忽略）:', error && error.message)
  }
}

// ---------------------------------------------------------------------------
// 全局 loading 遮罩（切语言专用，2026-12-01）
//
// 用户实测：右上角从中文切英文时，页面文案先变英文、商品名过一会儿才变，
// 露出「半中文半英文」的中间态。这里把切语言做成一个原子动作：
//   ① 先盖一层不透明遮罩（此时页面还完全是旧语言）；
//   ② 在遮罩后面切 i18n + 重新拉取所有含服务端文案的数据；
//   ③ 拿到数据后一次性渲染，再撤掉遮罩；
//   ④ 任一步失败 → 语言回滚到切换前 + 重拉原语言数据 + 提示。
// ---------------------------------------------------------------------------
function ensureGlobalLoading() {
  let el = document.getElementById('jyGlobalLoading')
  if (!el) {
    el = document.createElement('div')
    el.id = 'jyGlobalLoading'
    el.className = 'jy-global-loading'
    el.setAttribute('role', 'status')
    el.setAttribute('aria-live', 'polite')
    el.setAttribute('aria-hidden', 'true')
    el.dataset.active = '0'
    el.innerHTML = '<span class="jy-global-loading-box"><span class="jy-global-loading-spinner" aria-hidden="true"></span><span class="jy-global-loading-text"></span></span>'
    document.body.appendChild(el)
  }
  return el
}

export function setGlobalLoading(active, text) {
  const el = ensureGlobalLoading()
  const label = el.querySelector('.jy-global-loading-text')
  if (label && text != null) label.textContent = text
  el.dataset.active = active ? '1' : '0'
  el.setAttribute('aria-hidden', active ? 'false' : 'true')
  document.documentElement.dataset.globalLoading = active ? '1' : '0'
}

// 让遮罩先上屏（两个 rAF 保证这一帧已经绘制），再开始切换。
function nextPaint() {
  return new Promise((resolve) => {
    if (typeof requestAnimationFrame !== 'function') { setTimeout(resolve, 0); return }
    requestAnimationFrame(() => requestAnimationFrame(() => resolve()))
  })
}

// 重拉「所有含服务端文案」的数据（商品名/售后/消息/钱包…），再整页重绘一次。
async function reloadDataForLocale() {
  await fetchAll()
  // 详情/会话缓存里的文案也是服务端按 locale 返回的，必须失效重拉。
  state.orderDetails = {}
  state.orderDetailFetchedAt = {}
  state.orderDetailError = {}
  state.convLoaded = {}
  state.threadLoadedFor = ''
  state.reviewDetailLoaded = {}
  // 品类名（筛选按钮 / 下拉选项）也是服务端按 locale 返回的，同样要重拉：
  // 类别缓存清空 + 上架中心按钮同步 + 本店在售品类集合重算。
  state.categories = []
  await syncPlatformCategories()
  await refreshListedCategories()
  // 旧语言的筛选值在新语言的卡片里匹配不到（base-3 用卡片品类名比较）→ 回到【全部品类】。
  category = '全部品类'
  populateGlobals()
  rebuildProducts()
  warmCatalogSpecCounts(state.catalogPage.items)
  render()
}

// 切语言（由 merchant-desktop.js / merchant-mobile.js 的语言菜单调用）。
// 返回 true = 已切换成功；false = 失败并已回滚。
export async function switchLanguage(option) {
  const i18n = window.__MERCHANT_I18N__
  if (!i18n || typeof i18n.setLang !== 'function') return false
  const next = option === 'English' ? 'en' : 'zh'
  const currentLang = typeof i18n.getLang === 'function' ? i18n.getLang() : 'zh'
  if (currentLang === next) {
    // 已经是目标语言：只需同步标签，不重拉数据。
    i18n.setLang(option)
    return true
  }
  const prevOption = currentLang === 'en' ? 'English' : '简体中文'
  setGlobalLoading(true, next === 'en' ? 'Switching language…' : '正在切换语言…')
  await nextPaint()
  try {
    // 遮罩已经盖住整页：这里改文案不会被用户看到中间态。
    i18n.setLang(option)
    await reloadDataForLocale()
    if (typeof i18n.localize === 'function') i18n.localize(document.body)
    setGlobalLoading(false)
    return true
  } catch (error) {
    console.warn('[folio] 语言切换失败，回滚:', error && error.message)
    try { i18n.setLang(prevOption) } catch { /* ignore */ }
    try { await reloadDataForLocale() } catch { /* 回滚重拉失败时至少语言已还原 */ }
    setGlobalLoading(false)
    toast(next === 'en' ? 'Language switch failed, please try again.' : '语言切换失败，请稍后重试', 'danger')
    return false
  }
}

// ---------------------------------------------------------------------------
// 侧栏徽标轮询（2026-12-01 用户实测：不点订单管理/不刷新，右侧数量一直不变）
// 规则：
//   · 页面可见时每 45s 拉一次计数（订单待发货数 + 未读会话数）；
//   · document.hidden 时暂停，恢复可见立即拉一次；
//   · 只改徽标文本（数字变化时轻微高亮），绝不整页重渲染 —— 不打断用户输入。
// ---------------------------------------------------------------------------
const NAV_POLL_MS = 45_000
let navPollTimer = null
let navPollBusy = false

function navButtonOf(route) {
  const nav = document.getElementById('nav')
  if (!nav) return null
  // data-route 是 base-2 render 写入的稳定选择器（不靠文案/onclick 字符串匹配）；
  // 老 DOM（未重渲染）回退到 onclick 选择器。
  return nav.querySelector(`button[data-route="${route}"]`) || nav.querySelector(`button[onclick="go(${route})"]`)
}

function paintNavBadge(route, value) {
  const button = navButtonOf(route)
  if (!button) return
  const count = num(value)
  const existing = button.querySelector('.navbadge')
  if (count <= 0) {
    if (existing) existing.remove()
    return
  }
  const badge = existing || (() => {
    const node = document.createElement('span')
    node.className = 'navbadge'
    button.appendChild(node)
    return node
  })()
  const text = String(count)
  if (badge.textContent === text) return
  badge.textContent = text
  // 轻微高亮：只动这一个节点的 class，不做整页重渲染。
  badge.classList.remove('is-bump')
  void badge.offsetWidth
  badge.classList.add('is-bump')
}

function unreadTotalOf(conversationsPayload, threadsPayload) {
  const items = (conversationsPayload && conversationsPayload.items) || []
  const support = conversationsPayload && conversationsPayload.support_unread != null
    ? num(conversationsPayload.support_unread)
    : items.filter((c) => c.kind === 'PLATFORM_SUPPORT')
      .reduce((sum, c) => sum + num(c.unread == null ? c.merchant_unread : c.unread), 0)
  const buyers = items.filter((c) => c.kind !== 'PLATFORM_SUPPORT')
    .reduce((sum, c) => sum + num(c.unread), 0)
  const threads = ((threadsPayload && threadsPayload.items) || [])
    .reduce((sum, t) => sum + num(t.merchant_unread == null ? t.unread : t.merchant_unread), 0)
  return support + buyers + threads
}

export function pollNavCounts() {
  return pollNavCountsInner()
}

async function pollNavCountsInner() {
  if (navPollBusy || document.hidden) return
  navPollBusy = true
  try {
    // 注意：变量名不能叫 orders —— 那会遮蔽全局的订单数组（orders[selected]）。
    // S-09：WS 已连接时未读由推送维护，这里只保留订单计数，避免双通道浪费。
    const skipChatPoll = chatWsLive === true
    const [ordersPayload, conversationsPayload, threadsPayload] = await Promise.all([
      // 1 条足够：只需要 counts 聚合，不替换正在展示的列表。
      safe(apiRequest('/merchant/orders?page=1&page_size=1'), null),
      skipChatPoll ? null : safe(apiRequest(`/merchant/conversations?${pageQuery(30)}`), null),
      skipChatPoll ? null : safe(apiRequest('/merchant/chats'), null),
    ])
    if (ordersPayload && ordersPayload.counts) {
      state.ordersPage.counts = ordersPayload.counts
      window.FolioData.counts.pending = num(ordersPayload.counts.PENDING)
    }
    paintNavBadge(3, (state.ordersPage.counts || {}).PENDING)
    // 详情页：静默重拉当前单，物流节点由管理端推进 —— 商家端停留不刷新也不能看旧节点。
    if (current === 4) {
      const o = orders[selected]
      if (o && o[0]) await loadOrderDetail(o[0], { force: true })
    }
    // 消息中心当前页自己维护未读（打开会话会清零），轮询时让位给页面。
    if (conversationsPayload && current !== 9) {
      state.supportUnreadApi = conversationsPayload.support_unread == null
        ? null
        : num(conversationsPayload.support_unread)
      paintNavBadge(9, unreadTotalOf(conversationsPayload, threadsPayload))
    }
  } catch (error) {
    console.warn('[folio] 侧栏计数轮询失败（忽略）:', error && error.message)
  } finally {
    navPollBusy = false
  }
}

export function startNavCountPolling() {
  if (navPollTimer) return
  navPollTimer = window.setInterval(() => { pollNavCounts() }, NAV_POLL_MS)
  document.addEventListener('visibilitychange', () => {
    // 恢复可见立即拉一次（隐藏期间 setInterval 也会被浏览器降频/暂停）。
    if (!document.hidden) pollNavCounts()
  })
}

// ---------------------------------------------------------------------------
// batch4（2026-12-03 用户拍板）：通知未读全站轻量轮询。
//
// 现状：只有点进【平台通知中心】/切 tab 才拉 counts，顶部角标有数字、tab 没有；
// 停在任意其它页面时角标也不会变。这里每 20s 只拉一次通知列表的 counts
// （page_size=1，不替换列表、不整页重绘），就地刷新：
//   · 通知中心三个 tab 的数量徽标；
//   · 桌面左侧导航【平台通知中心】的 .navbadge（与订单管理/消息中心同款）；
//   · 顶栏【平台通知】红标（桌面壳 count 徽标 / 手机壳「」●」）；
//   · 手机底部模块【平台通知】徽标。
// document.hidden 时暂停，恢复可见立即补一次。稳态新增约 1 req/20s = 0.05 QPS，
// 与消息中心 10s 轮询（仅在该页且 WS 未连时运行，2 req/10s）不重叠放大。
// ---------------------------------------------------------------------------
const NOTICE_POLL_MS = 20_000
let noticePollTimer = null
let noticePollBusy = false

const NOTICE_TAB_LABELS = {
  ALL: ['全部通知', 'All'],
  READ: ['已读', 'Read'],
  UNREAD: ['未读', 'Unread'],
}

function noticeTabKeyOf(button) {
  const label = String(
    (button.querySelector('.notice-tab-count') ? button.childNodes[0] : button).textContent || '',
  ).trim().toLowerCase()
  if (!label) return ''
  for (const [key, labels] of Object.entries(NOTICE_TAB_LABELS)) {
    if (labels.some((text) => text.toLowerCase() === label || label.startsWith(text.toLowerCase()))) return key
  }
  return ''
}

function upsertNoticeTabBadge(button, count) {
  let badge = button.querySelector('.notice-tab-count')
  if (count == null) {
    if (badge) badge.remove()
    return
  }
  const hot = noticeTabKeyOf(button) === 'UNREAD' && count > 0
  if (!badge) {
    badge = document.createElement('span')
    badge.className = 'notice-tab-count'
    button.appendChild(badge)
  }
  badge.dataset.count = String(count)
  badge.textContent = String(count)
  badge.style.cssText = `margin-left:6px;min-width:18px;height:18px;line-height:18px;padding:0 5px;border-radius:9px;display:inline-block;font-size:11px;font-weight:600;text-align:center;${hot ? 'background:#df2636;color:#fff' : 'background:#eef0f3;color:#5b6472'}`
}

// 顶栏 / 手机模块 / 通知中心 tab 的数量就地刷新（不触发 render）。
function paintNoticeCounts() {
  const counts = state.noticeCounts || null
  if (!counts) return
  const unread = Math.max(0, num(counts.UNREAD))
  // 1) 通知中心 tab
  for (const button of document.querySelectorAll('#app .tabs button')) {
    const key = noticeTabKeyOf(button)
    if (!key) continue
    const value = key === 'UNREAD' ? counts.UNREAD : key === 'READ' ? counts.READ : counts.ALL
    upsertNoticeTabBadge(button, value == null ? null : Math.max(0, num(value)))
  }
  // 2) 桌面左侧导航【平台通知中心】（路由 10）：与【订单管理】【消息中心】同一个
  //    .navbadge（同尺寸/同颜色）。上一批漏了这一处，导致只有顶栏有数字、侧栏没有。
  paintNavBadge(10, unread)
  // 3) 顶栏【平台通知】：桌面壳 .topnotice-badge，手机壳红色圆点，两者都按 unread 处理。
  const topButton = document.querySelector('.topright button[onclick="go(10)"]')
  if (topButton) {
    let badge = topButton.querySelector('.topnotice-badge')
    if (unread > 0) {
      if (!badge) {
        badge = document.createElement('span')
        badge.className = 'topnotice-badge'
        topButton.appendChild(badge)
      }
      if (badge.textContent !== String(unread)) badge.textContent = String(unread)
      const label = `${unread} 条未读通知`
      if (topButton.getAttribute('aria-label') !== label) {
        topButton.setAttribute('aria-label', label)
        badge.setAttribute('aria-label', label)
      }
    } else if (badge) {
      badge.remove()
    }
  }
  // 4) 手机底部模块【平台通知】徽标（只在首页渲染模块时存在）。
  const moduleButton = document.querySelector('#app button[data-merchant-route="10"]')
  if (moduleButton) {
    let badge = moduleButton.querySelector('.module-badge')
    if (unread > 0) {
      if (!badge) {
        badge = document.createElement('span')
        badge.className = 'module-badge'
        badge.setAttribute('aria-hidden', 'true')
        const icon = moduleButton.querySelector('.module-icon')
        if (icon) icon.appendChild(badge)
        else moduleButton.appendChild(badge)
      }
      badge.textContent = unread > 99 ? '99+' : String(unread)
      // batch4 补：数字变了 aria-label 也要跟着变（英文由 i18n PATTERNS 翻成
      // 「Platform notifications, N unread」，N≠1 时复数由 plural() 处理）。
      moduleButton.setAttribute('aria-label', `平台通知，${unread} 条未读`)
    } else {
      if (badge) badge.remove()
      moduleButton.removeAttribute('aria-label')
    }
  }
}

export function pollNoticeCounts() {
  return pollNoticeCountsInner()
}

async function pollNoticeCountsInner() {
  if (noticePollBusy || document.hidden) return
  noticePollBusy = true
  try {
    // 只取 counts：page_size=1，最小响应体，绝不替换正在展示的列表。
    const payload = await safe(apiRequest('/merchant/notifications?state=ALL&page=1&page_size=1'), null)
    if (!payload || !payload.counts) return
    const previousUnread = state.noticeCounts ? num(state.noticeCounts.UNREAD) : null
    state.noticeCounts = {
      ALL: num(payload.counts.ALL),
      UNREAD: num(payload.counts.UNREAD),
      READ: num(payload.counts.READ),
    }
    paintNoticeCounts()
    // 2026-12-03（用户实测）：轮询只画了徽标，没刷新列表 —— 于是「侧栏有数字、
    // 通知中心里那条没有红点、【未读】tab 里也看不到」。未读数一变就静默重拉当前 tab，
    // 让列表与 counts 永远同一次口径（不置 loading，不打断输入）。
    if (previousUnread !== null && previousUnread !== state.noticeCounts.UNREAD && current === 10) {
      if (typeof window.__joybuyReloadNotices === 'function') window.__joybuyReloadNotices()
    }
  } catch (error) {
    console.warn('[folio] 通知未读轮询失败（忽略）:', error && error.message)
  } finally {
    noticePollBusy = false
  }
}

export function startNoticeCountPolling() {
  if (noticePollTimer) return
  noticePollTimer = window.setInterval(() => { pollNoticeCounts() }, NOTICE_POLL_MS)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) pollNoticeCounts()
  })
}

export async function loadShops() {
  const payload = await apiRequest('/merchant/shops')
  state.shops = payload.items || []
  return state.shops
}

// 引擎脚本不带 hash，必须带构建版本号：否则浏览器启发式缓存会继续执行部署前的
// 旧引擎（2026-12-05 事故：返佣规则文案/语言箭头“像没改”）。版本号由 vite
// define 注入（vite.config.js），vitest 下无 define 时回退为空串。
const FOLIO_BUILD = typeof __FOLIO_BUILD__ !== 'undefined' ? __FOLIO_BUILD__ : ''
const folioScript = (path) => (FOLIO_BUILD ? `${path}?v=${FOLIO_BUILD}` : path)

// 引擎脚本按原顺序注入（classic script，共享全局词法环境）。
const ENGINE_SCRIPTS = [
  folioScript('/src/folio/base-1.js'),
  folioScript('/src/folio/base-2.js'),
  folioScript('/src/folio/base-3.js'),
  folioScript('/src/folio/base-4.js'),
  // 文档05：手机壳同样用统一弹窗 / 空态 / 全屏图片查看器（含双指缩放、下滑关闭）。
  folioScript('/src/folio/joybuy-ui.js'),
]

// 桌面版（window.__FOLIO_DESKTOP__ === true，由 boot-desktop.js 打标）：
// 同一引擎前 3 段，不注入手机壳（base-4 / merchant-mobile.js），改注 merchant-desktop.js。
const DESKTOP_ENGINE_SCRIPTS = [
  folioScript('/src/folio/base-1.js'),
  folioScript('/src/folio/base-2.js'),
  folioScript('/src/folio/base-3.js'),
  // 文档05：统一弹窗 / 空态 / 全屏图片查看器（在静态稿之后、接线之前注入）。
  folioScript('/src/folio/joybuy-ui.js'),
]

function injectScript(src) {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script')
    script.src = src
    script.async = false
    script.onload = () => resolve()
    script.onerror = () => reject(new Error('脚本加载失败: ' + src))
    document.body.appendChild(script)
  })
}

export async function bootEngine(entryRoute) {
  wipeDemoStorage()
  // 桌面版（boot-desktop.js 已置 __FOLIO_DESKTOP__）注入 base-1..3 + merchant-desktop.js；
  // 手机版维持原有注入序列不变（base-1..4 + merchant-mobile.js）。
  const desktop = window.__FOLIO_DESKTOP__ === true
  for (const src of desktop ? DESKTOP_ENGINE_SCRIPTS : ENGINE_SCRIPTS) await injectScript(src)

  // merchant-mobile.js 依赖的烘焙开关与头部工具数据，必须在注入它之前就位。
  window.__JOYPLAY_SHOPS__ = state.shops.map((s) => ({ id: s.id, name: s.name }))
  window.__JOYPLAY_SHOP_ID__ = getCurrentShop()
  window.__JOYPLAY_ACTIONS__ = {
    // POST /merchant/switch-to-mall：后端按同邮箱映射/创建买家账号，返回 60 秒
    // 一次性 handoff_token + 已拼好的 shopping 端 redirect_url。登录态由购物端
    // 在自己的 host 上兑换 token 后写入（跨 host cookie 会被浏览器拒绝，不能
    // 在这里拼 STOREFRONT_URL）。失败（400 STAFF_EMAIL_REQUIRED / 401）由
    // ApiError 抛出中文提示。
    switchToMall: async () => {
      const payload = await merchantWrite('/merchant/switch-to-mall', {})
      // C2-07：切回购物端不再有任何「已通过商家账号登录」提示，并**直接落首页 /**。
      // handoff token 仍在 query 里（购物端首页自己兑换登录态），只把路径改成 '/'，
      // 不回到来源页、不留在商家端路由。
      window.location.href = storefrontHomeUrl(payload.redirect_url)
    },
    searchCatalog: (filters) => refreshCatalog(filters),
    searchListings: (filters) => refreshListings(filters),
    // 商家端手动切语言：**原子切换**（遮罩 → 重拉服务端文案 → 一次性替换 → 撤遮罩，
    // 失败回滚）。壳脚本只需 await 结果，不要再自己调 setLang + reloadData。
    switchLanguage: (option) => switchLanguage(option),
    // 兼容旧入口：只重拉数据（不切语言）。
    reloadData: async () => { await reloadDataForLocale() },
    switchShop: (id) => switchShop(id),
    // 登出：清 staff 会话后回商城（商家端没有登录页；再进商家端请从
    // 购物端【切换商家端】进入）。桌面/手机统一行为。
    logout: async () => {
      await logoutRequest()
      location.replace(STOREFRONT_URL)
    },
    // 桌面版专属：/orders/:id 深链与浏览器前进/后退共用（merchant-desktop.js 调用）。
    ...(desktop ? { openOrder: (orderId) => openOrderById(orderId) } : {}),
  }
  if (desktop) {
    await injectScript(folioScript('/src/folio/merchant-desktop.js'))
  } else {
    window.__JOYPLAY_MOBILE__ = true
    window.__JOYPLAY_CONCEPT__ = 'folio'
    await injectScript(folioScript('/src/folio/merchant-mobile.js'))
  }

  // 拉取当前店铺的全部模块数据，再映射进静态稿全局状态对象。
  await fetchAll()
  // 品类筛选按钮文案与卡片同源（接口按语言下发），必须在首屏 render 前同步。
  await syncPlatformCategories()
  populateGlobals()
  overrideActions()
  // 侧栏徽标轮询（45s / 恢复可见立即一次）：只更新徽标文本，不整页重渲染。
  startNavCountPolling()
  // batch4：通知未读全站轻量轮询（20s，只拉 counts，tab/顶栏/模块徽标就地刷新）。
  startNoticeCountPolling()
  // 首屏商品池数据来自 fetchAll（不经过 loadCatalogPage），这里补一次卡片
  // 「N 个规格」徽标的兜底拉取；后端已下发规格数字段时是 no-op。
  warmCatalogSpecCounts(state.catalogPage.items)

  // S-28：首屏先把「本店在售商品品类」集合拉出来，店铺管理下拉直接可用。
  await refreshListedCategories().then(() => render())

  // 入口路由映射（?p= → 静态稿 route id），地址条还原为干净路径由 boot.js 完成。
  if (entryRoute) {
    if (entryRoute.route === 4) {
      let idx = orders.findIndex((o) => o[0] === entryRoute.orderId)
      if (idx < 0) {
        // 订单详情深链：该单不一定在第 1 页，按订单号服务端定位后并入当前页。
        const hit = await locateOrderForEntry(entryRoute.orderId)
        if (hit) idx = orders.findIndex((o) => o[0] === entryRoute.orderId)
      }
      if (idx >= 0) {
        selected = idx
        current = 4
      } else {
        current = 3
      }
    } else {
      current = entryRoute.route
    }
    render()
    window.scrollTo(0, 0)
  }
}

// 订单详情深链定位：/merchant/orders?q=<订单号>（后端同时匹配子单/父单 UUID）。
// 结果并入 ordersPage 并标记 stale，返回列表页时再按默认筛选重拉第 1 页。
async function locateOrderForEntry(orderId) {
  try {
    const payload = await apiRequest(
      `/merchant/orders?page=1&page_size=${ORDERS_PAGE_SIZE}&q=${encodeURIComponent(orderId)}`,
    )
    const hit = (payload.items || []).find((it) => it.id === orderId || it.order_id === orderId)
    if (!hit) return null
    state.ordersPage.items = payload.items || []
    state.ordersPage.total = num(payload.total)
    state.ordersPage.counts = payload.counts || {}
    state.ordersPage.stale = true
    rebuildProducts()
    return hit
  } catch (error) {
    console.warn('[folio] 订单定位失败:', error && error.message)
    return null
  }
}

// 桌面版：浏览器前进/后退到 /orders/:id 时落位订单详情（bootEngine 入口分支的
// 会话内等价操作）。当前页找不到就服务端定位；找不到单子回订单列表（go 已被
// merchant-desktop.js 包装，地址条同步为 /orders）。返回是否成功落位详情。
async function openOrderById(orderId) {
  let idx = orders.findIndex((o) => o[0] === orderId)
  if (idx < 0) {
    const hit = await locateOrderForEntry(orderId)
    if (hit) idx = orders.findIndex((o) => o[0] === orderId)
  }
  if (idx < 0) {
    go(3)
    return false
  }
  selected = idx
  current = 4
  render()
  window.scrollTo(0, 0)
  return true
}

export async function switchShop(id) {
  if (!id || id === getCurrentShop()) return
  setCurrentShop(id)
  try { window.localStorage.setItem('joybuy.merchant.shop', id) } catch { /* ignore */ }
  document.documentElement.dataset.folioBoot = 'pending'
  try {
    await fetchAll()
    window.__JOYPLAY_SHOP_ID__ = id
    // 头部店铺切换 select 同步显示当前店。
    const select = document.querySelector('.shell-tools select.shop-switch')
    if (select) select.value = id
    state.convLoaded = {}
    state.threadLoadedFor = ''
    state.reviewDetailLoaded = {}
    // S-32：切店后「会话已结束」空态与 toast 去重基线一并复位。
    state.chatNoSelection = false
    populateGlobals()
    // 重置纯 UI 状态到首页，避免上一店的 selected/activeConversation 悬空。
    current = 0
    selected = 0
    activeConversation = -1
    rebuildProducts()
    render()
    window.scrollTo(0, 0)
    toast('已切换店铺')
  } finally {
    document.documentElement.dataset.folioBoot = 'ready'
  }
}
