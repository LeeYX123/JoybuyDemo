import { describe, expect, it } from 'vitest'

import {
  CHAT_IMAGE_MAX_BYTES,
  CHAT_IMAGE_MAX_COUNT,
  chatMessagePreview,
  isChatImageType,
  messageImageUrls,
  validateChatImageFiles,
} from '../utils/chatMedia'

const MB = 1024 * 1024

function file(name, type, size) {
  return { name, type, size }
}

describe('chat image validation (X2-04 / C2-06)', () => {
  it('accepts jpg / png / webp and rejects other formats', () => {
    expect(isChatImageType(file('a.jpg', 'image/jpeg', 1))).toBe(true)
    expect(isChatImageType(file('b.png', 'image/png', 1))).toBe(true)
    expect(isChatImageType(file('c.webp', 'image/webp', 1))).toBe(true)
    expect(isChatImageType(file('d.gif', 'image/gif', 1))).toBe(false)
    // 没有 MIME 时按扩展名兜底（拖拽/粘贴场景）。
    expect(isChatImageType({ name: 'e.WEBP', type: '' })).toBe(true)
    expect(isChatImageType({ name: 'f.bmp', type: '' })).toBe(false)
  })

  it('rejects images larger than 10MB', () => {
    const { accepted, errors } = validateChatImageFiles([
      file('big.jpg', 'image/jpeg', CHAT_IMAGE_MAX_BYTES + 1),
      file('ok.jpg', 'image/jpeg', CHAT_IMAGE_MAX_BYTES),
    ])
    expect(accepted.map((item) => item.name)).toEqual(['ok.jpg'])
    expect(errors).toEqual([{ code: 'tooLarge', name: 'big.jpg' }])
  })

  it('caps a single message at 9 images (including already attached)', () => {
    const files = Array.from({ length: 12 }, (_, index) => file(`i${index}.png`, 'image/png', MB))
    const { accepted, errors } = validateChatImageFiles(files, { existingCount: 2 })
    expect(accepted).toHaveLength(CHAT_IMAGE_MAX_COUNT - 2)
    expect(errors).toHaveLength(12 - (CHAT_IMAGE_MAX_COUNT - 2))
    expect(errors.every((item) => item.code === 'tooMany')).toBe(true)
  })

  it('collects type and size errors instead of failing silently', () => {
    const { accepted, errors } = validateChatImageFiles([
      file('a.gif', 'image/gif', MB),
      file('b.jpg', 'image/jpeg', 11 * MB),
    ])
    expect(accepted).toHaveLength(0)
    expect(errors.map((item) => item.code)).toEqual(['type', 'tooLarge'])
  })
})

describe('chat message preview copy (X2-06 6.4-2)', () => {
  const t = (key, params) => {
    if (key === 'media.previewOne') return '[Image]'
    if (key === 'media.previewMany') return `[Image ×${params.count}]`
    return key
  }

  it('never shows raw URLs and counts multiple images', () => {
    expect(chatMessagePreview('', ['/media/chats/a.png'], t)).toBe('[Image]')
    expect(chatMessagePreview('', ['/media/chats/a.png', '/media/chats/b.png', '/x.png'], t)).toBe(
      '[Image ×3]',
    )
    expect(chatMessagePreview('See photo', ['/media/chats/a.png'], t)).toBe('[Image] See photo')
    expect(chatMessagePreview('Just text', [], t)).toBe('Just text')
  })
})

describe('message image urls', () => {
  it('merges multi-image and legacy single-image fields without duplicates', () => {
    expect(messageImageUrls({ image_urls: ['/a.png', '/b.png'], image_url: '/a.png' })).toEqual([
      '/a.png',
      '/b.png',
    ])
    expect(messageImageUrls({ image_url: '/only.png' })).toEqual(['/only.png'])
    expect(messageImageUrls({})).toEqual([])
  })
})
