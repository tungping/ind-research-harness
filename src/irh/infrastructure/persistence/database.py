"""SQLite database engine setup and session management."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker


def create_sqlite_engine(db_path: Path | str, echo: bool = False) -> Engine:
    """Create a configured SQLite engine with strict foreign keys and transactions."""
    if isinstance(db_path, Path):
        url = f"sqlite:///{db_path.resolve()}"
    elif db_path == ":memory:":
        url = "sqlite:///:memory:"
    else:
        url = f"sqlite:///{db_path}"

    engine = create_engine(
        url,
        echo=echo,
        connect_args={
            "check_same_thread": False,
            "timeout": 30.0,
        },
    )

    @event.listens_for(engine, "connect")
    def set_sqlite_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
        # Let SQLAlchemy own transaction boundaries so a write session can
        # request BEGIN IMMEDIATE and wait for the current SQLite writer.
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys = ON")
        if db_path != ":memory:":
            cursor.execute("PRAGMA journal_mode = DELETE")
        cursor.execute("PRAGMA synchronous = FULL")
        cursor.execute("PRAGMA busy_timeout = 30000")
        cursor.close()

    @event.listens_for(engine, "begin")
    def begin_sqlite_transaction(connection: Any) -> None:
        begin_statement = (
            "BEGIN IMMEDIATE"
            if connection.get_execution_options().get("irh_immediate_transaction", False)
            else "BEGIN"
        )
        connection.exec_driver_sql(begin_statement)

    return engine


def get_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Create a sessionmaker bound to the engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _get_alembic_config() -> Any:
    """Locate packaged Alembic configuration and script directory."""
    from alembic.config import Config

    pkg_alembic = Path(__file__).resolve().parents[2] / "alembic"
    ini_path = pkg_alembic / "alembic.ini"
    if not ini_path.is_file():
        raise FileNotFoundError(f"Packaged Alembic config not found: {ini_path}")

    alembic_cfg = Config(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(pkg_alembic))
    alembic_cfg.attributes["configure_logger"] = False
    return alembic_cfg


def run_migrations(
    db_path: Path | str | None = None,
    engine: Engine | None = None,
    target: str = "head",
) -> None:
    """Run Alembic migrations on target database up to target revision."""
    from alembic import command

    alembic_cfg = _get_alembic_config()
    cmd = command.downgrade if target == "base" else command.upgrade

    if engine is not None:
        with engine.begin() as conn:
            alembic_cfg.attributes["connection"] = conn
            cmd(alembic_cfg, target)
    elif db_path is not None:
        if isinstance(db_path, str) and db_path == ":memory:":
            eng = create_sqlite_engine(":memory:")
            with eng.begin() as conn:
                alembic_cfg.attributes["connection"] = conn
                cmd(alembic_cfg, target)
        else:
            resolved_path = Path(db_path).resolve()
            url = f"sqlite:///{resolved_path}"
            alembic_cfg.set_main_option("sqlalchemy.url", url)
            cmd(alembic_cfg, target)
    else:
        raise ValueError("Must provide either db_path or engine to run_migrations")


def downgrade_migrations(
    db_path: Path | str | None = None,
    engine: Engine | None = None,
    target: str = "base",
) -> None:
    """Downgrade Alembic migrations on target database down to target revision."""
    from alembic import command

    alembic_cfg = _get_alembic_config()
    if engine is not None:
        with engine.begin() as conn:
            alembic_cfg.attributes["connection"] = conn
            command.downgrade(alembic_cfg, target)
    elif db_path is not None:
        if isinstance(db_path, str) and db_path == ":memory:":
            eng = create_sqlite_engine(":memory:")
            with eng.begin() as conn:
                alembic_cfg.attributes["connection"] = conn
                command.downgrade(alembic_cfg, target)
        else:
            resolved_path = Path(db_path).resolve()
            url = f"sqlite:///{resolved_path}"
            alembic_cfg.set_main_option("sqlalchemy.url", url)
            command.downgrade(alembic_cfg, target)
    else:
        raise ValueError("Must provide either db_path or engine to downgrade migrations")


def get_current_revision(
    db_path: Path | str | None = None,
    engine: Engine | None = None,
) -> str | None:
    """Get the current Alembic revision of the database."""
    from alembic.migration import MigrationContext

    if engine is None:
        if db_path is None:
            raise ValueError("Must provide either db_path or engine")
        engine = create_sqlite_engine(db_path)
        dispose = True
    else:
        dispose = False

    try:
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            return context.get_current_revision()
    finally:
        if dispose:
            engine.dispose()


def get_head_revision() -> str:
    """Get the head Alembic revision from script directory."""
    from alembic.script import ScriptDirectory

    alembic_cfg = _get_alembic_config()
    script = ScriptDirectory.from_config(alembic_cfg)
    head = script.get_current_head()
    return head or ""


def init_db(engine: Engine) -> None:
    """Run migrations on the target engine up to head."""
    run_migrations(engine=engine, target="head")
