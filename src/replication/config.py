from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

import yaml


class ConfigError(Exception):
    """Ошибка разбора конфигурации."""


@dataclass
class DatabaseConfig:
    name: str
    host: str
    port: int
    user: str
    password: str
    dbname: str
    replication_file: str
    export_batch_size: int = 200
    export_interval_seconds: int = 2

    @property
    def dsn(self) -> str:
        return (
            f"host={self.host} port={self.port} user={self.user} "
            f"password={self.password} dbname={self.dbname}"
        )

    def replication_path(self) -> Path:
        return Path(self.replication_file)


@dataclass
class AppConfig:
    databases: Dict[str, DatabaseConfig]

    def get_db(self, name: Optional[str]) -> DatabaseConfig:
        if name and name in self.databases:
            return self.databases[name]
        if name and name not in self.databases:
            raise ConfigError(f"База '{name}' не описана в конфигурации")
        if not self.databases:
            raise ConfigError("В конфигурации нет баз данных")
        # Если имя не передано, берём первую
        return next(iter(self.databases.values()))


def _load_file(path: str) -> dict:
    if not os.path.exists(path):
        raise ConfigError(f"Файл конфигурации не найден: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_config(path: Optional[str] = None) -> AppConfig:
    config_path = path or os.environ.get("REPLICATION_CONFIG_PATH", "config/databases.yml")
    raw = _load_file(config_path)
    raw_dbs = raw.get("databases", {})
    if not isinstance(raw_dbs, dict):
        raise ConfigError("Раздел databases должен быть словарём")

    dbs: Dict[str, DatabaseConfig] = {}
    for name, cfg in raw_dbs.items():
        try:
            dbs[name] = DatabaseConfig(
                name=name,
                host=cfg["host"],
                port=int(cfg.get("port", 5432)),
                user=cfg["user"],
                password=cfg["password"],
                dbname=cfg.get("dbname", name),
                replication_file=cfg["replication_file"],
                export_batch_size=int(cfg.get("export_batch_size", 200)),
                export_interval_seconds=int(cfg.get("export_interval_seconds", 2)),
            )
        except KeyError as exc:
            raise ConfigError(f"Отсутствует обязательное поле {exc} для базы {name}") from exc
    return AppConfig(databases=dbs)
