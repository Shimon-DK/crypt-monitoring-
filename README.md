# Crypt Monitoring

Django/DRF API: `/api/v1/`. Swagger UI: `/api/v1/docs/`.
OpenAPI: `/api/v1/schema/` (JSON: `/api/v1/schema/?format=json`).

## Запуск Gunicorn в Linux

Используйте Python 3.12 и установите `requirements.txt` в виртуальное окружение.
Gunicorn запускается на Linux; для Windows используйте Linux-контейнер Docker.
Задайте окружение до запуска команд (секреты не помещайте в образ или Git):

- `DJANGO_SECRET_KEY`: случайный секрет приложения;
- `DJANGO_DEBUG=False`;
- `EXCHANGE_PROVIDER=coingecko` либо `coinmarketcap`;
- `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`;
- `DJANGO_THROTTLE_CACHE_URL`: общий Redis cache для всех workers, отдельная БД `/3`;
- `DJANGO_ANALYTICS_CACHE_URL`: отдельный cache alias `analytics`, БД `/4`;
- `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `CELERY_SNAPSHOT_LOCK_URL`:
  существующие адреса Celery, без изменения их назначения.

```sh
python -B manage.py collectstatic --noinput
gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --access-logfile - --logger-class config.gunicorn_logging.SafeAccessLogger --access-logformat '%(m)s %(U)s %(s)s %(B)s'
```

Выполняйте `collectstatic` после установки зависимостей и перед стартом workers.
Он не подключается к PostgreSQL или Redis. Каталог `staticfiles/` должен быть
доступен для записи сборщику статики и для чтения серверу. Он исключен из Git.
При `DEBUG=False` WhiteNoise использует `CompressedManifestStaticFilesStorage`:
имена файлов содержат хеш, доступны gzip и длительное кеширование. Middleware
расположен сразу после SecurityMiddleware. Swagger CSS/JS/favicon поставляются
через `drf-spectacular-sidecar` и обслуживаются локально, без CDN.

В репозитории есть `Dockerfile`: `docker build -t crypt-monitoring .`.
Он копирует только исходники и зависимости, использует пользователя `app`
и выполняет `collectstatic` при сборке с `DEBUG=False` и `--network=none`.
Временные несекретные значения нужны только для валидации настроек во время
сборки; они не сохраняются в окружении образа. Рабочие секреты, PostgreSQL,
Redis и внешние API для этого шага не нужны. Готовые manifest, хешированные
и сжатые файлы уже находятся в образе.

Передайте перечисленные выше настройки окружения при запуске. Например,
из уже настроенного окружения хоста (без значений секретов в команде):

```sh
docker run --rm -p 127.0.0.1:8000:8000 \
  --env DJANGO_SECRET_KEY --env DJANGO_DEBUG --env EXCHANGE_PROVIDER \
  --env POSTGRES_DB --env POSTGRES_USER --env POSTGRES_PASSWORD \
  --env POSTGRES_HOST --env POSTGRES_PORT --env DJANGO_THROTTLE_CACHE_URL \
  --env DJANGO_ANALYTICS_CACHE_URL \
  --env CELERY_BROKER_URL --env CELERY_RESULT_BACKEND \
  --env CELERY_SNAPSHOT_LOCK_URL crypt-monitoring
```

Штатный CMD запускает два Gunicorn workers с готовой статикой. Ручной
`collectstatic`, подмена CMD и writable volume для `staticfiles/` не требуются.
Access-log содержит метод, путь без query string, статус и размер ответа;
query string и Referer не записываются. `SafeAccessLogger` кодирует путь в
URL-форму: управляющие символы и пробелы записываются как `%XX`, поэтому
один запрос не может создать дополнительные строки или поля access-log.
Не перекрывайте этот каталог пустым volume: это скроет файлы из образа.
Миграции БД выполняются отдельным согласованным шагом развертывания.

По умолчанию `ALLOWED_HOSTS` допускает `localhost` и `127.0.0.1`.
`DJANGO_ALLOWED_HOSTS` переопределяет список: имена разделяются запятыми,
без схемы, порта и пути; допустимы `.example.com` и IPv6 в квадратных скобках.
Пустые элементы и `*` запрещены. `DJANGO_NUM_PROXIES` задаёт целое
неотрицательное число доверенных proxy; default `0` сохраняет прежнюю политику.
Внешний домен и HTTPS требуют отдельной конфигурации развертывания.

## Локальный стек Docker Compose

Нужны Docker Desktop с Linux engine и Docker Compose v2. Запуск рассчитан на
локальную разработку и проверку инфраструктуры, не на production deployment.
HTTP доступен только на `http://localhost/`, порт хоста 80 должен быть свободен.
PostgreSQL, Redis и Gunicorn не публикуют порты на хост. Redis доступен без
пароля только внутри сети проекта; другие контейнеры в этой сети считаются
доверенными. Для обращения worker к API провайдера нужен исходящий интернет.

В PowerShell из корня проекта:

```powershell
Copy-Item .env.docker.example .env.docker
```

Заполните `.env.docker` локально: разные случайные `DJANGO_SECRET_KEY` и
`POSTGRES_PASSWORD`, а также настоящий `COINMARKETCAP_API_KEY`. Пустые секреты
останавливают Compose до запуска. В существующем расписании Beat задан
`source="cmc"`, независимо от `EXCHANGE_PROVIDER`; расписание и интервал
1200 секунд не меняются. Запуск Beat будет выполнять реальные обращения
к CoinMarketCap и сохранять снимки в локальную БД.

Не используйте рабочий `.env` как файл Compose: `.env.docker` передаётся явно,
а адреса БД и Redis задаются внутри Compose через Docker DNS. Broker, results,
snapshot lock, default cache и analytics используют Redis DB 0, 1, 2, 3 и 4.
Файл `.env.docker` исключён из Git и build context. Не печатайте полный вывод
`docker compose config`, `docker inspect` или окружение с рабочими секретами;
для проверки конфигурации используйте `config --quiet`.

### Redis cache aliases

| Redis DB | Назначение | Настройка адреса |
|---|---|---|
| `/0` | Celery broker | `CELERY_BROKER_URL` |
| `/1` | Celery results | `CELERY_RESULT_BACKEND` |
| `/2` | Snapshot lock | `CELERY_SNAPSHOT_LOCK_URL` |
| `/3` | Django `default`: общий cache и throttling | `DJANGO_THROTTLE_CACHE_URL` |
| `/4` | Django `analytics`: аналитический cache | `DJANGO_ANALYTICS_CACHE_URL` |

Оба cache aliases используют `django-redis==7.0.0`. Без переопределения адреса
на хосте это `redis://127.0.0.1:6379/3` и `redis://127.0.0.1:6379/4`.
Compose передает адреса `redis://redis:6379/3` и `redis://redis:6379/4`
через Docker DNS всем Django-сервисам, включая migrate.

`default` сохраняет префикс `crypt-monitoring:api`, стандартную версию ключей
и pickle-сериализацию с высшим протоколом, как у встроенного Django RedisCache.
История throttling читается обоими backend без переименования ключей или очистки
DB `/3`. Общий Redis сохраняет квоты между двумя Gunicorn workers; лимит
анонимных запросов остается `5/min`. Ошибки `default` не игнорируются:
при отказе Redis запрос завершается ошибкой по действующей fail-closed политике.

`analytics` использует префикс `crypt-monitoring:analytics` и
`IGNORE_EXCEPTIONS=True` только для этого alias. При сетевом отказе чтение
возвращает cache miss, запись не останавливает вызывающий код. Эта настройка
относится к API cache backend, а не к прямым вызовам redis-py. Оба aliases имеют
`SOCKET_CONNECT_TIMEOUT=2` и `SOCKET_TIMEOUT=3` секунды.

Detail `GET /api/v1/snapshots/{id}/` использует `cache_page(3600)` только
на `SnapshotViewSet.retrieve`, alias `analytics` (DB `/4`). Прогретый анонимный
JSON-запрос не читает PostgreSQL, но проходит authentication, permissions и
throttling. В ключ входят URL, метод и `Vary`: Accept и внутренняя серверная
ревизия. Публичный JSON может использовать общий server cache для разных пользователей. Входящий `X-Crypt-Cache-Revision` всегда заменяется
значением из Redis до чтения page cache. Admin после commit меняет общую
ревизию аналитики и detail; старые страницы становятся недоступны новым запросам
и удаляются по TTL, без поиска или удаления ключей по шаблону. Rollback сохраняет
ревизию. Потеря состояния Redis создает новую ревизию, а ошибка его чтения
отключает запись page cache для запроса. При неуспешной инвалидации возможен
старый ответ до истечения TTL; уже начавшийся запрос может завершиться старым
ответом и при успешной инвалидации.

`Vary: Accept` устанавливается до сохранения ответа. Browsable API HTML содержит
пользователя и CSRF, поэтому получает `no-store` и формируется заново. Внешние
ответы detail имеют `Cache-Control: private, no-cache`: браузеры и прокси должны
повторно обратиться к серверу. Эта политика применяется после сохранения
серверной копии и не меняет ее TTL 3600 секунд. Список снимков не кешируется.

Карточка CRYPT-13 указывает Redis DB `/1` для Django cache. В текущей архитектуре
эта БД уже принадлежит Celery results. Согласованное расхождение: сохраняем
назначения `/0–2`, default cache в `/3`, analytics в `/4`; это также нужно явно
отразить в будущем PR. Рабочие ключи и данные при переходе не очищаются.

Изолированный runner создает собственные PostgreSQL и Redis без постоянных
volumes, проверяет владельца ресурсов и адреса обоих aliases. Тестовые `/3`
и `/4` находятся в этом временном Redis, а не в рабочем сервисе. Очистка cache
в тестах разрешена только после проверки адресов runner; `FLUSHALL` не нужен.

Обычный запуск — `make up`: образ собирается перед запуском сервисов.
Для отдельной сборки доступен `make build`. Makefile использует обычные команды
Docker Compose, без Bash и Unix-утилит. На Windows GNU Make нужно установить
отдельно; он не является обязательным. PowerShell-эквивалент запуска:

```powershell
function Invoke-Compose {
    & docker compose --env-file .env.docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Команда Docker Compose завершилась ошибкой' }
}

Invoke-Compose up -d --wait --build
```

Compose использует зависимости из `compose.yaml`: db/redis должны быть healthy,
migrate должен завершиться с кодом 0, beat ждёт worker, nginx ждёт web.
Завершившийся migrate снова запускается при следующем полном `make up`;
пересоздание контейнера для этого не обязательно. После изменения образа Compose
пересоздаёт соответствующие контейнеры с сохранением подключённых volumes.

При обычном повторном `up` уже работающие сервисы могут продолжать работу
во время миграций. Ошибка migrate блокирует новый запуск зависимых сервисов,
но не гарантирует остановку уже работающих потребителей. `make up` не является
гарантией безопасной production-миграции. Автоматического rollback БД нет.

Для явного обслуживания БД используйте отдельную команду `make migrate`.
Она останавливает nginx/beat/worker/web, проверяет готовность db/redis и
пересоздаёт только migrate, оставляя потребителей остановленными. После
проверки результата `make up` восстановит сервисы и снова запустит migrate.
Не запускайте параллельно два обновления одного Compose-проекта.
Миграции не выполняются при сборке образа или в worker. Перед миграциями
важной существующей БД сделайте backup; весь набор migrations не является
одной общей транзакцией.

| Действие | Make | PowerShell после определения Invoke-Compose |
|---|---|---|
| Сборка | `make build` | `Invoke-Compose build` |
| Запуск со сборкой | `make up` | `Invoke-Compose up -d --wait --build` |
| Состояние | `make ps` | `Invoke-Compose ps -a` |
| Логи | `make logs` | `Invoke-Compose logs --follow --tail=100` |
| Остановка с сохранением данных | `make down` | `Invoke-Compose down` |
| Полные изолированные тесты | `make test` | `.venv\Scripts\python.exe -B tools/run_isolated_tests.py tests -q --tb=short` |
| Ruff | `make lint` | `.venv\Scripts\python.exe -B tools/run_quality.py ruff check .` |
| Форматирование | `make format` | `.venv\Scripts\python.exe -B tools/run_quality.py ruff format .` |
| Проверка форматирования | `make format-check` | `.venv\Scripts\python.exe -B tools/run_quality.py ruff format --check .` |
| Все проверки качества | `make quality` | Ruff и проверка форматирования выше, затем `.venv\Scripts\python.exe -B tools/run_quality.py mypy .` |

Тесты и quality используют проектную `.venv` и `requirements-dev.txt`.
На Linux Makefile выбирает `.venv/bin/python`, на Windows —
`.venv/Scripts/python.exe`; активация окружения не нужна. `format` изменяет
файлы, а `format-check` и `quality` проверяют формат без записи. Каталог
`pytest-temp` исключён из области Ruff. Для одних только тестов/quality
`.env.docker` не требуется. Образы PostgreSQL/Redis для тестов подготовьте ниже.

### Данные, права и прокси

PostgreSQL 18 хранит данные в `postgres_data:/var/lib/postgresql`, стандартный
PGDATA — `/var/lib/postgresql/18/docker`. Redis использует AOF и `redis_data`.
Beat хранит расписание в `celerybeat_data:/var/lib/celery/celerybeat-schedule`;
возможные дополнительные файлы dbm остаются в том же volume. `down` сохраняет
эти volumes. Не удаляйте volumes для исправления ошибок запуска. Изменение
POSTGRES_USER/PASSWORD в env не меняет учётные данные уже созданной БД.
Смена имени Compose-проекта создаёт другой набор volumes, старые данные при
этом не удаляются. Named volume не заменяет backup; AOF не обеспечивает
выполнение Celery-задач ровно один раз.

Web, worker, beat и migrate работают как `app` (UID 10001), с read-only root
filesystem и временным `/tmp`. В образе каталог Beat принадлежит `app`;
новый named volume получает его права при первом монтировании. Root-entrypoint
и chown при запуске отсутствуют. Если старый Beat volume имеет другого
владельца, нужна отдельная согласованная процедура исправления прав.
Именованный контейнер Beat запрещает масштабирование через `--scale`;
не создавайте второй Beat через `run` или другой проект для той же БД.
При остановке worker получает до 60 секунд для завершения работы.

Nginx передаёт исходные Host (включая порт) и URI; входящие X-Forwarded-For
и X-Forwarded-Proto заменяет своими значениями. Compose задаёт
`DJANGO_NUM_PROXIES=1`. При запуске приложения без proxy default остаётся `0`.
Сохраняйте `localhost,127.0.0.1` в `DJANGO_ALLOWED_HOSTS`: внутренние healthchecks
также используют эти hosts. HTTPS не включён; заголовок клиента не может
сделать HTTP-запрос доверенным HTTPS-запросом. Статика остаётся у WhiteNoise;
пустого volume поверх staticfiles нет, Gunicorn CMD и SafeAccessLogger сохранены.
Access-log Nginx содержит только метод, путь без query, статус и размер в JSON.
Его стандартный error-log в этом server-блоке отключён, поскольку может
раскрывать исходный запрос; для диагностики используйте статусы и healthchecks.

### Готовность и диагностика

Проверка application-сервиса выполняет read-only SELECT 1, PING всех четырёх
Redis URL и проверку самого сервиса. Web проверяет HTTP Django Admin, worker
требует pong от своего узла, Beat проверяет PID, writable-каталог и наличие
файла расписания. Отсутствие БД или Redis не считается healthy.
Проверка Beat подтверждает процесс и зависимости, но не доказывает продвижение
цикла scheduler или успешное выполнение очередной задачи.

Nginx проверяет HTTP `/api/v1/snapshots/` через собственный прокси: этот запрос
обращается к PostgreSQL и throttling Redis. Интервал 30 секунд укладывается
в лимит 5/min. Ручные частые запросы из самого Nginx могут исчерпать эту же
квоту и временно дать unhealthy; это не повод отключать throttling.
Healthchecks периодические: изменение статуса не мгновенно. Compose не
перезапускает контейнер только из-за unhealthy и не выполняет миграции при
автоматическом restart процесса. Смотрите состояние каждого сервиса отдельно.

Для диагностики используйте `make ps`, `Invoke-Compose logs --tail=100 migrate`
и `Invoke-Compose exec -T nginx nginx -t`. Проверьте Docker Desktop Linux engine,
свободный порт 80, env-настройки и результат migrate. Проверка состояния web:
`Invoke-Compose exec -T web python -B manage.py check_runtime_health web`.
Не публикуйте логи без проверки на чувствительные данные внешних провайдеров.

## Безопасные проверки

Используйте Python 3.12. На Windows из корня проекта создайте `.venv`,
если её ещё нет, и установите тестовые зависимости:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

На Linux используйте `.venv/bin/python` вместо `.venv\Scripts\python.exe`.
Команды проверок ниже выполняйте из активированной `.venv` либо указывайте
полный путь к её Python.
Запустите Docker Desktop с Linux engine (на Linux — локальный Docker Engine).
Перед первым запуском runner загрузите оба сервисных образа:

```shell
docker pull postgres:18-alpine
docker pull redis:7-alpine
```

Runner использует `--pull=never` для этих сервисов: без подготовки образов
проверки не стартуют. Затем из корня проекта выполните:

```powershell
python -B tools/run_isolated_tests.py tests -q --tb=short
python -B tools/run_quality.py ruff check .
python -B tools/run_quality.py ruff format --check .
python -B tools/run_quality.py mypy .
```

Runner создает собственные временные PostgreSQL и Redis, отключает загрузку
рабочего `.env` и проверяет владельцев ресурсов.
Docker build выполняется обычной командой `docker build .` во временном
каталоге: в него копируются только разрешённые исходники, Dockerfile и
`.dockerignore`; секретные файлы для проверки создаются синтетически.
Отдельная сборка `COPY .` проверяет эффективный context после `.dockerignore`,
а проверка всех слоёв образа и метаданных исключает попадание этих файлов.
Полный набор включает `tests/test_production_serving.py`: сборку Linux-образа,
`collectstatic` при сборке с `DEBUG=False`, запуск штатного CMD свежего образа
без подмены команды и без ручной сборки статики, Gunicorn с двумя workers,
HTTP-запросы к API, Swagger, OpenAPI, Django Admin и статическим ресурсам.
Проверяются хеши, gzip, HEAD, ETag/304 и cache headers. Приложение использует
отдельные временные PostgreSQL и Redis в сети `--internal`; опубликованных портов
нет, HTTP выполняется через loopback внутри контейнера. Рабочие сервисы и
внешние API недоступны. Контейнер и образ удаляются после проверки с повторной
проверкой владельца; root filesystem read-only, tmpfs есть только для `/tmp`.
Миграции временной БД запускаются отдельно через `docker exec` до HTTP-проверок.
Для первой сборки нужны доступ к registry/PyPI/Debian и свободное место Docker;
это относится только к получению образа и зависимостей, не к сетевому доступу
работающего приложения. Базовые образы и кеш сборки Docker могут сохраняться.

Django `check` выполняется runner после тестов. Строгая проверка OpenAPI
(`spectacular --api-version v1 --validate --fail-on-warn`) входит в тесты.

## Проверка CRYPT-13

Аналитика использует Django Cache API, TTL 4200 и Redis WATCH для условной
публикации одного набора. Проверки гонок показали потерю обновления при обычном
set и при отдельной проверке rank перед set. Lua и staging-ключей нет.
Ключ DB /4 — `crypt-monitoring:analytics:1:v2:state`, тип string.
При обновлении сначала завершите все старые процессы приложения и текущие задачи,
затем запускайте все процессы новой версии. Смешанные версии не поддерживаются.
Новый namespace заполняется из PostgreSQL; старые ключи истекают сами.
Перенос Celery Results и очистка Redis не нужны. Переход на реальных данных
в рамках проверок не выполнялся.

Пример воспроизводимого RED (ожидается FAILED), затем GREEN без параметра мутации:

```powershell
.venv\Scripts\python.exe -B tools/run_isolated_tests.py tests/test_analytics_cache.py::test_http_miss_and_refresh_compete_without_old_overwrite -p test_support.cache_proofs --cache-proof=plain-publish -q
.venv\Scripts\python.exe -B tools/run_isolated_tests.py tests/test_analytics_cache.py::test_http_miss_and_refresh_compete_without_old_overwrite -q
```

### Latency

Исходный скрипт прежних измерений не найден. Новый benchmark:

```powershell
.venv\Scripts\python.exe -B tools/benchmark_cache.py
```

Он сравнивает исходники CRYPT-12 `542b4e19d103023cabdb4dc893ae7c2f8221fc02`
с рабочим деревом: одинаковые пакеты, 20 Snapshot по 500 CoinPrice, два workers,
20 прогревов и 500 измерений на endpoint. Baseline получает те же зависимости,
включая неиспользуемый django-redis, только во временной копии. HTTP без TLS/Nginx,
`perf_counter_ns` до полного тела; проверяются HTTP 200 и JSON. Перед запросом
вне измерения удаляется только квота loopback IP собственного Redis. SQL считается
отдельно через APIClient. p50/p95 — nearest rank, порядок current/baseline фиксирован;
локальный запуск без доверительных интервалов не гарантирует production latency.
PostgreSQL, Redis, сеть и образы принадлежат запуску, проверяются и очищаются helpers.

Фактический новый запуск окончательной версии (мс):

| Endpoint | Стратегия | CRYPT-12 p50/p95 | CRYPT-13 warm p50/p95 | SQL до/после |
|---|---|---:|---:|---:|
| /api/v1/analytics/market-stats/ | cache-aside + Celery, TTL 4200 | 12.869 / 15.681 | 1.417 / 2.790 | 2 / 0 |
| /api/v1/analytics/top-movers/ | cache-aside + Celery, TTL 4200 | 13.516 / 16.657 | 1.335 / 2.196 | 2 / 0 |
| /api/v1/analytics/volume-leaders/ | cache-aside + Celery, TTL 4200 | 13.627 / 16.766 | 1.458 / 2.758 | 2 / 0 |
| /api/v1/snapshots/{id}/ (id=20) | cache_page, TTL 3600 | 22.647 / 29.686 | 2.631 / 4.761 | 2 / 0 |
