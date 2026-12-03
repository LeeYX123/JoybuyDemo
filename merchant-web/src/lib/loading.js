// 商家端全局数据加载态（2026-12-03）。
//
// 所有 API 请求都经过 lib/api.js 的 apiRequest；这里用计数控制全屏脉冲。
// 2026-12-03 用户反馈：220ms 延迟导致点击后半天才出现；后退时连续请求之间
// 计数短暂归零又会闪一次。改为「立即显示 + 300ms 延迟隐藏」。
// 文案保持中文原文，由 folio/i18n.js 在英文界面自动翻译
// （PHRASES 里登记「正在加载…」→「Loading…」）。
const STYLE_ID = 'joyplay-loading-style'
const HIDE_DELAY_MS = 300
const FADE_OUT_MS = 160

let active = 0
let hideTimer = null
let removeTimer = null
let overlay = null

function ensureStyle() {
  if (document.getElementById(STYLE_ID)) return
  const style = document.createElement('style')
  style.id = STYLE_ID
  style.textContent = `
.joyplay-loading{position:fixed;inset:0;z-index:4000;display:grid;place-items:center;background:rgba(255,255,255,.72);backdrop-filter:blur(2px);opacity:0;transition:opacity .16s ease;pointer-events:none}
.joyplay-loading.is-visible{opacity:1;pointer-events:auto}
.joyplay-loading__panel{display:grid;place-items:center;gap:10px;min-width:132px;padding:22px 28px;border-radius:16px;background:#fff;box-shadow:0 12px 40px rgba(17,24,39,.12);color:#6b7280;font-size:14px;line-height:1.4}
.joyplay-pulse{display:grid;grid-auto-flow:column;place-content:center;align-items:center;gap:5px;width:48px;height:48px;color:var(--accent,#c31324)}
.joyplay-pulse span{width:8px;height:8px;border-radius:50%;background:currentColor;animation:joyplay-pulse 1050ms ease-in-out infinite}
.joyplay-pulse span:nth-child(2){animation-delay:-875ms}
.joyplay-pulse span:nth-child(3){animation-delay:-700ms}
@keyframes joyplay-pulse{0%,100%{transform:scale(.75);opacity:.55}50%{transform:scale(1.15);opacity:1}}
@media (prefers-reduced-motion: reduce){.joyplay-pulse span{animation:none}}
`
  document.head.appendChild(style)
}

function mount() {
  if (typeof document === 'undefined') return
  // 正在淡出时又来了新请求：复用同一个节点，别重新创建造成闪断。
  if (overlay) {
    if (removeTimer) {
      clearTimeout(removeTimer)
      removeTimer = null
    }
    overlay.classList.add('is-visible')
    return
  }
  ensureStyle()
  overlay = document.createElement('div')
  overlay.className = 'joyplay-loading'
  overlay.setAttribute('role', 'status')
  overlay.setAttribute('aria-live', 'polite')
  overlay.setAttribute('aria-busy', 'true')
  overlay.innerHTML = `
    <div class="joyplay-loading__panel">
      <div class="joyplay-pulse" aria-hidden="true"><span></span><span></span><span></span></div>
      <span>正在加载…</span>
    </div>
  `
  document.body.appendChild(overlay)
  requestAnimationFrame(() => overlay && overlay.classList.add('is-visible'))
}

function unmount() {
  if (!overlay) return
  const node = overlay
  overlay = null
  node.classList.remove('is-visible')
  removeTimer = window.setTimeout(() => {
    removeTimer = null
    node.remove()
  }, FADE_OUT_MS)
}

export function beginLoading() {
  active += 1
  if (active !== 1) return
  if (hideTimer) {
    clearTimeout(hideTimer)
    hideTimer = null
  }
  mount()
}

export function endLoading() {
  active = Math.max(0, active - 1)
  if (active !== 0) return
  if (hideTimer) clearTimeout(hideTimer)
  // 计数归零后先挂 300ms：后退/连续请求的下一批往往紧接着开始。
  hideTimer = window.setTimeout(() => {
    hideTimer = null
    if (active === 0) unmount()
  }, HIDE_DELAY_MS)
}
