// 商家端收货地址展示（2026-12-05 用户口径，三端统一）。
//
// 规则：
//   1. 有结构化地址（`shipping_address` / `address` 对象）时，展示文本 =
//      **详细地址 line1 + line2**；不再拼接城市（city）/ 郡（county）/
//      邮编（postcode）。收货人姓名/电话由调用方单独展示（订单详情已有
//      「收货人」一行）。
//   2. 历史订单只有整串地址（`recipient_address` / `shipping_address_text` /
//      `address_text` …，串里含城市/郡/邮编）且拿不到 line1/line2 时，
//      **无法可靠拆分，原样展示**——宁可多显示，也不能误删用户真实地址。
//
// 后端接口返回的字段不变（仍下发结构化快照与整串地址），这里只决定展示口径。

function text(value) {
  return String(value == null ? '' : value).trim()
}

/** 结构化地址对象 → `line1 line2`（空段丢弃，空格连接）。 */
export function structuredStreetAddress(address) {
  if (!address || typeof address !== 'object') return ''
  return [address.line1, address.line2].map(text).filter(Boolean).join(' ')
}

/**
 * 订单收货地址展示串（仅详细地址）。
 *
 * 结构化快照优先；没有 line1/line2 时按历史整串地址原样兜底；最后才看
 * 平铺的街道字段（地址接口的另一种形态）。
 */
export function streetAddressOf(order) {
  const od = order || {}
  const structured = [od.shipping_address, od.address].map(structuredStreetAddress).find(Boolean)
  if (structured) return structured

  // 历史兜底：整串地址含城市/郡/邮编，无法可靠拆分 → 原样展示。
  const legacy = [
    od.recipient_address,
    od.shipping_address_text,
    od.address_text,
    od.delivery_address,
    od.recipient_address_text,
    typeof od.address === 'string' ? od.address : '',
    typeof od.shipping_address === 'string' ? od.shipping_address : '',
  ]
  for (const value of legacy) {
    const line = text(value)
    if (line) return line
  }

  const flat = [od.address_line1, od.address_line2, od.street].map(text).filter(Boolean).join(' ')
  return flat
}
