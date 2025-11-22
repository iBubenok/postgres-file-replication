from __future__ import annotations

import logging
from contextlib import contextmanager
from importlib import resources
from typing import Generator

import psycopg

from .config import DatabaseConfig

logger = logging.getLogger(__name__)


@contextmanager
def get_connection(db_config: DatabaseConfig) -> Generator:
    """Создаёт соединение с учётом единообразного закрытия/rollback."""
    conn = psycopg.connect(db_config.dsn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def execute_sql_file(conn, path: str) -> None:
    with open(path, "r", encoding="utf-8") as f:
        sql = f.read()
    with conn.cursor() as cur:
        cur.execute(sql)


def init_db(db_config: DatabaseConfig) -> None:
    """Создаёт служебную схему, таблицы журнала и триггеры."""
    init_path = resources.files("replication.sql").joinpath("init.sql")
    logger.info("Инициализация базы %s", db_config.name)
    with get_connection(db_config) as conn:
        execute_sql_file(conn, str(init_path))
    logger.info("Инициализация завершена для %s", db_config.name)


def set_replication_enabled(db_config: DatabaseConfig, enabled: bool) -> None:
    with get_connection(db_config) as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE replication.settings SET enabled = %s, updated_at = now() WHERE id = 1",
            (enabled,),
        )
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO replication.settings (id, enabled) VALUES (1, %s)",
                (enabled,),
            )
    logger.info("Репликация для %s: %s", db_config.name, "включена" if enabled else "выключена")


def get_replication_status(db_config: DatabaseConfig) -> bool:
    with get_connection(db_config) as conn, conn.cursor() as cur:
        cur.execute("SELECT enabled FROM replication.settings WHERE id = 1")
        row = cur.fetchone()
        return bool(row[0]) if row else False


def install_triggers(db_config: DatabaseConfig) -> None:
    """Устанавливает триггеры на все пользовательские таблицы."""
    with get_connection(db_config) as conn, conn.cursor() as cur:
        cur.execute("SELECT replication.install_triggers_for_existing_tables()")
    logger.info("Триггеры обновлены для %s", db_config.name)
