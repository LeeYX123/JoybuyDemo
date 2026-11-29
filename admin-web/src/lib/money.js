// 管理端金额展示（迭代04 铁律：后台金额一律 "$" + 两位小数）。
// 与购物端 storefront/utils/display.js 的 formatDisplayPrice 保持同一口径，
// 只是管理端没有共享包，这里保留一份最小实现。
export function formatUsd(value) {
  if (value === null || value === undefined || value === '') return '—'
  const numeric = Number(value)
  if (!Number.isFinite(numeric)) return '—'
  try {
    return new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' }).format(numeric)
  } catch {
    return `$${numeric.toFixed(2)}`
  }
}
