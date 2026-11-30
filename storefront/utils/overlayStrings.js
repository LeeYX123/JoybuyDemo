// 2026-11-28：日语静态页文案覆盖层。
//
// 静态页的 `en` 对象里既有纯字符串，也有函数（如 `payAfter(days)`）和图片路径；
// 直接生成一份 JSON 版 `ja` 会把函数丢掉（joyplus 因此 500）。所以改成
// “以 en 为骨架、只替换字典里存在的字符串”：结构、函数、图标原样保留。
export function overlayStrings(node, dictionary) {
  if (typeof node === 'string') {
    return dictionary[node] ?? node
  }
  if (Array.isArray(node)) {
    return node.map((item) => overlayStrings(item, dictionary))
  }
  if (node && typeof node === 'object') {
    const out = {}
    for (const [key, value] of Object.entries(node)) {
      out[key] = overlayStrings(value, dictionary)
    }
    return out
  }
  return node
}
