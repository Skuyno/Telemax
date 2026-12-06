# ТЗ для фронтенда: голосовые сообщения и push-уведомления

Бэкенд для обеих фич готов, протестирован и смержен в `artem` (см. `BACKLOG-artem.md`, запись от 2026-12-06, и README сервисов `communication`/`notifications`/`ws-gateway` — там подробности реализации и обоснование решений, если что-то непонятно "почему так").

Ниже — что нужно сделать на фронте (`src/web`), с точными путями эндпоинтов, схемами запросов/ответов и местами в существующем коде, которые это затрагивает.

---

## Часть 1. Голосовые сообщения

### Запись

Через `MediaRecorder` (`navigator.mediaDevices.getUserMedia({audio: true})` → `MediaRecorder`). Формат — что отдаёт браузер по умолчанию (обычно `audio/webm;codecs=opus` в Chrome/Firefox, `audio/mp4` в Safari) — бэк не валидирует content-type вложений вообще, так что формат на ваше усмотрение, специально подстраивать под Safari/другие браузеры не нужно.

Ограничение: **максимум 600 секунд (10 минут)** — это захардкожено на бэке (`_MAX_VOICE_DURATION_SECONDS` в `communication/app/chats/service.py`), сообщение длиннее сервер отклонит с `400`. Стоит ограничить запись на клиенте тем же лимитом, чтобы не ловить ошибку после уже законченной долгой записи.

### Отправка

1. Загрузить получившийся blob в file-orchestrator — **тем же способом, что и любое другое вложение** (ничего нового, тот же `useFiles().uploadFile` или как он у вас называется), получить `file_id`.
2. Отправить сообщение:

```http
POST /chats/{chat_id}/messages
{
  "body": "",
  "client_msg_id": "<uuid, как обычно>",
  "attachment_file_ids": ["<file_id>"],
  "kind": "voice",
  "voice_duration_seconds": 12
}
```

Требования бэка (иначе `400`):
- `attachment_file_ids` — **ровно один** элемент;
- `voice_duration_seconds` — обязателен, положительное целое, ≤ 600;
- `kind: "text"` (обычное сообщение) не должен содержать `voice_duration_seconds` вообще — не передавайте это поле, если это не голосовое сообщение.

### Что приходит в ответах/истории/WS-событиях

Поле `kind` у сообщения теперь может быть `"text"`, `"service"` (уже было) или `"voice"`. У голосового дополнительно заполнено `voice_duration_seconds` (у остальных — `null`). Это есть везде: `POST/GET .../messages`, `.../search`, `.../pinned`, `.../forward`, и в WS-событии `message.created` (поле `voice_duration_seconds`, как указатель — отсутствует в JSON у обычных сообщений).

### UI

- Нужен отдельный компонент для пузыря голосового сообщения (круглый плеер с waveform), отличный от уже существующего `AudioPlayer.vue` (это проигрыватель обычных аудио-вложений — файл с именем, которым поделился пользователь, не запись). Различать по `message.kind === 'voice'`, аналогично тому, как `Attachment.vue` сейчас различает `attachment.type.startsWith('audio/')`.
- Waveform бэк не считает и не хранит — это целиком на фронте, как и сейчас у `AudioPlayer.vue` (там уже есть код, который декодирует файл через Web Audio API и кэширует waveform по `file_id`, с фолбэком на простой прогресс-бар для файлов >25 МБ или ошибки декодирования — скорее всего, получится переиспользовать большую часть этой логики для нового компонента).
- Редактировать голосовое сообщение нельзя (бэк вернёт `400` на `PATCH` — нечего заменять, текста нет), в UI кнопку/пункт меню «Редактировать» для `kind === 'voice'` просто не показывать.
- Закрепление, пересылка, ответ на голосовое — работают как обычно, никаких исключений. При пересылке признак `kind`/`voice_duration_seconds` копируется автоматически, пересланная копия тоже рендерится как голосовое сообщение.

---

## Часть 2. Push-уведомления

Единый механизм на все платформы — Web Push (VAPID), без Firebase/нативных SDK. Работает через обычный `ServiceWorkerRegistration.pushManager` в браузере — то же самое что на десктопе (Windows/Linux/браузер), что на Android (в Chrome, в т.ч. если открыть как PWA — иконка на рабочий стол через "Добавить на главный экран"). Отдельного сервис-воркера/манифеста сейчас в проекте вообще нет — это с нуля.

### Эндпоинты

| Метод и путь | Назначение | Авторизация |
|---|---|---|
| `GET /push/vapid-public-key` | Публичный VAPID-ключ (base64url, 87 символов) | через API Gateway, но сам ключ не персональный |
| `POST /push/subscriptions` | Зарегистрировать/обновить подписку браузера | через API Gateway |
| `DELETE /push/subscriptions` | Удалить подписку по `endpoint` | через API Gateway |

### Подписка на push

```js
// 1. Получить публичный ключ
const { public_key } = await api('/push/vapid-public-key') // GET

// 2. base64url -> Uint8Array (стандартный хелпер, его обычно пишут руками)
function urlBase64ToUint8Array(base64) {
  const padding = '='.repeat((4 - (base64.length % 4)) % 4)
  const base64Safe = (base64 + padding).replace(/-/g, '+').replace(/_/g, '/')
  const raw = atob(base64Safe)
  return Uint8Array.from([...raw].map((c) => c.charCodeAt(0)))
}

// 3. Подписаться
const registration = await navigator.serviceWorker.ready
const subscription = await registration.pushManager.subscribe({
  userVisibleOnly: true,
  applicationServerKey: urlBase64ToUint8Array(public_key),
})

// 4. Отправить подписку на бэк — тело почти совпадает с subscription.toJSON()
await api('/push/subscriptions', {
  method: 'POST',
  body: {
    ...subscription.toJSON(), // {endpoint, keys: {p256dh, auth}, expirationTime}
    user_agent: navigator.userAgent,
  },
})
```

Повторная регистрация того же `endpoint` безопасна — бэк делает upsert, не плодит дубли. Рекомендация: вызывать шаги 3-4 при каждом старте приложения (если подписка уже есть и валидна, `pushManager.subscribe()` просто вернёт её же, расходов почти нет), а не только один раз — подписки иногда обновляются самим браузером.

Когда пользователь выключает уведомления (например, через `/settings`, там уже есть переключатель `notifications_enabled` в `identity`, `PATCH /me/settings` — он уже учитывается на бэке автоматически при решении слать ли push): дополнительно стоит вызвать `subscription.unsubscribe()` на клиенте и `DELETE /push/subscriptions` с `{endpoint}` — иначе браузер будет молча копить мёртвые подписки (хотя бэк и сам подчищает подписки, на которые push-сервис ответил `404`/`410`, это происходит только при реальной попытке отправить push, а не сразу).

### Сервис-воркер: обработка push

Payload, который реально придёт в `event.data`:

```json
{
  "message_id": "<uuid>",
  "chat_id": "<uuid>",
  "chat_type": "direct | group | notifications",
  "chat_title": "<строка или null — null для личных чатов>",
  "chat_avatar_url": "<строка или null>",
  "sender_id": "<uuid>",
  "sender_name": "<display_name или username>",
  "sender_avatar_url": "<строка или null>",
  "preview": "<текст превью>",
  "created_at": "<ISO-8601>"
}
```

`preview` уже посчитан на бэке: для голосового сообщения — фиксированная строка «🎤 Голосовое сообщение», иначе — текст (обрезан до 200 символов), и если есть вложения — к нему дописано слово «Файл» через запятую, по разу на каждое вложение (например: `"привет Файл, Файл"` для сообщения с 2 вложениями). Ничего пересчитывать не нужно, просто показать как есть.

Push **не шлётся**, если у вас уже открыто приложение с активным WS-соединением (бэк сам это проверяет через presence) — так что в большинстве случаев push придёт как раз когда вкладка закрыта/неактивна.

### Авторизованная загрузка аватарки в уведомлении

Важный нюанс: `chat_avatar_url`/`sender_avatar_url` — это защищённые эндпоинты (через API Gateway нужен `Authorization: Bearer <token>`). Декларативное поле `icon` у `showNotification()` НЕ умеет слать свои заголовки — браузер просто дёргает URL без токена и аватарка не загрузится. Поэтому:

1. Токен хранится не в `localStorage`, а в cookie `telemax_access_token` (см. `src/web/app/stores/auth.ts`, `tokenCookie()`). Сервис-воркер может прочитать cookie через Cookie Store API (`cookieStore.get('telemax_access_token')`) — но она поддерживается не везде (нет во Firefox на момент написания). Надёжнее: пусть основное приложение при логине/обновлении токена делает `navigator.serviceWorker.controller?.postMessage({type: 'auth-token', token})`, а сервис-воркер хранит токен в переменной модуля (переживает между событиями, пока воркер жив; если его перезапустило — просто не будет аватарки до следующего постмессаджа, не критично).
2. Перед `showNotification` скачать картинку вручную и превратить в blob-URL:

```js
async function fetchAvatarIcon(url, token) {
  if (!url || !token) return undefined
  try {
    const resp = await fetch(url, { headers: { Authorization: `Bearer ${token}` } })
    if (!resp.ok) return undefined
    const blob = await resp.blob()
    return URL.createObjectURL(blob)
  } catch {
    return undefined
  }
}
```

Используйте это только внутри `icon`, не как `data:`-URI — `showNotification` прекрасно принимает blob-URL.

### Группировка/наложение нескольких уведомлений одного чата

Это целиком на сервис-воркере — бэк просто шлёт один push на каждое новое сообщение, с одним и тем же `chat_id`. Чтобы несколько уведомлений от одного чата визуально "накладывались" (старое сверху, новое снизу), а не просто тупо заменяли друг друга или заваливали экран по отдельности:

```js
self.addEventListener('push', (event) => {
  event.waitUntil(handlePush(event))
})

async function handlePush(event) {
  const payload = event.data.json()
  const tag = `chat:${payload.chat_id}`

  // Если для этого чата уже есть несхлопнутое уведомление — достаём его
  // накопленный список сообщений и дописываем новое В КОНЕЦ (= внизу).
  const existing = await self.registration.getNotifications({ tag })
  const messages = existing[0]?.data?.messages ?? []
  messages.push({ sender_name: payload.sender_name, preview: payload.preview })

  const MAX_LINES = 5
  const shown = messages.slice(-MAX_LINES)
  const body = shown.map((m) => `${m.sender_name}: ${m.preview}`).join('\n')
    + (messages.length > MAX_LINES ? `\n…и ещё ${messages.length - MAX_LINES}` : '')

  const title = payload.chat_type === 'group' ? payload.chat_title : payload.sender_name
  const icon = await fetchAvatarIcon(
    payload.chat_type === 'group' ? payload.chat_avatar_url : payload.sender_avatar_url,
    cachedToken, // из postMessage, см. выше
  )

  await self.registration.showNotification(title, {
    body,
    tag,
    renotify: true, // важно: иначе браузер тихо подменит старое уведомление без нового "дзынь"
    icon,
    data: { chatId: payload.chat_id, messages },
  })
}
```

`renotify: true` обязателен — без него showNotification с тем же `tag` молча заменяет предыдущее уведомление без повторного оповещения (звук/вибрация), а тут нужно, чтобы каждое новое сообщение в пачке реально "звякнуло".

### Клик по уведомлению

**Важный нюанс:** в приложении сейчас нет отдельного URL-роута на чат — какой чат открыт, хранится в Pinia (`useChatStore().activeChatId`, см. `src/web/app/stores/chat.ts`), а не в адресной строке. Так что открыть конкретный чат простым `clients.openWindow('/chats/' + id)` не получится — такого пути не существует.

Рекомендуемая схема (нужно будет немного доработать `app.vue`/стор):

```js
self.addEventListener('notificationclick', (event) => {
  event.notification.close()
  const chatId = event.notification.data?.chatId
  event.waitUntil(focusOrOpen(chatId))
})

async function focusOrOpen(chatId) {
  const allClients = await clients.matchAll({ type: 'window', includeUncontrolled: true })
  const existing = allClients[0]
  if (existing) {
    existing.postMessage({ type: 'open-chat', chatId })
    return existing.focus()
  }
  // Приложения ещё нет — открываем с query-параметром, который основной код
  // должен подхватить при маунте (см. ниже) и сразу открыть нужный чат.
  return clients.openWindow(`/?openChat=${chatId}`)
}
```

На стороне приложения (`app.vue` или где удобнее) — две вещи, которых сейчас нет и которые нужно добавить:
1. Слушатель `navigator.serviceWorker.addEventListener('message', (e) => { if (e.data?.type === 'open-chat') chatStore.setActiveChat(e.data.chatId) })` — для случая, когда вкладка уже открыта.
2. При маунте — проверить `route.query.openChat`, если есть: `chatStore.setActiveChat(...)` и убрать параметр из URL (`router.replace({ query: {} })`) — для случая холодного открытия через `clients.openWindow`.

---

## Коротко, что нужно сделать

1. Компонент голосового сообщения (запись, отправка с `kind: "voice"` + `voice_duration_seconds`, пузырь-плеер с waveform, запрет редактирования).
2. Сервис-воркер (`public/sw.js` или через ваш бандл-инструмент) с обработчиками `push` и `notificationclick`, плюс регистрация воркера и подписка (`pushManager.subscribe`) где-то в UI (например, тумблер в настройках, аналогично `notifications_enabled`).
3. Передача access-токена в сервис-воркер через `postMessage` при логине/обновлении токена — нужна для авторизованной загрузки аватарок в уведомлении.
4. Небольшая доработка `app.vue`/`chat.ts`: слушатель `message` от сервис-воркера + обработка `?openChat=` в query при старте.

Если где-то решите сделать иначе (например, через `@vite-pwa/nuxt` вместо голого `sw.js`, или другой формат записи) — на бэк это не влияет, он работает с любым содержимым вложения и просто шлёт пуши по готовому списку подписок.
