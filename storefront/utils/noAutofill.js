// 全站输入框关闭浏览器自动填充 / 保存 / 历史记忆（2026-11-29 起登录/注册页也纳入）。
//
// 背景（HANDOFF「购物端输入框无痕化」）：
// - Chrome 对地址、姓名、电话、邮箱等字段有强启发式，`autocomplete="off"` 常被忽略；
//   `autocomplete="new-password"` 是 Chrome 明确尊重的令牌，对非密码字段同样抑制
//   autofill 建议，因此个人资料/地址/联系方式/凭证类统一用它；
// - 搜索、日期、数量等非个人字段用 `off`，避免保留历史但仍不影响语义；
// - `name` 由 plugins/no-autofill.client.js 在客户端挂载/插入时统一补成
//   `f_<8位随机>`：不放进 SSR 模板，避免服务端随机值与客户端 hydrate 值不一致。
// - data-lpignore / data-1p-ignore / data-form-type=other 防第三方密码管理器。

const COMMON = {
  spellcheck: 'false',
  autocapitalize: 'off',
  autocorrect: 'off',
  'data-lpignore': 'true',
  'data-1p-ignore': 'true',
  'data-form-type': 'other',
}

export function randomFieldName() {
  return 'f_' + Math.random().toString(36).slice(2, 10)
}

// 个人资料 / 地址 / 联系方式 / 密码类：Chrome 会忽略 off，用 new-password 抑制。
export const noAutofill = {
  ...COMMON,
  autocomplete: 'new-password',
}

// 登录/注册的「身份」字段（邮箱 / 手机号）——2026-12-03：必须用 off。
//
// 这里**不能**沿用 noAutofill 的 `new-password`：那个令牌会把字段标成「密码上下文」，
// Chrome 的密码管理器反而更愿意把它和后面的密码框配成一组凭证，于是
//   ① 邮箱框聚焦时弹出上次输入的邮箱历史（表单历史按 name 记忆）；
//   ② 密码框被自动回填整组凭证；
//   ③ 提交后弹「保存密码」。
// off + 随机 name（plugins/no-autofill.client.js 客户端补）+ 表单级 off 三件套才是
// 干净的口径；密码框本身另见 ui/PasswordField.vue 的「无 type=password」方案。
export const noAutofillIdentity = {
  ...COMMON,
  autocomplete: 'off',
}

// 搜索 / 筛选 / 日期 / 数量类：只是不要历史记忆，用 off 保留语义。
export const noAutofillSearch = {
  ...COMMON,
  autocomplete: 'off',
}
