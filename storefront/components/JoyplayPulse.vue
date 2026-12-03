<script setup>
// 数据加载指示器（2026-12-03 用户指定样式）：三点脉冲 + 当前语言文案。
defineProps({
  text: { type: String, default: '' },
})
</script>

<template>
  <div class="joyplay-pulse-wrap" role="status" aria-live="polite">
    <div class="joyplay-pulse" aria-hidden="true">
      <span></span>
      <span></span>
      <span></span>
    </div>
    <span v-if="text" class="joyplay-pulse__text">{{ text }}</span>
  </div>
</template>

<style scoped>
.joyplay-pulse-wrap {
  display: inline-flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  color: var(--colour-text-muted, #6b7280);
  font-size: 14px;
  line-height: 1.4;
}

.joyplay-pulse {
  display: grid;
  grid-auto-flow: column;
  place-content: center;
  align-items: center;
  gap: 5px;
  width: 48px;
  height: 48px;
  color: var(--accent, #c31324);
}

.joyplay-pulse span {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: currentColor;
  animation: joyplay-pulse 1050ms ease-in-out infinite;
}

.joyplay-pulse span:nth-child(2) {
  animation-delay: -875ms;
}

.joyplay-pulse span:nth-child(3) {
  animation-delay: -700ms;
}

@keyframes joyplay-pulse {
  0%,
  100% {
    transform: scale(0.75);
    opacity: 0.55;
  }
  50% {
    transform: scale(1.15);
    opacity: 1;
  }
}

@media (prefers-reduced-motion: reduce) {
  .joyplay-pulse span {
    animation: none;
  }
}
</style>
