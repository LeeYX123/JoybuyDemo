// ---------------------------------------------------------------------------
// folio/chat-ws.js — 商家端消息中心实时通道（迭代 07 / S-09 前端部分）。
//
// 经典脚本（由 boot-desktop.js 在 bootEngine 之前以 <script> 注入），只负责
// **连接生命周期**：建连 / 心跳 / 退避重连 / 降级 / 关闭码语义。消息如何写进
// 静态稿全局状态、如何局部更新 DOM，全部交给 api.js 的
// `window.jyChatSocketBridge`（apply / refresh / status / notify / currentThread）。
//
// 后端契约（已上线，路径不可改）：
//   ws(s)://<location.host>/api/v1/ws/merchant/chat
//   · staff 会话 cookie 的 path 是 /api/v1/，所以必须挂在 /api/v1/ws/ 下；
//   · 同源握手，不传 token、不带 query 串。
//
// 状态枚举：
//   idle         未连接（未进入消息中心 / 主动 disconnect）
//   connecting   首次建连中
//   open         已连接（收到 hello 之前也算，收到后 bridge 会再收到一次 status）
//   reconnecting 意外断开后的退避等待/重连中
//   degraded     实时通道不可用，降级为 10s REST 轮询（4403 或连续失败 3 次）
//   auth-expired 4401：会话失效，永久停止重连（只 toast 一次）
//   disabled     window.JY_CHAT_WS === false（沿用原有 45s 轮询）
//
// 退避表：1s → 2s → 4s → 8s → 16s → 30s（封顶），每次 ±20% 抖动。
// 降级条件：① close code 4403（服务端未启用 WS，静默）；② 连续 3 次重连尝试失败
// （toast「实时连接不可用，已切换为定时刷新」）。
// ---------------------------------------------------------------------------
(function () {
  'use strict'
  if (window.jyChatSocket) return

  const WS_PATH = '/api/v1/ws/merchant/chat'
  const BACKOFF_MS = [1000, 2000, 4000, 8000, 16000, 30000]
  const MAX_RECONNECT_ATTEMPTS = 3
  const PING_MS = 25000
  const PING_HIDDEN_MS = 60000
  const CLOSE_AUTH_REQUIRED = 4401
  const CLOSE_WS_DISABLED = 4403
  const MAX_QUEUE = 200
  // 握手超时：网关把 Upgrade 当普通 HTTP 处理（Nginx 400/502、Vite dev proxy 无 ws:true）
  // 时浏览器既拿不到 101 也拿不到 close，readyState 永远停在 0 —— 既没实时推送也不会
  // 触发降级，用户只能手动刷新（S-09 实测根因）。超时按「一次失败」处理，走退避/降级。
  const CONNECT_TIMEOUT_MS = 6000

  const machine = {
    // idle | connecting | open | reconnecting | degraded | auth-expired | disabled
    status: 'idle',
    socket: null,
    attempt: 0, // 连续失败的重连次数
    reconnectTimer: null,
    pingTimer: null,
    connectTimer: null,
    pingMs: PING_MS,
    manualClose: false,
    authFailed: false,
    hadConnection: false,
    degradedOnce: false,
    degradedNotified: false,
    catchUpPending: false,
    queue: [],
    thread: 'support',
    subscribed: '',
    hello: null,
    attemptsOpened: 0, // new WebSocket() 次数（诊断/测试用）
  }

  function bridge() {
    return window.jyChatSocketBridge || null
  }

  function isEnabled() {
    return window.JY_CHAT_WS !== false
  }

  function currentThread() {
    const b = bridge()
    if (b && typeof b.currentThread === 'function') {
      try {
        const t = b.currentThread()
        return t === 'merchant' ? 'merchant' : 'support'
      } catch {
        /* ignore */
      }
    }
    return machine.thread || 'support'
  }

  function report(extra) {
    const b = bridge()
    if (b && typeof b.status === 'function') {
      try {
        b.status(Object.assign({
          status: machine.status,
          attempt: machine.attempt,
          thread: machine.thread,
        }, extra || {}))
      } catch {
        /* ignore */
      }
    }
  }

  function notify(kind) {
    const b = bridge()
    if (b && typeof b.notify === 'function') {
      try {
        b.notify(kind)
      } catch {
        /* ignore */
      }
    }
  }

  function endpoint() {
    const scheme = window.location.protocol === 'https:' ? 'wss://' : 'ws://'
    return scheme + window.location.host + WS_PATH
  }

  function send(payload) {
    const socket = machine.socket
    if (!socket || socket.readyState !== 1) return false
    try {
      socket.send(JSON.stringify(payload))
      return true
    } catch {
      return false
    }
  }

  function subscribe(thread) {
    const next = thread === 'merchant' ? 'merchant' : 'support'
    machine.thread = next
    // 未连接时只记住目标 tab，连接建立后 onOpen 会自动补一次 subscribe。
    if (machine.status !== 'open') return
    if (machine.subscribed === next) return
    if (send({ type: 'subscribe', thread: next })) machine.subscribed = next
  }

  function clearReconnectTimer() {
    if (machine.reconnectTimer) {
      window.clearTimeout(machine.reconnectTimer)
      machine.reconnectTimer = null
    }
  }

  function stopPing() {
    if (machine.pingTimer) {
      window.clearInterval(machine.pingTimer)
      machine.pingTimer = null
    }
  }

  function stopConnectTimer() {
    if (machine.connectTimer) {
      window.clearTimeout(machine.connectTimer)
      machine.connectTimer = null
    }
  }

  // 握手超时兜底：readyState 还停在 0（CONNECTING）就当作一次连接失败。
  function startConnectTimer(socket) {
    stopConnectTimer()
    machine.connectTimer = window.setTimeout(function () {
      machine.connectTimer = null
      if (socket !== machine.socket) return
      if (socket.readyState !== 0) return
      // 先摘掉引用再 close，onClose 会因为 socket !== machine.socket 直接返回，
      // 失败计数与退避由这里显式处理。
      machine.socket = null
      machine.subscribed = ''
      try {
        socket.close(1000, 'connect-timeout')
      } catch {
        /* ignore */
      }
      scheduleReconnect()
    }, CONNECT_TIMEOUT_MS)
  }

  function startPing(ms) {
    stopPing()
    machine.pingMs = ms === PING_HIDDEN_MS ? PING_HIDDEN_MS : PING_MS
    machine.pingTimer = window.setInterval(() => {
      send({ type: 'ping' })
    }, machine.pingMs)
  }

  function closeSocketQuietly() {
    stopConnectTimer()
    const socket = machine.socket
    machine.socket = null
    if (!socket) return
    try {
      if (socket.readyState === 0 || socket.readyState === 1) socket.close(1000, 'client-close')
    } catch {
      /* ignore */
    }
  }

  function flushQueue() {
    const queued = machine.queue
    machine.queue = []
    const b = bridge()
    if (!b || typeof b.apply !== 'function') return
    for (const payload of queued) {
      try {
        b.apply(payload)
      } catch {
        /* ignore */
      }
    }
  }

  function finishCatchUp(reconnected) {
    machine.catchUpPending = false
    flushQueue()
    if (reconnected) notify('reconnected')
    report()
  }

  function runCatchUp(reconnected) {
    const b = bridge()
    if (!reconnected || !b || typeof b.refresh !== 'function') {
      finishCatchUp(reconnected)
      return
    }
    // 重连成功后先 REST 全量补拉（按 id 去重，由 api.js 负责），补拉期间到达的
    // 推送先入队，补拉完成后按序回放，保证「先补拉、再恢复推送」。
    let settled = false
    const done = () => {
      if (settled) return
      settled = true
      finishCatchUp(reconnected)
    }
    try {
      Promise.resolve(b.refresh()).then(done, done)
    } catch {
      done()
    }
  }

  function onOpen(socket) {
    if (socket !== machine.socket) return
    stopConnectTimer()
    machine.status = 'open'
    machine.attempt = 0
    const reconnected = machine.hadConnection === true
    machine.hadConnection = true
    machine.catchUpPending = true
    machine.queue = []
    machine.subscribed = ''
    startPing(PING_MS)
    subscribe(currentThread())
    report({ reconnected })
    runCatchUp(reconnected)
  }

  function onPayload(raw) {
    let payload
    try {
      payload = JSON.parse(String(raw))
    } catch {
      return
    }
    if (!payload || typeof payload !== 'object') return
    if (payload.type === 'pong') return
    if (payload.type === 'hello') {
      machine.hello = payload
      report({ hello: true, shop_id: payload.shop_id, last_seq: payload.last_seq })
      return
    }
    if (payload.type === 'error') {
      if (payload.code === 'AUTH_REQUIRED') {
        hardStop('auth-expired')
        return
      }
      console.warn('[chat-ws] 服务端错误:', payload.code, payload.message)
      return
    }
    if (payload.type !== 'message') return
    const b = bridge()
    if (!b || typeof b.apply !== 'function') return
    if (machine.catchUpPending) {
      machine.queue.push(payload)
      if (machine.queue.length > MAX_QUEUE) machine.queue.shift()
      return
    }
    try {
      b.apply(payload)
    } catch (error) {
      console.warn('[chat-ws] 消息应用失败（忽略）:', error && error.message)
    }
  }

  function onMessage(socket, event) {
    if (socket !== machine.socket) return
    onPayload(event && event.data)
  }

  function hardStop(status) {
    machine.authFailed = status === 'auth-expired'
    machine.status = status
    clearReconnectTimer()
    stopPing()
    machine.manualClose = true
    closeSocketQuietly()
    if (status === 'auth-expired') notify('auth-expired')
    report()
  }

  function degrade(silent) {
    if (machine.status === 'degraded') return
    machine.status = 'degraded'
    machine.degradedOnce = true
    clearReconnectTimer()
    stopPing()
    machine.manualClose = true
    closeSocketQuietly()
    // 同一次页面会话只提示一次：离开消息中心再回来不会重复弹 toast。
    if (!silent && !machine.degradedNotified) {
      machine.degradedNotified = true
      notify('degraded')
    }
    report({ degraded: true })
  }

  function jitter(ms) {
    const delta = ms * 0.2
    return Math.round(ms - delta + Math.random() * delta * 2)
  }

  function scheduleReconnect() {
    // 本函数只由「一次真实的连接尝试失败」调用（close 事件且从未 open）。
    // attempt = 连续失败次数；已失败 3 次 → 降级（不再第 4 次尝试）。
    if (machine.attempt >= MAX_RECONNECT_ATTEMPTS) {
      degrade(false)
      return
    }
    machine.attempt += 1
    const index = Math.min(machine.attempt - 1, BACKOFF_MS.length - 1)
    const delay = jitter(BACKOFF_MS[index])
    machine.status = 'reconnecting'
    report()
    clearReconnectTimer()
    machine.reconnectTimer = window.setTimeout(() => {
      machine.reconnectTimer = null
      openSocket()
    }, delay)
  }

  function onClose(socket, event) {
    if (socket !== machine.socket) return
    stopConnectTimer()
    machine.socket = null
    machine.subscribed = ''
    stopPing()
    if (machine.manualClose) {
      machine.manualClose = false
      if (machine.status !== 'degraded' && machine.status !== 'auth-expired') {
        machine.status = 'idle'
      }
      report()
      return
    }
    const code = event && Number(event.code)
    if (code === CLOSE_AUTH_REQUIRED) {
      hardStop('auth-expired')
      return
    }
    if (code === CLOSE_WS_DISABLED) {
      // 服务端未启用 WS：静默降级为 10s REST 轮询，不打扰用户。
      degrade(true)
      return
    }
    scheduleReconnect()
  }

  function openSocket() {
    if (!isEnabled() || machine.authFailed) return
    if (machine.status === 'degraded') return
    const existing = machine.socket
    if (existing && (existing.readyState === 0 || existing.readyState === 1)) return
    machine.manualClose = false
    let socket
    try {
      machine.attemptsOpened += 1
      socket = new WebSocket(endpoint())
    } catch {
      // 构造失败（例如禁用了 WebSocket）：按一次失败处理，走退避/降级。
      machine.socket = null
      scheduleReconnect()
      return
    }
    machine.socket = socket
    if (machine.status !== 'reconnecting') machine.status = 'connecting'
    socket.onopen = function () { onOpen(socket) }
    socket.onmessage = function (event) { onMessage(socket, event) }
    socket.onclose = function (event) { onClose(socket, event) }
    socket.onerror = function () { /* onclose 一定会跟随，统一在那里处理 */ }
    startConnectTimer(socket)
    report()
  }

  function connect() {
    if (!isEnabled()) {
      if (machine.status !== 'disabled') {
        machine.status = 'disabled'
        report()
      }
      return
    }
    if (machine.authFailed) return
    if (machine.status === 'open' || machine.status === 'connecting' || machine.status === 'reconnecting') return
    if (machine.status === 'degraded') return
    // 本次页面已确认不可用：离开消息中心再回来直接回到降级态（不重复握手 + toast），
    // 轮询由 api.js 的 fallback 定时器保证，刷新页面才重新尝试。
    if (machine.degradedOnce) {
      machine.status = 'degraded'
      report({ degraded: true })
      return
    }
    machine.attempt = 0
    machine.hadConnection = false
    machine.thread = currentThread()
    openSocket()
  }

  function disconnect() {
    clearReconnectTimer()
    stopPing()
    machine.queue = []
    machine.catchUpPending = false
    if (machine.status === 'auth-expired') {
      // 会话已失效：离开页面不再尝试，等整页重新登录。
      report()
      return
    }
    machine.manualClose = true
    const hadSocket = Boolean(machine.socket)
    closeSocketQuietly()
    machine.attempt = 0
    machine.hadConnection = false
    if (machine.status !== 'disabled') machine.status = 'idle'
    report()
    if (!hadSocket) machine.manualClose = false
  }

  function isOpen() {
    return Boolean(machine.socket && machine.socket.readyState === 1)
  }

  function getState() {
    return {
      status: machine.status,
      attempt: machine.attempt,
      open: isOpen(),
      thread: machine.thread,
      attemptsOpened: machine.attemptsOpened,
      hello: machine.hello,
      queued: machine.queue.length,
    }
  }

  // 页面隐藏期间心跳放宽到 60s（不断开）；回到前台立即 ping 并 REST 补拉一次。
  window.addEventListener('visibilitychange', function () {
    if (!isOpen()) return
    if (document.hidden) {
      startPing(PING_HIDDEN_MS)
      return
    }
    send({ type: 'ping' })
    startPing(PING_MS)
    const b = bridge()
    if (b && typeof b.refresh === 'function') {
      try {
        Promise.resolve(b.refresh()).catch(function () { /* ignore */ })
      } catch {
        /* ignore */
      }
    }
  })

  window.jyChatSocket = {
    connect: connect,
    disconnect: disconnect,
    isOpen: isOpen,
    subscribe: subscribe,
    getState: getState,
  }
})()
