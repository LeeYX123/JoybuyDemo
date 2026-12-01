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
