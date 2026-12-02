// 购物端全站无痕输入插件（2026-11-29）。
//
// 1. 焦点级拦截：Chrome 对 text 输入会在聚焦瞬间弹表单历史/Autofill 面板，
//    单靠 autocomplete 不够。空值 text/textarea 在 mousedown / focusin 时
//    临时 readOnly 一帧，浏览器不会弹面板；下一任务立即恢复可编辑
//    （不影响键入/IME/粘贴/Ctrl+Enter）。
// 2. 密码框非 WebKit 回退：登录/注册/改密密码框默认 type="text" +
//    CSS -webkit-text-security:disc（视觉圆点，且不触发 Chrome 保存密码气泡）。
//    不支持该 CSS 的内核（Firefox 等）动态改回 type="password" +
//    autocomplete="new-password"；此时「小眼睛」通过监听 data-masked 属性
//    在 password/text 之间切换（Blink/WebKit 下只切遮罩类，永远是 text）。
import { defineNuxtPlugin } from '#imports'
import { randomFieldName } from '../utils/noAutofill'

function isMaskableField(node) {
  if (!node || node.nodeType !== 1) return null
  if (node.tagName === 'TEXTAREA') return node
  if (node.tagName !== 'INPUT') return null
  const type = String(node.type || '').toLowerCase()
  const skip = [
    'hidden',
    'file',
    'checkbox',
    'radio',
    'button',
    'submit',
    'reset',
    'image',
    'range',
    'color',
  ]
  return skip.includes(type) ? null : node
}

function shieldAutofill(event) {
  const el = isMaskableField(event.target)
  if (!el || el.disabled || el.readOnly || el.value) return
  if (el.dataset.autofillShield === '1') return
  el.dataset.autofillShield = '1'
  el.readOnly = true
  setTimeout(() => {
    if (el.dataset.autofillShield === '1') {
      el.readOnly = false
      delete el.dataset.autofillShield
    }
  }, 0)
}

function webkitTextSecuritySupported() {
  try {
    return !!(window.CSS && CSS.supports && CSS.supports('-webkit-text-security', 'disc'))
  } catch {
    return false
  }
}

// 非 WebKit 内核：密文态用真正的 type="password"，明文态用 type="text"。
// 遮罩状态由组件写到 `data-masked`（"true"/"false"）上，点小眼睛时属性变化 →
// 这里跟着改 type（Blink/WebKit 支持 -webkit-text-security，完全不进这个分支）。
function syncPasswordType(el) {
  if (webkitTextSecuritySupported()) return
  const masked = el.getAttribute('data-masked') !== 'false'
  const next = masked ? 'password' : 'text'
  if (el.type !== next) el.type = next
  // 不用 new-password / current-password：那两个令牌会把字段标成"密码上下文"，
  // 与用户"不要记住密码"的铁律冲突（见 utils/noAutofill.js 的说明）。
  if (el.getAttribute('autocomplete') !== 'off') el.setAttribute('autocomplete', 'off')
}

function applyPasswordFallback(root = document) {
  if (!root || webkitTextSecuritySupported()) return
  if (root.nodeType === 1 && root.matches?.('input[data-role="password"]')) {
    syncPasswordType(root)
    return
  }
  root.querySelectorAll?.('input[data-role="password"]').forEach(syncPasswordType)
}

// 随机 name 只在客户端补：SSR 模板不带 name，避免服务端随机值与 hydrate 值不一致。
function ensureFieldName(el) {
  if (!isMaskableField(el)) return
  if (!/^f_[a-z0-9]{8}$/.test(el.getAttribute('name') || '')) {
    el.setAttribute('name', randomFieldName())
  }
}

function assignFieldNames(root = document) {
  if (!root) return
  if (root.nodeType === 1) ensureFieldName(root)
  else if (root.nodeType !== 9) return
  root.querySelectorAll?.('input, textarea').forEach(ensureFieldName)
}

export default defineNuxtPlugin(() => {
  document.addEventListener('mousedown', shieldAutofill, true)
  document.addEventListener('focusin', shieldAutofill, true)

  applyPasswordFallback()
  assignFieldNames(document)
  // 弹窗/分步表单按需插入密码框或输入框时，补 name / 非 WebKit 回退。
  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      // 明文/密文切换（非 WebKit 回退）：组件只改 data-masked，这里同步 type。
      if (mutation.type === 'attributes') {
        if (mutation.target?.matches?.('input[data-role="password"]')) {
          syncPasswordType(mutation.target)
        }
        continue
      }
      for (const node of mutation.addedNodes) {
        if (node.nodeType !== 1) continue
        if (node.matches?.('input[data-role="password"]')) applyPasswordFallback(node.parentNode || document)
        else if (node.querySelector?.('input[data-role="password"]')) applyPasswordFallback(node)
        assignFieldNames(node)
      }
    }
  })
  observer.observe(document.documentElement, {
    childList: true,
    subtree: true,
    attributes: true,
    attributeFilter: ['data-masked'],
  })
})
