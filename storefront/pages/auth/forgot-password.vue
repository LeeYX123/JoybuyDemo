<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { navigateTo, useHead } from '#imports'

import { useAsyncState } from '../../composables/useAsyncState'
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
import PasswordField from '../../components/ui/PasswordField.vue'

// 迭代文档07 C-08「重置密码」：购物端第三个密码入口，**两步式**：
//   第一步 邮箱 →【获取验证码】；第二步 验证码 + 新密码 + 确认密码 → 提交。
// 密码规则与「设置登录密码 / 修改密码」完全一致（utils/password.js）：
// 8–30 位、不限字符、空格提交前剔除；输入框带"小眼睛"。
//
// 后端契约（accounts_buyers/urls.py + BuyerPasswordReset(Request)View）：
//  1) POST /api/v1/auth/buyer/password/reset/request  { email }
//     恒 200/2xx `{status:'accepted'}`——**邮箱不存在也是同一状态码与响应体**（防枚举），
//     所以提示只能是「若该邮箱已注册，验证码已发送，请查收」，不能写"已发送到 xxx"。
//     邮箱格式非法 400；发码过频 429 VERIFICATION_CODE_RATE_LIMITED。
//     测试环境「邮箱存在且已发码」时额外带 `test_code`/`expires_at`：仅在 dev 构建里
//     回填输入框，**绝不能拿它判断邮箱是否存在**，生产逻辑完全不读这两个键。
//  2) POST /api/v1/auth/buyer/password/reset  { email, code, new_password, confirm_password }
//     200 `{status:'password_reset', revoked_sessions:N}`；`code` 6 位数字必填。
//     错误码：VERIFICATION_CODE_INVALID / _EXPIRED / _LOCKED(429) +
//     PASSWORD_TOO_SHORT / _TOO_LONG / _MISMATCH / _SAME_AS_ACCOUNT。
//     校验失败不消耗验证码，改了可以直接重提。
const EMAIL_PATTERN = /^[^@\s]+@[^@\s]+\.[^@\s]+$/
const CODE_PATTERN = /^\d{6}$/
// 与后端 VERIFICATION_CODE_SEND_WINDOW 对齐的倒计时（UI 防连点，限流以服务端为准）。
const RESEND_SECONDS = 60

const { t, locale } = useLocale()
const { show: showToast } = useUiToast()
// 重置成功时后端已吊销该账号全部买家会话：顺便把本地登录态刷成未登录。
const { refresh: refreshSession } = useBuyerAuth()

const copy = computed(() =>
  formCopy(locale.value, { min: PASSWORD_MIN_LENGTH, max: PASSWORD_MAX_LENGTH }),
)

const step = ref(1) // 1 = 邮箱；2 = 验证码 + 新密码
const email = ref('')
const code = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const emailError = ref('')
const codeError = ref('')
const passwordError = ref('')
const formError = ref('')
const secondsLeft = ref(0)
let countdownTimer = null

// 倒计时文案：{s} 秒后重发。
const resendLabel = computed(() => formCopy(locale.value, { s: secondsLeft.value }).resendIn)

function startCountdown() {
  secondsLeft.value = RESEND_SECONDS
  if (countdownTimer) clearInterval(countdownTimer)
  countdownTimer = setInterval(() => {
    secondsLeft.value = Math.max(0, secondsLeft.value - 1)
    if (secondsLeft.value === 0 && countdownTimer) {
      clearInterval(countdownTimer)
      countdownTimer = null
    }
  }, 1000)
}

onBeforeUnmount(() => {
  if (countdownTimer) clearInterval(countdownTimer)
  countdownTimer = null
})

async function postJson(path, body) {
  const session = await $fetch('/api/v1/auth/buyer/session', { credentials: 'include' })
  return $fetch(path, {
    method: 'POST',
    body,
    headers: { 'X-CSRFToken': session?.csrf_token || '' },
    credentials: 'include',
    ignoreResponseError: true,
  })
}

function validateEmail() {
  emailError.value = ''
  if (!EMAIL_PATTERN.test(email.value.trim())) {
    emailError.value = t('auth.error.emailInvalid')
    return false
  }
  return true
}

// 第一步：获取验证码（C-09：useAsyncState 保证连点只发一次 + 按钮 loading）。
const { pending: sendingCode, run: runSendCode } = useAsyncState(async () => {
  formError.value = ''
  if (!validateEmail()) return
  try {
    const response = await postJson('/api/v1/auth/buyer/password/reset/request', {
      email: email.value.trim(),
    })
    const errorCode = response?.error?.code || response?.code || ''
    if (!response) return
    if (response?.error) {
      formError.value =
        errorCode === 'VERIFICATION_CODE_RATE_LIMITED'
          ? copy.value.codeRateLimited
          : response.error.message || copy.value.sendFailed
      return
    }
    // 2xx（后端当前 200）：统一口径提示，不暴露邮箱是否存在。
    step.value = 2
    codeError.value = ''
    showToast(copy.value.codeSent)
    startCountdown()
    // dev 便利：测试环境后端会回 test_code，直接回填；生产响应没有该字段，
    // 逻辑不依赖它（用户手输）。
    if (import.meta.dev && response?.test_code) code.value = String(response.test_code)
  } catch {
    formError.value = copy.value.sendFailed
  }
})

async function sendCode() {
  if (sendingCode.value || secondsLeft.value > 0) return
  await runSendCode()
}

/** 第二步「换个邮箱」：回到第一步，清掉已输入的验证码。 */
function changeEmail() {
  step.value = 1
  code.value = ''
  codeError.value = ''
}

function validate() {
  codeError.value = ''
  passwordError.value = ''
  if (!CODE_PATTERN.test(code.value.trim())) {
    codeError.value = copy.value.codeRequired
    return false
  }
  const check = checkPassword(newPassword.value)
  if (!check.ok) {
    passwordError.value =
      check.code === PASSWORD_ERROR.EMPTY
        ? copy.value.passwordRequired
        : check.code === PASSWORD_ERROR.TOO_SHORT
          ? copy.value.passwordTooShort
          : copy.value.passwordTooLong
    return false
  }
  if (check.password !== normalizePassword(confirmPassword.value)) {
    passwordError.value = t('account.changePassword.errorMismatch')
    return false
  }
  return true
}

// 第二步：用码重置（同样走 useAsyncState，连点无效）。
const { pending: submitting, run: runReset } = useAsyncState(async () => {
  try {
    const response = await postJson('/api/v1/auth/buyer/password/reset', {
      email: email.value.trim(),
      code: code.value.trim(),
      new_password: normalizePassword(newPassword.value),
      confirm_password: normalizePassword(confirmPassword.value),
    })
    const errorCode = response?.error?.code || response?.code || ''
    if (!response) return
    if (response?.error) {
      if (errorCode === 'VERIFICATION_CODE_INVALID') codeError.value = copy.value.codeInvalid
      else if (errorCode === 'VERIFICATION_CODE_EXPIRED') codeError.value = copy.value.codeExpired
      else if (errorCode === 'VERIFICATION_CODE_LOCKED') codeError.value = copy.value.codeLocked
      else if (errorCode === 'PASSWORD_TOO_SHORT') {
        passwordError.value = copy.value.passwordTooShort
      } else if (errorCode === 'PASSWORD_TOO_LONG') {
        passwordError.value = copy.value.passwordTooLong
      } else if (errorCode === 'PASSWORD_MISMATCH') {
        passwordError.value = t('account.changePassword.errorMismatch')
      } else if (errorCode === 'PASSWORD_SAME_AS_ACCOUNT') {
        passwordError.value = t('account.changePassword.errorSameAsAccount')
      } else {
        formError.value = response.error.message || t('auth.error.generic')
      }
      return
    }
    // 成功：后端已吊销全部旧会话 → 刷新本地会话（变未登录）→ 去登录页用新密码登录。
    showToast(copy.value.resetSuccess)
    code.value = ''
    newPassword.value = ''
    confirmPassword.value = ''
    try {
      await refreshSession()
    } catch {
      // 会话接口抖动不影响跳转：cookie 已由后端吊销。
    }
    await navigateTo('/auth/login')
  } catch {
    formError.value = t('auth.error.generic')
  }
})

async function submit() {
  if (submitting.value) return
  formError.value = ''
  if (!validate()) return
  await runReset()
}

function submitStep() {
  if (step.value === 1) return sendCode()
  return submit()
}

useHead({ title: () => t('auth.passwordReset') })
</script>

<template>
  <section class="forgot" aria-labelledby="forgot-title">
    <div class="forgot__column">
      <h1 id="forgot-title" class="forgot__title">{{ t('auth.passwordReset') }}</h1>
      <p class="forgot__body">{{ copy.resetIntro }}</p>

      <form class="forgot__form" novalidate @submit.prevent="submitStep">
        <!-- 第一步：邮箱 →【获取验证码】 -->
        <template v-if="step === 1">
          <label class="forgot__field">
            <span>{{ t('auth.emailLabel') }}</span>
            <input
              v-model="email"
              type="email"
              data-testid="reset-email"
              :placeholder="t('auth.emailLabel')"
              autocomplete="off"
              @keydown.enter.prevent="sendCode"
            />
            <span v-if="emailError" class="forgot__error" role="alert" data-testid="reset-email-error">
              {{ emailError }}
            </span>
          </label>

          <button
            class="forgot__submit"
            type="submit"
            :disabled="sendingCode"
            :aria-busy="sendingCode ? 'true' : 'false'"
            data-testid="reset-send-code"
            @click.prevent="sendCode"
          >
            <span v-if="sendingCode" class="forgot__spinner" aria-hidden="true" />
            {{ copy.sendCode }}
          </button>
        </template>

        <!-- 第二步：验证码 + 新密码 + 确认密码 -->
        <template v-else>
          <p class="forgot__sent" role="status" data-testid="reset-code-sent">
            {{ copy.codeSent }}
          </p>
          <p class="forgot__email-line">
            <span data-testid="reset-email-display">{{ email.trim() }}</span>
            <button
              class="forgot__link"
              type="button"
              data-testid="reset-change-email"
              @click="changeEmail"
            >
              {{ copy.changeEmail }}
            </button>
          </p>

          <label class="forgot__field">
            <span>{{ copy.codeLabel }}</span>
            <span class="forgot__row">
              <input
                v-model="code"
                type="text"
                inputmode="numeric"
                autocomplete="one-time-code"
                maxlength="6"
                data-testid="reset-code"
                :placeholder="copy.codePlaceholder"
                @keydown.enter.prevent="submit"
              />
              <button
                class="forgot__code-btn"
                type="button"
                :disabled="sendingCode || secondsLeft > 0"
                :aria-busy="sendingCode ? 'true' : 'false'"
                data-testid="reset-resend"
                @click="sendCode"
              >
                <span v-if="sendingCode" class="forgot__spinner" aria-hidden="true" />
                {{ secondsLeft > 0 ? resendLabel : copy.sendCode }}
              </button>
            </span>
            <span
              v-if="codeError"
              class="forgot__error"
              role="alert"
              data-testid="reset-code-error"
            >
              {{ codeError }}
            </span>
          </label>

          <PasswordField
            id="reset-password"
            v-model="newPassword"
            :label="t('account.changePassword.new')"
            :placeholder="t('account.changePassword.newPlaceholder')"
            :hint="copy.passwordHint"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            testid="reset-new"
            @enter="submit"
          />
          <PasswordField
            id="reset-confirm"
            v-model="confirmPassword"
            :label="t('account.changePassword.confirm')"
            :placeholder="t('account.changePassword.confirmPlaceholder')"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            testid="reset-confirm"
            @enter="submit"
          />

          <p v-if="passwordError" class="forgot__error" role="alert" data-testid="reset-error">
            {{ passwordError }}
          </p>

          <button
            class="forgot__submit"
            type="submit"
            :disabled="submitting"
            :aria-busy="submitting ? 'true' : 'false'"
            data-testid="reset-submit"
          >
            <span v-if="submitting" class="forgot__spinner" aria-hidden="true" />
            {{ t('auth.passwordReset') }}
          </button>
        </template>

        <p v-if="formError" class="forgot__error" role="alert" data-testid="reset-form-error">
          {{ formError }}
        </p>
      </form>

      <NuxtLink class="forgot__back" to="/auth/login">{{ t('auth.backToSignIn') }}</NuxtLink>
    </div>
  </section>
</template>

<style scoped>
/* 批次 B：与登录/注册页同一实测皮肤（380px 中央竖列，色值见 measurement.md）。 */
.forgot {
  display: flex;
  justify-content: center;
  padding: 40px 16px 96px;
  background: #fff;
}

.forgot__column {
  width: 380px;
  max-width: 100%;
}

.forgot__title {
  margin: 0 0 4px;
  color: #1a1a1a;
  font-size: 18px;
  font-weight: 700;
  line-height: 24px;
  text-align: center;
}

.forgot__body {
  margin: 24px 0 0;
  color: #6e7078;
  font-size: 14px;
  line-height: 20px;
}

.forgot__form {
  display: flex;
  flex-direction: column;
  gap: 16px;
  margin-top: 24px;
}

.forgot__field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  color: #1a1a1a;
  font-size: 16px;
  line-height: 23px;
}

.forgot__sent {
  margin: 0;
  color: #1d7d4f;
  font-size: 14px;
  line-height: 20px;
}

.forgot__email-line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 0;
  color: #1a1a1a;
  font-size: 14px;
  line-height: 20px;
  word-break: break-all;
}

.forgot__link {
  flex: none;
  padding: 0;
  border: 0;
  background: transparent;
  color: #1a1a1a;
  font: inherit;
  text-decoration: underline;
  cursor: pointer;
}

.forgot__row {
  display: flex;
  gap: 8px;
}

.forgot__row input {
  flex: 1;
  min-width: 0;
}

.forgot__code-btn {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-width: 104px;
  height: 48px;
  padding: 0 12px;
  border: 1px solid #1a1a1a;
  border-radius: 4px;
  background: #fff;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  line-height: 1.2;
  cursor: pointer;
}

.forgot__code-btn:disabled {
  border-color: #bbbfc4;
  color: #9aa0aa;
  cursor: default;
}

.forgot__hint {
  color: #6e7078;
  font-size: 13px;
  line-height: 18px;
}

.forgot__field input {
  height: 48px;
  padding: 0 14px;
  border: 1px solid #bbbfc4;
  border-radius: 4px;
  background: #fff;
  color: rgb(0 0 0 / 87%);
  font: inherit;
  font-size: 16px;
  outline: none;
}

.forgot__field input:focus {
  border-color: #1a1a1a;
}

.forgot__error {
  margin: 0;
  color: #e1251b;
  font-size: 13px;
  line-height: 18px;
}

.forgot__submit {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  width: 100%;
  height: 48px;
  border: 0;
  border-radius: 4px;
  background: #1a1a1a;
  color: #fff;
  font: inherit;
  font-size: 18px;
  font-weight: 600;
  cursor: pointer;
}

.forgot__submit:disabled {
  background: #c2c4cc;
  cursor: default;
}

.forgot__spinner {
  width: 16px;
  height: 16px;
  border: 2px solid currentcolor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: forgot-spin 0.7s linear infinite;
}

@keyframes forgot-spin {
  to {
    transform: rotate(360deg);
  }
}

.forgot__back {
  display: inline-block;
  margin-top: 16px;
  color: #1a1a1a;
  font-size: 14px;
  font-weight: 500;
  text-decoration: underline;
}

.forgot__back:hover {
  color: #e1251b;
}
</style>
