<script setup>
import { computed, ref, watch } from 'vue'

import { useBuyerAuth } from '../../composables/useBuyerAuth'
import { useLocale } from '../../composables/useLocale'

// 迭代文档04 C05：【编辑名称】弹框——桌面 /account 与手机版账号页共用。
// 只允许改展示名（display_name）：邮箱行是只读文案，弹框里也没有邮箱/密码
// 字段；后端 PATCH /api/v1/account/profile 同样拒绝 display_name 之外的键。
// 保存成功后刷新共享会话，顶部问候 / 账户页 / 评价署名（reviewer.display_name
// 实时关联）同步更新，不整页刷新。
const props = defineProps({
  open: { type: Boolean, default: false },
  initialName: { type: String, default: '' },
})
const emit = defineEmits(['close', 'saved'])

const MAX_LENGTH = 30
const { t } = useLocale()
const { refresh } = useBuyerAuth()

const name = ref('')
const error = ref('')
const submitting = ref(false)
const succeeded = ref(false)

watch(
  () => props.open,
  (value) => {
    if (!value) return
    name.value = props.initialName || ''
    error.value = ''
    submitting.value = false
    succeeded.value = false
  },
)

function close() {
  if (!submitting.value) emit('close')
}

const canSubmit = computed(() => Boolean(name.value.trim()) && !submitting.value)

async function submit() {
  error.value = ''
  const value = name.value.trim()
  if (!value) {
    error.value = t('account.editNameErrorEmpty')
    return
  }
  if (value.length > MAX_LENGTH) {
    error.value = t('account.editNameErrorTooLong')
    return
  }
  submitting.value = true
  try {
    const session = await $fetch('/api/v1/auth/buyer/session', { credentials: 'include' })
    const response = await $fetch('/api/v1/account/profile', {
      method: 'PATCH',
      body: { display_name: value },
      headers: { 'X-CSRFToken': session?.csrf_token || '' },
      credentials: 'include',
      ignoreResponseError: true,
    })
    if (response?.error) {
      const code = response.error?.code || ''
      if (code === 'DISPLAY_NAME_REQUIRED') {
        error.value = t('account.editNameErrorEmpty')
      } else if (code === 'DISPLAY_NAME_TOO_LONG') {
        error.value = t('account.editNameErrorTooLong')
      } else {
        error.value = response.error?.message || t('account.editNameErrorGeneric')
      }
      return
    }
    // 刷新共享会话 → 顶部问候与账户页昵称立即用新名称。
    await refresh()
    succeeded.value = true
    emit('saved', response?.account?.display_name || value)
    setTimeout(() => {
      emit('close')
    }, 1200)
  } catch {
    error.value = t('account.editNameErrorGeneric')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open"
      class="name-modal"
      role="dialog"
      aria-modal="true"
      aria-labelledby="name-modal-title"
      data-testid="edit-name-modal"
    >
      <div class="name-modal__backdrop" @click="close"></div>
      <div class="name-modal__card">
        <h2 id="name-modal-title" class="name-modal__title">
          {{ t('account.editNameTitle') }}
        </h2>

        <p v-if="succeeded" class="name-modal__success" role="status">
          {{ t('account.editNameSuccess') }}
        </p>

        <div v-else class="name-modal__form">
          <label class="name-modal__field">
            <span>{{ t('account.editNameLabel') }}</span>
            <input
              v-model="name"
              type="text"
              maxlength="30"
              :placeholder="t('account.editNamePlaceholder')"
              data-testid="edit-name-input"
              @keydown.enter.prevent="submit"
            />
          </label>

          <p v-if="error" class="name-modal__error" role="alert" data-testid="edit-name-error">
            {{ error }}
          </p>

          <div class="name-modal__actions">
            <button
              type="button"
              class="name-modal__cancel"
              data-testid="edit-name-cancel"
              @click="close"
            >
              {{ t('account.editNameCancel') }}
            </button>
            <button
              type="button"
              class="name-modal__save"
              :disabled="!canSubmit"
              data-testid="edit-name-save"
              @click="submit"
            >
              {{ submitting ? t('account.editNameSaving') : t('account.editNameSave') }}
            </button>
          </div>
        </div>

        <button
          class="name-modal__x"
          type="button"
          :aria-label="t('account.editNameCancel')"
          @click="close"
        >
          ×
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.name-modal {
  position: fixed;
  inset: 0;
  z-index: 130;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-4);
}

.name-modal__backdrop {
  position: absolute;
  inset: 0;
  background: rgb(0 0 0 / 45%);
}

.name-modal__card {
  position: relative;
  width: min(400px, 100%);
  padding: var(--space-5);
  border-radius: var(--radius-lg, 12px);
  background: var(--colour-surface, #fff);
  box-shadow: rgb(0 0 0 / 18%) 0 12px 40px 0;
}

.name-modal__title {
  margin: 0 0 var(--space-4);
  font-size: var(--font-size-lg, 20px);
  font-weight: var(--font-weight-bold);
}

.name-modal__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.name-modal__field {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  font-size: var(--font-size-sm, 14px);
  color: var(--colour-text-secondary, #505259);
}

.name-modal__field input {
  min-height: 44px;
  padding: 0 var(--space-3);
  border: 1px solid var(--colour-border, #d9dbe0);
  border-radius: 6px;
  font: inherit;
}

.name-modal__error {
  margin: 0;
  color: var(--colour-error, #c0392b);
  font-size: var(--font-size-sm, 14px);
}

.name-modal__success {
  margin: 0;
  color: var(--colour-success, #1d7d4f);
  font-size: var(--font-size-md, 15px);
}

.name-modal__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
  margin-top: var(--space-2);
}

.name-modal__cancel {
  min-height: 40px;
  padding: 0 var(--space-4);
  border: 1px solid var(--colour-border-strong, #9a9ca3);
  border-radius: 6px;
  background: var(--colour-surface, #fff);
  cursor: pointer;
  font: inherit;
}

.name-modal__save {
  min-height: 40px;
  min-width: 96px;
  padding: 0 var(--space-4);
  border: 0;
  border-radius: 6px;
  background: var(--colour-text, #1a1a1a);
  color: var(--colour-white, #fff);
  cursor: pointer;
  font: inherit;
  font-weight: var(--font-weight-semibold);
}

.name-modal__save:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.name-modal__x {
  position: absolute;
  top: 10px;
  right: 12px;
  width: 32px;
  height: 32px;
  border: 0;
  border-radius: 50%;
  background: transparent;
  color: var(--colour-text-secondary, #505259);
  font-size: 1.25rem;
  cursor: pointer;
}

.name-modal__x:hover {
  background: var(--colour-hover, #f0f1f2);
}
</style>
