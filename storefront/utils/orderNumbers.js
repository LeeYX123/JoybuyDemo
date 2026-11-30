// 迭代文档05 X2-01：购物端一律展示**子订单号**，父订单号不展示。
//
// 数据口径（后端契约）：买家订单列表/详情里的 `merchant_orders[]` 是商家子单，
// `id` 即子单号（JYO+YYYYMMDD+6 位）；父订单号 `public_id` 只做内部关联与路由
// （详情页 URL 仍是父单号，搜索也仍支持两种单号）。一个父单拆多个子单时按子单
// 逐行展示（不合并成一行），因此这里返回数组。
//
// 兼容：老 payload 没有 `merchant_orders[].id` 时退回父单号，避免列表出现空白
// 编号——后端补齐字段后自动切换为子单号，无需再改前端。

export function subOrderNumbers(order) {
  const subs = Array.isArray(order?.merchant_orders) ? order.merchant_orders : []
  const numbers = subs.map((sub) => String(sub?.id || sub?.public_id || '')).filter(Boolean)
  return [...new Set(numbers)]
}

export function orderDisplayNumbers(order) {
  const subs = subOrderNumbers(order)
  if (subs.length) return subs
  const parent = String(order?.public_id || '')
  return parent ? [parent] : []
}

/** 单号展示：多子单用「, 」连接（配合 CSS 允许换行，不截断）。 */
export function orderDisplayNumber(order) {
  return orderDisplayNumbers(order)
    .map((value) => value.toUpperCase())
    .join(', ')
}
