# 时间显示统一口径（G-01，2026-12-02 拍板）

**唯一口径文件。三端（购物端 / 商家端 / 管理端）必须使用本文件的实现，禁止另写 if-else 分支。**

## 1. 后端职责

- 接口一律返回 **ISO 8601 / UTC 原始值**（`2026-12-01T17:06:38Z` 或 `...+00:00`），**不得返回预格式化字符串**。
- 禁止出现 `strftime("%Y-%m-%d %H:%M")` 之类的输出（## 排查清单见迭代文档07 G-01）。
- 相对时间（"3 分钟前"）由前端语言字典处理，后端不参与。

## 2. 前端实现（逐字使用）

**关键口径（2026-12-02 修订）：不做时区换算。** 后端 `iso()` 返回的是**平台时区**的墙上时间
（`+00:00` / BST 期间 `+01:00`），展示时只重排格式、**不换算成浏览器本地时区**。
原因有三：①订单节点时间有就地编辑输入框，换算后列表钟点与输入框对不上；②管理员在 +08 打开后台
不应看到整体偏移 8 小时；③英国夏令时期间 UTC 化会整体差 1 小时。

**2026-12-04 修订（用户口径）：所有订单/记录时间只到分钟，不再显示秒。**
zh/ja/ko → `YYYY-MM-DD HH:mm`，其它语言 → `DD/MM/YYYY HH:mm`。时间**输入框**控件不变
（仍可精确到秒），只改展示。`parseParts` 新增「日/月/年」分支，因为展示串本身就是
`DD/MM/YYYY HH:mm`，幂等重排不能交给 `new Date()`（会把 `01/12/2026` 按美式读成 1 月 12 日）。

```js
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
```

## 3. 落地位置

| 端 | 文件 |
|----|------|
| 购物端 | `storefront/utils/datetime.js` |
| 商家端 | `merchant-web/src/folio/datetime.js`（`window.formatDateTime` / `window.stripSeconds` 暴露给 folio 脚本） |
| 管理端 | `admin-web/src/lib/datetime.js`（**待同步**：2026-12-04 去秒口径目前只落在购物端与商家端，管理端仍是 `HH:mm:ss`） |

三处函数体必须与本文件第 2 节**逐字一致**；如需改动，先改本文件再同步三处。

## 4. 语言判定

`locale` 入参取值：`zh-CN` / `zh` / `ja` / `ko` → `YYYY-MM-DD HH:mm`；`en` / `fr` / `de` / `nl` 或空 → `DD/MM/YYYY HH:mm`。

## 5. 不适用范围

- 时间**输入框**（节点时间编辑等）保持原控件行为（可精确到秒），不套此格式；只改展示。
- 仅年月日的配额/统计类字段用 `formatDate`。
- 聊天消息气泡时间仍用 `formatTimeHM`（只显示 `HH:mm`，2026-12-03 口径），不受本节影响。
