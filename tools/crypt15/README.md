# CRYPT-15. Исходная нагрузка PostgreSQL

## Допуск стенда

Coordinator запускает проверенную копию на Linux в одноразовой внутренней сети с PostgreSQL 18 и Redis. Контейнер приложения не получает host mounts, Docker socket или доступ к внешней сети. В образе приложения нужны зависимости из проекта, `psql`, `pg_dump` и `pg_restore` совместимой версии. Имена внутренних хостов начинаются с `crypt15-`, имена БД с `crypt15_`. Только один процесс может использовать каждую БД стенда для записи.

Перед запуском проверьте принадлежность контейнеров, сети и конкретной БД. Настройте `shared_preload_libraries=pg_stat_statements` на выделенном PostgreSQL. В БД источника выполните `CREATE EXTENSION pg_stat_statements`. Техническая роль прогона должна иметь права на миграции, seed, dump, точечный сброс статистики `pg_stat_statements_reset(0::oid, dbid, 0::bigint)` и `SET` параметра `pg_stat_statements.track`. Сборщик отключает статистику в управляющем соединении и соединениях `pg_dump`. HTTP-соединения продолжают учитываться. Не предоставляйте эти права в общей БД.

Передайте через окружение контейнера `POSTGRES_DB`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `DJANGO_SECRET_KEY`, `DJANGO_DEBUG=False`, `EXCHANGE_PROVIDER=coingecko`, `DJANGO_THROTTLE_CACHE_URL` (внутренний Redis, DB 3), `DJANGO_ANALYTICS_CACHE_URL` (тот же Redis, DB 4). Worker и планировщик Celery не запускаются. Подготовьте случайный 64-символьный hex `CRYPT15_OWNER_TOKEN` и пароль синтетического пользователя `CRYPT15_BENCH_PASSWORD`. Значения не передавать в аргументах процессов, не включать в отчёт и артефакты. Отключите трассировку команд.

В источнике владелец создаёт маркер в отдельной схеме с именем конкретной БД в записи. `owner_sha256` — SHA256 ASCII-строки из `CRYPT15_OWNER_TOKEN`. Значение хеша подставляется в скрипт владельцем. Таблица и схема должны принадлежать роли прогона либо она должна иметь доступ на чтение.

```sql
CREATE SCHEMA crypt15_guard;
CREATE TABLE crypt15_guard.ownership (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    database_name text NOT NULL,
    owner_sha256 text NOT NULL,
    mode text NOT NULL CHECK (mode IN ('source', 'clone'))
);
INSERT INTO crypt15_guard.ownership (database_name, owner_sha256, mode)
VALUES (current_database(), '<owner_sha256>', 'source');
```

## Seed и HTTP

Из корня проверенной копии выполнить:

```sh
export DJANGO_SETTINGS_MODULE=tools.crypt15.settings
python -B manage.py migrate --noinput
python -B manage.py seed_crypt15
python -B -m tools.crypt15.capture --out /tmp/crypt15-artifacts
```

Seed выполняет одну транзакцию и отклоняет повтор. Capture использует реальный HTTP на loopback контейнера, получает JWT штатным маршрутом, проверяет HTTP-статусы и SQL холодных ответов. Штатный throttle остаётся включён. При 429 сохраните результат как сбой прогона и используйте свежий экземпляр стенда для нового запуска. Для сортировки измеряется API снимков по капитализации, а история монет проверяет штатный порядок курсора на первой и следующей страницах.

`http-sql.json` содержит HTTP-метки, статусы и SQL с отдельными bindings. `application-sql.json` выделяет запросы к таблицам приложения. SQL логина не сохраняется. `pg-stat-statements-top10.json` содержит десять полных строк PostgreSQL для текущей БД в порядке `mean_exec_time DESC, queryid`. Поле `total_exec_time` сохраняется в каждой строке. `top-movers.json` и `volume-leaders.json` — тела HTTP-ответов без преобразований. Четыре бинарных дампа предназначены только для временных клонов внутри стенда. Дампы содержат синтетические данные и хеш пароля. В `source-state.json` записаны состояния последовательностей и контрольные суммы строк четырёх таблиц.

## EXPLAIN

Для каждой фазы `reads`, `buy`, `partial`, `full` создайте новую пустую БД `crypt15_*` того же сервера и восстановите соответствующий дамп. Перед `pg_restore` установите `PGHOST`, `PGPORT`, `PGUSER` и `PGPASSWORD`. Задайте `clone_db` как точное имя созданной БД и сверьте её принадлежность на сервере. Восстановление не использует `--clean`.

```sh
pg_restore --no-password --exit-on-error --single-transaction \
  --dbname="${clone_db:?}" "/tmp/crypt15-artifacts/${phase:?}.dump"
```

На клоне владелец сверяет сохранённый маркер источника, затем привязывает его к новому `current_database()` и меняет `mode` на `clone`. Настройте `POSTGRES_DB` на ту же БД, выполните `ANALYZE` и запустите:

```sh
python -B -m tools.crypt15.explain --artifacts /tmp/crypt15-artifacts \
  --phase "$phase" --out "/tmp/crypt15-artifacts/explain-$phase.json"
```

EXPLAIN проверяет состояния последовательностей и контрольные суммы источника, делает один прогрев и пять измерений. Для изменяющих запросов он воспроизводит порядок SQL одного HTTP-вызова внутри откатываемой транзакции, восстанавливает изменившиеся последовательности и сверяет данные балансов и позиций после каждого повтора. При ошибке восстановления или аварийном завершении не используйте такую копию повторно. Восстановите свежую.

В контейнере выполните `sha256sum /tmp/crypt15-artifacts/*.json`. Coordinator может забрать только согласованные файлы JSON по одному командой `docker cp "$app_container:/tmp/crypt15-artifacts/$file" "$review_dir/"` снаружи контейнера. Сверьте SHA256 и наличие пяти записей в `runs` каждого из четырёх файлов EXPLAIN. Дампы остаются в области стенда. Удаление временных ресурсов остаётся операцией владельца стенда.
