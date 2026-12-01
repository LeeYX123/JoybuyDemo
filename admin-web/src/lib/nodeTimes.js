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

// 2026-12-01：三端时间展示统一按平台时区（后端 TIME_ZONE=Europe/London）。
// 后端返回平台时区的 ISO 字符串，前端一律「原样切片」，不得用 new Date() 取浏览器
// 时区字段；只有「是否晚于当前时间」需要时间戳时，才用 Intl 求平台时区偏移换算。
export const PLATFORM_TIME_ZONE = 'Europe/London'

// —— 原文照用文案（一字不差，勿改写） ——
export const UNSAVED_CONFIRM_TEXT = '当前有修改未保存，是否要保存？'
export const PROGRESS_CONFLICT_TEXT = '订单进度已变更，请刷新后重试'
export const ONLY_COMPLETED_HINT = '仅已完成订单可修改下单时间'
export const ONLY_SHIPPED_HINT = '仅已发货订单可更新进度'
export const PROGRESS_END_HINT = '已到达最后一个节点'

// 2026-12-01（用户指定原话）：节点时间只允许两句提示。
// 1) 早于上一阶段 → 主体固定这句，括号里补具体上一阶段与时间；
// 2) 确实晚于服务器当前时间 → 只在这句成立时才提示，杜绝「改成什么时间都报」的误报。
export const NODE_EARLIER_TEXT = '当前节点时间不能早于上一阶段节点的时间'
export const NODE_FUTURE_TEXT = '节点时间不能晚于当前系统时间'
// 后端 `node_time_fields.rule.message_template` 的本地兜底模板（占位符与后端同口径）。
export const DEFAULT_RULE_TEMPLATE = `${NODE_EARLIER_TEXT}（{上一节点名} {时间}）`
// 与服务端时间允许的误差（3 分钟）：网络延迟 + 本地时钟偏差不该触发「晚于当前系统时间」。
export const FUTURE_TOLERANCE_MS = 3 * 60 * 1000

/**
 * 渲染「早于上一阶段」提示：优先用后端下发的模板，本地只做兜底。
 * 模板里支持 `{上一节点名}` / `{上一阶段名}` / `{节点名}` 与 `{时间}`。
 */
export function renderNodeTimeMessage({ template = '', name = '', time = '' } = {}) {
  const tpl = String(template || '').trim() || DEFAULT_RULE_TEMPLATE
  return tpl
    .replace(/\{上一节点名\}|\{上一阶段名\}|\{节点名\}|\{name\}/g, String(name || ''))
    .replace(/\{时间\}|\{time\}/g, formatNodeTime(time))
    .replace(/\s+/g, ' ')
    .trim()
}

/**
 * 本地即时校验的「未来时间」判定：只有确实超过服务器当前时间（含 3 分钟容差）
 * 才返回 true。后端按平台时区回传墙上时间，这里也按平台时区解释（不看浏览器时区）。
 */
export function isFutureNodeTime(value, now = Date.now()) {
  const input = toInputValue(value)
  if (!input) return false
  const timestamp = platformWallTimeToMs(input)
  if (!Number.isFinite(timestamp)) return false
  return timestamp > Number(now) + FUTURE_TOLERANCE_MS
}

/** 平台时区（Europe/London）在某绝对时刻的偏移分钟数（处理 BST/GMT 夏令时）。 */
function platformOffsetMinutes(timestamp) {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: PLATFORM_TIME_ZONE,
    hourCycle: 'h23',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).formatToParts(new Date(timestamp))
  const pick = (type) => Number((parts.find((part) => part.type === type) || {}).value)
  const wallClockAsUtc = Date.UTC(
    pick('year'),
    pick('month') - 1,
    pick('day'),
    pick('hour'),
    pick('minute'),
    pick('second'),
  )
  return Math.round((wallClockAsUtc - Math.floor(timestamp / 1000) * 1000) / 60000)
}

/**
 * 平台时区的墙上时间（`YYYY-MM-DDTHH:mm`，表单输入/回填的形状）→ 绝对毫秒。
 * 表单里的 naive 字符串按口径就代表平台时间，不能用浏览器时区解析。
 */
export function platformWallTimeToMs(value) {
  const input = toInputValue(value)
  const match = input && input.match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/)
  if (!match) return NaN
  const [year, month, day, hour, minute] = match.slice(1).map(Number)
  const guess = Date.UTC(year, month - 1, day, hour, minute)
  // 用偏移再修正一次：跨夏令时切换日也能落到正确的墙上时间。
  const offset = platformOffsetMinutes(guess - platformOffsetMinutes(guess) * 60000)
  return guess - offset * 60000
}

/** 后端时间（平台时区 ISO / 带空格）→ datetime-local 的 `YYYY-MM-DDTHH:mm`。 */
export function toInputValue(value) {
  if (value === null || value === undefined) return ''
  const text = String(value).trim()
  if (!text) return ''
  // 后端已统一返回平台时区的 ISO 字符串：只截取墙上时间，绝不再 `new Date()`
  // 转成浏览器时区（否则会二次偏移）。
  const match = text.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})/)
  return match ? `${match[1]}T${match[2]}:${match[3]}` : ''
}

/** 展示用时间：`YYYY-MM-DD HH:mm`；缺失显示「—」（不隐藏、不显示 1970）。 */
export function formatNodeTime(value) {
  const input = toInputValue(value)
  return input ? input.replace('T', ' ') : '—'
}

function earlierMessage(name, time, template = '') {
  // 文案主体固定为「当前节点时间不能早于上一阶段节点的时间」，括号点名上一阶段。
  return renderNodeTimeMessage({ template, name, time })
}

function laterMessage(name, time, template = '') {
  // 「把前一个节点改晚了」= 后一个节点早于它的上一阶段，主体仍是同一句，
  // 括号里点名被撞到的那个节点（旧模板「不能晚于下一节点」已废弃）。
  return renderNodeTimeMessage({ template, name, time })
}

/**
 * 校验整条节点链（含下单时间）。
 * @param {{created?: string, nodes?: Array<{code: string, name: string, value: string}>,
 *          ruleTemplate?: string, now?: number}} input
 * @returns {{ok: true} | {ok: false, code: string, message: string}}
 */
export function validateNodeChain({ created = '', nodes = [], ruleTemplate = '', now } = {}) {
  const createdValue = toInputValue(created)
  const filled = nodes
    .map((node, index) => ({
      code: node.code || `node_${index}`,
      name: node.name || `节点 ${index + 1}`,
      value: toInputValue(node.value),
    }))
    .filter((node) => node.value)

  // 未来时间：只有确实晚于服务器当前时间（含容差）才拦，避免误报。
  if (createdValue && isFutureNodeTime(createdValue, now)) {
    return { ok: false, code: 'created_at', message: NODE_FUTURE_TEXT }
  }
  for (const node of filled) {
    if (isFutureNodeTime(node.value, now)) {
      return { ok: false, code: node.code, message: NODE_FUTURE_TEXT }
    }
  }

  // 下单时间是最早节点：晚于第一个物流节点时，冲突方是那个物流节点。
  if (createdValue && filled.length && createdValue > filled[0].value) {
    return {
      ok: false,
      code: filled[0].code,
      message: earlierMessage(filled[0].name, filled[0].value, ruleTemplate),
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
      return {
        ok: false,
        code: current.code,
        message: earlierMessage(previous.name, previous.value, ruleTemplate),
      }
    }
  }
  for (let index = 0; index < filled.length; index += 1) {
    const current = filled[index]
    const next = filled[index + 1]
    if (next && next.value < current.value) {
      return { ok: false, code: current.code, message: laterMessage(next.name, next.value, ruleTemplate) }
    }
  }
  return { ok: true }
}

/** 单点校验：只改一个节点（或下单时间）时用，返回与整链校验一致的文案。 */
export function validateTimeEdit({ created = '', nodes = [], ruleTemplate = '', now } = {}) {
  return validateNodeChain({ created, nodes, ruleTemplate, now })
}

/**
 * 就地编辑单点时用：先看被改的那个节点与前后邻居的关系，
 * 保证提示指向「刚被改动的节点」，而不是整链里最先出问题的那一个。
 */
export function validateNodeEdit({
  code = '',
  created = '',
  nodes = [],
  ruleTemplate = '',
  now,
} = {}) {
  const list = nodes.map((node, index) => ({
    code: node.code || `node_${index}`,
    name: node.name || `节点 ${index + 1}`,
    value: toInputValue(node.value),
  }))
  const index = list.findIndex((node) => node.code === code)
  if (code === 'created_at' || index < 0) {
    return validateNodeChain({ created, nodes, ruleTemplate, now })
  }
  const current = list[index]
  if (!current.value) return validateNodeChain({ created, nodes, ruleTemplate, now })

  // 只对「刚改的这个值」判未来时间，历史节点不重复判（避免误报）。
  if (isFutureNodeTime(current.value, now)) {
    return { ok: false, code: current.code, message: NODE_FUTURE_TEXT }
  }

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
    return {
      ok: false,
      code: current.code,
      message: earlierMessage(previous.name, previous.value, ruleTemplate),
    }
  }
  const next = list.slice(index + 1).find((node) => node.value)
  if (next && next.value < current.value) {
    return { ok: false, code: current.code, message: laterMessage(next.name, next.value, ruleTemplate) }
  }
  return validateNodeChain({ created, nodes, ruleTemplate, now })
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
