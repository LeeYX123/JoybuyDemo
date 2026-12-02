<script setup>
import { computed, ref } from 'vue'

import { noAutofill } from '../../utils/noAutofill'
import { PASSWORD_MAX_LENGTH, PASSWORD_MIN_LENGTH } from '../../utils/password'

// 迭代文档07 C-08：购物端密码输入框（带"小眼睛"）。
//
// 「设置登录密码 / 修改密码 / 重置密码」三处共用，规则见 utils/password.js：
// 8–30 位、不限字符、空格提交前剔除。这里只负责**输入与明暗切换**：
//   * 默认密文（type="text" + `-webkit-text-security: disc`，见下）；
//   * 点小眼睛切明文/密文，切换只改遮罩类，**不动已输入内容**（也不重渲染值）；
//   * 长度提示由父级 error 传入，组件本身不做校验，避免两套口径。
const props = defineProps({
  modelValue: { type: String, default: '' },
  id: { type: String, required: true },
  label: { type: String, default: '' },
  placeholder: { type: String, default: '' },
  error: { type: String, default: '' },
  hint: { type: String, default: '' },
  disabled: { type: Boolean, default: false },
  required: { type: Boolean, default: true },
  showLabel: { type: String, default: 'Show password' },
  hideLabel: { type: String, default: 'Hide password' },
  testid: { type: String, default: '' },
})

const emit = defineEmits(['update:modelValue', 'enter'])

const revealed = ref(false)
// 2026-12-03（用户铁律：不要让浏览器缓存/记住密码）：**永不渲染 type="password"**，
// 也**不带任何凭证语义的 autocomplete 令牌**。
// Chrome/Edge 只在检测到 `input[type=password]` 时才把输入框当凭证处理——它会给密码框
// 自动回填、并在提交导航后弹「保存密码」。改成 type="text" + CSS
// `-webkit-text-security: disc`（视觉仍是圆点），浏览器侧就只是一段普通文本。
// autocomplete 用 `off`：`new-password` / `current-password` 都会把字段标成"密码上下文"
// （Chrome 的密码管理器据此配对表单并可能提示保存），与"不要记住"直接冲突。
// 明文/密文切换只切遮罩类，不动输入值。不支持 `-webkit-text-security` 的内核（Firefox）
// 由 plugins/no-autofill.client.js 按 data-role="password" 回退成 type="password"。
const eyeLabel = computed(() => (revealed.value ? props.hideLabel : props.showLabel))

function onInput(event) {
  emit('update:modelValue', event.target.value)
}

function toggle() {
  revealed.value = !revealed.value
}
</script>

<template>
  <label class="pwd-field">
    <span v-if="label" class="pwd-field__label">{{ label }}</span>
    <span class="pwd-field__box" :class="{ 'pwd-field__box--error': error }">
      <input
        :id="id"
        type="text"
        class="pwd-field__input"
        :class="{ 'pwd-field__input--masked': !revealed }"
        :value="modelValue"
        :placeholder="placeholder"
        :disabled="disabled"
        :required="required"
        :aria-required="required ? 'true' : 'false'"
        :aria-invalid="error ? 'true' : 'false'"
        :aria-label="label || undefined"
        :data-testid="testid || undefined"
        data-role="password"
        :data-masked="revealed ? 'false' : 'true'"
        :minlength="PASSWORD_MIN_LENGTH"
        :maxlength="PASSWORD_MAX_LENGTH + 10"
        v-bind="noAutofill"
        autocomplete="off"
        @input="onInput"
        @keydown.enter.prevent="emit('enter')"
      />
      <button
        class="pwd-field__eye"
        type="button"
        :aria-label="eyeLabel"
        :aria-pressed="revealed"
        :title="eyeLabel"
        data-testid="pwd-eye"
        tabindex="0"
        @click.prevent.stop="toggle"
      >
        <!-- 小眼睛：睁眼 = 当前密文（点击查看），带斜杠 = 当前明文（点击隐藏）。 -->
        <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" fill="none">
          <path
            d="M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6-10-6-10-6Z"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linejoin="round"
          />
          <circle cx="12" cy="12" r="2.6" stroke="currentColor" stroke-width="1.5" />
          <path
            v-if="revealed"
            d="M4 20 20 4"
            stroke="currentColor"
            stroke-width="1.5"
            stroke-linecap="round"
          />
        </svg>
      </button>
    </span>
    <span v-if="error" class="pwd-field__error" role="alert">{{ error }}</span>
    <span v-else-if="hint" class="pwd-field__hint">{{ hint }}</span>
  </label>
</template>

<style scoped>
.pwd-field {
  display: flex;
  flex-direction: column;
  gap: var(--space-1, 4px);
  color: var(--colour-text-secondary, #505259);
  font-size: var(--font-size-sm, 14px);
}

.pwd-field__label {
  line-height: 1.4;
}

.pwd-field__box {
  display: flex;
  align-items: center;
  border: 1px solid var(--colour-border, #d9dbe0);
  border-radius: 6px;
  background: var(--colour-surface, #fff);
}

.pwd-field__box:focus-within {
  border-color: var(--colour-text, #1a1a1a);
}

.pwd-field__box--error {
  border-color: var(--colour-error, #c0392b);
}

.pwd-field__box input {
  flex: 1;
  min-width: 0;
  min-height: 44px;
  padding: 0 var(--space-3, 12px);
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  outline: none;
}

/* 密文态：type="text" 仍按圆点显示（见脚本区说明），切换明文只去掉这个类。 */
.pwd-field__box input.pwd-field__input--masked {
  -webkit-text-security: disc;
  text-security: disc;
}

.pwd-field__eye {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  margin-right: 2px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--colour-text-secondary, #6e7078);
  cursor: pointer;
}

.pwd-field__eye:hover {
  color: var(--colour-text, #1a1a1a);
  background: var(--colour-hover, #f0f1f2);
}

.pwd-field__error {
  color: var(--colour-error, #c0392b);
  font-size: var(--font-size-sm, 14px);
  line-height: 1.4;
}

.pwd-field__hint {
  color: var(--colour-muted, #6e7078);
  font-size: 12px;
  line-height: 1.4;
}
</style>
