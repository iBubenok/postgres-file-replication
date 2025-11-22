from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Dict, List, Optional

from .config import DatabaseConfig
from .db import get_connection

logger = logging.getLogger(__name__)


def _load_state(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("SELECT last_exported_id FROM replication.export_state WHERE id = 1")
        row = cur.fetchone()
        return int(row[0]) if row else 0


def _update_state(conn, last_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE replication.export_state
            SET last_exported_id = %s, updated_at = now()
            WHERE id = 1
            """,
            (last_id,),
        )


def _fetch_batch(conn, after_id: int, batch_size: int) -> List[Dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, change_time, kind, operation, schema_name, table_name,
                   primary_key, row_before, row_after, ddl_sql, txid
            FROM replication.change_log
            WHERE id > %s
            ORDER BY id ASC
            LIMIT %s
            """,
            (after_id, batch_size),
        )
        columns = [col.name for col in cur.description]
        rows = cur.fetchall()

    result = []
    for row in rows:
        entry = dict(zip(columns, row))
        # сериализуем timestamp в ISO8601
        if entry.get("change_time"):
            entry["change_time"] = entry["change_time"].isoformat()
        result.append(entry)
    return result


def _append_to_file(path: Path, entries: List[Dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for entry in entries:
            f.write(json.dumps(entry, ensure_ascii=False))
            f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def export_once(db_config: DatabaseConfig) -> int:
    """Возвращает количество выгруженных записей за одну итерацию."""
    with get_connection(db_config) as conn:
        last_id = _load_state(conn)
        batch = _fetch_batch(conn, last_id, db_config.export_batch_size)

    if not batch:
        return 0

    file_path = db_config.replication_path()
    _append_to_file(file_path, batch)
    last_exported = batch[-1]["id"]

    with get_connection(db_config) as conn:
        _update_state(conn, last_exported)

    logger.info(
        "Экспортировано %s записей для %s (до id=%s)",
        len(batch),
        db_config.name,
        last_exported,
    )
    return len(batch)


def export_loop(
    db_config: DatabaseConfig,
    interval_seconds: Optional[int] = None,
    max_iterations: Optional[int] = None,
) -> None:
    """Запускает бесконечный цикл экспорта."""
    sleep_interval = interval_seconds or db_config.export_interval_seconds
    iterations = 0
    while True:
        exported = export_once(db_config)
        iterations += 1
        if max_iterations and iterations >= max_iterations:
            break
        if exported == 0:
            time.sleep(sleep_interval)
