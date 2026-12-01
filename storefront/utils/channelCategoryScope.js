// 频道页（/minihome/<code>）商品楼层的类目作用域（功能需求迭代文档07 C-05 / RK-04）。
//
// 背景：频道页的「运营楼层」（/api/v1/channels/<code>/modules）由运营按真站
// 抓取配置，楼层里的商品**不保证**属于该频道的根类目——例如 Gaming 频道的
// 「New Arrivals」里挂了主板（gaming-pc-components，属【计算机与配件】），
// Home-Appliances 的「New in Electric Mobility」整层是电动车（outdoor-sports）。
// DC-04 拍板「品类/频道页不允许任何非过滤区块」，所以楼层商品必须按该频道根
// 类目的**子树**过滤，且过滤要在 SSR 阶段完成（页面组件里 computed），不能靠
// 客户端隐藏。
//
// 这里的函数全部是纯函数（vitest 覆盖），页面只负责调用 + 渲染。

// slug / code 归一化：只留小写字母数字，`clothing-accessories` 与
// `uk-minihp-clothing-footwear-acc-` 这类写法差异不参与比较。
export function normaliseCategoryToken(value) {
  return String(value || '')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '')
}

// code 里的通用词（站点/频道前缀），推导映射时不计入 token。
const GENERIC_CODE_TOKENS = new Set(['uk', 'nl', 'mini', 'hp', 'minihp', 'channel', 'home'])

function codeTokens(value) {
  return new Set(
    String(value || '')
      .toLowerCase()
      .split(/[^a-z0-9]+/)
      .filter((token) => token && !GENERIC_CODE_TOKENS.has(token)),
  )
}

/**
 * 收集某个一级类目的整棵子树 slug 集合（自身 + 所有后代）。
 * 数据来自 useCategoryTree 的接口树（roots[].children 可再嵌套），不写死清单。
 */
export function collectSubtreeSlugs(categories, slug) {
  const target = String(slug || '')
  const slugs = new Set()
  if (!target) return slugs
  const stack = []
  for (const root of categories || []) {
    if (root?.slug === target) {
      stack.push(root)
      break
    }
  }
  while (stack.length) {
    const node = stack.pop()
    if (!node?.slug || slugs.has(node.slug)) continue
    slugs.add(node.slug)
    for (const child of node.children || []) stack.push(child)
  }
  return slugs
}

/**
 * 频道 code → 根类目 slug。
 * 1) 接口声明的 `channel_code`（首选，与页头品类入口同源）；
 * 2) 取不到时按 token 集合相等推导（`mini-hp-nl-sports-outdoor` ↔ `outdoor-sports`）；
 * 3) 仍推导不出返回 null —— 调用方**不过滤**（宁可不改，也不误杀）。
 */
export function channelRootSlugForCode(categories, code) {
  const value = String(code || '').trim()
  if (!value) return null
  const roots = (categories || []).filter((root) => root?.slug)

  const declared = roots.find((root) => root.channel_code === value)
  if (declared) return declared.slug

  const normalised = normaliseCategoryToken(value)
  const exact = roots.find((root) => normaliseCategoryToken(root.slug) === normalised)
  if (exact) return exact.slug

  const tokens = codeTokens(value)
  if (tokens.size) {
    const byTokens = roots.find((root) => {
      const slugTokens = codeTokens(root.slug)
      if (slugTokens.size !== tokens.size) return false
      for (const token of tokens) if (!slugTokens.has(token)) return false
      return true
    })
    if (byTokens) return byTokens.slug
  }
  return null
}

/**
 * 只保留 `category_slug` 落在子树集合内的商品。
 * - `allowed` 为空（映射推导不出）时原样返回，不做任何过滤；
 * - 商品没有 `category_slug`（接口未给类目）视为**无法归属**，一并剔除：
 *   品类页的验收口径是「逐条属于该子树」，无法证明归属的不能渲染。
 */
export function filterProductsByCategoryScope(products, allowed) {
  const list = Array.isArray(products) ? products : []
  if (!allowed || !allowed.size) return list
  return list.filter((product) => {
    const slug = product?.category_slug
    return typeof slug === 'string' && slug ? allowed.has(slug) : false
  })
}
