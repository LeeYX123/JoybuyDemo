// ---------------------------------------------------------------------------
// folio/joybuy-ui.js — 商家端统一交互组件（需求 05：S2-13 / S2-14 / S2-15 / X2-02 / X2-03）
//
// 设计稿（base-1..3）的 toast/modal 只按「一段文字 + 深色底」渲染，图片只能塞进
// 弹窗里看静态大图。本文件在引擎注入后、api.js 接线前追加三件套：
//   1. 统一消息弹窗：成功=绿色系 / 失败与警告=红色系 / 提示=中性；图标+底色+文案成套；
//   2. 全屏图片查看器：滚轮缩放 0.5x–5x、双击复位、放大后拖拽平移、Esc 关闭、
//      ←/→ 同消息多图切换、关闭后恢复原滚动位置（移动端双指缩放 + 下滑关闭）；
//   3. 统一空态块：图标 + 一句说明 +（可选）主操作按钮；「筛选无结果」用另一套文案。
//
// 只做 UI，不碰业务数据；所有函数挂到 window，供 base/api 的模板字符串调用。
// 全局依赖（base-1.js 的经典脚本定义，运行时挂在 window 上）：toast / modal /
// closeModal。本文件只通过 window.* 访问它们，不做裸标识符引用，避免模块作用域
// 下的 no-undef 隐患。
// ---------------------------------------------------------------------------
(() => {
  if (window.__JOYBUY_UI__) return
  window.__JOYBUY_UI__ = true

  const esc = (value) => String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')

  // -------------------------------------------------------------------------
  // 1) 消息弹窗统一（S2-14）
  // -------------------------------------------------------------------------
  const SUCCESS_RE = /成功|已完成|已保存|已更新|已发送|已提交|已复制|已上架|已切换|已设置|已记录|已标记|已刷新/
  const DANGER_RE = /失败|不能|不可|不足|错误|异常|无法|请先|请选择|请填写|请输入|请上传|超出|超过|已封店|不支持|未填写|无效/

  function toneOf(text, kind) {
    if (kind === 'success' || kind === 'danger' || kind === 'info') return kind
    const s = String(text || '')
    if (SUCCESS_RE.test(s)) return 'success'
    if (DANGER_RE.test(s)) return 'danger'
    return 'info'
  }

  const TONE_ICON = { success: '✓', danger: '!', info: 'i' }

  const ToastHost = {
    root: null,
    ensure() {
      if (this.root && document.body.contains(this.root)) return this.root
      this.root = document.createElement('div')
      this.root.className = 'jy-toast-host'
      document.body.appendChild(this.root)
      return this.root
    },
  }

  // 第三参 durationMs：默认 2800ms，个别提示（如「店铺 ID 已复制」）按需求 2s 消失。
  window.toast = function (text, kind, durationMs) {
    const message = String(text == null ? '' : text)
    const tone = toneOf(message, kind)
    const host = ToastHost.ensure()
    const node = document.createElement('div')
    node.className = `toast jy-toast jy-toast-${tone}`
    node.setAttribute('role', tone === 'danger' ? 'alert' : 'status')
    node.dataset.tone = tone
    node.innerHTML = `<span class="jy-toast-icon" aria-hidden="true">${TONE_ICON[tone]}</span><span class="jy-toast-text"></span>`
    node.querySelector('.jy-toast-text').textContent = message
    host.appendChild(node)
    // 同一时刻最多保留 3 条，超出从头移除（避免提示堆叠挡住操作区）。
    while (host.children.length > 3) host.removeChild(host.firstElementChild)
    setTimeout(() => {
      node.classList.add('is-leaving')
      setTimeout(() => node.remove(), 220)
    }, Number.isFinite(durationMs) && durationMs > 0 ? durationMs : 2800)
    return node
  }

  // modal 只加「成套」的色调标记：标题带失败语义 → 红色系；带成功语义 → 绿色系。
  const baseModal = typeof window.modal === 'function' ? window.modal : null
  if (baseModal) {
    // ---------------------------------------------------------------------
    // S-24 fix（2026-12-02 用户实测）：先写文字再上传图片，文字被清空。
    // 根因：上传成功后 `reopenReviewDialog` / `openPushedProductReview` 会整块重建弹窗
    // （modal() 直接重写 #overlay.innerHTML），新 textarea 自然是空的。
    // 这里在重建前按控件 id 记下草稿（值 / 光标 / 焦点），重建后同 id 且为空的控件回填，
    // 一处修复覆盖所有「弹窗内文本 + 图片上传」的发送区（好评回复、评价回复等）。
    // ---------------------------------------------------------------------
    const DRAFT_FIELDS = 'textarea, input:not([type="file"]):not([type="hidden"]):not([type="checkbox"]):not([type="radio"])'

    function captureOverlayDrafts(overlay) {
      const snap = new Map()
      if (!overlay) return snap
      overlay.querySelectorAll(DRAFT_FIELDS).forEach((field) => {
        const id = field.id
        if (!id) return
        const focused = document.activeElement === field
        if (!field.value && !focused) return
        let start = 0
        let end = 0
        try {
          start = field.selectionStart
          end = field.selectionEnd
        } catch {
          /* 部分 input 类型不支持选区 */
        }
        snap.set(id, { value: field.value, start, end, focused })
      })
      return snap
    }

    function restoreOverlayDrafts(snap) {
      if (!snap || !snap.size) return
      const overlay = document.getElementById('overlay')
      if (!overlay) return
      snap.forEach((saved, id) => {
        const field = document.getElementById(id)
        if (!field || !overlay.contains(field)) return
        if (!field.value && saved.value) {
          field.value = saved.value
          try {
            field.setSelectionRange(saved.start, saved.end)
          } catch {
            /* textarea 之外不支持选区，忽略 */
          }
        }
        if (saved.focused && document.activeElement !== field) {
          try {
            field.focus({ preventScroll: true })
          } catch {
            /* ignore */
          }
        }
      })
    }

    // ---------------------------------------------------------------------
    // batch4（2026-12-03 用户实测）：好评详情回复很多出现滚动条后，在底部上传图片，
    // 整块 modal() 重绘会把 .modal 的 scrollTop 归零（跳回顶部）。
    // 这里在重建前记住内部滚动容器（桌面 index.html 的 `.modal{max-height:91vh;
    // overflow:auto}`、手机壳的 `.modal{dvh}`）与页面滚动位置，重建后恢复：
    // 原来贴底就继续贴底（新图在底部可见），否则回到原位置。
    // ---------------------------------------------------------------------
    const SCROLL_SELECTORS = ['#overlay .modal', '#overlay .modalback']

    function captureOverlayScroll() {
      const list = []
      for (const selector of SCROLL_SELECTORS) {
        const el = document.querySelector(selector)
        if (!el || !el.scrollHeight || el.scrollHeight <= el.clientHeight) continue
        const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 8
        if (el.scrollTop > 0 || atBottom) list.push({ selector, top: el.scrollTop, atBottom })
      }
      const root = document.scrollingElement || document.documentElement
      if (root && root.scrollTop > 0) list.push({ selector: ':root', top: root.scrollTop, atBottom: false })
      return list
    }

    function restoreOverlayScroll(list) {
      for (const item of list) {
        const el = item.selector === ':root'
          ? (document.scrollingElement || document.documentElement)
          : document.querySelector(item.selector)
        if (!el) continue
        const apply = () => {
          el.scrollTop = item.atBottom ? Math.max(0, el.scrollHeight - el.clientHeight) : item.top
        }
        apply()
        // 弹窗内容是整块 innerHTML 重建：回复图片还没解码完，scrollHeight 偏小会把
        // scrollTop 夹到顶部附近（用户实测「上传后跳回顶部」）。这里在首帧、下一帧、
        // 图片加载完成后各补一次，等内容撑开再落回原位置 / 贴底。
        const again = () => { try { apply() } catch { /* ignore */ } }
        if (typeof requestAnimationFrame === 'function') requestAnimationFrame(again)
        window.setTimeout(again, 80)
        window.setTimeout(again, 300)
        el.querySelectorAll('img').forEach((img) => {
          if (!img.complete) img.addEventListener('load', again, { once: true })
        })
      }
    }

    window.modal = function (title, body, actions = '') {
      const drafts = captureOverlayDrafts(document.getElementById('overlay'))
      const scroll = captureOverlayScroll()
      baseModal(title, body, actions)
      const box = document.querySelector('#overlay .modal')
      if (!box) return
      restoreOverlayDrafts(drafts)
      restoreOverlayScroll(scroll)
      const tone = toneOf(String(title || ''), '')
      box.dataset.tone = tone
      box.classList.add('jy-modal', `jy-modal-${tone}`)
      const header = box.querySelector('h2')
      // 平台活动中心的弹窗标题左侧不要图标（S-28 用户实测）；其它弹窗保持成套色调图标。
      if (header && !header.querySelector('.jy-modal-icon') && !window.__JOYBUY_MODAL_NO_ICON__) {
        const icon = document.createElement('span')
        icon.className = `jy-modal-icon jy-tone-${tone}`
        icon.setAttribute('aria-hidden', 'true')
        icon.textContent = TONE_ICON[tone]
        header.insertBefore(icon, header.firstChild)
      }
    }
  }

  // -------------------------------------------------------------------------
  // 2) 统一空态（S2-15 / X2-03）
  //    kind: 'empty' 无数据 | 'filtered' 筛选后无结果 | 'error' 加载失败
  //    注意：加载中与加载失败由调用方各自渲染，绝不能落到本函数的空态上。
  // -------------------------------------------------------------------------
  window.JY_EMPTY_ICON = { empty: '▤', filtered: '⌕', error: '⚠' }

  window.emptyState = function (options = {}) {
    const kind = options.kind === 'filtered' || options.kind === 'error' ? options.kind : 'empty'
    const text = options.text || (kind === 'filtered' ? '没有符合条件的数据' : '暂无数据')
    const hint = options.hint ? `<p class="jy-empty-hint">${esc(options.hint)}</p>` : ''
    const actionHtml = options.action
      ? `<button type="button" class="primary jy-empty-action" onclick="${esc(options.action.onclick)}">${esc(options.action.label)}</button>`
      : ''
    return `<div class="jy-empty jy-empty-${kind}" data-kind="${kind}" role="status">`
      + `<span class="jy-empty-icon" aria-hidden="true">${JY_EMPTY_ICON[kind]}</span>`
      + `<p class="jy-empty-text">${esc(text)}</p>${hint}${actionHtml}</div>`
  }

  // -------------------------------------------------------------------------
  // 3) 全屏图片查看器（S2-13 / X2-02）
  // -------------------------------------------------------------------------
  const VIEW = {
    root: null,
    images: [],
    index: 0,
    scale: 1,
    x: 0,
    y: 0,
    dragging: false,
    startX: 0,
    startY: 0,
    startOffsetX: 0,
    startOffsetY: 0,
    scrollY: 0,
    pinchStart: 0,
    pinchScale: 1,
    touchStartY: 0,
  }
  const MIN_SCALE = 0.5
  const MAX_SCALE = 5

  function clampScale(value) {
    return Math.min(MAX_SCALE, Math.max(MIN_SCALE, value))
  }

  function applyTransform() {
    if (!VIEW.root) return
    const img = VIEW.root.querySelector('.jy-viewer-img')
    if (!img) return
    img.style.transform = `translate(${VIEW.x}px, ${VIEW.y}px) scale(${VIEW.scale})`
    const zoom = VIEW.root.querySelector('.jy-viewer-zoom')
    if (zoom) zoom.textContent = `${Math.round(VIEW.scale * 100)}%`
    VIEW.root.dataset.zoomed = VIEW.scale > 1.001 ? '1' : '0'
  }

  function resetTransform() {
    VIEW.scale = 1
    VIEW.x = 0
    VIEW.y = 0
    applyTransform()
  }

  function renderViewer() {
    if (!VIEW.root) return
    const total = VIEW.images.length
    const img = VIEW.root.querySelector('.jy-viewer-img')
    const counter = VIEW.root.querySelector('.jy-viewer-counter')
    const prev = VIEW.root.querySelector('[data-viewer="prev"]')
    const next = VIEW.root.querySelector('[data-viewer="next"]')
    if (img) {
      img.src = VIEW.images[VIEW.index] || ''
      img.alt = `图片 ${VIEW.index + 1} / ${total}`
    }
    if (counter) counter.textContent = total > 1 ? `${VIEW.index + 1} / ${total}` : ''
    if (prev) prev.disabled = total < 2
    if (next) next.disabled = total < 2
    resetTransform()
  }

  function step(delta) {
    if (VIEW.images.length < 2) return
    const total = VIEW.images.length
    VIEW.index = (VIEW.index + delta + total) % total
    renderViewer()
  }

  function onKey(event) {
    if (!VIEW.root) return
    if (event.key === 'Escape') { event.preventDefault(); closeImageViewer(); return }
    if (event.key === 'ArrowLeft') { event.preventDefault(); step(-1); return }
    if (event.key === 'ArrowRight') { event.preventDefault(); step(1) }
  }

  function onWheel(event) {
    if (!VIEW.root) return
    event.preventDefault()
    const factor = event.deltaY < 0 ? 1.12 : 1 / 1.12
    VIEW.scale = clampScale(VIEW.scale * factor)
    // 缩回 1x 以内时回到居中，避免残留偏移导致「看着像消失了」。
    if (VIEW.scale <= 1) { VIEW.x = 0; VIEW.y = 0 }
    applyTransform()
  }

  function onPointerDown(event) {
    if (!VIEW.root || VIEW.scale <= 1) return
    if (event.target.closest('.jy-viewer-bar')) return
    VIEW.dragging = true
    VIEW.startX = event.clientX
    VIEW.startY = event.clientY
    VIEW.startOffsetX = VIEW.x
    VIEW.startOffsetY = VIEW.y
    VIEW.root.classList.add('is-dragging')
  }

  function onPointerMove(event) {
    if (!VIEW.dragging) return
    VIEW.x = VIEW.startOffsetX + (event.clientX - VIEW.startX)
    VIEW.y = VIEW.startOffsetY + (event.clientY - VIEW.startY)
    applyTransform()
  }

  function onPointerUp() {
    VIEW.dragging = false
    if (VIEW.root) VIEW.root.classList.remove('is-dragging')
  }

  function touchDistance(touches) {
    const [a, b] = touches
    return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)
  }

  function onTouchStart(event) {
    if (event.touches.length === 2) {
      VIEW.pinchStart = touchDistance(event.touches)
      VIEW.pinchScale = VIEW.scale
    } else if (event.touches.length === 1) {
      VIEW.touchStartY = event.touches[0].clientY
    }
  }

  function onTouchMove(event) {
    if (event.touches.length === 2 && VIEW.pinchStart) {
      event.preventDefault()
      VIEW.scale = clampScale(VIEW.pinchScale * (touchDistance(event.touches) / VIEW.pinchStart))
      applyTransform()
      return
    }
    // 未放大时单指下滑 → 关闭（移动端习惯动作）。
    if (event.touches.length === 1 && VIEW.scale <= 1) {
      const dy = event.touches[0].clientY - VIEW.touchStartY
      if (dy > 0 && VIEW.root) {
        VIEW.root.style.transform = `translateY(${Math.min(dy, 220)}px)`
        VIEW.root.dataset.swipe = dy > 90 ? 'close' : 'drag'
      }
    }
  }

  function onTouchEnd() {
    if (!VIEW.root) return
    VIEW.root.style.transform = ''
    if (VIEW.root.dataset.swipe === 'close') {
      VIEW.root.dataset.swipe = ''
      closeImageViewer()
      return
    }
    VIEW.root.dataset.swipe = ''
    VIEW.pinchStart = 0
  }

  window.closeImageViewer = function () {
    if (!VIEW.root) return
    const root = VIEW.root
    VIEW.root = null
    root.remove()
    document.removeEventListener('keydown', onKey, true)
    document.removeEventListener('mousemove', onPointerMove)
    document.removeEventListener('mouseup', onPointerUp)
    document.documentElement.classList.remove('jy-viewer-open')
    // 关闭后回到打开前的滚动位置（S2-13：不跳页、不锁滚动）。
    window.scrollTo(0, VIEW.scrollY)
  }

  // openImageViewer(images[, index])：聊天图片、通知商品图、售后凭证共用。
  window.openImageViewer = function (images, index = 0) {
    const list = (Array.isArray(images) ? images : [images]).filter(Boolean)
    if (!list.length) return
    window.closeImageViewer()
    VIEW.images = list
    VIEW.index = Math.min(Math.max(0, Number(index) || 0), list.length - 1)
    VIEW.scrollY = window.scrollY || window.pageYOffset || 0
    document.documentElement.classList.add('jy-viewer-open')

    const root = document.createElement('div')
    root.className = 'jy-viewer'
    root.setAttribute('role', 'dialog')
    root.setAttribute('aria-modal', 'true')
    root.setAttribute('aria-label', '图片查看')
    root.innerHTML = `
      <div class="jy-viewer-stage">
        <img class="jy-viewer-img" src="" alt="">
      </div>
      <div class="jy-viewer-bar">
        <button type="button" data-viewer="prev" aria-label="上一张">‹</button>
        <span class="jy-viewer-counter"></span>
        <span class="jy-viewer-zoom">100%</span>
        <button type="button" data-viewer="reset" aria-label="复位">1:1</button>
        <button type="button" data-viewer="next" aria-label="下一张">›</button>
        <button type="button" data-viewer="close" aria-label="关闭">✕</button>
      </div>
      <p class="jy-viewer-tip">滚轮缩放 · 双击复位 · Esc 关闭</p>`
    document.body.appendChild(root)
    VIEW.root = root

    root.addEventListener('wheel', onWheel, { passive: false })
    root.addEventListener('mousedown', onPointerDown)
    root.addEventListener('dblclick', () => resetTransform())
    root.addEventListener('touchstart', onTouchStart, { passive: true })
    root.addEventListener('touchmove', onTouchMove, { passive: false })
    root.addEventListener('touchend', onTouchEnd)
    root.addEventListener('click', (event) => {
      const action = event.target.closest('[data-viewer]')
      if (action) {
        const kind = action.dataset.viewer
        if (kind === 'prev') step(-1)
        else if (kind === 'next') step(1)
        else if (kind === 'reset') resetTransform()
        else if (kind === 'close') closeImageViewer()
        return
      }
      // 点空白（非图片）关闭，但样式与聊天图片一致：/媒体图不吞点击。
      if (!event.target.closest('.jy-viewer-img')) closeImageViewer()
    })
    document.addEventListener('keydown', onKey, true)
    document.addEventListener('mousemove', onPointerMove)
    document.addEventListener('mouseup', onPointerUp)
    renderViewer()
  }

  // 聊天图片点击入口（base-3 的 chatImageView 会调用 modal；这里整体替换）。
  window.chatImageView = function (src) {
    if (!src) return
    window.openImageViewer([src], 0)
  }
})()
