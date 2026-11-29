<script setup>
import { useToast } from '@/composables/useToast'

// 轻提示容器：固定右下角，自动消失，点击可提前关闭。
// 文案整段换行展示（全站禁止文字截断），因此不设省略号。
const { toasts, dismiss } = useToast()
</script>

<template>
  <div class="toast-stack" aria-live="polite" aria-atomic="false">
    <button
      v-for="item in toasts"
      :key="item.id"
      type="button"
      class="toast"
      :class="`toast--${item.tone}`"
      @click="dismiss(item.id)"
    >
      {{ item.message }}
    </button>
  </div>
</template>

<style scoped>
.toast-stack {
  position: fixed;
  right: 24px;
  bottom: 24px;
  z-index: 90;
  display: flex;
  flex-direction: column;
  gap: 8px;
  width: min(420px, calc(100vw - 48px));
  pointer-events: none;
}

.toast {
  pointer-events: auto;
  display: block;
  width: 100%;
  padding: 10px 14px;
  border: 1px solid #d3ebdf;
  border-radius: 3px;
  background: #eaf7f1;
  box-shadow: 0 6px 20px #18263b1f;
  font-size: 12px;
  line-height: 1.6;
  color: #168066;
  text-align: left;
  white-space: normal;
  word-break: break-word;
  cursor: pointer;
}

.toast--warn {
  border-color: #f3e2c4;
  background: #fdf6e7;
  color: #8a6417;
}

.toast--error {
  border-color: #f2d2d8;
  background: #fff0f1;
  color: #c63f51;
}
</style>
