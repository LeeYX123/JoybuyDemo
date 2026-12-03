<script setup>
import { useLocale } from './composables/useLocale'

// 2026-12-03：<html lang> 跟着实际语言走（之前 nuxt.config 里硬编码 en-GB，
// 中文页面也标 en-GB，读屏/SEO/自动化断言都会被误导）。
const { localeCode } = useLocale()
useHead({ htmlAttrs: { lang: localeCode } })
</script>

<template>
  <NuxtLayout>
    <NuxtPage />
  </NuxtLayout>
</template>
