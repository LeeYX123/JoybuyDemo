// 全站「已售」展示口径（2026-12-03 批次5 统一）。
//
// 唯一数据源：`SpuDetail.sale_amount`（爬虫抓的展示串，如 "2k+"、"461"）。
// 店铺列表（backend/merchants/public_views.py:306-312 → :131）、详情
// （backend/catalog/detail_views.py:834）、搜索/活动/频道都读**同一个字段**；
// 数据库里没有商家级销量，也没有 sold_count / sales_count / 订单聚合。
//
// 之前的 bug：同一个空值被三处不同兜底——详情按 public_id 哈希编出 10k~30k、
// 店铺页归 0、商品卡整段不渲染，于是「列表 0 已售 / 详情 27k+」。
// 2026-12-03 用户拍板：**空值不许造假**（销量为空就补真实数据，见
// `reroll_sold_counts`），前端不生成任何数字，也不拿 0 顶替。
//
// 现在只有一条规则，所有入口都调这个函数：
//   - 有值：归一化成带 `+` 的展示串（"461"→"461+"、"12000"→"12k+"、"1.5k+"→"1.5k+"）；
//   - 空值/缺字段：返回空串，调用方用 `v-if` 整段不渲染。

/** 已售展示串（含 `+`）；没有数据时返回空串（调用方不渲染该段）。 */
export function soldDisplayLabel(saleAmount) {
  const stored = String(saleAmount ?? '').trim()
  if (!stored) return ''
  const match = /^([0-9]+(?:\.[0-9]+)?)\s*([kKmM]?)\+?$/.exec(stored.replaceAll(',', ''))
  if (!match) return stored.endsWith('+') ? stored : `${stored}+`
  const numeric = Number(match[1])
  const unit = match[2].toLowerCase()
  if (unit) return `${trimNumber(numeric)}${unit}+`
  if (numeric >= 1000) return `${trimNumber(Math.round(numeric / 100) / 10)}k+`
  return `${Math.round(numeric)}+`
}

function trimNumber(value) {
  return String(Number(Number(value).toFixed(1)))
}
