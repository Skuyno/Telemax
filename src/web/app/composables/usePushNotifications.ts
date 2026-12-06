type PushStatus = 'idle' | 'working' | 'subscribed' | 'denied' | 'unavailable' | 'error'

let worker: Promise<ServiceWorkerRegistration> | undefined
let operations: Promise<unknown> = Promise.resolve()

function inOrder<T>(operation: () => Promise<T>): Promise<T> {
  const next = operations.then(operation, operation)
  operations = next
  return next
}

function registerWorker() {
  worker ??= navigator.serviceWorker.register('/sw.js').then(async (registration) => {
    if (registration.active) return registration
    let timer: ReturnType<typeof setTimeout> | undefined
    try {
      return await Promise.race([
        navigator.serviceWorker.ready,
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => reject(new Error('Service worker activation timed out')), 10_000)
        }),
      ])
    } finally {
      clearTimeout(timer)
    }
  }).catch((error) => {
    worker = undefined
    throw error
  })
  return worker
}

function decodeKey(encoded: string) {
  const base64 = encoded.replace(/-/g, '+').replace(/_/g, '/')
  const decoded = atob(base64.padEnd(Math.ceil(base64.length / 4) * 4, '='))
  return Uint8Array.from(decoded, (value) => value.charCodeAt(0))
}

export function usePushNotifications() {
  const auth = useAuthStore()
  const settings = useSettingsStore()
  const api = useApi()
  const config = useRuntimeConfig()
  const status = useState<PushStatus>('push-status', () => 'idle')

  function supported() {
    return import.meta.client && window.isSecureContext &&
      'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
  }

  async function sendToken() {
    if (!import.meta.client || !window.isSecureContext || !('serviceWorker' in navigator)) return
    const registration = await registerWorker()
    const target = navigator.serviceWorker.controller ?? registration.active
    target?.postMessage({
      type: 'auth-token',
      token: auth.accessToken,
      apiBase: config.public.apiBase,
    })
  }

  async function subscribe(userId: string) {
    if (auth.user?.id !== userId || !settings.data?.notificationsEnabled) return
    if (!supported()) {
      status.value = 'unavailable'
      return
    }
    if (Notification.permission !== 'granted') {
      status.value = Notification.permission === 'denied' ? 'denied' : 'idle'
      return
    }

    status.value = 'working'
    try {
      const { public_key } = await api<{ public_key: string }>('/push/vapid-public-key', { timeout: 5000 })
      const registration = await registerWorker()
      if (auth.user?.id !== userId || !settings.data?.notificationsEnabled) return
      const key = decodeKey(public_key)
      let subscription = await registration.pushManager.getSubscription()
      const previousKey = subscription?.options.applicationServerKey
      if (subscription && previousKey &&
          (previousKey.byteLength !== key.length || new Uint8Array(previousKey).some((byte, i) => byte !== key[i]))) {
        await removeSubscription(subscription, userId)
        subscription = null
      }
      subscription ??= await registration.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: key,
      })
      if (auth.user?.id !== userId || !settings.data?.notificationsEnabled) {
        await subscription.unsubscribe()
        return
      }
      await api('/push/subscriptions', {
        method: 'POST',
        body: { ...subscription.toJSON(), user_agent: navigator.userAgent.slice(0, 256) },
        timeout: 5000,
      })
      status.value = 'subscribed'
    } catch {
      status.value = 'error'
    }
  }

  async function removeSubscription(subscription: PushSubscription, userId?: string) {
    try {
      if (userId && auth.user?.id === userId && auth.accessToken) {
        await api('/push/subscriptions', {
          method: 'DELETE',
          body: { endpoint: subscription.endpoint },
          timeout: 5000,
        })
      }
    } finally {
      await subscription.unsubscribe()
    }
  }

  function disconnect(userId?: string) {
    if (!supported()) return Promise.resolve()
    return inOrder(async () => {
      try {
        const registration = await navigator.serviceWorker.getRegistration('/')
        const subscription = await registration?.pushManager.getSubscription()
        if (subscription) await removeSubscription(subscription, userId)
        const notifications = await registration?.getNotifications()
        notifications?.forEach((notification) => notification.close())
        status.value = 'idle'
      } catch {
        status.value = 'error'
      }
    })
  }

  function sync() {
    const userId = auth.user?.id
    if (!userId || !settings.data) return Promise.resolve()
    if (!settings.data.notificationsEnabled) return disconnect(userId)
    return inOrder(() => subscribe(userId))
  }

  async function enableOnDevice() {
    if (!supported() || !settings.data?.notificationsEnabled) return
    status.value = 'working'
    try {
      // Start the permission prompt in the click handler, before awaiting network work.
      if (Notification.permission === 'default') await Notification.requestPermission()
      await sync()
    } catch {
      status.value = 'error'
    }
  }

  return { status, sendToken, sync, disconnect, enableOnDevice }
}
