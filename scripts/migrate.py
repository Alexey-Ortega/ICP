#!/usr/bin/env python3
import argparse
import getpass
import hashlib
import hmac
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import DB_PATH, PRE_MIGRATION_BACKUP_DIR
from core.database import LATEST_SCHEMA_VERSION, migrate_database_file, schema_version, open_database
from services.backups import create_named_backup


def database_key(path: Path) -> str:
    if os.getenv("ICP_ENV") == "development" and os.getenv("ICP_DEV_AUTOLOGIN") == "1":
        secret_path = path.parent / "session_secret"
        if not secret_path.is_file():
            raise RuntimeError(
                "No existe la llave de desarrollo junto a la base; no se puede migrar con acceso automático."
            )
        return hmac.new(
            secret_path.read_bytes(), b"icp-dev-database", hashlib.sha256
        ).hexdigest()
    return getpass.getpass("Contraseña de la base ICP: ")


def main() -> int:
    parser = argparse.ArgumentParser(description="Aplicar migraciones compatibles de ICP")
    parser.add_argument("--database", type=Path, default=DB_PATH, help="Ruta a la base; por defecto data/icp.dbc")
    parser.add_argument("--yes", action="store_true", help="Confirma explícitamente la migración")
    args = parser.parse_args()
    path = args.database.expanduser().resolve()
    if not path.is_file():
        parser.error(f"No existe la base: {path}")
    if not args.yes:
        answer = input(
            f"Se migrará {path}. Se guardará primero un respaldo cifrado. "
            "¿Continuar? [s/N] "
        ).strip().lower()
        if answer not in {"s", "si", "sí"}:
            print("Migración cancelada; no se modificó la base.")
            return 1
    password = database_key(path)
    connection = open_database(path, password)
    try:
        current = schema_version(connection)
    finally:
        connection.close()
    if current >= LATEST_SCHEMA_VERSION:
        print(f"La base ya está en el esquema {current}; no requiere cambios.")
        return 0

    backup = create_named_backup(
        path, password, PRE_MIGRATION_BACKUP_DIR, "pre-migracion", require_latest=False
    )
    version = migrate_database_file(path, password)
    os.chmod(path, 0o600)
    print(f"Migración completada: esquema {version}. Respaldo cifrado: {backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
