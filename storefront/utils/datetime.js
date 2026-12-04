// 时间显示统一口径（迭代文档07 G-01，唯一口径来源 docs/datetime-format.md §2）。
//
// **不做时区换算**：后端返回的是平台时区的墙上时间（+00:00 / BST 时 +01:00），
// 前端只重排格式。原因：①订单节点时间有就地编辑输入框，换算后列表钟点会与输入框
// 对不上；②管理员在 +08 会看到整页偏移 8 小时；③英国夏令时期间 UTC 化会差 1 小时。
//
// 三端（购物端 / 商家端 / 管理端）函数体必须与文档 §2 逐字一致；如需改动，
// 先改 docs/datetime-format.md，再同步三处实现。购物端页面/组件一律 import 本文件，
// 禁止就地再写 slice(0, 16) / replace('T', ' ') 这类截断。

// canonical implementation — docs/datetime-format.md
// 输入：ISO 字符串 / 'YYYY-MM-DD HH:mm(:ss)' / Date；输出：按界面语言重排格式的字符串。
// 只取字符串里的墙上时间，不跨时区换算；无法解析时原样透传，避免改造期出现 "Invalid Date"。
const pad = (n) => String(n).padStart(2, '0')
export function parseParts(value) {
  if (value === null || value === undefined || value === '') return null
  if (value instanceof Date) {
    if (Number.isNaN(value.getTime())) return null
    return { y: value.getFullYear(), m: value.getMonth() + 1, d: value.getDate(), H: value.getHours(), M: value.getMinutes(), S: value.getSeconds() }
  }
  const m = String(value).match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?/)
  if (m) {
    return { y: +m[1], m: +m[2], d: +m[3], H: +(m[4] || 0), M: +(m[5] || 0), S: +(m[6] || 0) }
  }
  // 2026-12-04：本端展示串是日/月/年（`DD/MM/YYYY HH:mm`）。必须自己拆，不能交给
  // `new Date()`——JS 会把 `01/12/2026` 按美式 MM/DD 读成 1 月 12 日。
  const dm = String(value).match(/^(\d{2})\/(\d{2})\/(\d{4})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?/)
  if (dm) {
    return { y: +dm[3], m: +dm[2], d: +dm[1], H: +(dm[4] || 0), M: +(dm[5] || 0), S: +(dm[6] || 0) }
  }
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return null
  return { y: d.getFullYear(), m: d.getMonth() + 1, d: d.getDate(), H: d.getHours(), M: d.getMinutes(), S: d.getSeconds() }
}
export function formatDateTime(value, locale) {
  if (value === null || value === undefined || value === '') return '—'
  const p = parseParts(value)
  if (!p) return String(value)
  const date = /^(zh|ja|ko)/i.test(String(locale || ''))
    ? `${p.y}-${pad(p.m)}-${pad(p.d)}`
    : `${pad(p.d)}/${pad(p.m)}/${p.y}`
  return `${date} ${pad(p.H)}:${pad(p.M)}`
}
export function formatDate(value, locale) {
  if (value === null || value === undefined || value === '') return '—'
  const p = parseParts(value)
  if (!p) return String(value)
  return /^(zh|ja|ko)/i.test(String(locale || ''))
    ? `${p.y}-${pad(p.m)}-${pad(p.d)}`
    : `${pad(p.d)}/${pad(p.m)}/${p.y}`
}

/**
 * 设计稿状态卡的紧凑写法（`11-27 15:42`）。
 *
 * 2026-12-02 起**业务代码不再使用**：订单详情节点时间已改为 formatDateTime，
 * 避免同一页出现两套时间格式（G-01 要求按界面语言统一）。保留仅供历史用例，
 * 新代码不要再调用。仍走 parseParts 取墙上时间，不做字符串截断、不换算时区。
 */
export function formatMonthDayTime(value) {
  const p = parseParts(value)
  if (!p) return String(value ?? '')
  return `${pad(p.m)}-${pad(p.d)} ${pad(p.H)}:${pad(p.M)}`
}
