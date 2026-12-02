// 申请开店表单的文本上限（2026-12-02 用户实测口径）。
//
// 规则：
// - 姓名 / 店铺名称：不限制字符集，1–100 字符；
// - 个人居住地址：不限制字符集，1–500 字符；
// - 手机号：仅数字 1–30 位（见 utils/shopPhone.js，本次不变）。
//
// 与后端 `merchant_ops/views_shop_application.py` 的
// MAX_USER_NAME_LENGTH / MAX_SHOP_NAME_LENGTH / MAX_ADDRESS_LENGTH 同口径，
// 以及 `merchants/models.py` 的列宽（100/100/500，迁移 0014）。
export const MAX_NAME_LENGTH = 100
export const MAX_ADDRESS_LENGTH = 500
