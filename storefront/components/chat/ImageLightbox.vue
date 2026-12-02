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
// 2026-12-02 缺陷修复（与商家端消息中心查看器样式不一致 + 点空白关不掉）：
// 1) 关闭条件补齐——此前只有根节点 `.lightbox` 有 `@click.self`，但内部
//    `.lightbox__stage` 撑满全屏，点击「图片外的空白」target 是 stage，`self`
//    不成立，只能点右上角 ×；现在 stage 也加 `@click.self="close"`（点图片本身
//    不关）。
// 2) 视觉对齐商家端 merchant-web `openImageViewer` / `.jy-viewer*`：遮罩底色与
//    圆角、图片最大宽高、底部胶囊操作条（‹ 计数 缩放率 1:1 › ✕）、顶部提示文案。
//    缩放/拖拽/双击复位/ESC/滑动关闭等购物端既有行为一律保留。
// 3) 所有可见文字走 i18n（media.viewerLabel / viewerTip / viewerReset /
//    viewerClose / viewerPrev / viewerNext / imageLabel，7 个语种齐备）。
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
// 缩放率文案（100% / 250%）：纯数字+百分号，与商家端 .jy-viewer-zoom 一致，无需翻译。
const zoomLabel = computed(() => `${Math.round(scale.value * 100)}%`)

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
      :aria-label="t('media.viewerLabel')"
      data-testid="image-lightbox"
      @click.self="close"
      @wheel="onWheel"
    >
      <!-- 顶部操作提示：与商家端查看器同一句文案，全部走 i18n（7 语种）。 -->
      <p class="lightbox__tip">{{ t('media.viewerTip') }}</p>

      <div
        class="lightbox__stage"
        data-testid="image-lightbox-stage"
        @click.self="close"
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
          :alt="`${t('media.imageLabel')} ${currentIndex + 1} / ${urls.length}`"
          :style="{
            transform: `translate(${offsetX}px, ${offsetY}px) scale(${scale})`,
            cursor: scale > 1 ? (dragging ? 'grabbing' : 'grab') : 'zoom-in',
          }"
          draggable="false"
        />
      </div>

      <!-- 底部操作条：位置/尺寸/底色对齐商家端 .jy-viewer-bar（上一张·计数·缩放率·1:1·下一张·关闭）。 -->
      <div class="lightbox__bar">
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

        <p v-if="hasMultiple" class="lightbox__counter" data-testid="image-lightbox-counter">
          {{ currentIndex + 1 }} / {{ urls.length }}
        </p>

        <span class="lightbox__zoom" data-testid="image-lightbox-zoom">{{ zoomLabel }}</span>

        <button
          class="lightbox__reset"
          type="button"
          :aria-label="t('media.viewerReset')"
          data-testid="image-lightbox-reset"
          @click.stop="resetTransform"
        >
          1:1
        </button>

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

        <button
          class="lightbox__close"
          type="button"
          :aria-label="t('media.viewerClose')"
          data-testid="image-lightbox-close"
          @click="close"
        >
          ✕
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
/* 视觉对齐商家端 .jy-viewer（merchant-web/src/folio/joybuy-ui.css）：
   遮罩 rgba(12,16,22,.92)、图片 max 92vw/86vh + 4px 圆角、底部一条胶囊操作栏。 */
.lightbox {
  position: fixed;
  inset: 0;
  z-index: 1400;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgb(12 16 22 / 92%);
  color: #fff;
  user-select: none;
  touch-action: none;
  overflow: hidden;
}

/* 撑满全屏：点击图片以外的任何空白都落在 stage 上，@click.self 才能关闭。 */
.lightbox__stage {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
}

/* 等比缩放，限最大宽高（92vw / 86vh，与商家端一致），不拉伸、不留白底。 */
.lightbox__image {
  max-width: 92vw;
  max-height: 86vh;
  border-radius: 4px;
  object-fit: contain;
  user-select: none;
  transition: transform 60ms linear;
  transform-origin: center center;
  will-change: transform;
}

.lightbox__tip {
  position: absolute;
  top: 18px;
  left: 50%;
  margin: 0;
  transform: translateX(-50%);
  color: rgb(255 255 255 / 55%);
  font-size: 12px;
  white-space: nowrap;
}

.lightbox__bar {
  position: absolute;
  bottom: 22px;
  left: 50%;
  z-index: 2;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  transform: translateX(-50%);
  border-radius: 999px;
  background: rgb(255 255 255 / 10%);
  backdrop-filter: blur(6px);
}

.lightbox__bar button {
  min-width: 36px;
  height: 34px;
  padding: 0 10px;
  border: 1px solid rgb(255 255 255 / 18%);
  border-radius: 8px;
  background: rgb(255 255 255 / 8%);
  color: #fff;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

.lightbox__bar button:hover {
  border-color: rgb(255 255 255 / 40%);
  background: rgb(255 255 255 / 20%);
  color: #fff;
}

.lightbox__counter,
.lightbox__zoom {
  min-width: 44px;
  margin: 0;
  color: #e7ebf2;
  font-size: 12px;
  text-align: center;
}

@media (max-width: 760px) {
  .lightbox__image {
    max-width: 100vw;
    max-height: 80vh;
  }

  .lightbox__tip {
    display: none;
  }
}
</style>
