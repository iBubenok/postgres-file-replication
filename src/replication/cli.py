from __future__ import annotations

import sys
from pathlib import Path

import click

from . import db, exporter, importer
from .config import AppConfig, ConfigError, load_config
from .logging_config import setup_logging


def _load(ctx) -> AppConfig:
    if not ctx.obj or "config" not in ctx.obj:
        raise click.ClickException("Конфигурация не загружена")
    return ctx.obj["config"]


@click.group()
@click.option(
    "--config",
    "config_path",
    envvar="REPLICATION_CONFIG_PATH",
    default="config/databases.yml",
    help="Путь к YAML с описанием баз данных",
)
@click.pass_context
def cli(ctx, config_path: str) -> None:
    """Утилита управления файловой репликацией PostgreSQL."""
    setup_logging()
    try:
        cfg = load_config(config_path)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    ctx.obj = {"config": cfg}


@cli.command("init-db")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.pass_context
def init_db_cmd(ctx, db_name: str) -> None:
    """Создать служебные таблицы, триггеры и event trigger."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    db.init_db(db_conf)


@cli.command("enable")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.pass_context
def enable_cmd(ctx, db_name: str) -> None:
    """Включить репликацию (обновляет флаг в settings)."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    db.set_replication_enabled(db_conf, True)


@cli.command("disable")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.pass_context
def disable_cmd(ctx, db_name: str) -> None:
    """Выключить репликацию."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    db.set_replication_enabled(db_conf, False)


@cli.command("status")
@click.pass_context
def status_cmd(ctx) -> None:
    """Показать список баз и состояние флага репликации."""
    cfg = _load(ctx)
    for name, db_conf in cfg.databases.items():
        try:
            enabled = db.get_replication_status(db_conf)
            state = "включена" if enabled else "выключена"
        except Exception as exc:  # noqa: BLE001
            state = f"ошибка: {exc}"
        click.echo(f"{name}: {state}")


@cli.command("export-run")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.option("--interval", type=int, default=None, help="Интервал опроса в секундах")
@click.option(
    "--max-iterations",
    type=int,
    default=None,
    help="Лимит циклов (удобно для тестов/отладки)",
)
@click.pass_context
def export_run_cmd(ctx, db_name: str, interval: int | None, max_iterations: int | None) -> None:
    """Запустить постоянную выгрузку журнала в файл JSONL."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    exporter.export_loop(db_conf, interval_seconds=interval, max_iterations=max_iterations)


@cli.command("export-once")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.pass_context
def export_once_cmd(ctx, db_name: str) -> None:
    """Сделать одну итерацию выгрузки."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    count = exporter.export_once(db_conf)
    click.echo(f"Выгружено {count} записей")


@cli.command("import-file")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.option("--file", "file_path", required=True, type=click.Path(exists=True))
@click.option(
    "--transactional",
    is_flag=True,
    default=False,
    help="Применять файл одной транзакцией (по умолчанию autocommit)",
)
@click.pass_context
def import_file_cmd(ctx, db_name: str, file_path: str, transactional: bool) -> None:
    """Импортировать файл репликации в базу."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    applied = importer.import_file(db_conf, file_path, transactional=transactional)
    click.echo(f"Импортировано записей: {applied}")


@cli.command("install-triggers")
@click.option("--db", "db_name", default=None, help="Имя базы из конфигурации")
@click.pass_context
def install_triggers_cmd(ctx, db_name: str) -> None:
    """Ручная установка триггеров на все таблицы."""
    cfg = _load(ctx)
    db_conf = cfg.get_db(db_name)
    db.install_triggers(db_conf)


def main() -> None:
    try:
        cli(standalone_mode=False)
    except SystemExit as exc:  # click кидает SystemExit для кода возврата
        sys.exit(exc.code)


if __name__ == "__main__":
    main()
