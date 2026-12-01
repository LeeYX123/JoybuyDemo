// 迭代文档07 C-08（拍板 DC-07：规则仅作用于购物端）：
// 「设置登录密码 / 修改密码 / 重置密码」三处共用这一份规则，不允许各页各写一套。
//
// 规则
//   1. 长度 8–30；
//   2. 不限字符——纯数字、纯字母、纯特殊字符、混合都可；
//   3. 唯一例外是空格：输入中的空格视为误触，提交前剔除（不报错），
//      长度按**剔除空格后**计算。
//
// 管理端/商家端维持原强度校验，不引用本模块。
export const PASSWORD_MIN_LENGTH = 8
export const PASSWORD_MAX_LENGTH = 30

// 空格包含半角、全角与不换行空格（复制粘贴时最容易混进来）。
const SPACE_PATTERN = /[\s\u00a0\u3000]+/g

/** 剔除所有空格（含全角/不换行空格）。 */
export function stripPasswordSpaces(value) {
  return String(value ?? '').replace(SPACE_PATTERN, '')
}

/** 提交前归一化：只做空格剔除，不改大小写、不裁剪其它字符。 */
export function normalizePassword(value) {
  return stripPasswordSpaces(value)
}

export const PASSWORD_ERROR = {
  EMPTY: 'EMPTY',
  TOO_SHORT: 'TOO_SHORT',
  TOO_LONG: 'TOO_LONG',
}

/**
 * 校验密码（按剔除空格后的长度）。
 * @returns {{ ok: boolean, code: string, password: string, length: number }}
 *   `password` 为已剔除空格、可直接提交的值。
 */
export function checkPassword(value) {
  const password = normalizePassword(value)
  if (!password) {
    return { ok: false, code: PASSWORD_ERROR.EMPTY, password, length: 0 }
  }
  if (password.length < PASSWORD_MIN_LENGTH) {
    return { ok: false, code: PASSWORD_ERROR.TOO_SHORT, password, length: password.length }
  }
  if (password.length > PASSWORD_MAX_LENGTH) {
    return { ok: false, code: PASSWORD_ERROR.TOO_LONG, password, length: password.length }
  }
  return { ok: true, code: '', password, length: password.length }
}

/** 便捷布尔判断（表单按钮可用性等场景）。 */
export function isPasswordValid(value) {
  return checkPassword(value).ok
}
