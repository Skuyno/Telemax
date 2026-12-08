# API Gateway

Единая HTTP-точка входа Telemax. Gateway проверяет access JWT, извлекает `user_id` и проксирует запрос в Identity или Communication Service. Собственной базы данных и бизнес-данных у него нет.

## Структура

```text
app/
  main.py          создание FastAPI-приложения
  router.py        маршрутизация и HTTP-прокси
  dependencies.py проверка JWT
  config.py        адреса сервисов и настройки JWT
```

## Маршрутизация

| Пути | Сервис | Авторизация |
|---|---|---|
| `/auth/register`, `/auth/login`, `/auth/refresh` | Identity | публичные |
| `/me...`, `/users...`, `/password...` | Identity | access JWT |
| `/admin...` | Administration | access JWT |
| `/chats...` | Communication | access JWT |
| `/files...` | File Orchestrator | access JWT, кроме GET со `sig`+`exp` (см. ниже) |
| `/push...` | Notifications | access JWT, кроме `GET /push/vapid-public-key` (см. ниже) |

Первый сегмент пути определяет целевой сервис (`resolve_target` в `app/router.py`) — неизвестный сегмент отвечает `404`.

Для маршрутов, требующих авторизации, Gateway проверяет подпись, срок действия и `type=access` JWT, затем добавляет `X-User-Id`; `Authorization` вышестоящему сервису не передаётся. Downstream-сервисы доверяют этому заголовку и не должны быть доступны напрямую извне.

Два исключения, где `X-User-Id` не добавляется и JWT не требуется:
- `GET /files/{id}?sig=...&exp=...` — подписанная file-orchestrator ссылка (для `<video>`/`<audio> src`, который не может приложить заголовок); подпись проверяет сам file-orchestrator.
- `GET /push/vapid-public-key` — публичный VAPID-ключ, не привязан к пользователю.

Прокси поддерживает `GET`, `POST`, `PUT`, `PATCH`, `DELETE` и потоково передаёт тело запроса/ответа в обе стороны (не буферизует целиком — важно для больших файлов и `Range`-запросов к аудио/видео). Маршрут скрыт из OpenAPI, поэтому `/docs` Gateway не является общей документацией всех сервисов.

## Конфигурация

| Переменная | Обязательная | По умолчанию | Назначение |
|---|---:|---|---|
| `JWT_SECRET` | да | — | Секрет проверки JWT |
| `JWT_ALGORITHM` | нет | `HS256` | Допустимый алгоритм JWT |
| `IDENTITY_URL` | нет | `http://identity:8000` | Адрес Identity Service |
| `COMMUNICATION_URL` | нет | `http://communication:8000` | Адрес Communication Service |
| `FILE_ORCHESTRATOR_URL` | нет | `http://file-orchestrator:8000` | Адрес File Orchestrator Service |
| `ADMINISTRATION_URL` | нет | `http://administration:8000` | Адрес Administration Service |
| `NOTIFICATIONS_URL` | нет | `http://notifications:8000` | Адрес Notifications Service |

Пример находится в `.env.example`.

## Запуск и проверка

Для локальной разработки нужны Python 3.11+ и Poetry. Из каталога сервиса создайте `.env` на основе `.env.example`, затем выполните:

```text
poetry install --no-root
poetry run uvicorn app.main:app --reload
```

Активировать окружение вручную не требуется. Ruff пока устанавливается отдельно от Poetry и запускается командой `ruff check .`; в CI он устанавливается автоматически.

В составе системы Gateway запускается через `docker compose up --build` из каталога `deploy`. Наружу порт не публикуется — единственная точка входа снаружи это nginx (`/api/`), внутри compose-сети сервис доступен по `api-gateway:8000`.
