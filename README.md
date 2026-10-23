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

Текущий `ALLOWED_HOSTS` допускает `localhost` и `127.0.0.1`. Внешний домен,
HTTPS и настройки reverse proxy требуют отдельной конфигурации развертывания.
Не передавайте произвольный `X-Forwarded-For`: текущая политика throttling
не доверяет этому заголовку (`NUM_PROXIES=0`).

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
