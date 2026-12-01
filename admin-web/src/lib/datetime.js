// canonical implementation — docs/datetime-format.md
// 输入：UTC 时间戳 / ISO 字符串 / Date；输出：按界面语言格式化的字符串。
// 已是预格式化字符串（无法解析为日期）时原样透传，避免改造期出现 "Invalid Date"。
const pad = (n) => String(n).padStart(2, '0')
export function parseInstant(value) {
  if (value === null || value === undefined || value === '') return null
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value
  const d = new Date(value)
  return Number.isNaN(d.getTime()) ? null : d
}
export function formatDateTime(value, locale) {
  if (value === null || value === undefined || value === '') return '—'
  const d = parseInstant(value)
  if (!d) return String(value)
  const cjk = /^(zh|ja|ko)/i.test(String(locale || ''))
  const date = cjk
    ? `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
    : `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`
  return `${date} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
}
export function formatDate(value, locale) {
  if (value === null || value === undefined || value === '') return '—'
  const d = parseInstant(value)
  if (!d) return String(value)
  return /^(zh|ja|ko)/i.test(String(locale || ''))
    ? `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
    : `${pad(d.getDate())}/${pad(d.getMonth() + 1)}/${d.getFullYear()}`
}
