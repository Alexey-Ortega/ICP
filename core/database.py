import os
import secrets
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlcipher3 import dbapi2 as sqlcipher

LATEST_SCHEMA_VERSION = 4
TZ = ZoneInfo("America/Mexico_City")

BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS icp_meta (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS transactions (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('income','expense')),
  amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
  category TEXT NOT NULL,
  description TEXT NOT NULL,
  date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fixed_expenses (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
  due_day INTEGER NOT NULL CHECK(due_day BETWEEN 1 AND 31)
);
CREATE TABLE IF NOT EXISTS fixed_payments (
  id INTEGER PRIMARY KEY,
  fixed_id INTEGER NOT NULL,
  year INTEGER NOT NULL,
  month INTEGER NOT NULL,
  tx_id INTEGER,
  UNIQUE(fixed_id, year, month),
  FOREIGN KEY(fixed_id) REFERENCES fixed_expenses(id) ON DELETE CASCADE,
  FOREIGN KEY(tx_id) REFERENCES transactions(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS goals (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  target_cents INTEGER NOT NULL CHECK(target_cents >= 0),
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS goal_contributions (
  id INTEGER PRIMARY KEY,
  goal_id INTEGER NOT NULL,
  amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
  date TEXT NOT NULL,
  description TEXT NOT NULL,
  tx_id INTEGER,
  FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE CASCADE,
  FOREIGN KEY(tx_id) REFERENCES transactions(id) ON DELETE SET NULL
);
"""

MIGRATION_1 = (
    """
    CREATE TABLE IF NOT EXISTS categories (
      name TEXT PRIMARY KEY,
      created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS category_budgets (
      period_start TEXT NOT NULL,
      category TEXT NOT NULL REFERENCES categories(name) ON UPDATE CASCADE ON DELETE CASCADE,
      limit_cents INTEGER NOT NULL CHECK(limit_cents >= 0),
      PRIMARY KEY(period_start, category)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS planned_savings (
      period_start TEXT PRIMARY KEY,
      planned_cents INTEGER NOT NULL CHECK(planned_cents >= 0)
    )
    """,
    """
    INSERT OR IGNORE INTO categories(name, created_at)
    SELECT DISTINCT TRIM(category), strftime('%Y-%m-%dT%H:%M:%fZ','now')
    FROM transactions
    WHERE TRIM(category) <> ''
    """,
)


def escape_key(key: str) -> str:
    return key.replace("'", "''")


def dict_row(cursor, row):
    return {cursor.description[index][0]: value for index, value in enumerate(row)}


def category_key(name: str) -> str:
    return name.strip().casefold()


def open_database(path: Path, key: str):
    if not path.is_file():
        raise FileNotFoundError(path)
    connection = sqlcipher.connect(path, timeout=30)

    connection.create_function("category_key", 1, category_key)
    connection.row_factory = dict_row
    try:
        connection.execute(f"PRAGMA key='{escape_key(key)}'")
        connection.execute("PRAGMA cipher_memory_security=ON")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return connection
    except Exception:
        connection.close()
        raise


def schema_version(connection) -> int:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    if not exists:
        return 0
    row = connection.execute("SELECT COALESCE(MAX(version),0) version FROM schema_migrations").fetchone()
    return int(row["version"])


def apply_migrations(connection) -> int:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.commit()
    current = schema_version(connection)
    if current < 1:
        try:
            connection.execute("BEGIN IMMEDIATE")
            for statement in MIGRATION_1:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(?,?)",
                (1, datetime.now(TZ).isoformat()),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
    if current < 2:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for table in ("fixed_expenses", "goals"):
                connection.execute(f"ALTER TABLE {table} ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(2,?)",
                (datetime.now(TZ).isoformat(),),
            )
    if current < 3:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS app_preferences (
                  id INTEGER PRIMARY KEY CHECK(id=1),
                  night_mode INTEGER NOT NULL DEFAULT 0 CHECK(night_mode IN (0,1)),
                  sounds_enabled INTEGER NOT NULL DEFAULT 0 CHECK(sounds_enabled IN (0,1)),
                  payday_first INTEGER NOT NULL DEFAULT 15 CHECK(payday_first BETWEEN 1 AND 31),
                  payday_second INTEGER NOT NULL DEFAULT 30 CHECK(payday_second BETWEEN 1 AND 31)
                )
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO app_preferences(id) VALUES(1)"
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS wealth_snapshots (
                  id INTEGER PRIMARY KEY,
                  recorded_at TEXT NOT NULL,
                  net_cents INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(3,?)",
                (datetime.now(TZ).isoformat(),),
            )
    if current < 4:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            for statement in (
                """CREATE TABLE IF NOT EXISTS credit_cards (
                  id INTEGER PRIMARY KEY,
                  alias TEXT NOT NULL COLLATE NOCASE UNIQUE,
                  limit_cents INTEGER NOT NULL CHECK(limit_cents >= 0),
                  cutoff_day INTEGER NOT NULL CHECK(cutoff_day BETWEEN 1 AND 31),
                  payment_day INTEGER NOT NULL CHECK(payment_day BETWEEN 1 AND 31)
                )""",
                """CREATE TABLE IF NOT EXISTS card_purchases (
                  id INTEGER PRIMARY KEY,
                  card_id INTEGER NOT NULL REFERENCES credit_cards(id) ON DELETE CASCADE,
                  description TEXT NOT NULL,
                  amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                  purchase_date TEXT NOT NULL,
                  installment_count INTEGER NOT NULL CHECK(installment_count >= 1)
                )""",
                """CREATE TABLE IF NOT EXISTS card_installments (
                  id INTEGER PRIMARY KEY,
                  purchase_id INTEGER NOT NULL REFERENCES card_purchases(id) ON DELETE CASCADE,
                  sequence INTEGER NOT NULL CHECK(sequence >= 1),
                  due_date TEXT NOT NULL,
                  amount_cents INTEGER NOT NULL CHECK(amount_cents >= 0),
                  paid_cents INTEGER NOT NULL DEFAULT 0
                    CHECK(paid_cents >= 0 AND paid_cents <= amount_cents),
                  UNIQUE(purchase_id, sequence)
                )""",
                """CREATE INDEX IF NOT EXISTS card_installments_due
                  ON card_installments(due_date, paid_cents)""",
                """CREATE TABLE IF NOT EXISTS card_payments (
                  id INTEGER PRIMARY KEY,
                  card_id INTEGER NOT NULL REFERENCES credit_cards(id) ON DELETE RESTRICT,
                  amount_cents INTEGER NOT NULL CHECK(amount_cents > 0),
                  payment_date TEXT NOT NULL,
                  tx_id INTEGER UNIQUE REFERENCES transactions(id) ON DELETE SET NULL
                )""",
                """CREATE TABLE IF NOT EXISTS purchase_simulations (
                  simulation_id TEXT PRIMARY KEY,
                  tx_id INTEGER UNIQUE REFERENCES transactions(id) ON DELETE SET NULL
                )""",
            ):
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(4,?)",
                (datetime.now(TZ).isoformat(),),
            )
    return schema_version(connection)


def initialize_new_database(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(path)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.new")
    connection = sqlcipher.connect(temporary, timeout=30)
    try:
        connection.create_function("category_key", 1, category_key)
        connection.row_factory = dict_row
        connection.execute(f"PRAGMA key='{escape_key(key)}'")
        connection.execute("PRAGMA cipher_memory_security=ON")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(BASE_SCHEMA)
        connection.execute(
            "INSERT INTO icp_meta(created_at) VALUES (?)",
            (datetime.now(TZ).isoformat(),),
        )
        connection.commit()
        apply_migrations(connection)
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if result is None or result["integrity_check"] != "ok":
            raise RuntimeError("La base nueva no pasó integrity_check.")
        connection.close()
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        connection.close()
        temporary.unlink(missing_ok=True)
        raise


def validate_database(path: Path, key: str, require_latest: bool = True) -> int:
    connection = open_database(path, key)
    try:
        meta = connection.execute("SELECT id FROM icp_meta LIMIT 1").fetchone()
        if not meta:
            raise ValueError("No es una base ICP.")
        required = {"transactions", "fixed_expenses", "fixed_payments", "goals", "goal_contributions"}
        present = {
            row["name"] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not required.issubset(present):
            raise ValueError("La base no contiene el esquema ICP esperado.")
        version = schema_version(connection)
        if require_latest and version < LATEST_SCHEMA_VERSION:
            raise RuntimeError(f"Migración ICP pendiente (esquema {version}).")
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if result is None or result["integrity_check"] != "ok":
            raise ValueError("La base no pasó integrity_check.")
        return version
    finally:
        connection.close()


def migrate_database_file(path: Path, key: str) -> int:
    connection = open_database(path, key)
    try:
        version = apply_migrations(connection)
        result = connection.execute("PRAGMA integrity_check").fetchone()
        if result is None or result["integrity_check"] != "ok":
            raise ValueError("La base no pasó integrity_check después de migrar.")
        return version
    finally:
        connection.close()
