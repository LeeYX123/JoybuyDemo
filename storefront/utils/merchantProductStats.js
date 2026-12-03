// 商家页面商品卡的销量/评价口径（文档07 C-16，2026-12-02）。
//
// 背景（已量化）：这些商品不是"值坏了"，而是**字段缺失**——`SpuDetail.sale_amount`
// 是**展示串**（"20+"、"8.3k+"），为空串时后端 `_product_payload` 输出 `null`；
// `rating_average` 在没有评分快照时同样为 `null`。旧模板用
// `v-if="rating > 0 || sold_amount"` 把整行藏掉 → 卡片两处都是空白。
//
// 现在的口径：两处**恒有内容**——评分缺失显示「暂无评价」，销量走
// `utils/saleLabel` 的全站统一口径（与详情页/商品卡同一个值，无数据则空串）。
// 这两个纯函数只负责"有没有值/值是什么"，文案由页面用 t() 拼（7 语种）。

import { soldDisplayLabel } from './saleLabel'

/** 有效评分（0 表示没有评分，不参与展示）。 */
export function merchantRatingValue(product) {
  const rating = Number(product?.rating_average)
  return Number.isFinite(rating) && rating > 0 ? rating : 0
}

/** 评分展示串（如 "★ 4.5"）；没有评分返回空串，由调用方落「暂无评价」。 */
export function merchantRatingLabel(product) {
  const value = merchantRatingValue(product)
  return value > 0 ? `★ ${value.toFixed(1)}` : ''
}

/**
 * 已售展示串（全站统一口径，见 utils/saleLabel.js）。
 *
 * 同一个 `SpuDetail.sale_amount`，店铺列表与详情页**逐字符相同**；没有数据时返回
 * 空串，由页面 `v-if` 整段不渲染（2026-12-03 批次5 用户拍板：不造假，真实数据由
 * reroll_sold_counts 补库，也不用 0 顶替）。
 */
export function merchantSoldLabel(product) {
  return soldDisplayLabel(product?.sold_amount)
}
