// 迭代文档07 C-03（全局 G-03）：地址尾部系统拼接的两位国家/地区代码要去掉，
// 用户自己写的国家名（`London, United Kingdom`）必须保留。
//
// 边界（严格按需求）：
//   * 只删**结尾**的 `, GB` 形态（逗号 + 两位大写字母），`GB` / `UK` 这类裸代码
//     同样命中（`^\s*[A-Z]{2}$` 视为纯代码 → 整段清空）；
//   * 不做全局替换，不动城市/街道中间出现的两字母缩写（如 `St. GB Road`）；
//   * 两位小写或三位代码不动（`United Kingdom` 保留）。
const TRAILING_COUNTRY_CODE = /,\s*[A-Z]{2}$/
const BARE_COUNTRY_CODE = /^[A-Z]{2}$/

/** 去掉地址文本结尾的系统两位国家码（`, GB`）。 */
export function stripCountrySuffix(value) {
  const text = String(value ?? '').trim()
  if (!text) return ''
  if (BARE_COUNTRY_CODE.test(text)) return ''
  return text.replace(TRAILING_COUNTRY_CODE, '').trim()
}

/**
 * 把地址分段拼成一行展示文本：空段丢弃 → ` · ` 连接 → 再去掉结尾国家码。
 * 订单详情用它，保证「后端已改」与「后端未改」两种数据都不带 `, GB` 尾巴。
 */
export function joinAddressParts(parts, separator = ' · ') {
  const text = (Array.isArray(parts) ? parts : [])
    .map((part) => String(part ?? '').trim())
    .filter(Boolean)
    .join(separator)
  return stripCountrySuffix(text)
}

/**
 * 收货地址的**展示文本**（2026-12-05 用户口径，三端统一）：
 * 只保留详细地址 `line1` + `line2`，**不再拼接城市（city）/ 郡（county）/
 * 邮编（postcode）**。姓名与电话由调用方单独展示。
 *
 * 表单与后端字段保持不变（新增/编辑地址仍填写 city/county/postcode），
 * 这里只决定「怎么显示」。历史订单若快照里只有整串地址、拿不到 line1/line2，
 * 由调用方按原串兜底展示（无法可靠拆分城市/邮编，不能误删真实地址）。
 */
export function streetAddressText(address, separator = ', ') {
  // 历史整串地址（含城市/郡/邮编）：拿不到 line1/line2，无法可靠拆分，
  // 原样展示——宁可多显示，也不能误删用户真实地址。
  if (typeof address === 'string') return address.trim()
  if (!address || typeof address !== 'object') return ''
  return [address.line1, address.line2]
    .map((part) => String(part ?? '').trim())
    .filter(Boolean)
    .join(separator)
}
