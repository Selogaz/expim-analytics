"""Подключение к SQLite, инициализация схемы, транзакции."""
import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
# Версия схемы — из `PRAGMA user_version = N` в schema.sql (единственный источник).
SCHEMA_VERSION = int(re.search(r"PRAGMA\s+user_version\s*=\s*(\d+)", SCHEMA_PATH.read_text(encoding="utf-8")).group(1))


def db_path() -> Path:
    """Путь к БД: env EXPIM_DB или data/expim.db. Читается при каждом вызове (удобно для тестов)."""
    return Path(os.environ.get("EXPIM_DB") or ROOT / "data" / "expim.db")


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # isolation_level=None: транзакциями управляем явно (см. transaction()).
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Пересоздаёт все таблицы из schema.sql (DROP + CREATE)."""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))


def schema_outdated(conn: sqlite3.Connection) -> bool:
    """БД создана схемой старее текущей. Прототип без миграций: в этом случае БД пересоздаётся
    и пересидируется целиком (см. lifespan в app/main.py), ручные данные теряются."""
    return conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION


@contextmanager
def transaction(conn: sqlite3.Connection):
    """BEGIN ... COMMIT / ROLLBACK при исключении. Вложенный вызов использует внешнюю транзакцию."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
