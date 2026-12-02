// 通知/工单「对话记录」的角色署名（#5，2026-12-02）。
// 之前在 NotificationsView 里用二元兜底 `role === 'PLATFORM' ? 平台 : 商家`，
// 买家侧的消息会被写成【平台 · 超级管理员】（author_label 是平台员工的
// display_name）。这里统一：
//   - PLATFORM → 平台、MERCHANT → 商家、BUYER → 买家；
//   - 买家侧署名取买家昵称（管理器写入 author_label，见 views_notifications
//     `_review_buyer_label`）；写不到昵称时为空，前端只显示「买家」，
//     绝不回退成平台员工的 display_name（那正是 #5 的 bug 现场）；
//   - 历史数据只有平台/商家两侧，未知值一律按商家，避免出现空署名。
export const REPLY_ROLE_LABELS = {
  PLATFORM: '平台',
  MERCHANT: '商家',
  BUYER: '买家',
}

export function replyRoleKey(reply) {
  const role = String(reply?.role || '')
    .trim()
    .toUpperCase()
  return REPLY_ROLE_LABELS[role] ? role : 'MERCHANT'
}

export function replyRoleLabel(reply) {
  return REPLY_ROLE_LABELS[replyRoleKey(reply)]
}

export function replyAuthorLabel(reply) {
  // 买家侧：author 是买家昵称（后端写入）；取不到就留空，模板只渲染「买家」。
  if (replyRoleKey(reply) === 'BUYER') return String(reply?.author || '').trim()
  return reply?.author || '—'
}
