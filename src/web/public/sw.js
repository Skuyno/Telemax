const appIcon = '/icons/telemax-192.png'
const chatIdPattern = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const pushByChat = new Map()
let session = null

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting())
})

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim())
})

self.addEventListener('message', (event) => {
  if (!event.source?.url || new URL(event.source.url).origin !== self.location.origin) return
  const { type, token, apiBase } = event.data ?? {}
  if (type !== 'auth-token') return
  session = typeof token === 'string' && typeof apiBase === 'string' ? { token, apiBase } : null
})

async function avatarIcon(path) {
  const current = session
  if (!current || typeof path !== 'string' ||
      !/^\/(?:users|chats)\/[0-9a-f-]+\/avatar(?:\?[^#]*)?$/i.test(path)) return appIcon

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 2500)
  try {
    const url = new URL(current.apiBase.replace(/\/$/, '') + path, self.location.origin)
    if (url.protocol !== 'https:' && url.origin !== self.location.origin) return appIcon
    const response = await fetch(url, {
      headers: { Authorization: `Bearer ${current.token}` },
      redirect: 'error',
      signal: controller.signal,
      cache: 'no-store',
    })
    if (!response.ok) return appIcon
    const blob = await response.blob()
    if (!/^image\/(?:png|jpeg|webp|gif)$/i.test(blob.type)) return appIcon

    // Service workers have FileReader but cannot create object URLs.
    let image = blob
    if (typeof OffscreenCanvas === 'function' && typeof createImageBitmap === 'function') {
      const bitmap = await createImageBitmap(blob)
      try {
        const canvas = new OffscreenCanvas(96, 96)
        const context = canvas.getContext('2d')
        const size = Math.min(bitmap.width, bitmap.height)
        context.drawImage(bitmap, (bitmap.width - size) / 2, (bitmap.height - size) / 2, size, size, 0, 0, 96, 96)
        image = await canvas.convertToBlob()
      } finally {
        bitmap.close()
      }
    }

    const icon = await new Promise((resolve, reject) => {
      const reader = new FileReader()
      reader.onload = () => resolve(reader.result)
      reader.onerror = reject
      reader.readAsDataURL(image)
    })
    return session === current ? icon : appIcon
  } catch {
    return appIcon
  } finally {
    clearTimeout(timer)
  }
}

async function showMessage(payload) {
  const tag = `chat:${payload.chat_id}`
  const [existing] = await self.registration.getNotifications({ tag })
  const messages = existing?.data?.messages ?? []
  if (messages.some((message) => message.id === payload.message_id)) return

  const incoming = {
    id: payload.message_id,
    sender: payload.sender_name || 'Телемакс',
    preview: payload.preview,
    createdAt: payload.created_at,
  }
  const maxLines = 5
  const sorted = [...messages, incoming].sort((a, b) => Date.parse(a.createdAt) - Date.parse(b.createdAt))
  const shown = sorted.slice(-maxLines)
  const total = (existing?.data?.total ?? messages.length) + 1
  const lines = shown.map((message) => `${message.sender}: ${message.preview}`)
  if (total > maxLines) lines.push(`…и ещё ${total - maxLines}`)

  const isGroup = payload.chat_type === 'group'
  const title = isGroup ? (payload.chat_title || 'Группа') : incoming.sender
  await self.registration.showNotification(title, {
    body: lines.join('\n'),
    tag,
    renotify: true,
    icon: await avatarIcon(isGroup ? payload.chat_avatar_url : payload.sender_avatar_url),
    data: { chatId: payload.chat_id, messages: shown, total },
  })
}

self.addEventListener('push', (event) => {
  let payload
  try {
    payload = event.data?.json()
  } catch {
    return
  }
  if (!chatIdPattern.test(payload?.chat_id) || typeof payload.preview !== 'string') return

  const previous = pushByChat.get(payload.chat_id) ?? Promise.resolve()
  const next = previous.catch(() => {}).then(() => showMessage(payload))
  pushByChat.set(payload.chat_id, next)
  event.waitUntil(next.finally(() => {
    if (pushByChat.get(payload.chat_id) === next) pushByChat.delete(payload.chat_id)
  }))
})

async function openChat(chatId) {
  const url = new URL('/', self.location.origin)
  url.searchParams.set('openChat', chatId)
  const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true })
  const appWindows = windows.filter((client) => {
    const page = new URL(client.url)
    return page.origin === self.location.origin &&
      ['/', '/settings', '/login', '/administration'].some((path) =>
        page.pathname === path || (path !== '/' && page.pathname.startsWith(path + '/')))
  })
  const existing = appWindows.find((client) => client.visibilityState === 'visible') ?? appWindows[0]
  if (existing) {
    try {
      await existing.focus()
      existing.postMessage({ type: 'open-chat', chatId })
      return
    } catch {
      // The window may have closed while being focused.
    }
  }
  await self.clients.openWindow(url.href)
}

self.addEventListener('notificationclick', (event) => {
  const chatId = event.notification.data?.chatId
  event.notification.close()
  if (chatIdPattern.test(chatId)) event.waitUntil(openChat(chatId))
})
