// 同款族（批次 DB，2026-11-27）：PDP「规格 × 商家」两级选择 + 兄弟商品跳转。
//
// 数据结构（后端 GET /api/v1/products/<id>）：
//   variant_family = {
//     family_key, kind, axis_name, axis_hint, representative_spu_public_id, is_representative,
//     members: [{ spu_public_id, title, axis_label, is_current, price_min, price_max,
//                 skus: [{ sku_public_id, axis_label, specification, offers: [offer…] }] }]
//   }
// 合并族（1 SPU 多 SKU）的 variant_family 为 null，仍走 DA 的 ?sku= 档案。
//
// 本模块只做纯计算，方便 vitest 覆盖（不依赖 Nuxt）。

/** 族成员列表（只保留有可购 offer 的成员；当前商品永远在列表里）。 */
export function familyMembers(detail) {
  const family = detail?.variant_family
  const members = Array.isArray(family?.members) ? family.members : []
  if (members.length < 2) return []
  return members
}

/** 某个 SKU 的全部商家 offer（后端 ``skus[].offers``，按价格升序）。 */
export function merchantOffers(sku) {
  const offers = Array.isArray(sku?.offers) ? sku.offers.filter(Boolean) : []
  if (offers.length) return offers
  return sku?.offer ? [sku.offer] : []
}

/**
 * offer 所属商家的标识（``public_id``）。
 *
 * 后端 ``_offer_merchant_payload`` 只返回 ``merchant.public_id``；为兼容历史
 * payload / 其它入口（商家端、活动页）也识别 ``merchant_public_id`` 与
 * ``merchant.id``——认不出商家就会「静默回落自营」，那正是订单归属事故。
 */
export function offerMerchantId(offer) {
  if (!offer) return ''
  const merchant = offer.merchant || {}
  return String(merchant.public_id || offer.merchant_public_id || merchant.id || '')
}

/** 按 offer public_id 在候选 SKU 里找回那条 offer（用于取商家，而不是取默认 offer）。 */
export function findOfferById(skus, offerPublicId) {
  const target = String(offerPublicId || '')
  if (!target || !Array.isArray(skus)) return null
  for (const sku of skus) {
    const matched = merchantOffers(sku).find((offer) => offer?.public_id === target)
    if (matched) return matched
  }
  return null
}

/** 该 SKU 上指定商家的在售 offer（``sku.offers`` 只含 ACTIVE）；没有则 null。 */
export function merchantOfferForSku(sku, merchantPublicId) {
  const target = String(merchantPublicId || '')
  if (!target) return null
  const matched = merchantOffers(sku).find((offer) => offerMerchantId(offer) === target)
  if (matched) return matched
  if (offerMerchantId(sku?.offer) === target) return sku.offer
  return null
}

/**
 * 商品详情（或其族成员）里该商家的展示信息（display_name/slug/avatar_url）。
 *
 * 只在「当前 SPU 没有该商家报价」时用得上：商家上下文靠 ?merchant= 保住，
 * 名称/头像要从族里其它成员（或本 SPU 其它规格）的 offer 里捞出来。
 */
export function merchantInDetail(detail, merchantPublicId) {
  const target = String(merchantPublicId || '')
  if (!target) return null
  const groups = [Array.isArray(detail?.skus) ? detail.skus : []]
  const members = Array.isArray(detail?.variant_family?.members) ? detail.variant_family.members : []
  for (const member of members) {
    groups.push(Array.isArray(member?.skus) ? member.skus : [])
  }
  for (const group of groups) {
    for (const sku of group) {
      for (const offer of merchantOffers(sku)) {
        if (offerMerchantId(offer) === target) return offer.merchant || null
      }
    }
  }
  return null
}

/**
 * 当前生效的 offer：URL/用户选的 offer 命中则用它，否则用后端默认 offer。
 * 返回 null 表示该规格无任何商家在售。
 *
 * 注意：后端默认 offer 在「无商家上下文」时锁定自营。**有商家上下文**时必须
 * 走下面的 ``resolveContextOffer``——这里回落到 ``sku.offer`` 会把订单变成自营。
 */
export function resolveActiveOffer(sku, offerPublicId) {
  const offers = merchantOffers(sku)
  if (!offers.length) return null
  if (offerPublicId) {
    const matched = offers.find((offer) => offer.public_id === offerPublicId)
    if (matched) return matched
  }
  return sku?.offer || offers[0] || null
}

/**
 * 带商家上下文解析「当前规格要用的 offer」。
 *
 * 商家上下文存在时**只认该商家的 offer**：去规格化后如果该商家不卖这个规格，
 * 就返回 ``{offer: null, merchantUnavailable: true}``，由页面提示「该商家暂无
 * 此规格」并禁用加购——绝不静默回落到自营（否则从商家店铺进来的订单会归自营）。
 *
 * ``merchantPublicId`` 为空时等价于 ``resolveActiveOffer``（历史行为不变）。
 */
export function resolveContextOffer(sku, offerPublicId, merchantPublicId = '') {
  const merchantId = String(merchantPublicId || '')
  if (!merchantId) {
    return { offer: resolveActiveOffer(sku, offerPublicId), merchantUnavailable: false }
  }
  const offer = merchantOfferForSku(sku, merchantId)
  return { offer, merchantUnavailable: !offer }
}

/**
 * 切到某规格时尽量保持同一商家（跨规格保留商家上下文）。
 *
 * ``merchantPublicId`` 可显式传入（当前页已锁定商家但 offer 为空时，例如刚
 * 落到「该商家暂无此规格」的兄弟商品上）。
 */
export function preferredOfferId(sku, currentOffer, merchantPublicId = '') {
  const merchantId = String(merchantPublicId || offerMerchantId(currentOffer) || '')
  if (!merchantId) return ''
  return merchantOfferForSku(sku, merchantId)?.public_id || ''
}

/**
 * 点兄弟商品时的跳转目标：``/p/<兄弟 SPU>`` + 带上同一商家的上下文。
 *
 * ``?offer=``：兄弟商品该商家有在售 offer 时带上（进页面直接选中该商家）。
 * ``?merchant=``：**始终**带上——即使兄弟 SPU 没有该商家的报价，目标页也能
 * 提示「该商家暂无此规格」，而不是静默展示 Joybuy自营。``from=merchant`` 原样带上。
 */
export function siblingTarget(member, currentOffer, routeQuery = {}, merchantPublicId = '') {
  const query = {}
  const merchantId = String(merchantPublicId || offerMerchantId(currentOffer) || '')
  if (merchantId) {
    for (const sku of member?.skus || []) {
      const matched = merchantOfferForSku(sku, merchantId)
      if (matched) {
        query.offer = matched.public_id
        break
      }
    }
    query.merchant = merchantId
  }
  if (routeQuery?.from) query.from = routeQuery.from
  return { path: `/p/${member?.spu_public_id || ''}`, query }
}

/** 已知规格轴名（没有后端 axis_name 时的兜底白名单，仅用于判断前缀能否安全剥掉）。 */
const KNOWN_AXIS_NAMES = new Set([
  'colour',
  'color',
  'size',
  'style',
  'model',
  'colour/colour',
  'color/colour',
  '颜色',
  '尺码',
  '型号',
  '系列',
  '规格',
])

/**
 * 去掉「规格名: 值」里的规格名前缀（DB axis_label 形如 "Colour: 黑色3"）。
 * 只按第一个 ": " 切分，且前缀必须是已知规格名 —— 否则像 "Ratio 16: 9" 这种
 * 值本身带冒号的标签会被切坏。
 */
export function stripAxisPrefix(label, axisName = '') {
  const text = String(label || '').trim()
  const separator = text.indexOf(': ')
  if (separator <= 0) return text
  const prefix = text.slice(0, separator).trim().toLowerCase()
  const known = axisName ? String(axisName).trim().toLowerCase() : ''
  if (known ? prefix === known : KNOWN_AXIS_NAMES.has(prefix)) {
    return text.slice(separator + 2).trim() || text
  }
  return text
}

/** 兄弟商品的展示标签：只显示取值（剥掉 "Colour: " 这类轴名前缀），其次标题，最后「选项 N」。 */
export function memberLabel(member, index = 0, axisName = '') {
  const label = stripAxisPrefix(member?.axis_label, axisName)
  if (label) return label
  const title = String(member?.title || '').trim()
  // 2026-11-27 去截断：兄弟商品标签展示完整标题（不再截到 60 字）。
  if (title) return title
  return `Option ${index + 1}`
}

/** 商家按钮的展示名（同名商家去重后仍按 offer 区分价格）。 */
export function merchantLabel(offer) {
  return offer?.merchant?.display_name || offer?.merchant?.slug || ''
}
