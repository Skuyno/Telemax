export default defineNuxtPlugin({
  name: 'push-notifications',
  setup() {
    const auth = useAuthStore()
    const settings = useSettingsStore()
    const { load } = useSettings()
    const push = usePushNotifications()

    function sendToken() {
      push.sendToken().catch(() => {})
    }

    watch(() => auth.accessToken, sendToken, { immediate: true })
    navigator.serviceWorker?.addEventListener('controllerchange', sendToken)

    watch(() => auth.user?.id, (id, previous) => {
      if (id) load().catch(() => {})
      else if (previous) {
        settings.reset()
        if (push.status.value !== 'idle') void push.disconnect()
      }
    }, { immediate: true })

    watch(
      [() => auth.user?.id, () => settings.data?.notificationsEnabled],
      () => { void push.sync() },
      { immediate: true },
    )
  },
})
