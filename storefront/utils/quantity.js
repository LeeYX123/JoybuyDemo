// PDP 数量输入的单一口径（2026-12-04 优化批次 S6）。
// 桌面 p/[id].vue 与移动 MobilePDP.vue 共用同一份 quantity，也共用这里的钳制规则：
//   > 99        → 99
//   0 / 负数    → 1
//   小数        → 截断取整（2.5 → 2）
//   空 / 非数字 → 失焦时回 1（输入过程中先放行，见 resolveQuantityInput）
export const MIN_QUANTITY = 1
export const MAX_QUANTITY = 99

/**
 * 解析成整数；空串 / 非数字返回 null（区别于 0，0 是合法数字但会被钳到 1）。
 * @param {unknown} value
 * @returns {number|null}
 */
export function parseQuantity(value) {
  if (typeof value === 'number') {
    return Number.isFinite(value) ? Math.trunc(value) : null
  }
  const raw = String(value ?? '').trim()
  if (!raw) return null
  const parsed = Number.parseFloat(raw)
  return Number.isFinite(parsed) ? Math.trunc(parsed) : null
}

/**
 * 钳制到 1–99；空 / 非数字按 1（失焦、change、+/- 都走这里）。
 * @param {unknown} value
 * @returns {number}
 */
export function clampQuantity(value) {
  const parsed = parseQuantity(value)
  if (parsed === null) return MIN_QUANTITY
  return Math.max(MIN_QUANTITY, Math.min(MAX_QUANTITY, parsed))
}

/**
 * 输入框实时钳制：空串返回 null（让用户能清空后重输，失焦再回 1），
 * 其余返回钳制后的整数。
 * @param {unknown} value
 * @returns {number|null}
 */
export function resolveQuantityInput(value) {
  if (!String(value ?? '').trim()) return null
  return clampQuantity(value)
}
