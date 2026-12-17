import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("ICP_DATA_DIR", BASE_DIR / "data")).expanduser().resolve()
DB_PATH = DATA_DIR / "icp.dbc"
ATTEMPTS_PATH = DATA_DIR / "login_attempts.json"
SECRET_PATH = DATA_DIR / "session_secret"
AUTO_BACKUP_DIR = DATA_DIR / "backups" / "automatic"
MANUAL_BACKUP_DIR = DATA_DIR / "backups" / "manual"
PRE_RESTORE_BACKUP_DIR = DATA_DIR / "backups" / "pre-restore"
PRE_MIGRATION_BACKUP_DIR = DATA_DIR / "backups" / "pre-migration"
INACTIVITY_SECONDS = 30 * 60
SESSION_ABSOLUTE_SECONDS = 12 * 60 * 60
MAX_ACTIVE_SESSIONS = 32
MAX_BACKUP_BYTES = 256 * 1024 * 1024
MAX_FORM_BYTES = 1024 * 1024

ENVIRONMENT = os.environ.get("ICP_ENV", "production").strip().lower()
if ENVIRONMENT not in {"development", "production"}:
    raise RuntimeError("ICP_ENV debe ser 'development' o 'production'.")

DEV_AUTOLOGIN = os.environ.get("ICP_DEV_AUTOLOGIN", "0")
if DEV_AUTOLOGIN not in {"0", "1"}:
    raise RuntimeError("ICP_DEV_AUTOLOGIN debe ser '0' o '1'.")
if DEV_AUTOLOGIN == "1" and ENVIRONMENT != "development":
    raise RuntimeError("ICP_DEV_AUTOLOGIN solo se permite en desarrollo.")


def _configured_networks(name: str) -> tuple:
    values = os.environ.get(name, "")
    try:
        return tuple(
            ipaddress.ip_network(value.strip(), strict=False)
            for value in values.split(",")
            if value.strip()
        )
    except ValueError as exc:
        raise RuntimeError(f"{name} contiene una dirección o red inválida.") from exc


def _configured_hosts() -> frozenset[str]:
    result = set()
    for value in os.environ.get("ICP_ALLOWED_HOSTS", "").split(","):
        host = value.strip().rstrip(".").lower()
        if not host:
            continue
        try:
            parsed = urlsplit("//" + host)
            if (
                parsed.hostname != host
                or parsed.port is not None
                or parsed.path
                or parsed.query
                or parsed.fragment
                or parsed.username
                or parsed.password
                or len(host) > 253
            ):
                raise ValueError
            if not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            ):
                raise ValueError
        except ValueError as exc:
            raise RuntimeError("ICP_ALLOWED_HOSTS contiene un host inválido.") from exc
        result.add(host)
    return frozenset(result)


TRUSTED_PROXIES = _configured_networks("ICP_TRUSTED_PROXIES")
ALLOWED_HOSTS = _configured_hosts()
LOGIN_LOCK_SECONDS = 10 if ENVIRONMENT == "development" else 900
