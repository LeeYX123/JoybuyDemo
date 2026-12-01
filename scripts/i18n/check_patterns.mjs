// 读 candidates.json（数组），用真实 i18n 引擎判定哪些已被 PATTERNS 覆盖
import { readFileSync, writeFileSync } from 'node:fs'
import { translateZh } from '../../merchant-web/src/folio/locale-en.js'

const file = process.argv[2]
const list = JSON.parse(readFileSync(file, 'utf-8'))
const resolved = []
for (const text of list) {
  const out = translateZh(text)
  if (out && out !== text) resolved.push(text)
}
writeFileSync(file.replace('.json', '_pattern_hit.json'), JSON.stringify(resolved, null, 2))
console.log('pattern-covered:', resolved.length, '/', list.length)
