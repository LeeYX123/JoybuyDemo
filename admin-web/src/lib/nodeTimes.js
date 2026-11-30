// 订单节点时间「就地编辑 → 暂存 → 一次性提交」的纯函数集合（需求 05 A2-12 / A2-15 / A2-16）。
//
// 设计要点：
// 1) 时间统一用 datetime-local 的 `YYYY-MM-DDTHH:mm` 定长字符串，字典序 == 时间序，
//    避免每次比较都 `new Date()`（也避免时区二次转换导致显示漂移）。
// 2) 校验规则只有一条硬约束：任一节点**不得早于**前一节点，**允许相等**；
//    下单时间是最早节点，因此它不得晚于第一个物流节点。不做任何「自动顺延」。
// 3) 提交时才产生 patch；暂存阶段只改内存，不调接口（见 A2-15）。
//
// 本文件不依赖 Vue，便于 vitest 单独验证。

// —— 原文照用文案（一字不差，勿改写） ——
export const UNSAVED_CONFIRM_TEXT = '当前有修改未保存，是否要保存？'
export const PROGRESS_CONFLICT_TEXT = '订单进度已变更，请刷新后重试'
export const ONLY_COMPLETED_HINT = '仅已完成订单可修改下单时间'
export const ONLY_SHIPPED_HINT = '仅已发货订单可更新进度'
export const PROGRESS_END_HINT = '已到达最后一个节点'

/** 后端时间（ISO / 带空格）→ datetime-local 的 `YYYY-MM-DDTHH:mm`。 */
export function toInputValue(value) {
  if (value === null || value === undefined) return ''
  const text = String(value).trim()
  if (!text) return ''
  // 已经是本地墙上时间形状（后端按 X-Client-Timezone 转过时区），直接截到分钟，
  // 不再 `new Date()` 二次换算（否则会再偏移一次）。
  const match = text.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})/)
  if (match) return `${match[1]}T${match[2]}:${match[3]}`
  const date = new Date(text)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (number) => String(number).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(
    date.getHours(),
  )}:${pad(date.getMinutes())}`
}

/** 展示用时间：`YYYY-MM-DD HH:mm`；缺失显示「—」（不隐藏、不显示 1970）。 */
export function formatNodeTime(value) {
  const input = toInputValue(value)
  return input ? input.replace('T', ' ') : '—'
}

function earlierMessage(name, time) {
  // 文案模板来自需求 05 A2-12，必须指出具体节点。
  return `节点时间不能早于上一节点（${name} ${formatNodeTime(time)}）`
}

function laterMessage(name, time) {
  // A2-12 只给了「早于上一节点」的模板；「A 改晚撞到 B」用对称模板，同样点名具体节点。
  return `节点时间不能晚于下一节点（${name} ${formatNodeTime(time)}）`
}

/**
 * 校验整条节点链（含下单时间）。
 * @param {{created?: string, nodes?: Array<{code: string, name: string, value: string}>}} input
 * @returns {{ok: true} | {ok: false, code: string, message: string}}
 */
export function validateNodeChain({ created = '', nodes = [] } = {}) {
  const createdValue = toInputValue(created)
  const filled = nodes
    .map((node, index) => ({
      code: node.code || `node_${index}`,
      name: node.name || `节点 ${index + 1}`,
      value: toInputValue(node.value),
    }))
    .filter((node) => node.value)

  // 下单时间是最早节点：晚于第一个物流节点时，冲突方是那个物流节点。
  // 文案与后端 `CREATED_AFTER_NODE` 完全一致（同一场景两条链路同一句话）。
  if (createdValue && filled.length && createdValue > filled[0].value) {
    return {
      ok: false,
      code: filled[0].code,
      message: `下单时间不能晚于下一节点（${filled[0].name} ${formatNodeTime(filled[0].value)}）`,
    }
  }

  // 先查「早于上一节点」（用户改的是后一个节点时，报错要指向他刚改的那个节点），
  // 再查「晚于下一节点」（用户把前一个节点往后改撞到后一个节点时才会命中）。
  for (let index = 0; index < filled.length; index += 1) {
    const current = filled[index]
    const previous =
      index === 0
        ? createdValue
          ? { name: '下单时间', value: createdValue }
          : null
        : filled[index - 1]
    if (previous && current.value < previous.value) {
      return { ok: false, code: current.code, message: earlierMessage(previous.name, previous.value) }
    }
  }
  for (let index = 0; index < filled.length; index += 1) {
    const current = filled[index]
    const next = filled[index + 1]
    if (next && next.value < current.value) {
      return { ok: false, code: current.code, message: laterMessage(next.name, next.value) }
    }
  }
  return { ok: true }
}

/** 单点校验：只改一个节点（或下单时间）时用，返回与整链校验一致的文案。 */
export function validateTimeEdit({ created = '', nodes = [] } = {}) {
  return validateNodeChain({ created, nodes })
}

/**
 * 就地编辑单点时用：先看被改的那个节点与前后邻居的关系，
 * 保证提示指向「刚被改动的节点」，而不是整链里最先出问题的那一个。
 */
export function validateNodeEdit({ code = '', created = '', nodes = [] } = {}) {
  const list = nodes.map((node, index) => ({
    code: node.code || `node_${index}`,
    name: node.name || `节点 ${index + 1}`,
    value: toInputValue(node.value),
  }))
  const index = list.findIndex((node) => node.code === code)
  if (code === 'created_at' || index < 0) return validateNodeChain({ created, nodes })
  const current = list[index]
  if (!current.value) return validateNodeChain({ created, nodes })

  let previous = null
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    if (list[cursor].value) {
      previous = list[cursor]
      break
    }
  }
  if (!previous && toInputValue(created)) {
    previous = { name: '下单时间', value: toInputValue(created) }
  }
  if (previous && current.value < previous.value) {
    return { ok: false, code: current.code, message: earlierMessage(previous.name, previous.value) }
  }
  const next = list.slice(index + 1).find((node) => node.value)
  if (next && next.value < current.value) {
    return { ok: false, code: current.code, message: laterMessage(next.name, next.value) }
  }
  return validateNodeChain({ created, nodes })
}

/**
 * 计算「暂存 → 提交」的增量。没有变化返回 null。
 * 正式契约（be-ops 已实现）：`{ nodes: [{code, occurred_at}], created_at? }`。
 * **只提交真正改动的节点**——把 8 项全传会命中「已存在的节点时间不能清空」。
 */
export function buildTimePatch({ created = '', baselineCreated = '', nodes = [] } = {}) {
  const changes = nodes
    .filter((node) => toInputValue(node.value) !== toInputValue(node.baseline))
    .map((node) => ({ code: node.code, occurred_at: toInputValue(node.value) || null }))
  const createdChanged = toInputValue(created) !== toInputValue(baselineCreated)
  if (!changes.length && !createdChanged) return null
  const patch = {}
  if (changes.length) patch.nodes = changes
  if (createdChanged) patch.created_at = toInputValue(created) || null
  return patch
}

/** 是否存在未保存的暂存（决定是否弹「当前有修改未保存，是否要保存？」）。 */
export function hasStagedChanges(input) {
  return buildTimePatch(input) !== null
}

/**
 * 兼容兜底：更早的后端只认「按节点下标排列的数组」node_times。
 * 仅在正式契约返回 `NODE_TIMES_INVALID`（不认新写法）时才用。
 */
export function buildLegacyTimePatch({ created = '', baselineCreated = '', nodes = [] } = {}) {
  const patch = buildTimePatch({ created, baselineCreated, nodes })
  if (!patch) return null
  const legacy = {}
  if (patch.nodes) legacy.node_times = nodes.map((node) => toInputValue(node.value) || null)
  if ('created_at' in patch) legacy.created_at = patch.created_at
  return legacy
}

/** 哪些节点被改过（用于渲染「未保存」标记）。 */
export function stagedNodeCodes(nodes = []) {
  return new Set(
    nodes
      .filter((node) => toInputValue(node.value) !== toInputValue(node.baseline))
      .map((node) => node.code),
  )
}
