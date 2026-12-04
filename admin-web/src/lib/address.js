// G-03：地址末尾两位国家/地区码（系统拼接）清理。
//
// 只处理**结尾**，不动中间内容：
//   `1 Test Street, London, SW1A 1AA, GB` → `1 Test Street, London, SW1A 1AA`
//   `GB`（整串只有两位码）                → `''`
//   `London, United Kingdom`             → 原样保留（用户自己写的国家名）
export function stripRegionCode(value) {
  const text = String(value ?? '').trim()
  if (!text) return ''
  if (/^[A-Z]{2}$/.test(text)) return ''
  return text.replace(/[,，]\s*[A-Z]{2}$/, '').trim()
}

// 结构化地址里单独的国家字段：两位码视为系统拼接值，直接丢弃；国名保留。
export function isRegionCode(value) {
  return /^[A-Z]{2}$/.test(String(value ?? '').trim())
}

/**
 * 管理端商家订单「收货地址」展示串（2026-12-05 用户口径，三端统一）：
 * 收件人 + 电话 + **仅详细地址 line1**（line2 继续保存但不展示、不拼接；
 * line1 为空时才回退 line2）；不再拼接城市（city）/ 郡（county）/ 邮编
 * （postcode），也不再拼国家字段。
 *
 * 历史兜底：旧订单只有整串地址（字符串 `shipping_address` 或
 * `recipient_address`，串里含城市/郡/邮编）且拿不到 line1/line2 时，
 * 无法可靠拆分，**原样展示**——宁可多显示，也不能误删用户真实地址。
 */
export function formatShippingAddress(row) {
  const address = row?.shipping_address
  if (address && typeof address === 'object') {
    // 只展示 line1；line2 不展示、不拼接，line1 为空时才回退 line2。
    const street = String(address.line1 ?? '').trim() || String(address.line2 ?? '').trim()
    if (street) {
      const parts = [
        address.full_name || address.name || address.recipient_name,
        address.phone || address.phone_e164,
        street,
      ].filter((part) => typeof part === 'string' && part.trim())
      return stripRegionCode(parts.join('，'))
    }
  } else if (typeof address === 'string' && address.trim()) {
    // 历史整串地址：无法可靠拆分城市/郡/邮编，原样展示。
    return stripRegionCode(address)
  }
  const legacy = row?.recipient_address
  if (typeof legacy === 'string' && legacy.trim()) return stripRegionCode(legacy)
  return ''
}
