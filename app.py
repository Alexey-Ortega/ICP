import asyncio
import calendar
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from datetime import date, datetime, timedelta
from email import policy
from email.parser import BytesParser
from ipaddress import ip_address
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Form, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse, RedirectResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlcipher3 import dbapi2 as sqlcipher

from core.config import (
    ALLOWED_HOSTS,
    ATTEMPTS_PATH,
    AUTO_BACKUP_DIR,
    BASE_DIR,
    DATA_DIR,
    DEV_AUTOLOGIN,
    DB_PATH,
    ENVIRONMENT,
    INACTIVITY_SECONDS,
    LOGIN_LOCK_SECONDS,
    MANUAL_BACKUP_DIR,
    MAX_ACTIVE_SESSIONS,
    MAX_BACKUP_BYTES,
    MAX_FORM_BYTES,
    PRE_RESTORE_BACKUP_DIR,
    SECRET_PATH,
    SESSION_ABSOLUTE_SECONDS,
    TRUSTED_PROXIES,
)
from core.database import (
    LATEST_SCHEMA_VERSION,
    initialize_new_database,
    open_database,
    schema_version,
    validate_database,
)
from core.periods import move_period, period_bounds, period_for, previous_period
from services.journal import KINDS, journal_panel, welcome
from services.backups import create_daily_backup, create_named_backup, install_backup
from services.finances import period_metrics, save_category_budget, save_planned_savings
from services.planning import (
    add_card,
    add_card_purchase,
    card_panel_data,
    month_projection,
    record_card_payment,
    simulation_metrics,
    validate_card_alias,
)

TZ = ZoneInfo("America/Mexico_City")
MONTHS_ES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
if not SECRET_PATH.exists():
    SECRET_PATH.write_text(secrets.token_urlsafe(48), encoding="utf-8")
os.chmod(SECRET_PATH, 0o600)
SECRET = SECRET_PATH.read_bytes()
DEV_ACCESS = (
    ENVIRONMENT == "development"
    and DEV_AUTOLOGIN == "1"
    and (DATA_DIR == BASE_DIR / "data" / "pruebas" or bool(os.getenv("ICP_DATA_DIR")))
)
DEV_KEY = hmac.new(SECRET, b"icp-dev-database", hashlib.sha256).hexdigest() if DEV_ACCESS else None
SESSION_COOKIE = "icp_dev_session" if DEV_ACCESS else "icp_session"
CSRF_COOKIE = "icp_dev_csrf" if DEV_ACCESS else "icp_csrf"
logger = logging.getLogger("icp")
logger.setLevel(logging.INFO if ENVIRONMENT == "development" else logging.WARNING)
BACKUP_LOCK = threading.Lock()
REQUEST_LOCK = asyncio.Lock()

app = FastAPI(
    title="ICP",
    docs_url="/docs" if ENVIRONMENT == "development" else None,
    redoc_url="/redoc" if ENVIRONMENT == "development" else None,
    openapi_url="/openapi.json" if ENVIRONMENT == "development" else None,
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.globals["dev_access"] = DEV_ACCESS
sessions: dict[str, dict] = {}


def mx_today() -> date:
    return datetime.now(TZ).date()


def escape_key(key: str) -> str:
    return key.replace("'", "''")


def open_db(key: str, path: Path = DB_PATH):
    return open_database(path, key)


def init_db(key: str):
    initialize_new_database(DB_PATH, key)


def db_for_request(request: Request):
    sid = request.cookies.get(SESSION_COOKIE)
    rec = sessions.get(sid) if sid else None
    if not rec:
        return None
    now = datetime.now(TZ)
    created_at = rec.get("created_at", rec["last_seen"])
    if (
        (now - rec["last_seen"]).total_seconds() > INACTIVITY_SECONDS
        or (now - created_at).total_seconds() > SESSION_ABSOLUTE_SECONDS
    ):
        sessions.pop(sid, None)
        return None
    rec["last_seen"] = now
    try:
        connection = open_db(rec["key"])
        if schema_version(connection) < LATEST_SCHEMA_VERSION:
            connection.close()
            return None
        backup_date = mx_today().isoformat()
        if rec.get("backup_date") != backup_date:
            with BACKUP_LOCK:
                try:
                    create_daily_backup(DB_PATH, rec["key"], AUTO_BACKUP_DIR, backup_date)
                except (OSError, RuntimeError, ValueError, sqlcipher.DatabaseError) as exc:
                    logger.error("No se pudo crear el respaldo automático diario (%s).", type(exc).__name__)
                finally:
                    rec["backup_date"] = backup_date
        return connection
    except (sqlcipher.DatabaseError, FileNotFoundError):
        return None


def issue_csrf(request: Request) -> str:
    sid = request.cookies.get(SESSION_COOKIE)
    if sid and sid in sessions:
        raw = sid.encode()
    else:
        raw = request.cookies.get(CSRF_COOKIE, "").encode()
        if not raw:
            raw = secrets.token_urlsafe(24).encode()
    return hmac.new(SECRET, raw, hashlib.sha256).hexdigest()


def csrf_ok(request: Request) -> bool:
    sent = request.headers.get("x-csrf-token")
    if not sent:
        form = getattr(request, "_form", None)
        sent = form.get("_csrf") if form else None
    return bool(sent and hmac.compare_digest(sent, issue_csrf(request)))


def authenticated(request: Request) -> bool:
    con = db_for_request(request)
    if con:
        con.close()
        return True
    return False


def load_attempts() -> dict:
    if not ATTEMPTS_PATH.exists():
        return {"count": 0, "blocked_until": None}
    try:
        data = json.loads(ATTEMPTS_PATH.read_text(encoding="utf-8"))
        return {"count": int(data.get("count", 0)), "blocked_until": data.get("blocked_until")}
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("No se pudo leer el estado persistente de intentos de acceso.") from exc


def save_attempts(count: int, blocked_until: Optional[str]):
    temporary = ATTEMPTS_PATH.with_name(f".{ATTEMPTS_PATH.name}.{secrets.token_hex(6)}.tmp")
    try:
        temporary.write_text(
            json.dumps({"count": count, "blocked_until": blocked_until}),
            encoding="utf-8",
        )
        os.chmod(temporary, 0o600)
        os.replace(temporary, ATTEMPTS_PATH)
    finally:
        temporary.unlink(missing_ok=True)


def blocked_status() -> tuple[bool, int]:
    data = load_attempts()
    until = data["blocked_until"]
    if until:
        end = datetime.fromisoformat(until)
        now = datetime.now(TZ)
        if end.tzinfo is None:
            end = end.replace(tzinfo=TZ)
        if now < end:
            return True, max(1, int((end - now).total_seconds()))
        save_attempts(0, None)
    return False, 0


def password_strength(pw: str) -> bool:
    return (
        len(pw) >= 12
        and any(c.isupper() for c in pw)
        and any(c.islower() for c in pw)
        and any(c.isdigit() for c in pw)
        and any(not c.isalnum() for c in pw)
    )


def clean_text(value: str, max_length: int, allow_empty: bool = False) -> str:
    normalized = value.strip()
    if len(normalized) > max_length or (not allow_empty and not normalized):
        raise ValueError("Texto inválido.")
    return normalized


def request_is_secure(request: Request) -> bool:
    if request.url.scheme.lower() == "https":
        return True
    peer = request.client.host if request.client else ""
    try:
        proxy_ip = ip_address(peer)
    except ValueError:
        return False
    if not any(proxy_ip in network for network in TRUSTED_PROXIES):
        return False
    return request.headers.get("x-forwarded-proto", "").strip().lower() == "https"


def set_csrf_cookie(response, request):
    raw = request.cookies.get(CSRF_COOKIE)
    if not raw:
        raw = secrets.token_urlsafe(24)
    response.set_cookie(
        CSRF_COOKIE,
        raw,
        httponly=True,
        samesite="strict",
        secure=request_is_secure(request),
        path="/",
    )
    token = hmac.new(SECRET, raw.encode(), hashlib.sha256).hexdigest()
    return token


def ensure_csrf(request: Request) -> tuple[str, str]:
    raw = request.cookies.get(CSRF_COOKIE)
    if not raw:
        raw = secrets.token_urlsafe(24)
        cookies = getattr(request, "_cookies", None)
        if cookies is not None:
            cookies[CSRF_COOKIE] = raw
    token = hmac.new(SECRET, raw.encode(), hashlib.sha256).hexdigest()
    return raw, token


def make_session(key: str) -> str:
    now = datetime.now(TZ)
    for existing_sid, record in list(sessions.items()):
        created_at = record.get("created_at", record["last_seen"])
        if (
            (now - record["last_seen"]).total_seconds() > INACTIVITY_SECONDS
            or (now - created_at).total_seconds() > SESSION_ABSOLUTE_SECONDS
        ):
            sessions.pop(existing_sid, None)
    if len(sessions) >= MAX_ACTIVE_SESSIONS:
        oldest = sorted(sessions, key=lambda item: sessions[item]["last_seen"])
        for existing_sid in oldest[: len(sessions) - MAX_ACTIVE_SESSIONS + 1]:
            sessions.pop(existing_sid, None)
    sid = secrets.token_urlsafe(32)
    sessions[sid] = {"key": key, "last_seen": now, "created_at": now}
    return sid


def login_response(key: str, request: Request):
    sid = make_session(key)
    r = RedirectResponse("/app", status_code=303)
    r.set_cookie(
        SESSION_COOKIE,
        sid,
        httponly=True,
        samesite="strict",
        secure=request_is_secure(request),
        max_age=INACTIVITY_SECONDS,
        path="/",
    )
    return r


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    s = f"{cents // 100:,}.{cents % 100:02d}".replace(",", ",")
    return sign + "$" + s


templates.env.filters["money"] = money
templates.env.filters["month_es"] = lambda month: MONTHS_ES[month - 1]


def decimal_amount(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


templates.env.filters["decimal_amount"] = decimal_amount


def parse_cents(raw: str) -> int:
    if len(raw) > 64:
        raise ValueError("Monto fuera de rango")
    try:
        amount = Decimal(raw.replace(",", "").replace("$", "").strip())
    except InvalidOperation as exc:
        raise ValueError("Monto invalido") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("El monto debe ser un numero finito no negativo")
    maximum_cents = 9_223_372_036_854_775_807
    if amount > Decimal(maximum_cents) / 100:
        raise ValueError("Monto fuera de rango")
    cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents > maximum_cents:
        raise ValueError("Monto fuera de rango")
    return cents


def period_query(request: Request) -> tuple[date, date]:
    start = request.query_params.get("start")
    if start:
        try:
            return period_bounds(start)
        except ValueError:
            pass
    return period_for(mx_today())


def base_context(request: Request, con):
    start, end = period_query(request)
    preferences = con.execute(
        "SELECT * FROM app_preferences WHERE id=1"
    ).fetchone()
    tx = con.execute(
        "SELECT t.*, EXISTS(SELECT 1 FROM fixed_payments WHERE tx_id=t.id) AS is_fixed FROM transactions t WHERE date >= ? AND date <= ? ORDER BY date DESC, id DESC",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    incomes = sum(r["amount_cents"] for r in tx if r["kind"] == "income")
    expenses = sum(r["amount_cents"] for r in tx if r["kind"] == "expense")
    category_rows = con.execute(
        """
        SELECT category, SUM(amount_cents) total
        FROM transactions
        WHERE kind='expense' AND NOT EXISTS (SELECT 1 FROM goal_contributions WHERE tx_id=transactions.id) AND date>=? AND date<=?
        GROUP BY category_key(category) ORDER BY total DESC
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    top_category = category_rows[0]["category"] if category_rows else "Sin gastos"
    top_amount = category_rows[0]["total"] if category_rows else 0
    metrics = period_metrics(con, start, end, mx_today())
    previous_start, previous_end = previous_period(start)
    previous_metrics = period_metrics(con, previous_start, previous_end, mx_today())
    prior_rows = con.execute(
        """SELECT date,kind,description,amount_cents FROM transactions
           WHERE date BETWEEN ? AND ? ORDER BY date DESC,id DESC LIMIT 50""",
        (previous_start.isoformat(), previous_end.isoformat()),
    ).fetchall()
    previous_comparison = metrics["expenses"] - previous_metrics["expenses"]

    month_start = date(start.year, start.month, 1)
    if start.month == 1:
        prev_month_year, prev_month = start.year - 1, 12
    else:
        prev_month_year, prev_month = start.year, start.month - 1
    month_end = date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
    if (start.year, start.month) == (mx_today().year, mx_today().month):
        month_end = min(month_end, mx_today())
    previous_month_start = date(prev_month_year, prev_month, 1)
    previous_month_end = date(prev_month_year, prev_month, calendar.monthrange(prev_month_year, prev_month)[1])
    if (start.year, start.month) == (mx_today().year, mx_today().month):
        previous_month_end = date(
            prev_month_year,
            prev_month,
            min(mx_today().day, calendar.monthrange(prev_month_year, prev_month)[1]),
        )
    month_expense = con.execute(
        "SELECT COALESCE(SUM(amount_cents),0) total FROM transactions "
        "WHERE kind='expense' AND NOT EXISTS (SELECT 1 FROM goal_contributions WHERE tx_id=transactions.id) AND date>=? AND date<=?",
        (month_start.isoformat(), month_end.isoformat()),
    ).fetchone()["total"]
    previous_month_expense = con.execute(
        "SELECT COALESCE(SUM(amount_cents),0) total FROM transactions "
        "WHERE kind='expense' AND NOT EXISTS (SELECT 1 FROM goal_contributions WHERE tx_id=transactions.id) AND date>=? AND date<=?",
        (previous_month_start.isoformat(), previous_month_end.isoformat()),
    ).fetchone()["total"]
    if end < mx_today():
        elapsed_days = (end - start).days + 1
    elif start > mx_today():
        elapsed_days = 0
    else:
        elapsed_days = (mx_today() - start).days + 1
    consumption_expense = max(0, expenses - metrics["goal_contributions"])
    average_daily = (
        consumption_expense // elapsed_days if consumption_expense >= 0 else -((-consumption_expense) // elapsed_days)
    ) if elapsed_days else None
    saved_total = con.execute(
        "SELECT COALESCE(SUM(amount_cents),0) total FROM goal_contributions"
    ).fetchone()["total"]
    income_saved_percent = (
        metrics["goal_contributions"] * 100 // incomes if incomes > 0 else 0
    )
    history = con.execute(
        "SELECT date, kind, amount_cents, category FROM transactions ORDER BY date DESC, id DESC LIMIT 3000"
    ).fetchall()
    history_periods = {}
    for row in history:
        row_date = date.fromisoformat(row["date"])
        period_start, period_end = period_for(row_date)
        key = period_start.isoformat()
        item = history_periods.setdefault(
            key, {"start": period_start, "end": period_end, "income": 0, "expenses": 0}
        )
        item["income" if row["kind"] == "income" else "expenses"] += row["amount_cents"]
    history_periods = sorted(history_periods.values(), key=lambda item: item["start"], reverse=True)[:12]
    fixed = con.execute("SELECT * FROM fixed_expenses WHERE archived=0 ORDER BY due_day, name").fetchall()
    year, month = start.year, start.month
    fixed_items = []
    for f in fixed:
        due_day = min(f["due_day"], calendar.monthrange(year, month)[1])
        due = date(year, month, due_day)
        if due < start or due > end:
            continue
        pay = con.execute(
            "SELECT * FROM fixed_payments WHERE fixed_id=? AND year=? AND month=?",
            (f["id"], year, month),
        ).fetchone()
        fixed_items.append({"row": f, "due": due, "paid": bool(pay)})
    goals = con.execute(
        """
        SELECT g.*,
          COALESCE((SELECT SUM(amount_cents) FROM goal_contributions c WHERE c.goal_id=g.id),0) saved
        FROM goals g WHERE g.archived=0 ORDER BY g.id DESC
        """
    ).fetchall()
    today_start, _ = period_for(mx_today())
    return {
        "request": request,
        "csrf": issue_csrf(request),
        "preferences": preferences,
        "new_transaction_id": request.query_params.get("new_tx", ""),
        "start": start,
        "end": end,
        "today": mx_today(),
        "today_start": today_start,
        "move_start_prev": move_period(start, -1).isoformat(),
        "move_start_next": move_period(start, 1).isoformat(),
        "tx": tx,
        "income": incomes,
        "expense": expenses,
        "balance": metrics["balance"],
        "previous_end": previous_end,
        "prior_rows": prior_rows,
        "metrics": metrics,
        **welcome(metrics, mx_today()),
        "previous_metrics": previous_metrics,
        "previous_start": previous_start,
        "previous_comparison": previous_comparison,
        "month_expense": month_expense,
        "previous_month_expense": previous_month_expense,
        "month_comparison": month_expense - previous_month_expense,
        "savings_change": metrics["goal_contributions"] - previous_metrics["goal_contributions"],
        "average_daily": average_daily,
        "saved_total": saved_total,
        "income_saved_percent": income_saved_percent,
        "history_periods": history_periods,
        "top_category": top_category,
        "top_amount": top_amount,
        "fixed_items": fixed_items,
        "month_first": start.replace(day=1).isoformat(),
        "month_last": start.replace(day=calendar.monthrange(year, month)[1]).isoformat(),
        "archived_fixed": con.execute("SELECT id,name FROM fixed_expenses WHERE archived=1 ORDER BY name").fetchall(),
        "archived_goals": con.execute("SELECT id,name FROM goals WHERE archived=1 ORDER BY name").fetchall(),
        "goals": goals,
    }


@app.middleware("http")
async def protect(request: Request, call_next):
    peer = request.client.host if request.client else ""
    parsed_host = None
    try:
        parsed_host = urlsplit("//" + request.headers.get("host", ""))
        host = (parsed_host.hostname or "").rstrip(".").lower()
        parsed_host.port
        valid_host_header = not (
            parsed_host.username
            or parsed_host.password
            or parsed_host.path
            or parsed_host.query
            or parsed_host.fragment
        )
    except ValueError:
        host = ""
        valid_host_header = False
    try:
        local_peer = ip_address(peer).is_loopback
    except ValueError:
        local_peer = False
    try:
        local_host = host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        local_host = host == "localhost"
    if not local_peer or not valid_host_header or not (local_host or host in ALLOWED_HOSTS):
        return PlainTextResponse("ICP solo acepta conexiones locales.", status_code=403)
    async with REQUEST_LOCK:
        if DEV_ACCESS and request.url.path in {"/", "/login", "/setup"}:
            if request.method != "GET":
                return RedirectResponse("/", status_code=303)
            if not DB_PATH.exists():
                init_db(DEV_KEY)
            if authenticated(request):
                return RedirectResponse("/app", status_code=303)
            try:
                validate_database(DB_PATH, DEV_KEY)
            except (RuntimeError, ValueError, sqlcipher.DatabaseError):
                return PlainTextResponse("No se pudo abrir la base de pruebas. Verifica su archivo session_secret y la versión del esquema.", status_code=409)
            return login_response(DEV_KEY, request)
        if request.method == "POST":
            is_multipart = request.headers.get("content-type", "").lower().startswith("multipart/form-data")
            if is_multipart:
                if request.url.path != "/restore" or not csrf_ok(request):
                    return PlainTextResponse("CSRF invalido", status_code=403)
            else:
                content_length = request.headers.get("content-length")
                if content_length:
                    try:
                        declared_length = int(content_length)
                        if declared_length < 0:
                            return PlainTextResponse("Longitud de solicitud inválida.", status_code=400)
                        if declared_length > MAX_FORM_BYTES:
                            return PlainTextResponse("La solicitud supera el límite permitido.", status_code=413)
                    except ValueError:
                        return PlainTextResponse("Longitud de solicitud inválida.", status_code=400)
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > MAX_FORM_BYTES:
                        return PlainTextResponse("La solicitud supera el límite permitido.", status_code=413)
                request._body = bytes(body)
                form = await request.form()
                request._form = form
                if not csrf_ok(request):
                    return PlainTextResponse("CSRF invalido", status_code=403)
        response = await call_next(request)
        sid = request.cookies.get(SESSION_COOKIE)
        rec = sessions.get(sid) if sid else None
        if rec:
            now = datetime.now(TZ)
            created_at = rec.get("created_at", rec["last_seen"])
            if (
                (now - rec["last_seen"]).total_seconds() <= INACTIVITY_SECONDS
                and (now - created_at).total_seconds() <= SESSION_ABSOLUTE_SECONDS
            ):
                response.set_cookie(
                    SESSION_COOKIE,
                    sid,
                    httponly=True,
                    samesite="strict",
                    secure=request_is_secure(request),
                    max_age=INACTIVITY_SECONDS,
                    path="/",
                )
        return response


@app.exception_handler(RequestValidationError)
async def invalid_request_handler(request: Request, exc: RequestValidationError):
    _ = request, exc
    return JSONResponse({"detail": "Datos inválidos."}, status_code=422)


@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    if authenticated(request):
        return RedirectResponse("/app", status_code=303)
    if not DB_PATH.exists():
        r = RedirectResponse("/setup", status_code=303)
        set_csrf_cookie(r, request)
        return r
    r = RedirectResponse("/login", status_code=303)
    set_csrf_cookie(r, request)
    return r


@app.get("/setup", response_class=HTMLResponse)
async def setup_get(request: Request):
    if DB_PATH.exists():
        return RedirectResponse("/login", status_code=303)
    _, token = ensure_csrf(request)
    r = templates.TemplateResponse(request, "setup.html", {"csrf": token, "error": None})
    set_csrf_cookie(r, request)
    return r


@app.post("/setup")
async def setup_post(
    request: Request,
    password: str = Form(..., max_length=1024),
    password_confirm: str = Form(..., max_length=1024),
):
    if DB_PATH.exists():
        return RedirectResponse("/login", status_code=303)
    if password != password_confirm:
        _, token = ensure_csrf(request)
        r = templates.TemplateResponse(request, "setup.html", {"csrf": token, "error": "Las contrasenas no coinciden."})
        set_csrf_cookie(r, request)
        return r
    if not password_strength(password):
        _, token = ensure_csrf(request)
        r = templates.TemplateResponse(request, "setup.html", {"csrf": token, "error": "Usa 12+ caracteres con mayuscula, minuscula, numero y simbolo."})
        set_csrf_cookie(r, request)
        return r
    init_db(password)
    save_attempts(0, None)
    r = login_response(password, request)
    set_csrf_cookie(r, request)
    return r


@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    if not DB_PATH.exists():
        return RedirectResponse("/setup", status_code=303)
    blocked, seconds = blocked_status()
    _, token = ensure_csrf(request)
    r = templates.TemplateResponse(request, "login.html", {
        "csrf": token,
        "blocked": blocked,
        "seconds": seconds,
        "error": None,
    })
    set_csrf_cookie(r, request)
    return r


@app.post("/login")
async def login_post(request: Request, password: str = Form(..., max_length=1024)):
    blocked, seconds = blocked_status()
    if blocked:
        _, token = ensure_csrf(request)
        r = templates.TemplateResponse(request, "login.html", {"csrf": token, "blocked": True, "seconds": seconds, "error": "Demasiados intentos."})
        set_csrf_cookie(r, request)
        return r
    con = None
    try:
        con = open_db(password)
        con.execute("SELECT id FROM icp_meta LIMIT 1").fetchone()
        version = schema_version(con)
    except sqlcipher.DatabaseError:
        attempts = load_attempts()
        count = attempts["count"] + 1
        blocked_until = None
        if count >= 5:
            blocked_until = (datetime.now(TZ) + timedelta(seconds=LOGIN_LOCK_SECONDS)).isoformat()
        save_attempts(count, blocked_until)
        _, token = ensure_csrf(request)
        r = templates.TemplateResponse(request, "login.html", {
            "csrf": token,
            "blocked": count >= 5,
            "seconds": LOGIN_LOCK_SECONDS if count >= 5 else 0,
            "error": f"Clave incorrecta. Intento {count} de 5.",
        })
        set_csrf_cookie(r, request)
        return r
    finally:
        if con:
            con.close()
    if version < LATEST_SCHEMA_VERSION:
        _, token = ensure_csrf(request)
        r = templates.TemplateResponse(request, "login.html", {
            "csrf": token,
            "blocked": False,
            "seconds": 0,
            "error": (
                "La base requiere una migración compatible antes de usar ICP. "
                "Detén el servidor y ejecuta: .venv/bin/python scripts/migrate.py"
            ),
        })
        set_csrf_cookie(r, request)
        return r
    save_attempts(0, None)
    r = login_response(password, request)
    set_csrf_cookie(r, request)
    return r


@app.post("/logout")
async def logout(request: Request):
    sid = request.cookies.get(SESSION_COOKIE)
    if sid:
        sessions.pop(sid, None)
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        samesite="strict",
        secure=request_is_secure(request),
        path="/",
    )
    set_csrf_cookie(r, request)
    return r


@app.get("/app", response_class=HTMLResponse)
async def app_main(request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = db_for_request(request)
    ctx = base_context(request, con)
    con.close()
    if request.headers.get("hx-request") == "true":
        r = templates.TemplateResponse(request, "main_fragment.html", ctx)
        set_csrf_cookie(r, request)
        return r
    r = templates.TemplateResponse(request, "index.html", ctx)
    set_csrf_cookie(r, request)
    return r


@app.get("/panel/{name}", response_class=HTMLResponse)
async def panel(name: str, request: Request):
    if not authenticated(request):
        return PlainTextResponse("Sesion expirada", status_code=401)
    con = db_for_request(request)
    ctx = base_context(request, con)
    if name == "calendario":
        raw_month = request.query_params.get("month", "")
        try:
            year, month = (int(value) for value in raw_month.split("-", 1))
            if not 1 <= month <= 12 or not 1 <= year <= 9999:
                raise ValueError
            ctx["calendar_month"] = date(year, month, 1)
        except ValueError:
            ctx["calendar_month"] = ctx["start"].replace(day=1)
    if name == "tarjetas":
        ctx["cards"] = card_panel_data(con)
    elif name == "proyeccion":
        ctx["projection"] = month_projection(con, mx_today())
    elif name == "simular":
        try:
            amount_cents = parse_cents(request.query_params.get("amount", ""))
            description = request.query_params.get("description", "").strip()
            if amount_cents <= 0 or len(description) > 120:
                raise ValueError
        except ValueError:
            con.close()
            return PlainTextResponse("Importe o descripción de simulación inválidos.", status_code=400)
        ctx["simulation"] = simulation_metrics(
            con, ctx["start"], ctx["end"], mx_today(), amount_cents
        )
        ctx["simulation_amount"] = amount_cents
        ctx["simulation_description"] = description or "Compra"
        ctx["simulation_id"] = secrets.token_urlsafe(24)
    journal_panel(con, ctx, name)
    con.close()
    template_name = {
        "estadisticas": "panels/estadisticas.html",
        "cierre": "panels/cierre.html",
        "patrimonio": "panels/patrimonio.html",
        "gastos": "panels/gastos.html",
        "metas": "panels/metas.html",
        "fijos": "panels/fijos.html",
        "resumen": "panels/resumen.html",
        "respaldos": "panels/respaldos.html",
        "presupuestos": "panels/presupuestos.html",
        "historial": "panels/historial.html",
        "comparar": "panels/comparar.html",
        "ahorro": "panels/ahorro.html",
        "calendario": "panels/calendario.html",
        "tarjetas": "panels/tarjetas.html",
        "proyeccion": "panels/proyeccion.html",
        "simular": "panels/simular.html",
        "ayuda": "panels/ayuda.html",
    }.get(name)
    if not template_name:
        return PlainTextResponse("Comando desconocido", status_code=404)
    r = templates.TemplateResponse(request, template_name, ctx)
    set_csrf_cookie(r, request)
    return r


def redirect_app(request: Request, new_tx_id: Optional[int] = None):
    start = request.query_params.get("start")
    url = "/app"
    if start:
        url += "?start=" + start
    if new_tx_id is not None:
        url += ("&" if "?" in url else "?") + "new_tx=" + str(new_tx_id)
    return RedirectResponse(url, status_code=303)


@app.post("/tx/create")
async def tx_create(
    request: Request,
    kind: str = Form(..., max_length=16),
    amount: str = Form(..., max_length=64),
    category: str = Form(..., max_length=60),
    description: str = Form(..., max_length=240),
    date_value: str = Form(..., alias="date", max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    if kind not in ("income", "expense"):
        return PlainTextResponse("Tipo invalido", status_code=400)
    try:
        cents = parse_cents(amount)
        d = date.fromisoformat(date_value)
        category = clean_text(category, 60, allow_empty=True)
        description = clean_text(description, 240, allow_empty=True)
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    cursor = con.execute(
        "INSERT INTO transactions(kind,amount_cents,category,description,date) VALUES(?,?,?,?,?)",
        (kind, cents, category.strip() or ("Ingreso" if kind == "income" else "General"), description.strip(), d.isoformat()),
    )
    tx_id = cursor.lastrowid
    con.commit()
    con.close()
    return redirect_app(request, tx_id)


@app.post("/tx/{tx_id}/edit")
async def tx_edit(
    tx_id: int,
    request: Request,
    kind: str = Form(..., max_length=16),
    amount: str = Form(..., max_length=64),
    category: str = Form(..., max_length=60),
    description: str = Form(..., max_length=240),
    date_value: str = Form(..., alias="date", max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    if kind not in ("income", "expense"):
        return PlainTextResponse("Tipo invalido", status_code=400)
    try:
        cents = parse_cents(amount)
        d = date.fromisoformat(date_value)
        category = clean_text(category, 60)
        description = clean_text(description, 240, allow_empty=True)
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    linked_goal = con.execute(
        "SELECT id FROM goal_contributions WHERE tx_id=?",
        (tx_id,),
    ).fetchall()
    linked_fixed = con.execute(
        "SELECT year,month FROM fixed_payments WHERE tx_id=?",
        (tx_id,),
    ).fetchall()
    linked_card_payment = con.execute(
        "SELECT id FROM card_payments WHERE tx_id=?", (tx_id,)
    ).fetchone()
    if linked_card_payment:
        con.close()
        return PlainTextResponse("El movimiento es un pago de tarjeta; no se puede editar desde gastos.", status_code=400)
    if linked_fixed and (d.year, d.month) != (linked_fixed[0]["year"], linked_fixed[0]["month"]):
        con.close()
        return PlainTextResponse("El pago debe permanecer en su mes. Desmarca el fijo y págalo en el mes correcto.", status_code=400)
    if (linked_goal or linked_fixed) and kind != "expense":
        con.close()
        return PlainTextResponse("Los movimientos generados deben permanecer como gastos.", status_code=400)
    con.execute(
        "UPDATE transactions SET kind=?,amount_cents=?,category=?,description=?,date=? WHERE id=?",
        (kind, cents, category.strip(), description.strip(), d.isoformat(), tx_id),
    )
    if linked_goal:
        con.execute(
            "UPDATE goal_contributions SET amount_cents=?,date=?,description=? WHERE tx_id=?",
            (cents, d.isoformat(), description.strip(), tx_id),
        )
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/tx/{tx_id}/delete")
async def tx_delete(tx_id: int, request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = db_for_request(request)
    if con.execute("SELECT 1 FROM card_payments WHERE tx_id=?", (tx_id,)).fetchone():
        con.close()
        return PlainTextResponse("El movimiento es un pago de tarjeta; no se puede borrar desde gastos.", status_code=400)
    con.execute("DELETE FROM fixed_payments WHERE tx_id=?", (tx_id,))
    con.execute("DELETE FROM goal_contributions WHERE tx_id=?", (tx_id,))
    con.execute("DELETE FROM transactions WHERE id=?", (tx_id,))
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/fixed/create")
async def fixed_create(
    request: Request,
    name: str = Form(..., max_length=120),
    category: str = Form(..., max_length=60),
    amount: str = Form(..., max_length=64),
    due_day: int = Form(...),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        cents = parse_cents(amount)
        name = clean_text(name, 120)
        category = clean_text(category, 60, allow_empty=True)
        if due_day < 1 or due_day > 31:
            raise ValueError
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    con.execute(
        "INSERT INTO fixed_expenses(name,category,amount_cents,due_day) VALUES(?,?,?,?)",
        (name.strip(), category.strip() or "Fijos", cents, due_day),
    )
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/fixed/{fixed_id}/edit")
async def fixed_edit(
    fixed_id: int,
    request: Request,
    name: str = Form(..., max_length=120),
    category: str = Form(..., max_length=60),
    amount: str = Form(..., max_length=64),
    due_day: int = Form(...),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        cents = parse_cents(amount)
        name = clean_text(name, 120)
        category = clean_text(category, 60)
        if due_day < 1 or due_day > 31:
            raise ValueError
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    con.execute(
        "UPDATE fixed_expenses SET name=?,category=?,amount_cents=?,due_day=? WHERE id=?",
        (name.strip(), category.strip(), cents, due_day, fixed_id),
    )
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/fixed/{fixed_id}/delete")
@app.post("/fixed/{fixed_id}/reactivate")
async def fixed_archive(fixed_id: int, request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = db_for_request(request)
    archived = int(request.url.path.endswith("/delete"))
    con.execute("UPDATE fixed_expenses SET archived=? WHERE id=?", (archived, fixed_id))
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/fixed/{fixed_id}/toggle")
async def fixed_toggle(fixed_id: int, request: Request, year: int = Form(...), month: int = Form(...)):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    if not 1 <= year <= 9999 or not 1 <= month <= 12:
        return PlainTextResponse("Periodo inválido", status_code=400)
    period_start, period_end = period_query(request)
    if (year, month) != (period_start.year, period_start.month):
        return PlainTextResponse("El fijo no pertenece a la quincena seleccionada.", status_code=400)
    con = db_for_request(request)
    fixed = con.execute("SELECT * FROM fixed_expenses WHERE id=? AND archived=0", (fixed_id,)).fetchone()
    if not fixed:
        con.close()
        return PlainTextResponse("Fijo no encontrado", status_code=404)
    due_day = min(fixed["due_day"], calendar.monthrange(year, month)[1])
    due = date(year, month, due_day)
    if not period_start <= due <= period_end:
        con.close()
        return PlainTextResponse("El fijo no vence en la quincena seleccionada.", status_code=400)
    pay = con.execute(
        "SELECT * FROM fixed_payments WHERE fixed_id=? AND year=? AND month=?",
        (fixed_id, year, month),
    ).fetchone()
    tx_id = None
    if pay:
        if pay["tx_id"]:
            con.execute("DELETE FROM transactions WHERE id=?", (pay["tx_id"],))
        con.execute("DELETE FROM fixed_payments WHERE id=?", (pay["id"],))
    else:
        cur = con.execute(
            "INSERT INTO transactions(kind,amount_cents,category,description,date) VALUES(?,?,?,?,?)",
            ("expense", fixed["amount_cents"], fixed["category"], "Pago fijo: " + fixed["name"], due.isoformat()),
        )
        tx_id = cur.lastrowid
        con.execute(
            "INSERT INTO fixed_payments(fixed_id,year,month,tx_id) VALUES(?,?,?,?)",
            (fixed_id, year, month, tx_id),
        )
    con.commit()
    con.close()
    if request.headers.get("hx-request") == "true":
        con = db_for_request(request)
        ctx = base_context(request, con)
        if tx_id is not None:
            ctx["new_transaction_id"] = str(tx_id)
        con.close()
        r = templates.TemplateResponse(request, "main_fragment.html", ctx)
        set_csrf_cookie(r, request)
        return r
    return redirect_app(request, tx_id)


@app.post("/goals/create")
async def goal_create(
    request: Request,
    name: str = Form(..., max_length=120),
    target: str = Form(..., max_length=64),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        cents = parse_cents(target)
        name = clean_text(name, 120)
        if cents == 0:
            raise ValueError
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    con.execute(
        "INSERT INTO goals(name,target_cents,created_at) VALUES(?,?,?)",
        (name.strip(), cents, mx_today().isoformat()),
    )
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/goals/{goal_id}/delete")
@app.post("/goals/{goal_id}/reactivate")
async def goals_archive(goal_id: int, request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = db_for_request(request)
    archived = int(request.url.path.endswith("/delete"))
    con.execute("UPDATE goals SET archived=? WHERE id=?", (archived, goal_id))
    con.commit()
    con.close()
    return redirect_app(request)


@app.post("/goals/{goal_id}/contribute")
async def goal_contribute(
    goal_id: int,
    request: Request,
    amount: str = Form(..., max_length=64),
    date_value: str = Form(..., alias="date", max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        cents = parse_cents(amount)
        d = date.fromisoformat(date_value)
    except ValueError:
        return PlainTextResponse("Datos invalidos", status_code=400)
    con = db_for_request(request)
    goal = con.execute("SELECT * FROM goals WHERE id=? AND archived=0", (goal_id,)).fetchone()
    if not goal:
        con.close()
        return PlainTextResponse("Meta no encontrada", status_code=404)
    cur = con.execute(
        "INSERT INTO transactions(kind,amount_cents,category,description,date) VALUES(?,?,?,?,?)",
        ("expense", cents, "Meta", "Abono: " + goal["name"], d.isoformat()),
    )
    tx_id = cur.lastrowid
    con.execute(
        "INSERT INTO goal_contributions(goal_id,amount_cents,date,description,tx_id) VALUES(?,?,?,?,?)",
        (goal_id, cents, d.isoformat(), "Abono a " + goal["name"], tx_id),
    )
    con.commit()
    con.close()
    return redirect_app(request, tx_id)


@app.post("/budgets/set")
async def budget_set(
    request: Request,
    category: str = Form(..., max_length=60),
    amount: str = Form(..., max_length=64),
    start_value: str = Form(..., alias="start", max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        selected = date.fromisoformat(start_value)
        period_start, _ = period_for(selected)
        cents = parse_cents(amount)
        category = clean_text(category, 60)
    except ValueError as exc:
        return PlainTextResponse(f"Datos invalidos: {exc}", status_code=400)
    session = sessions.get(request.cookies.get(SESSION_COOKIE))
    if not session:
        return RedirectResponse("/login", status_code=303)
    con = open_db(session["key"])
    try:
        save_category_budget(con, period_start, category, cents)
    finally:
        con.close()
    return redirect_app(request)


@app.post("/savings/plan")
async def savings_plan(
    request: Request,
    amount: str = Form(..., max_length=64),
    start_value: str = Form(..., alias="start", max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        selected = date.fromisoformat(start_value)
        period_start, _ = period_for(selected)
        cents = parse_cents(amount)
    except ValueError as exc:
        return PlainTextResponse(f"Datos invalidos: {exc}", status_code=400)
    session = sessions.get(request.cookies.get(SESSION_COOKIE))
    if not session:
        return RedirectResponse("/login", status_code=303)
    con = open_db(session["key"])
    save_planned_savings(con, period_start, cents)
    con.close()
    return redirect_app(request)


@app.post("/cards/create")
async def card_create(
    request: Request,
    alias: str = Form(..., max_length=60),
    limit: str = Form(..., max_length=64),
    cutoff_day: int = Form(...),
    payment_day: int = Form(...),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = None
    try:
        cents = parse_cents(limit)
        con = db_for_request(request)
        add_card(con, alias, cents, cutoff_day, payment_day)
        con.close()
    except (ValueError, sqlcipher.IntegrityError) as exc:
        if con:
            con.close()
        return PlainTextResponse(f"Tarjeta inválida: {exc}", status_code=400)
    return redirect_app(request)


@app.post("/cards/{card_id}/edit")
async def card_edit(
    card_id: int,
    request: Request,
    alias: str = Form(..., max_length=60),
    limit: str = Form(..., max_length=64),
    cutoff_day: int = Form(...),
    payment_day: int = Form(...),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = None
    try:
        limit_cents = parse_cents(limit)
        alias = validate_card_alias(alias)
        if not 1 <= cutoff_day <= 31 or not 1 <= payment_day <= 31:
            raise ValueError("Fechas inválidas.")
        con = db_for_request(request)
        outstanding = sum(card["outstanding"] for card in card_panel_data(con) if card["row"]["id"] == card_id)
        exists = con.execute("SELECT 1 FROM credit_cards WHERE id=?", (card_id,)).fetchone()
        if not exists:
            con.close()
            return PlainTextResponse("Tarjeta no encontrada.", status_code=404)
        if limit_cents < outstanding:
            con.close()
            return PlainTextResponse("El límite no puede ser menor que el saldo pendiente.", status_code=400)
        con.execute(
            "UPDATE credit_cards SET alias=?,limit_cents=?,cutoff_day=?,payment_day=? WHERE id=?",
            (alias.strip(), limit_cents, cutoff_day, payment_day, card_id),
        )
        con.commit()
        con.close()
    except (ValueError, sqlcipher.IntegrityError) as exc:
        if con:
            con.close()
        return PlainTextResponse(f"Tarjeta inválida: {exc}", status_code=400)
    return redirect_app(request)


@app.post("/cards/{card_id}/purchase")
async def card_purchase(
    card_id: int,
    request: Request,
    description: str = Form(..., max_length=120),
    amount: str = Form(..., max_length=64),
    purchase_date: str = Form(..., max_length=10),
    installment_count: int = Form(1),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = None
    try:
        cents = parse_cents(amount)
        day = date.fromisoformat(purchase_date)
        con = db_for_request(request)
        add_card_purchase(con, card_id, description, cents, day, installment_count)
        con.close()
    except ValueError as exc:
        if con:
            con.close()
        return PlainTextResponse(f"Compra inválida: {exc}", status_code=400)
    return redirect_app(request)


@app.post("/cards/{card_id}/payment")
async def card_payment(
    card_id: int,
    request: Request,
    amount: str = Form(..., max_length=64),
    payment_date: str = Form(..., max_length=10),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    con = None
    try:
        cents = parse_cents(amount)
        day = date.fromisoformat(payment_date)
        con = db_for_request(request)
        tx_id = record_card_payment(con, card_id, cents, day)
        con.close()
    except ValueError as exc:
        if con:
            con.close()
        return PlainTextResponse(f"Pago inválido: {exc}", status_code=400)
    return redirect_app(request, tx_id)


@app.post("/simulation/record")
async def simulation_record(
    request: Request,
    simulation_id: str = Form(..., max_length=64),
    amount: str = Form(..., max_length=64),
    description: str = Form(..., max_length=120),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    today = mx_today()
    if request.query_params.get("start") != period_for(today)[0].isoformat():
        return PlainTextResponse("Solo puedes registrar compras en la quincena actual.", status_code=409)
    try:
        cents = parse_cents(amount)
        label = description.strip() or "Compra"
        if cents <= 0 or not simulation_id or len(simulation_id) > 64 or len(label) > 120:
            raise ValueError("La confirmación de compra no es válida.")
        con = db_for_request(request)
        con.execute("BEGIN IMMEDIATE")
        existing = con.execute(
            "SELECT tx_id FROM purchase_simulations WHERE simulation_id=?",
            (simulation_id,),
        ).fetchone()
        if not existing:
            cursor = con.execute(
                """
                INSERT INTO transactions(kind,amount_cents,category,description,date)
                VALUES('expense',?,'Compra simulada',?,?)
                """,
                (cents, "Compra simulada: " + label, today.isoformat()),
            )
            con.execute(
                "INSERT INTO purchase_simulations(simulation_id,tx_id) VALUES(?,?)",
                (simulation_id, cursor.lastrowid),
            )
        con.commit()
        con.close()
    except ValueError as exc:
        if "con" in locals():
            con.close()
        return PlainTextResponse(str(exc), status_code=400)
    return redirect_app(request)


@app.get("/backup")
async def backup(request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    session = sessions.get(request.cookies.get(SESSION_COOKIE))
    if not session:
        return RedirectResponse("/login", status_code=303)
    path = create_named_backup(DB_PATH, session["key"], MANUAL_BACKUP_DIR, "manual")
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@app.post("/restore")
async def restore(request: Request):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    content_type = request.headers.get("content-type", "")
    try:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BACKUP_BYTES + 65536:
                return PlainTextResponse("El respaldo supera el límite de 256 MiB.", status_code=413)
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + bytes(body)
        )
        if not message.is_multipart():
            return PlainTextResponse("Formulario de restauración inválido.", status_code=400)
        password = None
        content = None
        for index, part in enumerate(message.iter_parts()):
            if index >= 3:
                return PlainTextResponse("Formulario de restauración inválido.", status_code=400)
            name = part.get_param("name", header="content-disposition")
            payload = part.get_payload(decode=True)
            if name == "password" and payload is not None:
                password = payload.decode("utf-8")
            elif name == "file" and payload is not None:
                content = payload
        if DEV_ACCESS:
            password = DEV_KEY
        if not password or len(password) > 1024 or content is None:
            return PlainTextResponse("Selecciona el respaldo y proporciona su contraseña.", status_code=400)
    except (UnicodeError, ValueError):
        return PlainTextResponse("Formulario de restauración inválido.", status_code=400)
    if len(content) > MAX_BACKUP_BYTES:
        return PlainTextResponse("El respaldo supera el límite de 256 MiB.", status_code=413)
    if content.startswith(b"SQLite format 3\x00"):
        return PlainTextResponse("El archivo parece una base sin cifrar; se rechazó sin guardarlo.", status_code=400)
    temp = DATA_DIR / ("restore-" + secrets.token_hex(8) + ".dbc")
    try:
        temp.write_bytes(content)
        os.chmod(temp, 0o600)
        validate_database(temp, password, require_latest=False)
        session = sessions.get(request.cookies.get(SESSION_COOKIE))
        if not session:
            return RedirectResponse("/login", status_code=303)
        install_backup(temp, DB_PATH, password, session["key"], PRE_RESTORE_BACKUP_DIR)
        sessions.clear()
        r = login_response(password, request)
        set_csrf_cookie(r, request)
        return r
    except (OSError, ValueError, RuntimeError, sqlcipher.DatabaseError) as exc:
        logger.error("Falló la restauración del respaldo (%s).", type(exc).__name__)
        return PlainTextResponse("No se pudo validar o restaurar el respaldo.", status_code=400)
    finally:
        temp.unlink(missing_ok=True)


@app.post("/journal/{name}")
async def journal_save(
    name: str,
    request: Request,
    note: str = Form("", max_length=500),
    kind: str = Form("", max_length=30),
    account: str = Form("", max_length=60),
    amount: str = Form("", max_length=64),
    remove: int = Form(0),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    if name not in ("patrimonio", "cierre"):
        return PlainTextResponse("Hoja desconocida", status_code=404)
    con = db_for_request(request)
    try:
        ctx = base_context(request, con)
        journal_panel(con, ctx, name)
        if name == "cierre":
            if ctx["start"] > mx_today() or len(note) > 500:
                return PlainTextResponse("Revisa la fecha y la nota.", status_code=400)
            saved = ctx["metrics"]["goal_contributions"]
            con.execute("INSERT OR REPLACE INTO journal_entries VALUES(?,?,?,?,?,?)",
                        (ctx["start"].isoformat(), note.strip(), mx_today().isoformat(),
                         ctx["income"], ctx["expense"] - saved, saved))
        elif remove:
            con.execute("DELETE FROM wealth_accounts WHERE id=?", (remove,))
            con.execute(
                """
                INSERT INTO wealth_snapshots(recorded_at,net_cents)
                SELECT ?,COALESCE(SUM(CASE WHEN kind='Deuda' THEN -cents ELSE cents END),0)
                FROM wealth_accounts
                """,
                (datetime.now(TZ).isoformat(timespec="seconds"),),
            )
        else:
            if kind not in KINDS or not 1 <= len(account.strip()) <= 60:
                return PlainTextResponse("Revisa la cuenta.", status_code=400)
            try:
                cents = parse_cents(amount)
            except ValueError:
                return PlainTextResponse("Revisa el saldo.", status_code=400)
            con.execute("""INSERT INTO wealth_accounts(kind,name,cents) VALUES(?,?,?)
                ON CONFLICT(kind,name) DO UPDATE SET cents=excluded.cents""", (kind, account.strip(), cents))
            con.execute(
                """
                INSERT INTO wealth_snapshots(recorded_at,net_cents)
                SELECT ?,COALESCE(SUM(CASE WHEN kind='Deuda' THEN -cents ELSE cents END),0)
                FROM wealth_accounts
                """,
                (datetime.now(TZ).isoformat(timespec="seconds"),),
            )
        con.commit()
        return RedirectResponse(f"/app?start={ctx['start'].isoformat()}&hoja={name}", status_code=303)
    finally:
        con.close()


@app.post("/preferences")
async def preferences_save(
    request: Request,
    night_mode: int = Form(0),
    sounds_enabled: int = Form(0),
    payday_first: int = Form(...),
    payday_second: int = Form(...),
    month: str = Form(..., max_length=7),
):
    if not authenticated(request):
        return RedirectResponse("/login", status_code=303)
    try:
        year, month_number = (int(value) for value in month.split("-", 1))
        date(year, month_number, 1)
        if (
            night_mode not in (0, 1)
            or sounds_enabled not in (0, 1)
            or not 1 <= payday_first <= 31
            or not 1 <= payday_second <= 31
        ):
            raise ValueError
    except ValueError:
        return PlainTextResponse("Revisa las preferencias y los días de pago.", status_code=400)
    con = db_for_request(request)
    try:
        con.execute(
            """
            UPDATE app_preferences
            SET night_mode=?,sounds_enabled=?,payday_first=?,payday_second=?
            WHERE id=1
            """,
            (night_mode, sounds_enabled, payday_first, payday_second),
        )
        con.commit()
    finally:
        con.close()
    start = request.query_params.get("start")
    destination = "/app"
    if start:
        destination += "?start=" + start
    destination += ("&" if "?" in destination else "?") + "hoja=calendario&month=" + month
    return RedirectResponse(destination, status_code=303)
