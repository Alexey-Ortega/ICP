import asyncio
import ipaddress
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import expect, sync_playwright
from sqlcipher3 import dbapi2 as sqlcipher

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "Ficticia-ICP-2026!"

sys.path.insert(0, str(ROOT))

import app
from core.database import (
    BASE_SCHEMA,
    LATEST_SCHEMA_VERSION,
    initialize_new_database,
    migrate_database_file,
    open_database,
    schema_version,
    validate_database,
)
from core.periods import move_period, period_bounds, period_for, remaining_days
from services.backups import create_daily_backup, encrypted_copy, install_backup
from services.finances import period_metrics, save_category_budget, save_planned_savings
from services.planning import (
    add_card,
    add_card_purchase,
    card_outstanding,
    distribute_installments,
    month_projection,
    next_card_due_date,
    record_card_payment,
    simulation_metrics,
)


def insert_tx(connection, kind, cents, category, description, tx_date):
    cursor = connection.execute(
        "INSERT INTO transactions(kind,amount_cents,category,description,date) VALUES(?,?,?,?,?)",
        (kind, cents, category, description, tx_date.isoformat()),
    )
    return cursor.lastrowid


def ensure_app_test_database():
    if app.DB_PATH.exists():
        validate_database(app.DB_PATH, PASSWORD)
    else:
        initialize_new_database(app.DB_PATH, PASSWORD)


def test_money_parser_and_period_edges():
    assert app.parse_cents("1.005") == 101
    assert app.parse_cents("1,234.56") == 123456
    assert app.decimal_amount(123456) == "1234.56"
    for raw in ("-1.00", "NaN", "Infinity", "not-money", "1e9999"):
        with pytest.raises(ValueError):
            app.parse_cents(raw)

    assert period_for(date(2024, 2, 15)) == (date(2024, 2, 1), date(2024, 2, 15))
    assert period_for(date(2024, 2, 29)) == (date(2024, 2, 16), date(2024, 2, 29))
    assert period_for(date(2023, 2, 28)) == (date(2023, 2, 16), date(2023, 2, 28))
    assert move_period(date(2024, 12, 16), 1) == date(2025, 1, 1)
    assert move_period(date(2025, 1, 1), -1) == date(2024, 12, 16)
    assert move_period(date(2026, 12, 1), -1) == date(2026, 11, 16)
    assert move_period(date(2024, 2, 1), 1) == date(2024, 2, 16)
    assert move_period(date(2024, 2, 29), -1) == date(2024, 2, 1)
    assert period_bounds("2000-02-29")[1] == date(2000, 2, 29)
    assert period_bounds("2024-02-20") == (date(2024, 2, 16), date(2024, 2, 29))
    assert remaining_days(date(2024, 2, 16), date(2024, 2, 29), date(2024, 2, 20)) == 10
    assert remaining_days(date(2024, 2, 1), date(2024, 2, 15), date(2024, 2, 16)) == 0


def test_sqlcipher_database_is_encrypted_and_rejects_wrong_keys(tmp_path):
    database = tmp_path / "fake-icp.dbc"
    initialize_new_database(database, PASSWORD)
    validate_database(database, PASSWORD)

    with pytest.raises(sqlite3.DatabaseError):
        sqlite = sqlite3.connect(database)
        try:
            sqlite.execute("SELECT name FROM sqlite_master").fetchall()
        finally:
            sqlite.close()

    wrong = sqlcipher.connect(database)
    wrong.execute("PRAGMA key='Clave-incorrecta-2026!'")
    with pytest.raises(sqlcipher.DatabaseError):
        wrong.execute("SELECT name FROM sqlite_master").fetchall()
    wrong.close()

    connection = open_database(database, PASSWORD)
    assert schema_version(connection) == LATEST_SCHEMA_VERSION
    connection.close()


def test_login_does_not_echo_password_and_rejects_nonlocal_clients():
    initialize_new_database(app.DB_PATH, PASSWORD)

    async def exercise_routes():
        local_transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41000))
        async with httpx.AsyncClient(transport=local_transport, base_url="http://127.0.0.1") as client:
            login_page = await client.get("/login")
            csrf = re.search(r'name="_csrf" value="([^"]+)"', login_page.text).group(1)
            wrong_password = "NoEcho-Password-123!"
            response = await client.post(
                "/login",
                data={"password": wrong_password, "_csrf": csrf},
                follow_redirects=False,
            )
            assert response.status_code == 200
            assert wrong_password not in response.text
            assert "type=\"password\"" in login_page.text

        remote_transport = httpx.ASGITransport(app=app.app, client=("203.0.113.8", 41001))
        async with httpx.AsyncClient(transport=remote_transport, base_url="http://127.0.0.1") as client:
            response = await client.get("/")
            assert response.status_code == 403

    asyncio.run(exercise_routes())


def test_migration_adds_new_tables_without_losing_legacy_rows(tmp_path):
    database = tmp_path / "legacy.dbc"
    connection = sqlcipher.connect(database)
    connection.execute(f"PRAGMA key='{PASSWORD}'")
    connection.executescript(BASE_SCHEMA)
    connection.execute("INSERT INTO icp_meta(created_at) VALUES('2024-01-01')")
    connection.execute(
        "CREATE TABLE wealth_accounts(id INTEGER PRIMARY KEY,kind TEXT,name TEXT,cents INTEGER)"
    )
    connection.execute("INSERT INTO wealth_accounts VALUES(1,'Banco','Cuenta ficticia',12345)")
    connection.execute(
        "INSERT INTO transactions(kind,amount_cents,category,description,date) VALUES('expense',1234,'Comida','dato ficticio','2024-02-01')"
    )
    connection.commit()
    connection.close()

    assert migrate_database_file(database, PASSWORD) == LATEST_SCHEMA_VERSION
    connection = open_database(database, PASSWORD)
    assert connection.execute("SELECT amount_cents FROM transactions").fetchone()["amount_cents"] == 1234
    assert connection.execute("SELECT name FROM categories").fetchone()["name"] == "Comida"
    assert connection.execute("SELECT COUNT(*) total FROM planned_savings").fetchone()["total"] == 0
    settings = connection.execute("SELECT * FROM app_preferences WHERE id=1").fetchone()
    assert (settings["night_mode"], settings["sounds_enabled"]) == (0, 0)
    assert (settings["payday_first"], settings["payday_second"]) == (15, 30)
    assert connection.execute("SELECT cents FROM wealth_accounts").fetchone()["cents"] == 12345
    assert connection.execute("SELECT COUNT(*) total FROM wealth_snapshots").fetchone()["total"] == 0
    assert connection.execute("SELECT COUNT(*) total FROM credit_cards").fetchone()["total"] == 0
    connection.close()


def test_installment_rounding_short_months_and_year_change():
    assert distribute_installments(10001, 3) == [3334, 3334, 3333]
    assert sum(distribute_installments(1, 4)) == 1
    assert next_card_due_date(20, 31, date(2024, 1, 20)) == date(2024, 2, 29)
    assert next_card_due_date(20, 31, date(2024, 1, 21)) == date(2024, 3, 31)
    assert next_card_due_date(20, 31, date(2024, 12, 21)) == date(2025, 2, 28)


def test_partial_card_payment_and_month_projection_do_not_double_count(tmp_path):
    database = tmp_path / "planning.dbc"
    initialize_new_database(database, PASSWORD)
    connection = open_database(database, PASSWORD)
    card_id = add_card(connection, "Azul", 15000, 20, 5)
    with pytest.raises(ValueError, match="alias"):
        add_card(connection, "Visa 4111111111111111", 15000, 20, 5)
    add_card_purchase(connection, card_id, "Monitor", 10001, date(2024, 1, 10), 3)
    first_due = date(2024, 2, 5)
    record_card_payment(connection, card_id, 1000, first_due)

    insert_tx(connection, "income", 20000, "Trabajo", "Ingreso", date(2024, 2, 1))
    fixed_tx = insert_tx(connection, "expense", 5000, "Casa", "Renta", first_due)
    connection.execute(
        "INSERT INTO fixed_expenses(name,category,amount_cents,due_day) VALUES('Renta','Casa',5000,5)"
    )
    connection.execute(
        "INSERT INTO fixed_payments(fixed_id,year,month,tx_id) VALUES(1,2024,2,?)",
        (fixed_tx,),
    )
    goal_tx = insert_tx(connection, "expense", 2000, "Meta", "Abono", first_due)
    connection.execute(
        "INSERT INTO goals(name,target_cents,created_at) VALUES('Viaje',10000,'2024-01-01')"
    )
    connection.execute(
        "INSERT INTO goal_contributions(goal_id,amount_cents,date,description,tx_id) VALUES(1,2000,?,?,?)",
        (first_due.isoformat(), "Abono", goal_tx),
    )
    save_planned_savings(connection, date(2024, 2, 1), 5000)
    connection.commit()

    assert card_outstanding(connection, card_id) == 9001
    metrics = period_metrics(connection, date(2024, 2, 1), date(2024, 2, 15), first_due)
    projection = month_projection(connection, first_due)
    assert metrics["credit_pending"] == 2334
    assert metrics["pending_fixed"] == 0
    assert metrics["savings_pending"] == 3000
    assert metrics["available"] == 6666
    assert projection["actual_balance"] == 12000
    assert projection["commitments_total"] == 5334
    assert projection["projected_balance"] == metrics["available"]
    connection.close()


def test_simulation_zero_negative_balances_and_idempotent_confirmation(tmp_path, monkeypatch):
    database = tmp_path / "simulation.dbc"
    initialize_new_database(database, PASSWORD)
    con = open_database(database, PASSWORD)
    today = date(2024, 2, 5)
    start, end = date(2024, 2, 1), date(2024, 2, 15)

    zero = simulation_metrics(con, start, end, today, 10000)
    assert zero["available"] == 0
    assert zero["available_after"] == -10000
    assert zero["consumed_percent"] is None
    assert con.execute("SELECT COUNT(*) total FROM transactions").fetchone()["total"] == 0

    insert_tx(con, "expense", 250, "Varios", "Déficit", today)
    negative = simulation_metrics(con, start, end, today, 100)
    assert negative["available"] == -250
    assert negative["available_after"] == -350
    assert negative["consumed_percent"] is None
    insert_tx(con, "income", 500, "Ingreso", "Entrada", today)
    positive = simulation_metrics(con, start, end, today, 250)
    assert positive["consumed_percent"] == 100
    con.close()

    monkeypatch.setattr(app, "authenticated", lambda request: True)
    monkeypatch.setattr(app, "db_for_request", lambda request: open_database(database, PASSWORD))
    monkeypatch.setattr(app, "mx_today", lambda: today)
    from starlette.requests import Request

    request = Request({
        "type": "http",
        "path": "/simulation/record",
        "headers": [],
        "query_string": b"start=2024-02-01",
    })
    other = Request({**request.scope, "query_string": b"start=2024-01-16"})
    response = asyncio.run(app.simulation_record(other, "other-period", "12.34", "Monitor"))
    assert response.status_code == 409
    for _ in range(2):
        response = asyncio.run(
            app.simulation_record(request, "same-confirmation", "12.34", "Monitor")
        )
        assert response.status_code == 303
    con = open_database(database, PASSWORD)
    assert con.execute(
        "SELECT COUNT(*) total FROM purchase_simulations WHERE simulation_id='same-confirmation'"
    ).fetchone()["total"] == 1
    assert con.execute(
        "SELECT COUNT(*) total FROM transactions WHERE description='Compra simulada: Monitor'"
    ).fetchone()["total"] == 1
    con.execute("DELETE FROM transactions WHERE description='Compra simulada: Monitor'")
    con.commit()
    con.close()
    response = asyncio.run(
        app.simulation_record(request, "same-confirmation", "12.34", "Monitor")
    )
    assert response.status_code == 303
    con = open_database(database, PASSWORD)
    assert con.execute(
        "SELECT COUNT(*) total FROM purchase_simulations WHERE simulation_id='same-confirmation' AND tx_id IS NULL"
    ).fetchone()["total"] == 1
    assert con.execute(
        "SELECT COUNT(*) total FROM transactions WHERE description='Compra simulada: Monitor'"
    ).fetchone()["total"] == 0
    con.close()

def test_development_migration_key_creates_compatible_encrypted_backup(tmp_path, monkeypatch):
    data_dir = tmp_path / "dev-data"
    data_dir.mkdir()
    secret = b"fictional development secret"
    (data_dir / "session_secret").write_bytes(secret)
    monkeypatch.setenv("ICP_ENV", "development")
    monkeypatch.setenv("ICP_DEV_AUTOLOGIN", "1")
    monkeypatch.setenv("ICP_DATA_DIR", str(data_dir))
    key = __import__("hmac").new(
        secret, b"icp-dev-database", __import__("hashlib").sha256
    ).hexdigest()
    database = data_dir / "icp.dbc"
    connection = sqlcipher.connect(database)
    connection.execute(f"PRAGMA key='{key}'")
    connection.executescript(BASE_SCHEMA)
    connection.execute("INSERT INTO icp_meta(created_at) VALUES('2024-01-01')")
    connection.commit()
    connection.close()

    migrated = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate.py"), "--yes"],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Migración completada: esquema 4" in migrated.stdout
    assert validate_database(database, key) == LATEST_SCHEMA_VERSION
    backups = list((data_dir / "backups" / "pre-migration").glob("*.dbc"))
    assert len(backups) == 1
    assert validate_database(backups[0], key, require_latest=False) == 0


def test_calendar_clamps_fixed_due_dates_and_keeps_configured_paydays_distinct(tmp_path):
    database = tmp_path / "calendar.dbc"
    initialize_new_database(database, PASSWORD)
    connection = open_database(database, PASSWORD)
    connection.execute(
        "UPDATE app_preferences SET payday_first=29,payday_second=31 WHERE id=1"
    )
    connection.execute(
        "INSERT INTO fixed_expenses(name,category,amount_cents,due_day) VALUES('Renta ficticia','Casa',10000,31)"
    )
    connection.commit()
    context = {
        "start": date(2024, 2, 1),
        "end": date(2024, 2, 15),
        "calendar_month": date(2024, 2, 1),
        "preferences": connection.execute(
            "SELECT * FROM app_preferences WHERE id=1"
        ).fetchone(),
    }

    from services.journal import journal_panel

    journal_panel(connection, context, "calendario")
    leap_day = next(cell for cell in context["calendar_cells"] if cell and cell["day"] == 29)
    assert [entry["name"] for entry in leap_day["entries"]] == [
        "Renta ficticia", "Día de pago 1", "Día de pago 2"
    ]
    assert context["calendar_previous"] == "2024-01"
    assert context["calendar_next"] == "2024-03"
    connection.close()


def test_wealth_chart_snapshots_are_created_only_after_explicit_balance_changes(tmp_path, monkeypatch):
    database = tmp_path / "wealth.dbc"
    initialize_new_database(database, PASSWORD)
    connection = open_database(database, PASSWORD)
    connection.execute(
        "CREATE TABLE wealth_accounts(id INTEGER PRIMARY KEY,kind TEXT NOT NULL,name TEXT NOT NULL,cents INTEGER NOT NULL,UNIQUE(kind,name))"
    )
    connection.execute("INSERT INTO wealth_accounts VALUES(1,'Banco','Cuenta previa',50000)")
    connection.commit()
    connection.close()

    connection = open_database(database, PASSWORD)
    assert connection.execute(
        "SELECT COUNT(*) total FROM wealth_snapshots"
    ).fetchone()["total"] == 0
    connection.close()
    monkeypatch.setattr(app, "authenticated", lambda request: True)
    monkeypatch.setattr(app, "db_for_request", lambda request: open_database(database, PASSWORD))
    from starlette.requests import Request

    request = Request({
        "type": "http",
        "path": "/journal/patrimonio",
        "headers": [],
        "query_string": b"start=2024-02-01",
    })
    asyncio.run(app.journal_save(
        "patrimonio", request, note="", account="Cuenta nueva", kind="Banco",
        amount="100.00", remove=0,
    ))
    asyncio.run(app.journal_save(
        "patrimonio", request, note="", account="Tarjeta", kind="Deuda",
        amount="25.00", remove=0,
    ))

    connection = open_database(database, PASSWORD)
    snapshots = connection.execute(
        "SELECT net_cents FROM wealth_snapshots ORDER BY id"
    ).fetchall()
    assert [row["net_cents"] for row in snapshots] == [60000, 57500]
    connection.close()


def test_available_daily_budget_fixed_day_31_and_category_limits(tmp_path):
    database = tmp_path / "finances.dbc"
    initialize_new_database(database, PASSWORD)
    connection = open_database(database, PASSWORD)
    start, end = period_for(date(2024, 2, 20))
    today = date(2024, 2, 20)
    insert_tx(connection, "income", 200000, "Quincena", "Ingreso ficticio", today)
    insert_tx(connection, "expense", 8000, "Comida", "Consumo ficticio", today)
    contribution_tx = insert_tx(connection, "expense", 20000, "Meta", "Abono ficticio", today)
    goal = connection.execute(
        "INSERT INTO goals(name,target_cents,created_at) VALUES('Meta ficticia',50000,?)",
        (today.isoformat(),),
    ).lastrowid
    connection.execute(
        "INSERT INTO goal_contributions(goal_id,amount_cents,date,description,tx_id) VALUES(?,?,?,?,?)",
        (goal, 20000, today.isoformat(), "Abono ficticio", contribution_tx),
    )
    fixed_id = connection.execute(
        "INSERT INTO fixed_expenses(name,category,amount_cents,due_day) VALUES('Fijo ficticio','Servicios',5000,31)"
    ).lastrowid
    save_planned_savings(connection, start, 30000)
    save_category_budget(connection, start, "Comida", 10000)
    save_category_budget(connection, start, "Servicios", 5000)
    connection.commit()

    before_payment = period_metrics(connection, start, end, today)
    assert before_payment["income"] == 200000
    assert before_payment["expenses"] == 28000
    assert before_payment["pending_fixed"] == 5000
    assert before_payment["goal_contributions"] == 20000
    assert before_payment["savings_pending"] == 10000
    assert before_payment["available"] == 157000
    assert before_payment["daily"] == 15700
    regular_february_start, regular_february_end = period_for(date(2023, 2, 20))
    regular_february = period_metrics(
        connection,
        regular_february_start,
        regular_february_end,
        date(2023, 2, 20),
    )
    assert regular_february["pending_fixed"] == 5000
    assert regular_february["available"] == -5000
    assert regular_february["daily"] == -555
    assert {row["category"]: row["level"] for row in before_payment["budgets"]} == {
        "Comida": "warning",
        "Servicios": "normal",
    }

    fixed_tx = insert_tx(connection, "expense", 5000, "Servicios", "Pago fijo", date(2024, 2, 29))
    connection.execute(
        "INSERT INTO fixed_payments(fixed_id,year,month,tx_id) VALUES(?,?,?,?)",
        (fixed_id, 2024, 2, fixed_tx),
    )
    save_category_budget(connection, start, "Servicios", 5000)
    after_payment = period_metrics(connection, start, end, today)
    assert after_payment["expenses"] == 33000
    assert after_payment["pending_fixed"] == 0
    assert after_payment["available"] == 157000
    assert next(row for row in after_payment["budgets"] if row["category"] == "Servicios")["level"] == "over"
    assert period_metrics(connection, start, end, date(2024, 3, 1))["daily"] is None
    connection.close()


def test_backup_restore_is_atomic_encrypted_and_retains_seven_daily_files(tmp_path):
    source = tmp_path / "source.dbc"
    target = tmp_path / "target.dbc"
    initialize_new_database(source, PASSWORD)
    initialize_new_database(target, PASSWORD)
    source_connection = open_database(source, PASSWORD)
    source_connection.execute("PRAGMA journal_mode=WAL")
    insert_tx(source_connection, "income", 800000, "Quincena", "Solo ficticio", date(2024, 3, 1))
    source_connection.commit()
    target_connection = open_database(target, PASSWORD)
    insert_tx(target_connection, "expense", 10, "Otros", "Anterior ficticio", date(2024, 3, 1))
    target_connection.commit()
    target_connection.close()

    incoming = tmp_path / ".incoming.dbc"
    encrypted_copy(source, incoming, PASSWORD)
    source_connection.close()
    assert not Path(str(incoming) + "-wal").exists()
    safety = install_backup(
        incoming, target, PASSWORD, PASSWORD, tmp_path / "backups" / "pre-restore"
    )
    assert safety is not None and safety.is_file()
    assert validate_database(target, PASSWORD) == LATEST_SCHEMA_VERSION
    connection = open_database(target, PASSWORD)
    assert connection.execute("SELECT description FROM transactions").fetchone()["description"] == "Solo ficticio"
    connection.close()

    unchanged = target.read_bytes()
    invalid = tmp_path / ".invalid.dbc"
    invalid.write_bytes(b"not-a-database")
    with pytest.raises((ValueError, sqlcipher.DatabaseError)):
        install_backup(invalid, target, "incorrecta", PASSWORD, tmp_path / "backups" / "pre-restore")
    assert target.read_bytes() == unchanged

    automatic = tmp_path / "backups" / "automatic"
    for day in range(1, 9):
        create_daily_backup(target, PASSWORD, automatic, f"2024-04-{day:02d}")
    assert len(list(automatic.glob("icp-auto-*.dbc"))) == 7
    alternate_key = "Otra-Clave-ICP-2026!"
    alternate_db = tmp_path / "alternate.dbc"
    initialize_new_database(alternate_db, alternate_key)
    alternate_backup = create_daily_backup(alternate_db, alternate_key, automatic, "2024-04-08")
    assert validate_database(alternate_backup, alternate_key) == LATEST_SCHEMA_VERSION
    assert len({
        path.name[9:19] for path in automatic.glob("icp-auto-*.dbc")
    }) == 7
    assert len(list(automatic.glob("icp-auto-*.dbc"))) == 8


def test_failed_login_limit_survives_a_process_restart():
    attempts_path = Path(app.ATTEMPTS_PATH)
    app.save_attempts(5, (datetime.now(app.TZ) + timedelta(minutes=15)).isoformat())
    env = os.environ.copy()
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import app; print(app.blocked_status()[0])",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "True"
    attempts_path.unlink(missing_ok=True)


def test_cli_migration_and_restore_prompt_without_password_arguments(tmp_path):
    data_dir = tmp_path / "cli-data"
    data_dir.mkdir()
    legacy = data_dir / "icp.dbc"
    connection = sqlcipher.connect(legacy)
    connection.execute(f"PRAGMA key='{PASSWORD}'")
    connection.executescript(BASE_SCHEMA)
    connection.execute("INSERT INTO icp_meta(created_at) VALUES('2024-01-01')")
    connection.commit()
    connection.close()

    env = os.environ.copy()
    env["ICP_DATA_DIR"] = str(data_dir)
    migrate = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate.py"), "--yes"],
        cwd=ROOT,
        env=env,
        input=PASSWORD + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Migración completada" in migrate.stdout
    assert PASSWORD not in migrate.stdout + migrate.stderr
    assert validate_database(legacy, PASSWORD) == LATEST_SCHEMA_VERSION
    assert list((data_dir / "backups" / "pre-migration").glob("*.dbc"))

    backup = tmp_path / "fake-backup.dbc"
    initialize_new_database(backup, PASSWORD)
    restore = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "restore.py"),
            str(backup),
        ],
        cwd=ROOT,
        env=env,
        input=f"s\n{PASSWORD}\n{PASSWORD}\n",
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Restauración completada" in restore.stdout
    assert PASSWORD not in restore.stdout + restore.stderr
    assert validate_database(legacy, PASSWORD) == LATEST_SCHEMA_VERSION
    assert list((data_dir / "backups" / "pre-restore").glob("*.dbc"))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_development_auto_login_in_isolated_directory(tmp_path):
    data_dir = tmp_path / "development-data"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update({
        "ICP_DATA_DIR": str(data_dir),
        "ICP_ENV": "development",
        "ICP_DEV_AUTOLOGIN": "1",
    })
    with (tmp_path / "dev-uvicorn.log").open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app:app",
                "--host", "127.0.0.1", "--port", str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            client = httpx.Client(
                base_url=base, timeout=10, follow_redirects=True
            )
            response = None
            for _ in range(100):
                try:
                    response = client.get("/")
                    break
                except httpx.ConnectError:
                    time.sleep(0.1)
            assert response is not None and response.status_code == 200
            assert "pruebas · acceso local" in response.text
            secret = (data_dir / "session_secret").read_bytes()
            key = __import__("hmac").new(
                secret, b"icp-dev-database", __import__("hashlib").sha256
            ).hexdigest()
            assert validate_database(data_dir / "icp.dbc", key) == LATEST_SCHEMA_VERSION
        finally:
            if "client" in locals():
                client.close()
            server.terminate()
            server.wait(timeout=10)


def test_browser_workflow_screenshots_and_restore(tmp_path):
    data_dir = tmp_path / "web-data"
    data_dir.mkdir()
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["ICP_DATA_DIR"] = str(data_dir)
    log_path = tmp_path / "uvicorn.log"
    with log_path.open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(100):
                try:
                    response = httpx.get(base + "/", follow_redirects=False, timeout=1)
                    if response.status_code == 303:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)
            else:
                raise AssertionError(f"El servidor no inició; log: {log_path.read_text()}")

            external_requests = []
            console_errors = []
            screenshots = tmp_path / "screenshots"
            screenshots.mkdir(exist_ok=True)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(
                    accept_downloads=True,
                    viewport={"width": 1920, "height": 1200},
                    locale="es-MX",
                )
                page = context.new_page()
                page.on("console", lambda message: console_errors.append(message.text) if message.type == "error" else None)
                page.on("pageerror", lambda error: console_errors.append(str(error)))
                page.on("request", lambda request: external_requests.append(request.url) if not request.url.startswith(base) else None)

                page.goto(base + "/setup")
                page.fill('input[name="password"]', PASSWORD)
                page.fill('input[name="password_confirm"]', PASSWORD)
                page.click('button[type="submit"]')
                page.wait_for_url(base + "/app")
                expect(page.locator(".terminal-head")).to_contain_text("root@icp:")

                input_box = page.locator("#terminal-input")
                input_box.fill("+ 8000 quincena sueldo")
                input_box.press("Enter")
                expect(page.locator(".movement").filter(has_text="sueldo")).to_have_count(1, timeout=8000)
                expect(page.locator(".movement").filter(has_text="sueldo")).to_have_class(re.compile("new-movement"))
                input_box = page.locator("#terminal-input")
                input_box.fill("- 100 comida tacos")
                input_box.press("Enter")
                expect(page.locator(".movement").filter(has_text="tacos")).to_have_count(1, timeout=8000)
                page.wait_for_timeout(600)
                page.screenshot(path=str(screenshots / "icp-v02-fictitious-1920x1200.png"), full_page=True)

                page.locator("#terminal-input").fill("presupuesto comida 150")
                page.locator("#terminal-input").press("Enter")
                page.locator("#terminal-input").fill("ahorro 1000")
                page.locator("#terminal-input").press("Enter")
                page.locator("#terminal-input").press("ArrowUp")
                expect(page.locator("#terminal-input")).to_have_value("ahorro 1000")
                page.locator("#terminal-input").press("ArrowDown")
                expect(page.locator("#terminal-input")).to_have_value("")
                page.locator("#terminal-input").fill("resu")
                page.locator("#terminal-input").press("Tab")
                expect(page.locator("#terminal-input")).to_have_value("resumen ")
                page.locator("#terminal-input").fill("")
                page.get_by_role("button", name="resumen").click()
                expect(page.locator("#panel")).to_contain_text("Disponible real")
                page.locator("#panel-close").click()
                expect(page.locator("#panel")).not_to_have_class("panel open")
                page.keyboard.press("Escape")

                page.get_by_role("button", name="gastos").click()
                panel = page.locator("#panel")
                description_input = panel.locator('input[name="description"][value="tacos"]')
                expense = description_input.locator("xpath=ancestor::article")
                expect(expense).to_have_count(1)
                expense.locator('input[name="amount"]').fill("125")
                expense.locator('form.line-form button[type="submit"]').click()
                expect(page.locator(".movement").filter(has_text="tacos")).to_have_count(1)

                page.locator("#terminal-input").fill("- 25 otros borrar")
                page.locator("#terminal-input").press("Enter")
                expect(page.locator(".movement").filter(has_text="borrar")).to_have_count(1)
                page.get_by_role("button", name="gastos").click()
                delete_row = page.locator("#panel input[name='description'][value='borrar']").locator("xpath=ancestor::article")
                delete_row.locator("button.danger").click()
                expect(page.locator(".movement").filter(has_text="borrar")).to_have_count(0)

                page.get_by_role("button", name="fijos").click()
                fixed_form = page.locator("#panel form.line-form").first
                fixed_form.locator('input[name="name"]').fill("Renta ficticia")
                fixed_form.locator('input[name="category"]').fill("Servicios")
                fixed_form.locator('input[name="amount"]').fill("2000")
                today = date.fromisoformat(page.locator("#terminal-input").get_attribute("data-today"))
                fixed_form.locator('input[name="due_day"]').fill(str(today.day))
                fixed_form.locator('button[type="submit"]').click()
                page.wait_for_load_state("networkidle")
                fixed_row_id = page.locator(".fixed-row").first.get_attribute("id")
                assert fixed_row_id is not None
                fixed_id = fixed_row_id.removeprefix("fixed-")
                csrf = page.locator(".logout input[name='_csrf']").get_attribute("value")
                assert csrf is not None
                altered_period = page.request.post(
                    f"{base}/fixed/{fixed_id}/toggle?start={page.locator('#main-sheet').get_attribute('data-period-start')}",
                    form={"year": today.year, "month": today.month % 12 + 1},
                    headers={"X-CSRF-Token": csrf},
                )
                assert altered_period.status == 400
                page.locator(".fixed-toggle").first.click()
                expect(page.locator(".stamp")).to_have_count(1, timeout=8000)
                expect(page.locator(".fixed-row.paid")).to_have_count(1)
                page.wait_for_timeout(500)
                page.screenshot(path=str(screenshots / "icp-v02-fictitious-sealed.png"), full_page=True)
                page.locator(".fixed-toggle").first.click()
                expect(page.locator(".stamp")).to_have_count(0, timeout=8000)

                page.get_by_role("button", name="metas").click()
                goal_form = page.locator("#panel form.line-form").first
                goal_form.locator('input[name="name"]').fill("Ahorro ficticio")
                goal_form.locator('input[name="target"]').fill("5000")
                goal_form.locator('button[type="submit"]').click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="metas").click()
                contribution_form = page.locator("#panel .goal-list form.line-form").first
                contribution_form.locator('input[name="amount"]').fill("500")
                contribution_form.locator('input[name="date"]').fill(today.isoformat())
                contribution_form.locator('button[type="submit"]').click()
                expect(page.locator(".movement").filter(has_text="Abono: Ahorro ficticio")).to_have_count(1)
                page.get_by_role("button", name="gastos").click()
                contribution_input = page.locator(
                    '#panel input[name="description"][value="Abono: Ahorro ficticio"]'
                )
                contribution_row = contribution_input.locator("xpath=ancestor::article")
                contribution_row.locator('input[name="amount"]').fill("600")
                contribution_row.locator("form.line-form button[type='submit']").click()
                page.wait_for_load_state("networkidle")
                connection = open_database(data_dir / "icp.dbc", PASSWORD)
                assert connection.execute(
                    "SELECT amount_cents FROM goal_contributions"
                ).fetchone()["amount_cents"] == 60000
                connection.close()

                page.get_by_role("button", name="gastos").click()
                contribution_row = page.locator(
                    '#panel input[name="description"][value="Abono: Ahorro ficticio"]'
                ).locator("xpath=ancestor::article")
                contribution_row.locator("button.danger").click()
                page.wait_for_load_state("networkidle")
                connection = open_database(data_dir / "icp.dbc", PASSWORD)
                assert connection.execute("SELECT COUNT(*) total FROM goal_contributions").fetchone()["total"] == 0
                connection.close()

                page.get_by_role("button", name="metas").click()
                contribution_form = page.locator("#panel .goal-list form.line-form").first
                contribution_form.locator('input[name="amount"]').fill("500")
                contribution_form.locator('input[name="date"]').fill(today.isoformat())
                contribution_form.locator('button[type="submit"]').click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="metas").click()
                expect(page.locator("#panel")).to_contain_text("En camino")
                contribution_form = page.locator("#panel .goal-list form.line-form").first
                contribution_form.locator('input[name="amount"]').fill("4500")
                contribution_form.locator('input[name="date"]').fill(today.isoformat())
                contribution_form.locator('button[type="submit"]').click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="metas").click()
                expect(page.locator("#panel")).to_contain_text("Objetivo alcanzado con aportaciones registradas")

                for command in ("metas", "presupuestos", "historial", "comparar", "ahorro", "estadísticas", "patrimonio", "cierre", "ayuda"):
                    page.get_by_role("button", name=command, exact=True).click()
                    expect(page.locator("#panel")).to_have_class("panel open")
                    expect(page.locator("#panel-content h2")).to_have_count(1)
                    page.keyboard.press("Escape")

                page.get_by_role("button", name="calendario", exact=True).click()
                expect(page.locator("#panel")).to_contain_text("Renta ficticia")
                expect(page.locator("#panel")).to_contain_text("Día de pago 1")
                expect(page.locator("#panel")).to_contain_text("Día de pago 2")
                assert page.locator("body").get_attribute("data-theme") == "day"
                assert page.locator("body").get_attribute("data-sounds") == "0"
                page.get_by_role("button", name="Mes anterior").click()
                expect(page.locator("#panel-content h2")).to_contain_text("calendario")
                page.get_by_role("button", name="Mes siguiente").click()
                page.locator('.calendar-settings input[name="payday_first"]').fill("10")
                page.locator('.calendar-settings input[name="payday_second"]').fill("25")
                page.locator('.calendar-settings input[name="night_mode"]').check()
                page.locator('.calendar-settings input[name="sounds_enabled"]').check()
                page.get_by_role("button", name="guardar preferencias").click()
                page.wait_for_url(re.compile(r".*hoja=calendario.*"))
                expect(page.locator("body")).to_have_attribute("data-theme", "night")
                expect(page.locator("body")).to_have_attribute("data-sounds", "1")
                assert page.locator("body").evaluate(
                    "(element) => getComputedStyle(element).getPropertyValue('--paper').trim()"
                ) == "#20252a"
                expect(page.locator("#panel")).to_contain_text("Día de pago 1")
                page.get_by_role("button", name="Mes anterior").click()
                expect(page.locator("#panel-content h2")).to_contain_text("calendario")
                page.get_by_role("button", name="Mes siguiente").click()

                before_simulation = open_database(data_dir / "icp.dbc", PASSWORD)
                tx_count_before_simulation = before_simulation.execute(
                    "SELECT COUNT(*) total FROM transactions"
                ).fetchone()["total"]
                before_simulation.close()
                page.locator("#terminal-input").fill("simular 5500 monitor")
                page.locator("#terminal-input").press("Enter")
                expect(page.locator("#panel")).to_contain_text("Disponible real antes")
                unchanged = open_database(data_dir / "icp.dbc", PASSWORD)
                assert unchanged.execute(
                    "SELECT COUNT(*) total FROM transactions"
                ).fetchone()["total"] == tx_count_before_simulation
                unchanged.close()
                page.once("dialog", lambda dialog: dialog.dismiss())
                page.get_by_role("button", name="confirmar y registrar una vez").click()
                expect(page.locator("#panel")).to_contain_text("simulación de compra")
                cancelled = open_database(data_dir / "icp.dbc", PASSWORD)
                assert cancelled.execute(
                    "SELECT COUNT(*) total FROM transactions"
                ).fetchone()["total"] == tx_count_before_simulation
                cancelled.close()
                page.once("dialog", lambda dialog: dialog.accept())
                page.get_by_role("button", name="confirmar y registrar una vez").click()
                expect(page.locator(".movement").filter(has_text="Compra simulada: monitor")).to_have_count(1)
                confirmed = open_database(data_dir / "icp.dbc", PASSWORD)
                assert confirmed.execute(
                    "SELECT COUNT(*) total FROM purchase_simulations"
                ).fetchone()["total"] == 1
                confirmed.close()

                page.get_by_role("button", name="tarjetas", exact=True).click()
                card_form = page.locator("#panel form[action*='/cards/create']")
                card_form.locator('input[name="alias"]').fill("Azul")
                card_form.locator('input[name="limit"]').fill("20000")
                card_form.locator('input[name="cutoff_day"]').fill("20")
                card_form.locator('input[name="payment_day"]').fill("5")
                card_form.locator("button[type='submit']").click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="tarjetas", exact=True).click()
                card_article = page.locator("#panel .planning-card").filter(has_text="Azul")
                purchase_form = card_article.locator("form[action*='/purchase']")
                purchase_form.locator('input[name="description"]').fill("Monitor ficticio")
                purchase_form.locator('input[name="amount"]').fill("100.01")
                purchase_form.locator('input[name="purchase_date"]').fill(today.isoformat())
                purchase_form.locator('input[name="installment_count"]').fill("3")
                purchase_form.locator("button[type='submit']").click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="tarjetas", exact=True).click()
                card_article = page.locator("#panel .planning-card").filter(has_text="Azul")
                expect(card_article).to_contain_text("$100.01")
                payment_form = card_article.locator("form[action*='/payment']")
                payment_form.locator('input[name="amount"]').fill("1.00")
                payment_form.locator('input[name="payment_date"]').fill(today.isoformat())
                payment_form.locator("button[type='submit']").click()
                page.wait_for_load_state("networkidle")
                page.get_by_role("button", name="tarjetas", exact=True).click()
                expect(page.locator("#panel .planning-card").filter(has_text="Azul")).to_contain_text("$99.01")
                page.get_by_role("button", name="proyección", exact=True).click()
                expect(page.locator("#panel")).to_contain_text("Saldo proyectado al cierre")
                page.get_by_role("button", name="calendario", exact=True).click()
                due_date = next_card_due_date(20, 5, today)
                months_ahead = (due_date.year - today.year) * 12 + due_date.month - today.month
                for _ in range(months_ahead):
                    page.get_by_role("button", name="Mes siguiente").click()
                expect(page.locator("#panel")).to_contain_text("Monitor ficticio")
                expect(page.locator("#panel")).to_contain_text("Azul")
                page.set_viewport_size({"width": 375, "height": 812})
                expect(page.locator("#panel")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.set_viewport_size({"width": 1920, "height": 1200})

                page.emulate_media(reduced_motion="reduce")
                page.locator("#terminal-input").fill("- 1 ocio movimiento reducido")
                page.locator("#terminal-input").press("Enter")
                reduced_row = page.locator(".movement").filter(has_text="movimiento reducido")
                expect(reduced_row).to_have_count(1)
                assert reduced_row.evaluate("(element) => getComputedStyle(element).animationName") == "none"
                page.emulate_media(reduced_motion="no-preference")

                page.get_by_role("button", name="patrimonio", exact=True).click()
                expect(page.locator("#panel")).to_contain_text("No se reconstruyen fechas anteriores")
                account_form = page.locator("#panel form.accounts")
                account_form.locator('select[name="kind"]').select_option(label="Banco")
                account_form.locator('input[name="account"]').fill("Cuenta ficticia")
                account_form.locator('input[name="amount"]').fill("1000")
                account_form.locator("button").click()
                page.wait_for_load_state("networkidle")
                expect(page.locator("#panel .wealth-point")).to_have_count(1)
                account_form = page.locator("#panel form.accounts")
                account_form.locator('select[name="kind"]').select_option(label="Banco")
                account_form.locator('input[name="account"]').fill("Cuenta ficticia")
                account_form.locator('input[name="amount"]').fill("1200")
                account_form.locator("button").click()
                page.wait_for_load_state("networkidle")
                expect(page.locator("#panel .wealth-point")).to_have_count(2)
                wealth_account = page.locator("#panel .account-row").filter(has_text="Cuenta ficticia")
                wealth_account.locator("button.danger").click()
                page.wait_for_load_state("networkidle")
                expect(page.locator("#panel .wealth-point")).to_have_count(3)

                page.set_viewport_size({"width": 1366, "height": 768})
                page.wait_for_timeout(600)
                page.evaluate("document.activeElement.blur()")
                page.screenshot(path=str(screenshots / "icp-v02-fictitious-1366x768.png"), full_page=True)
                start = page.locator("#main-sheet").get_attribute("data-period-start")
                page.locator(".period-controls button").first.click()
                expect(page.locator("#main-sheet")).not_to_have_attribute("data-period-start", start)
                page.wait_for_timeout(450)
                expect(page.locator("#terminal-line")).to_be_visible()
                page.locator('button[data-terminal-command="hoy"]').click()
                page.wait_for_url(base + "/app?start=" + page.locator("#terminal-input").get_attribute("data-today-start"))
                assert page.evaluate("localStorage.length + sessionStorage.length") == 0

                page.get_by_role("button", name="respaldos").click()
                with page.expect_download() as download_info:
                    page.locator("#panel a.download").click()
                downloaded = tmp_path / "before-restore.dbc"
                download_info.value.save_as(str(downloaded))
                assert downloaded.stat().st_size > 100

                page.locator("#panel form[action='/restore'] input[name='password']").fill(PASSWORD)
                page.locator("#panel form[action='/restore'] input[type='file']").set_input_files(str(downloaded))
                page.locator("#panel form[action='/restore'] button[type='submit']").click()
                page.wait_for_url(base + "/app", timeout=10000)
                expect(page.locator(".movement").filter(has_text="tacos")).to_have_count(1)
                page.wait_for_timeout(600)
                page.screenshot(path=str(screenshots / "icp-v02-fictitious-restored.png"), full_page=True)
                assert not external_requests, external_requests
                assert not console_errors, console_errors
                browser.close()

            validate_database(data_dir / "icp.dbc", PASSWORD)
            assert list((data_dir / "backups" / "pre-restore").glob("*.dbc"))
            assert list((data_dir / "backups" / "automatic").glob("*.dbc"))
        finally:
            server.terminate()
            server.wait(timeout=10)


def test_budget_case_and_accents(tmp_path):
    path = tmp_path / "categories.dbc"
    initialize_new_database(path, PASSWORD)
    con = open_database(path, PASSWORD)
    start = date(2024, 2, 1)
    insert_tx(con, "expense", 9000, "café", "test", start)
    save_category_budget(con, start, "Café", 5000)
    save_category_budget(con, start, "CAFÉ", 10000)
    budget, = period_metrics(con, start, start, start)["budgets"]
    assert (budget["spent_cents"], budget["percentage"]) == (9000, 90)
    con.close()


def test_archive_and_payment_month(tmp_path, monkeypatch):
    import asyncio
    import app
    from starlette.requests import Request

    path = tmp_path / "archive.dbc"
    initialize_new_database(path, PASSWORD)
    con = open_database(path, PASSWORD)
    today = date(2024, 2, 1)
    payment = insert_tx(con, "expense", 5000, "Servicios", "Fijo", today)
    saving = insert_tx(con, "expense", 2000, "Meta", "Abono", today)
    con.execute("INSERT INTO fixed_expenses VALUES(1,'Luz','Servicios',5000,1,0)")
    con.execute("INSERT INTO fixed_payments VALUES(1,1,2024,2,?)", (payment,))
    con.execute("INSERT INTO goals VALUES(1,'Viaje',9000,'2024-02-01',0)")
    con.execute("INSERT INTO goal_contributions VALUES(1,1,2000,'2024-02-01','Abono',?)", (saving,))
    con.commit()
    con.close()
    monkeypatch.setattr(app, "authenticated", lambda req: True)
    monkeypatch.setattr(app, "db_for_request", lambda req: open_database(path, PASSWORD))

    def request(url):
        return Request({"type": "http", "path": url, "headers": [], "query_string": b""})

    result = asyncio.run(app.tx_edit(payment, request("/tx/1/edit"), "expense", "50", "Servicios", "Fijo", "2024-03-01"))
    assert result.status_code == 400
    march = date(2024, 3, 1)
    for action, flag in (("delete", 1), ("reactivate", 0)):
        for route, handler in (("fixed", app.fixed_archive), ("goals", app.goals_archive)):
            assert asyncio.run(handler(1, request(f"/{route}/1/{action}"))).status_code == 303
        con = open_database(path, PASSWORD)
        assert con.execute("SELECT archived FROM goals").fetchone()["archived"] == flag
        assert period_metrics(con, march, march, march)["pending_fixed"] == (0 if flag else 5000)
        metrics = period_metrics(con, today, today, today)
        assert metrics["expenses"] == 7000
        assert metrics["goal_contributions"] == 2000
        assert metrics["pending_fixed"] == 0
        con.close()


def test_development_lock_duration(tmp_path, monkeypatch):
    import importlib
    import core.config as config

    monkeypatch.setattr(app, "DB_PATH", tmp_path / "login.dbc")
    monkeypatch.setattr(app, "ATTEMPTS_PATH", tmp_path / "state.json")
    initialize_new_database(app.DB_PATH, PASSWORD)
    app.save_attempts(4, None)
    with monkeypatch.context() as env:
        env.setenv("ICP_ENV", "development")
        env.setattr(app, "LOGIN_LOCK_SECONDS", importlib.reload(config).LOGIN_LOCK_SECONDS)
        assert app.LOGIN_LOCK_SECONDS == 10

        async def check():
            transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41000))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
                page = await client.get("/login")
                csrf = re.search(r'name="_csrf" value="([^"]+)"', page.text).group(1)
                response = await client.post("/login", data={"password": "incorrecta", "_csrf": csrf})
                assert 'id="countdown">10</span>' in response.text
                assert 0 < app.blocked_status()[1] <= 10
                app.save_attempts(5, (datetime.now(app.TZ) - timedelta(seconds=1)).isoformat())
                assert app.blocked_status() == (False, 0)
                assert app.load_attempts()["count"] == 0

        asyncio.run(check())
    importlib.reload(config)


def test_installments_recover_original_day_after_february(tmp_path):
    database = tmp_path / "short-month.dbc"
    initialize_new_database(database, PASSWORD)
    con = open_database(database, PASSWORD)
    try:
        card = add_card(con, "Azul", 50000, 20, 31)
        add_card_purchase(con, card, "Monitor", 30000, date(2025, 1, 10), 3)
        dates = con.execute("SELECT due_date FROM card_installments ORDER BY sequence").fetchall()
        assert [row["due_date"] for row in dates] == ["2025-02-28", "2025-03-31", "2025-04-30"]
    finally:
        con.close()


def test_carry_with_early_pay_and_pending_bills(tmp_path):
    db = tmp_path / "carry.dbc"
    initialize_new_database(db, PASSWORD)
    con = open_database(db, PASSWORD)
    today = date(2024, 12, 14)
    start, end = period_for(date(2024, 12, 16))
    insert_tx(con, "income", 900003, "Ingreso", "Prueba", today)
    insert_tx(con, "expense", 200000, "Consumo", "Prueba", date(2024, 12, 15))
    con.executemany("INSERT INTO fixed_expenses(name,category,amount_cents,due_day) VALUES('Demo','Prueba',?,?)",
                    [(100000, 10), (120000, 25)])
    con.commit()
    con.close()
    con = open_database(db, PASSWORD)
    result = period_metrics(con, start, end, today)
    assert (result["income"], result["expenses"]) == (0, 0)
    assert result["opening"] == result["balance"] == 700003
    assert result["reserved"] == 100000
    assert result["available"] == 480003
    assert result["daily"] == 30000
    assert simulation_metrics(con, start, end, today, 10000)["available_after"] == 470003
    assert month_projection(con, today)["projected_balance"] == 480003
    tx = insert_tx(con, "expense", 100000, "Fijo", "Prueba", today)
    con.execute("INSERT INTO fixed_payments(fixed_id,year,month,tx_id) VALUES(1,2024,12,?)", (tx,))
    paid = period_metrics(con, start, end, today)
    assert paid["opening"] == 600003
    assert paid["reserved"] == 0
    assert paid["available"] == 480003
    assert con.execute("SELECT COUNT(*) n FROM transactions").fetchone()["n"] == 3
    con.close()


def test_carry_through_empty_periods_recalculates_savings_and_deficits(tmp_path):
    db = tmp_path / "year.dbc"
    initialize_new_database(db, PASSWORD)
    con = open_database(db, PASSWORD)
    d = date(2025, 12, 14)
    tx = insert_tx(con, "income", 20000, "Ingreso", "Prueba", d)
    goal = con.execute("INSERT INTO goals(name,target_cents,created_at) VALUES('Meta',10000,?)", (d.isoformat(),)).lastrowid
    saving = insert_tx(con, "expense", 5000, "Meta", "Abono", d)
    con.execute("INSERT INTO goal_contributions(goal_id,amount_cents,date,description,tx_id) VALUES(?,?,?,?,?)",
                (goal,5000,d.isoformat(),"Abono",saving))
    jan = date(2026, 1, 1)
    assert period_metrics(con, *period_for(jan), jan)["available"] == 15000
    assert month_projection(con, jan)["projected_balance"] == 15000
    con.execute("UPDATE transactions SET amount_cents=3500 WHERE id=?", (tx,))
    assert period_metrics(con, *period_for(jan), jan)["opening"] == -1500
    con.execute("DELETE FROM transactions WHERE id=?", (tx,))
    assert period_metrics(con, *period_for(jan), jan)["available"] == -5000
    con.close()


def test_https_cookies_and_explicit_trusted_proxy(monkeypatch):
    ensure_app_test_database()
    app.sessions.clear()

    async def exercise_routes():
        https_transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41010))
        async with httpx.AsyncClient(
            transport=https_transport, base_url="https://127.0.0.1"
        ) as client:
            response = await client.get("/login")
            cookies = response.headers.get_list("set-cookie")
            assert response.status_code == 200
            assert cookies and all("secure" in cookie.lower() for cookie in cookies)

        monkeypatch.setattr(app, "ALLOWED_HOSTS", frozenset({"finanzas.ejemplo.net"}))
        monkeypatch.setattr(
            app, "TRUSTED_PROXIES", (ipaddress.ip_network("127.0.0.1"),)
        )
        proxy_transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41011))
        async with httpx.AsyncClient(
            transport=proxy_transport,
            base_url="http://finanzas.ejemplo.net",
            headers={"x-forwarded-proto": "https"},
        ) as client:
            response = await client.get("/login")
            cookies = response.headers.get_list("set-cookie")
            assert response.status_code == 200
            assert cookies and all("secure" in cookie.lower() for cookie in cookies)

        monkeypatch.setattr(app, "TRUSTED_PROXIES", ())
        insecure_transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41012))
        async with httpx.AsyncClient(
            transport=insecure_transport,
            base_url="http://finanzas.ejemplo.net",
            headers={"x-forwarded-proto": "https"},
        ) as client:
            response = await client.get("/login")
            cookies = response.headers.get_list("set-cookie")
            assert response.status_code == 200
            assert cookies and all("secure" not in cookie.lower() for cookie in cookies)

    asyncio.run(exercise_routes())


def test_session_has_absolute_expiry_and_bounded_validation_response():
    ensure_app_test_database()
    app.sessions.clear()
    session_id = app.make_session(PASSWORD)
    app.sessions[session_id]["created_at"] = datetime.now(app.TZ) - timedelta(
        seconds=app.SESSION_ABSOLUTE_SECONDS + 1
    )

    async def exercise_routes():
        transport = httpx.ASGITransport(app=app.app, client=("127.0.0.1", 41013))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1",
            cookies={app.SESSION_COOKIE: session_id},
        ) as client:
            expired = await client.get("/app", follow_redirects=False)
            assert expired.status_code == 303
            assert session_id not in app.sessions

            login_page = await client.get("/login")
            csrf = re.search(r'name="_csrf" value="([^"]+)"', login_page.text).group(1)
            oversized_password = "F" * 1025
            invalid = await client.post(
                "/login",
                data={"password": oversized_password, "_csrf": csrf},
                follow_redirects=False,
            )
            assert invalid.status_code == 422
            assert invalid.json() == {"detail": "Datos inválidos."}
            assert oversized_password not in invalid.text

    asyncio.run(exercise_routes())


def test_production_configuration_rejects_development_autologin(tmp_path):
    env = os.environ.copy()
    env.update({
        "ICP_ENV": "production",
        "ICP_DEV_AUTOLOGIN": "1",
        "ICP_DATA_DIR": str(tmp_path / "fake-data"),
    })
    result = subprocess.run(
        [sys.executable, "-c", "import core.config"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "solo se permite en desarrollo" in result.stderr
