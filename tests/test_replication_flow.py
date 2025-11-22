import os
import time
from pathlib import Path

import psycopg
from psycopg import sql

from replication import db, exporter, importer
from replication.config import load_config


CONFIG_PATH = os.environ.get("REPLICATION_CONFIG_PATH", "config/databases.yml")


def wait_for_db(db_conf, timeout: int = 60):
    start = time.time()
    while time.time() - start < timeout:
        try:
            with psycopg.connect(db_conf.dsn):
                return
        except psycopg.OperationalError:
            time.sleep(1)
    raise RuntimeError(f"База {db_conf.name} недоступна")


def ensure_database_exists(db_conf, dbname: str):
    admin_dsn = (
        f"host={db_conf.host} port={db_conf.port} user={db_conf.user} "
        f"password={db_conf.password} dbname=postgres"
    )
    with psycopg.connect(admin_dsn) as conn, conn.cursor() as cur:
        conn.autocommit = True
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (dbname,))
        if cur.fetchone():
            return
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))


def reset_state(db_conf):
    with db.get_connection(db_conf) as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE replication.change_log, replication.applied_change_ids RESTART IDENTITY")
        cur.execute("UPDATE replication.export_state SET last_exported_id = 0")


def test_full_replication_cycle():
    cfg = load_config(CONFIG_PATH)
    source = cfg.get_db("replication_demo")
    target = cfg.get_db("replication_restore")

    wait_for_db(source)
    ensure_database_exists(source, target.dbname)
    wait_for_db(target)

    db.init_db(source)
    db.init_db(target)
    db.set_replication_enabled(source, True)
    db.set_replication_enabled(target, True)

    reset_state(source)
    reset_state(target)

    # Очистим файлы репликации и состояние целевой схемы
    for db_conf in (source, target):
        path = Path(db_conf.replication_file)
        if path.exists():
            path.unlink()
    with db.get_connection(target) as conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS app CASCADE")

    with db.get_connection(source) as conn, conn.cursor() as cur:
        cur.execute("DROP SCHEMA IF EXISTS app CASCADE")
        cur.execute("CREATE SCHEMA IF NOT EXISTS app")
        cur.execute("DROP TABLE IF EXISTS app.items CASCADE")
        cur.execute("CREATE TABLE app.items (id serial PRIMARY KEY, name text, qty integer)")
        cur.execute("INSERT INTO app.items (name, qty) VALUES (%s, %s), (%s, %s)", ("apple", 1, "banana", 2))
        cur.execute("UPDATE app.items SET qty = 5 WHERE name = %s", ("apple",))
        cur.execute("DELETE FROM app.items WHERE name = %s", ("banana",))
        cur.execute("ALTER TABLE app.items ADD COLUMN description text DEFAULT ''")

    # Выгружаем все изменения
    while exporter.export_once(source) > 0:
        continue

    assert Path(source.replication_file).exists(), "Файл репликации не создан"

    importer.import_file(target, source.replication_file)

    with db.get_connection(target) as conn, conn.cursor() as cur:
        cur.execute("SELECT name, qty, description FROM app.items ORDER BY id")
        rows = cur.fetchall()
    assert rows == [("apple", 5, "")], "Данные после импорта не совпадают"

    # Повторный импорт не должен дублировать операции
    applied = importer.import_file(target, source.replication_file)
    assert applied == 0
