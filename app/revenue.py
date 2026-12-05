"""Finance «Метрики»: MRR, ARPPU, LTV, churn and payer retention cohorts, for all money or one currency.

Payments come from every way to pay: RollyPay orders (₽), Telegram Stars (XTR) and TON. «Все валюты» counts each
payment in rubles: the receipt amount for ₽, the credited rubles for TON, the plan's ruble price for Stars (≈).
One currency counts its own units and only the payers who paid in it.

The service sells a balance, not a subscription, so a month without a payment does not have to be a loss:
  MRR — money received in the last 30 days (plus what active автопополнения bring in a month);
  ARPPU — money per paying person in a period;
  отток по оплатам — paid in the previous period, did not pay in this one;
  отток по использованию — payer who was online in the previous period and neither paid nor went online in this
    one (known only for periods fully inside online_days);
  LTV — money per payer so far, and the ARPPU / отток estimate;
  cohorts — payers by the period of their first payment: who paid again (or was online) k periods later,
    and the money per cohort payer by then.

Every figure is either before payment system fees (basis «gross», what people paid) or after them («net», what
reaches the shop, app/fees.py). The fees themselves are shown either way.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app import db, fees
from app.config import get_settings

MSK = ZoneInfo("Europe/Moscow")
CURRENCIES = {"all": "Все валюты, ₽", "RUB": "Рубли", "XTR": "Telegram Stars", "TON": "TON"}
UNITS = {"all": "₽", "RUB": "₽", "XTR": "Stars", "TON": "TON"}
GRAINS = {"month": 12, "week": 12}
BASES = {"gross": "До комиссий", "net": "После комиссий"}

EVENTS_SQL = """
SELECT 'order:' || o.order_id AS id, o.telegram_id, COALESCE(o.paid_at, o.created_at) AS at, 'RUB' AS currency,
    COALESCE(r.amount, o.amount_kop / 100.0)::float AS native, COALESCE(r.amount, o.amount_kop / 100.0)::float AS rub,
    o.plan_code, o.method
FROM pay_orders o LEFT JOIN payment_receipts r ON r.payment_key = 'order:' || o.order_id
WHERE o.status = 'granted'
UNION ALL
SELECT 'ton:' || t.order_id, t.telegram_id, COALESCE(t.paid_at, t.created_at), 'TON',
    (COALESCE(t.paid_nano, t.nano) / 1e9)::float, COALESCE(t.credited_rub, t.rub)::float, NULL, NULL
FROM ton_orders t WHERE t.status = 'paid'
UNION ALL
SELECT 'stars:' || p.telegram_payment_id, p.telegram_id, p.created_at, 'XTR', p.stars::float, NULL, p.plan_code, NULL
FROM payments p
"""


def _msk(at: datetime) -> date:
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(MSK).date()


def period_of(d: date, grain: str) -> date:
    return d.replace(day=1) if grain == "month" else d - timedelta(days=d.weekday())


def next_period(p: date, grain: str) -> date:
    if grain == "week":
        return p + timedelta(days=7)
    return date(p.year + (p.month == 12), p.month % 12 + 1, 1)


def back(p: date, grain: str, n: int) -> date:
    if grain == "week":
        return p - timedelta(days=7 * n)
    months = p.year * 12 + p.month - 1 - n
    return date(months // 12, months % 12 + 1, 1)


def periods_between(a: date, b: date, grain: str) -> int:
    if grain == "week":
        return (b - a).days // 7
    return (b.year - a.year) * 12 + b.month - a.month


def label(p: date, grain: str) -> str:
    months = ("янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек")
    if grain == "month":
        return f"{months[p.month - 1]} {p.year}"
    return f"{p:%d.%m}–{p + timedelta(days=6):%d.%m}"


def normalize(rows: list[dict], settings) -> list[dict]:
    """Every payment with its value in its own currency and in rubles; a missing ruble amount comes from the plan."""
    out = []
    for r in rows:
        e = dict(r)
        e["estimated"] = e.get("rub") is None
        if e["estimated"]:
            e["rub"] = float(settings.topup_rub_for_code(e.get("plan_code")) or 0)
        if e["currency"] == "RUB" and e.get("native") is None:
            e["native"] = e["rub"]
        e["day"] = _msk(e["at"])
        out.append(e)
    out.sort(key=lambda e: (e["at"], e["id"]))
    return out


def _value(e: dict, currency: str) -> float:
    return float(e["rub"] if currency == "all" else e["native"] or 0)


def _fee(e: dict, currency: str) -> float:
    """The payment system fee in the shown units: rubles for «all», the payment's own currency otherwise."""
    if currency == "all":
        return float(e.get("fee_rub") or 0)
    native = float(e.get("native") or 0)
    return native - float(e.get("net_native", native) or 0)


def _net(e: dict) -> dict:
    return {**e, "rub": e.get("net_rub", e["rub"]), "native": e.get("net_native", e["native"])}


def _rate(part: int, whole: int) -> float | None:
    return None if not whole else round(part * 100 / whole, 1)


def build(events: list[dict], today: date, currency: str = "all", grain: str = "month",
          online: dict[int, set[date]] | None = None, online_since: date | None = None,
          autopay_mrr: float = 0.0, basis: str = "gross") -> dict:
    """All the metrics from normalized payments (with fees from app/fees.apply, if any).
    online: person → days online (from online_since on). basis: «gross» before fees, «net» after them."""
    if currency not in CURRENCIES or grain not in GRAINS or basis not in BASES:
        raise ValueError("Неизвестная валюта, шаг или основа расчёта")
    gross = [e for e in events if currency == "all" or e["currency"] == currency]
    ev = [_net(e) for e in gross] if basis == "net" else gross
    nd = 4 if currency == "TON" else 2
    unit = UNITS[currency]
    online = online or {}
    current = period_of(today, grain)
    if not ev:
        return {"currency": currency, "unit": unit, "grain": grain, "basis": basis, "empty": True, "series": [],
                "cohorts": [], "kpi": {}, "currencies": [], "methods": []}

    first_day: dict[int, date] = {}
    paid_in: dict[date, set[int]] = defaultdict(set)
    money_in: dict[date, float] = defaultdict(float)
    count_in: dict[date, int] = defaultdict(int)
    fee_in: dict[date, float] = defaultdict(float)
    for g in gross:
        fee_in[period_of(g["day"], grain)] += _fee(g, currency)
    for e in ev:
        uid = int(e["telegram_id"])
        first_day.setdefault(uid, e["day"])
        p = period_of(e["day"], grain)
        paid_in[p].add(uid)
        money_in[p] += _value(e, currency)
        count_in[p] += 1

    def active_online(uid: int, p: date) -> bool | None:
        """Was online in period p; None when online days were not collected for the whole period."""
        if not online_since or p < online_since:
            return None
        end = next_period(p, grain)
        return any(p <= d < end for d in online.get(uid, ()))

    # 1. The series by period.
    start = period_of(min(first_day.values()), grain)
    first_shown = max(start, back(current, grain, GRAINS[grain] - 1))
    series, p, prev = [], start, None
    total_rev = 0.0
    while p <= current:
        payers = paid_in.get(p, set())
        new = {u for u in payers if period_of(first_day[u], grain) == p}
        payers_before = {u for u, d in first_day.items() if period_of(d, grain) < p}
        row = {"period": p.isoformat(), "label": label(p, grain), "partial": p == current,
               "revenue": round(money_in.get(p, 0.0), nd), "fees": round(fee_in.get(p, 0.0), nd), "payments": count_in.get(p, 0), "payers": len(payers),
               "new": len(new), "returning": len(payers - new),
               "arppu": round(money_in.get(p, 0.0) / len(payers), nd) if payers else None,
               "churn_pay": None, "churn_use": None, "churned_pay": None, "churned_use": None, "base_use": None}
        if prev is not None and p != current:  # a period still going would count late payers as lost
            last = paid_in.get(prev, set())
            gone = last - payers
            row["churned_pay"], row["churn_pay"] = len(gone), _rate(len(gone), len(last))
            known = [u for u in payers_before if active_online(u, prev) is not None and active_online(u, p) is not None]
            if known:
                base = [u for u in known if active_online(u, prev) or u in last]
                lost = [u for u in base if not active_online(u, p) and u not in payers]
                row["base_use"], row["churned_use"], row["churn_use"] = len(base), len(lost), _rate(len(lost), len(base))
        total_rev += row["revenue"]
        row["cumulative"] = round(total_rev, nd)
        series.append(row)
        prev, p = p, next_period(p, grain)
    shown = [r for r in series if date.fromisoformat(r["period"]) >= first_shown]

    # 2. KPI: MRR over the last 30 days, ARPPU, churn, LTV.
    since = today - timedelta(days=29)
    before = since - timedelta(days=30)
    last30 = [e for e in ev if e["day"] >= since]
    prev30 = [e for e in ev if before <= e["day"] < since]
    mrr = sum(_value(e, currency) for e in last30)
    payers30 = {int(e["telegram_id"]) for e in last30}
    complete = [r for r in series if not r["partial"]]
    recent = complete[-3:]
    churns = [r["churn_pay"] for r in recent if r["churn_pay"] is not None]
    avg_churn = round(sum(churns) / len(churns), 1) if churns else None
    arppus = [r["arppu"] for r in recent if r["arppu"] is not None]
    avg_arppu = sum(arppus) / len(arppus) if arppus else None
    payers_all = len(first_day)
    revenue_all = sum(_value(e, currency) for e in ev)
    gross_all = sum(_value(e, currency) for e in gross)
    fees_all = sum(_fee(e, currency) for e in gross)
    fees_30 = sum(_fee(e, currency) for e in gross if e["day"] >= since)
    use = [r for r in complete if r["churn_use"] is not None]
    kpi = {
        "mrr": round(mrr, nd), "mrr_prev": round(sum(_value(e, currency) for e in prev30), nd),
        "mrr_autopay": round(autopay_mrr, 2) if currency in {"all", "RUB"} else None,
        "payers_30": len(payers30), "arppu_30": round(mrr / len(payers30), nd) if payers30 else None,
        "churn_pay": complete[-1]["churn_pay"] if complete else None, "churn_pay_avg": avg_churn,
        "churn_use": use[-1]["churn_use"] if use else None, "churn_use_period": use[-1]["label"] if use else None,
        "payers_all": payers_all, "revenue_all": round(revenue_all, nd),
        "ltv_real": round(revenue_all / payers_all, nd) if payers_all else None,
        # A grain-long ARPPU divided by the share that leaves each period: the lifetime value if both hold.
        "ltv_model": round(avg_arppu / (avg_churn / 100), nd) if avg_arppu and avg_churn else None,
        "repeat_share": _rate(sum(1 for n in Counter(int(e["telegram_id"]) for e in ev).values() if n > 1), payers_all),
        "estimated": sum(1 for e in ev if e["estimated"]),
        "fees_30": round(fees_30, nd), "fees_all": round(fees_all, nd),
        "fee_share": round(fees_all * 100 / gross_all, 1) if gross_all else None,
        "gross_all": round(gross_all, nd), "net_all": round(gross_all - fees_all, nd),
    }

    # 3. Cohorts by the period of the first payment.
    by_user: dict[int, list[dict]] = defaultdict(list)
    for e in ev:
        by_user[int(e["telegram_id"])].append(e)
    cohorts = []
    cp = first_shown
    while cp <= current:
        members = [u for u, d in first_day.items() if period_of(d, grain) == cp]
        if members:
            ages = periods_between(cp, current, grain)
            cells = []
            for k in range(ages + 1):
                pk = cp
                for _ in range(k):
                    pk = next_period(pk, grain)
                paid = sum(1 for u in members if u in paid_in.get(pk, ()))
                states = [active_online(u, pk) for u in members]
                used = None if any(s is None for s in states) else sum(
                    1 for u, s in zip(members, states) if s or u in paid_in.get(pk, ()))
                end = next_period(pk, grain)
                money = sum(_value(e, currency) for u in members for e in by_user[u] if period_of(e["day"], grain) < end)
                cells.append({"k": k, "partial": pk == current, "paid": paid, "paid_pct": _rate(paid, len(members)),
                              "used": used, "used_pct": None if used is None else _rate(used, len(members)),
                              "ltv": round(money / len(members), nd)})
            cohorts.append({"period": cp.isoformat(), "label": label(cp, grain), "size": len(members),
                            "revenue": round(sum(_value(e, currency) for u in members for e in by_user[u]), nd),
                            "cells": cells})
        cp = next_period(cp, grain)

    by_cur = []
    for cur in ("RUB", "XTR", "TON"):
        mine = [e for e in events if e["currency"] == cur]
        if mine:
            by_cur.append({"currency": cur, "label": CURRENCIES[cur], "unit": UNITS[cur],
                           "payments": len(mine), "payers": len({e["telegram_id"] for e in mine}),
                           "native": round(sum(float(e["native"] or 0) for e in mine), 4),
                           "rub": round(sum(e["rub"] for e in mine), 2),
                           "fee_rub": round(sum(float(e.get("fee_rub") or 0) for e in mine), 2),
                           "net_rub": round(sum(float(e.get("net_rub", e["rub"])) for e in mine), 2),
                           "native_30": round(sum(float(e["native"] or 0) for e in mine if e["day"] >= since), 4),
                           "rub_30": round(sum(e["rub"] for e in mine if e["day"] >= since), 2)})
    return {"currency": currency, "unit": unit, "grain": grain, "basis": basis, "empty": False, "series": shown,
            "kpi": kpi, "cohorts": cohorts, "currencies": by_cur,
            "methods": fees.summary(gross), "methods_30": fees.summary([e for e in gross if e["day"] >= since]),
            "online_since": online_since.isoformat() if online_since else None}


async def overview(currency: str = "all", grain: str = "month", basis: str = "gross") -> dict:
    if currency not in CURRENCIES or grain not in GRAINS or basis not in BASES:
        raise ValueError("Неизвестная валюта, шаг или основа расчёта")
    pool = db._pool_req()
    rates = fees.rates()
    events = fees.apply(normalize([dict(r) for r in await pool.fetch(EVENTS_SQL)], get_settings()), rates)
    payers = list({int(e["telegram_id"]) for e in events})
    online: dict[int, set[date]] = defaultdict(set)
    for r in await pool.fetch("SELECT telegram_id, day FROM online_days WHERE telegram_id = ANY($1::bigint[])", payers):
        online[int(r["telegram_id"])].add(r["day"])
    since = await pool.fetchval("SELECT MIN(day) FROM online_days")
    # Usage is known for a period only when online days were collected from its very first day.
    if since:
        first_full = period_of(since, grain)
        since = first_full if first_full == since else next_period(first_full, grain)
    autopay = 0.0
    for r in await pool.fetch("SELECT amount_rub, interval_days FROM autopay WHERE status = 'active'"):
        charge = float(r["amount_rub"] or 0)
        if basis == "net":
            charge -= fees.fee_rub(charge, "sbp", r=rates)  # RollyPay subscriptions are SBP only
        autopay += charge * 30.0 / max(int(r["interval_days"] or 30), 1)
    today = datetime.now(MSK).date()
    out = build(events, today, currency, grain, online, since, float(autopay or 0), basis)
    out["fees_configured"] = fees.configured(rates)
    return out
