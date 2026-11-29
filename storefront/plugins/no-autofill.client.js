// 购物端全站无痕输入插件（2026-11-29）。
//
// 1. 焦点级拦截：Chrome 对 text 输入会在聚焦瞬间弹表单历史/Autofill 面板，
//    单靠 autocomplete 不够。空值 text/textarea 在 mousedown / focusin 时
//    临时 readOnly 一帧，浏览器不会弹面板；下一任务立即恢复可编辑
//    （不影响键入/IME/粘贴/Ctrl+Enter）。
// 2. 密码框非 WebKit 回退：登录/注册/改密密码框默认 type="text" +
//    CSS -webkit-text-security:disc（视觉圆点，且不触发 Chrome 保存密码气泡）。
//    不支持该 CSS 的内核（Firefox 等）动态改回 type="password" +
//    autocomplete="new-password"。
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

function applyPasswordFallback(root = document) {
  if (webkitTextSecuritySupported()) return
  root.querySelectorAll('input[data-role="password"]').forEach((el) => {
    if (el.type !== 'password') {
      el.type = 'password'
      el.setAttribute('autocomplete', 'new-password')
    }
  })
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
      for (const node of mutation.addedNodes) {
        if (node.nodeType !== 1) continue
        if (node.matches?.('input[data-role="password"]')) applyPasswordFallback(node.parentNode || document)
        else if (node.querySelector?.('input[data-role="password"]')) applyPasswordFallback(node)
        assignFieldNames(node)
      }
    }
  })
  observer.observe(document.documentElement, { childList: true, subtree: true })
})
