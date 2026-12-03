// PDP 顶部「评分 | 已售」展示值（需求文档03 22.1-5、23.1-2/3）。
//
// 真站口径：商品名下方一行「★ 4.8 | 已售 7k+ 件」；评价条数按 23.1-2 不再
// 展示。评分来自详情接口的 review_summary；销量用后端已落库的
// SpuDetail.sale_amount（详情接口顶层 sale_amount，展示字符串如 "10k+"）。
//
// 2026-12-03（批次5）：已售的格式化搬到 `utils/saleLabel.js`，商品卡 / 活动卡 /
// 店铺页 / 移动首页 / 详情页**共用同一个函数**（同一商品在任意入口得到同一个串，
// 修掉「列表 0 已售、详情 27k+」）。空值不再生成任何占位数字（用户 2026-12-03 拍板：
// 数据缺失就补真实数据，前端不造假）。这里保留旧导出名，pages/p/[id].vue 与既有
// 测试无需改动。
export { soldDisplayLabel as soldCountLabel } from './saleLabel'

export function ratingAverageLabel(reviewSummary) {
  const average = Number(reviewSummary?.average)
  return Number.isFinite(average) && average > 0 ? average.toFixed(1) : '—'
}
