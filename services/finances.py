import calendar
from datetime import date
from datetime import datetime

from core.database import TZ, category_key
from core.periods import remaining_days


def opening_balance(connection, start: date) -> int:
    """Ledger balance before start, including negative balances and empty periods."""
    row = connection.execute(
        """SELECT COALESCE(SUM(CASE WHEN kind='income' THEN amount_cents
                      ELSE -amount_cents END),0) AS cents
           FROM transactions WHERE date < ?""", (start.isoformat(),)
    ).fetchone()
    return row["cents"]


def period_metrics(connection, start: date, end: date, today: date) -> dict:
    transactions = connection.execute(
        "SELECT kind, amount_cents, category, date FROM transactions WHERE date>=? AND date<=?",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    income = sum(row["amount_cents"] for row in transactions if row["kind"] == "income")
    expenses = sum(row["amount_cents"] for row in transactions if row["kind"] == "expense")

    opening = opening_balance(connection, start)
    balance = opening + income - expenses
    prior_fixed = 0
    pending_fixed = 0
    year, month = start.year, start.month
    last_day = calendar.monthrange(year, month)[1]
    for fixed in connection.execute("SELECT id, amount_cents, due_day FROM fixed_expenses WHERE archived=0").fetchall():
        due = date(year, month, min(fixed["due_day"], last_day))
        if due > end:
            continue
        paid = connection.execute(
            "SELECT 1 FROM fixed_payments WHERE fixed_id=? AND year=? AND month=?",
            (fixed["id"], year, month),
        ).fetchone()
        if not paid:
            if due < start:
                prior_fixed += fixed["amount_cents"]
            else:
                pending_fixed += fixed["amount_cents"]

    plan = connection.execute(
        "SELECT planned_cents FROM planned_savings WHERE period_start=?",
        (start.isoformat(),),
    ).fetchone()
    planned_savings = int(plan["planned_cents"]) if plan else 0
    contributions = connection.execute(
        """
        SELECT COALESCE(SUM(amount_cents),0) total FROM goal_contributions
        WHERE date>=? AND date<=?
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchone()["total"]
    savings_pending = max(0, planned_savings - contributions)
    credit_pending = connection.execute(
        """
        SELECT COALESCE(SUM(i.amount_cents-i.paid_cents),0) total
        FROM card_installments i
        WHERE i.due_date BETWEEN ? AND ? AND i.paid_cents<i.amount_cents
        """,
        (start.isoformat(), end.isoformat()),
    ).fetchone()["total"]
    prior_credit = connection.execute(
        """SELECT COALESCE(SUM(amount_cents-paid_cents),0) AS total
           FROM card_installments WHERE due_date < ? AND paid_cents < amount_cents""",
        (start.isoformat(),),
    ).fetchone()["total"]
    reserved = prior_fixed + prior_credit
    available = balance - reserved - pending_fixed - savings_pending - credit_pending
    period_state = "past" if end < today else "future" if start > today else "current"
    days = remaining_days(start, end, today) if period_state != "past" else 0
    daily = None
    if days:
        daily = available // days if available >= 0 else -((-available) // days)

    category_totals = {}
    for row in transactions:
        if row["kind"] == "expense":
            key = category_key(row["category"])
            category_totals[key] = category_totals.get(key, 0) + row["amount_cents"]
    # For legacy case variants, use the last inserted limit for this period.
    budgets = connection.execute(
        """
        SELECT category, limit_cents FROM category_budgets
        WHERE rowid IN (
            SELECT MAX(rowid) FROM category_budgets
            WHERE period_start=? GROUP BY category_key(category)
        )
        ORDER BY category_key(category)
        """,
        (start.isoformat(),),
    ).fetchall()
    budget_rows = []
    for row in budgets:
        limit = row["limit_cents"]
        spent = category_totals.get(category_key(row["category"]), 0)
        percentage = (spent * 100 // limit) if limit else (100 if spent else 0)
        budget_rows.append({
            "category": row["category"],
            "limit_cents": limit,
            "spent_cents": spent,
            "percentage": percentage,
            "level": "over" if percentage >= 100 else "warning" if percentage >= 80 else "normal",
        })

    return {
        "opening": opening,
        "balance": balance,
        "prior_fixed": prior_fixed,
        "prior_credit": prior_credit,
        "reserved": reserved,
        "income": income,
        "expenses": expenses,
        "pending_fixed": pending_fixed,
        "planned_savings": planned_savings,
        "savings_pending": savings_pending,
        "credit_pending": credit_pending,
        "goal_contributions": contributions,
        "available": available,
        "daily": daily,
        "days_remaining": days,
        "state": period_state,
        "category_totals": category_totals,
        "budgets": budget_rows,
    }


def save_planned_savings(connection, period_start: date, amount_cents: int) -> None:
    connection.execute(
        """
        INSERT INTO planned_savings(period_start,planned_cents) VALUES(?,?)
        ON CONFLICT(period_start) DO UPDATE SET planned_cents=excluded.planned_cents
        """,
        (period_start.isoformat(), amount_cents),
    )
    connection.commit()


def save_category_budget(connection, period_start: date, category: str, amount_cents: int) -> None:
    normalized = category.strip()
    if not normalized:
        raise ValueError("La categoría es obligatoria.")
    connection.execute(
        "DELETE FROM category_budgets WHERE period_start=? AND category_key(category)=category_key(?)",
        (period_start.isoformat(), normalized),
    )
    connection.execute(
        "INSERT OR IGNORE INTO categories(name,created_at) VALUES(?,?)",
        (normalized, datetime.now(TZ).date().isoformat()),
    )
    connection.execute(
        """
        INSERT INTO category_budgets(period_start,category,limit_cents) VALUES(?,?,?)
        ON CONFLICT(period_start,category) DO UPDATE SET limit_cents=excluded.limit_cents
        """,
        (period_start.isoformat(), normalized, amount_cents),
    )
    connection.commit()
