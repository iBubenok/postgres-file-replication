# Файловая репликация PostgreSQL 16

Механизм фиксирует DDL/DML-изменения в базе PostgreSQL 16, выгружает их в JSONL-файлы и умеет идемпотентно загружать обратно. Проект содержит минимальную CLI-утилиту `repctl`, SQL-скрипты для установки триггеров и интеграционные тесты.

## Стек
- PostgreSQL 16 (docker-compose)
- Python 3.11+, `psycopg2-binary`, `click`, `PyYAML`
- Формат файлов репликации: JSONL (одна операция на строку)

## Быстрый старт
1. Один раз создайте внешнюю сеть для Compose:
   ```bash
   docker network create --subnet 172.30.0.0/16 replication_net
   ```
2. Запустите PostgreSQL:
   ```bash
   docker compose up -d
   ```
3. Подготовьте виртуальное окружение:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   export PYTHONPATH=src
   ```
3. Настройте конфигурацию при необходимости: `config/databases.yml`.

## Основные команды `repctl`
Пример для базы `replication_demo`:
```bash
# Инициализация служебных объектов
python3 -m replication.cli init-db --db replication_demo

# Включить/выключить репликацию
python3 -m replication.cli enable --db replication_demo
python3 -m replication.cli disable --db replication_demo

# Запуск экспортера (бесконечный цикл)
python3 -m replication.cli export-run --db replication_demo

# Разовая выгрузка (удобно в тестах)
python3 -m replication.cli export-once --db replication_demo

# Импорт файла в целевую базу
python3 -m replication.cli import-file --db replication_restore --file data/replication_replication_demo.jsonl
# Для атомарного применения всего файла:
# python3 -m replication.cli import-file --db replication_restore --file data/replication_replication_demo.jsonl --transactional
```

## Типовой сценарий проверки
1. Поднять PostgreSQL через `docker compose up -d`.
2. Инициализировать обе базы и включить репликацию: `replication_demo` и `replication_restore`.
3. Создать таблицу/схему в `replication_demo`, выполнить несколько INSERT/UPDATE/DELETE, добавить DDL (например, `ALTER TABLE`).
4. Запустить `export-run` или несколько `export-once` и убедиться, что файл `data/replication_replication_demo.jsonl` пополняется.
5. Выполнить `import-file` для `replication_restore` и сравнить данные таблиц между базами.

## Тесты
Интеграционные тесты ожидают запущенный контейнер PostgreSQL:
```bash
docker network create --subnet 172.30.0.0/16 replication_net  # один раз
docker compose up -d
python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt -r requirements-dev.txt
   export PYTHONPATH=src
pytest -s
```
> Примечание: для установки зависимостей требуется доступ к интернету. В изолированной среде установку и запуск тестов нужно выполнить вручную после появления доступа.

## Конфигурация
- YAML-файл `config/databases.yml` содержит список баз данных, DSN и путь к файлу репликации на каждую.
- Переменная окружения `REPLICATION_CONFIG_PATH` позволяет указать альтернативный конфиг.
- Логирование управляется `REPLICATION_LOG_LEVEL`.

## Автор
- Yan Bubenok — yan@bubenok.com, Telegram: [@iBubenok](https://t.me/iBubenok)
