import logging
import os
import re
import secrets
import shutil
from datetime import datetime
from pathlib import Path

from core.database import TZ, open_database, validate_database
from sqlcipher3 import dbapi2 as sqlcipher

logger = logging.getLogger("icp.backups")
AUTO_BACKUP_DATE = re.compile(r"^icp-auto-(\d{4}-\d{2}-\d{2})(?:-|\.dbc)")


def checkpoint_database(path: Path, key: str) -> None:
    connection = open_database(path, key)
    try:
        result = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if result and result["busy"] != 0:
            raise RuntimeError("No se pudo completar el checkpoint WAL.")
    finally:
        connection.close()
    wal_path = Path(str(path) + "-wal")
    if wal_path.exists() and wal_path.stat().st_size:
        raise RuntimeError("El WAL sigue teniendo datos; no se creó el respaldo.")


def encrypted_copy(source: Path, destination: Path, key: str, require_latest: bool = True) -> Path:
    validate_database(source, key, require_latest=require_latest)
    checkpoint_database(source, key)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{secrets.token_hex(8)}.tmp")
    try:
        with source.open("rb") as src, temporary.open("xb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return destination


def create_named_backup(source: Path, key: str, directory: Path, label: str, require_latest: bool = True) -> Path:
    stamp = datetime.now(TZ).strftime("%Y%m%d-%H%M%S")
    target = directory / f"icp-{label}-{stamp}-{secrets.token_hex(3)}.dbc"
    return encrypted_copy(source, target, key, require_latest=require_latest)


def create_daily_backup(source: Path, key: str, directory: Path, today: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    backup = None
    candidates = sorted(
        directory.glob(f"icp-auto-{today}*.dbc"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for existing in candidates:
        try:
            validate_database(existing, key, require_latest=True)
            backup = existing
            break
        except sqlcipher.DatabaseError:
            logger.warning("El respaldo automático diario usa otra clave o está dañado; se creará uno nuevo.")
        except (OSError, RuntimeError, ValueError):
            logger.warning("Se omitió un respaldo automático diario que no pudo validarse.")
    if backup is None:
        target = directory / f"icp-auto-{today}-{secrets.token_hex(4)}.dbc"
        backup = encrypted_copy(source, target, key)
    backups = sorted(directory.glob("icp-auto-*.dbc"), key=lambda item: item.name, reverse=True)
    dates = sorted({
        match.group(1)
        for path in backups
        if (match := AUTO_BACKUP_DATE.match(path.name))
    }, reverse=True)
    retained_dates = set(dates[:7])
    for path in backups:
        match = AUTO_BACKUP_DATE.match(path.name)
        if match and match.group(1) not in retained_dates:
            path.unlink()
    return backup


def install_backup(candidate: Path, target: Path, backup_key: str, current_key: str | None, safety_dir: Path) -> Path | None:
    from core.database import migrate_database_file

    if candidate.parent.resolve() != target.parent.resolve():
        raise ValueError("El archivo candidato debe estar en la misma carpeta que la base destino.")
    validate_database(candidate, backup_key, require_latest=False)
    migrate_database_file(candidate, backup_key)
    validate_database(candidate, backup_key, require_latest=True)
    checkpoint_database(candidate, backup_key)

    safety_backup = None
    if target.exists():
        if current_key is None:
            raise ValueError("Se requiere la contraseña actual para crear el respaldo previo.")
        safety_backup = create_named_backup(
            target, current_key, safety_dir, "previo-restauracion", require_latest=False
        )
        checkpoint_database(target, current_key)
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)

    os.chmod(candidate, 0o600)
    os.replace(candidate, target)
    return safety_backup
