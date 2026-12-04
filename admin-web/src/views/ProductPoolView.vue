<script setup>
import { computed, onMounted, reactive, ref } from 'vue'

import AppDrawer from '@/components/AppDrawer.vue'
import AppModal from '@/components/AppModal.vue'
import AppPicker from '@/components/AppPicker.vue'
import EmptyState from '@/components/EmptyState.vue'
import ImageLightbox from '@/components/ImageLightbox.vue'
import ImageUploader from '@/components/ImageUploader.vue'
import AppPager from '@/components/AppPager.vue'
import AppToast from '@/components/AppToast.vue'
import StatusTag from '@/components/StatusTag.vue'
import { adminWrite } from '@/composables/useAdminApi'
import { useToast } from '@/composables/useToast'
import { apiRequest } from '@/lib/api'
import { formatUsd } from '@/lib/money'
import {
  categoryFilterParam,
  childCategoryOptions as filterChildCategoryOptions,
  parentCategoryOptions,
} from '@/lib/productPoolCategories'
import { uniqueSpuOptions } from '@/lib/productOptions'

const { notify } = useToast()

// 2026-12-03 用户口径：「全部商品」= ACTIVE + DRAFT（已下架只在「已下架」tab）。
// 后端 status 参数支持逗号分隔多值，前端把空 key 映射成这两个状态。
const ALL_PRODUCT_STATUSES = 'ACTIVE,DRAFT'

// 2026-12-04：tab 同时映射「SPU 状态」与「行级池状态」。
// 【下架此规格】只把该 SKU 的 ACTIVE Offer 置平台下架，**不改 SPU 状态**
// （2026-11-29 Q13=A），所以只按 status 过滤时下架后的行仍留在「全部商品/可售」。
// 各 tab 的 pool_status 口径（与行内「池状态」列同义）：
//   全部商品 = LISTED + UNLISTED（= 排除平台已下架）
//   可售     = LISTED
//   已下架   = SPU INACTIVE（整品下架）**或** PLATFORM_REMOVED（规格下架），
//              用 status_match=any 让后端把两个条件改成 OR，两类都能找回并恢复
//   草稿     = LISTED + UNLISTED
const STATUS_TABS = [
  {
    key: '',
    label: '全部商品',
    status: ALL_PRODUCT_STATUSES,
    poolStatus: 'LISTED,UNLISTED',
  },
  { key: 'ACTIVE', label: '可售', status: 'ACTIVE', poolStatus: 'LISTED' },
  {
    key: 'INACTIVE',
    label: '已下架',
    status: 'INACTIVE',
    poolStatus: 'PLATFORM_REMOVED',
    statusMatch: 'any',
  },
  { key: 'DRAFT', label: '草稿', status: 'DRAFT', poolStatus: 'LISTED,UNLISTED' },
]

const state = reactive({
  status: '',
  q: '',
  // 品类筛选分两级：先选一级（categoryParent），可直接查；再选二级（category）
  // 则按二级精确查。两者都为空 = 全部品类。
  categoryParent: '',
  category: '',
  page: 1,
  items: [],
  meta: { total: 0, page_size: 20, has_next: false },
  loading: false,
  error: '',
})

// 当前 tab（state.status 存的是 tab key，不是请求里的 status 值）。
function currentTab() {
  return STATUS_TABS.find((tab) => tab.key === state.status) || STATUS_TABS[0]
}

// 商品池的 ACTIVE 表示「可售」，与店铺的「接单中」不是同一个语义。
// [文案, 色调]：可售=绿、已下架=灰、草稿=橙（StatusTag 支持数组形态）。
const PRODUCT_STATUS_LABELS = {
  ACTIVE: ['可售', 'ok'],
  INACTIVE: ['已下架', ''],
  DRAFT: ['草稿', 'warn'],
}

// 池状态（规格级，来自后端 pool_status）：决定行内按钮是【下架】还是【恢复】。
// 注意它和上面的「商品状态」不是一回事：商品状态是 SPU 主档，池状态看的是该规格
// 在所有商家有没有在售报价。
const POOL_STATUS_LABELS = {
  LISTED: ['在售', 'ok'],
  PLATFORM_REMOVED: ['平台已下架', 'warn'],
  UNLISTED: ['未上架', ''],
}

const categories = ref([])
// 文档 04 M10：品类筛选的【未分类】选项。保留值与后端 POOL_CATEGORY_UNCATEGORIZED
// 一致；口径是 SPU 主类目为空（不是爬取类目映射失败）。
const UNCATEGORIZED_VALUE = '__uncategorized__'
// 筛选下拉只展示父类目（二级类目不展示）；后端按子树匹配，选父类目同样能查到子类目商品。
const parentCategories = computed(() => parentCategoryOptions(categories.value))

// 已选一级品类下的二级品类：只列它的子节点；未选一级时为空（二级下拉禁用）。
const filterChildCategories = computed(() =>
  filterChildCategoryOptions(categories.value, state.categoryParent),
)

// 换一级品类时清空二级（否则会带着旧一级的子类目去查新一级，必然查空）。
function onCategoryParentChange() {
  state.category = ''
  load(true)
}

function onCategoryChildChange() {
  load(true)
}

// 2026-11-28 可搜索下拉框：筛选改为选商品（名称/UUID 均可搜，服务端分页搜索）。
// 商品池 2 万+，禁止全量拉取。
// A-01/G-05：关键字原样上送，去空格归一化由后端统一处理，前端不预加工（不 trim 成"无关键词"
// 的替代处理、也不 diy compact）。
function fetchProductFilterOptions(q, page) {
  const params = new URLSearchParams({ page: String(page) })
  if (q) params.set('q', q)
  // 池接口现在一行一个规格：选择器按 SPU 去重（否则同商品重复出项）。
  return apiRequest(`/products?${params.toString()}`).then(uniqueSpuOptions)
}

// A-02：点【查询】一律以输入框当前值（草稿）发请求，下拉候选不拦截提交。
// 2026-12-03 统一口径：选中候选只回填输入框，不触发列表查询；列表只由
// 【查询】/回车触发（候选下拉本身仍边输边搜）。
const productPicker = ref(null)
const searching = ref(false)

async function submitSearch() {
  if (searching.value) return
  searching.value = true
  const typed = productPicker.value?.getQuery()
  // 选中候选后 getQuery 为空：不要用空串覆盖已选中的商品编号。
  if (typeof typed === 'string' && (typed || !state.q)) state.q = typed
  try {
    await load(true)
  } finally {
    searching.value = false
  }
}

const detail = ref(null)
const detailLoading = ref(false)
// 详情抽屉里的规格表：一行一个 SKU（含池状态、在售商家数）。
const detailSkus = ref([])

// 一行一个规格（SKU），**不再合并单元格**（2026-12-01 用户口径）。
// 后端本来就是一 SKU 一行（排序：未分类标记 → spu_id 倒序 → sku_id），同一 SPU
// 的行在列表里连续；这里只标出「新商品的第一行」，用来画一条浅色分隔线，
// 不重新聚合、不折叠，商品名/品类/价格/状态逐行如实重复显示。
const tableRows = computed(() =>
  (state.items || []).map((row, index) => ({
    row,
    groupStart: index === 0 || (state.items[index - 1]?.id || null) !== row.id,
  })),
)

function rowKey(row) {
  return `${row.id}:${row.sku_id || 'spu'}`
}

// 规格级价格：sku_price / sku_cost 由该规格自己的商家报价算出（自营报价优先，
// 其次该规格最低在售价，最后 SPU 建议价兜底）；price / cost 仍是 SPU 建议价，
// 只在无规格占位行（该商品还没有任何 SKU）时才有意义。
function rowPrice(row) {
  return row.sku_price ?? row.price
}

function rowCost(row) {
  return row.sku_cost ?? row.cost
}

// 成本价不是平台自己的数字时如实标注来源，避免把商家报价成本当成平台成本。
const COST_SOURCE_HINTS = {
  OFFER: '商家报价成本',
  SPU: '商品建议成本',
}

function costHint(row) {
  return COST_SOURCE_HINTS[row.sku_cost_source] || ''
}

// 详情抽屉画廊：爬虫导入的媒体库画廊在前，手工图片兜底（编辑弹窗仍只用手工 images）。
const detailGallery = computed(() => {
  if (detail.value?.gallery?.length) return detail.value.gallery
  return detail.value?.images || []
})

// A2-10 / X2-02：商品图（列表缩略图、详情画廊、图文详情、规格图）统一进图片查看器。
const box = reactive({ open: false, images: [], index: 0 })
function openLightbox(images, index = 0) {
  const list = (Array.isArray(images) ? images : [images])
    .map((url) => String(url || '').trim())
    .filter(Boolean)
  if (!list.length) return
  Object.assign(box, { open: true, images: list, index })
}

// X2-03：筛选后无结果与真的没有商品要分开。
const hasFilters = computed(() => Boolean(state.status || state.q.trim() || state.category))

// 爬到的商品类目（最多两级），如「厨具餐具 / 锅具」。
const productCategoryText = computed(() =>
  (detail.value?.product_category || []).map((item) => item.name).join(' / '),
)

const editorOpen = ref(false)
const editorBusy = ref(false)
const editorError = ref('')
const editorId = ref('')
const editor = reactive({
  name: '',
  category: '',
  merchant_category: '',
  price: '',
  // A-07：SPU 现价成本价只读展示用（弹窗内不可编辑），仅用于「零售价 < 成本价」提示。
  cost: '',
  description: '',
  activity: false,
  status: 'ACTIVE',
  images: [],
  specs: [],
  // 图文详情（content_sections）人工编辑：结构与后端契约一致
  // [{title, blocks: [{type: 'heading'|'paragraph', text}], images}]。
  sections: [],
  sectionsLoading: false,
})

// 父品类 = 后端 11 个一级本地类目（与购物端顶部类目同一数据源），名称直接取
// LocalCategory.name_zh，避免管理端再维护一份会走样的中文名（2026-12-02 用户口径：
// 管理端一级品类名必须与购物端逐一对应，如「小家电」已改为「家用电器」）。
// 接口失败时才用这份兜底，顺序与购物端一致。
const MERCHANT_CATEGORY_FALLBACK = [
  { value: 'HOME', label: '家居生活' },
  { value: 'ELECTRONICS', label: '电子产品' },
  { value: 'BEAUTY', label: '美妆' },
  { value: 'SMALL_APPLIANCE', label: '家用电器' },
  { value: 'HEALTH', label: '健康保健' },
  { value: 'COMPUTER', label: '计算机与配件' },
  { value: 'APPAREL', label: '服装与配饰' },
  { value: 'OUTDOOR', label: '户外运动' },
  { value: 'PET', label: '宠物' },
  { value: 'BABY', label: '母婴童玩' },
  { value: 'GAMES', label: '游戏与配件' },
]

const merchantCategoryOptions = computed(() => {
  const options = parentCategories.value
    .filter((item) => item.merchant_category)
    .map((item) => ({
      value: item.merchant_category,
      label: item.name_zh || item.name_en || item.name || item.merchant_category,
    }))
  return options.length ? options : MERCHANT_CATEGORY_FALLBACK
})

// 「商家端品类（父）」→「子品类」联动：子品类只列所选父类目下的二级类目。
const selectedParentCategory = computed(
  () =>
    parentCategories.value.find((item) => item.merchant_category === editor.merchant_category) ||
    null,
)

const childCategoryOptions = computed(() => {
  const parent = selectedParentCategory.value
  const options = parent
    ? categories.value
        .filter((item) => item.depth === 1 && item.parent_id === parent.id)
        .sort((a, b) => (a.sort_order ?? 0) - (b.sort_order ?? 0))
    : []
  // 历史数据可能还挂在父类目本身或另一个父类目下，保留当前值避免静默清空。
  const current = categories.value.find((item) => item.id === editor.category)
  if (current && !options.some((item) => item.id === current.id)) {
    options.unshift({ ...current, legacy: true })
  }
  return options
})

function onMerchantCategoryChange() {
  const parent = selectedParentCategory.value
  const valid =
    parent &&
    categories.value.some(
      (item) => item.id === editor.category && item.depth === 1 && item.parent_id === parent.id,
    )
  if (!valid) editor.category = ''
}

async function load(resetPage = false) {
  if (resetPage) state.page = 1
  state.loading = true
  state.error = ''
  try {
    const params = new URLSearchParams({ page: String(state.page) })
    // tab → 请求条件：SPU 状态 + 行级池状态（口径见 STATUS_TABS 上方注释）。
    const tab = currentTab()
    params.set('status', tab.status)
    // 2026-12-04 用户口径「下架 ≠ 删除」：浏览态按 tab 的池状态收窄（默认不显示
    // 平台已下架的规格），但**搜索态必须能查到**——否则在「全部商品」里搜一个
    // 刚被下架的商品会得到 0 条，用户会以为商品被删了。因此 q 非空时不带
    // pool_status，只保留 tab 的 status。
    // 「已下架」tab 例外：它的 pool_status 与 status 是 OR（status_match=any），
    // 去掉 pool_status 会让「规格级平台下架但 SPU 仍 ACTIVE」的行搜不到，
    // 所以该 tab 无论是否搜索都保持原条件。
    if (tab.statusMatch || !state.q) {
      params.set('pool_status', tab.poolStatus)
      if (tab.statusMatch) params.set('status_match', tab.statusMatch)
    }
    const categoryParam = categoryFilterParam(state.categoryParent, state.category)
    if (categoryParam) params.set('category', categoryParam)
    // A-01：原样上送（空串不上送 = 无关键词），归一化交给后端。
    if (state.q) params.set('q', state.q)
    const payload = await apiRequest(`/products?${params}`)
    state.items = payload.items
    state.meta = payload
  } catch (error) {
    state.error = error.message
  } finally {
    state.loading = false
  }
}

async function loadCategories() {
  try {
    const payload = await apiRequest('/categories')
    categories.value = payload.items
  } catch {
    categories.value = []
  }
}

async function openDetail(row) {
  detail.value = null
  detailLoading.value = true
  detailSkus.value = []
  try {
    // 详情接口的 skus[] 只有 id/规格/状态（平台下架只体现在 Offer 上），
    // 所以再用同一条商品池接口按 SPU 编号取规格级行（pool_status / 在售商家数）。
    // 两次请求并行；规格行接口失败时详情仍然可用，只是规格表退化为无池状态。
    const [payload, poolPayload] = await Promise.all([
      apiRequest(`/products/${row.id}`),
      apiRequest(`/products?q=${encodeURIComponent(row.id)}&page_size=100`).catch(() => null),
    ])
    detail.value = payload.product
    detailSkus.value = buildDetailSkus(payload.product, poolPayload)
  } catch (error) {
    state.error = error.message
  } finally {
    detailLoading.value = false
  }
}

// 规格表数据：优先用规格级列表行（含池状态与在售商家数），
// 接口失败时回退详情 skus[]（如实显示「—」，不伪造池状态）。
function buildDetailSkus(product, poolPayload) {
  const rows = (poolPayload?.items || []).filter((item) => item.id === product?.id && item.sku_id)
  if (rows.length) {
    return rows.map((item) => ({
      sku_id: item.sku_id,
      label: item.spec_label || '—',
      // 规格级价格：同一商品不同规格价格不同，必须逐规格显示。
      price: item.sku_price ?? item.price,
      price_source: item.sku_price_source || '',
      pool_status: item.pool_status || '',
      stores: item.stores,
      active_offer_count: item.active_offer_count,
      platform_removed_offer_count: item.platform_removed_offer_count,
      sku_status: item.sku_status || '',
    }))
  }
  return (product?.skus || []).map((sku) => ({
    sku_id: sku.id,
    label: specLabelFromSpecification(sku.specification),
    price: null,
    price_source: '',
    pool_status: '',
    stores: null,
    active_offer_count: null,
    platform_removed_offer_count: null,
    sku_status: sku.status || '',
  }))
}

function specLabelFromSpecification(specification) {
  if (!specification || typeof specification !== 'object') return '—'
  const parts = Object.entries(specification)
    .filter(([, value]) => value !== null && value !== '')
    .map(([name, value]) => `${name}: ${value}`)
  return parts.length ? parts.join(' · ') : '—'
}

async function openEditor(row = null) {
  editorId.value = row?.id || ''
  editor.name = row?.name || ''
  editor.category = row?.category?.id || ''
  editor.merchant_category = row?.merchant_category || ''
  editor.price = row?.price || ''
  editor.cost = row?.cost ?? ''
  editor.description = row?.description || ''
  editor.activity = Boolean(row?.activity)
  editor.status = row?.status || 'ACTIVE'
  editor.images = [...(row?.images || [])]
  editor.specs = (row?.specs || []).map((item) => ({ ...item }))
  if (editor.specs.length === 0) editor.specs.push({ name: '', value: '' })
  // 图文详情：列表接口不带完整区块，编辑时按商品 ID 再拉一次详情；
  // 新建商品从空白开始。
  editor.sections = []
  editor.sectionsLoading = false
  editorError.value = ''
  editorOpen.value = true
  if (row?.id) {
    editor.sectionsLoading = true
    try {
      const payload = await apiRequest(`/products/${row.id}`)
      editor.sections = normalizeSections(payload.product?.content_sections || [])
    } catch (error) {
      editorError.value = error.message
    } finally {
      editor.sectionsLoading = false
    }
  }
}

// 把爬虫/后端返回的 content_sections 规整成编辑器可绑定的结构。
function normalizeSections(sections) {
  return (Array.isArray(sections) ? sections : []).map((section) => ({
    title: section?.title || '',
    blocks: (Array.isArray(section?.blocks) ? section.blocks : [])
      .filter((block) => block && typeof block.text === 'string')
      .map((block) => ({
        type: block.type === 'heading' ? 'heading' : 'paragraph',
        text: block.text,
      })),
    images: Array.isArray(section?.images) ? [...section.images] : [],
  }))
}

function addSection() {
  editor.sections.push({ title: '', blocks: [], images: [] })
}

function removeSection(index) {
  editor.sections.splice(index, 1)
}

function addBlock(sectionIndex, type) {
  editor.sections[sectionIndex]?.blocks.push({ type, text: '' })
}

function removeBlock(sectionIndex, blockIndex) {
  editor.sections[sectionIndex]?.blocks.splice(blockIndex, 1)
}

function moveBlock(sectionIndex, blockIndex, delta) {
  const blocks = editor.sections[sectionIndex]?.blocks
  if (!blocks) return
  const target = blockIndex + delta
  if (target < 0 || target >= blocks.length) return
  const [item] = blocks.splice(blockIndex, 1)
  blocks.splice(target, 0, item)
}

// 提交前清洗：去掉空文本块与完全空白的区块（后端会做同样的校验）。
function buildContentSections() {
  return editor.sections
    .map((section) => ({
      title: (section.title || '').trim(),
      blocks: section.blocks
        .filter((block) => block.text.trim())
        .map((block) => ({ type: block.type, text: block.text.trim() })),
      images: (section.images || []).filter(Boolean),
    }))
    .filter((section) => section.title || section.blocks.length || section.images.length)
}

function addSpec() {
  editor.specs.push({ name: '', value: '' })
}

function removeSpec(index) {
  editor.specs.splice(index, 1)
}

async function saveProduct() {
  editorBusy.value = true
  editorError.value = ''
  // 成本价不再由弹窗维护（爬虫商品没有成本价，商家上架按折扣折算），
  // PATCH 不带 cost 键即保持原值不动。
  const payload = {
    name: editor.name,
    category: editor.category || null,
    merchant_category: editor.merchant_category,
    price: editor.price,
    description: editor.description,
    activity: editor.activity,
    status: editor.status,
    images: editor.images.filter(Boolean).slice(0, 5),
    specs: editor.specs.filter((item) => item.name.trim() && item.value.trim()),
  }
  const sections = buildContentSections()
  // 只有确实编辑了区块才发 content_sections：空列表不发送，
  // 避免「误清空」后被导入器永久忽略人工内容（manual 不会被爬虫覆盖）。
  if (editorId.value && sections.length) {
    payload.content_sections = sections
  }
  try {
    let productId = editorId.value
    const isNew = !productId
    if (productId) {
      await adminWrite(`/products/${productId}`, payload, 'PATCH')
    } else {
      const created = await adminWrite('/products', payload)
      productId = created.product?.id || ''
    }
    // 图文详情走同一个 PATCH 契约；新建商品要先拿到 ID 再补写图文详情。
    if (productId && !editorId.value && sections.length) {
      await adminWrite(`/products/${productId}`, { content_sections: sections }, 'PATCH')
    }
    editorOpen.value = false
    // 零售价低于成本价也允许保存（后端只记审计，不做任何界面提示）。
    notify(isNew ? '商品已创建。' : '商品已保存。')
    await load()
    if (productId && detail.value?.id === productId) {
      await openDetail({ id: productId })
    }
  } catch (error) {
    editorError.value = error.message
  } finally {
    editorBusy.value = false
  }
}

// ---- 下架 / 恢复 ------------------------------------------------------------
// 两种粒度必须在文案上区分清楚（避免误操作）：
//   sku     = 规格级：只作用于这一个 SKU 在所有商家的在售报价；
//   product = 整品级：作用于该 SPU 主档状态，并级联该商品全部规格的全部商家。
const pendingAction = ref(null)
const actionBusy = ref(false)
const actionError = ref('')

function askSkuAction(row, action) {
  actionError.value = ''
  pendingAction.value = { kind: 'sku', action, row }
}

function askProductAction(row, action) {
  actionError.value = ''
  pendingAction.value = { kind: 'product', action, row }
}

const pendingTitle = computed(() => {
  const pending = pendingAction.value
  if (!pending) return ''
  if (pending.kind === 'sku') {
    return pending.action === 'unpublish' ? '下架此规格' : '恢复此规格'
  }
  return pending.action === 'unpublish' ? '整品下架' : '整品上架'
})

async function confirmAction() {
  const pending = pendingAction.value
  if (!pending) return
  actionBusy.value = true
  actionError.value = ''
  try {
    if (pending.kind === 'sku') {
      const payload = await adminWrite(`/skus/${pending.row.sku_id}/actions`, {
        action: pending.action,
      })
      notify(skuActionMessage(payload?.sku, pending.action), skippedTone(payload?.sku))
    } else {
      const payload = await adminWrite(`/products/${pending.row.id}/actions`, {
        action: pending.action,
      })
      notify(productActionMessage(payload?.product, pending.action))
    }
    pendingAction.value = null
    // 刷新当前页；详情抽屉开着就一起刷新（规格池状态要跟着变）。
    const openId = detail.value?.id
    await load()
    if (openId === pending.row.id) await openDetail({ id: openId })
  } catch (error) {
    actionError.value = error.message
  } finally {
    actionBusy.value = false
  }
}

function skippedTone(sku) {
  return (sku?.skipped_offers ?? 0) > 0 ? 'warn' : 'ok'
}

function skuActionMessage(sku, action) {
  const label = sku?.label || '该规格'
  const changed = sku?.changed_offers ?? 0
  const skipped = sku?.skipped_offers ?? 0
  const skipText = skipped ? `，跳过 ${skipped} 条（商家非接单中）` : ''
  if (action === 'unpublish') {
    if (!changed) return `规格「${label}」当前没有在售报价，未产生改动${skipText}。`
    return `已下架规格「${label}」：${changed} 条在售报价已平台下架${skipText}。`
  }
  if (!changed) return `规格「${label}」没有可恢复的平台下架报价${skipText}。`
  return `已恢复规格「${label}」：${changed} 条报价恢复在售${skipText}。`
}

function productActionMessage(product, action) {
  const name = product?.name || '该商品'
  if (action === 'unpublish') {
    return `已整品下架「${name}」：级联平台下架 ${product?.cascade_removed_offers ?? 0} 条在售报价（全部规格）。`
  }
  return `已整品上架「${name}」：恢复 ${product?.activated_offers ?? 0} 条报价（全部规格）。`
}

function categoryLabel(category) {
  if (!category) return '未分类'
  return category.name_zh || category.name_en || category.name
}

function selectStatus(key) {
  state.status = key
  load(true)
}

function resetFilters() {
  state.q = ''
  state.categoryParent = ''
  state.category = ''
  state.status = ''
  // 下拉框里的关键字草稿一并清空，否则下一次点【查询】会把它又提交上来。
  productPicker.value?.reset()
  load(true)
}

const clearPoolFilters = resetFilters

function goPage(page) {
  state.page = page
  load()
}

function closeDetail() {
  detail.value = null
  detailLoading.value = false
  detailSkus.value = []
}

onMounted(() => {
  loadCategories()
  load()
})
</script>

<template>
  <section>
    <div class="page-intro">
      <div>
        <h1>商品池管理</h1>
        <p>
          维护平台商品的品类、图片、规格、价格与可售性。商品池复用主档
          SPU，商家上架时在此取成本价快照。
        </p>
        <p class="page-intro__note">
          列表<strong>一行一个规格（SKU）</strong>：同一商品的多个规格各占一行，商品名与价格逐行如实显示
          （价格取该规格的商家报价，自营报价优先），不做合并单元格；
          「池状态」看的是该规格在所有商家有没有在售报价，与商品主档状态不是一回事。
        </p>
      </div>
      <div class="page-intro__actions">
        <button type="button" class="btn btn--primary" @click="openEditor()">新增商品</button>
      </div>
    </div>

    <div class="panel">
      <div class="tabs">
        <button
          v-for="tab in STATUS_TABS"
          :key="tab.key"
          type="button"
          :class="{ 'is-active': state.status === tab.key }"
          @click="selectStatus(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>

      <div class="toolbar">
        <!-- A-02：候选只是候选——【查询】读输入框当前值，选中候选则立即查询。 -->
        <AppPicker
          ref="productPicker"
          v-model="state.q"
          :fetcher="fetchProductFilterOptions"
          placeholder="选择商品（名称 / 商品编号搜索）"
          :option-meta="(option) => (option.price ? formatUsd(option.price) : '')"
          @submit="submitSearch"
        />
        <select
          v-model="state.categoryParent"
          aria-label="一级品类"
          title="先选一级品类，可直接查询该品类下全部商品"
          @change="onCategoryParentChange"
        >
          <option value="">全部品类</option>
          <option :value="UNCATEGORIZED_VALUE">未分类</option>
          <option v-for="item in parentCategories" :key="item.id" :value="item.id">
            {{ item.name_zh || item.name_en || item.name }}
          </option>
        </select>
        <select
          v-model="state.category"
          aria-label="二级品类"
          title="可选：在已选一级品类下再按二级品类筛选"
          :disabled="
            !state.categoryParent ||
            state.categoryParent === UNCATEGORIZED_VALUE ||
            !filterChildCategories.length
          "
          @change="onCategoryChildChange"
        >
          <option value="">全部二级品类</option>
          <option v-for="item in filterChildCategories" :key="item.id" :value="item.id">
            {{ item.name_zh || item.name_en || item.name }}
          </option>
        </select>
        <button type="button" class="btn" :disabled="searching || state.loading" @click="submitSearch">
          {{ searching || state.loading ? '查询中…' : '查询' }}
        </button>
        <button type="button" class="btn" @click="resetFilters">重置</button>
      </div>

      <!-- 2026-12-04「下架 ≠ 删除」：浏览态隐藏、搜索态可查，必须让运营知道去哪找。 -->
      <p v-if="state.status !== 'INACTIVE'" class="pool-hint">
        浏览时隐藏平台已下架的商品；直接搜索（名称 / 商品编号）仍能查到，也可切换到【已下架】查看。
      </p>

      <p v-if="state.error" class="notice notice--error" style="margin: 16px 20px">
        {{ state.error }}
      </p>

      <div class="data-table-wrap">
        <table class="data-table pool-table">
          <colgroup>
            <col class="pool-col-product" />
            <col class="pool-col-spec" />
            <col class="pool-col-category" />
            <col class="pool-col-price" />
            <col class="pool-col-stores" />
            <col class="pool-col-pool-status" />
            <col class="pool-col-status" />
            <col class="pool-col-actions" />
          </colgroup>
          <thead>
            <tr>
              <th>商品</th>
              <th>规格</th>
              <th>品类</th>
              <th>价格（成本 / 零售）</th>
              <th>商家在售数</th>
              <th>池状态</th>
              <th>商品状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <!-- 一行 = 一个规格（SKU）；不合并单元格，同一商品的行连续排列并用
                 浅色分隔线分块（用户口径：多规格必须拆成多行，价格逐规格显示）。 -->
            <tr
              v-for="entry in tableRows"
              :key="rowKey(entry.row)"
              :class="{ 'pool-row--group-start': entry.groupStart }"
            >
              <td class="pool-cell-product">
                <div class="pool-product">
                  <img
                    v-if="entry.row.images?.length"
                    :src="entry.row.images[0]"
                    alt="商品图片"
                    class="thumb thumb--clickable"
                    @click="openLightbox(entry.row.images, 0)"
                  />
                  <div class="pool-product__text">
                    <span class="cell-strong" :title="entry.row.name">{{ entry.row.name }}</span>
                    <!-- 2026-11-27 全站编号改造：商品编号（UUID，商品回退 UUID 后）整号展示。 -->
                    <span class="cell-sub"
                      >{{ entry.row.id
                      }}<template v-if="entry.row.activity"> · 活动商品</template></span
                    >
                    <span v-if="entry.row.has_detail" class="pool-badges">
                      <span class="badge-mini">图文 {{ entry.row.section_count }}</span>
                      <span v-if="entry.row.spec_table_count" class="badge-mini"
                        >表格 {{ entry.row.spec_table_count }}</span
                      >
                      <span v-if="entry.row.video_count" class="badge-mini"
                        >视频 {{ entry.row.video_count }}</span
                      >
                    </span>
                  </div>
                </div>
              </td>
              <td class="pool-cell-spec">
                <span v-if="entry.row.sku_id" class="cell-strong">{{
                  entry.row.spec_label || '—'
                }}</span>
                <span v-else class="pool-cell-spec__empty">无规格</span>
                <span class="cell-sub">{{
                  entry.row.sku_id ? `规格编号 ${entry.row.sku_id}` : '该商品没有任何规格'
                }}</span>
              </td>
              <td>
                <!-- 文档 04 M10：未分类商品行给可识别标记，便于运营批量归类。 -->
                <span v-if="!entry.row.category" class="tag tag--warn">未分类</span>
                <template v-else>{{ categoryLabel(entry.row.category) }}</template>
              </td>
              <td class="num">
                <span>{{ formatUsd(rowPrice(entry.row)) }}</span>
                <span class="cell-sub">
                  {{
                    formatUsd(rowCost(entry.row)) === '—'
                      ? '成本 —'
                      : `成本 ${formatUsd(rowCost(entry.row))}`
                  }}
                </span>
                <span v-if="costHint(entry.row)" class="cell-sub pool-cost-source">
                  {{ costHint(entry.row) }}
                </span>
              </td>
              <td class="num">
                <span>{{ entry.row.stores }}</span>
                <span class="cell-sub">在售报价 {{ entry.row.active_offer_count ?? 0 }} 条</span>
              </td>
              <td>
                <StatusTag :value="entry.row.pool_status" :labels="POOL_STATUS_LABELS" />
                <span v-if="entry.row.platform_removed_offer_count" class="cell-sub"
                  >平台下架 {{ entry.row.platform_removed_offer_count }} 条</span
                >
              </td>
              <td>
                <StatusTag :value="entry.row.status" :labels="PRODUCT_STATUS_LABELS" />
              </td>
              <td>
                <div class="row-actions">
                  <button type="button" class="btn btn--sm" @click="openDetail(entry.row)">
                    详情
                  </button>
                  <!-- 编辑改的是 SPU 主档（名称/品类/价格/图片/图文详情），与规格无关，
                         所以每一行都保留入口，不因拆行而失去。 -->
                  <button type="button" class="btn btn--sm" @click="openEditor(entry.row)">
                    编辑
                  </button>
                  <template v-if="entry.row.sku_id">
                    <button
                      v-if="entry.row.pool_status === 'LISTED'"
                      type="button"
                      class="btn btn--sm btn--danger"
                      @click="askSkuAction(entry.row, 'unpublish')"
                    >
                      下架此规格
                    </button>
                    <button
                      v-else-if="entry.row.pool_status === 'PLATFORM_REMOVED'"
                      type="button"
                      class="btn btn--sm"
                      @click="askSkuAction(entry.row, 'publish')"
                    >
                      恢复此规格
                    </button>
                  </template>
                  <!-- 2026-12-03：整品下架 / 整品上架在每一行都保留（作用于该 SPU
                       全部规格）。与规格级按钮视觉上分组，避免误点。 -->
                  <span class="row-actions__divider" aria-hidden="true"></span>
                  <button
                    v-if="entry.row.status === 'ACTIVE'"
                    type="button"
                    class="btn btn--sm btn--danger"
                    @click="askProductAction(entry.row, 'unpublish')"
                  >
                    整品下架
                  </button>
                  <button
                    v-else
                    type="button"
                    class="btn btn--sm"
                    @click="askProductAction(entry.row, 'publish')"
                  >
                    整品上架
                  </button>
                </div>
              </td>
            </tr>
            <tr v-if="!state.loading && state.items.length === 0">
              <td colspan="8">
                <EmptyState
                  :variant="state.error ? 'error' : hasFilters ? 'filtered' : 'empty'"
                  :title="state.error || hasFilters ? '' : '还没有商品。'"
                  @action="state.error ? load(true) : clearPoolFilters()"
                />
              </td>
            </tr>
            <tr v-if="state.loading">
              <td colspan="8" class="data-table__empty">加载中…</td>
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
      :title="detail ? detail.name : '商品详情'"
      wide
      @close="closeDetail"
    >
      <p v-if="detailLoading" class="inline-loading">加载中…</p>
      <template v-if="detail">
        <div v-if="detailGallery.length" class="thumb-row">
          <img
            v-for="(url, index) in detailGallery"
            :key="url"
            :src="url"
            alt="商品图片"
            class="thumb thumb--lg thumb--clickable"
            @click="openLightbox(detailGallery, index)"
          />
        </div>
        <dl class="detail-grid" style="margin-top: 16px">
          <div>
            <dt>商品 ID</dt>
            <dd>{{ detail.id }}</dd>
          </div>
          <div>
            <dt>品类</dt>
            <dd>{{ categoryLabel(detail.category) }}</dd>
          </div>
          <div v-if="productCategoryText">
            <dt>商品类目（爬取）</dt>
            <dd>{{ productCategoryText }}</dd>
          </div>
          <div>
            <dt>成本价</dt>
            <dd>{{ formatUsd(detail.cost) }}</dd>
          </div>
          <div>
            <dt>零售价</dt>
            <dd>{{ formatUsd(detail.price) }}</dd>
          </div>
          <div>
            <dt>商家数</dt>
            <dd>{{ detail.stores }}</dd>
          </div>
          <div>
            <dt>状态</dt>
            <dd><StatusTag :value="detail.status" :labels="PRODUCT_STATUS_LABELS" /></dd>
          </div>
          <div>
            <dt>活动商品</dt>
            <dd>{{ detail.activity ? '是' : '否' }}</dd>
          </div>
          <div>
            <dt>规格数</dt>
            <dd>{{ detailSkus.length }}</dd>
          </div>
        </dl>

        <!-- R4.4 / 验收 D1：详情列出该 SPU 的全部规格及其池状态（不再只显示「SKU 数」）。 -->
        <h3 class="section-title">规格（SKU，共 {{ detailSkus.length }} 个）</h3>
        <div v-if="detailSkus.length" class="data-table-wrap pool-sku-table">
          <table class="data-table">
            <thead>
              <tr>
                <th>规格</th>
                <th>零售价（该规格）</th>
                <th>商家在售数</th>
                <th>池状态</th>
                <th>报价（在售 / 平台下架）</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="sku in detailSkus" :key="sku.sku_id">
                <td>
                  <span class="cell-strong">{{ sku.label }}</span>
                  <span class="cell-sub">规格编号 {{ sku.sku_id }}</span>
                </td>
                <td class="num">{{ formatUsd(sku.price) }}</td>
                <td class="num">{{ sku.stores ?? '—' }}</td>
                <td>
                  <StatusTag
                    v-if="sku.pool_status"
                    :value="sku.pool_status"
                    :labels="POOL_STATUS_LABELS"
                  />
                  <span v-else>—</span>
                </td>
                <td class="num">
                  <template v-if="sku.active_offer_count === null">—</template>
                  <template v-else
                    >{{ sku.active_offer_count }} /
                    {{ sku.platform_removed_offer_count ?? 0 }}</template
                  >
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <EmptyState
          v-else
          compact
          title="该商品还没有任何规格"
          description="商品池列表里显示为占位行，可做整品下架 / 整品上架。"
        />

        <h3 class="section-title">
          图文详情
          <span v-if="detail.content_source === 'manual'" class="badge-mini pool-content__manual">
            人工编辑 · 爬虫不覆盖
          </span>
        </h3>
        <div v-if="detail.content_sections?.length" class="pool-content">
          <section
            v-for="(section, si) in detail.content_sections"
            :key="si"
            class="pool-content__section"
          >
            <h4 v-if="section.title">{{ section.title }}</h4>
            <template v-for="(block, bi) in section.blocks" :key="bi">
              <div v-if="block.type === 'heading' && block.text" class="pool-content__heading">
                {{ block.text }}
              </div>
              <p v-else-if="block.text" class="pool-content__paragraph">{{ block.text }}</p>
            </template>
            <div v-if="section.images?.length" class="thumb-row">
              <img
                v-for="(url, index) in section.images"
                :key="url"
                :src="url"
                alt="图文详情图片"
                class="thumb thumb--lg thumb--clickable"
                @click="openLightbox(section.images, index)"
              />
            </div>
          </section>
        </div>
        <p v-else style="white-space: pre-wrap">{{ detail.description || '暂无描述。' }}</p>

        <div v-if="detail.ai_summary" class="pool-ai-card">
          <div class="pool-ai-card__title">
            {{ detail.ai_summary_title || '内容由人工智能总结自用户评价' }}
          </div>
          <p>{{ detail.ai_summary }}</p>
          <div v-if="detail.ai_summary_tags?.length" class="pool-ai-card__tags">
            <span v-for="tag in detail.ai_summary_tags" :key="tag">{{ tag }}</span>
          </div>
        </div>

        <template v-if="detail.videos?.length">
          <h3 class="section-title">商品视频</h3>
          <div class="pool-video-list">
            <video
              v-for="(video, vi) in detail.videos"
              :key="vi"
              class="pool-video"
              controls
              :poster="video.poster || undefined"
              :src="video.url"
            ></video>
          </div>
        </template>

        <template v-if="detail.specification_tables?.length">
          <h3 class="section-title">规格参数</h3>
          <div v-for="(table, ti) in detail.specification_tables" :key="ti" class="pool-spec-table">
            <h4 v-if="table.title">{{ table.title }}</h4>
            <table class="data-table">
              <thead>
                <tr>
                  <th class="pool-spec-table__name">属性</th>
                  <th>值</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in table.rows" :key="row.name">
                  <th scope="row">{{ row.name }}</th>
                  <td>{{ row.value }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>

        <template v-if="detail.spec_options?.length">
          <h3 class="section-title">规格选项</h3>
          <div class="pool-spec-options">
            <div
              v-for="option in detail.spec_options"
              :key="option.name"
              class="pool-spec-options__row"
            >
              <span class="pool-spec-options__name">{{ option.name }}</span>
              <span v-for="value in option.values" :key="value.value" class="pool-spec-chip">
                <img
                  v-if="value.image_url"
                  :src="value.image_url"
                  alt="规格图"
                  class="thumb--clickable"
                  @click="openLightbox([value.image_url])"
                />
                {{ value.value }}
              </span>
            </div>
          </div>
        </template>

        <h3 class="section-title">规格参数（键值）</h3>
        <table v-if="detail.specs?.length" class="data-table">
          <thead>
            <tr>
              <th>规格名称</th>
              <th>规格值</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="spec in detail.specs" :key="spec.name">
              <td>{{ spec.name }}</td>
              <td>{{ spec.value }}</td>
            </tr>
          </tbody>
        </table>
        <EmptyState v-else compact title="暂无规格参数。" />
      </template>

      <!-- 整品操作保留在这里（语义不变），与列表行内的「下架此规格」分开摆放。 -->
      <template #footer>
        <div class="pool-drawer-foot">
          <span class="pool-drawer-foot__hint">
            整品操作作用于该商品的<strong>全部规格 × 全部商家</strong
            >；只处理某一个规格请用列表行内的「下架此规格 / 恢复此规格」。
          </span>
          <span class="pool-drawer-foot__buttons">
            <button
              v-if="detail && detail.status === 'ACTIVE'"
              type="button"
              class="btn btn--danger"
              @click="askProductAction(detail, 'unpublish')"
            >
              整品下架
            </button>
            <button
              v-else-if="detail"
              type="button"
              class="btn"
              @click="askProductAction(detail, 'publish')"
            >
              整品上架
            </button>
          </span>
        </div>
      </template>
    </AppDrawer>

    <AppModal
      v-if="editorOpen"
      :title="editorId ? '编辑商品' : '新增商品'"
      :busy="editorBusy"
      confirm-text="保存"
      @cancel="editorOpen = false"
      @confirm="saveProduct"
    >
      <p v-if="editorError" class="notice notice--error">{{ editorError }}</p>
      <div class="form-grid editor-grid">
        <div class="field field--full">
          <label for="product-name">商品名称</label>
          <input id="product-name" v-model="editor.name" type="text" maxlength="80" />
        </div>
        <div class="field">
          <label for="product-merchant-category">商家端品类（父品类）</label>
          <select
            id="product-merchant-category"
            v-model="editor.merchant_category"
            @change="onMerchantCategoryChange"
          >
            <option value="">未分类</option>
            <option v-for="item in merchantCategoryOptions" :key="item.value" :value="item.value">
              {{ item.label }}
            </option>
          </select>
        </div>
        <div class="field">
          <label for="product-category">子品类</label>
          <select
            id="product-category"
            v-model="editor.category"
            :disabled="!selectedParentCategory"
          >
            <option value="">
              {{ selectedParentCategory ? '未分类' : '请先选择商家端品类' }}
            </option>
            <option v-for="item in childCategoryOptions" :key="item.id" :value="item.id">
              {{ item.name_zh || item.name_en || item.name }}{{ item.legacy ? '（当前值）' : '' }}
            </option>
          </select>
        </div>
        <div class="field">
          <label for="product-price">零售价（$）</label>
          <input id="product-price" v-model="editor.price" type="number" min="0.01" step="0.01" />
        </div>
        <div class="field">
          <label for="product-status">状态</label>
          <select id="product-status" v-model="editor.status">
            <option value="ACTIVE">可售</option>
            <option value="INACTIVE">已下架</option>
            <option value="DRAFT">草稿</option>
          </select>
        </div>
        <div class="field">
          <label class="checkline">
            <input v-model="editor.activity" type="checkbox" /> 活动商品
          </label>
        </div>
      </div>

      <ImageUploader
        v-model="editor.images"
        purpose="product"
        multiple
        :max="5"
        :max-size-mb="10"
        label="商品图片"
        hint="最多 5 张，首张为主图。上传后存到服务器本地，URL 由后端返回。"
      />

      <div class="field" style="margin-top: 12px">
        <label for="product-desc">商品描述</label>
        <textarea id="product-desc" v-model="editor.description" rows="3" />
      </div>

      <h3 class="section-title">图文详情</h3>
      <p class="field__hint" style="margin: 0 0 8px">
        按「区块 →
        子标题/段落/图片」维护商品页图文详情；保存后爬虫重导入不再覆盖图文内容（规格表格等仍会自动刷新）。
      </p>
      <p v-if="editor.sectionsLoading" class="empty-state">图文详情加载中…</p>
      <template v-else>
        <div v-for="(section, si) in editor.sections" :key="si" class="pool-editor-section">
          <div class="form-grid form-grid--tight pool-editor-section__head">
            <div class="field">
              <input
                v-model="section.title"
                type="text"
                placeholder="区块标题，如 商品详情"
                maxlength="120"
              />
            </div>
            <button type="button" class="btn btn--sm" @click="removeSection(si)">删除区块</button>
          </div>
          <div
            v-for="(block, bi) in section.blocks"
            :key="bi"
            class="pool-editor-block"
            :class="{ 'pool-editor-block--heading': block.type === 'heading' }"
          >
            <span class="pool-editor-block__label">
              {{ block.type === 'heading' ? '子标题' : '段落' }}
            </span>
            <input
              v-if="block.type === 'heading'"
              v-model="block.text"
              type="text"
              maxlength="1000"
              placeholder="子标题内容（加粗展示）"
            />
            <textarea
              v-else
              v-model="block.text"
              rows="3"
              maxlength="50000"
              placeholder="段落内容"
            ></textarea>
            <div class="pool-editor-block__tools">
              <button
                type="button"
                class="btn btn--sm"
                :disabled="bi === 0"
                @click="moveBlock(si, bi, -1)"
              >
                上移
              </button>
              <button
                type="button"
                class="btn btn--sm"
                :disabled="bi === section.blocks.length - 1"
                @click="moveBlock(si, bi, 1)"
              >
                下移
              </button>
              <button type="button" class="btn btn--sm" @click="removeBlock(si, bi)">删除</button>
            </div>
          </div>
          <div class="pool-editor-add">
            <button type="button" class="btn btn--sm" @click="addBlock(si, 'heading')">
              + 子标题
            </button>
            <button type="button" class="btn btn--sm" @click="addBlock(si, 'paragraph')">
              + 段落
            </button>
          </div>
          <ImageUploader
            v-model="section.images"
            purpose="product"
            multiple
            :reorderable="false"
            :max="100"
            :max-size-mb="10"
            label="区块图片"
            hint="本区块展示图片，最多 100 张，上传后存到服务器本地。"
          />
        </div>
        <button type="button" class="btn btn--sm" @click="addSection">+ 新增图文区块</button>
      </template>

      <h3 class="section-title">规格</h3>
      <div
        v-for="(spec, index) in editor.specs"
        :key="index"
        class="form-grid form-grid--tight"
        style="margin-bottom: 8px"
      >
        <div class="field">
          <input v-model="spec.name" type="text" placeholder="规格名称，如颜色" maxlength="30" />
        </div>
        <div class="field">
          <input v-model="spec.value" type="text" placeholder="规格值，如黑色" maxlength="200" />
        </div>
        <button type="button" class="btn btn--sm" @click="removeSpec(index)">移除</button>
      </div>
      <button type="button" class="btn btn--sm" @click="addSpec">新增规格</button>
    </AppModal>

    <!-- 下架 / 恢复确认：规格级与整品级共用一个弹窗，但标题与正文严格区分。 -->
    <AppModal
      v-if="pendingAction"
      :title="pendingTitle"
      :busy="actionBusy"
      :confirm-text="pendingAction.action === 'unpublish' ? '确认下架' : '确认恢复'"
      @cancel="pendingAction = null"
      @confirm="confirmAction"
    >
      <p v-if="actionError" class="notice notice--error">{{ actionError }}</p>
      <template v-if="pendingAction.kind === 'sku'">
        <p>
          将{{ pendingAction.action === 'unpublish' ? '平台下架' : '恢复' }}规格「{{
            pendingAction.row.spec_label || '该规格'
          }}」（规格编号 {{ pendingAction.row.sku_id }}）。
        </p>
        <p class="cell-sub" style="margin-top: 8px">
          这是<strong>规格级</strong>操作：只影响该规格在<strong>所有商家</strong>的在售报价，不改商品主档状态，也不影响同商品其他规格。
        </p>
      </template>
      <template v-else>
        <p v-if="pendingAction.action === 'unpublish'">
          将下架该商品全部
          <strong>{{ pendingAction.row.sku_count ?? 0 }} 个规格</strong>
          （商品「{{ pendingAction.row.name }}」），并停止在<strong>全平台展示</strong>。
        </p>
        <p v-else>
          将上架该商品全部
          <strong>{{ pendingAction.row.sku_count ?? 0 }} 个规格</strong>
          （商品「{{ pendingAction.row.name }}」），恢复在<strong>全平台展示</strong>。
        </p>
        <p class="cell-sub" style="margin-top: 8px">
          这是<strong>整品级</strong>操作：会改变商品池主档可售状态，并级联该商品<strong
            >全部规格 × 全部商家</strong
          >的报价。
        </p>
      </template>
    </AppModal>

    <AppToast />

    <!-- A2-10 / X2-02：商品图统一查看器（列表缩略图、画廊、图文、规格图）。 -->
    <ImageLightbox
      v-if="box.open"
      :images="box.images"
      :start-index="box.index"
      @close="box.open = false"
    />
  </section>
</template>

<style scoped>
/* 列表上方的口径提示：小字、与说明区同色，不抢主信息。 */
.pool-hint {
  margin: 0 20px 8px;
  font-size: 11px;
  color: #8493a9;
}

/* 规格级 / 整品级操作之间的竖向分隔：两类按钮语义不同，必须看得出分组。 */
.row-actions__divider {
  width: 1px;
  align-self: stretch;
  min-height: 22px;
  margin: 0 2px;
  background: #e2e8f0;
}

.thumb--clickable {
  cursor: zoom-in;
}

/* 编辑弹窗固定两列：父品类与子品类必须并排相邻，才看得出层级关系。 */
.editor-grid {
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.editor-grid .field--full {
  grid-column: 1 / -1;
}

/* 一行一个规格（拆行后不再有合并单元格）：列宽仍写在 colgroup 上，
   保证商品/规格两列不会因长文本互相挤压。 */
.pool-table {
  table-layout: fixed;
  min-width: 1000px;
}

.pool-table th,
.pool-table td {
  /* 全站禁止文字截断：长规格名 / UUID 换行，不省略。 */
  white-space: normal;
  word-break: break-word;
  vertical-align: top;
}

.pool-cell-product {
  border-right: 1px solid #e9eef5;
}

/* 同一商品的多行连续排列：只在新商品的第一行加一条浅色分隔线，
   既不合并单元格，也能一眼看出「这几行是同一个商品」。
   样式用 table 的 border-top（tr 本身在 border-collapse 下不生效）。 */
.pool-table tbody tr.pool-row--group-start td {
  border-top: 2px solid #eef3fa;
}

.pool-table tbody tr.pool-row--group-start:first-child td {
  border-top: 0;
}

/* 成本价来源提示（商家报价成本 / 商品建议成本）：弱化到最小字号。 */
.pool-cost-source {
  font-size: 11px;
  color: #98a6ba;
}

.pool-col-product {
  width: 24%;
}

.pool-col-spec {
  width: 18%;
}

.pool-col-category {
  width: 9%;
}

.pool-col-price {
  width: 12%;
}

.pool-col-stores {
  width: 9%;
}

.pool-col-pool-status {
  width: 10%;
}

.pool-col-status {
  width: 7%;
}

.pool-col-actions {
  width: 190px;
}

.pool-cell-spec .cell-strong {
  display: block;
}

.pool-cell-spec__empty {
  color: #8493a9;
}

.pool-product {
  display: flex;
  gap: 10px;
  align-items: flex-start;
  min-width: 0;
}

.pool-product__text {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.pool-product__text .cell-strong {
  overflow: visible;

  white-space: normal;
  word-break: break-word;
}

/* 规格行多、按钮多时允许换行（不压成单行，也不截断按钮文案）。 */
.pool-table td .row-actions {
  flex-wrap: wrap;
}

/* 页面说明第二段（一行一规格 + 池状态口径）。 */
.page-intro__note {
  max-width: 860px;
  line-height: 1.7;
}

/* 详情抽屉底栏：左侧说明 + 右侧整品按钮。 */
.pool-drawer-foot {
  display: flex;
  width: 100%;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}

.pool-drawer-foot__hint {
  flex: 1 1 320px;
  font-size: 11px;
  line-height: 1.6;
  color: #6f8098;
  text-align: left;
}

.pool-drawer-foot__buttons {
  display: flex;
  gap: 7px;
}

/* 抽屉里的规格表：行多时自己滚动，不要把抽屉撑爆。 */
.pool-sku-table {
  max-height: 320px;
  overflow-y: auto;
}

.pool-sku-table .data-table td {
  vertical-align: middle;
}
</style>
