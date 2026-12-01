// 迭代文档07 C-01：申请开店手机号规则（购物端前端预检，服务端为准）。
//
//   必填 → 去首尾空格 → **仅数字** → 长度 1–30。
// 不校验国家码格式、不校验号段：`1` 与 30 位数字都算合法。
// 提示要针对性（空 / 含字母 / 超长），文案由 utils/formCopy.js 提供，
// 这样桌面页与手机版共用同一套判断，不会一边能过一边不能过。
export const SHOP_PHONE_MAX_LENGTH = 30
const DIGITS_ONLY = /^\d+$/

export const SHOP_PHONE_ERROR = {
  EMPTY: 'EMPTY',
  NOT_DIGITS: 'NOT_DIGITS',
  TOO_LONG: 'TOO_LONG',
}

/** 去首尾空格（只做 trim，不删中间字符——中间有空格即为"含非数字"）。 */
export function normalizeShopPhone(value) {
  return String(value ?? '').trim()
}

/**
 * @returns {{ ok: boolean, code: string, phone: string }}
 *   `phone` 为可直接提交的值（已 trim）。
 */
export function checkShopPhone(value) {
  const phone = normalizeShopPhone(value)
  if (!phone) return { ok: false, code: SHOP_PHONE_ERROR.EMPTY, phone }
  if (!DIGITS_ONLY.test(phone)) return { ok: false, code: SHOP_PHONE_ERROR.NOT_DIGITS, phone }
  if (phone.length > SHOP_PHONE_MAX_LENGTH) {
    return { ok: false, code: SHOP_PHONE_ERROR.TOO_LONG, phone }
  }
  return { ok: true, code: '', phone }
}
