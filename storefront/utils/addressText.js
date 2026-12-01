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
