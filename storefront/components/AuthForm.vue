<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { navigateTo, useHead, useRoute, useState } from '#imports'
import { useLocale } from '../composables/useLocale'
import { useMarketLocale } from '../composables/useMarketLocale'
import { useBuyerAuth } from '../composables/useBuyerAuth'
import { noAutofillIdentity } from '../utils/noAutofill'
import { formCopy } from '../utils/formCopy'
import PasswordField from './ui/PasswordField.vue'

// 登录/注册页：1:1 复刻 joybuy.co.uk（实测见 var/auth_page_20261124/，方案见 docs/17）。
// 三态状态机，对应真站 email-first：
//   identifier（第一屏）→ lookup 命中 → password；未命中 → register
//   `/auth/register` 直达 → 直接进入 register（邮箱可编辑）
// 视觉 token：主黑 #1A1A1A / 红 #E1251B / 灰字 #6E7078 / 灰底 #F5F6FA / 禁用 #C2C4CC / 描边 #BBBFC4
const props = defineProps({
  mode: {
    type: String,
    required: true,
    validator: (value) => ['login', 'register'].includes(value),
  },
  // 三方渠道由页面在 SSR 阶段取好传进来（见 pages/auth/*.vue），组件只负责渲染。
  providers: {
    type: Array,
    default: () => [],
  },
})

const { t, locale, accountLocaleCode, setLocale } = useLocale()
const { availableLocales, localeCode, setMarketLocale } = useMarketLocale()
const route = useRoute()
const { login, registerEmail, isAuthenticated, lookupIdentifier } = useBuyerAuth()

// 迭代07 C-08：密码框统一用 ui/PasswordField（带"小眼睛"明暗切换），
// 明眼/暗眼的无障碍文案与长度提示走 formCopy（7 语种），不在这里手写第二份。
const copy = computed(() => formCopy(locale.value))

// 迭代文档07 C-02：登录/注册成功后，账号 last_locale 只是**初始值**——
// 语言优先级是 cookie > 账号（见 useLocale）。真正的一次性对齐在
// useBuyerAuth.syncLocaleCookie（本机有 cookie → 写回账号；没 cookie → 用账号值
// 初始化 cookie）。这里只兜一种情况：账号从未有 last_locale（首次登录/新注册）
// 且本机也没有 cookie 时，把当前界面语言写进账号，这样换设备登录也回到同一语言。
async function syncLocaleWithAccount() {
  if (accountLocaleCode.value) return
  setLocale(localeCode.value)
}

const step = ref(props.mode === 'register' ? 'register' : 'identifier')
// 邮箱是否锁定（真站：从第一步带过来的邮箱显示为灰底只读 + 铅笔图标）
const emailLocked = ref(false)

const identifier = ref('')
const password = ref('')
const submitting = ref(false)
const formError = ref('')
const identifierError = ref('')
const passwordError = ref('')
// 2026-12-02：注册时邮箱已存在 → 提示「该邮箱已注册，请直接登录。」并在右侧给
// 【去登录】（带 ?email= 回填，用户只需再输密码）。
const emailRegistered = ref(false)
// `?email=…` 只处理一次（onMounted → 路由 query 可能随后被清掉）。
let queryEmailApplied = false

// 需求 C03：密码态的【返回上一页】【修改密码】。修改密码不走自助表单（真站
// 口径：联系客服），弹框里的【联系客服】直接唤起右下角同一个
// SupportChatLauncher 实例（双方共享 useState 的 open 状态，不新建挂件）。
const supportChatOpen = useState('support-chat-open', () => false)
const changePasswordOpen = ref(false)
const changePasswordDialog = ref(null)

const EMAIL_PATTERN = /^[^@\s]+@[^@\s]+\.[^@\s]+$/
// 后端 normalize_identifier 只认 E.164 电话（+ 开头 8~15 位）
const PHONE_PATTERN = /^\+[1-9]\d{7,14}$/

// 登录成功回跳：沿用 ?next= 约定，缺省进账户页。
const nextPath = computed(() => {
  const target = route.query.next
  if (typeof target === 'string' && target.startsWith('/') && !target.startsWith('//')) {
    return target
  }
  return '/account'
})

// 后端业务码 → 行内文案（响应体 { error: { code, message } }）
const ERROR_MESSAGE_KEYS = {
  INVALID_CREDENTIALS: 'auth.error.invalidCredentials',
  EMAIL_INVALID: 'auth.error.emailInvalid',
  PASSWORD_TOO_SHORT: 'auth.error.passwordTooShort',
  BUYER_ACCOUNT_EXISTS: 'auth.error.accountExists',
  BUYER_LOGIN_RATE_LIMITED: 'auth.error.rateLimited',
  BUYER_ACCOUNT_DISABLED: 'auth.error.accountDisabled',
  IDENTIFIER_INVALID: 'auth.identifierInvalid',
  IDENTIFIER_LOOKUP_RATE_LIMITED: 'auth.error.lookupRateLimited',
}
// 三方登录失败回跳带回来的 ?oauth_error=xxx
const OAUTH_ERROR_KEYS = {
  state_invalid: 'auth.error.oauthState',
  denied: 'auth.error.oauthDenied',
  email_exists: 'auth.error.accountExists',
  disabled: 'auth.error.accountDisabled',
  provider_unavailable: 'auth.error.oauthUnavailable',
  provider_error: 'auth.error.oauthUnavailable',
  provider_unavailable_network: 'auth.error.oauthUnavailable',
  rate_limited: 'auth.error.rateLimited',
}

watch(
  isAuthenticated,
  (authed) => {
    if (authed) navigateTo(nextPath.value)
  },
  { immediate: true },
)

// 从三方回调回来时把错误显示在表单里（真站是把错误挂在表单上方）。
const oauthErrorCode = computed(() => {
  const value = route.query.oauth_error
  return typeof value === 'string' ? value : ''
})
watch(
  oauthErrorCode,
  (code) => {
    if (!code) return
    formError.value = t(OAUTH_ERROR_KEYS[code] || 'auth.error.oauthUnavailable')
  },
  { immediate: true },
)

// 只渲染凭据已配置的渠道：Facebook 凭据为空时按钮整条不出现，
// 等 .env 填上 FACEBOOK_OAUTH_APP_ID/SECRET（后端 providers 报 enabled=true）后自动显示。
const providers = computed(() =>
  (props.providers || []).filter((item) => item && item.enabled && item.start_url),
)
const showSocial = computed(() => step.value === 'identifier' && providers.value.length > 0)

// 地区选择器显示**语言名**（用户要求去掉国旗、不显示国家名）。
const localeName = computed(() => {
  const found = (availableLocales.value || []).find((item) => item.code === localeCode.value)
  return found?.name || ''
})

const isRegisterStep = computed(() => step.value === 'register')
const title = computed(() =>
  isRegisterStep.value ? t('auth.createAccountTitle') : t('auth.titleLogin'),
)
const subtitle = computed(() =>
  isRegisterStep.value ? t('auth.createAccountSubtitle') : t('auth.subtitleEncryption'),
)

function providerLabel(provider) {
  return t(
    provider.provider === 'google' ? 'auth.oauth.continueGoogle' : 'auth.oauth.continueFacebook',
  )
}

function oauthHref(provider) {
  const query = new URLSearchParams({ next: nextPath.value })
  return `${provider.start_url}?${query.toString()}`
}

function validateIdentifier() {
  const value = identifier.value.trim()
  if (!value) {
    identifierError.value = t('auth.identifierRequired')
    return false
  }
  if (!value.includes('@') && !PHONE_PATTERN.test(value)) {
    identifierError.value = t('auth.identifierInvalid')
    return false
  }
  if (value.includes('@') && !EMAIL_PATTERN.test(value)) {
    identifierError.value = t('auth.error.emailInvalid')
    return false
  }
  return true
}

function validatePassword({ creating }) {
  if (!password.value) {
    passwordError.value = t('auth.passwordRequired')
    return false
  }
  if (creating && password.value.length < 8) {
    passwordError.value = t('auth.passwordShort')
    return false
  }
  return true
}

function applyBackendError(response, fallbackKey) {
  const code = response?.error?.code || ''
  if (code === 'BUYER_ACCOUNT_EXISTS') {
    // 已注册邮箱：文案统一成「该邮箱已注册，请直接登录。」（7 语种见 formCopy），
    // 右侧同时给出【去登录】（useSignInWithEmail 会带上 ?email=…）。
    emailRegistered.value = true
    formError.value = copy.value.emailRegistered
    return
  }
  const key = ERROR_MESSAGE_KEYS[code]
  formError.value = key ? t(key) : response?.error?.message || t(fallbackKey)
}

function resetErrors() {
  formError.value = ''
  identifierError.value = ''
  passwordError.value = ''
  emailRegistered.value = false
}

/** 【去登录】：跳到登录页并带上当前邮箱（登录页回填邮箱、光标直接落在密码框）。 */
function goSignIn() {
  const email = identifier.value.trim()
  const query = {}
  if (email) query.email = email
  const next = route.query.next
  if (typeof next === 'string' && next.startsWith('/') && !next.startsWith('//')) {
    query.next = next
  }
  navigateTo({ path: '/auth/login', query })
}

/**
 * 2026-12-03（无痕化铁律）：跳转前把密码框的 **DOM 值**也清掉并失焦。
 *
 * PasswordField 已不再渲染 `type="password"`（改成 text + `-webkit-text-security`），
 * 主流浏览器不会再把这页当登录表单去回填/提示保存。这条是兜底：仍有少数密码管理器
 * 与浏览器扩展按「文本 + 遮罩」猜测凭证字段，导航发生时读到空值就不会记忆/回填。
 */
function scrubPasswordDom() {
  if (typeof document === 'undefined') return
  document.querySelectorAll('input[data-role="password"]').forEach((el) => {
    el.value = ''
    el.blur?.()
  })
}

/** 进入密码步后把光标放到密码框（?email= 回填的场景用户只需输密码）。 */
async function focusPasswordInput() {
  await nextTick()
  if (typeof document === 'undefined') return
  document.getElementById('auth-password')?.focus?.()
}

/** 第一屏：问后端这个标识是否已注册，决定进密码步还是注册步。 */
async function submitIdentifier() {
  // C-09：请求未结束前连点无效（按钮已 disabled，这里再兜一层）。
  if (submitting.value) return
  resetErrors()
  if (!validateIdentifier()) return

  submitting.value = true
  try {
    const response = await lookupIdentifier(identifier.value.trim())
    if (response?.error) {
      applyBackendError(response, 'auth.error.generic')
      return
    }
    if (response?.kind === 'PHONE' && response.exists === false) {
      // 本站不支持手机号注册（无短信通道），提示改用邮箱。
      identifierError.value = t('auth.error.phoneNeedsEmail')
      return
    }
    identifier.value = identifier.value.trim()
    emailLocked.value = true
    password.value = ''
    step.value = response?.exists ? 'password' : 'register'
    if (step.value === 'password') await focusPasswordInput()
  } finally {
    submitting.value = false
  }
}

/**
 * `?email=…` 回填（注册页【去登录】跳过来时）：预填邮箱 → 查一次是否已注册 →
 * 直接进密码步并把光标放到密码框，用户只需输密码。
 * 只在浏览器侧跑（SSR 拿不到 CSRF 令牌，lookupIdentifier 在服务端直接返回 null）。
 */
async function applyEmailFromQuery() {
  if (props.mode !== 'login' || queryEmailApplied) return
  queryEmailApplied = true
  const raw = route.query.email
  const email = typeof raw === 'string' ? raw.trim() : ''
  if (!email || !EMAIL_PATTERN.test(email)) return
  identifier.value = email
  emailLocked.value = true
  const response = await lookupIdentifier(email)
  if (response?.error || response?.exists === false) {
    // 查不到（或接口失败）：停在第一屏，邮箱已填好，用户点【继续】即可。
    return
  }
  identifier.value = email
  password.value = ''
  step.value = 'password'
  await focusPasswordInput()
}

async function submitPassword() {
  if (submitting.value) return
  resetErrors()
  if (!validatePassword({ creating: false })) return

  submitting.value = true
  try {
    const response = await login({ identifier: identifier.value, password: password.value })
    if (response?.error) {
      applyBackendError(response, 'auth.error.generic')
      return
    }
    // 保存密码气泡的另一道防线：跳转前清空密码值（状态 + DOM）。
    password.value = ''
    scrubPasswordDom()
    await syncLocaleWithAccount()
    navigateTo(nextPath.value)
  } finally {
    submitting.value = false
  }
}

async function submitRegister() {
  if (submitting.value) return
  resetErrors()
  if (!EMAIL_PATTERN.test(identifier.value.trim())) {
    identifierError.value = t('auth.error.emailInvalid')
    return
  }
  if (!validatePassword({ creating: true })) return

  submitting.value = true
  try {
    const response = await registerEmail(identifier.value.trim(), password.value)
    if (response?.error) {
      applyBackendError(response, 'auth.error.generic')
      return
    }
    password.value = ''
    scrubPasswordDom()
    await syncLocaleWithAccount()
    navigateTo(nextPath.value)
  } finally {
    submitting.value = false
  }
}

/** 点铅笔回到第一步改邮箱（真站行为）。 */
function changeIdentifier() {
  resetErrors()
  step.value = 'identifier'
  emailLocked.value = false
  password.value = ''
}

/**
 * C03 密码态【返回上一页】：回到账号输入态，保留已填账号、清空密码，
 * 地址栏回到 `/auth/login?next=…`（保留原 next，登录后仍能回来源页）。
 */
function backToIdentifier() {
  changeIdentifier()
  const next = route.query.next
  const query = typeof next === 'string' && next.startsWith('/') ? { next } : {}
  navigateTo({ path: '/auth/login', query }, { replace: true })
}

function openChangePasswordHint() {
  changePasswordOpen.value = true
}

function closeChangePasswordHint() {
  changePasswordOpen.value = false
}

/** 弹框【联系客服】：关弹框并唤起右下角客服（同一实例）。 */
function contactSupport() {
  changePasswordOpen.value = false
  supportChatOpen.value = true
}

function onDialogKeydown(event) {
  if (!changePasswordOpen.value || event.key !== 'Escape') return
  event.preventDefault()
  closeChangePasswordHint()
}

watch(changePasswordOpen, async (value) => {
  if (!value) return
  await nextTick()
  changePasswordDialog.value?.focus?.()
})

onMounted(() => {
  if (typeof document !== 'undefined') document.addEventListener('keydown', onDialogKeydown)
  // 从注册页【去登录】带来的 ?email=：回填并直接进密码步。
  void applyEmailFromQuery()
})

onBeforeUnmount(() => {
  if (typeof document !== 'undefined') document.removeEventListener('keydown', onDialogKeydown)
})

useHead({ title: () => title.value })
</script>

<template>
  <section class="auth-page" aria-labelledby="auth-title">
    <div class="auth-column">
      <h1 id="auth-title" class="auth-title">{{ title }}</h1>
      <p class="auth-subtitle">
        <svg
          v-if="!isRegisterStep"
          class="auth-subtitle__icon"
          viewBox="0 0 12 12"
          width="12"
          height="12"
          aria-hidden="true"
        >
          <path
            d="M6 1a2.75 2.75 0 0 1 2.75 2.75V5H9a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h.25V3.75A2.75 2.75 0 0 1 6 1Zm0 1.2c-.86 0-1.55.7-1.55 1.55V5h3.1V3.75c0-.86-.69-1.55-1.55-1.55Z"
            fill="currentColor"
          />
        </svg>
        <span>{{ subtitle }}</span>
      </p>

      <!-- 第一屏：只收邮箱/手机号 -->
      <!-- 表单级 autocomplete="off"（2026-12-03 无痕化铁律）：容器本身不提交，
           novalidate + @submit.prevent 只为了拦住浏览器"回车即提交/记表单"。 -->
      <form
        v-if="step === 'identifier'"
        class="auth-form"
        autocomplete="off"
        novalidate
        data-testid="auth-form-identifier"
        @submit.prevent
      >
        <div class="auth-field">
          <label class="auth-field__label" for="auth-identifier">
            {{ t('auth.identifierLabel') }}
          </label>
          <div class="auth-field__box auth-field__box--filled">
            <input
              id="auth-identifier"
              v-model="identifier"
              type="text"
              v-bind="noAutofillIdentity"
              :placeholder="t('auth.identifierPlaceholder')"
              @keydown.enter.prevent="submitIdentifier"
            />
          </div>
          <p v-if="identifierError" class="auth-field__error" role="alert">
            {{ identifierError }}
          </p>
        </div>

        <p v-if="formError" class="auth-form-error" role="alert">{{ formError }}</p>

        <button
          class="auth-submit"
          type="button"
          :disabled="submitting"
          :aria-busy="submitting ? 'true' : 'false'"
          data-testid="auth-submit-identifier"
          @click="submitIdentifier"
        >
          <span v-if="submitting" class="auth-submit__spinner" aria-hidden="true" />
          {{ submitting ? t('auth.submitting') : t('auth.continue') }}
        </button>
      </form>

      <!-- 批次 CA：删除迎新横幅后保留注册入口（需求：注册路径不能丢） -->
      <p v-if="step === 'identifier'" class="auth-switch">
        <NuxtLink to="/auth/register">{{ t('auth.createAccount') }}</NuxtLink>
      </p>

      <!-- 分隔 + 三方登录（仅第一屏；无可用渠道时整块不渲染） -->
      <template v-if="showSocial">
        <p class="auth-divider">
          <span>{{ t('auth.oauth.or') }}</span>
        </p>
        <div class="auth-social">
          <a
            v-for="provider in providers"
            :key="provider.provider"
            class="auth-social__button"
            :href="oauthHref(provider)"
            data-testid="oauth-button"
          >
            <span class="auth-social__icon" aria-hidden="true">
              <svg v-if="provider.provider === 'google'" viewBox="0 0 24 24" width="24" height="24">
                <path
                  fill="#4285F4"
                  d="M23.5 12.27c0-.85-.08-1.67-.22-2.45H12v4.64h6.45a5.52 5.52 0 0 1-2.39 3.62v3.01h3.86c2.26-2.08 3.58-5.15 3.58-8.82Z"
                />
                <path
                  fill="#34A853"
                  d="M12 24c3.24 0 5.96-1.08 7.92-2.91l-3.86-3.01c-1.07.72-2.44 1.15-4.06 1.15-3.12 0-5.77-2.11-6.71-4.95H1.3v3.09A12 12 0 0 0 12 24Z"
                />
                <path
                  fill="#FBBC05"
                  d="M5.29 14.28a7.2 7.2 0 0 1 0-4.56V6.63H1.3a12 12 0 0 0 0 10.74l3.99-3.09Z"
                />
                <path
                  fill="#EA4335"
                  d="M12 4.77c1.76 0 3.34.61 4.58 1.79l3.42-3.42A11.52 11.52 0 0 0 12 0 12 12 0 0 0 1.3 6.63l3.99 3.09C6.23 6.88 8.88 4.77 12 4.77Z"
                />
              </svg>
              <svg v-else viewBox="0 0 24 24" width="24" height="24">
                <circle cx="12" cy="12" r="12" fill="#1877F2" />
                <path
                  fill="#fff"
                  d="M16.4 15.5l.53-3.5h-3.36V9.7c0-.96.47-1.9 1.98-1.9h1.53V4.8s-1.39-.24-2.72-.24c-2.77 0-4.58 1.68-4.58 4.72V12H6.7v3.5h3.08V24a12.2 12.2 0 0 0 3.8 0v-8.5h2.82Z"
                />
              </svg>
            </span>
            <span class="auth-social__label">{{ providerLabel(provider) }}</span>
          </a>
        </div>

        <div class="auth-region">
          <span class="auth-region__label">{{ localeName }}</span>
          <label class="visually-hidden" for="auth-region-select">{{ t('auth.region') }}</label>
          <select
            id="auth-region-select"
            class="auth-region__select"
            :value="localeCode"
            @change="setMarketLocale($event.target.value, { reload: false })"
          >
            <option v-for="option in availableLocales" :key="option.code" :value="option.code">
              {{ option.name }}
            </option>
          </select>
          <svg
            class="auth-region__chevron"
            viewBox="0 0 12 12"
            width="12"
            height="12"
            aria-hidden="true"
          >
            <path
              d="M2.5 4.5 6 8l3.5-3.5"
              fill="none"
              stroke="currentColor"
              stroke-width="1.2"
              stroke-linecap="round"
            />
          </svg>
        </div>
      </template>

      <!-- 第二屏：已有账号 → 密码 -->
      <form
        v-if="step === 'password'"
        class="auth-form"
        autocomplete="off"
        novalidate
        data-testid="auth-form-password"
        @submit.prevent
      >
        <div class="auth-field">
          <label class="auth-field__label" for="auth-locked-identifier">
            {{ t('auth.identifierLabel') }}
          </label>
          <div class="auth-field__box auth-field__box--filled auth-field__box--locked">
            <input
              id="auth-locked-identifier"
              :value="identifier"
              type="text"
              readonly
              aria-readonly="true"
              v-bind="noAutofillIdentity"
            />
            <button
              class="auth-field__edit"
              type="button"
              :aria-label="t('auth.changeIdentifier')"
              @click="changeIdentifier"
            >
              <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
                <path
                  d="M4 20h4.2L19 9.2a2.1 2.1 0 0 0 0-3l-1.2-1.2a2.1 2.1 0 0 0-3 0L4 15.8V20Z"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.4"
                  stroke-linejoin="round"
                />
              </svg>
            </button>
          </div>
        </div>

        <div class="auth-field">
          <!-- C-08：带小眼睛的密码框（默认密文，点眼睛切明文）。 -->
          <PasswordField
            id="auth-password"
            v-model="password"
            :label="t('auth.passwordLabel')"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            :error="passwordError"
            @enter="submitPassword"
          />
          <!-- 迭代07 C-08：重置密码（忘记密码）入口。 -->
          <p class="auth-forgot">
            <NuxtLink to="/auth/forgot-password" data-testid="auth-forgot-password">
              {{ t('auth.forgotPassword') }}
            </NuxtLink>
          </p>
        </div>

        <p v-if="formError" class="auth-form-error" role="alert">{{ formError }}</p>

        <button
          class="auth-submit"
          type="button"
          :disabled="submitting"
          :aria-busy="submitting ? 'true' : 'false'"
          data-testid="auth-submit-password"
          @click="submitPassword"
        >
          <span v-if="submitting" class="auth-submit__spinner" aria-hidden="true" />
          {{ submitting ? t('auth.submitting') : t('auth.submitSignIn') }}
        </button>
      </form>

      <!-- 第三屏：新账号 → 创建账户 -->
      <form
        v-if="step === 'register'"
        class="auth-form"
        autocomplete="off"
        novalidate
        data-testid="auth-form-register"
        @submit.prevent
      >
        <div class="auth-field">
          <label class="auth-field__label" for="auth-register-email">
            {{ t('auth.emailLabel') }}
          </label>
          <div
            class="auth-field__box auth-field__box--filled"
            :class="{ 'auth-field__box--locked': emailLocked }"
          >
            <input
              id="auth-register-email"
              v-model="identifier"
              type="email"
              v-bind="noAutofillIdentity"
              :readonly="emailLocked"
              :aria-readonly="emailLocked ? 'true' : 'false'"
              @keydown.enter.prevent="submitRegister"
            />
            <button
              v-if="emailLocked"
              class="auth-field__edit"
              type="button"
              :aria-label="t('auth.changeIdentifier')"
              @click="changeIdentifier"
            >
              <svg viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
                <path
                  d="M4 20h4.2L19 9.2a2.1 2.1 0 0 0 0-3l-1.2-1.2a2.1 2.1 0 0 0-3 0L4 15.8V20Z"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="1.4"
                  stroke-linejoin="round"
                />
              </svg>
            </button>
          </div>
          <p v-if="identifierError" class="auth-field__error" role="alert">
            {{ identifierError }}
          </p>
        </div>

        <div class="auth-field">
          <PasswordField
            id="auth-register-password"
            v-model="password"
            :label="t('auth.passwordCreateLabel')"
            :show-label="copy.showPassword"
            :hide-label="copy.hidePassword"
            :error="passwordError"
            @enter="submitRegister"
          />
        </div>

        <!-- 邮箱已注册：提示「…请直接登录。」+ 右侧【去登录】（带上该邮箱）。 -->
        <div v-if="formError" class="auth-form-error-row">
          <p class="auth-form-error" role="alert" data-testid="auth-register-error">
            {{ formError }}
          </p>
          <button
            v-if="emailRegistered"
            class="auth-side-link auth-form-error-row__action"
            type="button"
            data-testid="auth-go-signin"
            @click="goSignIn"
          >
            {{ copy.goToSignIn }}
          </button>
        </div>

        <button
          class="auth-submit"
          type="button"
          :disabled="submitting"
          :aria-busy="submitting ? 'true' : 'false'"
          data-testid="auth-submit-register"
          @click="submitRegister"
        >
          <span v-if="submitting" class="auth-submit__spinner" aria-hidden="true" />
          {{ submitting ? t('auth.submitting') : t('auth.submitCreateAccount') }}
        </button>
      </form>

      <!-- C03：密码态左侧【返回上一页】、右侧【修改密码】；情绪入口仍居中。
           非密码态两侧按钮不渲染，意见反馈保持居中。 -->
      <div class="auth-footer-links">
        <button
          v-if="step === 'password'"
          class="auth-side-link auth-footer-links__start"
          type="button"
          data-testid="auth-back"
          @click="backToIdentifier"
        >
          {{ t('auth.backToPrevious') }}
        </button>

        <button class="auth-feedback auth-footer-links__main" type="button">
          <svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">
            <path
              d="M12 3.6c-4.7 0-8.5 3.2-8.5 7.1 0 2.2 1.2 4.2 3.1 5.5v3.2l2.9-1.7c.8.2 1.6.3 2.5.3 4.7 0 8.5-3.2 8.5-7.3s-3.8-7.1-8.5-7.1Z"
              fill="none"
              stroke="currentColor"
              stroke-width="1.4"
              stroke-linejoin="round"
            />
            <path d="M12 7.4v3.6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" />
            <circle cx="12" cy="13.6" r="0.85" fill="currentColor" />
          </svg>
          <span>{{ t('auth.feedback') }}</span>
        </button>

        <button
          v-if="step === 'password'"
          class="auth-side-link auth-footer-links__end"
          type="button"
          data-testid="auth-change-password"
          @click="openChangePasswordHint"
        >
          {{ t('auth.changePassword') }}
        </button>
      </div>

      <Teleport to="body">
        <div
          v-if="changePasswordOpen"
          class="auth-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="auth-pwd-title"
          data-testid="auth-change-password-modal"
        >
          <div class="auth-modal__backdrop" @click="closeChangePasswordHint"></div>
          <div
            ref="changePasswordDialog"
            class="auth-modal__card"
            tabindex="-1"
            @keydown.esc.prevent="closeChangePasswordHint"
          >
            <h2 id="auth-pwd-title" class="auth-modal__title">{{ t('auth.changePassword') }}</h2>
            <p class="auth-modal__text">{{ t('auth.changePasswordHint') }}</p>
            <div class="auth-modal__actions">
              <button
                class="auth-modal__ghost"
                type="button"
                data-testid="auth-change-password-close"
                @click="closeChangePasswordHint"
              >
                {{ t('auth.close') }}
              </button>
              <button
                class="auth-modal__primary"
                type="button"
                data-testid="auth-contact-support"
                @click="contactSupport"
              >
                {{ t('auth.contactSupport') }}
              </button>
            </div>
          </div>
        </div>
      </Teleport>

      <p class="auth-agreement">
        {{ t('auth.agreePrefix') }}
        <span class="auth-agreement__link">{{ t('auth.privacyPolicy') }}</span>
        {{ t('auth.and') }}
        <span class="auth-agreement__link">{{ t('auth.terms') }}</span>
      </p>
    </div>
  </section>
</template>

<style scoped>
/* 实测值（var/auth_page_20261124/login_probe.json + login_step2_probe.json）：
   内容列 380；主按钮 380×48 #1A1A1A 18/600；三方按钮 380×48 白底 1px #1A1A1A 16/400、间距 12；
   输入容器 380×48 灰底 #F5F6FA，input 356×48 padding 16.5px 14px；密码框白底 1px #BBBFC4。 */
.auth-page {
  display: flex;
  justify-content: center;
  padding: 40px 16px 96px;
  background: #fff;
}

.auth-column {
  width: 380px;
  max-width: 100%;
}

.auth-title {
  margin: 0 0 4px;
  color: #1a1a1a;
  font-size: 18px;
  font-weight: 700;
  line-height: 24px;
  text-align: center;
}

.auth-subtitle {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
  margin: 0;
  color: #6e7078;
  font-size: 14px;
  line-height: 20px;
}

.auth-subtitle__icon {
  flex: none;
}

.auth-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
  margin-top: 24px;
}

.auth-field__label {
  display: block;
  margin-bottom: 8px;
  color: #1a1a1a;
  font-size: 16px;
  font-weight: 400;
  line-height: 23px;
}

.auth-field__box {
  display: flex;
  align-items: center;
  height: 48px;
  border-radius: 4px;
}

.auth-field__box--filled {
  background: #f5f6fa;
}

.auth-field__box--outline {
  border: 1px solid #bbbfc4;
  transition: border-color 0.15s ease;
}

.auth-field__box--outline:focus-within {
  border-color: #1a1a1a;
}

.auth-field__box input {
  width: 100%;
  height: 100%;
  padding: 0 14px;
  border: 0;
  background: transparent;
  border-radius: inherit;
  color: rgba(0, 0, 0, 0.87);
  font: inherit;
  font-size: 16px;
  outline: none;
}

/* 密码框默认 type=text，用 text-security 保持圆点：Chrome 不会把它识别为
   可保存的 password 字段，也不会在提交时弹「保存密码」气泡。 */
.auth-field__box input[data-role='password'] {
  -webkit-text-security: disc;
}

.auth-field__box--locked input {
  color: rgba(0, 0, 0, 0.38);
}

.auth-field__box input::placeholder {
  color: #9aa0aa;
}

.auth-field__edit {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  padding: 0;
  border: 0;
  background: transparent;
  color: rgba(0, 0, 0, 0.54);
  cursor: pointer;
}

.auth-field__error {
  margin: 6px 0 0;
  color: #e1251b;
  font-size: 13px;
  line-height: 18px;
}

.auth-forgot {
  margin: 8px 0 0;
  font-size: 14px;
  line-height: 20px;
  text-align: right;
}

.auth-forgot a {
  color: #1a1a1a;
  font-weight: 500;
  text-decoration: underline;
}

.auth-forgot a:hover {
  color: #e1251b;
}

.auth-form-error {
  margin: 0;
  color: #e1251b;
  font-size: 13px;
  line-height: 18px;
}

/* 已注册邮箱：左侧提示、右侧【去登录】（文字按钮，右对齐）。 */
.auth-form-error-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.auth-form-error-row__action {
  flex: none;
  color: #1a1a1a;
  font-size: 13px;
  line-height: 18px;
  white-space: nowrap;
}

.auth-submit {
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
  transition: opacity 0.15s ease;
}

.auth-submit:disabled {
  background: #c2c4cc;
  cursor: default;
}

/* C-09：点了就有反应——按钮内转圈，与文案同高，不撑高布局。 */
.auth-submit__spinner {
  width: 16px;
  height: 16px;
  border: 2px solid currentcolor;
  border-top-color: transparent;
  border-radius: 50%;
  animation: auth-submit-spin 0.7s linear infinite;
}

@keyframes auth-submit-spin {
  to {
    transform: rotate(360deg);
  }
}

.auth-divider {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin: 20px 0;
  color: #6e7078;
  font-size: 14px;
  font-weight: 500;
  line-height: 20px;
}

.auth-divider::before,
.auth-divider::after {
  content: '';
  width: 24px;
  height: 1px;
  background: #e5e7eb;
}

.auth-social {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.auth-social__button {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 100%;
  height: 48px;
  border: 1px solid #1a1a1a;
  border-radius: 4px;
  background: #fff;
  color: #1a1a1a;
  font-size: 16px;
  line-height: 23px;
  text-decoration: none;
}

.auth-social__icon {
  position: absolute;
  left: 14px;
  display: flex;
}

.auth-social__label {
  padding: 0 44px;
  text-align: center;
}

.auth-switch {
  margin: 16px 0 0;
  color: #6e7078;
  font-size: 14px;
  line-height: 20px;
  text-align: center;
}

.auth-switch a {
  color: #1a1a1a;
  font-weight: 600;
  text-decoration: underline;
}

.auth-region {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  margin-top: 48px;
  color: #1a1a1a;
  font-size: 14px;
  line-height: 20px;
}

.auth-region__select {
  /* 透明的原生 select 盖住整块：可见文案是语言名，点开可切换 */
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  border: 0;
  background: transparent;
  opacity: 0;
  cursor: pointer;
  appearance: none;
}

.auth-region__label {
  padding-right: 16px;
}

.auth-region__chevron {
  flex: none;
  pointer-events: none;
  color: #1a1a1a;
}

/* C03：密码态一行三段（左【返回上一页】/ 中【意见反馈】/ 右【修改密码】）。
   非密码态只有中间一项，单独居中。 */
.auth-footer-links {
  display: grid;
  grid-template-columns: 1fr auto 1fr;
  align-items: center;
  margin-top: 24px;
}

.auth-footer-links__start {
  grid-column: 1;
  justify-self: start;
}

.auth-footer-links__main {
  grid-column: 2;
  justify-self: center;
  /* 行间距由 .auth-footer-links 统一给，避免与原 .auth-feedback 的自动
     外边距叠加。 */
  margin: 0;
}

.auth-footer-links__end {
  grid-column: 3;
  justify-self: end;
}

.auth-side-link {
  padding: 0;
  border: 0;
  background: transparent;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  font-weight: 500;
  line-height: 36px;
  text-decoration: underline;
  cursor: pointer;
}

.auth-modal {
  position: fixed;
  inset: 0;
  z-index: 1300;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
}

.auth-modal__backdrop {
  position: absolute;
  inset: 0;
  background: rgb(0 0 0 / 45%);
}

.auth-modal__card {
  position: relative;
  width: min(400px, 100%);
  padding: 24px;
  border-radius: 12px;
  background: #fff;
  box-shadow: rgb(0 0 0 / 18%) 0 12px 40px 0;
  outline: none;
}

.auth-modal__title {
  margin: 0 0 12px;
  color: #1a1a1a;
  font-size: 18px;
  font-weight: 700;
  line-height: 26px;
}

.auth-modal__text {
  margin: 0 0 20px;
  color: #505259;
  font-size: 14px;
  line-height: 22px;
}

.auth-modal__actions {
  display: flex;
  justify-content: flex-end;
  gap: 12px;
}

.auth-modal__ghost,
.auth-modal__primary {
  min-height: 40px;
  padding: 0 16px;
  border-radius: 6px;
  font: inherit;
  font-size: 14px;
  cursor: pointer;
}

.auth-modal__ghost {
  border: 1px solid #9a9ca3;
  background: #fff;
  color: #1a1a1a;
}

.auth-modal__primary {
  border: 0;
  background: #1a1a1a;
  color: #fff;
  font-weight: 600;
}

.auth-feedback {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  margin: 24px auto 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: #1a1a1a;
  font: inherit;
  font-size: 14px;
  font-weight: 500;
  line-height: 36px;
  cursor: pointer;
}

.auth-agreement {
  margin: 24px 0 0;
  color: #6e7078;
  font-size: 12px;
  line-height: 24px;
  text-align: center;
}

.auth-agreement__link {
  font-weight: 500;
  text-decoration: underline;
}

.visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip: rect(0 0 0 0);
  white-space: nowrap;
}
</style>
