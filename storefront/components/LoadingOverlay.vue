<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'

import { useLocale } from '../composables/useLocale'
import { useGlobalLoadingCount } from '../composables/useGlobalLoading'

// 数据加载态：plugins/loading.client.js 统计所有 /api/ 请求。
// 2026-12-03 用户反馈：之前 220ms 延迟导致「点了半天才出现」，浏览器后退时
// 连续请求之间计数短暂归零又会闪一次。现在改为「立即显示 + 300ms 延迟隐藏」：
// 请求一来就出现，连续请求之间的空档不会让遮罩闪断。
const { t } = useLocale()
const count = useGlobalLoadingCount()

const visible = ref(false)
let hideTimer = null

watch(
  count,
  (value) => {
    if (value > 0) {
      if (hideTimer) {
        clearTimeout(hideTimer)
        hideTimer = null
      }
      visible.value = true
      return
    }
    if (!visible.value || hideTimer) return
    // 计数归零后先挂 300ms：后退/连续筛选取数时，下一批请求往往紧接着开始。
    hideTimer = setTimeout(() => {
      hideTimer = null
      if (count.value === 0) visible.value = false
    }, 300)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (hideTimer) clearTimeout(hideTimer)
})
</script>

<template>
  <Transition name="joyplay-loading-fade">
    <div v-if="visible" class="joyplay-loading" aria-busy="true">
      <div class="joyplay-loading__panel">
        <JoyplayPulse :text="t('common.loadingData')" />
      </div>
    </div>
  </Transition>
</template>

<style scoped>
.joyplay-loading {
  position: fixed;
  inset: 0;
  z-index: 3000;
  display: grid;
  place-items: center;
  background: rgba(255, 255, 255, 0.72);
  backdrop-filter: blur(2px);
}

.joyplay-loading__panel {
  display: grid;
  place-items: center;
  min-width: 132px;
  padding: 22px 28px;
  border-radius: 16px;
  background: #ffffff;
  box-shadow: 0 12px 40px rgba(17, 24, 39, 0.12);
}

.joyplay-loading-fade-enter-active,
.joyplay-loading-fade-leave-active {
  transition: opacity 160ms ease;
}

.joyplay-loading-fade-enter-from,
.joyplay-loading-fade-leave-to {
  opacity: 0;
}
</style>
