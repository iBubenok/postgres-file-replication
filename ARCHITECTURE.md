# Архитектура решения

## Общая идея
Все DDL/DML-операции в пользовательских схемах журналируются в таблице `replication.change_log` с монотонным `id`. Фоновый экспортер периодически читает новые записи батчами и сохраняет в JSONL-файл. Импортёр считывает файл в порядке `id`, применяет DDL/DML в целевой базе и учитывает уже применённые записи, обеспечивая идемпотентность.

## Структура базы
- Схема `replication`.
- Таблицы:
  - `settings(id, enabled, updated_at)` — флаг включения репликации.
  - `change_log(id bigserial PK, change_time timestamptz, kind DDL/DML, operation, schema_name, table_name, primary_key jsonb, row_before jsonb, row_after jsonb, ddl_sql text, txid bigint)`.
  - `export_state(id, last_exported_id, updated_at)` — курсор выгрузки.
  - `applied_change_ids(id PK, applied_at)` — учёт импортированных записей.
- Индексы: PK по `id`, а также `change_time` для ускорения выборок.

## Триггеры и фиксация изменений
- DML:
  - Универсальная функция `replication.log_dml_change()` фиксирует INSERT/UPDATE/DELETE.
  - Функция собирает `row_before/row_after`, PK в `jsonb`, схему/таблицу, txid.
  - Устанавливается триггер AFTER INSERT/UPDATE/DELETE на каждую таблицу пользовательских схем (`ensure_table_trigger`).
  - При `session_replication_role = replica` или выключенном флаге в `settings` запись не ведётся.
- DDL:
  - Event trigger `replication_ddl_logger` на `ddl_command_end`, функция `replication.log_ddl_change()`.
  - Для таблиц текст DDL строится через `replication.build_table_ddl()` (снимок структуры таблицы на момент события); для других объектов используется `replication.render_ddl()`:
    - sequence: параметры из `pg_sequences`;
    - index: `pg_get_indexdef`;
    - trigger: `pg_get_triggerdef(..., pretty)`;
    - view/materialized view: `pg_get_viewdef` + CREATE;
    - function: `pg_get_functiondef`;
    - enum type: перечисление значений из `pg_enum`;
    - constraint: `pg_get_constraintdef` + `ALTER TABLE ... ADD CONSTRAINT ...`;
    - schema: `CREATE SCHEMA IF NOT EXISTS`;
    - прочее — fallback `command_tag + object_identity`.
  - Игнорирует операции в схеме `replication` и сессии с `session_replication_role = replica`.
  - Если создаётся новая таблица, автоматически ставит DML-триггеры на неё.
- Массовая установка триггеров для существующих таблиц: `replication.install_triggers_for_existing_tables()`.

## Экспорт
- Выборка `change_log` по `id > last_exported_id`, сортировка по `id`, лимит батча из конфигурации.
- JSONL-формат записи:
  ```json
  {
    "id": 12,
    "change_time": "2024-05-10T12:00:00.123456+00:00",
    "kind": "DML",
    "operation": "UPDATE",
    "schema_name": "app",
    "table_name": "items",
    "primary_key": {"id": 1},
    "row_before": {...},
    "row_after": {...},
    "ddl_sql": null,
    "txid": 12345
  }
  ```
- После записи батча в файл выполняется fsync, затем обновляется `export_state.last_exported_id`. При сбое возможны дубликаты в файле, но не потеря изменений.

## Импорт
- Файл читается и сортируется по `id`.
- Перед применением устанавливается `SET session_replication_role = replica`, чтобы триггеры/евент-триггеры не создавали новые записи журнала.
- Для каждой записи:
  - Проверяется наличие в `applied_change_ids`; при наличии пропуск.
  - DDL: для `CREATE TABLE` предварительно создаются отсутствующие последовательности из `nextval()`, для `ALTER TABLE` с полным определением таблицы добавляются недостающие колонки; дубликаты таблиц/схем/объектов пропускаются.
  - DDL импортируется в приоритетном порядке (schema → type → sequence → table → function/view → index → trigger → прочее) для снижения ошибок зависимостей.
  - DML формируется через безопасные `psycopg.sql.Identifier/Placeholder`.
    - UPDATE/DELETE используют `primary_key`, при его отсутствии — снимок строки до изменения.
    - Условия строятся через `IS NOT DISTINCT FROM` для корректной работы с `NULL`.
  - После успешного применения `id` фиксируется в `applied_change_ids`.
- Повторный импорт одного и того же файла не приводит к повторному применению операций.
- Режимы импорта: по умолчанию autocommit (идемпотентность отдельных операций); опционально — транзакционный режим через флаг CLI `--transactional`.

## Включение/выключение
- Флаг в `replication.settings.enabled`.
- CLI-команды `enable` / `disable` обновляют флаг. Триггеры остаются установленными, но функции выхода ранним возвратом не пишут в журнал, что исключает миграции/массовые операции при временном отключении.

## Конфигурация и CLI
- YAML `config/databases.yml` описывает список баз: DSN, файл репликации, параметры экспортера.
- Переменная `REPLICATION_CONFIG_PATH` позволяет указать альтернативный путь.
- CLI `repctl` (запуск через `python -m replication.cli`) поддерживает команды: `init-db`, `enable`, `disable`, `status`, `export-run`, `export-once`, `import-file`, `install-triggers`.

## Надёжность и crash recovery
- Журнал и курсор экспорта хранятся в базе: после перезапуска экспортер продолжает с последнего `last_exported_id`.
- Порядок применения — по возрастанию `id`, что соответствует фактической последовательности событий в базе.
- Возможны дубликаты записей в файле при падении между записью и обновлением курсора; на импорт они не влияют из-за `applied_change_ids`.
- Импорт выполняется в одной сессии; при ошибке транзакция откатывается и `applied_change_ids` не пополняется, что позволяет повторить попытку.

## Возможные улучшения
- Добавить контроль размера файлов (ротация) и каталоги для нескольких баз.
- Реализовать оповещения/метрики экспортера.
- Добавить поддержку репликации на уровне логического слота для снижения нагрузки на триггеры.
- Расширить тесты нагрузочными сценариями и конфликтами DDL.
