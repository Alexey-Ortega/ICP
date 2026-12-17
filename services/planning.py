import calendar
import re
from datetime import date

from services.finances import opening_balance


def _month_with_offset(year: int, month: int, offset: int) -> tuple[int, int]:
    index = year * 12 + month - 1 + offset
    return index // 12, index % 12 + 1


def next_card_due_date(cutoff_day: int, payment_day: int, purchase_date: date) -> date:
    offset = 1 if purchase_date.day <= cutoff_day else 2
    year, month = _month_with_offset(purchase_date.year, purchase_date.month, offset)
    day = min(payment_day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def distribute_installments(total_cents: int, count: int) -> list[int]:
    if total_cents <= 0 or count < 1:
        raise ValueError("La compra y el número de mensualidades deben ser positivos.")
    base, remainder = divmod(total_cents, count)
    return [base + (index < remainder) for index in range(count)]


def validate_card_alias(alias: str) -> str:
    normalized_alias = alias.strip()
    if not normalized_alias or len(normalized_alias) > 60:
        raise ValueError("El alias debe tener entre 1 y 60 caracteres.")
    if re.search(r"\d{4,}", normalized_alias):
        raise ValueError("Usa un alias sin números de tarjeta.")
    return normalized_alias


def add_card(
    connection,
    alias: str,
    limit_cents: int,
    cutoff_day: int,
    payment_day: int,
) -> int:
    normalized_alias = validate_card_alias(alias)
    if limit_cents < 0 or not 1 <= cutoff_day <= 31 or not 1 <= payment_day <= 31:
        raise ValueError("Revisa el límite y las fechas de corte y pago.")
    cursor = connection.execute(
        "INSERT INTO credit_cards(alias,limit_cents,cutoff_day,payment_day) VALUES(?,?,?,?)",
        (normalized_alias, limit_cents, cutoff_day, payment_day),
    )
    connection.commit()
    return cursor.lastrowid


def card_outstanding(connection, card_id: int) -> int:
    row = connection.execute(
        """
        SELECT COALESCE(SUM(i.amount_cents-i.paid_cents),0) total
        FROM card_installments i
        JOIN card_purchases p ON p.id=i.purchase_id
        WHERE p.card_id=?
        """,
        (card_id,),
    ).fetchone()
    return int(row["total"])


def add_card_purchase(
    connection,
    card_id: int,
    description: str,
    amount_cents: int,
    purchase_date: date,
    installment_count: int,
) -> int:
    if amount_cents <= 0 or installment_count < 1 or installment_count > 120:
        raise ValueError("La compra y las mensualidades deben ser válidas (1 a 120).")
    card = connection.execute(
        "SELECT * FROM credit_cards WHERE id=?", (card_id,)
    ).fetchone()
    if not card:
        raise ValueError("Tarjeta no encontrada.")
    if card_outstanding(connection, card_id) + amount_cents > card["limit_cents"]:
        raise ValueError("La compra excede el límite disponible de la tarjeta.")
    label = description.strip()
    if not label or len(label) > 120:
        raise ValueError("El detalle debe tener entre 1 y 120 caracteres.")
    first_due = next_card_due_date(
        card["cutoff_day"], card["payment_day"], purchase_date
    )
    cursor = connection.execute(
        """
        INSERT INTO card_purchases(card_id,description,amount_cents,purchase_date,installment_count)
        VALUES(?,?,?,?,?)
        """,
        (card_id, label, amount_cents, purchase_date.isoformat(), installment_count),
    )
    purchase_id = cursor.lastrowid
    amounts = distribute_installments(amount_cents, installment_count)
    for index, cents in enumerate(amounts):
        year, month = _month_with_offset(first_due.year, first_due.month, index)
        due = date(year, month, min(card["payment_day"], calendar.monthrange(year, month)[1]))
        connection.execute(
            """
            INSERT INTO card_installments(purchase_id,sequence,due_date,amount_cents)
            VALUES(?,?,?,?)
            """,
            (purchase_id, index + 1, due.isoformat(), cents),
        )
    connection.commit()
    return purchase_id


def record_card_payment(
    connection,
    card_id: int,
    amount_cents: int,
    payment_date: date,
) -> int:
    if amount_cents <= 0:
        raise ValueError("El pago debe ser mayor que cero.")
    card = connection.execute(
        "SELECT alias FROM credit_cards WHERE id=?", (card_id,)
    ).fetchone()
    if not card:
        raise ValueError("Tarjeta no encontrada.")
    if amount_cents > card_outstanding(connection, card_id):
        raise ValueError("El pago supera el saldo pendiente de la tarjeta.")

    connection.execute("BEGIN IMMEDIATE")
    try:
        remaining = amount_cents
        installments = connection.execute(
            """
            SELECT i.id,i.amount_cents,i.paid_cents
            FROM card_installments i
            JOIN card_purchases p ON p.id=i.purchase_id
            WHERE p.card_id=? AND i.paid_cents<i.amount_cents
            ORDER BY i.due_date,i.id
            """,
            (card_id,),
        ).fetchall()
        allocations = []
        for item in installments:
            if not remaining:
                break
            applied = min(remaining, item["amount_cents"] - item["paid_cents"])
            allocations.append((item["id"], item["paid_cents"] + applied))
            remaining -= applied
        if remaining:
            raise RuntimeError("No fue posible asignar el pago a las mensualidades pendientes.")
        cursor = connection.execute(
            """
            INSERT INTO transactions(kind,amount_cents,category,description,date)
            VALUES('expense',?,'Tarjeta',?,?)
            """,
            (amount_cents, "Pago tarjeta: " + card["alias"], payment_date.isoformat()),
        )
        tx_id = cursor.lastrowid
        connection.execute(
            """
            INSERT INTO card_payments(card_id,amount_cents,payment_date,tx_id)
            VALUES(?,?,?,?)
            """,
            (card_id, amount_cents, payment_date.isoformat(), tx_id),
        )
        for installment_id, paid_cents in allocations:
            connection.execute(
                "UPDATE card_installments SET paid_cents=? WHERE id=?",
                (paid_cents, installment_id),
            )
        connection.commit()
        return tx_id
    except Exception:
        connection.rollback()
        raise


def card_panel_data(connection) -> list[dict]:
    cards = connection.execute(
        "SELECT * FROM credit_cards ORDER BY alias COLLATE NOCASE"
    ).fetchall()
    result = []
    for card in cards:
        purchases = connection.execute(
            """
            SELECT p.id,p.description,p.amount_cents,p.purchase_date,p.installment_count,
                   COALESCE(SUM(i.amount_cents-i.paid_cents),0) outstanding
            FROM card_purchases p
            JOIN card_installments i ON i.purchase_id=p.id
            WHERE p.card_id=?
            GROUP BY p.id
            ORDER BY p.purchase_date DESC,p.id DESC
            """,
            (card["id"],),
        ).fetchall()
        schedule = connection.execute(
            """
            SELECT p.description,i.sequence,i.due_date,i.amount_cents,i.paid_cents
            FROM card_installments i JOIN card_purchases p ON p.id=i.purchase_id
            WHERE p.card_id=? AND i.paid_cents<i.amount_cents
            ORDER BY i.due_date,i.id
            """,
            (card["id"],),
        ).fetchall()
        outstanding = sum(item["outstanding"] for item in purchases)
        result.append({
            "row": card,
            "purchases": purchases,
            "schedule": schedule,
            "outstanding": outstanding,
            "available_limit": card["limit_cents"] - outstanding,
        })
    return result


def _unpaid_installments(connection, start: date, end: date) -> list[dict]:
    return connection.execute(
        """
        SELECT p.description,c.alias,i.due_date,i.amount_cents-i.paid_cents AS pending_cents
        FROM card_installments i
        JOIN card_purchases p ON p.id=i.purchase_id
        JOIN credit_cards c ON c.id=p.card_id
        WHERE i.due_date BETWEEN ? AND ? AND i.paid_cents<i.amount_cents
        ORDER BY i.due_date,c.alias,p.description
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchall()


def month_projection(connection, today: date) -> dict:
    month_start = date(today.year, today.month, 1)
    month_end = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
    actual = connection.execute(
        """
        SELECT
          COALESCE(SUM(CASE WHEN kind='income' THEN amount_cents ELSE 0 END),0) income,
          COALESCE(SUM(CASE WHEN kind='expense' THEN amount_cents ELSE 0 END),0) expenses
        FROM transactions WHERE date BETWEEN ? AND ? AND date<=?
        """,
        (month_start.isoformat(), month_end.isoformat(), today.isoformat()),
    ).fetchone()
    future = connection.execute(
        """
        SELECT date,kind,amount_cents,description FROM transactions
        WHERE date>? AND date<=? ORDER BY date,id
        """,
        (today.isoformat(), month_end.isoformat()),
    ).fetchall()

    fixed_rows = []
    for fixed in connection.execute(
        "SELECT id,name,amount_cents,due_day FROM fixed_expenses WHERE archived=0 ORDER BY due_day,name"
    ).fetchall():
        due = date(today.year, today.month, min(fixed["due_day"], month_end.day))
        paid = connection.execute(
            "SELECT 1 FROM fixed_payments WHERE fixed_id=? AND year=? AND month=?",
            (fixed["id"], today.year, today.month),
        ).fetchone()
        if not paid:
            fixed_rows.append({
                "date": due,
                "name": fixed["name"],
                "amount_cents": fixed["amount_cents"],
            })

    card_rows = [
        {
            "date": date.fromisoformat(row["due_date"]),
            "name": f"{row['description']} · {row['alias']}",
            "amount_cents": row["pending_cents"],
        }
        for row in _unpaid_installments(connection, date.min, month_end)
    ]

    savings_rows = []
    for period_start in (date(today.year, today.month, 1), date(today.year, today.month, 16)):
        period_end = date(
            period_start.year,
            period_start.month,
            min(15 if period_start.day == 1 else month_end.day, month_end.day),
        )
        if period_end < today:
            continue
        plan = connection.execute(
            "SELECT planned_cents FROM planned_savings WHERE period_start=?",
            (period_start.isoformat(),),
        ).fetchone()
        if not plan:
            continue
        contribution = connection.execute(
            "SELECT COALESCE(SUM(amount_cents),0) total FROM goal_contributions WHERE date BETWEEN ? AND ?",
            (period_start.isoformat(), period_end.isoformat()),
        ).fetchone()["total"]
        pending = max(0, plan["planned_cents"] - contribution)
        if pending:
            savings_rows.append({
                "date": max(today, period_start),
                "name": "Ahorro planificado",
                "amount_cents": pending,
            })

    scheduled_income = sum(
        row["amount_cents"] for row in future if row["kind"] == "income"
    )
    scheduled_expenses = sum(
        row["amount_cents"] for row in future if row["kind"] == "expense"
    )
    commitments = [
        {"kind": "fijo", **item} for item in fixed_rows
    ] + [
        {"kind": "tarjeta", **item} for item in card_rows
    ] + [
        {"kind": "ahorro", **item} for item in savings_rows
    ]
    opening = opening_balance(connection, month_start)
    actual_balance = opening + actual["income"] - actual["expenses"]
    projected_balance = (
        actual_balance + scheduled_income - scheduled_expenses
        - sum(item["amount_cents"] for item in commitments)
    )
    return {
        "start": month_start,
        "end": month_end,
        "today": today,
        "opening": opening,
        "actual_income": actual["income"],
        "actual_expenses": actual["expenses"],
        "actual_balance": actual_balance,
        "scheduled_income": scheduled_income,
        "scheduled_expenses": scheduled_expenses,
        "commitments": sorted(commitments, key=lambda row: (row["date"], row["kind"], row["name"])),
        "commitments_total": sum(item["amount_cents"] for item in commitments),
        "projected_balance": projected_balance,
    }


def simulation_metrics(connection, start: date, end: date, today: date, amount_cents: int) -> dict:
    from services.finances import period_metrics

    metrics = period_metrics(connection, start, end, today)
    after = metrics["available"] - amount_cents
    consumed = (
        amount_cents * 100 // metrics["available"]
        if metrics["available"] > 0 else None
    )
    days = metrics["days_remaining"]
    daily_after = (
        after // days if after >= 0 else -((-after) // days)
    ) if days else None
    return {
        **metrics,
        "available_after": after,
        "consumed_percent": consumed,
        "daily_after": daily_after,
    }
