// G-01 管理端时间显示口径（docs/datetime-format.md §2/§3）。
//
// 格式化函数本体在 lib/datetime.js（与文档第 2 节逐字一致，不许在这里另写分支）；
// 本文件只补两件事：
//   1) 取「当前界面语言」——管理端没有 i18n store，语言来源是 localStorage 语言键，
//      没有就退回 <html lang>（index.html 里是 zh-CN）；
//   2) 后端墙上时间切片——节点时间口径见 lib/nodeTimes.js 顶部注释：后端按平台时区
//      返回 ISO，展示只做格式重排，不跨时区换算，否则列表钟点会和就地编辑输入框对不上。
import { formatDate, formatDateTime } from './datetime'

const LOCALE_KEYS = ['joybuy.locale', 'joybuy.lang', 'admin.locale', 'locale', 'lang']

export function uiLocale() {
  if (typeof window === 'undefined') return 'zh-CN'
  try {
    for (const key of LOCALE_KEYS) {
      const value = window.localStorage.getItem(key)
      if (value) return value
    }
  } catch {
    // 隐私模式 / 禁用存储：退回文档语言，不阻断渲染。
  }
  const lang = typeof document !== 'undefined' ? document.documentElement?.lang : ''
  return lang || 'zh-CN'
}

// `2026-12-01T17:06:38+00:00` → `2026-12-01 17:06:38`（保留秒，丢掉时区偏移）；
// 已经是 `YYYY-MM-DD HH:mm(:ss)` 的原样返回；其它形态交给 datetime.js 原样透传。
function wallClockText(value) {
  if (value === null || value === undefined || value === '') return ''
  if (value instanceof Date || typeof value === 'number') return value
  const match = String(value).match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2})?)/)
  return match ? `${match[1]} ${match[2]}` : value
}

export function formatDisplayTime(value) {
  return formatDateTime(wallClockText(value), uiLocale())
}

export function formatDisplayDate(value) {
  return formatDate(wallClockText(value), uiLocale())
}
