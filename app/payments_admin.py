"""«Финансы → Платежи»: every invoice and payment in one table — архивная касса (and the older RollyPay) in rubles,
Telegram Stars and TON — paid or not. Unpaid invoices are kept: they show who tried to pay and failed."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any

from app import db, fees
from app.billing import RECONCILE_HOURS
from app.config import get_settings

STATES = {"paid": "Оплачен", "pending": "Ожидает оплаты", "cancelled": "Отменён", "error": "Ошибка"}
PROVIDERS = {"legacy": "Архивная касса", "rollypay": "RollyPay", "stars": "Telegram Stars", "ton": "TON"}
SORTS = {"date_desc": "p.created_at DESC, p.key DESC", "date_asc": "p.created_at ASC, p.key ASC",
         "amount_desc": "p.rub DESC NULLS LAST, p.created_at DESC", "amount_asc": "p.rub ASC NULLS LAST, p.created_at DESC"}

# One row per invoice or payment. `state` is the panel's status; `raw_status` is what the table itself holds.
# A архивная касса invoice nobody paid stays «created» until the reconcile pass hears «expired» from архивная касса; the pass
# only asks about the last RECONCILE_HOURS, so an older one that is still «created» was simply left.
ROWS_SQL = f"""
SELECT 'order:' || o.order_id AS key, o.order_id AS ref,
    CASE WHEN o.payment_id LIKE 'cis:%' OR o.payment_id IS NULL THEN 'legacy' ELSE 'rollypay' END AS provider,
    o.telegram_id, o.created_at, o.paid_at, 'RUB' AS currency,
    COALESCE(r.amount, o.amount_kop / 100.0)::float AS native, COALESCE(r.amount, o.amount_kop / 100.0)::float AS rub,
    o.plan_code, o.method, o.payment_id AS provider_ref, o.pay_url, o.status AS raw_status,
    CASE WHEN o.status = 'granted' THEN 'paid'
         WHEN o.status = 'mismatch' OR o.fail_notice_at IS NOT NULL THEN 'error'
         WHEN o.status IN ('expired', 'refunded') THEN 'cancelled'
         WHEN o.created_at < NOW() - INTERVAL '{RECONCILE_HOURS} hours' THEN 'cancelled'
         ELSE 'pending' END AS state,
    COALESCE(r.first_bonus_rub, 0) AS first_bonus_rub, COALESCE(r.return_bonus_rub, 0) AS return_bonus_rub,
    COALESCE(r.router_days, 0) AS router_days, o.fail_notice_at AS failed_at,
    NULL::text AS sender, NULL::bigint AS nano, NULL::numeric AS rate_rub, NULL::timestamptz AS valid_until
FROM pay_orders o LEFT JOIN payment_receipts r ON r.payment_key = 'order:' || o.order_id
UNION ALL
SELECT 'ton:' || t.order_id, t.order_id, 'ton', t.telegram_id, t.created_at, t.paid_at, 'TON',
    (COALESCE(t.paid_nano, t.nano) / 1e9)::float, COALESCE(t.credited_rub, t.rub)::float,
    NULL, NULL, t.tx_hash, NULL, t.status,
    CASE WHEN t.status = 'paid' THEN 'paid'
         WHEN t.status = 'expired' OR t.valid_until < NOW() THEN 'cancelled'
         ELSE 'pending' END,
    COALESCE(r.first_bonus_rub, 0), COALESCE(r.return_bonus_rub, 0), COALESCE(r.router_days, 0), NULL,
    t.sender, COALESCE(t.paid_nano, t.nano), t.rate_rub, t.valid_until
FROM ton_orders t LEFT JOIN payment_receipts r ON r.payment_key = 'ton:' || t.order_id
UNION ALL
SELECT 'stars:' || s.telegram_payment_id, s.id::text, 'stars', s.telegram_id, s.created_at, s.created_at, 'XTR',
    s.stars::float, r.amount::float, s.plan_code, NULL, s.telegram_payment_id, NULL, 'paid', 'paid',
    COALESCE(r.first_bonus_rub, 0), COALESCE(r.return_bonus_rub, 0), COALESCE(r.router_days, 0), NULL,
    NULL, NULL, NULL, NULL
FROM payments s LEFT JOIN payment_receipts r ON r.payment_key = 'stars:' || s.telegram_payment_id
"""

BASE = f"""FROM ({ROWS_SQL}) p LEFT JOIN users u ON u.telegram_id = p.telegram_id"""


def _where(q: str, state: str, provider: str, user: str, start: str, end: str) -> tuple[str, list]:
    clauses, args = [], []
    if state == "granted":  # older links (Статистика) still say «granted»
        state = "paid"
    if state:
        if state not in STATES:
            raise ValueError("Неизвестный статус")
        args.append(state)
        clauses.append(f"p.state = ${len(args)}")
    if provider:
        if provider not in PROVIDERS:
            raise ValueError("Неизвестный провайдер")
        args.append(provider)
        clauses.append(f"p.provider = ${len(args)}")
    if user:
        if not user.isdigit():
            raise ValueError("Пользователь — это Telegram ID")
        args.append(int(user))
        clauses.append(f"p.telegram_id = ${len(args)}")
    for value, op in ((start, ">="), (end, "<")):
        if value:
            try:
                d = date.fromisoformat(value)
            except ValueError:
                raise ValueError("Дата в формате ГГГГ-ММ-ДД") from None
            if op == "<":
                d += timedelta(days=1)
            # The dates are Moscow days.
            args.append(datetime(d.year, d.month, d.day, tzinfo=timezone(timedelta(hours=3))))
            clauses.append(f"p.created_at {op} ${len(args)}")
    q = q.strip().lstrip("#")
    if q:
        args.append(f"%{q.lstrip('@')}%")
        n = len(args)
        clauses.append(f"""(p.key ILIKE ${n} OR COALESCE(p.provider_ref, '') ILIKE ${n} OR p.telegram_id::text LIKE ${n}
            OR COALESCE(u.username, '') ILIKE ${n} OR COALESCE(u.first_name, '') ILIKE ${n})""")
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", args


def describe(row: dict) -> str:
    if row.get("router_days"):
        return f"Роутер · {row['router_days']} дн."
    if str(row.get("ref") or "").startswith("ap-"):
        return "Автопополнение баланса"
    return "Пополнение баланса"


def method_label(row: dict) -> str:
    if row["provider"] in ("stars", "ton"):
        return PROVIDERS[row["provider"]]
    m = str(row.get("method") or "").lower()
    return fees.METHODS.get(m, "") if m in fees.RUB_METHODS else ""


def shape(row: dict, settings: Any, rates: dict) -> dict:
    """Adds the ruble value (from the plan when the payment does not say), bonus, fee and labels."""
    e = dict(row)
    e["estimated"] = e.get("rub") is None
    if e["estimated"]:
        e["rub"] = float(settings.topup_rub_for_code(e.get("plan_code")) or 0)
    if e["currency"] == "RUB" and e.get("native") is None:
        e["native"] = e["rub"]
    e["bonus_rub"] = int(e.get("first_bonus_rub") or 0) + int(e.get("return_bonus_rub") or 0)
    e["bonus_kind"] = "first" if e.get("first_bonus_rub") else "return" if e.get("return_bonus_rub") else None
    m = fees.method_of(e["currency"], e.get("method"))
    paid = e["state"] == "paid"
    e["fee_rub"] = fees.fee_rub(e["rub"], m, e["native"] if m == "stars" else None, rates) if paid else 0.0
    e["net_rub"] = round(e["rub"] - e["fee_rub"], 2) if paid else 0.0
    e["state_label"] = STATES[e["state"]]
    e["provider_label"] = PROVIDERS[e["provider"]]
    e["method_label"] = method_label(e)
    e["description"] = describe(e)
    if e.get("rate_rub") is not None:
        e["rate_rub"] = float(e["rate_rub"])
    return db._jsonable(e)


async def listing(q: str = "", state: str = "", provider: str = "", user: str = "", start: str = "", end: str = "",
                  sort: str = "date_desc", page: int = 1, limit: int = 30) -> dict:
    if sort not in SORTS:
        raise ValueError("Неизвестная сортировка")
    where, args = _where(q, state, provider, user, start, end)
    pool = db._pool_req()
    settings, rates = get_settings(), fees.rates()
    head = await pool.fetch(f"""SELECT p.state, COUNT(*)::int AS n, COALESCE(SUM(p.rub), 0)::float AS rub
        {BASE} {where} GROUP BY p.state""", *args)
    n = len(args)
    rows = await pool.fetch(f"""SELECT p.*, u.username, u.first_name {BASE} {where}
        ORDER BY {SORTS[sort]} LIMIT ${n + 1} OFFSET ${n + 2}""", *args, limit, (page - 1) * limit)
    counts = {k: 0 for k in STATES}
    for r in head:
        counts[r["state"]] = r["n"]
    paid_rub = next((r["rub"] for r in head if r["state"] == "paid"), 0.0)
    # Payments with no ruble value (old RollyPay, Stars without a receipt) count at their plan's price, as in the rows.
    paid_where = (where + " AND " if where else "WHERE ") + "p.state = 'paid' AND p.rub IS NULL"
    for r in await pool.fetch(f"SELECT p.plan_code, COUNT(*)::int AS n {BASE} {paid_where} GROUP BY p.plan_code", *args):
        paid_rub += float(settings.topup_rub_for_code(r["plan_code"]) or 0) * r["n"]
    return {"items": [shape(dict(r), settings, rates) for r in rows], "total": sum(counts.values()),
            "counts": counts, "paid_rub": round(paid_rub, 2), "page": page, "limit": limit,
            "states": STATES, "providers": PROVIDERS}


async def one(key: str) -> dict | None:
    """One payment for its card: the row plus the client's name."""
    row = await db._pool_req().fetchrow(f"SELECT p.*, u.username, u.first_name {BASE} WHERE p.key = $1", key)
    return shape(dict(row), get_settings(), fees.rates()) if row else None
