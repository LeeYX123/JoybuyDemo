import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'

import PasswordField from '../components/ui/PasswordField.vue'
import {
  PASSWORD_ERROR,
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  checkPassword,
  normalizePassword,
  stripPasswordSpaces,
} from '../utils/password'

// 迭代文档07 C-08：8–30 位、不限字符（纯数字/纯字母/纯特殊均可）、空格剔除。
describe('password rule (C-08)', () => {
  it('keeps the documented bounds', () => {
    expect(PASSWORD_MIN_LENGTH).toBe(8)
    expect(PASSWORD_MAX_LENGTH).toBe(30)
  })

  it('removes every kind of space before counting', () => {
    expect(stripPasswordSpaces(' a b\tc\n d ')).toBe('abcd')
    expect(stripPasswordSpaces('a\u00a0b\u3000c')).toBe('abc')
    expect(normalizePassword(null)).toBe('')
  })

  it('accepts 8–30 characters whatever the character classes', () => {
    for (const value of ['12345678', '!!!!!!!!', 'abcdefgh', 'a1!~', ' pass word ']) {
      const result = checkPassword(value)
      if (value === 'a1!~') {
        expect(result.ok).toBe(false)
        expect(result.code).toBe(PASSWORD_ERROR.TOO_SHORT)
      } else {
        expect(result.ok).toBe(true)
      }
    }
    expect(checkPassword('a'.repeat(30)).ok).toBe(true)
  })

  it('rejects 7 chars (too short) and 31 chars (too long) with distinct codes', () => {
    expect(checkPassword('1234567')).toMatchObject({
      ok: false,
      code: PASSWORD_ERROR.TOO_SHORT,
      length: 7,
    })
    expect(checkPassword('a'.repeat(31))).toMatchObject({
      ok: false,
      code: PASSWORD_ERROR.TOO_LONG,
      length: 31,
    })
    expect(checkPassword('   ')).toMatchObject({ ok: false, code: PASSWORD_ERROR.EMPTY })
  })

  it('counts the length after stripping spaces (abc 12345 → 8 chars, ok)', () => {
    const result = checkPassword('abc 12345')
    expect(result.ok).toBe(true)
    expect(result.password).toBe('abc12345')
  })
})

describe('PasswordField (C-08 小眼睛)', () => {
  function mountField(props = {}) {
    return mount(PasswordField, { props: { id: 'pwd', modelValue: 'abc', ...props } })
  }

  it('renders masked by default and toggles plain text without touching the value', async () => {
    const wrapper = mountField()
    const input = wrapper.find('input[data-role="password"]')
    // 2026-12-03 铁律：永远不渲染 type="password"（它是 Chrome 回填/保存密码气泡的触发条件）。
    expect(input.attributes('type')).toBe('text')
    expect(input.classes()).toContain('pwd-field__input--masked')
    expect(input.attributes('data-masked')).toBe('true')
    expect(input.element.value).toBe('abc')

    const eye = wrapper.find('[data-testid="pwd-eye"]')
    expect(eye.attributes('aria-label')).toBe('Show password')

    await eye.trigger('click')
    expect(wrapper.find('input').attributes('type')).toBe('text')
    expect(wrapper.find('input').classes()).not.toContain('pwd-field__input--masked')
    expect(wrapper.find('input').attributes('data-masked')).toBe('false')
    expect(wrapper.find('input').element.value).toBe('abc')
    expect(wrapper.find('[data-testid="pwd-eye"]').attributes('aria-label')).toBe('Hide password')

    await wrapper.find('[data-testid="pwd-eye"]').trigger('click')
    expect(wrapper.find('input').classes()).toContain('pwd-field__input--masked')
    expect(wrapper.find('input').element.value).toBe('abc')
  })

  // 2026-12-03 铁律：密码框本身 + 浏览器侧属性必须是"不要缓存、不要记住"的一套。
  it('asks the browser neither to remember nor to autofill the password', () => {
    const wrapper = mountField({ label: 'Password' })
    const input = wrapper.find('input[data-role="password"]')
    expect(input.attributes('autocomplete')).toBe('off')
    expect(input.attributes('autocapitalize')).toBe('off')
    expect(input.attributes('autocorrect')).toBe('off')
    expect(input.attributes('spellcheck')).toBe('false')
    expect(input.attributes('data-1p-ignore')).toBe('true')
    expect(input.attributes('data-lpignore')).toBe('true')
    // SSR 模板不带 name（客户端插件补随机 name，避免命中表单历史）。
    expect(input.attributes('name')).toBeUndefined()
  })

  it('emits every keystroke (spaces included) so the parent can normalise on submit', async () => {
    const wrapper = mountField({ modelValue: '' })
    await wrapper.find('input').setValue('abc 12345')
    expect(wrapper.emitted('update:modelValue')?.at(-1)).toEqual(['abc 12345'])
  })

  it('shows the error text instead of the hint when invalid', () => {
    const wrapper = mountField({ hint: 'hint', error: 'boom' })
    expect(wrapper.text()).toContain('boom')
    expect(wrapper.text()).not.toContain('hint')
  })
})
