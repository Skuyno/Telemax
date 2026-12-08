# Administration Service

Сервис управляет аккаунтами и предоставляет superuser API обслуживания сервера. Пользователи и роли хранятся в Identity; операции обновления и резервного копирования выполняет отдельный host runner. Собственной базы данных у Administration нет.

## Структура

```text
app/
  accounts/    схемы, бизнес-логика (проверка ролей) и HTTP-маршруты
  health/      liveness-проверка (без БД — проверять нечего)
  roles.py     константы ролей и MANAGEABLE_ROLES — копия identity/app/roles.py,
               держать в синхроне вручную (см. комментарий в файле)
  config.py    конфигурация из окружения
  main.py      сборка FastAPI-приложения
```

## HTTP API

Путь остаётся `/admin/accounts` — тем же, что раньше отдавала `identity` напрямую, чтобы контракт для фронтенда не менялся при переносе.

| Метод и путь | Назначение | Доступ |
|---|---|---|
| `POST /admin/accounts` | Создать admin- или user-аккаунт | admin/superuser |
| `DELETE /admin/accounts/{id}` | Удалить аккаунт | admin/superuser |
| `GET /admin/accounts` | Список аккаунтов (пагинация `limit`/`offset`) | admin/superuser |
| `GET /admin/accounts/username-available?username=...` | Проверка занятости логина в реальном времени | admin/superuser |
| `GET /health` | Liveness | внутренний |

Все маршруты ожидают заголовок `X-User-Id` от API Gateway (как и остальные сервисы). Роль вызывающего здесь не хранится — на каждый запрос она заново запрашивается у `identity` (`GET /internal/users/{id}`), чтобы решение всегда было по актуальным данным (роль могла смениться или аккаунт — быть удалён после выдачи токена).

## Роли

- **superuser** может создавать/удалять `admin`- и `user`-аккаунты.
- **admin** может создавать/удалять только `user`-аккаунты.
- **user** не имеет доступа ни к одному `/admin/...` маршруту (`403`).
- Роль `superuser` никогда не участвует как цель — её нельзя создать через `POST /admin/accounts` (схема `CreateAccountRequest.role` физически не пропускает такое значение) и нельзя удалить через `DELETE /admin/accounts/{id}` (identity сама отказывает на уровне `/internal/accounts`, независимо от того, что решила administration).
- Удалить самого себя через `DELETE /admin/accounts/{id}` нельзя — тоже проверяется дважды: и здесь (до похода к identity), и в самой identity.

Таблица правил — `app/roles.py` (`MANAGEABLE_ROLES`). Точная копия лежит в `identity/app/roles.py` с той же структурой — если правила меняются, обновлять оба файла.

## Взаимодействия

- **Identity Service** — источник правды по пользователям/ролям. Вызывается на каждый запрос сюда: `GET /internal/users/{id}` (роль вызывающего и — при удалении — роль цели), `POST/GET /internal/accounts`, `DELETE /internal/accounts/{id}?caller_id=...`.

## Конфигурация

| Переменная | Обязательная | По умолчанию | Назначение |
|---|---:|---|---|
| `IDENTITY_URL` | нет | `http://identity:8000` | Адрес Identity Service |

Пример находится в `.env.example`.

## Запуск и проверки

```text
poetry install --no-root
poetry run uvicorn app.main:app --reload
poetry run pytest -q
```

Нет базы данных — для тестов ничего поднимать не нужно, все вызовы к `identity` мокаются. Для отдельного запуска нужен доступный `Identity Service`. В составе системы используется `docker compose up --build` из каталога `deploy`.

Сервис доверяет заголовку `X-User-Id`, который выставляет API Gateway, поэтому его порт не должен публиковаться наружу.

## Обслуживание сервера

Опционально подключается host Maintenance Runner через Unix-сокет (`MAINTENANCE_SOCKET`). При отсутствии конфигурации maintenance API отвечает 503; остальные функции Administration работают самостоятельно. Подключение — [README runner](../maintenance/README.md).

Все запросы ниже требуют JWT через API Gateway и актуальную роль **superuser**. Роли `admin` и `user` получают 403. Префикс после Gateway: `/admin/maintenance` (через nginx — `/api/admin/maintenance`).

| Метод и путь | Назначение |
| --- | --- |
| `GET /releases` | `installed`, `latest`, `update_available`, `deployment` |
| `POST /operations` | Принять backup/update, вернуть 202 и запись операции |
| `GET /operations/latest` | Последняя операция или null |
| `GET /operations/{id}` | Состояние и этап операции |
| `GET /operations/{id}/logs` | Последние 500 структурированных событий |

Запрос установки:

```json
{"kind":"update","confirm_deployment":"telemax","release_id":123456,"expected_commit":"0123456789012345678901234567890123456789"}
```

Для установки берите `release_id = latest.id` и `expected_commit = latest.commit` из `GET /releases`; имя deployment пользователь подтверждает перед запуском. Для отдельной копии достаточно `{"kind":"backup","confirm_deployment":"telemax"}`. Произвольные параметры, пути, команды и восстановление данных через публичный API не принимаются.

Для фронтенда: проверять releases при открытии админки и затем периодически; latest кешируется исполнителем на 5 минут. `installed=null` означает ещё не учтённое runner развёртывание. После 202 сохранить `id` и опрашивать статус. `queued/running` — работа продолжается; `succeeded` — завершена; `failed/interrupted` — ошибка. `rolled_back=true` означает возврат прежнего состояния, а не успешное обновление. При `needs_repair` показать необходимость вмешательства оператора. Во время простоя nginx возвращает 503: сохранять id, повторять опрос после восстановления доступа. HTTP 409 означает занятую операцию/неподтверждённую предыдущую ошибку. Восстановление и подтверждение потери данных выполняет оператор через CLI.
