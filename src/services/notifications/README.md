# Notifications Service

Web Push уведомления для Telemax — единый механизм (VAPID) на все платформы, т.к. сейчас у проекта только один клиент (Nuxt-веб), без нативных оболочек. Сервис хранит подписки браузеров/устройств, слушает `chat.message.created` в NATS и решает, нужно ли отправить push — и если да, отправляет его через стандартный Web Push API. Сообщений и чатов он не хранит — это задача **communication**.

## Структура

```text
app/
  push/
    models.py       PushSubscription, VapidKeyPair (своя БД)
    schemas.py       запрос/ответ регистрации подписки, публичный VAPID-ключ
    repository.py    доступ к данным (upsert по endpoint, поиск по user_id)
    vapid.py         генерация и кэширование пары VAPID-ключей (лениво, один раз)
    presence.py      только чтение presence ws-gateway из Redis (ключи user:*:online)
    dispatcher.py     решает, слать ли push, и шлёт его через pywebpush
    router.py         HTTP-маршруты (/push/...)
    service.py        бизнес-логика регистрации/отмены подписки
  health/      проверка PostgreSQL
  events.py    подключение к NATS JetStream и подписка на chat.message.created
  config.py    конфигурация из окружения
  database.py  SQLAlchemy engine и фабрика сессий
migrations/    миграции Alembic
tests/         тесты HTTP-маршрутов и диспетчера
```

## HTTP API

| Метод и путь | Назначение |
|---|---|
| `GET /push/vapid-public-key` | Публичный VAPID-ключ для `pushManager.subscribe()` |
| `POST /push/subscriptions` | Зарегистрировать (или обновить) подписку браузера |
| `DELETE /push/subscriptions` | Удалить подписку по `endpoint` |
| `GET /health/db` | Проверить подключение к БД |

Все маршруты, кроме `GET /push/vapid-public-key`, ожидают `X-User-Id` от API Gateway (он сам его не проверяет — публичный ключ не завязан на конкретного пользователя). Точные схемы — по `/docs`/`/openapi.json`.

`POST /push/subscriptions` принимает тело, почти один в один совпадающее с тем, что отдаёт `PushSubscription.toJSON()` в браузере: `{endpoint, keys: {p256dh, auth}, user_agent?}` — фронту не нужно ничего реструктурировать, только добавить `user_agent`. Повторная регистрация того же `endpoint` обновляет ключи на месте (upsert), не создаёт дубль — ключи у одной и той же подписки браузера иногда меняются сами (push-сервис может их ротировать).

## Когда и кому шлётся push

Триггер — `chat.message.created` из NATS (тот же стрим `CHATS`, что и у communication/file-orchestrator; этот сервис только подписывается на него, ничего в него не публикует). Для каждого получателя из `recipient_ids` (кроме самого отправителя) push отправляется, только если **все** условия выполнены:

1. Сообщение не служебное (`kind != "service"`) — закрепления и подобные системные события пуш не получают.
2. У получателя **нет** активного WebSocket-соединения прямо сейчас (проверяется read-only через Redis-ключи `user:<id>:online`, которые пишет **ws-gateway** — этот сервис их только читает). Если приложение уже открыто где-то — пуш избыточен, его не шлём. Это осознанное решение, а не побочный эффект.
3. У получателя не отключены уведомления глобально (`identity`, `GET /internal/users/{id}/settings` → `notifications_enabled`).
4. У получателя не замьючен именно этот чат (`communication`, `GET /internal/chats/{id}/settings/{user_id}` → `notifications_muted`).

Если ни одно условие не блокирует отправку — push уходит на **каждую** зарегистрированную подписку получателя (несколько устройств/браузеров — несколько пушей). Подписка, на которую push-сервис браузера ответил `404`/`410` (подписка протухла/отозвана), удаляется автоматически — это нормальный, ожидаемый случай, не ошибка.

### Что лежит в payload

```json
{
  "message_id": "<uuid>",
  "chat_id": "<uuid>",
  "chat_type": "direct | group | notifications",
  "chat_title": "<строка или null>",
  "chat_avatar_url": "<строка или null>",
  "sender_id": "<uuid>",
  "sender_name": "<display_name или username>",
  "sender_avatar_url": "<строка или null>",
  "preview": "<текст превью>",
  "created_at": "<ISO-8601>"
}
```

`preview` строится так: для `kind="voice"` — фиксированная строка «🎤 Голосовое сообщение» (без текста, у голосового сообщения его нет); иначе — текст сообщения (обрезанный до 200 символов), и если есть вложения — к нему через пробел дописывается слово «Файл», повторённое по разу на каждое вложение (`"текст Файл, Файл"` для двух вложений). Дальнейшее оформление самого уведомления (заголовок, иконка, группировка/наложение нескольких уведомлений одного чата, поведение по клику) — целиком на стороне фронта в service worker'е; этот payload — только сырые данные для этого.

`chat_title` — `null` для личных чатов (фронт сам резолвит отображаемое имя через `sender_name`), заполнено для групп.

## Хранение VAPID-ключей

В отличие от остальных сервисов, пара VAPID-ключей **не** приходит через `install_service`/`shared_secrets.yml` — это не случайный токен, а настоящая пара ECDSA-ключей, и `install_service`'s `generate_secret` не умеет их генерировать. Вместо этого сервис генерирует их сам при первом обращении (лениво — не при старте, а на первый вызов `GET /push/vapid-public-key` или первую отправку push) и сохраняет приватный ключ в собственной таблице `vapid_key_pair` (одна строка, `id=1`). Публичный ключ всегда вычисляется из приватного на лету — так пара физически не может рассинхронизироваться.

## Конфигурация

| Переменная | Обязательная | По умолчанию | Назначение |
|---|---:|---|---|
| `POSTGRES_USER` | да | — | Пользователь PostgreSQL |
| `POSTGRES_PASSWORD` | да | — | Пароль PostgreSQL |
| `POSTGRES_DB` | да | — | База данных сервиса |
| `POSTGRES_HOST` | нет | `db` | Адрес PostgreSQL |
| `POSTGRES_PORT` | нет | `5432` | Порт PostgreSQL |
| `IDENTITY_URL` | нет | `http://identity:8000` | Адрес Identity Service |
| `COMMUNICATION_URL` | нет | `http://communication:8000` | Адрес Communication Service |
| `REDIS_HOST` | нет | `redis` | Адрес Redis (presence ws-gateway, только чтение) |
| `REDIS_PORT` | нет | `6379` | Порт Redis |
| `NATS_PORT` | нет | `4222` | Порт NATS |
| `VAPID_SUBJECT` | нет | `mailto:admin@telemax.local` | Контакт, обязательный по спецификации VAPID (RFC 8292) — не секрет |
| `SQL_ECHO` | нет | `false` | Логировать SQL-запросы SQLAlchemy (со значениями параметров — только для локальной отладки) |

Пример находится в `.env.example`.

## Запуск и проверки

Для локальной разработки нужны Python 3.11+ и Poetry. Из каталога сервиса создайте `.env` на основе `.env.example`, затем выполните:

```text
poetry install --no-root
poetry run alembic upgrade head
poetry run uvicorn app.main:app --reload
poetry run pytest -q
```

Для отдельного запуска должны быть доступны PostgreSQL, NATS, Redis, Identity Service и Communication Service. В составе системы используется `docker compose up --build` из каталога `deploy`.

Тесты используют отдельную БД `test_telemax_notifications` на `localhost:5430`; адрес можно переопределить через `TEST_DATABASE_URL`. Identity/communication замоканы (поддельный httpx-клиент в `tests/conftest.py`), presence и `pywebpush.webpush` тоже — реальной сети или настоящего push-сервиса браузера тесты не касаются.
