# Проверки качества

Используется Python 3.12 и окружение `.venv` в корне проекта.

```shell
python -m pip install -r requirements-dev.txt
python -m pip check
python -m pre_commit install
python -m ruff check .
python -m ruff format --check .
python -m mypy .
python -m pre_commit run --all-files
```

Перед установкой зависимостей можно проверить resolver:

```shell
python -m pip install --dry-run -r requirements-dev.txt
```

Хуки проверяют весь проект и не исправляют файлы автоматически.
`language: python` дает хукам управляемый Python из окружения pre-commit,
поэтому команда `python` в системном PATH и активация `.venv` не нужны.
Локальный служебный пакет устанавливается в кеше pre-commit, проект при этом
не устанавливается как пакет. Первое создание окружения может потребовать сеть.
`tools/run_quality.py` затем выбирает Python из проектной `.venv`, чтобы проверки
использовали проектные зависимости на Windows, macOS и Linux. Зависимости
должны быть заранее установлены в `.venv`; отдельные версии инструментов
в окружение хуков не устанавливаются.

Версии инструментов закреплены в `requirements-dev.txt`. DRF stubs 3.18.1
требуют django-stubs не ниже 6.1.0. Для совместимости их плагинов выбран
mypy 2.3.0. Поддержка Django 5.2 в django-stubs 6.1 частичная: при обновлении
инструментов необходимы полный mypy и регрессионные тесты. Requests и Redis
содержат собственные аннотации; дополнительные stubs для них не установлены.

Для mypy используется `config.typing_settings`: настройки проекта исполняются
с временным изолированным окружением и отключенной загрузкой `.env`.
Список приложений и настройки моделей повторно используются без копирования.
Рабочие PostgreSQL, Redis и внешние API для проверки типов не нужны.

Локальные исключения в коде поясняют несовпадения stubs: немодельные
сериализаторы GenericAPIView, поле `source`, возвращаемый `Decimal` у
`_PriceBoundaryField`. В негативных тестах отдельно отмечены намеренно
неверные аргументы. Каталоги тестов и миграций проверяются mypy и Ruff.

Для интеграционных проверок подготовьте `.venv` с зависимостями выше и
запустите локальный Docker Linux engine. Перед первым прогоном загрузите
образы: runner намеренно использует `--pull=never` для PostgreSQL и Redis.

Если `.venv` ещё нет, создайте её через `python -m venv .venv` (Python 3.12).
На Windows установите зависимости командой
`.venv\Scripts\python.exe -m pip install -r requirements-dev.txt`, на Linux —
`.venv/bin/python -m pip install -r requirements-dev.txt`.

```shell
docker pull postgres:18-alpine
docker pull redis:7-alpine
```

Интеграционные проверки запускаются из корня проекта только штатным runner
(с активированной `.venv` либо через `.venv\Scripts\python.exe` на Windows):

```shell
python -B tools/run_isolated_tests.py tests -q --tb=short
```

Нужен локальный Docker Linux engine и заранее подготовленные образы
`postgres:18-alpine`, `redis:7-alpine`. Runner создает собственные временные
сервисы, проверяет владельца ресурсов и удаляет их после выполнения.

Для API throttling используется общий Django RedisCache. Переменная
`DJANGO_THROTTLE_CACHE_URL` задается независимо от Celery; локальное значение
по умолчанию — `redis://127.0.0.1:6379/3`. В развертывании все API workers должны
использовать один URL выделенного cache. Префикс ключей — `crypt-monitoring:api`.
Runner подставляет собственный временный Redis DB 3 и проверяет его до тестов;
счетчики очищаются перед каждым тестом без отключения throttling.

Лимиты: 5/min для анонимов, 100/min для пользователей (включая staff),
1000/min для суперпользователей. Анонимный ключ использует `REMOTE_ADDR`.
При развертывании за доверенным reverse proxy необходимо согласовать
`NUM_PROXIES` и очистку входящего `X-Forwarded-For`; по умолчанию заголовок
не учитывается (`NUM_PROXIES=0`). Стандартные throttles DRF обновляют историю
неатомарно: общий cache объединяет счетчики workers, но при одновременных
запросах возможен небольшой выход за лимит.

Swagger UI доступен на `/api/v1/docs/`, OpenAPI — на `/api/v1/schema/` (YAML)
и `/api/v1/schema/?format=json` (JSON). JWT подключается в Authorize через `jwtAuth`:
вставьте access token без префикса Bearer. Авторизация не сохраняется после
перезагрузки страницы; примеры используют только вымышленные данные.
UI использует локальные ресурсы `drf-spectacular-sidecar`, без CDN; схема
генерируется локально. В Docker статика собирается при сборке образа и
обслуживается WhiteNoise.
Все API-адреса используют URLPathVersioning с единственной версией `v1`.
Старые адреса `/api/` возвращают 404 без перенаправлений. JWT выдается по
`/api/v1/token/`, обновляется по `/api/v1/token/refresh/`. Django `reverse()`
для API требует `kwargs={"version": "v1"}`; DRF `reverse(..., request=request)`
подставляет версию из запроса. Проверка схемы с
`--api-version v1 --validate --fail-on-warn` включена в изолированные тесты
и не обращается к внешним API.

Ошибки API возвращают `{"error": "message", "code": "error_code"}`.
Валидация сохраняет имена полей и вложенные пути внутри строки `error`;
общий код таких ошибок — `validation_error`. Коды watchlist, JWT и фоновых
задач сохраняются. Заголовки `WWW-Authenticate` и `Retry-After` не изменяются.
Неожиданные ошибки дают безопасный 500 с кодом `internal_server_error`,
без внутренних подробностей даже при DEBUG. Обработчик помечает транзакции
ATOMIC_REQUESTS для отката. Ошибки Django вне DRF также получают JSON только
для `/api/`; перенаправления со слешем и остальные страницы не изменяются.
Ошибки Swagger UI, схемы и Browsable API также возвращают JSON, независимо
от renderer успешного ответа; успешные ответы сохраняют прежний формат.
HTTP 200 с состоянием Celery FAILURE остается ответом о задаче с `detail` и `code`.

Списки snapshots и watchlist используют PageNumberPagination по 10 записей.
`/api/v1/coins/` использует CursorPagination по 10 записей: `next`, `previous`,
`results`, без `count`. Курсор хранит весь ключ `(snapshot.created_at, snapshot_id,
coin_price.id)` и применяет лексикографическую границу без OFFSET. Такой порядок
сохраняет хронологию и различает монеты с одинаковым временем даже в больших
группах. Ссылки сохраняют фильтры и `search`; изменения уже прочитанных строк
не сдвигают границу. Обновление самих полей сортировки между запросами не
предоставляет консистентный снимок всей истории.

Фильтры `symbol`, `min_price`, `max_price` применяет CoinPriceFilterSet.
Его форма повторно использует CoinPriceFilterSerializer для совместимых ошибок
и точности границ. SearchFilter ищет по symbol/name; OrderingFilter для snapshots
разрешает created_at и total_market_cap с ID для разрешения равенства.
Капитализация вычисляется ORM-аннотацией только при такой сортировке, без миграций.

Для отрицательной проверки pre-commit используйте отдельный временный
репозиторий с той же конфигурацией и зависимостями. Неиспользуемый импорт
проверяет Ruff; `value: int = "bad"` проверяет mypy. Команда
`git hook run pre-commit` должна вернуть ненулевой код. После исправления
она должна пройти. Эта команда не создает коммит и не меняет историю.
