// ---------------------------------------------------------------------------
// folio/datetime.js — G-01 商家端时间显示口径（docs/datetime-format.md §2/§3）
//
// 函数体与 docs/datetime-format.md 第 2 节逐字一致：**只重排格式、不做时区换算**
// （后端给的是平台时区墙上时间，换算会让列表钟点与就地编辑输入框对不上）。
// 语言判定见文档 §4：zh/ja/ko → `YYYY-MM-DD HH:mm`，其它 → `DD/MM/YYYY HH:mm`。
// 2026-12-04（用户口径）：订单/记录时间一律只到分钟，不再显示秒。
//
// folio 引擎脚本（base-*.js / 各壳）是经典脚本，跨文件靠 window，所以本模块在被
// api.js 引入的同时把两个格式化函数挂到 window.formatDateTime / window.formatDate。
// ---------------------------------------------------------------------------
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
  // `new Date()`——JS 会把 `01/12/2026` 按美式 MM/DD 读成 1 月 12 日。幂等重排
  // （formatDateTime 吃自己的产物）靠这一支。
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

// 2026-12-03（第二轮需求 D）：只给「时:分」。用于商家端聊天消息气泡的时间——
// 用户口径：气泡时间只显示 HH:mm，跨天歧义可接受。
// 必须能吃两种输入：后端 ISO（2026-12-03T14:25:33Z）与本端已格式化过的展示串
// （zh/ja/ko 的 `YYYY-MM-DD HH:mm:ss`、其它语言的 `DD/MM/YYYY HH:mm:ss`）。
// 不解析成 Date 再取时——`DD/MM/YYYY` 会被 JS 按美式 MM/DD 误读。
export function formatTimeHM(value) {
  if (value === null || value === undefined || value === '') return ''
  const s = String(value).trim()
  let m = s.match(/^\d{4}-\d{2}-\d{2}[ T](\d{2}):(\d{2})/)
  if (!m) m = s.match(/^\d{2}\/\d{2}\/\d{4} (\d{2}):(\d{2})/)
  if (m) return `${m[1]}:${m[2]}`
  if (/^\d{2}:\d{2}(?::\d{2})?$/.test(s)) return s.slice(0, 5)
  const p = parseParts(value)
  return p ? `${pad(p.H)}:${pad(p.M)}` : s
}

// 2026-12-04（用户口径）：订单/记录时间一律不显示秒。
// 面向「已经拼好的记录串」：本地演示数据里有 `2026-12-04 14:05:33 审核通过`、
// `2026/12/4 14:05:33` 这类「时间 + 动作」合并串，不能整串丢给 formatDateTime
// （会解析日期后丢掉后面的动作文字），所以只把时间片段里的 `:ss` 裁掉，
// 不重排日期、不换算时区、不动业务存储格式。
export function stripSeconds(value) {
  if (value === null || value === undefined) return ''
  return String(value).replace(/(\d{2}:\d{2}):\d{2}/, '$1')
}

// 经典脚本侧入口（base-*.js / merchant-desktop.js 若需直接用）。
if (typeof window !== 'undefined') {
  window.formatDateTime = formatDateTime
  window.formatDate = formatDate
  window.formatTimeHM = formatTimeHM
  window.stripSeconds = stripSeconds
}
