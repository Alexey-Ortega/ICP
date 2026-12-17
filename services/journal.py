import calendar
from datetime import date, datetime
from core.database import TZ

KINDS = ("Banco", "Efectivo", "Inversión", "Deuda")
WEEK = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")
MONTHS_ES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)


def welcome(metrics, today):
    hour = datetime.now(TZ).hour
    greeting = "Buenos días" if 5 <= hour < 12 else "Buenas tardes" if 12 <= hour < 19 else "Buenas noches"
    available = metrics["available"]
    if available < 0:
        light, label = "red", "Falta cubrir compromisos"
    elif not metrics["opening"] and not metrics["income"] and not metrics["expenses"] and not available:
        light, label = "blank", "Sin movimientos"
    elif available == 0 or available * 10 <= metrics["income"] + max(0, metrics["opening"]):
        light, label = "amber", "Margen ajustado"
    else:
        light, label = "green", "Con margen"
    return dict(greeting=greeting, weekday=WEEK[today.weekday()], light=light, label=label)


def journal_panel(con, ctx, name):
    start, end = ctx["start"], ctx["end"]
    if name == "estadisticas":
        days = {day: 0 for day in range(start.day, end.day + 1)}
        for row in con.execute("""
            SELECT date, amount_cents FROM transactions t WHERE kind='expense'
            AND date BETWEEN ? AND ?
            AND NOT EXISTS (SELECT 1 FROM goal_contributions WHERE tx_id=t.id)
        """, (start.isoformat(), end.isoformat())):
            days[int(row["date"][-2:])] += row["amount_cents"]
        ctx.update(days=days, peak=max(days.values()), consumption=sum(days.values()))
    elif name == "patrimonio":
        con.execute("""CREATE TABLE IF NOT EXISTS wealth_accounts(
            id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
            cents INTEGER NOT NULL CHECK(cents>=0), UNIQUE(kind,name))""")
        accounts = con.execute("SELECT * FROM wealth_accounts ORDER BY kind,name").fetchall()
        history = con.execute(
            "SELECT id,recorded_at,net_cents FROM wealth_snapshots ORDER BY recorded_at,id"
        ).fetchall()
        chart_history = history[-60:]
        points = []
        if chart_history:
            values = [row["net_cents"] for row in chart_history]
            low, high = min(values), max(values)
            span = high - low or 1
            last_index = len(chart_history) - 1
            points = [
                {
                    "x": 240 if last_index == 0 else 10 + index * 460 / last_index,
                    "y": 164 - (row["net_cents"] - low) * 138 / span,
                    "row": row,
                }
                for index, row in enumerate(chart_history)
            ]
        ctx.update(accounts=accounts, kinds=KINDS,
                   assets=sum(a["cents"] for a in accounts if a["kind"] != "Deuda"),
                   debt=sum(a["cents"] for a in accounts if a["kind"] == "Deuda"),
                   wealth_history=history, wealth_points=points)
    elif name == "calendario":
        selected = ctx.get("calendar_month", start)
        year, month = selected.year, selected.month
        month_start = date(year, month, 1)
        month_days = calendar.monthrange(year, month)[1]
        prefs = ctx["preferences"]
        paydays = (
            min(prefs["payday_first"], month_days),
            min(prefs["payday_second"], month_days),
        )
        entries = {}
        for fixed in con.execute(
            "SELECT id,name,amount_cents,due_day FROM fixed_expenses WHERE archived=0 ORDER BY due_day,name"
        ):
            day = min(fixed["due_day"], month_days)
            payment = con.execute(
                "SELECT 1 FROM fixed_payments WHERE fixed_id=? AND year=? AND month=?",
                (fixed["id"], year, month),
            ).fetchone()
            entries.setdefault(day, []).append({
                "kind": "fixed", "name": fixed["name"],
                "amount_cents": fixed["amount_cents"], "paid": bool(payment),
            })
        for installment in con.execute(
            """
            SELECT c.alias,p.description,i.due_date,i.sequence,
                   i.amount_cents-i.paid_cents AS amount_cents,
                   i.amount_cents AS installment_total,i.paid_cents
            FROM card_installments i
            JOIN card_purchases p ON p.id=i.purchase_id
            JOIN credit_cards c ON c.id=p.card_id
            WHERE substr(i.due_date,1,7)=?
            ORDER BY i.due_date,c.alias,p.description,i.sequence
            """,
            (month_start.strftime("%Y-%m"),),
        ):
            day = int(installment["due_date"][-2:])
            entries.setdefault(day, []).append({
                "kind": "installment",
                "name": f"{installment['description']} · {installment['sequence']}",
                "amount_cents": installment["amount_cents"],
                "paid": installment["paid_cents"] >= installment["installment_total"],
                "card_alias": installment["alias"],
            })
        for index, day in enumerate(paydays, start=1):
            entries.setdefault(day, []).append({
                "kind": "payday", "name": f"Día de pago {index}",
                "amount_cents": None, "paid": False,
            })
        cells = [None] * month_start.weekday()
        cells.extend(
            {"day": day, "entries": entries.get(day, [])}
            for day in range(1, month_days + 1)
        )
        cells.extend([None] * ((-len(cells)) % 7))
        prev_month = (
            date(year - 1, 12, 1) if month == 1 else date(year, month - 1, 1)
        )
        next_month = date(year + (month == 12), month % 12 + 1, 1)
        ctx.update(
            calendar_year=year,
            calendar_month_number=month,
            calendar_month_name=MONTHS_ES[month - 1],
            calendar_cells=cells,
            calendar_previous=prev_month.strftime("%Y-%m"),
            calendar_next=next_month.strftime("%Y-%m"),
        )
    elif name == "cierre":
        con.execute("""CREATE TABLE IF NOT EXISTS journal_entries(
            period TEXT PRIMARY KEY, note TEXT NOT NULL, recorded TEXT NOT NULL,
            income INTEGER, spent INTEGER, saved INTEGER)""")
        ctx["entry"] = con.execute("SELECT * FROM journal_entries WHERE period=?", (start.isoformat(),)).fetchone()
