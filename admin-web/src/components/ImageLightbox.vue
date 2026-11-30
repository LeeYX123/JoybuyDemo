<script setup>
// 管理端统一图片查看器（需求文档05 X2-02 / A2-10）。
// 行为：点击放大、滚轮缩放 0.5x-5x、双击复位 1x、放大后拖拽平移、
// Esc 关闭、多图左右切换、关闭后恢复原滚动位置。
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

const current = ref(0)
const scale = ref(1)
const offset = ref({ x: 0, y: 0 })
const dragging = ref(false)
const failed = ref(false)

const list = computed(() => props.images.filter(Boolean))
const activeUrl = computed(() => list.value[current.value] || '')
const hasMany = computed(() => list.value.length > 1)

let dragOrigin = null
let scrollLockY = 0

function reset() {
  scale.value = 1
  offset.value = { x: 0, y: 0 }
  dragging.value = false
  failed.value = false
}

function zoomBy(delta, anchor) {
  const next = Math.min(MAX_SCALE, Math.max(MIN_SCALE, Number((scale.value + delta).toFixed(2))))
  if (next === scale.value) return
  // 以鼠标位置为锚点缩放，避免放大后图片飞出视野。
  if (anchor && next > 1) {
    const ratio = next / scale.value
    offset.value = {
      x: offset.value.x * ratio,
      y: offset.value.y * ratio,
    }
  }
  if (next <= 1) offset.value = { x: 0, y: 0 }
  scale.value = next
}

function onWheel(event) {
  event.preventDefault()
  zoomBy(event.deltaY < 0 ? 0.25 : -0.25, {
    x: event.clientX,
    y: event.clientY,
  })
}

function onPointerDown(event) {
  if (scale.value <= 1) return
  dragging.value = true
  dragOrigin = { x: event.clientX - offset.value.x, y: event.clientY - offset.value.y }
}

function onPointerMove(event) {
  if (!dragging.value || !dragOrigin) return
  offset.value = { x: event.clientX - dragOrigin.x, y: event.clientY - dragOrigin.y }
}

function onPointerUp() {
  dragging.value = false
  dragOrigin = null
}

function step(delta) {
  if (!hasMany.value) return
  current.value = (current.value + delta + list.value.length) % list.value.length
  reset()
}

function onKeydown(event) {
  if (event.key === 'Escape') {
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
  current.value = Math.min(Math.max(props.startIndex, 0), Math.max(list.value.length - 1, 0))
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
    current.value = Math.min(Math.max(value, 0), Math.max(list.value.length - 1, 0))
    reset()
  },
)

watch(activeUrl, () => {
  reset()
})
</script>

<template>
  <div class="lightbox" role="dialog" aria-modal="true" @click.self="emit('close')">
    <header class="lightbox__bar">
      <span class="lightbox__title">
        {{ title || (hasMany ? `${current + 1} / ${list.length}` : '图片预览') }}
      </span>
      <span class="lightbox__tools">
        <button type="button" class="lightbox__btn" @click="zoomBy(-0.25)">缩小</button>
        <span class="lightbox__scale">{{ Math.round(scale * 100) }}%</span>
        <button type="button" class="lightbox__btn" @click="zoomBy(0.25)">放大</button>
        <button type="button" class="lightbox__btn" @click="reset">复位</button>
        <a
          v-if="downloadable && activeUrl"
          class="lightbox__btn"
          :href="activeUrl"
          :download="`image-${current + 1}`"
          target="_blank"
          rel="noopener"
          >下载</a
        >
        <button type="button" class="lightbox__btn" @click="emit('close')">关闭</button>
      </span>
    </header>

    <div class="lightbox__stage" @wheel.prevent="onWheel">
      <button
        v-if="hasMany"
        type="button"
        class="lightbox__nav lightbox__nav--prev"
        aria-label="上一张"
        @click.stop="step(-1)"
      >
        ‹
      </button>
      <img
        v-if="activeUrl && !failed"
        class="lightbox__img"
        :src="activeUrl"
        :alt="title"
        :style="{
          transform: `translate(${offset.x}px, ${offset.y}px) scale(${scale})`,
          cursor: scale > 1 ? (dragging ? 'grabbing' : 'grab') : 'zoom-in',
        }"
        draggable="false"
        @dblclick="reset"
        @error="failed = true"
        @pointerdown.prevent="onPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointerleave="onPointerUp"
      />
      <div v-else class="lightbox__fail">
        <p>图片加载失败</p>
        <p class="lightbox__fail-url">{{ activeUrl }}</p>
      </div>
      <button
        v-if="hasMany"
        type="button"
        class="lightbox__nav lightbox__nav--next"
        aria-label="下一张"
        @click.stop="step(1)"
      >
        ›
      </button>
    </div>

    <ul v-if="hasMany" class="lightbox__thumbs">
      <li v-for="(url, index) in list" :key="url + index">
        <button
          type="button"
          class="lightbox__thumb"
          :class="{ 'is-active': index === current }"
          @click="
            current = index;
            reset()
          "
        >
          <img :src="url" alt="" />
        </button>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.lightbox {
  position: fixed;
  inset: 0;
  z-index: 2400;
  display: flex;
  flex-direction: column;
  background: #0b1220f2;
  color: #e8eef9;
}

.lightbox__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 10px 16px;
  font-size: 13px;
  border-bottom: 1px solid #ffffff1a;
}

.lightbox__title {
  font-weight: 600;
}

.lightbox__tools {
  display: flex;
  align-items: center;
  gap: 8px;
}

.lightbox__scale {
  min-width: 46px;
  text-align: center;
  color: #a9bcd8;
}

.lightbox__btn {
  padding: 4px 10px;
  border: 1px solid #ffffff2e;
  border-radius: 6px;
  background: #ffffff14;
  color: inherit;
  font-size: 12px;
  cursor: pointer;
}

.lightbox__btn:hover {
  background: #ffffff26;
}

.lightbox__stage {
  position: relative;
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  touch-action: none;
}

.lightbox__img {
  max-width: 92vw;
  max-height: 100%;
  user-select: none;
  transition: transform 0.04s linear;
}

.lightbox__fail {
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

.lightbox__nav {
  position: absolute;
  top: 50%;
  width: 44px;
  height: 44px;
  margin-top: -22px;
  border: none;
  border-radius: 50%;
  background: #ffffff1f;
  color: #fff;
  font-size: 26px;
  line-height: 1;
  cursor: pointer;
}

.lightbox__nav--prev {
  left: 16px;
}

.lightbox__nav--next {
  right: 16px;
}

.lightbox__thumbs {
  display: flex;
  gap: 8px;
  justify-content: center;
  padding: 10px 16px 14px;
  margin: 0;
  list-style: none;
  overflow-x: auto;
}

.lightbox__thumb {
  padding: 0;
  width: 54px;
  height: 54px;
  border: 2px solid transparent;
  border-radius: 6px;
  overflow: hidden;
  background: none;
  cursor: pointer;
}

.lightbox__thumb.is-active {
  border-color: var(--primary, #2563eb);
}

.lightbox__thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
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
