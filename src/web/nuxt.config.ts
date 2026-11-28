// https://nuxt.com/docs/api/configuration/nuxt-config
export default defineNuxtConfig({
  compatibilityDate: '2025-07-15',
  devtools: { enabled: true },

  modules: ['@pinia/nuxt', '@vueuse/nuxt'],

  css: [
    '~/assets/styles/colors.css',
    '~/assets/styles/fonts.css',
    '~/assets/styles/base.css',
  ],

  app: {
    head: {
      viewport: 'width=device-width, initial-scale=1, interactive-widget=resizes-content',
      link: [
        { rel: 'manifest', href: '/manifest.webmanifest' },
        { rel: 'apple-touch-icon', href: '/icons/telemax-180.png', sizes: '180x180' },
        { rel: 'preconnect', href: 'https://fonts.googleapis.com' },
        { rel: 'preconnect', href: 'https://fonts.gstatic.com', crossorigin: '' },
        {
          rel: 'stylesheet',
          href: 'https://fonts.googleapis.com/css2?family=Unbounded:wght@700&family=Space+Grotesk:wght@600&family=IBM+Plex+Mono:wght@400;500&display=swap',
        },
      ],
    },
  },

  runtimeConfig: {
    public: {
      apiBase: process.env.NUXT_PUBLIC_API_BASE || 'http://localhost/api',
      // С путём /ws: ws-gateway слушает только его, корень отвечает 404.
      wsBase: process.env.NUXT_PUBLIC_WS_BASE || 'ws://localhost/ws',
    },
  },
})
