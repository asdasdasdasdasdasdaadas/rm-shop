"""«Дашборд»: people by access and the money, before and after payment system fees.

People: everyone, banned, invited (and today's); with VPN access now — paid, free, trial; without it — and of those,
who paid before (просрочено). Access is the billing's own rule (db.access_predicates).

Money: every way to pay in rubles (app/revenue.EVENTS_SQL: RollyPay, Stars by the plan price, TON by credited rubles),
each with its fee (app/fees.py). MRR is the last 30 days. A chosen period is shown by day, week, month or year and
compared with the same stretch right before it; the days are Moscow days.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from app import db, fees, revenue
from app.config import get_settings

RANGES = {"7d": 7, "14d": 14, "30d": 30, "90d": 90, "180d": 182, "1y": 365, "2y": 730, "3y": 1095, "all": None}
GRAINS = ("day", "week", "month", "year")
MAX_POINTS = 1200


def _pct(part: int, whole: int) -> float | None:
    return round(part * 100 / whole, 1) if whole else None


async def people() -> dict:
    c = await db.admin_access_counts(get_settings().vpn_day_price_rub)
    total = int(c.get("total") or 0)
    return {**c, "active_pct": _pct(int(c.get("active") or 0), total), "none_pct": _pct(int(c.get("none") or 0), total)}


def bucket_of(d: date, grain: str) -> date:
    if grain == "day":
        return d
    if grain == "week":
        return d - timedelta(days=d.weekday())
    if grain == "month":
        return d.replace(day=1)
    return d.replace(month=1, day=1)


def next_bucket(b: date, grain: str) -> date:
    if grain == "day":
        return b + timedelta(days=1)
    if grain == "week":
        return b + timedelta(days=7)
    if grain == "month":
        return date(b.year + (b.month == 12), b.month % 12 + 1, 1)
    return date(b.year + 1, 1, 1)


def _sum(events: list[dict]) -> dict:
    gross = sum(float(e["rub"] or 0) for e in events)
    fee = sum(float(e.get("fee_rub") or 0) for e in events)
    return {"gross": round(gross, 2), "fee": round(fee, 2), "net": round(gross - fee, 2), "payments": len(events),
            "payers": len({e["telegram_id"] for e in events}),
            "avg": round(gross / len(events), 2) if events else None}


def _change(now: float, before: float) -> float | None:
    return round((now - before) * 100 / before, 1) if before else None


def build(events: list[dict], now: datetime, range_key: str = "14d", grain: str = "day",
          start: date | None = None, end: date | None = None, autopay_mrr: float = 0.0) -> dict:
    """events: normalized payments with fees (fees.apply). start/end: a custom period, both days included."""
    if grain not in GRAINS or (range_key not in RANGES and range_key != "custom"):
        raise ValueError("Неизвестный период или шаг")
    today = now.astimezone(revenue.MSK).date()
    first = min((e["day"] for e in events), default=today)
    if range_key == "custom":
        if not start or not end or start > end:
            raise ValueError("Укажите начало и конец периода")
        end = min(end, today)
    else:
        end = today
        days = RANGES[range_key]
        start = first if days is None else today - timedelta(days=days - 1)
    span = (end - start).days + 1
    if grain == "day" and span > MAX_POINTS:
        raise ValueError("Слишком длинный период для шага «по дням»: выберите недели или месяцы")

    def within(a: date, b: date) -> list[dict]:  # a ≤ day < b
        return [e for e in events if a <= e["day"] < b]

    stop = end + timedelta(days=1)
    series, b = [], bucket_of(start, grain)
    while b < stop:
        nb = next_bucket(b, grain)
        lo, hi = max(b, start), min(nb, stop)
        row = _sum(within(lo, hi))
        row.update({"start": b.isoformat(), "from": lo.isoformat(), "to": (hi - timedelta(days=1)).isoformat(),
                    "partial": hi < nb or nb > today})
        series.append(row)
        b = nb
    period = _sum(within(start, stop))
    before = _sum(within(start - timedelta(days=span), start))
    period["change_net"] = _change(period["net"], before["net"])
    period.update({"from": start.isoformat(), "to": end.isoformat(), "days": span, "previous": before})

    since_hours = lambda h: [e for e in events if e["at"] > now - timedelta(hours=h)]
    last30 = within(today - timedelta(days=29), today + timedelta(days=1))
    prev30 = within(today - timedelta(days=59), today - timedelta(days=29))
    mrr = _sum(last30)
    return {
        "range": range_key, "grain": grain, "today": today.isoformat(),
        "mrr": {**mrr, "previous": _sum(prev30)["gross"], "change": _change(mrr["gross"], _sum(prev30)["gross"]),
                "autopay": round(autopay_mrr, 2)},
        "day": _sum(within(today, today + timedelta(days=1))),
        "yesterday": _sum(within(today - timedelta(days=1), today)),
        "rolling_7": _sum(since_hours(24 * 7)),
        "rolling_30": _sum(since_hours(24 * 30)),
        "calendar_7": _sum(within(today - timedelta(days=6), today + timedelta(days=1))),
        "all_time": _sum(events),
        "period": period,
        "series": series,
        "first_day": first.isoformat(),
    }


async def money(range_key: str = "14d", grain: str = "day", start: str = "", end: str = "") -> dict:
    try:
        s = date.fromisoformat(start) if start else None
        e = date.fromisoformat(end) if end else None
    except ValueError:
        raise ValueError("Дата периода в формате ГГГГ-ММ-ДД")
    pool = db._pool_req()
    rates = fees.rates()
    events = fees.apply(revenue.normalize([dict(r) for r in await pool.fetch(revenue.EVENTS_SQL)], get_settings()), rates)
    autopay = float(await pool.fetchval(
        "SELECT COALESCE(SUM(amount_rub * 30.0 / GREATEST(interval_days, 1)), 0)::float FROM autopay WHERE status = 'active'")
        or 0)
    out = build(events, db._utc_now(), range_key, grain, s, e, autopay)
    out["fees_configured"] = fees.configured(rates)
    return out


async def overview(range_key: str = "14d", grain: str = "day", start: str = "", end: str = "") -> dict:
    return {"people": await people(), "money": await money(range_key, grain, start, end)}
