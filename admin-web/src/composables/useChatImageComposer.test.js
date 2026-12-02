import { nextTick, watch } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { CHAT_IMAGE_MAX_MB, chatImageRejectReason, useChatImageComposer } from './useChatImageComposer'

// #4（2026-12-02）：上传进度必须按条更新，且第一张上传完成就立刻结束「0%」遮罩，
// 不能等第二张 push 触发数组变更才刷新。这里用假 XHR 把两件事都断言出来：
//   1) 单张上传期间 watch(items[0].progress) 能收到变化（raw 对象直改则收不到）；
//   2) 第一张完成后 items[0].status === 'done'、progress === 100；
//   3) 再加第二张时，第一张仍保持 done/100，不会被重置成 0%。
class FakeXHR {
  static instances = []

  constructor() {
    this.upload = {}
    this.status = 0
    this.responseText = ''
    this.headers = {}
    FakeXHR.instances.push(this)
  }

  open() {}

  setRequestHeader(key, value) {
    this.headers[key] = value
  }

  send() {}

  emitProgress(loaded, total) {
    this.upload.onprogress?.({ lengthComputable: true, loaded, total })
  }

  respond(status, payload) {
    this.status = status
    this.responseText = JSON.stringify(payload)
    this.onload?.()
  }
}

// XHR 回调 → Promise 链 → 状态赋值，跨多个微任务；用宏任务把它们排空。
async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0))
  await nextTick()
}

function makeFile(name, size = 1024) {
  return new File([new Uint8Array(size)], name, { type: 'image/png' })
}

beforeEach(() => {
  FakeXHR.instances = []
  globalThis.XMLHttpRequest = FakeXHR
  globalThis.URL.createObjectURL = vi.fn(() => 'blob:preview')
  globalThis.URL.revokeObjectURL = vi.fn()
})

afterEach(() => {
  vi.restoreAllMocks()
})

describe('useChatImageComposer 上传进度', () => {
  it('单张上传的进度可被监听，完成后立刻 done/100', async () => {
    const composer = useChatImageComposer()
    const seen = []
    watch(
      () => composer.items[0]?.progress,
      (value) => seen.push(value),
    )

    composer.addFiles([makeFile('a.png')])
    await nextTick()
    expect(composer.items).toHaveLength(1)
    expect(composer.items[0].status).toBe('uploading')

    FakeXHR.instances[0].emitProgress(512, 1024)
    await nextTick()
    expect(composer.items[0].progress).toBe(50)
    // 关键断言：progress 变化必须能触发依赖收集（旧实现改 raw 对象，seen 里不会有 50）。
    expect(seen).toContain(50)

    FakeXHR.instances[0].respond(200, { media: { url: '/media/a.png' } })
    await flush()
    expect(composer.items[0].status).toBe('done')
    expect(composer.items[0].progress).toBe(100)
    expect(composer.items[0].url).toBe('/media/a.png')
  })

  it('连续上传 3 张：每张完成即 done，不依赖下一张触发刷新', async () => {
    const composer = useChatImageComposer()
    composer.addFiles([makeFile('1.png')])
    await nextTick()
    FakeXHR.instances[0].respond(200, { media: { url: '/media/1.png' } })
    await flush()
    expect(composer.items.map((item) => item.status)).toEqual(['done'])
    expect(composer.items[0].progress).toBe(100)

    composer.addFiles([makeFile('2.png')])
    await nextTick()
    // 第一张仍是已完成状态（旧实现这里会显示 0% 或未完成）。
    expect(composer.items[0].status).toBe('done')
    expect(composer.items[0].progress).toBe(100)
    expect(composer.items[1].status).toBe('uploading')
    expect(composer.items[1].progress).toBe(0)

    FakeXHR.instances[1].respond(200, { media: { url: '/media/2.png' } })
    await flush()

    composer.addFiles([makeFile('3.png')])
    await nextTick()
    FakeXHR.instances[2].respond(200, { media: { url: '/media/3.png' } })
    await flush()

    expect(composer.items.map((item) => item.status)).toEqual(['done', 'done', 'done'])
    expect(composer.prepare()).toEqual({
      urls: ['/media/1.png', '/media/2.png', '/media/3.png'],
      uploading: false,
    })
  })

  it('单张 10MB 上限：超过才拒绝（评论图片与回复同一口径）', () => {
    expect(CHAT_IMAGE_MAX_MB).toBe(10)
    const okFile = makeFile('ok.png', 10 * 1024 * 1024)
    const bigFile = makeFile('big.png', 10 * 1024 * 1024 + 1)
    expect(chatImageRejectReason(okFile, 0)).toBe('')
    expect(chatImageRejectReason(bigFile, 0)).toContain('10MB')
  })
})
