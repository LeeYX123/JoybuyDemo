<script setup>
import { computed, ref, watch } from 'vue'
import { navigateTo } from '#imports'

import { useBuyerAuth } from '../../composables/useBuyerAuth'
import { useLocale } from '../../composables/useLocale'
import { useUiToast } from '../../composables/useUiToast'
import { formCopy } from '../../utils/formCopy'
import {
  PASSWORD_ERROR,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  checkPassword,
  normalizePassword,
} from '../../utils/password'
import PasswordField from '../ui/PasswordField.vue'

// 需求 C（2026-11-28）：【修改密码】弹窗——桌面 AppHeader 头像下拉与手机
// 账号页共用。校验：新密码 ≥8 位且与确认一致；旧密码错误走后端
// INVALID_CREDENTIALS 映射本地化文案。后端改密成功会撤销该账号全部会话并
// 在同一响应里重签当前会话（写回 cookie），因此用户保持登录不被踢出；
// 成功后刷新共享会话状态。
//
// 迭代文档05 C2-01（推翻 04 C03）：同一弹窗兼任【设置登录密码】——
// `mode="set"` 时不需要旧密码（第三方账号首次设密），强度规则与错误提示与
//「修改密码」完全一致，成功后 toast「登录密码已设置」并立即把入口文案翻成
//【修改密码】（useBuyerAuth.markPasswordSet，无需重新登录）。
// 拍板 10：不要求邮箱验证。
const props = defineProps({
  open: { type: Boolean, default: false },
  // 'change' = 旧+新+确认；'set' = 新+确认（无旧密码字段）。
  mode: { type: String, default: 'change' },
})
const emit = defineEmits(['close', 'success'])

const { t, locale } = useLocale()
const { refresh, account, markPasswordSet, logout } = useBuyerAuth()
const { show: showToast } = useUiToast()
const copy = computed(() => formCopy(locale.value, { min: PASSWORD_MIN_LENGTH, max: PASSWORD_MAX_LENGTH }))

const isSetMode = computed(() => props.mode === 'set')
const oldPassword = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const error = ref('')
const submitting = ref(false)
const succeeded = ref(false)

watch(
  () => props.open,
  (value) => {
    if (value) {
      oldPassword.value = ''
      newPassword.value = ''
      confirmPassword.value = ''
      error.value = ''
      submitting.value = false
      succeeded.value = false
    }
  },
)

function close() {
  if (!submitting.value) emit('close')
}

const canSubmit = computed(
  () =>
    (isSetMode.value || oldPassword.value) &&
    newPassword.value &&
    confirmPassword.value &&
    !submitting.value,
)

// 迭代文档07 C-08（覆盖文档05 C2-01 的「与现有强度一致」口径）：8–30 位、
// 不限字符、空格提交前剔除。规则与文案来自 utils/password.js + utils/formCopy.js，
// 设置/修改/重置三处共用，不在组件里各写一份。
function validate() {
  const check = checkPassword(newPassword.value)
  if (!check.ok) {
    if (check.code === PASSWORD_ERROR.EMPTY) return copy.value.passwordRequired
    if (check.code === PASSWORD_ERROR.TOO_SHORT) return t('account.changePassword.errorTooShort')
    return copy.value.passwordTooLong
  }
  if (check.password !== normalizePassword(confirmPassword.value)) {
    return t('account.changePassword.errorMismatch')
  }
  const identity = String(account.value?.email || account.value?.display_name || '')
    .trim()
    .toLowerCase()
  if (identity && check.password.toLowerCase() === identity) {
    return t('account.changePassword.errorSameAsAccount')
  }
  return ''
}

async function postPassword(path, body) {
  const session = await $fetch('/api/v1/auth/buyer/session', { credentials: 'include' })
  return $fetch(path, {
    method: 'POST',
    body,
    headers: { 'X-CSRFToken': session?.csrf_token || '' },
    credentials: 'include',
    ignoreResponseError: true,
  })
}

// 首次设置密码的双路径兼容：后端最终可能落在 auth/buyer 前缀下，也可能落在
// account 前缀下。先试第一路径，只有「路由不存在（404/405）」才回落第二路径；
// 业务错误（如 PASSWORD_SAME_AS_ACCOUNT / STRENGTH 类）立即返回给用户，不再试。
const SET_PASSWORD_PATHS = [
  '/api/v1/auth/buyer/set-password',
  '/api/v1/account/set-password',
]

function isMissingRoute(response) {
  const code = response?.error?.code || response?.code || ''
  if (code === 'NOT_FOUND' || code === 'METHOD_NOT_ALLOWED' || code === 'ROUTE_NOT_FOUND') {
    return true
  }
  // 未接入 DRF 错误包装时，404/405 通常回 `{ detail: ... }`。
  return Boolean(response?.detail) && !response?.error
}

async function submitSetPassword() {
  const password = normalizePassword(newPassword.value)
  const confirm = normalizePassword(confirmPassword.value)
  let response = null
  for (const path of SET_PASSWORD_PATHS) {
    response = await postPassword(path, {
      new_password: password,
      confirm_password: confirm,
    })
    if (!isMissingRoute(response)) return response
  }
  return response
}

/** C-10：吊销会话（服务端 + cookie）后跳登录页，用新密码重新登录。 */
async function signOutAfterPasswordChange() {
  try {
    await logout()
  } catch {
    // 登出失败也要跳：后端已吊销旧会话，/auth/login 本身不受登录态保护。
  }
  try {
    await navigateTo('/auth/login')
  } catch {
    // 导航被中断（用户已离开页面）时忽略。
  }
}

async function submit() {
  // C-09：请求未结束前连点无效（按钮已 disabled，这里再兜一层）。
  if (submitting.value) return
  error.value = ''
  const invalid = validate()
  if (invalid) {
    error.value = invalid
    return
  }
  submitting.value = true
  try {
    let response
    if (isSetMode.value) {
      // 首次设置：双路径兼容（auth/buyer 优先，404/405 回落 account）。
      response = await submitSetPassword()
    } else {
      response = await postPassword('/api/v1/account/change-password', {
        old_password: oldPassword.value,
        new_password: normalizePassword(newPassword.value),
        confirm_password: normalizePassword(confirmPassword.value),
      })
    }
    if (response?.error) {
      const code = response.error?.code || ''
      if (code === 'INVALID_CREDENTIALS') {
        error.value = t('account.changePassword.errorOldWrong')
      } else if (code === 'PASSWORD_TOO_SHORT') {
        error.value = t('account.changePassword.errorTooShort')
      } else if (code === 'PASSWORD_TOO_LONG') {
        error.value = copy.value.passwordTooLong
      } else if (code === 'PASSWORD_MISMATCH') {
        error.value = t('account.changePassword.errorMismatch')
      } else if (code === 'PASSWORD_SAME_AS_ACCOUNT') {
        error.value = t('account.changePassword.errorSameAsAccount')
      } else {
        error.value = response.error?.message || t('account.changePassword.errorGeneric')
      }
      return
    }
    // 两条设置密码路径都不存在（后端未上线）时，DRF/网关回的是 `{ detail }`：
    // 明确报错，绝不把「路由不存在」当成设置成功。
    if (!response || isMissingRoute(response) || (!response?.account && response?.detail)) {
      error.value = t('account.changePassword.errorGeneric')
      return
    }
    // 成功：先刷新共享会话（后端已写回新会话 cookie），再翻转本地 has_password，
    // 保证入口文案立即变【修改密码】。
    await refresh()
    if (isSetMode.value) markPasswordSet()
    oldPassword.value = ''
    newPassword.value = ''
    confirmPassword.value = ''
    succeeded.value = true
    if (isSetMode.value) showToast(t('account.changePassword.setSuccess'))
    emit('success')
    // 迭代文档07 C-10：设置/修改密码成功后**清空登录态并跳登录页**。
    // 后端改密已吊销该账号全部会话（当前会话被重签），前端再主动调登出接口
    // 把这条新会话也吊销并清 cookie，保证旧 cookie 立即失效；随后去登录页用
    // 新密码登录。留 1.2s 让成功提示可见，再执行。
    setTimeout(() => {
      emit('close')
      void signOutAfterPasswordChange()
    }, 1200)
  } catch {
    error.value = t('account.changePassword.errorGeneric')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="pwd-modal" role="dialog" aria-modal="true" aria-labelledby="pwd-title">
      <div class="pwd-modal__backdrop" @click="close"></div>
      <div class="pwd-modal__card">
        <h2 id="pwd-title" class="pwd-modal__title">
          {{
            isSetMode
              ? t('account.changePassword.setTitle')
              : t('account.changePassword.title')
          }}
        </h2>

        <p v-if="succeeded" class="pwd-modal__success" role="status" data-testid="pwd-success">
          {{
            isSetMode
              ? t('account.changePassword.setSuccess')
              : t('account.changePassword.success')
          }}
        </p>

        <div v-else class="pwd-modal__form">
          <!-- 迭代05 C2-01：首次设置密码不需要旧密码字段（第三方账号无平台密码）。 -->
          <p v-if="isSetMode" class="pwd-modal__intro">
            {{ t('account.changePassword.setIntro') }}
          </p>
          <PasswordField
            v-if="!isSetMode"
            id="pwd-old"
            v-model="oldPassword"
            :label="t('account.changePassword.old')"
            :placeholder="t('account.changePassword.oldPlaceholder')"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            testid="pwd-old"
            @enter="submit"
          />
          <PasswordField
            id="pwd-new"
            v-model="newPassword"
            :label="t('account.changePassword.new')"
            :placeholder="t('account.changePassword.newPlaceholder')"
            :hint="copy.passwordHint"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            testid="pwd-new"
            @enter="submit"
          />
          <PasswordField
            id="pwd-confirm"
            v-model="confirmPassword"
            :label="t('account.changePassword.confirm')"
            :placeholder="t('account.changePassword.confirmPlaceholder')"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            testid="pwd-confirm"
            @enter="submit"
          />

          <p v-if="error" class="pwd-modal__error" role="alert" data-testid="pwd-error">
            {{ error }}
          </p>

          <div class="pwd-modal__actions">
            <button
              type="button"
              class="pwd-modal__cancel"
              data-testid="pwd-cancel"
              @click="close"
            >
              {{ t('account.changePassword.cancel') }}
            </button>
            <button
              type="button"
              class="pwd-modal__save"
              :disabled="!canSubmit"
              :aria-busy="submitting ? 'true' : 'false'"
              data-testid="pwd-save"
              @click="submit"
            >
              <span v-if="submitting" class="pwd-modal__spinner" aria-hidden="true" />
              {{ submitting ? t('account.changePassword.saving') : t('account.changePassword.save') }}
            </button>
          </div>
        </div>

        <button
          class="pwd-modal__x"
          type="button"
          :aria-label="t('account.changePassword.cancel')"
          @click="close"
        >
          ×
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.pwd-modal {
  position: fixed;
  inset: 0;
  z-index: 120;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-4);
}

.pwd-modal__backdrop {
  position: absolute;
  inset: 0;
  background: rgb(0 0 0 / 45%);
}

.pwd-modal__card {
  position: relative;
  width: min(400px, 100%);
  padding: var(--space-5);
  border-radius: var(--radius-lg, 12px);
  background: var(--colour-surface, #fff);
  box-shadow: rgb(0 0 0 / 18%) 0 12px 40px 0;
}

.pwd-modal__title {
  margin: 0 0 var(--space-4);
  font-size: var(--font-size-lg, 20px);
  font-weight: var(--font-weight-bold);
}

.pwd-modal__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.pwd-modal__field {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  font-size: var(--font-size-sm, 14px);
  color: var(--colour-text-secondary, #505259);
}

/* 首次设置密码的说明（第三方账号 → 也可用邮箱+密码登录）。 */
.pwd-modal__intro {
  margin: 0 0 var(--space-1);
  color: var(--colour-text-secondary, #505259);
  font-size: var(--font-size-sm, 14px);
  line-height: 1.5;
}

.pwd-modal__field input {
  min-height: 44px;
  padding: 0 var(--space-3);
  border: 1px solid var(--colour-border, #d9dbe0);
  border-radius: 6px;
  font: inherit;
}

/* 改密密码框：type=text + text-security，避免 Chrome 保存密码气泡。 */
.pwd-modal__field input[data-role='password'] {
  -webkit-text-security: disc;
}

.pwd-modal__error {
  margin: 0;
  color: var(--colour-error, #c0392b);
  font-size: var(--font-size-sm, 14px);
}

.pwd-modal__success {
  margin: 0;
  color: var(--colour-success, #1d7d4f);
  font-size: var(--font-size-md, 15px);
}

.pwd-modal__actions {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
  margin-top: var(--space-2);
}

.pwd-modal__cancel {
  min-height: 40px;
  padding: 0 var(--space-4);
  border: 1px solid var(--colour-border-strong, #9a9ca3);
  border-radius: 6px;
  background: var(--colour-surface, #fff);
  cursor: pointer;
  font: inherit;
}

.pwd-modal__save {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: var(--space-2, 8px);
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

/* C-09：提交中的转圈（与按钮文案同高，不撑高布局）。 */
.pwd-modal__spinner {
  width: 14px;
  height: 14px;
  border: 2px solid currentcolor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: pwd-modal-spin 0.7s linear infinite;
}

@keyframes pwd-modal-spin {
  to {
    transform: rotate(360deg);
  }
}

.pwd-modal__save:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.pwd-modal__x {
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

.pwd-modal__x:hover {
  background: var(--colour-hover, #f0f1f2);
}
</style>
