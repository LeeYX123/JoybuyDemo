<script setup>
import { computed, onBeforeUnmount, ref, watch } from 'vue'

import { useLocale } from '../../composables/useLocale'

// 迭代文档05 X2-02：购物端图片查看器（三端同款行为）。
//
// 规则：点击放大居中、深色遮罩、不跳页；滚轮缩放 0.5x–5x、双击复位 1x、
// 放大后拖拽平移、Esc 关闭、←/→ 同消息多图切换、关闭后回到原滚动位置。
// 移动端支持双指缩放与下滑关闭；缩到最小不消失、最大不无限放大；
// 关闭后不残留遮罩、不锁滚动。
//
// 组件只负责「看」，不发起任何请求；接入方传入 URL 列表与起始下标。
const props = defineProps({
  open: { type: Boolean, default: false },
  // 兼容纯字符串数组与 { url, alt } 对象数组。
  images: { type: Array, default: () => [] },
  index: { type: Number, default: 0 },
})

const emit = defineEmits(['close', 'update:index'])

const { t } = useLocale()

const MIN_SCALE = 0.5
const MAX_SCALE = 5
const SWIPE_CLOSE_PX = 90

const scale = ref(1)
const offsetX = ref(0)
const offsetY = ref(0)
const dragging = ref(false)

const urls = computed(() =>
  (props.images || [])
    .map((item) => (typeof item === 'string' ? item : item?.url))
    .filter(Boolean),
)
const currentIndex = computed(() => {
  const total = urls.value.length
  if (!total) return 0
  return Math.min(Math.max(props.index, 0), total - 1)
})
const currentUrl = computed(() => urls.value[currentIndex.value] || '')
const hasMultiple = computed(() => urls.value.length > 1)

let previousBodyOverflow = ''
let previousScrollY = 0
let restoreScroll = false
let pointerStart = null
let touchStart = null
let pinchStart = null

function clampScale(value) {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, value))
}

function resetTransform() {
  scale.value = 1
  offsetX.value = 0
  offsetY.value = 0
  dragging.value = false
}

function close() {
  emit('close')
}

function go(step) {
  if (!hasMultiple.value) return
  const total = urls.value.length
  const next = (currentIndex.value + step + total) % total
  resetTransform()
  emit('update:index', next)
}

// 滚轮缩放 0.5x–5x（阻止页面跟着滚，但只在查看器打开时生效）。
function onWheel(event) {
  event.preventDefault()
  const delta = event.deltaY > 0 ? -0.12 : 0.12
  scale.value = clampScale(scale.value + delta)
  if (scale.value <= 1) {
    offsetX.value = 0
    offsetY.value = 0
  }
}

function onPointerDown(event) {
  if (scale.value <= 1) return
  dragging.value = true
  pointerStart = {
    x: event.clientX,
    y: event.clientY,
    offsetX: offsetX.value,
    offsetY: offsetY.value,
  }
  event.currentTarget?.setPointerCapture?.(event.pointerId)
}

function onPointerMove(event) {
  if (!dragging.value || !pointerStart) return
  offsetX.value = pointerStart.offsetX + (event.clientX - pointerStart.x)
  offsetY.value = pointerStart.offsetY + (event.clientY - pointerStart.y)
}

function onPointerUp() {
  dragging.value = false
  pointerStart = null
}

function touchDistance(touches) {
  const [a, b] = touches
  return Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)
}

function onTouchStart(event) {
  if (event.touches.length === 2) {
    pinchStart = { distance: touchDistance(event.touches), scale: scale.value }
    touchStart = null
    return
  }
  if (event.touches.length === 1) {
    touchStart = { x: event.touches[0].clientX, y: event.touches[0].clientY }
  }
}

function onTouchMove(event) {
  if (pinchStart && event.touches.length === 2) {
    event.preventDefault()
    const ratio = touchDistance(event.touches) / (pinchStart.distance || 1)
    scale.value = clampScale(pinchStart.scale * ratio)
    if (scale.value <= 1) {
      offsetX.value = 0
      offsetY.value = 0
    }
    return
  }
  if (scale.value > 1 && event.touches.length === 1 && touchStart) {
    event.preventDefault()
    offsetY.value += event.touches[0].clientY - touchStart.y
    offsetX.value += event.touches[0].clientX - touchStart.x
    touchStart = { x: event.touches[0].clientX, y: event.touches[0].clientY }
  }
}

function onTouchEnd(event) {
  pinchStart = null
  if (touchStart && scale.value <= 1 && event.changedTouches?.length === 1) {
    const dy = event.changedTouches[0].clientY - touchStart.y
    const dx = Math.abs(event.changedTouches[0].clientX - touchStart.x)
    // 下滑关闭：竖向为主、横向位移小才算（避免与左右切换手势打架）。
    if (dy > SWIPE_CLOSE_PX && dx < dy / 2) {
      close()
    }
  }
  touchStart = null
}

function onKeydown(event) {
  if (!props.open) return
  if (event.key === 'Escape') {
    event.preventDefault()
    close()
  } else if (event.key === 'ArrowLeft') {
    event.preventDefault()
    go(-1)
  } else if (event.key === 'ArrowRight') {
    event.preventDefault()
    go(1)
  }
}

function lockScroll() {
  if (typeof document === 'undefined') return
  previousBodyOverflow = document.body.style.overflow
  previousScrollY = window.scrollY || 0
  document.body.style.overflow = 'hidden'
  restoreScroll = true
}

function unlockScroll() {
  if (typeof document === 'undefined' || !restoreScroll) return
  document.body.style.overflow = previousBodyOverflow
  restoreScroll = false
  // 关闭后回到打开前的滚动位置（body overflow 恢复后立即校正）。
  window.scrollTo({ top: previousScrollY, left: 0, behavior: 'auto' })
}

watch(
  () => props.open,
  (value) => {
    if (typeof window === 'undefined') return
    if (value) {
      resetTransform()
      lockScroll()
      window.addEventListener('keydown', onKeydown)
    } else {
      window.removeEventListener('keydown', onKeydown)
      unlockScroll()
      resetTransform()
    }
  },
  // immediate：挂载时「已经是打开状态」（如从已有截图回填）也要锁滚动 + 装键盘监听。
  { immediate: true },
)

watch(
  () => props.index,
  () => {
    resetTransform()
  },
)

onBeforeUnmount(() => {
  if (typeof window !== 'undefined') window.removeEventListener('keydown', onKeydown)
  unlockScroll()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && currentUrl"
      class="lightbox"
      role="dialog"
      aria-modal="true"
      :aria-label="t('media.imageLabel')"
      data-testid="image-lightbox"
      @click.self="close"
      @wheel="onWheel"
    >
      <button
        class="lightbox__close"
        type="button"
        :aria-label="t('media.viewerClose')"
        data-testid="image-lightbox-close"
        @click="close"
      >
        ×
      </button>

      <button
        v-if="hasMultiple"
        class="lightbox__nav lightbox__nav--prev"
        type="button"
        :aria-label="t('media.viewerPrev')"
        data-testid="image-lightbox-prev"
        @click.stop="go(-1)"
      >
        ‹
      </button>

      <div
        class="lightbox__stage"
        data-testid="image-lightbox-stage"
        @dblclick="resetTransform"
        @pointerdown="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerUp"
        @touchstart="onTouchStart"
        @touchmove="onTouchMove"
        @touchend="onTouchEnd"
      >
        <img
          class="lightbox__image"
          :src="currentUrl"
          :alt="t('media.imageLabel')"
          :style="{
            transform: `translate(${offsetX}px, ${offsetY}px) scale(${scale})`,
            cursor: scale > 1 ? (dragging ? 'grabbing' : 'grab') : 'zoom-out',
          }"
          draggable="false"
        />
      </div>

      <button
        v-if="hasMultiple"
        class="lightbox__nav lightbox__nav--next"
        type="button"
        :aria-label="t('media.viewerNext')"
        data-testid="image-lightbox-next"
        @click.stop="go(1)"
      >
        ›
      </button>

      <p v-if="hasMultiple" class="lightbox__counter" data-testid="image-lightbox-counter">
        {{ currentIndex + 1 }} / {{ urls.length }}
      </p>
    </div>
  </Teleport>
</template>

<style scoped>
.lightbox {
  position: fixed;
  inset: 0;
  z-index: 1400;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgb(0 0 0 / 78%);
  touch-action: none;
  overflow: hidden;
}

.lightbox__stage {
  display: flex;
  width: 100%;
  height: 100%;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}

/* 等比缩放，限最大宽高（窗口内 92%/88%），不拉伸、不留白底。 */
.lightbox__image {
  max-width: 92vw;
  max-height: 88vh;
  object-fit: contain;
  user-select: none;
  transition: transform 60ms linear;
  will-change: transform;
}

.lightbox__close {
  position: absolute;
  top: 16px;
  right: 20px;
  z-index: 2;
  width: 40px;
  height: 40px;
  border: 0;
  border-radius: 50%;
  background: rgb(255 255 255 / 12%);
  color: #fff;
  font-size: 1.6rem;
  line-height: 1;
  cursor: pointer;
}

.lightbox__close:hover {
  background: rgb(255 255 255 / 24%);
}

.lightbox__nav {
  position: absolute;
  top: 50%;
  z-index: 2;
  width: 44px;
  height: 44px;
  transform: translateY(-50%);
  border: 0;
  border-radius: 50%;
  background: rgb(255 255 255 / 12%);
  color: #fff;
  font-size: 1.8rem;
  line-height: 1;
  cursor: pointer;
}

.lightbox__nav:hover {
  background: rgb(255 255 255 / 24%);
}

.lightbox__nav--prev {
  left: 16px;
}

.lightbox__nav--next {
  right: 16px;
}

.lightbox__counter {
  position: absolute;
  bottom: 20px;
  left: 50%;
  margin: 0;
  transform: translateX(-50%);
  color: #fff;
  font-size: 14px;
  letter-spacing: 0.04em;
}
</style>
