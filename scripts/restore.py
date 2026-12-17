#!/usr/bin/env python3
import argparse
import getpass
import secrets
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import DB_PATH, PRE_RESTORE_BACKUP_DIR
from core.database import validate_database
from services.backups import install_backup


def main() -> int:
    parser = argparse.ArgumentParser(description="Restaurar un respaldo cifrado ICP")
    parser.add_argument("backup", type=Path, help="Archivo de respaldo .dbc")
    parser.add_argument("--target", type=Path, default=DB_PATH, help="Base de destino (por defecto data/icp.dbc)")
    args = parser.parse_args()
    backup = args.backup.expanduser().resolve()
    target = args.target.expanduser().resolve()
    if not backup.is_file():
        parser.error(f"No existe el respaldo: {backup}")
    if backup == target:
        parser.error("El respaldo y la base de destino deben ser archivos distintos.")
    answer = input(
        f"Se reemplazará {target}. Si ya existe, se creará antes un respaldo cifrado. "
        "¿Continuar? [s/N] "
    ).strip().lower()
    if answer not in {"s", "si", "sí"}:
        print("Restauración cancelada; no se modificó la base.")
        return 1

    backup_key = getpass.getpass("Contraseña del respaldo: ")
    validate_database(backup, backup_key, require_latest=False)
    current_key = None
    if target.exists():
        current_key = getpass.getpass("Contraseña actual de la base destino: ")
        validate_database(target, current_key, require_latest=False)

    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target.with_name(f".{target.name}.{secrets.token_hex(8)}.restore")
    try:
        shutil.copyfile(backup, candidate)
        candidate.chmod(0o600)
        validate_database(candidate, backup_key, require_latest=False)
        safety = install_backup(candidate, target, backup_key, current_key, PRE_RESTORE_BACKUP_DIR)
    finally:
        candidate.unlink(missing_ok=True)
    print(f"Restauración completada: {target}")
    if safety:
        print(f"Respaldo previo cifrado: {safety}")
    print("Reinicia la aplicación para invalidar sesiones anteriores.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
