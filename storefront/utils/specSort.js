// PDP 规格轴值的「自然顺序」展示排序（2026-12-03 用户报单）。
//
// 只决定**展示顺序**：选中/置灰/匹配/SKU 映射/默认选中/URL 同步全部按
// 值字符串比较（`===`），不依赖数组下标，所以这里只重排 values 数组。
//
// 规则按「轴名 + 值形态」识别；无法识别的值保持原始相对顺序：
//   1. 容量/存储（256 GB / 1TB / 512GB / 2 TB）→ 统一换算成 GB 升序；
//   2. 服装尺码（XS/S/M/L/XL/XXL/2XL/3XL、均码、加大码）→ 标准尺码升序，
//      One Size / 均码 / Free Size 排最后；
//   3. 鞋码 / 纯数字尺码（36 37 38、US 8、EU 42）→ 同前缀内数字升序，
//      前缀组之间按首次出现顺序（先出现的组在前）；
//   4. 重量（500 g / 1 kg）、尺寸（10 cm / 1 m / 10 inch）→ 换算基准单位升序；
//   5. 数量（2 Pack / Pack of 3）→ 抽数字升序；
//   6. 颜色 / 材质 / 其它识别不了的值 → **完全保持原始顺序**（颜色绝不能
//      按字母排）。
// 同一轴里可识别与不可识别混合时：可识别的按上述规则排在前，不可识别的
// 按原始相对顺序追加在后。
//
// 保守约束（避免误伤型号码/系列名）：
//   - 「8 Inches」「2 Pack」「AKP153」这类**整值**形态才无条件识别；
//   - 「7kg Black」「100 Count (Pack of 1)」这类**前缀**形态只在轴名本身是
//     容量/重量/尺寸/尺码/数量时才识别（系列名里的「33瓶装红酒柜」不动）；
//   - 带字母前缀的数字（AKP153 / WP9）只在尺码轴或已知鞋码前缀（US/EU…）
//     下才当尺码；
//   - 整轴少于 2 个可识别值时没有顺序可排，原样返回。

/** 轴名是「颜色」时绝不排序（源站/运营给的色序有业务含义）；材质同理。 */
const FIXED_ORDER_AXIS = /colou?rs?|颜色|配色|色系|material|fabric|材质|面料/i

/** 容量/存储轴：允许「1T / 512G」单字母单位与「256GB SSD」前缀形态。 */
const CAPACITY_AXIS = /capacity|storage|memory|ram|rom|容量|存储|内存/i

/** 尺码轴：这类轴上的「US 8 / EU 42」才当鞋码排（其它轴的字母前缀是型号码）。 */
const SIZE_AXIS = /size|尺码|号型|鞋码/i

/** 重量 / 尺寸 / 数量轴：允许带后缀说明的前缀形态（如「7kg Black」）。 */
const WEIGHT_AXIS = /weight|重量|净重|毛重/i
const DIMENSION_AXIS = /dimension|length|width|height|size|尺寸|长度|宽度|高度|英寸/i
const QUANTITY_AXIS = /quantity|count|pack|pcs|pieces|数量|件数|规格数|装/i

/** 鞋码系统前缀（即使轴名没写 Size，也按尺码处理）。 */
const SIZE_PREFIXES = new Set(['US', 'EU', 'UK', 'FR', 'JP', 'CN', 'AU', 'IT', 'DE', 'BR'])

/** 识别结果的种类顺序：可识别的整体排在不可识别之前，种类内部按此顺序。 */
const KIND_ORDER = {
  capacity: 0,
  size: 1,
  weight: 2,
  dimension: 3,
  quantity: 4,
  number: 5,
}

/** One Size 之类「没有尺码」的值一律排在该轴最后。 */
const ONE_SIZE_RANK = 1e9
const ONE_SIZE_RE =
  /^(one[\s-]*size|free[\s-]*size|onesize|均码|均一码|统一码|自由码|一个码|单一尺码)$/i

/** 标准服装尺码序列（XXL 与 2XL、XXXL 与 3XL 同档，稳定排序保留原相对顺序）。 */
const APPAREL_SIZE_RANK = {
  xxxs: 1,
  xxs: 2,
  xs: 5,
  s: 10,
  m: 20,
  l: 30,
  xl: 40,
  xxl: 50,
  '2xl': 50,
  xxxl: 60,
  '3xl': 60,
  '4xl': 65,
  '5xl': 70,
  '6xl': 75,
  '7xl': 80,
  加小码: 5,
  小码: 10,
  中码: 20,
  大码: 30,
  加大码: 40,
  加加大码: 50,
  特大码: 50,
}

const CAPACITY_UNIT_GB = { mb: 1 / 1024, gb: 1, tb: 1024 }
const WEIGHT_UNIT_G = { mg: 0.001, g: 1, kg: 1000, lb: 453.59237, lbs: 453.59237, oz: 28.349523125 }
const DIMENSION_UNIT_MM = {
  mm: 1,
  cm: 10,
  m: 1000,
  in: 25.4,
  inch: 25.4,
  inches: 25.4,
  ft: 304.8,
  foot: 304.8,
  feet: 304.8,
}

// 整值形态（必须从头到尾就是这个规格值）。
const CAPACITY_RE = /^(\d+(?:[.,]\d+)?)\s*(tb|gb|mb)$/i
const CAPACITY_SHORT_RE = /^(\d+(?:[.,]\d+)?)\s*([tg])b?$/i
const WEIGHT_RE = /^(\d+(?:[.,]\d+)?)\s*(mg|kg|lbs|lb|oz|g)$/i
const DIMENSION_RE = /^(\d+(?:[.,]\d+)?)\s*(mm|cm|m|inches|inch|in|feet|foot|ft)$/i
const DIMENSION_INCH_RE = /^(\d+(?:[.,]\d+)?)\s*["”]$/
// 2026-12-04：后端详情接口在中文站把 inch/inches 展示成「英寸」（见
// catalog.localization_services.localize_display_units）。排序口径必须认同一个
// 词，否则「50 inch」这条轴换词后掉出尺寸识别，会从数值升序退回源站顺序。
const DIMENSION_CN_INCH_RE = /^(\d+(?:[.,]\d+)?)\s*英寸$/
const QUANTITY_RE =
  /^(\d+(?:[.,]\d+)?)\s*(?:packs?|pcs?|pieces?|count|ct|pairs?|sets?|支|只|个|件|条|片|双|盒|瓶|袋)$/i
const PACK_OF_RE = /^pack\s+of\s+(\d+(?:[.,]\d+)?)$/i

// 前缀形态（值以规格量开头、后面还带说明，只在对应轴名下启用）。
const CAPACITY_LEADING_RE = /^(\d+(?:[.,]\d+)?)\s*(tb|gb|mb)\b/i
const WEIGHT_LEADING_RE = /^(\d+(?:[.,]\d+)?)\s*(mg|kg|lbs|lb|oz|g)\b/i
const DIMENSION_LEADING_RE = /^(\d+(?:[.,]\d+)?)\s*(mm|cm|m|inches|inch|in|feet|foot|ft)\b/i
const QUANTITY_LEADING_RE =
  /^(\d+(?:[.,]\d+)?)\s*(?:packs?|pcs?|pieces?|count|ct|pairs?|sets?|支|只|个|件|条|片|双|盒|瓶|袋)/i

function toNumber(raw) {
  const value = Number(String(raw).replace(',', '.'))
  return Number.isFinite(value) ? value : null
}

function scaled(match, units, kind, exactIndex = 1, unitIndex = 2) {
  const amount = toNumber(match[exactIndex])
  if (amount === null) return null
  const unit = String(match[unitIndex]).toLowerCase()
  if (!Object.prototype.hasOwnProperty.call(units, unit)) return null
  return { kind, rank: amount * units[unit] }
}

function parseCapacity(text, axisName) {
  const exact = CAPACITY_RE.exec(text)
  if (exact) return scaled(exact, CAPACITY_UNIT_GB, 'capacity')
  if (CAPACITY_AXIS.test(axisName)) {
    const short = CAPACITY_SHORT_RE.exec(text)
    if (short) return scaled(short, { g: 1, t: 1024 }, 'capacity')
    const leading = CAPACITY_LEADING_RE.exec(text)
    if (leading) return scaled(leading, CAPACITY_UNIT_GB, 'capacity')
  }
  return null
}

function apparelKey(text) {
  // 「M (Pack of 2)」「L（2 件装）」先去掉括号说明，尺码本体仍按 M/L 排。
  return text
    .toLowerCase()
    .replace(/\s+/g, '')
    .replace(/[（(][^）)]*[）)]/g, '')
}

function parseApparelSize(text) {
  const key = apparelKey(text)
  if (Object.prototype.hasOwnProperty.call(APPAREL_SIZE_RANK, key)) return APPAREL_SIZE_RANK[key]
  // 2XL..9XL（1XL 视同 XL）；也接受「M码 / 6号」这类带后缀写法。
  const genericXl = /^(\d)xl$/.exec(key)
  if (genericXl) {
    const n = Number(genericXl[1])
    if (n >= 1 && n <= 9) return n === 1 ? 40 : 40 + (n - 1) * 10
  }
  const suffixed = /^(.+?)(码|号)$/.exec(key)
  if (suffixed) return parseApparelSize(suffixed[1])
  return null
}

function parseWeight(text, axisName) {
  const match = WEIGHT_RE.exec(text)
  if (match) return scaled(match, WEIGHT_UNIT_G, 'weight')
  if (WEIGHT_AXIS.test(axisName) || CAPACITY_AXIS.test(axisName)) {
    const leading = WEIGHT_LEADING_RE.exec(text)
    if (leading) return scaled(leading, WEIGHT_UNIT_G, 'weight')
  }
  return null
}

function parseDimension(text, axisName) {
  const match = DIMENSION_RE.exec(text)
  if (match) return scaled(match, DIMENSION_UNIT_MM, 'dimension')
  const inches = DIMENSION_INCH_RE.exec(text)
  if (inches) {
    const amount = toNumber(inches[1])
    if (amount !== null) return { kind: 'dimension', rank: amount * DIMENSION_UNIT_MM.in }
  }
  // 「50 英寸」= 后端中文展示层对 inch/inches 的映射结果，按同一口径换算毫米。
  const cnInches = DIMENSION_CN_INCH_RE.exec(text)
  if (cnInches) {
    const amount = toNumber(cnInches[1])
    if (amount !== null) return { kind: 'dimension', rank: amount * DIMENSION_UNIT_MM.in }
  }
  if (DIMENSION_AXIS.test(axisName)) {
    const leading = DIMENSION_LEADING_RE.exec(text)
    if (leading) return scaled(leading, DIMENSION_UNIT_MM, 'dimension')
  }
  return null
}

function parseQuantity(text, axisName) {
  const match = QUANTITY_RE.exec(text)
  const packOf = match ? null : PACK_OF_RE.exec(text)
  let raw = match ? match[1] : packOf ? packOf[1] : null
  if (raw === null && QUANTITY_AXIS.test(axisName)) {
    const leading = QUANTITY_LEADING_RE.exec(text)
    if (leading) raw = leading[1]
  }
  if (raw === null) return null
  const amount = toNumber(raw)
  return amount === null ? null : { kind: 'quantity', rank: amount }
}

function parseNumber(text, sizeAxis) {
  // 「US 8」「EU 42」「36」：前缀（可空）+ 数字；同前缀内按数字升序。
  // 带字母前缀的值只在尺码轴或已知鞋码前缀下才当尺码排——否则
  // 「AKP153」「WP9」「MD35」这类型号码会被错当成数字挪到最前面。
  // 另外尺码轴上的数字还要求 <100（鞋码/童装尺码量级），避免把
  // 「Battery Size」里的 CR2032 这类电池型号码当尺码。
  const match = /^(?:([A-Za-z]{1,4})[\s.-]*)?(\d+(?:[.,]\d+)?)(?:\s*(?:码|号))?$/.exec(text)
  if (!match) return null
  const prefix = (match[1] || '').toUpperCase()
  if (prefix && !sizeAxis && !SIZE_PREFIXES.has(prefix)) return null
  const amount = toNumber(match[2])
  if (amount === null) return null
  if (prefix && sizeAxis && amount >= 100) return null
  return { kind: 'number', rank: amount, prefix }
}

function parseSpecValue(axisName, raw) {
  const text = String(raw == null ? '' : raw).trim()
  if (!text) return null
  const capacity = parseCapacity(text, axisName)
  if (capacity) return capacity
  if (ONE_SIZE_RE.test(apparelKey(text))) return { kind: 'size', rank: ONE_SIZE_RANK }
  const apparel = parseApparelSize(text)
  if (apparel !== null) return { kind: 'size', rank: apparel }
  const weight = parseWeight(text, axisName)
  if (weight) return weight
  const dimension = parseDimension(text, axisName)
  if (dimension) return dimension
  const quantity = parseQuantity(text, axisName)
  if (quantity) return quantity
  return parseNumber(text, SIZE_AXIS.test(axisName))
}

function compareKeys(a, b, prefixOrder) {
  if (a.kind !== b.kind) return KIND_ORDER[a.kind] - KIND_ORDER[b.kind]
  if (a.kind === 'number' && a.prefix !== b.prefix) {
    return (prefixOrder.get(a.prefix) ?? 0) - (prefixOrder.get(b.prefix) ?? 0)
  }
  if (a.rank !== b.rank) return a.rank - b.rank
  return 0
}

/**
 * 把某一轴的字符串值按自然顺序升序排好（不改动传入数组）。
 * @param {string} axisName 轴名（用于识别容量/尺码/重量/尺寸/数量轴与颜色轴）
 * @param {Array<string>} values 原始值
 * @returns {Array<string>}
 */
export function sortSpecValues(axisName, values) {
  const list = Array.isArray(values) ? values.map((value) => String(value)) : []
  if (list.length < 2) return list
  const name = String(axisName == null ? '' : axisName)
  if (FIXED_ORDER_AXIS.test(name)) return list
  const parsed = list.map((value) => parseSpecValue(name, value))
  // 少于 2 个可识别值时没有「顺序」可排，保持原序（避免单个型号码被挪到最前）。
  if (parsed.filter(Boolean).length < 2) return list
  // 前缀组之间按首次出现顺序，保证「US 8」不会因为字母序被整体挪到前面。
  const prefixOrder = new Map()
  for (const key of parsed) {
    if (key && key.kind === 'number' && !prefixOrder.has(key.prefix)) {
      prefixOrder.set(key.prefix, prefixOrder.size)
    }
  }
  const entries = list.map((value, index) => ({ value, index, key: parsed[index] }))
  entries.sort((a, b) => {
    if (!a.key && !b.key) return a.index - b.index
    if (!a.key) return 1
    if (!b.key) return -1
    return compareKeys(a.key, b.key, prefixOrder) || a.index - b.index
  })
  return entries.map((entry) => entry.value)
}

/**
 * 对象形态的轴值（{ value, image_url, sku_ids, ... }）只重排展示顺序。
 * 同值重复时保留它们的原始相对顺序。
 * @param {string} axisName
 * @param {Array<{value: string}>} values
 */
export function sortSpecValueObjects(axisName, values) {
  const list = Array.isArray(values) ? values : []
  if (list.length < 2) return list.slice()
  const strings = list.map((item) => String(item && typeof item === 'object' ? item.value : item))
  const order = sortSpecValues(axisName, strings)
  const buckets = new Map()
  for (const item of list) {
    const key = String(item && typeof item === 'object' ? item.value : item)
    if (!buckets.has(key)) buckets.set(key, [])
    buckets.get(key).push(item)
  }
  const sorted = []
  for (const key of order) {
    const bucket = buckets.get(key)
    if (bucket && bucket.length) sorted.push(bucket.shift())
  }
  return sorted
}
