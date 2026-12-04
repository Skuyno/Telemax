# Maintenance Runner

Исполнитель обслуживания на хосте, вне обновляемого Docker Compose-стека. Хранит состояния операций и журнал на диске, запускает отдельный фоновый процесс и не допускает параллельных операций одного развёртывания.

Реализованы `check`, `backup`, восстановление `restore` в отдельный стек и установка стабильного релиза через `update`. Управление доступно через CLI и superuser API Administration. `check` работает без Docker; операции с данными требуют Linux и доверенного оператора. Перед установкой конкретного релиза на рабочий сервер проверьте его на отдельном развёртывании.

## Установка и конфигурация

Для сервера нужны Linux и Python 3.11+. Пример установки в отдельное окружение:

```bash
python3 -m venv /opt/telemax-maintenance/venv
/opt/telemax-maintenance/venv/bin/pip install /srv/telemax/src/services/maintenance
```

В production пакет устанавливается обычным способом, **не editable**: код исполнителя копируется за пределы обновляемого checkout. Процесс не входит в Compose. Для `backup` нужны локальный Linux Docker Engine, Compose v2 с JSON-выводом конфигурации и GNU `du`; оператор должен иметь доступ к Docker и читать исходные каталоги volumes/bind mounts. Удалённые Docker endpoints не поддерживаются.

Подготовьте `/etc/telemax/maintenance.toml` по `maintenance.example.toml`. Пути должны быть абсолютными; `deployment` — фактическое существующее имя Compose-проекта, не новое имя. Конфигурация должна принадлежать доверенному оператору и быть недоступна для изменения другим пользователям. В ней нет паролей приложения.

`state_dir` — отдельный каталог вне репозитория, не его родитель и не корень диска. На Linux новые каталоги создаются с правами `0700`, файлы — `0600`; существующие открытые каталоги отвергаются, а не исправляются молча. На Windows поддержаны локальные тесты, но production-права каталогов проверяются только на POSIX.

Все вызывающие стороны (CLI, API, CI и будущая интеграция Install Service) должны использовать один конфиг и один `state_dir` этого развёртывания. Состояние привязывается к имени проекта и пути checkout: другой проект не может случайно использовать тот же каталог.

## Команды

После установки используйте `/opt/telemax-maintenance/venv/bin/telemax-maintenance`; ниже предполагается, что команда доступна через `PATH`:

```bash
# Запустить отдельный worker и сразу получить JSON с id операции.
telemax-maintenance --config /etc/telemax/maintenance.toml start check

# Выполнить проверку в текущем процессе — удобно для диагностики.
telemax-maintenance --config /etc/telemax/maintenance.toml run check

# Прочитать последнюю операцию или указать её UUID явно.
telemax-maintenance --config /etc/telemax/maintenance.toml status
telemax-maintenance --config /etc/telemax/maintenance.toml status <operation-id>
telemax-maintenance --config /etc/telemax/maintenance.toml logs <operation-id>
```

Успешный `start` означает **принятие**, не завершение операции. Итог проверяется через `status`. CLI также доступен как `python -m telemax_maintenance`.

Структура состояния:

```text
state_dir/
  deployment.json          идентичность развёртывания и версия формата
  deployment.lock          общий OS-lock; нельзя удалять для «разблокировки»
  worker.log               закрытый журнал ошибок запуска worker
  operations/
    <uuid>.json            статус, этап, timestamps, PID worker, ошибка
    <uuid>.jsonl           последовательный журнал этапов
  resources/
    <uuid>.json            сохранённый до остановки план возобновления сервисов
  restores/<uuid>/         отдельные восстановленные данные, compose.json и результат
```

Состояния: `queued` → `running` → `succeeded` / `failed` / `interrupted`. JSON заменяется атомарно, журнал дописывается с синхронизацией на диск. PID информационный: блокировка основана на OS-lock, а не на проверке существования процесса. Статус и журнал читаются без ожидания завершения операции.

## Прерывание и ручная проверка

Фоновый worker не наследует терминал CLI и продолжает работу после завершения запустившего процесса. Docker/du-процессы на Linux наследуют lock: если worker погиб, но команда ещё выполняется, `recover` остаётся заблокированным до её завершения. После освобождения lock запись может остаться `running`. Новая операция при этом **не запускается**, старая автоматически не повторяется.

```bash
# Только если активного worker уже нет: пометить незавершённые записи interrupted.
telemax-maintenance --config /etc/telemax/maintenance.toml recover

# После ручной проверки состояния сервера снять запрет на следующие операции.
telemax-maintenance --config /etc/telemax/maintenance.toml acknowledge <operation-id> --confirm-deployment telemax
```

`recover` не может вмешаться в работающий worker: ему нужна та же эксклюзивная блокировка. `acknowledge` требует точное имя вашего проекта (пример `telemax` замените своим), сохраняет исходный `failed`/`interrupted` и факт подтверждения. Эта команда **не восстанавливает приложение**, не повторяет операцию и не объявляет её успешной. Незавершённые, неподтверждённые или повреждённые записи блокируют новые операции.

## Резервное копирование

Для включения `backup` добавьте таблицу `[backup]` из `maintenance.example.toml`, указав **реальные** рабочие базы, полный список Compose-файлов и существующее имя проекта. Старые конфиги без этой таблицы по-прежнему работают с `check`; запуск бэкапа без неё отклоняется до создания операции.

Предположения v1: один локальный Compose-проект, один контейнер на сервис, PostgreSQL без опубликованных host-портов, без внешних писателей, только локальные volumes/bind mounts. Все сервисы выбранной конфигурации должны иметь контейнеры; one-off, отсутствующие, paused/restarting/unhealthy контейнеры, неучтённые рабочие базы и неподдерживаемые mounts запрещают начало копирования. При изменении состава сервисов список баз и `stateful_services` нужно проверить заново.

```bash
# ВНИМАНИЕ: приложение станет недоступно на время снимка и проверки.
telemax-maintenance --config /etc/telemax/maintenance.toml start backup
telemax-maintenance --config /etc/telemax/maintenance.toml status <operation-id>

# Проверить только целостность уже завершённого комплекта, без Docker/restore.
telemax-maintenance --config /etc/telemax/maintenance.toml verify-backup <backup-id>
```

Порядок работы:

1. Проверяется соответствие проекта, Compose-файлов, контейнеров и рабочих баз. Для бюджета места учитываются образы, rootfs, каталоги хранилищ и размеры БД с запасом 20% плюс `minimum_free_bytes`.
2. В закрытый каталог `<uuid>.partial` сохраняются реальные образы по image ID — до простоя приложения.
3. На диск записывается список контейнеров для возобновления; затем останавливаются входные точки, пишущие сервисы, обработчики и хранилища. PostgreSQL остаётся запущенным. Ранее остановленные контейнеры не запускаются.
4. Проверяется отсутствие оставшихся клиентских соединений PostgreSQL; бюджет места пересчитывается после остановки писателей.
5. Создаются `pg_dump --format=custom` для выбранных рабочих БД и `pg_dumpall --globals-only --no-tablespaces` для ролей. Каждый дамп полностью читается `pg_restore --file=/dev/null` внутри того же PostgreSQL-контейнера: SQL **не исполняется** и целевая БД не создаётся. Это проверка чтения, не тестовое восстановление. Форматы описаны в [документации PostgreSQL](https://www.postgresql.org/docs/17/app-pgdump.html).
6. Снимаются холодные архивы подключённых хранилищ. Работающий каталог PGDATA целиком **не копируется**, данные покрываются логическими дампами; дополнительные writable mounts PostgreSQL вне PGDATA запрещены. Отдельно сохраняются обнаруженные `postgresql.conf`, `pg_hba.conf`, `pg_ident.conf` и включённые файлы конфигурации/правил. Экспорт rootfs `nats`/`seaweedfs` сохраняет метаданные/JetStream и в случае хранения в слое контейнера. [Docker export не включает содержимое volumes](https://docs.docker.com/reference/cli/docker/container/export/), поэтому оба вида архива обязательны.
7. Сохраняются приватные runtime-конфигурации (включая фактические ENV), исходные Compose-файлы, env-файлы, конфигурация runner и дополнительные указанные файлы. Сертификаты/ключи в mounts включаются в архивы mounts. Symlink env-файла сохраняется как содержимое его цели.
8. Проверяются структуры tar, контрольные суммы SHA-256 и полный список артефактов; записывается `COMPLETE.json`, каталог атомарно переименовывается в `<uuid>`. После этого возобновляются только первоначально работавшие контейнеры по старым ID, в порядке зависимостей, без `compose up`, пересборки или запуска миграций нового образа.

Комплект содержит `images.tar`, `postgres/*.dump`, `postgres/roles.sql`, `volumes/*.tar`, `rootfs/*.tar`, `configuration/*`, `manifest.json`, `COMPLETE.json`. Манифест хранит пути и назначение mounts, image ID, первоначально работавшие контейнеры и контрольные суммы. `checkout_version` — версия исходников, **не доказательство версии уже запущенных образов**. `restore_tested=false` означает, что восстановление ещё не проверено.

Копии полные, без автоматического удаления старых или незавершённых комплектов. Место нужно контролировать оператору. `minimum_free_bytes` — дополнительный запас к оценке, не гарантия против заполнения диска посторонним процессом. Копия содержит пароли, хеши ролей и приватные TLS-ключи: файлы создаются с `0600`, каталоги с `0700`. Шифрование/облачная отправка не реализованы; переносите копии вне сервера только через защищённый канал и храните с ограниченным доступом. Контрольные суммы обнаруживают повреждение, но не заменяют доверие к источнику копии.

### Ошибка или прерывание бэкапа

Обычная ошибка снимка после полной остановки писателей вызывает попытку возобновить первоначальные сервисы. Неполная/сомнительная остановка, таймаут и прерывание требуют ручной проверки. Неудачная копия остаётся `.partial` и не принимается `verify-backup`. Если комплект уже готов, но сервис не запустился, статус операции — `failed`, `backup_id` сохраняется, а `needs_resume=true` запрещает простое подтверждение ошибки.

```bash
# Если worker погиб, сначала установить факт прерывания, не повторяя бэкап.
telemax-maintenance --config /etc/telemax/maintenance.toml recover

# После проверки, что старые Docker-команды завершились: возобновить старые сервисы.
telemax-maintenance --config /etc/telemax/maintenance.toml resume-services <operation-id> --confirm-deployment telemax

# Только после проверки результата разрешить следующие операции.
telemax-maintenance --config /etc/telemax/maintenance.toml acknowledge <operation-id> --confirm-deployment telemax
```

`resume-services` не восстанавливает данные и не повторяет снимок. Он проверяет проект, исходные контейнеры и image ID; если контейнеры удалены/заменены, автоматический запуск запрещается. Исходный `failed`/`interrupted` не превращается в `succeeded`.

Для отдельного `backup` nginx останавливается. Во время `update` его публичные порты занимает временный nginx с ответом 503 и сохранёнными TLS-настройками. Внешние задания записи (включая cron/certbot), установщик и ручные Docker-команды должны быть остановлены на время обслуживания: они не используют lock runner. Redis presence и активные WebSocket-соединения восстановлением не обещаются.

Коды CLI: `0` — принятие/успех/чтение статуса, `1` — ошибка, `2` — неверные аргументы, `3` — занято, `4` — требуется ручная проверка, `5` — операция пока не реализована.

## Восстановление в отдельный стек

На Linux от `root`, с тем же конфигом источника и доверенной полной копией:

```bash
telemax-maintenance --config /etc/telemax/maintenance.toml run restore \
  --backup-id <backup-id> --confirm-deployment telemax
```

Доступен и фоновый `start restore` с теми же параметрами. В статусе появится `restore_project=tmrestore-<uuid-без-дефисов>`. Имя генерируется исполнителем; существующий проект не перезаписывается. Данные размещаются в `state_dir/restores/<operation-id>/`, исходные контейнеры, mounts и конфиги не меняются. Проверяются контрольные суммы и место для распаковки и образов. Копия исполняет SQL и содержит образы: SHA-256 не делает неизвестный источник доверенным.

Загружаются сохранённые образы, для NATS/SeaweedFS импортируются сохранённые rootfs, mounts получают новые приватные пути с прежним совместным использованием. Импортированные rootfs получают уникальные теги `telemax-restore/*:snapshot`, чтобы их не удалил prune неиспользуемых образов без тегов. Оригинальные порты, внешние сети, `container_name`, build, hooks, привилегии и автоматический restart не переносятся. Сеть нового проекта — `internal`. Конфигурация приложения берётся из сохранённых runtime-параметров, `$` экранируются от подстановки Compose; отдельные исходные конфиги остаются в `configuration/`. Загрузка образов изменяет локальный Docker image cache.

Стартует **только новый PostgreSQL**: перед SQL исполнитель ждёт рабочий TCP-сервер на loopback, чтобы не принять временный Unix-сокет initdb за завершённую инициализацию. В пустой PGDATA восстанавливаются роли и рабочие БД с остановкой при первой SQL-ошибке. Установочные initdb-скрипты повторно не исполняются. Затем возвращаются сохранённые PostgreSQL-конфиги и проверяется повторный запуск БД. Поддержаны конфиги внутри PGDATA и один явный writable mount PGDATA; другие размещения отвергаются. Восстановленный PostgreSQL в конце останавливается. Остальные приложения команда не запускает.

`succeeded` и файл `COMPLETE.json` в каталоге восстановления означают, что данные восстановлены, БД проверены, целевой стек остановлен. Это **не проверка входа, истории, вложений и аватарок через API**. Копия остаётся неизменной с `restore_tested=false`. После проверки результата оператор может отдельно запустить восстановленный стек без внешних портов:

```bash
docker compose --project-name <restore-project> \
  --file <state-dir>/restores/<operation-id>/compose.json \
  up -d --no-build --pull never --wait
```

При ошибке целевой стек останавливается, данные остаются для анализа; автоматического повтора и удаления нет. Если worker погиб или команда зависла, `needs_cleanup=true` запрещает подтверждение ошибки. После `recover` и проверки Docker:

```bash
telemax-maintenance --config /etc/telemax/maintenance.toml stop-restore \
  <operation-id> --confirm-deployment <restore-project>
telemax-maintenance --config /etc/telemax/maintenance.toml acknowledge \
  <operation-id> --confirm-deployment telemax
```

`stop-restore` проверяет и имя проекта, и метку владельца операции. Он не возобновляет частично восстановленные данные. После ручного запуска/проверки оператор сам останавливает тестовый стек. Нельзя удалять `state_dir/restores/<uuid>` при существующих контейнерах: это их рабочие mounts.

## Установка новой версии

Добавьте `[update]` из `maintenance.example.toml` в операторский конфиг. Нужны root, Git, Docker Compose и свободное место для новых образов, исходников и полной копии. Релиз должен быть опубликован как stable `vMAJOR.MINOR.PATCH` или `MAJOR.MINOR.PATCH`, а его `VERSION` — совпадать с номером. Инфраструктурные образы остаются на текущих image ID. Приложения должны иметь healthcheck или настроенную loopback HTTP-пробу; все внешние порты публикует только nginx, сеть — собственный bridge проекта.

```bash
telemax-maintenance --config /etc/telemax/maintenance.toml releases
telemax-maintenance --config /etc/telemax/maintenance.toml start update \
  --release-id 123456 --expected-commit <40-char-sha> --confirm-deployment telemax
telemax-maintenance --config /etc/telemax/maintenance.toml status <operation-id>
```

`releases` возвращает установленную и последнюю опубликованную версии. До первой управляемой установки `installed=null`: checkout `VERSION` не выдаётся за доказанную установленную версию. В сервере проверка latest кешируется на пять минут; при запуске релиз повторно разрешается в точный commit SHA. Для лимитов GitHub можно задать host-процессу `GITHUB_TOKEN` с чтением Contents; он не передаётся через API.

Для страницы обслуживания используются только `listen`, `server_name` и SSL-директивы из стандартного `/etc/nginx/conf.d/default.conf`. Proxy/rewrite/error_page и другие конфиги в неё не попадают. Сгенерированная конфигурация проверяется `nginx -t` до остановки приложения. Внешние include с определениями server требуют ручной настройки перед переходом на managed update.

Порядок операции:

1. Скачать выбранный commit в приватный каталог, скопировать серверные конфиги и собрать приложения, пока старая версия работает. В build labels фиксируется commit SHA.
2. Остановить входящие запросы и запустить временный nginx с 503/Retry-After на прежних портах и с прежними сертификатами. Остановить писателей, создать и проверить полный бэкап.
3. Запустить прежние контейнеры инфраструктуры и новые приложения в порядке зависимостей. Штатные entrypoint выполняют Alembic-миграции. Проверить healthchecks/HTTP-пробы; внешний nginx ещё закрыт.
4. Открыть новый nginx и только после его проверки записать `installed.json`. Активный Compose-план с закреплёнными image ID хранится в `state_dir/deployments/<uuid>/runtime.json`; следующие backup/update используют его. Рабочий checkout не переключается.

При обычной ошибке до открытия доступа автоматически возвращается полный снимок: базы, роли, mounts и rootfs stateful-сервисов. Возврат одних старых контейнеров после миграций не считается откатом. Операция остаётся `failed`, с `rolled_back=true`; после проверки оператор выполняет `acknowledge`.

Прерывание/тайм-аут не запускают восстановление повторно. `needs_repair=true` блокирует новые работы и подтверждение ошибки. После `recover`:

```bash
# До открытия доступа: вернуть прежнее состояние.
telemax-maintenance --config /etc/telemax/maintenance.toml repair-update \
  <operation-id> --confirm-deployment telemax

# Если доступ уже мог быть открыт: явно разрешить потерю новых данных.
telemax-maintenance --config /etc/telemax/maintenance.toml repair-update \
  <operation-id> --confirm-deployment telemax --allow-data-loss

# Или повторно проверить и принять новую версию, сохраняя её данные.
telemax-maintenance --config /etc/telemax/maintenance.toml repair-update \
  <operation-id> --confirm-deployment telemax --keep-current
```

`--keep-current` разрешён только если восстановление старых данных ещё не начиналось. Граница `writes_reopened` записывается **до** запроса запуска публичного nginx: неоднозначный сбой не может привести к автоматическому удалению уже принятых сообщений. Пока восстановление не завершено, журнал и служебные файлы сохраняются; автоматического удаления копий/образов нет. Не удаляйте активные `deployments`, `installed.json` и образы `telemax-before/*`, `telemax-release/*`, `telemax-rollback/*` без проверки ссылок и политики хранения.

## Подключение админки

Установите пакет обычным способом в `/opt/telemax-maintenance/venv` и [systemd unit](../../../deploy/telemax-maintenance.service). Запустите `systemctl enable --now telemax-maintenance`. Он обслуживает только Unix-сокет `state_dir/control/maintenance.sock` (0660); после аварии удаляет только свой неактивный socket. Фоновые операции переживают перезапуск control-сервера и не переигрываются автоматически.

Добавьте [maintenance.compose.yml](../../../deploy/maintenance.compose.yml) последним override при первом ручном подключении. `MAINTENANCE_CONTROL_DIR` должен указывать на `<state_dir>/control`; полный `state_dir` и Docker socket в Administration не монтируются. Добавьте этот override в `backup.compose_files` в том же порядке, что при запуске. Пакет runner обновляется оператором отдельно от Compose-приложения.

Administration публикует `/admin/maintenance/releases`, `/operations`, `/operations/latest`, `/operations/{uuid}` и `/operations/{uuid}/logs`; все требуют `superuser`. Контракт для фронтенда — в [README Administration](../administration/README.md). Во время простоя публичный API отвечает 503: интерфейс сохраняет id операции и продолжает опрос после восстановления доступа.

## Ограничения интеграции

- HTTP API Administration проверяет `superuser` для каждого запроса. CLI и host control socket доступны доверенным операторам ОС. Install Service пока не вызывает runner.
- Job `deploy` запускается вручную через GitHub Actions `workflow_dispatch` с id релиза, подтверждённым commit SHA и именем проекта. Он вызывает установленный host runner через `sudo -n`, с теми же config/state/lock. CI-пользователю требуется разрешение sudo на этот фиксированный вызов. Автоматическая пересборка после merge и глобальный prune убраны.
- Новые операции добавляются фиксированными Python-обработчиками в `runner.py`, а не пользовательскими shell-командами. В журнал нельзя передавать секреты или сырой вывод будущих subprocess; сообщения исключений намеренно не сохраняются.
- Обновляется код приложений при совместимом расположении Dockerfile и прежней топологии Compose. Изменение списка сервисов, mount points, env-схемы и инфраструктуры требует отдельной ручной миграции. Границы v1 — в [deploy/MAINTENANCE.md](../../../deploy/MAINTENANCE.md).

## Проверки

Из каталога этого пакета:

```text
poetry install
poetry run pytest -q
poetry run python -m telemax_maintenance --help
```

Python runtime-зависимостей нет. Обычные тесты используют временные каталоги, дочерние процессы, реальные tar/JSON-файлы и замоканный Docker. Проверяются блокировки, прерывания, конфигурация, контрольные суммы, изоляция восстановления и ошибки на этапах копирования/восстановления. POSIX-права/наследование flock проверяются на Linux.

Отдельный opt-in тест `tests/integration/test_roundtrip.py` выполняет реальный цикл с PostgreSQL, NATS JetStream и SeaweedFS: три БД с контрольными пользователем/сообщением/файлом, роли, вложение через filer API, TLS-symlink и сообщение JetStream. После бэкапа источник меняется, а восстановленная копия должна содержать прежние данные.

Вариант `backend-api` использует реальные Identity, Communication, File Orchestrator и API Gateway: регистрация двух пользователей, вход, чат, сообщение с вложением и аватарка. После бэкапа исходное сообщение редактируется, аватарка удаляется; восстановленный стек должен вернуть прежнее сообщение, вложение и аватарку через Gateway с новым входом пользователя. Это проверка backend API; UI, nginx/TLS, WebSocket и переключение production в неё не входят.

На отдельном Linux-хосте: установите пакет и pytest, задайте `TELEMAX_DOCKER_TESTS=1` и `TELEMAX_TEST_ROOT` (приватный каталог вне checkout), запустите тест от root. Каталог должен быть виден Docker daemon по тому же абсолютному пути. Тест создаёт только новые проекты `tmtest-*`/`tmrestore-*`, не публикует порты и удаляет только свои контейнеры/сети. Данные и копии остаются в тестовом каталоге для анализа; образы — в Docker cache. В Docker Desktop используйте [тестовый Linux-образ](tests/integration/Dockerfile) и отдельный volume, смонтированный в runner по его Docker Mountpoint. Не передавайте конфиг production.

Для `backend-api` дополнительно задайте `TELEMAX_APP_TESTS=1` и заранее соберите четыре образа из текущего checkout:

```bash
for service in identity communication file-orchestrator api-gateway; do
  docker build -t "telemax-maintenance-probe/$service:local" "src/services/$service"
done
```

Оба варианта запускаются в CI job `test-maintenance-docker` на отдельном GitHub-hosted Linux runner. Обычный `pytest` пропускает Docker-тесты без opt-in переменных.

`test_update_roundtrip.py` проверяет две последовательные установки с серверным `.env`, возврат базы и файлов после ошибки миграции, запрет автоотката после открытия доступа и ручное принятие новой версии без потери данных. Источник релиза подменяется локальным Git-репозиторием с реальным commit SHA; Docker-сборка, миграции, бэкап, 503 и восстановление выполняются реально. `test_ingress_tls.py` проверяет HTTP/HTTPS 503 с временным self-signed сертификатом и нестандартным error_page исходного nginx. Публичные тестовые порты привязаны к loopback. Конкретный опубликованный релиз и рабочий сервер эти тесты не обновляют.
