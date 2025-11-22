from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Dict, Iterable, List

from psycopg import errors, sql

from .config import DatabaseConfig
from .db import get_connection

logger = logging.getLogger(__name__)
SEQ_PATTERN = re.compile(r"nextval\('([^']+)'::regclass\)")


def _read_entries(path: Path) -> Iterable[Dict]:
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            yield json.loads(line)


def _is_applied(conn, change_id: int) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM replication.applied_change_ids WHERE id = %s", (change_id,))
        return cur.fetchone() is not None


def _mark_applied(conn, change_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO replication.applied_change_ids (id)
            VALUES (%s)
            ON CONFLICT (id) DO NOTHING
            """,
            (change_id,),
        )


def _apply_alter_columns(conn, schema: str | None, ddl: str, table_full: str | None) -> None:
    """Добавляет недостающие колонки на основе целевого определения таблицы."""
    if not schema or not table_full:
        return
    table_name = table_full.split(".")[-1]
    try:
        cols_section = ddl.split("(", 1)[1].rsplit(")", 1)[0]
    except IndexError:
        logger.warning("Не удалось разобрать DDL для ALTER TABLE (idempotent add columns)")
        return
    parts = [p.strip() for p in cols_section.split(",") if p.strip()]
    for part in parts:
        if part.upper().startswith("PRIMARY KEY"):
            continue
        col_name = part.split(" ", 1)[0].strip('"')
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = %s AND table_name = %s AND column_name = %s
                """,
                (schema, table_name, col_name),
            )
            if cur.fetchone():
                continue
            cur.execute(
                sql.SQL("ALTER TABLE {} ADD COLUMN {}").format(
                    sql.Identifier(schema, table_name),
                    sql.SQL(part),
                )
            )


def _apply_ddl(conn, entry: Dict) -> None:
    ddl = entry.get("ddl_sql")
    if not ddl:
        logger.warning("Пропускаю DDL без текста (id=%s)", entry.get("id"))
        return
    schema = entry.get("schema_name")
    if schema:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))

    operation = entry.get("operation")
    if operation == "CREATE TABLE":
        for seq in SEQ_PATTERN.findall(ddl):
            if "." in seq:
                seq_schema, seq_name = seq.split(".", 1)
            else:
                seq_schema, seq_name = schema or "public", seq
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE c.relkind = 'S' AND n.nspname = %s AND c.relname = %s
                    """,
                    (seq_schema, seq_name),
                )
                exists = cur.fetchone() is not None
                if not exists:
                    cur.execute(
                        sql.SQL("CREATE SEQUENCE IF NOT EXISTS {}.{}").format(
                            sql.Identifier(seq_schema), sql.Identifier(seq_name)
                        )
                    )
    if operation == "ALTER TABLE" and ddl.startswith("CREATE TABLE"):
        _apply_alter_columns(conn, schema, ddl, entry.get("table_name"))
        return
    with conn.cursor() as cur:
        try:
            cur.execute(ddl)
        except errors.DuplicateTable:
            logger.info("Таблица уже существует, пропускаю создание (id=%s)", entry.get("id"))
        except errors.DuplicateSchema:
            logger.info("Схема уже существует, пропускаю создание (id=%s)", entry.get("id"))
        except errors.DuplicateObject:
            logger.info("Объект уже существует, пропускаю DDL (id=%s)", entry.get("id"))
        except Exception as exc:
            logger.error("Ошибка применения DDL id=%s: %s", entry.get("id"), exc)
            raise


def _build_conditions(data: Dict) -> List:
    conditions = []
    values = []
    for col, value in data.items():
        conditions.append(
            sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(col))
        )
        values.append(value)
    return conditions, values


def _apply_insert(conn, entry: Dict) -> None:
    schema = entry["schema_name"]
    table = entry["table_name"]
    data = entry.get("row_after") or {}
    if not data:
        logger.warning("Пустая запись INSERT (id=%s)", entry.get("id"))
        return
    columns = list(data.keys())
    values = [data[c] for c in columns]
    query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(schema, table),
        sql.SQL(", ").join(sql.Identifier(c) for c in columns),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns),
    )
    with conn.cursor() as cur:
        cur.execute(query, values)


def _apply_update(conn, entry: Dict) -> None:
    schema = entry["schema_name"]
    table = entry["table_name"]
    row_after = entry.get("row_after") or {}
    primary = entry.get("primary_key") or entry.get("row_before") or {}

    if not row_after:
        logger.warning("Пустая запись UPDATE (id=%s)", entry.get("id"))
        return
    if not primary:
        logger.warning("Не найден ключ для UPDATE (id=%s)", entry.get("id"))
        return

    set_columns = list(row_after.keys())
    set_values = [row_after[c] for c in set_columns]
    conditions, cond_values = _build_conditions(primary)

    query = sql.SQL("UPDATE {} SET {} WHERE {}").format(
        sql.Identifier(schema, table),
        sql.SQL(", ").join(
            sql.SQL("{} = %s").format(sql.Identifier(c)) for c in set_columns
        ),
        sql.SQL(" AND ").join(conditions),
    )
    with conn.cursor() as cur:
        cur.execute(query, set_values + cond_values)
        if cur.rowcount == 0:
            logger.warning("UPDATE не затронул строк (id=%s)", entry.get("id"))


def _apply_delete(conn, entry: Dict) -> None:
    schema = entry["schema_name"]
    table = entry["table_name"]
    primary = entry.get("primary_key") or entry.get("row_before") or {}
    if not primary:
        logger.warning("Не найден ключ для DELETE (id=%s)", entry.get("id"))
        return
    conditions, values = _build_conditions(primary)
    query = sql.SQL("DELETE FROM {} WHERE {}").format(
        sql.Identifier(schema, table),
        sql.SQL(" AND ").join(conditions),
    )
    with conn.cursor() as cur:
        cur.execute(query, values)
        if cur.rowcount == 0:
            logger.warning("DELETE не затронул строк (id=%s)", entry.get("id"))


def _apply_entry(conn, entry: Dict) -> None:
    kind = entry.get("kind")
    op = entry.get("operation")
    if kind == "DDL":
        _apply_ddl(conn, entry)
        return
    if op == "INSERT":
        _apply_insert(conn, entry)
    elif op == "UPDATE":
        _apply_update(conn, entry)
    elif op == "DELETE":
        _apply_delete(conn, entry)
    else:
        logger.warning("Неизвестная операция %s (id=%s)", op, entry.get("id"))


def import_file(db_config: DatabaseConfig, file_path: str, transactional: bool = False) -> int:
    """Загружает изменения из JSONL-файла, возвращает число применённых записей.

    transactional=True — применить весь файл одной транзакцией (при ошибке откатится).
    По умолчанию используется autocommit для максимальной идемпотентности.
    """
    entries = list(_read_entries(Path(file_path)))
    entries.sort(key=lambda e: e["id"])
    ddl_entries = [e for e in entries if e.get("kind") == "DDL"]
    dml_entries = [e for e in entries if e.get("kind") != "DDL"]
    priority = {
        "CREATE SCHEMA": 0,
        "CREATE TYPE": 1,
        "CREATE SEQUENCE": 2,
        "CREATE TABLE": 3,
        "ALTER TABLE": 4,  # обычно для ограничений
        "CREATE FUNCTION": 5,
        "CREATE VIEW": 6,
        "CREATE MATERIALIZED VIEW": 6,
        "CREATE INDEX": 7,
        "CREATE TRIGGER": 8,
    }
    ddl_entries.sort(key=lambda e: (priority.get(e.get("operation"), 9), e["id"]))
    ordered_entries = ddl_entries + dml_entries
    applied = 0

    with get_connection(db_config) as conn:
        conn.autocommit = not transactional
        try:
            with conn.cursor() as cur:
                cur.execute("SET session_replication_role = replica;")
            for entry in ordered_entries:
                change_id = entry["id"]
                if _is_applied(conn, change_id):
                    continue
                _apply_entry(conn, entry)
                _mark_applied(conn, change_id)
                applied += 1
            if transactional:
                conn.commit()
        except Exception:
            if transactional:
                conn.rollback()
            raise
        finally:
            with conn.cursor() as cur:
                cur.execute("SET session_replication_role = DEFAULT;")

    logger.info("Импорт завершён для %s: применено %s записей", db_config.name, applied)
    return applied
