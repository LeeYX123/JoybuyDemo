// PDP「厂家保修」服务承诺的品类白名单（2026-12-01 用户拍板）。
//
// 「厂家保修1年」承诺只对下面这些**一级品类（根品类）**下的商品显示；
// 其它品类隐藏该条目（30 天退货 / 24/7 客户支持两项保留）。白名单收敛在
// 这一个常量里：未来增删品类只改这里，桌面 PDP 与移动端 PDP 共用。
//
// slug 对应后端 LocalCategory 一级节点（GET /api/v1/categories 的
// categories[].slug，与品类页 /s?category=、面包屑链接同一套 slug）：
// - electronics          电子产品
// - computers-accessories 计算机与配件
// - games-accessories     游戏
export const WARRANTY_ROOT_SLUGS = new Set([
  'electronics',
  'computers-accessories',
  'games-accessories',
])

/** 商品根品类在白名单里才显示「厂家保修」条目；空/未知 slug 一律隐藏。 */
export function warrantyEligible(rootSlug) {
  return WARRANTY_ROOT_SLUGS.has(String(rootSlug || ''))
}

/**
 * 从商品详情载荷解析根品类 slug（一级类目）。
 *
 * 判定依据与 PDP 面包屑同源：
 * 1. `category_slug`（商品的本地类目，可能是一级或二级）——在本地类目树里
 *    定位，命中一级返回自身、命中二级返回其父级；
 * 2. 回退 `category_breadcrumb`（源站商品类目链）——优先取 depth 0 那级的
 *    `local_slug`（ProductCategory → LocalCategory 回填映射）；
 * 3. 再回退按 depth 0 名称匹配本地树根（与 utils/pdpBreadcrumb 同口径，
 *    name/name_en/name_zh 三字段比较，禁止全树按名字找首个）。
 *
 * 都解析不出返回 ''（warrantyEligible('') === false，条目隐藏）。
 *
 * @param {object|null} data 商品详情载荷
 * @param {Array<object>} categories 本地类目树（roots，children 挂在根上）
 * @returns {string} 根品类 slug 或 ''
 */
export function resolveProductRootSlug(data, categories) {
  const tree = Array.isArray(categories) ? categories : []
  const slug = String(data?.category_slug || '').trim()
  if (slug) {
    for (const root of tree) {
      if (root?.slug === slug) return slug
      const child = (root?.children || []).find((candidate) => candidate?.slug === slug)
      if (child) return root.slug
    }
  }
  const crumbs = Array.isArray(data?.category_breadcrumb) ? data.category_breadcrumb : []
  if (!crumbs.length) return ''
  const rootCrumb = crumbs.find((crumb) => crumb?.depth === 0) || crumbs[0]
  const localSlug = String(rootCrumb?.local_slug || '').trim()
  if (localSlug) {
    for (const root of tree) {
      if (root?.slug === localSlug) return localSlug
      if ((root?.children || []).some((candidate) => candidate?.slug === localSlug)) {
        return root.slug
      }
    }
    return localSlug
  }
  const normalize = (value) =>
    String(value || '')
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, '')
  const target = normalize(rootCrumb?.name)
  if (target) {
    const matched = tree.find((root) =>
      [root?.name, root?.name_en, root?.name_zh].some(
        (name) => normalize(name) === target,
      ),
    )
    if (matched) return matched.slug
  }
  return ''
}
