// 商品池品类筛选：一级品类 + 可选二级品类（2026-12-02 用户口径）。
//
// 交互：先选一级品类，可直接查询（按整棵子树匹配）；再选该一级下的二级品类，
// 则按二级精确查询。二级列表只来自已选一级，避免跨品类误选。

function sortByOrder(items) {
  return [...items].sort((a, b) => {
    const delta = (a.sort_order ?? 0) - (b.sort_order ?? 0)
    if (delta !== 0) return delta
    return String(a.name_zh || a.name_en || '').localeCompare(
      String(b.name_zh || b.name_en || ''),
      'zh-CN',
    )
  })
}

export function parentCategoryOptions(categories) {
  return sortByOrder((categories || []).filter((item) => (item.depth ?? 0) === 0))
}

export function childCategoryOptions(categories, parentId) {
  if (!parentId) return []
  return sortByOrder(
    (categories || []).filter(
      (item) => item.depth === 1 && item.parent_id === parentId,
    ),
  )
}

// 上送后端的 category 参数：选了二级用二级，否则用一级（后端按 path 子树匹配）。
export function categoryFilterParam(parentId, childId) {
  return childId || parentId || ''
}
