import { createApp } from 'vue'
import { createI18n } from 'vue-i18n'
import App from './App.vue'
import router from './router'
import './style.css'
import zh from './locales/zh.js'
import en from './locales/en.js'

// v2.0.62: 语言按浏览器语言自动选，用户手动切过就记住
const _detectedLocale = (() => {
  try {
    const q = new URLSearchParams(location.search).get('lang')
    if (q === 'zh' || q === 'en') return q          // ?lang=en 可强制语言
  } catch {}
  try {
    const saved = localStorage.getItem('soma_lang')
    if (saved === 'zh' || saved === 'en') return saved
  } catch {}
  try {
    return (navigator.language || '').toLowerCase().startsWith('zh') ? 'zh' : 'en'
  } catch {}
  return 'zh'
})()

const i18n = createI18n({
  legacy: false,
  locale: _detectedLocale,
  fallbackLocale: 'en',
  messages: { zh, en },
})

const app = createApp(App)
app.use(router)
app.use(i18n)
app.mount('#app')
