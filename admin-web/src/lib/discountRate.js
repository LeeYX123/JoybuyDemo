// 折扣（成本价减免百分比）的**唯一**前端校验口径（文档 04 M05 v1.1）。
//
// - 语义：20 → 成本价 = 零售价 × 80%，顾客价（零售价）不变；
// - 规则：必填且 0 < 值 ≤ 100，允许两位小数；留空 / 0 / 负数 / 超 100 一律拦截；
// - 入驻审核弹窗与「编辑商家」弹窗共用本函数，不得出现第二套解释。
export const DISCOUNT_MAX = 100

// 返回错误文案；合法时返回空串。
export function validateDiscountRate(raw, label = '折扣') {
  const text = String(raw ?? '').trim()
  if (text === '') return `${label}不能为空`
  if (!/^\d+(\.\d+)?$|^\.\d+$/.test(text)) return `${label}必须是数字`
  if (/\.\d{3,}$/.test(text)) return `${label}最多保留两位小数`
  const value = Number(text)
  if (!Number.isFinite(value)) return `${label}必须是数字`
  if (value <= 0) return `${label}必须大于 0`
  if (value > DISCOUNT_MAX) return `${label}取值范围为 0 < ${label} ≤ 100`
  return ''
}

// 校验整组（折扣 + 活动商品折扣），返回 { discount, activity } 错误文案。
export function validateDiscountRates({ discount, activity }) {
  return {
    discount: validateDiscountRate(discount, '折扣'),
    activity: validateDiscountRate(activity, '活动商品折扣'),
  }
}
