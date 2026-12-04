<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useFetch, useRuntimeConfig } from '#imports'

import { useBuyerAuth } from '../../composables/useBuyerAuth'
import { useCategoryTree } from '../../composables/useCategoryTree'
import { useCart } from '../../composables/useCart'
import { useChatUnread } from '../../composables/useChatUnread'
import { useLocale } from '../../composables/useLocale'
import { useMarketLocale } from '../../composables/useMarketLocale'
import { useWishlist } from '../../composables/useWishlist'
import PdpImportantInfoTable from '../../components/PdpImportantInfoTable.vue'
import { formatDisplayPrice } from '../../utils/display'
import { categoryHref } from '../../utils/categoryLinks'
import { findSkuForOffer, resolveSelectedSku } from '../../utils/offerSelection'
import {
  familyMembers,
  findOfferById,
  memberLabel,
  merchantInDetail,
  merchantOfferForSku,
  offerMerchantId,
  preferredOfferId,
  resolveContextOffer,
  siblingTarget,
} from '../../utils/variantFamily'
import { resolveProductCategoryCrumbs } from '../../utils/pdpBreadcrumb'
import { resolveProductRootSlug, warrantyEligible } from '../../utils/pdpGuarantee'
import { ratingAverageLabel, soldCountLabel } from '../../utils/pdpDisplay'
import {
  MAX_QUANTITY,
  clampQuantity,
  resolveQuantityInput,
} from '../../utils/quantity'
import { sortSpecValueObjects } from '../../utils/specSort'
import {
  resolveGalleryArchive,
  resolveVariantArchive,
  variantDetailField,
  variantGallery,
  variantQuery,
  variantReviewSummary,
  variantSoldAmount,
  variantTitleText,
  withSelectedCapacity,
} from '../../utils/variantArchive'

// Product detail aligned to docs/12 §6: breadcrumb row, full-width 24px/700
// title, thumb rail + 591px-class main image + buy panel (Buy now / Add to
// cart / quantity stepper / plain service-guarantee rows). Purchase actions
// are gated by the account whitelist flag (requirement 6-6).
const route = useRoute()
const { t, locale, categoryName } = useLocale()

const publicId = computed(() => String(route.params.id || ''))
// 需求 20.1/20.3：商家店铺页链接带 ?offer=<offer_id>&from=merchant。
const requestedOfferId = computed(() => String(route.query.offer || ''))
// 批次 DA：切规格后 URL 带 ?sku=<sku_public_id>（单 URL 可分享；刷新/前进
// 后退都能还原所选规格）。服务端按它返回 variant_archive。
const requestedSkuId = computed(() => String(route.query.sku || ''))
const fromMerchant = computed(() => route.query.from === 'merchant')
const config = useRuntimeConfig()
const { apiQuery } = useMarketLocale()
// 只含市场/语言与商家 offer：作为 useFetch 的缓存 key。切规格不改 key，
// 由 watch(requestedSkuId) 手动 refresh()，避免 data 被清空导致整页闪白。
const productQuery = computed(() => {
  const params = new URLSearchParams(apiQuery.value)
  // 带上 offer 让后端返回该商家自己的 offer（同款多商家时默认 first 会串商家）。
  // 用 offerForRequest（不是 requestedOfferId）：切换商家不重取。
  if (offerForRequest.value) params.set('offer', offerForRequest.value)
  return params.toString()
})
const requestQuery = computed(() => {
  const params = new URLSearchParams(productQuery.value)
  if (requestedSkuId.value) params.set('sku', requestedSkuId.value)
  return params.toString()
})
// 批次 DB：商家轴切换不应触发整页 re-fetch（否则 data 被清空、整页闪白，与
// 批次 DA 的 ?sku= 同一类坑）。fetch key 里的 offer 只在**商品变化**时更新；
// 商家切换只改本地 activeOfferId + URL，价格/库存直接用 skus[].offers 算。
const offerForRequest = ref(requestedOfferId.value)
watch(publicId, () => {
  offerForRequest.value = String(route.query.offer || '')
})

const { data, error, refresh } = await useFetch(
  () =>
    import.meta.server
      ? `${config.apiBaseInternal}/products/${publicId.value}?${requestQuery.value}`
      : `/api/v1/products/${publicId.value}?${requestQuery.value}`,
  {
    // Reactive key: a template-string key is frozen at setup, so the payload
    // cache keeps serving the first locale after the header switches
    // market/language (same bug class as useActivityList). The key must track
    // publicId + market/locale query to trigger the refetch. 切规格的 ?sku=
    // 不进 key（见 requestQuery），由下面的 watcher 显式 refresh()。
    key: computed(() => `product-${publicId.value}-${productQuery.value}`),
    watch: false,
  },
)

const { isAuthenticated, account, purchaseWhitelisted } = useBuyerAuth()

const selectedSkuId = ref(null)
const quantity = ref(1)

const { addItem } = await useCart()
const addState = ref('idle') // idle | adding | added | error

// Purchase gate (requirement 6-6): non-whitelisted accounts get the blocking
// popup for both actions; whitelisted accounts buy normally.
const showGatePopup = ref(false)

const isWhitelisted = computed(() => {
  if (!isAuthenticated.value) return false
  // WP-42 拍板：以后端返回的白名单标识为准，未拿到标识按不可购买处理。
  return account.value?.purchase_whitelisted === true
})

function gateBlocked() {
  return !isWhitelisted.value
}

function onBuyNow() {
  if (gateBlocked()) {
    showGatePopup.value = true
    return
  }
  if (!offer.value?.public_id) return
  // 归属守卫（2026-12-01）：商家上下文下只允许该商家的 offer 下单，绝不允许
  // 把自营 offer 当成商家的单带走。
  if (merchantContextId.value && offerMerchantId(offer.value) !== merchantContextId.value) return
  // 立即购买（2026-11-28 修复：此前不带商品直接跳 /checkout，空购物车被
  // quote 判 CART_INVALID）：独立直购上下文，不写购物车——带当前 offer 与
  // 数量进结账页（?offer=<offer_public_id>&qty=<n>），结账页两步都透传。
  const query = new URLSearchParams()
  query.set('offer', offer.value.public_id)
  query.set('qty', String(Math.max(1, Number(quantity.value) || 1)))
  navigateTo(`/checkout?${query.toString()}`)
}

async function onAddToCart() {
  if (gateBlocked()) {
    showGatePopup.value = true
    return
  }
  if (!offer.value?.public_id) return
  // 归属守卫（2026-12-01）：商家上下文下只允许加该商家的 offer（购物车条目的
  // 商家归属由 offer 决定，加错的 offer 会让条目显示成 Joybuy自营）。
  if (merchantContextId.value && offerMerchantId(offer.value) !== merchantContextId.value) {
    addState.value = 'error'
    setTimeout(() => {
      addState.value = 'idle'
    }, 2000)
    return
  }
  if (!offer.value.is_purchasable) return
  addState.value = 'adding'
  const response = await addItem(offer.value.public_id, quantity.value)
  // 后端白名单兜底：即使前端判断通过，后端返回 NOT_WHITELISTED 也弹拦截弹窗。
  if (response?.error?.code === 'NOT_WHITELISTED') {
    addState.value = 'idle'
    showGatePopup.value = true
    return
  }
  addState.value = response?.error ? 'error' : 'added'
  setTimeout(() => {
    addState.value = 'idle'
  }, 2000)
}

const skus = computed(() => (Array.isArray(data.value?.skus) ? data.value.skus : []))
const candidateSkus = computed(() => skus.value.filter((sku) => sku.offer))
// URL 带入的 offer 是否命中本商品的某个 SKU（命中即「商家上下文已确定」）。
// 必须基于未过滤的候选集计算：过滤后的 purchasableSkus 又依赖它，会成环。
const requestedOfferSku = computed(() =>
  findSkuForOffer(candidateSkus.value, requestedOfferId.value),
)
// URL 里那一条 offer 本身。**不能**用 ``requestedOfferSku.offer`` 取商家：那是
// 后端默认 offer（无商家上下文时锁定自营），会把商家上下文认成 Joybuy自营。
const requestedOffer = computed(() =>
  findOfferById(candidateSkus.value, requestedOfferId.value),
)

// 商家上下文（2026-12-01 资金/归属修复）：从商家店铺页（?from=merchant）或带
// ?merchant=<public_id> 进来时锁定该商家；缺 ?merchant= 时由 ?offer= 反推
// （offer 自带 merchant.public_id）。锁定后**只允许该商家的 offer**：该商家不卖
// 当前规格就提示「该商家暂无此规格」并禁用加购，绝不静默回落 Joybuy自营。
const queryMerchantId = computed(() => String(route.query.merchant || ''))
const merchantLocked = computed(() => fromMerchant.value || Boolean(queryMerchantId.value))
const requestedMerchantId = computed(
  () => queryMerchantId.value || offerMerchantId(requestedOffer.value),
)
// 同步副本：切商家/切规格时不依赖 router.replace 的异步 route 更新。
const activeMerchantId = ref(requestedMerchantId.value)
watch(requestedMerchantId, (value) => {
  activeMerchantId.value = value
})
// 生效的商家上下文 id；未锁定（直达 PDP）时为空 → 完全按旧行为走默认 offer。
const merchantContextId = computed(() => (merchantLocked.value ? activeMerchantId.value : ''))

// 2026-11-29 用户口径：从商家店铺页进来（?offer=&from=merchant）时，规格轴只展示
// **当前商家在售**的规格。此前这里只看「有没有任意商家在售」，商家只上架部分规格
// 时，买家切到别的规格会静默回落到自营 offer（订单归自营）。管理端下架的规格
// （本店 Offer INACTIVE）不在 ``sku.offers`` 里，因此自动从规格轴消失。
// 直达 PDP（无 from=merchant）行为不变。
const purchasableSkus = computed(() => {
  if (!fromMerchant.value || !merchantContextId.value) return candidateSkus.value
  const withMerchant = candidateSkus.value.filter((sku) =>
    merchantOfferForSku(sku, merchantContextId.value),
  )
  // 整个商品都没有该商家的报价（族内切到兄弟商品时常见）：不能把规格轴裁空，
  // 否则买家连切回原商品的入口都没有。保留全部规格 + 提示「该商家暂无此规格」，
  // 归属仍由 merchantContextId 守住（不会加自营 offer）。
  return withMerchant.length ? withMerchant : candidateSkus.value
})
const selectedSku = computed(() =>
  resolveSelectedSku(purchasableSkus.value, selectedSkuId.value, requestedOfferId.value),
)
// 带 offer 进来但详情里没有该 offer（商家已下架/规格不匹配）→ 回落默认 + 明确提示。
// 商家上下文下由下面的「该商家暂无此规格」提示接管（不重复两句话）。
const offerFallbackNotice = computed(
  () =>
    Boolean(requestedOfferId.value) &&
    Boolean(data.value) &&
    !requestedOfferSku.value &&
    !merchantUnavailable.value &&
    purchasableSkus.value.length > 0,
)

// 批次 DA：URL 的 ?sku= 是所选规格的事实来源（分享/刷新/前进后退一致）。
function syncSelectedSkuFromQuery() {
  const skuId = requestedSkuId.value
  if (!skuId) {
    selectedSkuId.value = null
    return
  }
  if (purchasableSkus.value.some((sku) => sku.public_id === skuId)) {
    selectedSkuId.value = skuId
  }
}
watch(requestedSkuId, (value, oldValue) => {
  syncSelectedSkuFromQuery()
  // 只有 sku 变化才重取；商品/语言变化由 useFetch 的 key 负责。
  if (value !== oldValue) void refresh()
})
// 首次渲染（含 SSR）与商品/语言切换后 data 重新到达时，按 URL 对齐选中 SKU，
// 否则 ?sku= 分享链接首次渲染会退回默认规格、档案不生效。
watch([publicId, purchasableSkus], syncSelectedSkuFromQuery, { immediate: true })

// 批次 DB（Q9/Q10）：商家轴。selectedSku.offers 是该规格的全部商家 offer，
// activeOfferId 来自 URL ?offer= 或用户点选。
const activeOfferId = ref(String(route.query.offer || ''))
watch(requestedOfferId, (value) => {
  activeOfferId.value = value
})
// 商家上下文生效时只认该商家的 offer（该商家不卖这个规格 → offer 为 null，
// 加购/直购按钮禁用 + 页面提示）；没有商家上下文时按 URL/后端默认 offer。
const offerResolution = computed(() =>
  resolveContextOffer(selectedSku.value, activeOfferId.value, merchantContextId.value),
)
const offer = computed(() => offerResolution.value.offer)
// 该商家不卖当前所选规格（禁止静默回落自营；用户可显式点「查看自营报价」）。
const merchantUnavailable = computed(
  () =>
    Boolean(merchantContextId.value) &&
    offerResolution.value.merchantUnavailable &&
    Boolean(selectedSku.value),
)
// 商家展示信息：当前 SPU 没有该商家报价时（族内兄弟商品），从族成员的 offer 里找。
const merchantContext = computed(() => {
  if (!merchantContextId.value) return null
  const fromOffer =
    offerMerchantId(requestedOffer.value) === merchantContextId.value
      ? requestedOffer.value.merchant
      : null
  return fromOffer || merchantInDetail(data.value, merchantContextId.value)
})
const merchantUnavailableText = computed(() => {
  const name = String(merchantContext.value?.display_name || '').trim()
  return name
    ? t('pdp.merchantUnavailableNamed', { name })
    : t('pdp.merchantUnavailable')
})
const familyMemberList = computed(() => familyMembers(data.value))
const hasFamilyAxis = computed(() => familyMemberList.value.length > 1)
const familyAxisName = computed(
  () =>
    String(data.value?.variant_family?.axis_name || '').trim() ||
    String(data.value?.variant_family?.axis_hint || '').trim() ||
    t('detail.modelAxis'),
)

/**
 * 用户显式选择「查看自营报价」：解除商家上下文（URL 去掉 merchant/offer/from），
 * 回到直达 PDP 的默认（自营）口径。默认**不**自动回落，必须用户点这一下。
 */
function viewSelfOperated() {
  const query = { ...route.query }
  delete query.merchant
  delete query.offer
  delete query.from
  activeMerchantId.value = ''
  activeOfferId.value = ''
  void router.replace({ query })
}

function goToFamilyMember(member) {
  if (!member?.spu_public_id || member.is_current) return
  // 带上商家上下文（?merchant=）：兄弟商品没有该商家报价时，目标页会提示
  // 「该商家暂无此规格」，而不是静默变成 Joybuy自营。
  const target = siblingTarget(member, offer.value, route.query, merchantContextId.value)
  void navigateTo(target)
}
// Business rule: one original price only — no strikethrough list price.
const price = computed(() => (offer.value ? formatDisplayPrice(offer.value.price) : null))

const router = useRouter()

// 批次 DA：当前所选规格的「整档切换」档案。只有 share_metadata=false 且
// 档案 sku 与当前选中 SKU 一致时才生效；其余情况返回 null，标题/评分/已售/
// 详情保持 SPU 级。注意**画廊不在这里**：画廊按 SKU 是否有自己的图单独判定
// （见下方 galleryArchive），纯尺码规格也可能换图。
const variantArchive = computed(() =>
  resolveVariantArchive(data.value, selectedSku.value?.public_id),
)

// 需求 20.3：PDP 右下角【联系商家】。仅「已登录 + 白名单 + 来自商家店铺页
// 且能从 offer 确定商家」时显示；面板必须绑定该商品 offer 的商家，不能用
// 全局默认商家。直达 /p/<id>（无 from=merchant）一律不显示。
const chatOpen = ref(false)
const chatBlocked = ref(false)

const contactMerchant = computed(
  () => requestedOffer.value?.merchant || merchantContext.value || null,
)
const canContactSeller = computed(
  () =>
    isAuthenticated.value &&
    purchaseWhitelisted.value &&
    fromMerchant.value &&
    Boolean(contactMerchant.value?.slug) &&
    !chatBlocked.value,
)
const chatMerchant = computed(() => ({
  slug: contactMerchant.value?.slug || '',
  display_name: contactMerchant.value?.display_name || '',
  avatar_url: contactMerchant.value?.avatar_url || '',
}))

// fix6（2026-12-01 问题 2 加固）：任何原因的整页刷新（vite full-reload、dev 代理
// 闪断后手动刷新等）都不应把打开着的聊天框「闪掉」。chatOpen 持久化到
// sessionStorage（tab 级）。
//
// 2026-12-03 真 bug 修复：key 必须带**维度**（商品 + 商家）。此前是全局
// `joybuy-pdp-chat-open`，于是「在商家 A 的商品页开着面板 → 点进商家 B 的商品页」
// 时 B 页面挂载就恢复了 open=true，面板 init(B) 立刻 markMerchantRead(B)，
// **把 B 的未读角标静默吃掉**（验收复现：var/verify_store4/badge_carry_open_to_B.png）。
// 现在只有「同一个 SPU + 同一个商家」才恢复打开态；换到别的商品/商家一律不自动
// 打开、不标记已读。也**不在卸载时删除**：切走再切回同一家店的同一商品，面板
// 仍是打开的（与"刷新不掉面板"同一语义）；用户自己关掉才清 key。
const CHAT_OPEN_STORAGE_PREFIX = 'joybuy-pdp-chat-open'
const chatOpenDimension = computed(() => {
  const spu = String(publicId.value || '')
  const slug = String(contactMerchant.value?.slug || '')
  return spu && slug ? `${CHAT_OPEN_STORAGE_PREFIX}:${spu}:${slug}` : ''
})
const chatOpenRestoredFor = ref('')

watch(chatOpen, (value) => {
  const key = chatOpenDimension.value
  if (!key) return
  try {
    if (value) sessionStorage.setItem(key, '1')
    else sessionStorage.removeItem(key)
  } catch {
    // 隐私模式/禁用存储：退化为内存态（刷新后聊天框关闭，可接受）。
  }
})

watch(
  chatOpenDimension,
  (key) => {
    if (!key) return
    if (!chatOpenRestoredFor.value) {
      // 首屏（含整页刷新）：只有"同一商品 + 同一商家"留下的打开态才恢复。
      chatOpenRestoredFor.value = key
      try {
        if (sessionStorage.getItem(key) === '1') chatOpen.value = true
      } catch {
        // ignore
      }
      return
    }
    if (key === chatOpenRestoredFor.value) return
    // 维度变了（同标签内换商品/换商家）：绝不沿用上一个维度的打开态与已读。
    chatOpenRestoredFor.value = key
    chatOpen.value = false
  },
  { immediate: true },
)

// 未读红标的无障碍文案（2026-12-01）：角标数字只有视觉，读屏靠 aria-label
// 念出「联系商家，N 条未读」；0 条时保持原按钮文案。数据与角标同源
// （composables/useChatUnread 的共享状态，MerchantChatPanel 用同一份）。
// 2026-12-03：只读**当前商家**的未读（merchantUnreadFor），不再用全局总和——
// 商家 A 的未读不该报在商家 B 的商品页上。
const { merchantUnreadFor } = useChatUnread()
const contactSellerLabel = computed(() => {
  const base = t('chat.contactSeller')
  const count = merchantUnreadFor(contactMerchant.value?.slug)
  if (!count) return base
  return locale.value === 'zh' ? `${base}，${count} 条未读` : `${base}, ${count} unread`
})

function onChatBlocked() {
  chatBlocked.value = true
  chatOpen.value = false
}

const specOptions = computed(() =>
  Array.isArray(data.value?.spec_options) ? data.value.spec_options : [],
)
// 详情区（图文/规格表/spec_options）是否命中了译文行（spu_detail_translation）。
const isDetailTranslated = computed(() => data.value?.detail_translated === true)

// 规格匹配基准：默认用「权威值」——有 spec_options 时轴名/轴值来自源语言，
// 而 sku.specification 可能是本地化译文，两者不能直接相等比较，统一改用未
// 翻译的 canonical_specification。没有 spec_options 的历史商品由
// sku.specification 反推轴名（轴名本身已是译文），此时必须继续用译文。
// 例外（2026-11-17）：后端详情接口接上 spu_detail_translation 后，
// spec_options 也可能已是译文（detail_translated=true）；此时如果详情译文
// 与 SKU 规格译文来自同一术语缓存（specification_translated=true），两边
// 语言一致，必须改用译文对译文匹配，否则译文的轴名与 canonical 的规格键
// 对不上，多规格选中态会跳变。展示（价格条/规格文本/title）仍用
// sku.specification。
function matchSpec(sku) {
  if (specOptions.value.length && isDetailTranslated.value && sku?.specification_translated) {
    return sku.specification
  }
  return specOptions.value.length
    ? (sku?.canonical_specification ?? sku?.specification)
    : sku?.specification
}

// 爬虫商品按 1 SPU = 1 SKU 导入，但 SpuDetail.spec_options 可能残留源站的
// 多规格轴（值指向未导入的源 SKU）——这些按钮点了永远找不到候选 SKU，表现为
// 「规格无法选择」。唯一可购 SKU 时不再渲染规格交互区（selectedSku 已兜底
// 自动选中唯一 SKU），规格信息只读展示；多 SKU 商品过滤掉解析不到可购 SKU
// 的规格值，避免死按钮。
const isSingleSku = computed(() => purchasableSkus.value.length <= 1)

function resolvesToPurchasableSku(axisName, value) {
  const skuIds = Array.isArray(value.sku_ids) ? value.sku_ids : []
  return purchasableSkus.value.some(
    (sku) =>
      String(matchSpec(sku)?.[axisName]) === String(value.value) || skuIds.includes(sku.public_id),
  )
}

// 2026-12-03（第二轮）：某个 SKU 是否命中了轴上的某个值。规格维度名会随页面
// 语言变化，SKU 规格名与 spec_options 名不一致时用该值的 sku_ids 映射兜底。
function skuMatchesAxisValue(sku, axisName, value) {
  if (!sku || !value) return false
  const skuIds = Array.isArray(value.sku_ids) ? value.sku_ids : []
  return (
    String(matchSpec(sku)?.[axisName]) === String(value.value) ||
    skuIds.includes(sku.public_id)
  )
}

// 当前 SKU 在某个轴上对应的「值对象」（没有对应值 → null）。
function selectedValueForAxis(axis) {
  const sku = selectedSku.value
  if (!sku) return null
  const raw = matchSpec(sku)?.[axis.name]
  if (raw !== undefined && raw !== null) {
    const hit = axis.values.find((value) => value.value === String(raw))
    if (hit) return hit
  }
  return axis.values.find((value) => skuMatchesAxisValue(sku, axis.name, value)) || null
}

// 2026-12-03（第二轮需求 A）：轴值置灰 = 「其它轴当前选中值 + 该值」拼不出任何
// 可购 SKU。只用前端已有的 purchasableSkus 计算，不改后端。
function isValueDisabled(axis, value) {
  const others = variantAxes.value.filter((other) => other.name !== axis.name)
  const constraints = others
    .map((other) => ({ axis: other, value: selectedValueForAxis(other) }))
    .filter((entry) => entry.value)
  return !purchasableSkus.value.some((sku) => {
    if (!skuMatchesAxisValue(sku, axis.name, value)) return false
    return constraints.every((entry) =>
      skuMatchesAxisValue(sku, entry.axis.name, entry.value),
    )
  })
}

const variantAxes = computed(() => {
  // 商家店铺页进入且该商家只有 1 个在售规格：规格轴隐藏，只展示该规格
  // （2026-11-29 用户口径）。直达 PDP 仍按下方逻辑渲染单规格真值按钮。
  if (fromMerchant.value && isSingleSku.value) return []
  // 爬虫给出 spec_options 时优先用它：保留源站维度顺序、系列在前，
  // 并带上 s96 规格图与 SKU 映射；历史商品回退到 SKU 规格推导。
  if (specOptions.value.length) {
    // 2026-12-03（第二轮需求 A1）：多规格商品不再筛掉「当前没货」的轴值——
    // spec_options 的所有值都渲染，不可售的组合由下面 displayAxes 置灰。
    // 唯一可购 SKU 时仍按旧口径过滤（单 SKU 商品残留的源站多规格轴不能冒出
    // 一堆死按钮；商家上下文只剩 1 个在售规格时同理只显示该规格）。
    const keepAllValues = !isSingleSku.value
    const fromSpecOptions = specOptions.value
      .filter((option) => Array.isArray(option.values) && option.values.length)
      .map((option) => ({
        name: option.name,
        values: option.values
          .map((value) => ({
            value: String(value.value),
            image_url: value.image_url || '',
            sku_ids: Array.isArray(value.sku_ids) ? value.sku_ids : [],
          }))
          .filter((value) => keepAllValues || resolvesToPurchasableSku(option.name, value)),
      }))
      .filter((axis) => axis.values.length)
      .map((axis) => {
        // 真站按「该维度有没有规格图」决定渲染图片卡还是文字胶囊
        // （var/pdp_spec_ui_20261127/measurements.md §3/§4）。
        // 2026-12-03：所有值共用同一张图时不渲染图片卡——否则 2TB/4TB
        // 两张卡看起来一模一样（源站 spec_options 把同一张图套给了所有值）。
        const images = new Set(axis.values.map((value) => value.image_url).filter(Boolean))
        const distinct = images.size >= 2 || (axis.values.length === 1 && images.size === 1)
        return { ...axis, has_image: distinct }
      })
    // 同款多规格合并（批次 CB2）后，保留 SPU 的 spec_options 可能仍是源站
    // 单规格残留（或详情译文行残留），过滤后一个可购规格值都不剩。此时必须
    // 回退到 SKU 规格反推，否则多 SKU 商品规格区一片空白、无法切换。
    if (fromSpecOptions.length) return fromSpecOptions
  }
  // 单 SKU：反推轴只会造出点了没反应的单值按钮，保持只读展示。但上面
  // spec_options 能解析到唯一可购 SKU 的轴（如单个 Capacity: 5000mAh 的
  // 真实规格）要照真站渲染成卡片，所以这个短路必须排在 spec_options 之后。
  if (isSingleSku.value) return []
  const axes = new Map()
  for (const sku of purchasableSkus.value) {
    // 反推轴：轴名与轴值都来自 sku.specification，匹配必须同样用译文。
    for (const [key, value] of Object.entries(sku.specification || {})) {
      if (!axes.has(key)) axes.set(key, new Set())
      axes.get(key).add(String(value))
    }
  }
  return [...axes.entries()].map(([name, values]) => ({
    name,
    values: [...values].map((value) => ({ value, image_url: '', sku_ids: [] })),
  }))
})

// 真站轴标题是「轴名: 当前值」，值加粗 600
// （var/pdp_spec_ui_20261127/measurements.md §1）。
function axisSelectedValue(axis) {
  // 轴名与 SKU 规格名可能因译文不一致而对不上，先走 spec 名匹配，再按
  // sku_ids 反查值对象（与选中态/置灰用同一口径）。
  const spec = matchSpec(selectedSku.value) || {}
  const value = spec[axis.name]
  if (value !== undefined && value !== null) return String(value)
  return selectedValueForAxis(axis)?.value || ''
}

// 2026-12-03（第二轮需求 A）：桌面与移动端共用的轴渲染数据——每个轴值带上
// active（选中）与 disabled（其它轴当前选中值 + 该值拼不出可购 SKU）。
// 移动端 MobilePDP 纯展示，直接读这两个布尔，不再自己算。
// 2026-12-03（规格值自然顺序）：这里**只重排 values 的展示顺序**（容量/尺码/
// 鞋码/重量/数量升序，颜色材质保持原序）；匹配/选中/置灰仍读未排序的
// `variantAxes`，且全部按值字符串比较，不受数组下标影响。
const displayAxes = computed(() =>
  variantAxes.value.map((axis) => ({
    ...axis,
    selected_label: axisSelectedValue(axis),
    values: sortSpecValueObjects(
      axis.name,
      axis.values.map((value) => ({
        ...value,
        active: skuMatchesAxisValue(selectedSku.value, axis.name, value),
        disabled: isValueDisabled(axis, value),
      })),
    ),
  })),
)

// 容量类规格：SPU 标题/描述写死的是合并前某个源商品的容量，切到其它容量时
// 仍显示旧值（如选 4TB 标题仍写 2TB）。这里按当前轴值替换，只信任轴里真实
// 出现过的值，避免误改 RAM/型号数字。
const capacityAxis = computed(
  () => variantAxes.value.find((axis) => /capacity|storage|容量|存储/i.test(axis.name)) || null,
)
const capacityValues = computed(() =>
  capacityAxis.value ? capacityAxis.value.values.map((value) => value.value) : [],
)
function applySelectedCapacity(text) {
  const axis = capacityAxis.value
  if (!axis) return text || ''
  return withSelectedCapacity(text, axis.name, capacityValues.value, axisSelectedValue(axis))
}
const baseTitle = computed(() =>
  variantTitleText(variantArchive.value, data.value?.title),
)
const displayTitle = computed(() => {
  // 变体档案自带标题（整套切换）时以档案为准，不做容量替换。
  if (variantArchive.value?.title) return variantArchive.value.title
  return applySelectedCapacity(baseTitle.value)
})
const displayDescription = computed(() => applySelectedCapacity(data.value?.description || ''))

// 图文详情/重要信息/规格表里也会写死合并前的容量（如 "2TB M.2 SSD"）。
// 这些是嵌套 JSON（blocks / rows），递归替换其中的字符串。
function applySelectedCapacityDeep(value) {
  if (typeof value === 'string') return applySelectedCapacity(value)
  if (Array.isArray(value)) return value.map(applySelectedCapacityDeep)
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, applySelectedCapacityDeep(item)]),
    )
  }
  return value
}

function selectVariant(axisName, optionValue) {
  const value = typeof optionValue === 'string' ? optionValue : optionValue.value
  const skuIds = typeof optionValue === 'string' ? [] : optionValue.sku_ids || []
  // 2026-12-03（第二轮需求 A3）：每轴保留自己的选择。点某轴值时，其它轴的
  // 当前选中值保持不变，只在「其它轴不变」的前提下找 SKU：
  //   - 找到 → 切换过去（不再用 candidates[0] 覆盖其它轴，这就是颜色会跳的根因）；
  //   - 找不到 → 不改（理论上该值已被置灰挡住，这里只是兜底）。
  const axis = variantAxes.value.find((item) => item.name === axisName) || null
  const option = axis
    ? axis.values.find((item) => item.value === value) || { value, sku_ids: skuIds }
    : { value, sku_ids: skuIds }
  if (axis && isValueDisabled(axis, option)) return
  const otherAxes = variantAxes.value.filter((item) => item.name !== axisName)
  const constraints = otherAxes
    .map((other) => ({ axis: other, value: selectedValueForAxis(other) }))
    .filter((entry) => entry.value)
  let candidates = purchasableSkus.value.filter((sku) =>
    skuMatchesAxisValue(sku, axisName, option),
  )
  if (!candidates.length && skuIds.length) {
    // 规格维度名会随页面语言变化（系列/Series、颜色/Colour）。SKU 规格名
    // 与 spec_options 名不一致时，用 sku_ids 映射兜底，避免点了没反应。
    candidates = purchasableSkus.value.filter((sku) => skuIds.includes(sku.public_id))
  }
  if (!candidates.length) return
  // 其它轴当前选中值必须全部保留（同轴换值不影响同轴上的其它值）。
  if (constraints.length) {
    const kept = candidates.filter((sku) =>
      constraints.every((entry) => skuMatchesAxisValue(sku, entry.axis.name, entry.value)),
    )
    // 拼不出「其它轴不变 + 新值」的可购组合：不切换，绝不回落到 candidates[0]。
    if (!kept.length) return
    candidates = kept
  }
  const target = candidates[0]
  if (selectedSkuId.value === target.public_id) return
  // 先取当前 offer 再改 selectedSkuId：``offer`` 是依赖 selectedSku 的 computed，
  // 换 SKU 后它立刻按新 SKU 重算（URL 的 offer 不属于新 SKU 时会回落成后端默认
  // 商家），这样「保持同一商家」拿到的是错的基准，买家会静默掉到自营。
  const currentOffer = offer.value
  selectedSkuId.value = target.public_id
  // 批次 DB：切规格时尽量停在同一个商家（该商家卖这个规格才切过去）。商家上下文
  // 生效时用**上下文商家**解析（offer 可能为空），保证不会掉到自营。
  const nextOfferId = preferredOfferId(target, currentOffer, merchantContextId.value)
  activeOfferId.value = nextOfferId
  // 批次 DA：把所选规格写进 URL（保留 offer/from 等其它参数），触发上面的
  // watcher refresh() 重取带 ?sku= 的详情；URL 因此可分享、可前进/后退。
  const query = variantQuery(route.query, target.public_id)
  if (nextOfferId) query.offer = nextOfferId
  else delete query.offer
  // 商家上下文长期留在 URL：该规格该商家没货时，刷新/分享/前进后退后仍是
  // 「该商家暂无此规格」，而不是悄悄变成 Joybuy自营。
  if (merchantContextId.value) query.merchant = merchantContextId.value
  else delete query.merchant
  void router.replace({ query })
}

const baseGallery = computed(() => (Array.isArray(data.value?.gallery) ? data.value.gallery : []))
// 批次 DA（用户 2026-11-27 口径「有该规格自己的画廊数据就换，没有就不换」）：
// 画廊按 SKU 自己的档案图判定，与 share_metadata 无关。档案缺失/sku 未对上/
// 档案 gallery 为空 → galleryArchive 为 null → 保持 SPU 基础画廊（不出现空白）。
const galleryArchive = computed(() =>
  resolveGalleryArchive(data.value, selectedSku.value?.public_id),
)
// 档案有图用档案图；档案缺图回退保留 SPU 的图。
const gallery = computed(() => variantGallery(galleryArchive.value, baseGallery.value))

// 文档07 C-04：SPU 主图（画廊第一张）。规格卡没有自己的变体图时回退到它，
// 不留空白、不出裂图——例如 spu 8586（a59e18cf…）两个 SKU 的
// variant_archives 都是 0 条，Silver 的 spec_options.image_url 为空。
const spuMainImage = computed(() => gallery.value[0]?.url || '')

// 2026-12-02（问题 5）：缺图降级。站内 SVG（public/images/product-placeholder.svg），
// 不引 CDN、不依赖媒体库。命中条件：SPU 画廊 + 规格档案都为空（mediaItems 里没有
// 任何图片），或主图 404。有图时行为完全不变。
const PRODUCT_PLACEHOLDER = '/images/product-placeholder.svg'

function onMainImageError(event) {
  const img = event?.target
  // 占位图自己也失败时不再回退（避免无限循环）。
  if (!img || img.dataset?.placeholder === '1') return
  img.dataset.placeholder = '1'
  img.src = PRODUCT_PLACEHOLDER
}

// 规格卡图片：规格自带图优先，缺图回退 SPU 主图（绝不渲染成空图框）。
function specValueImage(value) {
  const own = typeof value?.image_url === 'string' ? value.image_url : ''
  return own || spuMainImage.value
}

// 图 404 再回退一次到 SPU 主图；主图也失败/为空就换成占位图（不留裂图图标）。
function onSpecImageError(event) {
  const img = event?.target
  if (!img) return
  const fallback = spuMainImage.value
  if (img.dataset?.placeholder === '1') return
  if (fallback && img.dataset.mainImageFallback !== '1') {
    img.dataset.mainImageFallback = '1'
    img.src = fallback
    return
  }
  // 主图也为空 → 直接换占位图（不再只是加 broken 类留空框）。
  img.dataset.placeholder = '1'
  img.src = PRODUCT_PLACEHOLDER
}
const videos = computed(() => (Array.isArray(data.value?.videos) ? data.value.videos : []))

// 画廊媒体：视频排在图片前面（Joybuy 详情页顺序），图片保持原顺序。
// 视频是 SPU 级数据（档案没有视频快照），切规格时不跟着换，但也**不能把视频
// 挤掉**：切完规格后视频仍排第一，用户点缩略图即可看新规格的图。
const mediaItems = computed(() => {
  const items = []
  videos.value.forEach((video, index) => {
    items.push({
      key: `video-${index}`,
      type: 'video',
      url: video.url,
      poster: video.poster || '',
    })
  })
  gallery.value.forEach((asset, index) => {
    items.push({ key: `image-${index}-${asset.url}`, type: 'image', url: asset.url })
  })
  return items
})

const activeMediaKey = ref('')
// 画廊随规格变化后回到第一项（旧 key 可能在新画廊里不存在）：媒体列表
// （含视频/图片）任一 key 变化即重置。
watch(
  () => mediaItems.value.map((item) => item.key).join('|'),
  () => {
    activeMediaKey.value = ''
  },
)
const currentMedia = computed(() => {
  if (!mediaItems.value.length) return null
  const selected = mediaItems.value.find((item) => item.key === activeMediaKey.value)
  return selected || mediaItems.value[0]
})
const currentImage = computed(() =>
  currentMedia.value?.type === 'image' ? currentMedia.value.url : '',
)
const currentVideo = computed(() =>
  currentMedia.value?.type === 'video' ? currentMedia.value : null,
)

// 画廊缩略图轨（Joybuy 样式）：轨高与主图一致，超出部分藏起来，
// 底部半透明下拉按钮点开后浮层展开全部缩略图。
const imageEl = ref(null)
const galleryHeight = ref(0)
const thumbsEl = ref(null)
const thumbsToggleEl = ref(null)
const thumbsExpanded = ref(false)
const thumbsOverflow = ref(false)
let imageResizeObserver = null

function measureGalleryHeight() {
  if (!imageEl.value) return
  galleryHeight.value = Math.round(imageEl.value.getBoundingClientRect().height)
  nextTick(measureThumbs)
}

function measureThumbs() {
  if (thumbsExpanded.value) return
  const el = thumbsEl.value
  if (!el) return
  // 桌面是纵向轨道（scrollHeight），≤64rem 改横向滚动（scrollWidth）。
  thumbsOverflow.value =
    el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1
}

async function toggleThumbs(event) {
  // 键盘触发时（click.detail === 0）按钮会因 v-if 换位，展开后把焦点交给新按钮，
  // 避免焦点掉回 body；鼠标点击不主动 focus，免得出现多余的焦点框。
  const viaKeyboard = !event || event.detail === 0
  thumbsExpanded.value = !thumbsExpanded.value
  await nextTick()
  if (viaKeyboard) thumbsToggleEl.value?.focus()
  if (!thumbsExpanded.value) measureThumbs()
}

function selectMedia(item) {
  activeMediaKey.value = item.key
  if (thumbsExpanded.value) {
    thumbsExpanded.value = false
    nextTick(measureThumbs)
  }
}

// 滚动过主图后出现底部购物条；滑回顶部（主图仍在视口内）即消失。
const stickyBarVisible = ref(false)

function onScroll() {
  const el = imageEl.value
  stickyBarVisible.value = Boolean(el) && el.getBoundingClientRect().bottom < 0
}

const stickySpecText = computed(() => {
  const spec = selectedSku.value?.specification || {}
  return Object.values(spec)
    .map((value) => String(value || '').trim())
    .filter(Boolean)
    .join(' / ')
})

// Wishlist on the detail page shares the same session-backed set as the cards.
const { isFavourite, isPending, ensureLoaded, toggle } = useWishlist()
const wishlisted = computed(() => isFavourite(publicId.value))
const wishPending = computed(() => isPending(publicId.value))

// 需求 20.3：入口与右下角 Crisp 客服启动器不重叠 → 入口显示期间隐藏 Crisp
// 挂件（body 类 + 页面级 :global 样式），离开页面或入口消失即恢复。
const CRISP_HIDE_CLASS = 'pdp-merchant-contact'
watch(
  canContactSeller,
  (hidden) => {
    if (typeof document === 'undefined') return
    document.body.classList.toggle(CRISP_HIDE_CLASS, hidden)
  },
  { immediate: true },
)

// 需求 21（批次 Y）：底部购物条出现时 body 挂 pdp-buybar-visible。购物条高
// 68px，全局【客服】（bottom 100）与【联系商家】（bottom 168）都在它上方，
// 不再需要随购物条上移；该类名保留给其它联动规则/后续调整使用。
const BUYBAR_CLASS = 'pdp-buybar-visible'
watch(
  stickyBarVisible,
  (visible) => {
    if (typeof document === 'undefined') return
    document.body.classList.toggle(BUYBAR_CLASS, visible)
  },
  { immediate: true },
)

onMounted(() => {
  ensureLoaded()
  nextTick(() => {
    measureGalleryHeight()
    measureThumbs()
  })
  if (typeof ResizeObserver !== 'undefined' && imageEl.value) {
    imageResizeObserver = new ResizeObserver(measureGalleryHeight)
    imageResizeObserver.observe(imageEl.value)
  }
  onScroll()
  window.addEventListener('scroll', onScroll, { passive: true })
  window.addEventListener('resize', measureGalleryHeight)
})

onBeforeUnmount(() => {
  window.removeEventListener('scroll', onScroll)
  window.removeEventListener('resize', measureGalleryHeight)
  imageResizeObserver?.disconnect()
  imageResizeObserver = null
  if (typeof document !== 'undefined') {
    document.body.classList.remove(CRISP_HIDE_CLASS)
    document.body.classList.remove(BUYBAR_CLASS)
  }
})

watch(
  () => mediaItems.value.length,
  () => nextTick(measureThumbs),
)

// ADR 0001: on the m. host the same detail payload renders the mobile PDP
// (docs/20 §2); the desktop template below is untouched. The mobile
// component is presentational — it receives the resolved state as props and
// emits actions back to the handlers above.
const { isMobileHost } = useMobileView()
// Same active-value basis as the desktop variant buttons (matchSpec).
const selectedSkuSpec = computed(() => matchSpec(selectedSku.value))

const contentSections = computed(() =>
  applySelectedCapacityDeep(
    variantDetailField(
      variantArchive.value,
      'content_sections',
      Array.isArray(data.value?.content_sections) ? data.value.content_sections : [],
    ),
  ),
)
const specificationTables = computed(() =>
  applySelectedCapacityDeep(
    variantDetailField(
      variantArchive.value,
      'specification_tables',
      Array.isArray(data.value?.specification_tables) ? data.value.specification_tables : [],
    ),
  ),
)
// 「重要信息」结构化表格（2026-12-03）：真站是两列表格，后端从原始 DOM
// 表格解析；老数据没有该字段时为空数组，继续按原文本区块渲染。
const importantInfoTables = computed(() =>
  applySelectedCapacityDeep(
    variantDetailField(
      variantArchive.value,
      'important_info_tables',
      Array.isArray(data.value?.important_info_tables) ? data.value.important_info_tables : [],
    ),
  ),
)
const IMPORTANT_INFO_SECTION_TITLES = new Set([
  'important information',
  '重要信息',
  'wichtige informationen',
  'informations importantes',
  'belangrijke informatie',
  '重要情報',
  '중요 정보',
])
function isImportantInfoSection(title) {
  const normalized = String(title || '').trim().toLowerCase()
  return (
    IMPORTANT_INFO_SECTION_TITLES.has(normalized) || normalized.includes('important information')
  )
}
// 有表格时文本版「重要信息」整块抑制，避免同一份数据展示两遍。
const hasImportantInfoSection = computed(() =>
  contentSections.value.some((section) => isImportantInfoSection(section.title)),
)
const aiSummaryText = computed(
  () => variantDetailField(variantArchive.value, 'ai_summary', data.value?.ai_summary || '') || '',
)

// Breadcrumb from the shared category tree: root -> child -> product title
// (the API returns the product's own category slug; every level links to its
// listing page like the real top nav).
const { categories } = useCategoryTree()
const categoryTrail = computed(() => {
  const slug = data.value?.category_slug
  if (!slug) return []
  for (const root of categories.value) {
    if (root.slug === slug) return [root]
    for (const child of root.children || []) {
      if (child.slug === slug) return [root, child]
    }
  }
  return []
})

// 商品自身的 Joybuy 类目（最多两级，如 厨具餐具 / 锅具）；新商品优先展示。
// 历史商品没有 product_category 时回退到上面的本地类目树，避免页面退化。
const productCategoryCrumb = computed(() =>
  Array.isArray(data.value?.category_breadcrumb) ? data.value.category_breadcrumb : [],
)

// 需求 22.1-6：面包屑每一级都可点击。商品类目（product_category）只有源站
// 数字 id；链接优先用后端增量返回的 ``local_slug``（ProductCategory →
// LocalCategory 映射），没有映射时按「父级 + 名称」在本地类目树里定位
// （见 utils/pdpBreadcrumb.js），链接口径 L1 → /minihome/<code>、
// L2 → /c/<slug>（复用 utils/categoryLinks）。类目名优先显示本地化名称
// （源站面包屑是中文原名）。
const breadcrumbNodes = computed(() => {
  const crumbs = productCategoryCrumb.value
  if (!crumbs.length) {
    return categoryTrail.value.map((node) => ({
      key: `trail-${node.slug}`,
      label: categoryName(node),
      to: categoryHref(node),
    }))
  }
  return resolveProductCategoryCrumbs(crumbs, categories.value, categoryName)
})

// 需求 22.1-5 / 23.1-2：商品名下方「评分 | 已售 x+ 件」，评价条数不展示。
// 评分用 review_summary（本地评价优先、爬虫快照兜底）；销量用后端已落库的
// sale_amount，与店铺页/商品卡共用 utils/saleLabel 的同一口径（空值即 0，
// 2026-12-03 用户拍板不再生成任何占位数字）。
// 批次 DA：share_metadata=false 的档案优先用自己的评分/已售快照（缺数据回退）。
const reviewSummary = computed(() =>
  variantReviewSummary(variantArchive.value, data.value?.review_summary || null),
)
const ratingAverage = computed(() => ratingAverageLabel(reviewSummary.value))
const soldAmount = computed(() => variantSoldAmount(variantArchive.value, data.value?.sale_amount))
const soldCount = computed(() => soldCountLabel(soldAmount.value))
// 移动端复用同一份 payload：把档案里的标题/评分/已售/详情覆盖进去，避免
// MobilePDP 读 base data 时「桌面变了、手机没变」。
const displayData = computed(() => {
  if (!variantArchive.value) return data.value
  return {
    ...(data.value || {}),
    title: displayTitle.value,
    review_summary: reviewSummary.value,
    sale_amount: soldAmount.value,
    content_sections: contentSections.value,
    specification_tables: specificationTables.value,
    important_info_tables: importantInfoTables.value,
    ai_summary: aiSummaryText.value,
  }
})
// 需求 23.1-3：已售图标 tooltip，hover 与键盘 focus 都显示。
const soldTipOpen = ref(false)

// Hover zoom: the real site shows an enlarged detail view to the right of
// the main image while the cursor moves over it.
const zoomVisible = ref(false)
const zoomPos = ref({ x: 50, y: 50 })
// The blue dotted selection mask marks the region shown in the zoom panel:
// mask is 40% of the image (1 / 2.5 zoom), centred on the cursor, clamped.
const zoomMaskStyle = ref({})

// 视频不参与放大镜：只有图片媒体才显示悬停缩放。
function onZoomEnter() {
  if (currentImage.value) zoomVisible.value = true
}

function onZoomLeave() {
  zoomVisible.value = false
}

function onZoomMove(event) {
  if (!currentImage.value) return
  const rect = event.currentTarget.getBoundingClientRect()
  const xPct = Math.min(100, Math.max(0, ((event.clientX - rect.left) / rect.width) * 100))
  const yPct = Math.min(100, Math.max(0, ((event.clientY - rect.top) / rect.height) * 100))
  zoomPos.value = { x: xPct, y: yPct }
  const half = 20 // 40% mask, centred on the cursor
  const left = Math.min(100 - half * 2, Math.max(0, xPct - half))
  const top = Math.min(100 - half * 2, Math.max(0, yPct - half))
  zoomMaskStyle.value = { left: `${left}%`, top: `${top}%` }
}

// 服务承诺三项：真站为可展开 accordion（需求 22.1-3）。顺序按真站实测：
// 30 天退货 → 24/7 客户支持 → 厂家保修；行高 54、16px/600，展开正文
// 14px/20、行首无缩进，chevron 旋转 180°。
// 2026-12-01（用户拍板）：「厂家保修1年」只对三个根品类（电子产品 /
// 计算机与配件 / 游戏）下的商品显示，其它品类整条隐藏；白名单见
// utils/pdpGuarantee.js 的 WARRANTY_ROOT_SLUGS。
const productRootSlug = computed(() =>
  resolveProductRootSlug(data.value, categories.value),
)
const showWarranty = computed(() => warrantyEligible(productRootSlug.value))
const guaranteeItems = computed(() => {
  const items = [
    {
      key: 'returns',
      label: t('detail.guaranteeReturns'),
      detail: t('pdp.guaranteeReturnsDetail'),
    },
    {
      key: 'support',
      label: t('detail.guaranteeSupport'),
      detail: t('pdp.guaranteeSupportDetail'),
    },
  ]
  if (showWarranty.value) {
    items.push({
      key: 'warranty',
      label: t('detail.guaranteeWarranty'),
      detail: t('pdp.guaranteeWarrantyDetail'),
    })
  }
  return items
})

const openGuarantee = ref('')

function toggleGuarantee(key) {
  openGuarantee.value = openGuarantee.value === key ? '' : key
}

// 【我们支持】支付图标区（需求文档03 11.8）：真站 PDP footer「We support」行实测
// 复刻（9 个支付 SVG 各 32x20，顺序 = American Express→Klarna）。图标已下载到
// storefront/public/images/pdp-services/ 本地托管（项目铁律：无第三方 CDN）。
const paymentIcons = [
  { src: '/images/pdp-services/payment-american-express.svg', alt: 'American Express' },
  { src: '/images/pdp-services/payment-visa.svg', alt: 'Visa' },
  { src: '/images/pdp-services/payment-mastercard.svg', alt: 'Mastercard' },
  { src: '/images/pdp-services/payment-unionpay.svg', alt: 'UnionPay' },
  { src: '/images/pdp-services/payment-paypal.svg', alt: 'PayPal' },
  { src: '/images/pdp-services/payment-wechat-pay.svg', alt: 'WeChat Pay' },
  { src: '/images/pdp-services/payment-google-pay.svg', alt: 'Google Pay' },
  { src: '/images/pdp-services/payment-apple-pay.svg', alt: 'Apple Pay' },
  { src: '/images/pdp-services/payment-klarna.svg', alt: 'Klarna' },
]

// 2026-12-03：数量支持直接输入（桌面/移动共用同一份 quantity），限 1–99。
// 2026-12-04（优化批次 S6）：改为实时钳制——>99 回 99、0/负数回 1、小数截断，
// 清空时先放行、失焦回 1；+/- 与输入框共用同一份 quantity。
function onQuantityInput(event) {
  const target = event?.target
  const next = resolveQuantityInput(target?.value)
  // 空串先放行（允许用户清空后重输），失焦由 commitQuantity 统一回 1。
  if (next === null) return
  quantity.value = next
  if (target && String(target.value) !== String(next)) target.value = String(next)
}

function commitQuantity(event) {
  const next = clampQuantity(event?.target?.value)
  quantity.value = next
  // 值没变时 Vue 不会重写 DOM（例如输入 0、quantity 本来就是 1），手动回填。
  if (event?.target) event.target.value = String(next)
}

function changeQuantity(delta) {
  quantity.value = Math.max(1, Math.min(MAX_QUANTITY, quantity.value + delta))
}

// 移动端输入框回填：父页 quantity 是唯一数据源，再统一钳制一次。
function setQuantity(value) {
  quantity.value = clampQuantity(value)
}

useHead(() => ({ title: displayTitle.value || 'Product' }))
</script>

<template>
  <MobilePDP
    v-if="isMobileHost"
    :data="displayData"
    :error="error"
    :media-items="mediaItems"
    :offer="offer"
    :price="price"
    :variant-axes="displayAxes"
    :selected-sku="selectedSku"
    :selected-sku-spec="selectedSkuSpec"
    :is-single-sku="isSingleSku"
    :readonly-spec="stickySpecText"
    :quantity="quantity"
    :add-state="addState"
    :wishlisted="wishlisted"
    :wish-pending="wishPending"
    :content-sections="contentSections"
    :specification-tables="specificationTables"
    :important-info-tables="importantInfoTables"
    :family-members="familyMemberList"
    :family-axis-name="familyAxisName"
    :offer-notice="merchantUnavailable ? merchantUnavailableText : ''"
    :offer-notice-action="merchantUnavailable ? t('pdp.viewSelfOperated') : ''"
    :show-warranty="showWarranty"
    @select-variant="selectVariant"
    @change-quantity="changeQuantity"
    @set-quantity="setQuantity"
    @add-to-cart="onAddToCart"
    @buy-now="onBuyNow"
    @toggle-wishlist="toggle(publicId)"
    @go-family-member="goToFamilyMember"
    @view-self-operated="viewSelfOperated"
  />
  <div v-else class="detail-page-bg">
    <AppContainer>
      <div v-if="error" class="detail-state" role="alert">
        <!-- 迭代02：平台下架/商家下架统一提示「商品已下架，无法查看」。 -->
        <p>
          {{
            error?.statusCode === 404
              ? t('product.unavailable')
              : error?.message || t('product.unavailable')
          }}
        </p>
        <NuxtLink to="/">{{ t('detail.continueShopping') }}</NuxtLink>
      </div>

      <section v-else class="detail">
        <!-- Clickable top nav: Home / 商品类目（最多两级）/ product title.
           历史商品没有商品类目时回退到本地类目树（Home / root / child / title）。 -->
        <nav class="detail__crumbs" :aria-label="t('breadcrumb.home')">
          <NuxtLink class="detail__crumb" to="/">{{ t('detail.home') }}</NuxtLink>
          <template v-for="node in breadcrumbNodes" :key="node.key">
            <span class="detail__crumb-sep" aria-hidden="true">/</span>
            <NuxtLink v-if="node.to" class="detail__crumb" :to="node.to">{{ node.label }}</NuxtLink>
            <span v-else class="detail__crumb">{{ node.label }}</span>
          </template>
          <span class="detail__crumb-sep" aria-hidden="true">/</span>
          <span class="detail__crumb detail__crumb--current">{{ displayTitle }}</span>
        </nav>
        <p v-if="data?.brand" class="detail__brandline">{{ data.brand }}</p>
        <h1 class="detail__title">{{ displayTitle }}</h1>

        <!-- 需求 22.1-5 / 23.1-2：商品名下方「评分 | 已售 x+ 件」。评价条数
             按 23.1-2 不展示；评分与已售之间的灰色竖线按用户口径保留。 -->
        <div v-if="data" class="detail__rating" data-testid="pdp-rating">
          <svg class="detail__rating-star" viewBox="0 0 20 20" aria-hidden="true">
            <path
              d="M10 1.6l2.5 5.2 5.7.8-4.1 4 1 5.6-5.1-2.7-5.1 2.7 1-5.6-4.1-4 5.7-.8z"
              fill="currentColor"
            />
          </svg>
          <span class="detail__rating-average">{{ ratingAverage }}</span>
          <!-- 已售为空（没有真实销量数据）时整段不渲染：不编数字、也不用 0 顶替。 -->
          <span v-if="soldCount" class="detail__rating-divider" aria-hidden="true"></span>
          <span
            v-if="soldCount"
            class="detail__sold-block"
            @mouseenter="soldTipOpen = true"
            @mouseleave="soldTipOpen = false"
          >
            <span class="detail__sold" data-testid="pdp-sold">{{
              t('pdp.soldCount', { count: soldCount })
            }}</span>
            <!-- 需求 23.1-3：已售右侧图标，hover / 键盘 focus 显示「销量解读」。
                 真站同位置是 20px 图标按钮，弹层标题「销量解读」（英文站
                 Sales Details），链接 /help/salesdetails。 -->
            <button
              type="button"
              class="detail__sold-tip"
              data-testid="pdp-sold-tip"
              :aria-label="t('pdp.soldTooltipTitle')"
              :aria-describedby="soldTipOpen ? 'pdp-sold-tooltip' : undefined"
              @focus="soldTipOpen = true"
              @blur="soldTipOpen = false"
              @click="soldTipOpen = !soldTipOpen"
            >
              <svg viewBox="0 0 20 20" aria-hidden="true">
                <circle cx="10" cy="10" r="8.25" fill="none" stroke="currentColor" />
                <path
                  d="M10 8.6v5.1"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.6"
                  stroke-linecap="round"
                />
                <circle cx="10" cy="6.1" r="1" fill="currentColor" />
              </svg>
            </button>
            <span
              v-if="soldTipOpen"
              id="pdp-sold-tooltip"
              class="detail__sold-tooltip"
              role="tooltip"
            >
              <strong>{{ t('pdp.soldTooltipTitle') }}</strong>
              <span>{{ t('pdp.soldTooltip') }}</span>
            </span>
          </span>
        </div>

        <div class="detail__main">
          <div
            class="detail__thumbs-rail"
            :style="galleryHeight ? { height: `${galleryHeight}px` } : undefined"
          >
            <div
              ref="thumbsEl"
              class="detail__thumbs"
              :class="{ 'detail__thumbs--expanded': thumbsExpanded }"
            >
              <button
                v-for="(item, index) in mediaItems"
                :key="item.key"
                type="button"
                class="detail__thumb"
                :class="{ 'detail__thumb--active': currentMedia?.key === item.key }"
                :aria-label="
                  item.type === 'video'
                    ? `${displayTitle} video ${index + 1}`
                    : `${displayTitle} thumbnail ${index + 1}`
                "
                @click="selectMedia(item)"
              >
                <img
                  v-if="item.type === 'image' || item.poster"
                  :src="item.type === 'image' ? item.url : item.poster"
                  :alt="
                    item.type === 'video'
                      ? `${displayTitle} video preview`
                      : `${displayTitle} thumbnail ${index + 1}`
                  "
                />
                <span v-else class="detail__thumb-video" aria-hidden="true">▶</span>
                <span v-if="item.type === 'video'" class="detail__thumb-play" aria-hidden="true"
                  >▶</span
                >
              </button>
              <!-- 展开态：细箭头落在浮层底部，透明背景，不遮挡缩略图且可点收起。 -->
              <button
                v-if="thumbsExpanded"
                ref="thumbsToggleEl"
                class="detail__thumbs-toggle detail__thumbs-toggle--inline"
                type="button"
                :aria-expanded="true"
                :aria-label="t('detail.showFewerImages')"
                @click="toggleThumbs"
              >
                <svg
                  class="detail__thumbs-toggle-icon is-open"
                  viewBox="0 0 24 24"
                  width="18"
                  height="18"
                  aria-hidden="true"
                  focusable="false"
                >
                  <path
                    d="m6 9.5 6 6 6-6"
                    fill="none"
                    stroke="currentColor"
                    stroke-width="1.5"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                </svg>
              </button>
            </div>
            <!-- 缩略图溢出：底部整条白渐变遮罩 + 细箭头（无深色块、无阴影）。 -->
            <button
              v-if="thumbsOverflow && !thumbsExpanded"
              ref="thumbsToggleEl"
              class="detail__thumbs-toggle"
              type="button"
              :aria-expanded="false"
              :aria-label="t('detail.showMoreImages')"
              @click="toggleThumbs"
            >
              <svg
                class="detail__thumbs-toggle-icon"
                viewBox="0 0 24 24"
                width="18"
                height="18"
                aria-hidden="true"
                focusable="false"
              >
                <path
                  d="m6 9.5 6 6 6-6"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.5"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                />
              </svg>
            </button>
          </div>

          <div
            ref="imageEl"
            class="detail__image"
            :class="{ 'detail__image--video': currentVideo }"
            @mouseenter="onZoomEnter"
            @mousemove="onZoomMove"
            @mouseleave="onZoomLeave"
          >
            <!-- 视频排在画廊第一位；本地 /media 文件 + 源站封面，不引用 CDN。 -->
            <video
              v-if="currentVideo"
              :key="currentVideo.url"
              class="detail__video"
              :src="currentVideo.url"
              :poster="currentVideo.poster || undefined"
              controls
              playsinline
              preload="metadata"
            >
              Your browser does not support embedded video.
            </video>
            <img
              v-else-if="currentImage"
              :src="currentImage"
              :alt="displayTitle"
              @error="onMainImageError"
            />
            <!-- 2026-12-02（问题 5）：所有图片源都为空时不再留空白块/Skeleton，
                 统一展示本地占位图（站内 SVG，不引 CDN）。 -->
            <img
              v-else
              class="detail__image-fallback"
              :src="PRODUCT_PLACEHOLDER"
              :alt="displayTitle"
              data-placeholder="1"
            />
            <!-- Blue dotted selection mask over the hovered region (real site). -->
            <div
              v-if="zoomVisible && currentImage"
              class="detail__zoom-mask"
              :style="zoomMaskStyle"
              aria-hidden="true"
            ></div>
            <!-- Enlarged detail view shown to the right of the main image on
               hover (real-site magnifier). -->
            <div
              v-if="zoomVisible && currentImage"
              class="detail__zoom"
              :style="{
                backgroundImage: `url(${currentImage})`,
                backgroundPosition: `${zoomPos.x}% ${zoomPos.y}%`,
              }"
              aria-hidden="true"
            ></div>
          </div>

          <div
            class="detail__panel"
            :data-offer-id="offer?.public_id || ''"
            :data-merchant-slug="offer?.merchant?.slug || ''"
          >
            <!-- 需求（2026-11-25）：价格区不再渲染任何促销徽标（如 "70% off"）；
                 后端 offer.promotion_label 保留，仅展示层不展示。 -->
            <div v-if="offer" class="detail__price-block">
              <p class="detail__price">{{ price }}</p>
            </div>
            <!-- 需求 20.1：URL 带入的商家 offer 不在此商品里 → 回落默认并明确提示。 -->
            <p v-if="offerFallbackNotice" class="detail__offer-notice" role="status">
              {{ t('chat.offerFallback') }}
            </p>
            <!-- 2026-12-01 归属修复：商家上下文下该商家不卖当前规格 → 明确提示并
                 禁用加购/直购（默认不回落自营）。用户点「查看自营报价」才回落。 -->
            <p
              v-if="merchantUnavailable"
              class="detail__offer-notice detail__offer-notice--locked"
              role="status"
              data-testid="pdp-merchant-unavailable"
            >
              <span>{{ merchantUnavailableText }}</span>
              <button
                type="button"
                class="detail__offer-fallback"
                data-testid="pdp-view-self-operated"
                @click="viewSelfOperated"
              >
                {{ t('pdp.viewSelfOperated') }}
              </button>
            </p>
            <!-- 需求文档03 11.7：真站 PDP 无库存展示行（实测 var/reco_pdp_20261119/），
                 999+/库存数据字段保留在后端响应里，仅不再渲染。商家上下文下该商家
                 不卖此规格时，由上面的提示解释原因，不再重复「Currently unavailable」 -->
            <p
              v-if="!offer && !merchantUnavailable"
              class="detail__inventory detail__inventory--out"
              role="status"
            >
              {{ t('product.unavailableShort') }}
            </p>

            <!-- 单 SKU/空规格：不做规格交互，只读展示唯一 SKU 的规格值。
                 spec_options 能解析成规格卡时（如只一个 Capacity 值）改走卡片，不重复出文本。 -->
            <p
              v-if="isSingleSku && stickySpecText && !variantAxes.length"
              class="detail__spec-readonly"
            >
              {{ stickySpecText }}
            </p>

            <!-- 批次 DB（Q9）：族内兄弟商品 = 外层「型号/系列」选择；点击整页跳转
                 到兄弟商品（真站做法），并尽量带上同一商家的 ?offer=。 -->
            <div v-if="hasFamilyAxis" class="detail__axis detail__axis--family">
              <h2 class="detail__axis-name">{{ familyAxisName }}</h2>
              <div class="detail__axis-values">
                <button
                  v-for="(member, index) in familyMemberList"
                  :key="member.spu_public_id"
                  type="button"
                  class="detail__variant detail__variant--link"
                  :class="{ 'detail__variant--active': member.is_current }"
                  :aria-current="member.is_current ? 'true' : undefined"
                  :data-family-spu="member.spu_public_id"
                  @click="goToFamilyMember(member)"
                >
                  <span>{{ memberLabel(member, index, familyAxisName) }}</span>
                </button>
              </div>
            </div>

            <div
              v-for="axis in displayAxes"
              :key="axis.name"
              class="detail__axis detail__axis--spec"
            >
              <h2 class="detail__axis-name">
                <span class="detail__axis-label">{{ axis.name }}:</span>
                <span class="detail__axis-selected">{{ axis.selected_label }}</span>
              </h2>
              <div class="detail__axis-values">
                <button
                  v-for="value in axis.values"
                  :key="value.value"
                  type="button"
                  class="detail__variant"
                  :class="[
                    axis.has_image ? 'detail__variant--spec-image' : 'detail__variant--spec',
                    {
                      'detail__variant--active': value.active,
                      'detail__variant--disabled': value.disabled,
                    },
                  ]"
                  :disabled="value.disabled"
                  @click="selectVariant(axis.name, value)"
                >
                  <!-- 文档07 C-04：规格图缺失时回退 SPU 主图（specValueImage），
                       加载失败再回退一次，不留空白/裂图；两者都空 → 本地占位图。 -->
                  <img
                    v-if="axis.has_image"
                    class="detail__variant-image"
                    :src="specValueImage(value) || PRODUCT_PLACEHOLDER"
                    :data-placeholder="specValueImage(value) ? undefined : '1'"
                    alt=""
                    @error="onSpecImageError"
                  />
                  <span class="detail__variant-label">{{ value.value }}</span>
                </button>
              </div>
            </div>

            <!-- 2026-12-01（用户拍板）：PDP 不再展示任何商家归属信息——
                 原「商家」多商家轴（含各商家价格）整块移除，页面只保留默认
                 offer 的价格与购买入口；商家上下文（?offer/&from=merchant）
                 的锁定与守卫逻辑不变，只是不再有切换入口。 -->

            <div class="detail__quantity">
              <span class="detail__quantity-label">{{ t('detail.quantity') }}</span>
              <div class="detail__stepper">
                <button
                  type="button"
                  :aria-label="t('detail.decreaseQty')"
                  @click="changeQuantity(-1)"
                >
                  −
                </button>
                <input
                  class="detail__stepper-input"
                  type="text"
                  inputmode="numeric"
                  maxlength="3"
                  :value="quantity"
                  :aria-label="t('detail.quantity')"
                  @input="onQuantityInput"
                  @change="commitQuantity"
                  @blur="commitQuantity"
                />
                <button
                  type="button"
                  :aria-label="t('detail.increaseQty')"
                  @click="changeQuantity(1)"
                >
                  +
                </button>
              </div>
            </div>

            <button
              class="detail__wish"
              :class="{ 'detail__wish--active': wishlisted }"
              type="button"
              :aria-pressed="wishlisted"
              :disabled="wishPending"
              @click="toggle(publicId)"
            >
              <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
                <path
                  d="M12 20.3 4.8 13a4.9 4.9 0 0 1 0-7 4.9 4.9 0 0 1 7 0l.2.2.2-.2a4.9 4.9 0 0 1 7 0 4.9 4.9 0 0 1 0 7L12 20.3Z"
                  :fill="wishlisted ? 'currentColor' : 'none'"
                  stroke="currentColor"
                  stroke-width="1.6"
                />
              </svg>
              {{ wishlisted ? t('product.removeFromWishlist') : t('product.addToWishlist') }}
            </button>

            <div class="detail__actions">
              <button class="detail__buy" type="button" :disabled="!offer" @click="onBuyNow">
                {{ t('detail.buyNow') }}
              </button>
              <button
                class="detail__add"
                type="button"
                :disabled="!offer?.is_purchasable || addState === 'adding'"
                @click="onAddToCart"
              >
                {{
                  addState === 'added'
                    ? t('detail.addedToCart')
                    : addState === 'error'
                      ? t('detail.couldNotAdd')
                      : t('detail.addToCart')
                }}
              </button>
            </div>

            <!-- 需求 22.1-4：配送与服务承诺（位于 30 天退货上方）。2026-12-01
                 （用户拍板）：「销售及配送方 Sold and shipped by Joybuy」归属
                 行随全站去商家标签一并移除，只保留标题行。 -->
            <section class="detail__promise" data-testid="pdp-delivery-promise">
              <h2 class="detail__promise-title">{{ t('pdp.deliveryTitle') }}</h2>
            </section>

            <!-- 需求 22.1-3：三项服务承诺可点击展开；chevron 展开时旋转。 -->
            <ul class="detail__guarantees">
              <li
                v-for="item in guaranteeItems"
                :key="item.key"
                class="detail__guarantee"
                :class="{ 'detail__guarantee--open': openGuarantee === item.key }"
              >
                <button
                  class="detail__guarantee-summary"
                  type="button"
                  :aria-expanded="openGuarantee === item.key"
                  @click="toggleGuarantee(item.key)"
                >
                  <span>{{ item.label }}</span>
                  <svg
                    class="detail__guarantee-caret"
                    viewBox="0 0 24 24"
                    width="24"
                    height="24"
                    aria-hidden="true"
                  >
                    <path
                      d="M6 9.5l6 6 6-6"
                      fill="none"
                      stroke="currentColor"
                      stroke-width="1.8"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                    />
                  </svg>
                </button>
                <div v-if="openGuarantee === item.key" class="detail__guarantee-detail">
                  <p>{{ item.detail }}</p>
                </div>
              </li>
            </ul>

            <!-- 需求 22.1-1：【我们支持】+ 支付图标紧跟购买区（真站 footer 实测
                 14px/400 #505259、图标 32x20；位置按本轮要求放在右栏购买区下方）。 -->
            <section class="detail__support" aria-labelledby="support-heading">
              <h2 id="support-heading" class="detail__support-title">
                {{ t('pdp.supportTitle') }}
              </h2>
              <ul class="detail__support-icons">
                <li v-for="icon in paymentIcons" :key="icon.alt">
                  <img :src="icon.src" :alt="icon.alt" width="32" height="20" loading="lazy" />
                </li>
              </ul>
            </section>
          </div>
        </div>
      </section>

      <!-- 图文详情：区块标题 -> heading/paragraph 有序块 -> 区块图片。 -->
      <section
        v-if="contentSections.length"
        class="detail__description detail__content"
        aria-labelledby="detail-heading"
      >
        <h2 id="detail-heading">{{ t('detail.productDetails') }}</h2>
        <article
          v-for="(section, sectionIndex) in contentSections"
          :key="`${section.title || 'section'}-${sectionIndex}`"
          class="detail__content-section"
        >
          <h3 v-if="section.title" class="detail__content-title">{{ section.title }}</h3>
          <template v-if="isImportantInfoSection(section.title) && importantInfoTables.length">
            <PdpImportantInfoTable :tables="importantInfoTables" />
          </template>
          <template v-else>
            <template v-for="(block, blockIndex) in section.blocks || []" :key="blockIndex">
              <h4 v-if="block.type === 'heading'" class="detail__content-heading">
                {{ block.text }}
              </h4>
              <p v-else class="detail__content-paragraph">{{ block.text }}</p>
            </template>
            <div v-if="section.images?.length" class="detail__content-images">
              <img
                v-for="(image, imageIndex) in section.images"
                :key="image"
                :src="image"
                :alt="`${section.title || displayTitle} ${imageIndex + 1}`"
                loading="lazy"
                decoding="async"
              />
            </div>
          </template>
        </article>
      </section>

      <!-- 历史商品没有结构化区块时回退到 description 纯文本。 -->
      <section
        v-else-if="data?.description"
        class="detail__description"
        aria-labelledby="detail-heading"
      >
        <h2 id="detail-heading">{{ t('detail.productDetails') }}</h2>
        <p class="detail__description-text">{{ displayDescription }}</p>
      </section>

      <!-- 「重要信息」表格但旧区块已不存在时（回填/源站缺文本块）单独渲染；
           有同名区块时已在上面的循环里原位替换，不会重复。 -->
      <section
        v-if="importantInfoTables.length && !hasImportantInfoSection"
        class="detail__description detail__important-info"
        aria-labelledby="important-info-heading"
      >
        <h2 id="important-info-heading">{{ t('detail.importantInformation') }}</h2>
        <PdpImportantInfoTable :tables="importantInfoTables" />
      </section>

      <!-- 规格参数：每个分组一张两列表格（属性 | 值），行序按源站。 -->
      <section
        v-if="specificationTables.length"
        class="detail__specs"
        aria-labelledby="specs-heading"
      >
        <h2 id="specs-heading">{{ t('detail.specifications') }}</h2>
        <div
          v-for="(table, tableIndex) in specificationTables"
          :key="`${table.title || 'spec'}-${tableIndex}`"
          class="detail__spec-group"
        >
          <h3 v-if="table.title" class="detail__spec-title">{{ table.title }}</h3>
          <table class="detail__spec-table">
            <tbody>
              <tr v-for="(row, rowIndex) in table.rows || []" :key="rowIndex">
                <th scope="row">{{ row.name }}</th>
                <td>{{ row.value }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <!-- 视频也可在详情下方直接播放（画廊第一位仍是同一条视频）。 -->
      <section v-if="videos.length" class="detail__videos" aria-labelledby="videos-heading">
        <h2 id="videos-heading">{{ t('detail.productVideos') }}</h2>
        <div class="detail__video-list">
          <video
            v-for="(video, videoIndex) in videos"
            :key="`${video.url}-${videoIndex}`"
            :src="video.url"
            :poster="video.poster || undefined"
            controls
            playsinline
            preload="metadata"
          >
            Your browser does not support embedded video.
          </video>
        </div>
      </section>

      <!-- 评价区放在页面最后：左侧评分分布，右侧 AI 评价总结（Joybuy 布局）。 -->
      <ProductReviews
        v-if="publicId && data"
        :product-id="publicId"
        :ai-summary="aiSummaryText"
        :review-summary="reviewSummary"
      />

      <!-- 我们支持已移到右栏购买区下方（需求 22.1-1），页面底部不再渲染。 -->

      <!-- 底部吸附购物条：滑过主图区后固定显示，滑回顶部即消失（Joybuy 交互）。 -->
      <div v-if="stickyBarVisible && data" class="buy-bar">
        <div class="buy-bar__inner">
          <img
            v-if="currentImage || gallery[0]?.url"
            class="buy-bar__thumb"
            :src="currentImage || gallery[0]?.url"
            :alt="displayTitle"
          />
          <div class="buy-bar__info">
            <p class="buy-bar__title">{{ displayTitle }}</p>
            <p v-if="stickySpecText" class="buy-bar__spec">{{ stickySpecText }}</p>
          </div>
          <p v-if="price" class="buy-bar__price">{{ price }}</p>
          <div class="buy-bar__actions">
            <button class="buy-bar__buy" type="button" :disabled="!offer" @click="onBuyNow">
              {{ t('detail.buyNow') }}
            </button>
            <button
              class="buy-bar__add"
              type="button"
              :disabled="!offer?.is_purchasable || addState === 'adding'"
              @click="onAddToCart"
            >
              {{
                addState === 'added'
                  ? t('detail.addedToCart')
                  : addState === 'error'
                    ? t('detail.couldNotAdd')
                    : t('detail.addToCart')
              }}
            </button>
          </div>
        </div>
      </div>

      <!-- 需求 20.3：PDP 右下角【联系商家】（2026-11-27 起与【客服】同款：
           贴右边缘、80 宽、图标 24 在上文字 12px 在下，纵向堆在【客服】上方）。
           入口显示期间 Crisp 启动器由 body 类隐藏，避免与业务按钮在右下角重叠。 -->
      <button
        v-if="canContactSeller"
        class="detail__contact"
        type="button"
        data-testid="pdp-contact-seller"
        :aria-label="contactSellerLabel"
        @click="chatOpen = true"
      >
        <svg viewBox="0 0 20 20" width="24" height="24" aria-hidden="true">
          <path
            d="M3 4.5h14v9H8.5L5 16.5v-3H3z"
            fill="none"
            stroke="currentColor"
            stroke-width="1.4"
            stroke-linejoin="round"
          />
        </svg>
        <span>{{ t('chat.contactSeller') }}</span>
      </button>

      <MerchantChatPanel
        :open="chatOpen"
        :merchant="chatMerchant"
        :product="publicId"
        @close="chatOpen = false"
        @blocked="onChatBlocked"
      />

      <!-- Purchase gate popup (requirement 6-6): non-whitelisted accounts. -->
      <Teleport to="body">
        <div v-if="showGatePopup" class="gate-popup" role="dialog" aria-modal="true">
          <div class="gate-popup__backdrop" @click="showGatePopup = false"></div>
          <div class="gate-popup__card">
            <p class="gate-popup__text">{{ t('gate.message') }}</p>
            <button class="gate-popup__ok" type="button" @click="showGatePopup = false">
              {{ t('gate.confirm') }}
            </button>
          </div>
        </div>
      </Teleport>
    </AppContainer>
  </div>
</template>

<style scoped>
.detail-page-bg {
  /* Detail page area is white, full-bleed (real site). */
  margin-top: 0;
  margin-inline: calc(50% - 50vw);
  background: #ffffff;
}

.detail {
  margin-block: var(--space-4);
}

/* Top nav: Home / categories / product, clickable like the real site
   (real 16px/500, gap 8, margin-bottom 16). */
.detail__crumbs {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 24px;
  margin-bottom: 16px;
  overflow: hidden;
  white-space: nowrap;
  font-size: 16px;
  font-weight: 500;
  color: #1a1a1a;
}

.detail__crumb {
  color: #1a1a1a;
  text-decoration: none;
}

.detail__crumb:hover {
  text-decoration: underline;
}

.detail__crumb--current {
  cursor: default;
}

.detail__crumb-sep {
  color: var(--colour-muted);
}

.detail__brandline {
  margin: 0;
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-semibold);
  color: #1a1a1a;
}

/* Full-width 24px/700 title (docs/12 §6 baseline). */
.detail__title {
  margin: var(--space-2) 0 var(--space-4);
  font-size: 1.5rem;
  font-weight: var(--font-weight-bold);
  line-height: var(--line-height-tight);
}

/* 需求 22.1-5 / 23.1-2：商品名下方「评分 | 已售」，真站 16px/400 黑字、
   行高 38px；不再显示评价条数。 */
.detail__rating {
  display: flex;
  align-items: center;
  min-height: 38px;
  margin: -8px 0 12px;
  font-size: 16px;
  line-height: 24px;
  color: #1a1a1a;
}

.detail__rating-star {
  width: 16px;
  height: 16px;
  margin-right: 4px;
  color: #1a1a1a;
}

.detail__rating-average {
  margin-right: 8px;
}

/* 用户口径：评分与已售之间保留灰色竖线（真站同位置也有 divisionLine）。 */
.detail__rating-divider {
  flex: none;
  width: 1px;
  height: 14px;
  margin: 0 8px 0 0;
  background: #e0e1e5;
}

/* 需求 23.1-3：已售文案 + 右侧 20px 图标 + hover/focus tooltip。 */
.detail__sold-block {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.detail__sold-tip {
  display: inline-flex;
  width: 20px;
  height: 20px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 0;
  background: none;
  color: #757a82;
  cursor: pointer;
}

.detail__sold-tip svg {
  width: 18px;
  height: 18px;
}

.detail__sold-tip:hover,
.detail__sold-tip:focus-visible {
  color: #1a1a1a;
}

.detail__sold-tip:focus-visible {
  outline: 2px solid #1a1a1a;
  outline-offset: 1px;
  border-radius: 50%;
}

.detail__sold-tooltip {
  position: absolute;
  top: calc(100% + 6px);
  left: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: max-content;
  max-width: min(320px, 70vw);
  padding: 8px 10px;
  border: 1px solid #e0e1e5;
  border-radius: 6px;
  background: var(--colour-white, #ffffff);
  box-shadow: 0 4px 16px rgb(0 0 0 / 12%);
  color: #505259;
  font-size: 12px;
  line-height: 18px;
  font-weight: 400;
  z-index: 30;
}

.detail__sold-tooltip strong {
  color: #1a1a1a;
  font-size: 12px;
  font-weight: 600;
}

/* Real layout: 56px thumb rail, fluid main image, 671px buy panel. */
.detail__main {
  display: grid;
  grid-template-columns: 56px minmax(0, 1fr) 671px;
  gap: var(--space-4);
  /* 缩略图轨高度由 JS 对齐主图（不是整行高度，右侧面板通常更高）。 */
  align-items: start;
}

.detail__thumbs-rail {
  position: relative;
  width: 56px;
  min-height: 0;
}

.detail__thumbs {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  height: 100%;
  max-height: 100%;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: none;
}

.detail__thumbs::-webkit-scrollbar {
  display: none;
}

/* 展开态：缩略图浮层压在页面上，点选后自动收起。 */
.detail__thumbs--expanded {
  position: absolute;
  top: 0;
  left: 0;
  z-index: 20;
  height: auto;
  /* 图片很多时面板内部滚动，保证底部「收起」箭头始终在可视区内。 */
  max-height: min(70vh, 40rem);
  overflow-y: auto;
  overscroll-behavior: contain;
  padding: var(--space-2);
  border-radius: var(--radius-md);
  background: var(--colour-surface);
  box-shadow: 0 12px 28px rgb(0 0 0 / 18%);
}

/* 底部整条白渐变遮罩 + 细箭头：贴满缩略图轨宽度，不用深色胶囊/阴影/blur。 */
.detail__thumbs-toggle {
  position: absolute;
  right: 0;
  bottom: 0;
  left: 0;
  z-index: 5;
  display: flex;
  width: 100%;
  height: 36px;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  background: linear-gradient(to bottom, rgb(255 255 255 / 0%), var(--colour-surface) 65%);
  color: #1a1a1a;
  cursor: pointer;
}

.detail__thumbs-toggle:hover {
  color: #000;
}

.detail__thumbs-toggle:focus-visible {
  outline: 2px solid #1a1a1a;
  outline-offset: 2px;
}

.detail__thumbs-toggle-icon {
  display: block;
  width: 18px;
  height: 18px;
  transition: transform 160ms ease;
}

.detail__thumbs-toggle-icon.is-open {
  transform: rotate(180deg);
}

/* 展开态：箭头贴着浮层可视底部（面板内滚动时保持可见），透明背景不挡缩略图。 */
.detail__thumbs-toggle--inline {
  position: sticky;
  bottom: 0;
  flex: none;
  width: 100%;
  height: 28px;
  margin-top: var(--space-1);
  background: transparent;
}

.detail__thumb {
  position: relative;
  flex: none;
  width: 56px;
  height: 56px;
  padding: 0;
  border: 2px solid var(--colour-border);
  border-radius: 4px;
  background: var(--colour-surface);
  cursor: pointer;
  overflow: hidden;
}

.detail__thumb--active {
  border-color: var(--colour-text);
}

.detail__thumb img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

/* 没有封面图的视频缩略图：深色底 + 播放三角。 */
.detail__thumb-video {
  display: flex;
  width: 100%;
  height: 100%;
  align-items: center;
  justify-content: center;
  background: #1a1a1a;
  color: var(--colour-white);
  font-size: 1.125rem;
}

.detail__thumb-play {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--colour-white);
  font-size: 1.125rem;
  text-shadow: 0 1px 4px rgb(0 0 0 / 60%);
  pointer-events: none;
}

/* 需求 22.1-7：主图圆角（真站 wrapper radius 16px）+ 背景 #F5F5F5。
   圆角加在图片本身而非容器 overflow:hidden，否则悬停放大层会被裁掉。 */
.detail__image {
  position: relative;
  border-radius: 16px;
  background: #f5f5f5;
}

.detail__image img {
  display: block;
  width: 100%;
  aspect-ratio: 1;
  border-radius: 16px;
  object-fit: cover;
  background: #f5f5f5;
}

/* 画廊视频：与主图同尺寸，完整显示不裁切（竖屏视频也不变形）。 */
.detail__video {
  display: block;
  width: 100%;
  aspect-ratio: 1;
  border-radius: 16px;
  background: #000000;
  object-fit: contain;
}

/* Blue dotted selection mask (real-site hover affordance): 40% box, dense
 * blue dot grid over a translucent blue wash. */
.detail__zoom-mask {
  position: absolute;
  width: 40%;
  aspect-ratio: 1;
  z-index: 5;
  pointer-events: none;
  background-color: rgb(26 115 232 / 14%);
  background-image: radial-gradient(rgb(0 102 255 / 60%) 1px, transparent 1.5px);
  background-size: 7px 7px;
}

/* Enlarged hover view: 2.5x detail panel floated over the buy panel side. */
.detail__zoom {
  position: absolute;
  top: 0;
  left: calc(100% + 16px);
  width: 100%;
  aspect-ratio: 1;
  z-index: 20;
  border: 1px solid var(--colour-border);
  border-radius: 8px;
  background-color: #eeeff0;
  background-repeat: no-repeat;
  background-size: 250%;
  pointer-events: none;
  box-shadow: var(--shadow-overlay);
}

.detail__image-placeholder {
  aspect-ratio: 1;
}

/* 缺图占位：与主图同尺寸、同圆角，不依赖媒体库/CDN。 */
.detail__image-fallback {
  background: #f5f6fa;
  object-fit: contain;
}

/* Buy panel: price, variants, stepper, dual CTA, guarantee rows. */
.detail__panel {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4);
  border-radius: var(--radius-md);
  background: var(--colour-surface);
  box-shadow: rgb(0 0 0 / 4%) 0 2px 12px 0;
}

.detail__price-block {
  display: flex;
  align-items: baseline;
  gap: var(--space-3);
}

.detail__price {
  color: var(--colour-accent);
  font-size: var(--font-size-3xl);
  font-weight: var(--font-weight-bold);
}

.detail__inventory {
  color: var(--colour-success);
  font-weight: var(--font-weight-semibold);
}

.detail__inventory--out {
  color: var(--colour-error);
}

/* 单 SKU/空规格：只读规格展示（无交互按钮）。 */
.detail__spec-readonly {
  margin: 0;
  font-size: var(--font-size-md);
  color: var(--colour-text-secondary);
}

.detail__axis-name {
  font-size: var(--font-size-sm);
  text-transform: capitalize;
  color: var(--colour-muted);
}

.detail__axis-values {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-top: var(--space-2);
}

.detail__variant {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  min-height: 44px;
  padding: 0 var(--space-4);
  border: 1px solid var(--colour-border-strong);
  border-radius: var(--radius-md);
  background: var(--colour-surface);
  cursor: pointer;
  font: inherit;
}

.detail__variant-image {
  width: 28px;
  height: 28px;
  border-radius: var(--radius-sm);
  object-fit: cover;
}

/* 文档07 C-04：SPU 主图也加载失败时藏图，不显示裂图占位。 */
.detail__variant-image--broken {
  display: none;
}

.detail__variant--active {
  border-color: var(--colour-accent);
  color: var(--colour-accent);
  background: var(--colour-accent-soft);
  font-weight: var(--font-weight-semibold);
}

/* --- 规格轴（真站 imageDimensionItem / seriesDimension 实测复刻）---------
   数值来源：var/pdp_spec_ui_20261127/measurements.md（1440 宽 getComputedStyle）。
   真站按「该维度有没有规格图」二选一渲染：图片卡 80×103（图 72×72 在上、名在下）
   或文字胶囊（padding 8px 12px）。选中态只换边框色 + 字重 600，底色/文字色不变。
   作用域限定 --spec，避免影响族轴（--family）与商家轴（--merchant）。 */
.detail__axis--spec {
  padding: 12px 0;
}

.detail__axis--spec .detail__axis-name {
  color: #1a1a1a;
  font-size: 16px;
  font-weight: 500;
  line-height: 22px;
  text-transform: none;
  margin-bottom: 12px;
}

.detail__axis--spec .detail__axis-label {
  margin-right: 4px;
}

.detail__axis--spec .detail__axis-selected {
  font-weight: 600;
}

.detail__axis--spec .detail__axis-values {
  gap: 8px;
  margin-top: 0;
}

/* 图片型：竖向卡片，图在上、名在下。 */
.detail__variant--spec-image {
  flex-direction: column;
  align-items: center;
  gap: 0;
  width: 80px;
  min-height: 36px;
  padding: 3px;
  border-color: transparent;
  border-radius: 4px;
  background: #f5f6fa;
  color: #1a1a1a;
}

.detail__variant--spec-image .detail__variant-image {
  width: 72px;
  height: 72px;
  border-radius: 3px;
  object-fit: contain;
  background: #fff;
}

.detail__variant--spec-image .detail__variant-label {
  width: 100%;
  margin-top: 3px;
  padding: 0 8px;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
  text-align: center;
  overflow: visible;
  white-space: normal;
  word-break: break-word;
}

/* 文字型：只有名称的胶囊。 */
.detail__variant--spec {
  gap: 0;
  min-height: 36px;
  padding: 8px 12px;
  border-color: transparent;
  border-radius: 4px;
  background: #f5f6fa;
  color: #1a1a1a;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
}

.detail__variant--spec-image:hover,
.detail__variant--spec:hover {
  background: rgba(0, 16, 71, 0.06);
}

/* 选中态：边框 #1a1a1a、字重 600；底色与文字色保持未选中值。 */
.detail__variant--spec-image.detail__variant--active,
.detail__variant--spec.detail__variant--active {
  border-color: #1a1a1a;
  background: #f5f6fa;
  color: #1a1a1a;
}

.detail__variant--spec.detail__variant--active {
  font-weight: 600;
}

.detail__variant--spec-image.detail__variant--active .detail__variant-label {
  font-weight: 600;
}

/* 2026-12-03（第二轮需求 A2）：不可购组合置灰——其它轴当前选中值 + 该值拼不出
   任何可售 SKU 时渲染为禁用态（仍展示，不可点击）。沿用规格按钮体系：底色更浅、
   文字/图片弱化，hover 不变化。 */
.detail__variant--spec.detail__variant--disabled,
.detail__variant--spec-image.detail__variant--disabled,
.detail__variant--spec.detail__variant--disabled:hover,
.detail__variant--spec-image.detail__variant--disabled:hover {
  border-color: transparent;
  background: #f7f7f9;
  color: #b7b9bf;
  cursor: not-allowed;
}

.detail__variant--spec-image.detail__variant--disabled .detail__variant-image {
  opacity: 0.4;
}

.detail__variant--spec-image.detail__variant--disabled .detail__variant-label {
  color: #b7b9bf;
}

/* 批次 DB（Q9）：族内兄弟商品（整页跳转）与商家轴按钮。 */
.detail__variant--link {
  text-decoration: none;
}

.detail__variant--merchant {
  flex-direction: column;
  align-items: flex-start;
  gap: 0;
  padding: 6px var(--space-4);
}

.detail__merchant-price {
  color: var(--colour-muted);
  font-size: var(--font-size-xs);
}

/* 真站 dpCounter_counterBoxWrapper 实测：padding 12px 0，label margin-bottom 12px
   （需求文档03 11.7，var/reco_pdp_20261119/measurement.md）。 */
.detail__quantity {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: 12px 0;
}

.detail__quantity-label {
  color: var(--colour-muted);
  font-size: var(--font-size-sm);
}

.detail__stepper {
  display: inline-flex;
  align-items: center;
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-sm);
  overflow: hidden;
}

.detail__stepper button {
  width: 34px;
  height: 34px;
  border: 0;
  background: var(--colour-surface-soft);
  cursor: pointer;
  font-size: 1rem;
}

.detail__stepper button:hover {
  background: var(--colour-hover);
}

/* 2026-12-03：数量改为可输入（限 1–99），外观与原来的只读数值一致。 */
.detail__stepper-input {
  width: 47px;
  height: 34px;
  min-width: 47px;
  border: 0;
  background: #f5f7fa;
  color: inherit;
  font: inherit;
  font-size: var(--font-size-sm);
  font-weight: var(--font-weight-bold);
  text-align: center;
  -moz-appearance: textfield;
}

.detail__stepper-input:focus {
  outline: 2px solid var(--colour-border-strong, #9aa4b2);
  outline-offset: -2px;
}

.detail__stepper-input::-webkit-outer-spin-button,
.detail__stepper-input::-webkit-inner-spin-button {
  -webkit-appearance: none;
  margin: 0;
}

/* 三段间距按真站实测调大（需求文档03 11.7）：真站相邻区块 12px + 数量块自带
   padding 12px 0 → 数量→收藏视觉 24px、收藏→按钮区 12px（原 8px）。 */
.detail__actions {
  display: flex;
  gap: var(--space-2);
  margin-top: 12px;
}

.detail__wish {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  width: 100%;
  min-height: 44px;
  margin-top: 12px;
  border: 1px solid var(--colour-border-strong);
  border-radius: 4px;
  background: var(--colour-surface);
  color: var(--colour-text);
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
}

.detail__wish:hover:not(:disabled) {
  background: var(--colour-surface-muted);
}

.detail__wish--active {
  border-color: var(--colour-accent);
  color: var(--colour-accent);
  background: var(--colour-accent-soft);
}

.detail__wish:disabled {
  cursor: progress;
  opacity: 0.65;
}

/* Buy now / Add to cart: 48px, radius 4, real hover shades (#D14335/#282828). */
.detail__buy,
.detail__add {
  flex: 1;
  min-height: 48px;
  border: 0;
  border-radius: 4px;
  color: var(--colour-white);
  font-size: 1.125rem;
  font-weight: var(--font-weight-bold);
  cursor: pointer;
}

.detail__buy {
  background: #e1251b;
}

.detail__buy:hover:not(:disabled) {
  background: #d14335;
}

.detail__add {
  background: #1a1a1a;
}

.detail__add:hover:not(:disabled) {
  background: #282828;
}

.detail__buy:disabled,
.detail__add:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* 需求 22.1-4 / 23.1-1：配送与服务承诺。真站 section padding 8px 0、标题
   24px/600 line-height 48（销售方行 2026-12-01 随全站去商家标签移除）。
   横线按 23.1-1：只在【配送与服务承诺】顶部一条（真站独立分隔元素
   0.5px #E0E1E5 margin 12px 0；这里用等价的 1px border + 12px 上下留白，
   见 HANDOFF 0bp）。 */
.detail__promise {
  margin-top: 12px;
  padding: 12px 0 0;
  border-top: 1px solid #e0e1e5;
}

.detail__promise-title {
  margin: 0;
  font-size: 24px;
  font-weight: 600;
  line-height: 48px;
  color: #1a1a1a;
}

/* 需求 22.1-3 / 23.1-1：服务承诺 accordion。真站行高 54、16px/600、右内边距
   16，展开正文 14px/400 line-height 20、底部留白 20，chevron 展开旋转 180°。
   23.1-1：承诺行之间、列表上下都不画横线（真站承诺行本身无 border）。 */
.detail__guarantees {
  list-style: none;
  margin: 0;
  padding: 0;
}

.detail__guarantee-summary {
  display: flex;
  width: 100%;
  min-height: 54px;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px 0 0;
  border: 0;
  background: none;
  color: #1a1a1a;
  font: inherit;
  font-size: 16px;
  font-weight: 600;
  line-height: 22px;
  text-align: left;
  cursor: pointer;
}

.detail__guarantee-caret {
  flex: none;
  transition: transform 180ms ease;
}

.detail__guarantee--open .detail__guarantee-caret {
  transform: rotate(180deg);
}

.detail__guarantee-detail p {
  margin: 0;
  padding: 0 16px 20px 0;
  color: #1a1a1a;
  font-size: 14px;
  font-weight: 400;
  line-height: 20px;
  white-space: pre-line;
}

/* 需求 22.1-1：我们支持 + 支付图标（真站 footer_footerPay 实测：标题
   14px/400 #505259 margin-right 16px，图标各 32x20），现位于右栏购买区下方。 */
/* 需求 22.1-1 / 23.1-1：我们支持 + 支付图标（真站 footer_footerPay 实测：
   标题 14px/400 #505259 margin-right 16px，图标各 32x20）。横线按 23.1-1
   只在这一块顶部一条（与【配送与服务承诺】顶部同规格）。 */
.detail__support {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px 0;
  margin-top: 12px;
  padding: 12px 0 0;
  border-top: 1px solid #e0e1e5;
}

.detail__support-title {
  margin: 0 16px 0 0;
  font-size: 14px;
  font-weight: var(--font-weight-regular);
  color: #505259;
}

.detail__support-icons {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.detail__support-icons img {
  display: block;
}

.detail__description {
  margin-block: var(--space-8);
  padding: var(--space-6);
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-lg);
  background: var(--colour-surface);
}

.detail__description p {
  margin-top: var(--space-3);
  color: var(--colour-text-secondary);
}

.detail__description-text {
  white-space: pre-line;
}

/* --- 图文详情（区块 -> heading/paragraph -> 图片） --- */
.detail__content-section + .detail__content-section {
  margin-top: var(--space-8);
  padding-top: var(--space-6);
  border-top: 1px solid var(--colour-border);
}

.detail__content-title {
  font-size: var(--font-size-xl);
  font-weight: var(--font-weight-bold);
  color: #1a1a1a;
}

/* 子标题：比正文大一号、加粗、加黑（docs/14 §7.7，与 Joybuy 一致）。 */
.detail__content-heading {
  margin-top: var(--space-5);
  font-size: var(--font-size-lg);
  font-weight: var(--font-weight-bold);
  color: #1a1a1a;
}

.detail__content-paragraph {
  position: relative;
  margin-top: var(--space-3);
  padding-left: 1.1em;
  color: var(--colour-text-secondary);
  white-space: pre-line;
}

/* 段落前加「·」项目符号（对应富文本里的「-」列表项渲染效果）。 */
.detail__content-paragraph::before {
  content: '·';
  position: absolute;
  left: 0.15em;
  color: var(--colour-text);
  font-weight: var(--font-weight-bold);
}

.detail__content-images {
  display: grid;
  /* 与 Joybuy 一致：一张图占一行，但按原图宽度显示、左对齐，不放大
     （功能需求迭代文档03 §24；真站 .Image_longImageWrap > .Image_longImage 实测行为）。 */
  grid-template-columns: minmax(0, 1fr);
  justify-items: start;
  gap: var(--space-4);
  margin-top: var(--space-4);
}

.detail__content-images img {
  display: block;
  /* 原图窄于容器时保持原宽（左对齐、右侧留白）；宽于容器时才等比缩到容器宽。 */
  width: auto;
  max-width: 100%;
  height: auto;
  border-radius: var(--radius-md);
  background: var(--colour-surface-muted);
}

/* --- 底部吸附购物条（滑过主图区后出现） --- */
.buy-bar {
  position: fixed;
  right: 0;
  bottom: 0;
  left: 0;
  z-index: 40;
  /* Joybuy 底部吸附条实测高度 68px（m.joybuy.co.uk bottomBarFloor）。 */
  height: 68px;
  border-top: 1px solid var(--colour-border);
  background: rgb(255 255 255 / 97%);
  box-shadow: 0 -6px 18px rgb(0 0 0 / 8%);
}

.buy-bar__inner {
  display: flex;
  width: 100%;
  max-width: var(--container-max);
  height: 100%;
  align-items: center;
  gap: var(--space-4);
  margin-inline: auto;
  padding-inline: var(--container-pad);
}

.buy-bar__thumb {
  width: 48px;
  height: 48px;
  flex: none;
  border: 1px solid var(--colour-border);
  border-radius: 4px;
  object-fit: cover;
}

.buy-bar__info {
  min-width: 0;
  flex: 1;
}

.buy-bar__title {
  overflow: visible;
  color: #1a1a1a;
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-bold);

  white-space: normal;
  word-break: break-word;
}

.buy-bar__spec {
  margin-top: 2px;
  overflow: visible;
  color: var(--colour-text-secondary);
  font-size: var(--font-size-sm);

  white-space: normal;
  word-break: break-word;
}

.buy-bar__price {
  flex: none;
  color: var(--colour-text);
  font-size: 1.25rem;
  font-weight: var(--font-weight-bold);
}

.buy-bar__actions {
  display: flex;
  flex: none;
  gap: var(--space-2);
}

.buy-bar__buy,
.buy-bar__add {
  min-width: 148px;
  height: 40px;
  padding-inline: var(--space-4);
  border: none;
  border-radius: 4px;
  color: var(--colour-white);
  font-size: var(--font-size-md);
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
}

.buy-bar__buy {
  background: var(--colour-accent);
}

.buy-bar__add {
  background: #1a1a1a;
}

.buy-bar__buy:disabled,
.buy-bar__add:disabled {
  cursor: not-allowed;
  opacity: 0.45;
}

@media (max-width: 48rem) {
  .buy-bar__inner {
    gap: var(--space-2);
  }

  .buy-bar__thumb {
    width: 40px;
    height: 40px;
  }

  .buy-bar__spec {
    display: none;
  }

  .buy-bar__price {
    font-size: var(--font-size-md);
  }

  .buy-bar__buy,
  .buy-bar__add {
    min-width: 0;
    height: 40px;
    padding-inline: var(--space-3);
    font-size: var(--font-size-sm);
  }
}

/* --- 规格参数：每组一张两列表格 --- */
.detail__specs {
  margin-block: var(--space-8);
  padding: var(--space-6);
  border: 1px solid var(--colour-border);
  border-radius: var(--radius-lg);
  background: var(--colour-surface);
}

.detail__spec-group {
  margin-top: var(--space-5);
}

.detail__spec-title {
  margin-bottom: var(--space-2);
  font-size: var(--font-size-lg);
  font-weight: var(--font-weight-bold);
  color: #1a1a1a;
}

.detail__spec-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--font-size-md);
}

.detail__spec-table th,
.detail__spec-table td {
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--colour-border);
  text-align: left;
  vertical-align: top;
}

.detail__spec-table tbody th {
  width: 32%;
  background: var(--colour-surface-soft);
  color: var(--colour-text);
  font-weight: var(--font-weight-semibold);
}

.detail__spec-table tbody td {
  color: var(--colour-text-secondary);
}

/* --- 详情下方视频 --- */
.detail__videos {
  margin-block: var(--space-8);
}

.detail__video-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: var(--space-4);
  margin-top: var(--space-4);
}

.detail__video-list video {
  display: block;
  width: 100%;
  border-radius: var(--radius-md);
  background: #000000;
}

.detail-state {
  margin-block: var(--space-12);
  text-align: center;
}

/* 需求 20.1：商家 offer 未命中时的回落提示（浅橙底，不抢占商品主信息）。 */
.detail__offer-notice {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid #f3c9a2;
  border-radius: 6px;
  background: #fff6ec;
  color: #8a4b12;
  font-size: var(--font-size-sm);
}

/* 2026-12-01 归属修复：商家不卖当前规格时，提示 + 显式的「查看自营报价」入口。 */
.detail__offer-notice--locked {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.detail__offer-fallback {
  padding: 4px 10px;
  border: 1px solid currentcolor;
  border-radius: var(--radius-pill);
  background: transparent;
  color: inherit;
  font: inherit;
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
}

.detail__offer-fallback:hover {
  background: rgb(138 75 18 / 8%);
}

/* 需求 20.3：PDP 右下角【联系商家】浮动入口。
   2026-11-27 用户要求：样式与全站右下角【客服】入口完全同款
   （SupportChatLauncher 的 .support-chat__launcher，真站 #jdi-floating-toolbar
   实测）：贴右边缘 right 0、宽 80、白底、1px rgba(0,0,0,.059) 左边框（无右边框）、
   圆角 8px 0 0 8px、图标 24px 在上、文字 12px 在下、hover 仅文字下划线。
   位置：与【客服】（bottom 100、高 60，顶边 160）纵向堆叠，底边 168（留 8px gap），
   两者不重叠；底部购物条只有 68px 高，两者都在它上方，无需随购物条上移。 */
.detail__contact {
  position: fixed;
  right: 0;
  bottom: 168px;
  z-index: 45;
  box-sizing: border-box;
  display: inline-flex;
  width: 80px;
  /* 与【客服】同宽同款：单行文案（如 联系商家）渲染 62px（图标 24 + gap 4 +
     文字 16 + 内边距 16 + 边框 2，与客服按钮 60px 只差 2px 的可视误差）；
     EN 的 Contact seller 在 80px 宽内必然折两行 → 按内容变高（78）。
     图标/字号/内边距/边框/圆角都与客服完全一致。 */
  min-height: 60px;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: auto;
  gap: 4px;
  padding: 8px 5px;
  border: 1px solid rgb(0 0 0 / 5.9%);
  border-right: none;
  border-radius: 8px 0 0 8px;
  background: #fff;
  box-shadow: none;
  color: #1a1a1a;
  font: inherit;
  font-size: 12px;
  line-height: 16px;
  white-space: normal;
  cursor: pointer;
  transition: bottom 160ms ease;
}

.detail__contact svg {
  flex: none;
}

.detail__contact span {
  font-size: 12px;
  line-height: 16px;
  text-align: center;
}

.detail__contact:hover {
  background: #fff;
  text-decoration: underline;
}

.detail__contact:focus-visible {
  outline: 2px solid var(--colour-focus-ring);
  outline-offset: 2px;
}

/* 小屏（≤40rem，例如 375 宽窗口）与【客服】同步收窄到 72 宽：
   客服 bottom 84（顶边 144），入口底边 152 保持 8px gap。 */
@media (max-width: 40rem) {
  .detail__contact {
    bottom: 152px;
    width: 72px;
  }
}

/* 入口显示期间隐藏 Crisp 启动器，避免与业务按钮在右下角重叠。 */
:global(body.pdp-merchant-contact #crisp-chatbox),
:global(body.pdp-merchant-contact .crisp-client) {
  display: none !important;
}

/* Blocking gate popup (docs/12 §6 新增元素). */
.gate-popup {
  position: fixed;
  inset: 0;
  z-index: 70;
  display: flex;
  align-items: center;
  justify-content: center;
}

.gate-popup__backdrop {
  position: absolute;
  inset: 0;
  background: rgba(0, 0, 0, 0.45);
}

.gate-popup__card {
  position: relative;
  width: min(400px, calc(100vw - 2rem));
  padding: var(--space-6);
  border-radius: var(--radius-lg);
  background: var(--colour-surface);
  text-align: center;
  box-shadow: var(--shadow-overlay);
}

.gate-popup__text {
  margin: 0 0 var(--space-5);
  font-size: var(--font-size-md);
  color: var(--colour-text);
}

.gate-popup__ok {
  min-height: 44px;
  padding: 0 var(--space-8);
  border: 0;
  border-radius: 4px;
  background: var(--colour-text);
  color: var(--colour-white);
  font: inherit;
  font-weight: var(--font-weight-semibold);
  cursor: pointer;
}

@media (max-width: 64rem) {
  .detail__main {
    grid-template-columns: 1fr;
  }

  /* 窄屏缩略图改横向滚动，不再受主图高度约束。 */
  .detail__thumbs-rail {
    width: 100%;
    height: auto !important;
  }

  .detail__thumbs {
    flex-direction: row;
    height: auto;
    max-height: none;
    overflow-x: auto;
    overflow-y: hidden;
  }

  /* 横向轨道：遮罩改到右侧，箭头指向右（仍无深色块）。 */
  .detail__thumbs-toggle {
    top: 0;
    right: 0;
    bottom: 0;
    left: auto;
    width: 44px;
    height: auto;
    background: linear-gradient(to right, rgb(255 255 255 / 0%), var(--colour-surface) 65%);
  }

  .detail__thumbs-toggle:not(.detail__thumbs-toggle--inline) .detail__thumbs-toggle-icon {
    transform: rotate(-90deg);
  }

  /* 横向模式下展开浮层换行铺满可视宽度，箭头落在末尾。 */
  .detail__thumbs--expanded {
    width: min(calc(100vw - 2rem), 34rem);
    max-height: 70vh;
    flex-wrap: wrap;
    overflow-y: auto;
  }

  .detail__thumbs-toggle--inline {
    width: 100%;
    height: 28px;
  }
}
</style>
