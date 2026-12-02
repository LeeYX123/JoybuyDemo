<script setup>
// 管理端统一图片查看器（需求文档05 X2-02 / A2-10）。
// 2026-12-02 #3：行为与视觉对齐商家端 merchant-web/src/folio/joybuy-ui.js
// ``openImageViewer`` + ``.jy-viewer*`` 样式：
//   - 点遮罩 / 图片外空白关闭，点图片本身不关闭（此前只能点右上角【关闭】）；
//   - Esc 关闭、← → 左右切换、底部胶囊操作条含计数 + 关闭 ✕；
//   - 遮罩 rgb(12 16 22 / 92%)、图片 92vw / 86vh + 4px 圆角；
//   - 保留管理端原有能力：滚轮缩放 0.5x-5x、双击复位、放大后拖拽平移、下载。
// 用法：<ImageLightbox v-if="box.open" :images="urls" :start-index="i" @close="box.open=false" />
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

const props = defineProps({
  images: { type: Array, default: () => [] },
  startIndex: { type: Number, default: 0 },
  title: { type: String, default: '' },
  downloadable: { type: Boolean, default: false },
})
const emit = defineEmits(['close'])

const MIN_SCALE = 0.5
const MAX_SCALE = 5
// 拖动超过这个像素数就不再把手势当成「点击空白关闭」，避免拖图时误关。
const CLICK_SLOP = 4

const current = ref(0)
const scale = ref(1)
const offset = ref({ x: 0, y: 0 })
const dragging = ref(false)
const failed = ref(false)

const list = computed(() => props.images.filter(Boolean))
const activeUrl = computed(() => list.value[current.value] || '')
const total = computed(() => list.value.length)
const hasMany = computed(() => total.value > 1)
const zoomPercent = computed(() => `${Math.round(scale.value * 100)}%`)
// 多图时计数优先（商家端口径）；单图时退回调用方给的标题。
const counterText = computed(() =>
  hasMany.value ? `${current.value + 1} / ${total.value}` : props.title,
)

let dragOrigin = null
let dragMoved = 0
let scrollLockY = 0

function reset() {
  scale.value = 1
  offset.value = { x: 0, y: 0 }
  dragging.value = false
  dragOrigin = null
  dragMoved = 0
  failed.value = false
}

function applyScale(next) {
  const value = Math.min(MAX_SCALE, Math.max(MIN_SCALE, Number(next.toFixed(3))))
  // 缩回 1x 以内时回到居中，避免残留偏移导致「看着像消失了」。
  if (value <= 1) offset.value = { x: 0, y: 0 }
  scale.value = value
}

function onWheel(event) {
  event.preventDefault()
  // 与商家端一致按比例缩放，滚一格约 ±12%。
  applyScale(event.deltaY < 0 ? scale.value * 1.12 : scale.value / 1.12)
}

function step(delta) {
  if (!hasMany.value) return
  current.value = (current.value + delta + total.value) % total.value
  reset()
}

// 只在放大后允许拖拽；点在操作条上的按下不进入拖拽。
function onPointerDown(event) {
  dragMoved = 0
  if (scale.value <= 1) return
  if (
    typeof event.target?.closest === 'function' &&
    event.target.closest('.lightbox__bar')
  ) {
    return
  }
  dragging.value = true
  dragOrigin = { x: event.clientX - offset.value.x, y: event.clientY - offset.value.y }
}

function onPointerMove(event) {
  if (!dragging.value || !dragOrigin) return
  dragMoved = Math.max(dragMoved, Math.abs(event.movementX || 0) + Math.abs(event.movementY || 0))
  offset.value = { x: event.clientX - dragOrigin.x, y: event.clientY - dragOrigin.y }
}

function onPointerUp() {
  dragging.value = false
  dragOrigin = null
}

// 点遮罩 / 空白关闭；点图片本身、点操作条都不关闭。
function onRootClick(event) {
  const target = event?.target
  const closest = (selector) =>
    typeof target?.closest === 'function' ? target.closest(selector) : null
  if (closest('.lightbox__bar')) return
  if (dragMoved > CLICK_SLOP) {
    dragMoved = 0
    return
  }
  if (closest('.lightbox__img')) return
  emit('close')
}

function onKeydown(event) {
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    emit('close')
    return
  }
  if (event.key === 'ArrowLeft') {
    event.preventDefault()
    step(-1)
  }
  if (event.key === 'ArrowRight') {
    event.preventDefault()
    step(1)
  }
  if (event.key === '0') reset()
}

onMounted(() => {
  // 记录并通过 position:fixed 锁住 body，关闭时原样恢复，避免"关闭后页面跳回顶部"。
  scrollLockY = window.scrollY
  document.body.style.top = `-${scrollLockY}px`
  document.body.classList.add('lightbox-locked')
  document.addEventListener('keydown', onKeydown, true)
  current.value = Math.min(Math.max(props.startIndex, 0), Math.max(total.value - 1, 0))
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeydown, true)
  document.body.classList.remove('lightbox-locked')
  document.body.style.top = ''
  window.scrollTo(0, scrollLockY)
})

watch(
  () => props.startIndex,
  (value) => {
    current.value = Math.min(Math.max(value, 0), Math.max(total.value - 1, 0))
    reset()
  },
)

watch(activeUrl, () => {
  reset()
})
</script>

<template>
  <div
    class="lightbox"
    :class="{ 'is-dragging': dragging }"
    role="dialog"
    aria-modal="true"
    aria-label="图片查看"
    @wheel.prevent="onWheel"
    @click="onRootClick"
    @dblclick="reset"
    @pointerdown="onPointerDown"
    @pointermove="onPointerMove"
    @pointerup="onPointerUp"
    @pointerleave="onPointerUp"
  >
    <!-- 遮罩/空白层：点它 = 关闭；图片在它之上，点图片不冒泡到关闭逻辑。 -->
    <div class="lightbox__stage" aria-hidden="true" />

    <img
      v-if="activeUrl && !failed"
      class="lightbox__img"
      :src="activeUrl"
      :alt="title || '图片预览'"
      :style="{
        transform: `translate(${offset.x}px, ${offset.y}px) scale(${scale})`,
        cursor: scale > 1 ? (dragging ? 'grabbing' : 'grab') : 'zoom-in',
      }"
      draggable="false"
      @error="failed = true"
    />
    <div v-else class="lightbox__fail">
      <p>图片加载失败</p>
      <p class="lightbox__fail-url">{{ activeUrl }}</p>
    </div>

    <div class="lightbox__bar">
      <button
        type="button"
        class="lightbox__btn"
        aria-label="上一张"
        :disabled="!hasMany"
        @click.stop="step(-1)"
      >
        ‹
      </button>
      <span class="lightbox__counter">{{ counterText }}</span>
      <span class="lightbox__zoom">{{ zoomPercent }}</span>
      <button type="button" class="lightbox__btn" aria-label="复位" @click.stop="reset">1:1</button>
      <button
        type="button"
        class="lightbox__btn"
        aria-label="下一张"
        :disabled="!hasMany"
        @click.stop="step(1)"
      >
        ›
      </button>
      <a
        v-if="downloadable && activeUrl"
        class="lightbox__btn"
        :href="activeUrl"
        :download="`image-${current + 1}`"
        target="_blank"
        rel="noopener"
        @click.stop
        >下载</a
      >
      <button
        type="button"
        class="lightbox__btn lightbox__btn--close"
        aria-label="关闭"
        @click.stop="emit('close')"
      >
        ✕
      </button>
    </div>

    <p class="lightbox__tip">滚轮缩放 · 双击复位 · Esc 关闭</p>
  </div>
</template>

<style scoped>
.lightbox {
  position: fixed;
  inset: 0;
  z-index: 2400;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgb(12 16 22 / 92%);
  color: #fff;
  user-select: none;
  touch-action: none;
}

/* 遮罩层铺满：点空白即关闭（图片与操作条在其之上）。 */
.lightbox__stage {
  position: absolute;
  inset: 0;
}

.lightbox__img {
  position: relative;
  max-width: 92vw;
  max-height: 86vh;
  object-fit: contain;
  border-radius: 4px;
  transform-origin: center center;
  transition: transform 0.06s linear;
  -webkit-user-drag: none;
}

.lightbox.is-dragging .lightbox__img {
  transition: none;
}

.lightbox__fail {
  position: relative;
  color: #a9bcd8;
  text-align: center;
  font-size: 13px;
}

.lightbox__fail-url {
  max-width: 70vw;
  margin-top: 6px;
  word-break: break-all;
  color: #6c82a4;
}

/* 底部胶囊操作条（商家端同款：半透明圆角条 + 关闭 ✕ 在条内）。 */
.lightbox__bar {
  position: absolute;
  bottom: 22px;
  left: 50%;
  transform: translateX(-50%);
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-radius: 999px;
  background: rgb(255 255 255 / 10%);
  backdrop-filter: blur(6px);
}

.lightbox__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 36px;
  height: 34px;
  padding: 0 10px;
  border: 1px solid rgb(255 255 255 / 18%);
  border-radius: 8px;
  background: rgb(255 255 255 / 8%);
  color: #fff;
  font-size: 14px;
  text-decoration: none;
  cursor: pointer;
}

.lightbox__btn:hover:not(:disabled) {
  border-color: rgb(255 255 255 / 40%);
  background: rgb(255 255 255 / 20%);
}

.lightbox__btn:disabled {
  opacity: 0.35;
  cursor: default;
}

.lightbox__counter,
.lightbox__zoom {
  min-width: 44px;
  text-align: center;
  color: #e7ebf2;
  font-size: 12px;
}

.lightbox__tip {
  position: absolute;
  top: 18px;
  left: 50%;
  transform: translateX(-50%);
  margin: 0;
  color: rgb(255 255 255 / 55%);
  font-size: 12px;
}

@media (max-width: 760px) {
  .lightbox__img {
    max-width: 100vw;
    max-height: 80vh;
  }

  .lightbox__tip {
    display: none;
  }
}
</style>

<style>
/* body 锁定滚动放在全局作用域：组件内 scoped 选择器加不到 body 上。 */
body.lightbox-locked {
  position: fixed;
  width: 100%;
  overflow: hidden;
}
</style>
