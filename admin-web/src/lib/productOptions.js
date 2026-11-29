// 商品池接口（GET /products）自 2026-11-29 起是「一行一个规格（SKU）」，
// 同一个 SPU 会连续出现多行。商品选择器（AppPicker）要按 SPU 去重，
// 否则同一商品重复出现，且 AppPicker 以 option.id 作 key 会产生重复 key。
export function uniqueSpuOptions(payload) {
  const seen = new Set()
  const items = (payload?.items || []).filter((item) => {
    const id = String(item?.id ?? '')
    if (!id || seen.has(id)) return false
    seen.add(id)
    return true
  })
  return { ...payload, items }
}
