"""A/B test of the start gift's length: as now (trial_days, 18 ₽ at 3 days) against a week.

Why: in November nearly everyone whose gift ran out left without paying, while those who paid had used the VPN
for a week or longer. The question is whether a longer gift turns into payments.

While a test runs, every new person (started the bot after the test began, gift not taken yet) is put in one
group for good the first time the bot or the cabinet shows them the gift:
  short — trial_days, as before;
  long  — long_days of the test (7 by default).
The group fixes the number of days, so texts and the amount stay the same even after the test is stopped.
The main measure is «оплатили» within WINDOW_DAYS of entering the test: long enough for the week to end and
for the person to decide.
"""
from __future__ import annotations

import logging
from datetime import timezone

from app import db

logger = logging.getLogger("rm-shop.gift_test")

WINDOW_DAYS = 21
ARMS = ("short", "long")
LONG_PCT = 50
DEFAULT_LONG_DAYS = 7


def _label(arm: str, days: int) -> str:
    from app.texts import days_text
    return f"A · {days_text(days)} (как сейчас)" if arm == "short" else f"B · {days_text(days)}"


async def running() -> dict | None:
    row = await db._pool_req().fetchrow(
        "SELECT * FROM gift_len_tests WHERE stopped_at IS NULL ORDER BY id DESC LIMIT 1")
    return dict(row) if row else None


async def start(long_days: int = DEFAULT_LONG_DAYS) -> int:
    from app.config import get_settings
    short = int(get_settings().trial_days or 0)
    long_days = int(long_days)
    if long_days <= short or long_days > 30:
        raise ValueError(f"Длинный подарок должен быть больше {short} и не больше 30 дней")
    if await running():
        raise ValueError("Тест уже идёт")
    return int(await db._pool_req().fetchval(
        "INSERT INTO gift_len_tests (long_days) VALUES ($1) RETURNING id", long_days))


async def stop() -> bool:
    return bool(await db._pool_req().fetchval(
        "UPDATE gift_len_tests SET stopped_at=NOW() WHERE stopped_at IS NULL RETURNING id"))


async def _assigned(telegram_id: int) -> dict | None:
    row = await db._pool_req().fetchrow("SELECT * FROM gift_len_arms WHERE telegram_id=$1", int(telegram_id))
    return dict(row) if row else None


async def arm_of(telegram_id: int, local: dict | None) -> dict | None:
    """{arm, days} of this person; assigns a group on first sight while a test runs. None outside the test."""
    try:
        row = await _assigned(telegram_id)
        if row:
            return row
        if not local or local.get("trial_used"):
            return None  # the gift is already given: too late to change its length
        test = await running()
        started = local.get("bot_started_at")
        if not test or started is None:
            return None
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if started < test["started_at"]:
            return None  # only people who came after the start, so the groups are alike
        from app.config import get_settings
        from app.experiments import bucket
        arm = "long" if bucket(int(test["id"]), int(telegram_id), "gift_len") < LONG_PCT else "short"
        days = int(test["long_days"]) if arm == "long" else int(get_settings().trial_days or 0)
        await db._pool_req().execute(
            """INSERT INTO gift_len_arms (telegram_id, test_id, arm, days) VALUES ($1, $2, $3, $4)
               ON CONFLICT (telegram_id) DO NOTHING""",
            int(telegram_id), int(test["id"]), arm, days)
        return await _assigned(telegram_id)
    except Exception:
        logger.exception("Тест длины подарка: группа не определилась для %s", telegram_id)
        return None


async def gift_days(telegram_id: int, local: dict | None = None) -> int:
    """Days of the start gift for this person: their group's, or trial_days outside the test."""
    from app.config import get_settings
    if local is None:
        local = await db.get_user(telegram_id)
    row = await arm_of(telegram_id, local)
    if row:
        return int(row["days"])
    return int(get_settings().trial_days or 0)


async def gift_rub(telegram_id: int, local: dict | None = None) -> int:
    from app.config import get_settings
    return max(0, await gift_days(telegram_id, local)) * max(1, int(get_settings().vpn_day_price_rub or 1))


async def mark_granted(telegram_id: int) -> None:
    try:
        await db._pool_req().execute(
            "UPDATE gift_len_arms SET granted_at=NOW() WHERE telegram_id=$1 AND granted_at IS NULL", int(telegram_id))
    except Exception:
        logger.warning("Тест длины подарка: не отметили выдачу %s", telegram_id, exc_info=True)


RESULTS_SQL = f"""
WITH per_user AS (
    SELECT a.test_id, a.arm, a.telegram_id, a.days,
        a.assigned_at <= NOW() - INTERVAL '{WINDOW_DAYS} days' AS matured,
        a.granted_at IS NOT NULL OR COALESCE(u.trial_used, FALSE) AS took_gift,
        (u.first_online_at IS NOT NULL AND u.first_online_at >= a.assigned_at
            AND u.first_online_at < a.assigned_at + INTERVAL '{WINDOW_DAYS} days') AS connected,
        (u.balance_exhausted_at IS NOT NULL AND u.balance_exhausted_at >= a.assigned_at) AS gift_ended,
        (SELECT COUNT(*) FROM payment_receipts p WHERE p.telegram_id = a.telegram_id AND p.amount > 0
            AND p.created_at >= a.assigned_at AND p.created_at < a.assigned_at + INTERVAL '{WINDOW_DAYS} days') AS payments,
        (SELECT COALESCE(SUM(p.amount), 0) FROM payment_receipts p WHERE p.telegram_id = a.telegram_id AND p.amount > 0
            AND p.created_at >= a.assigned_at AND p.created_at < a.assigned_at + INTERVAL '{WINDOW_DAYS} days') AS rub,
        (SELECT COALESCE(SUM(e.amount), 0) FROM billing_events e WHERE e.telegram_id = a.telegram_id
            AND e.kind = 'trial' AND e.created_at >= a.assigned_at) AS gift_rub
    FROM gift_len_arms a JOIN users u ON u.telegram_id = a.telegram_id
    WHERE a.test_id = ANY($1::bigint[])
)
SELECT test_id, arm, MAX(days)::int AS days, COUNT(*)::int AS users, COUNT(*) FILTER (WHERE matured)::int AS matured,
    COUNT(*) FILTER (WHERE took_gift)::int AS took_gift, COUNT(*) FILTER (WHERE connected)::int AS connected,
    COUNT(*) FILTER (WHERE gift_ended)::int AS gift_ended,
    COUNT(*) FILTER (WHERE gift_ended AND payments > 0)::int AS paid_after_end,
    COUNT(*) FILTER (WHERE payments > 0)::int AS payers,
    COUNT(*) FILTER (WHERE matured AND payments > 0)::int AS matured_payers,
    COALESCE(SUM(rub), 0)::bigint AS rub, COALESCE(SUM(gift_rub), 0)::bigint AS gift_rub
FROM per_user GROUP BY test_id, arm
"""


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 1) if whole else 0.0


def summarize(rows: dict[str, dict], long_days: int) -> dict:
    from app.config import get_settings
    from app.experiments import compare
    items = []
    for arm in ARMS:
        data = {k: int(v) for k, v in (rows.get(arm) or {}).items() if k not in {"test_id", "arm"}}
        for key in ("users", "matured", "took_gift", "connected", "gift_ended", "paid_after_end", "payers",
                    "matured_payers", "rub", "gift_rub"):
            data.setdefault(key, 0)
        if not data.get("days"):
            data["days"] = long_days if arm == "long" else int(get_settings().trial_days or 0)
        n = data["users"]
        data.update(arm=arm, label=_label(arm, data["days"]), conversion=_pct(data["payers"], n),
                    connected_pct=_pct(data["connected"], n),
                    paid_after_end_pct=_pct(data["paid_after_end"], data["gift_ended"]),
                    rub_per_user=round(data["rub"] / n, 1) if n else 0.0)
        items.append(data)
    short, long = items
    verdicts = []
    if short["users"] and long["users"]:
        verdicts.append({"what": "Оплатили", **compare(long, short, "short")})
    return {"arms": items, "verdicts": verdicts}


async def overview() -> dict:
    tests = [dict(r) for r in await db._pool_req().fetch("SELECT * FROM gift_len_tests ORDER BY id DESC LIMIT 10")]
    rows = await db._pool_req().fetch(RESULTS_SQL, [t["id"] for t in tests]) if tests else []
    by: dict[int, dict] = {t["id"]: {} for t in tests}
    for row in rows:
        by[int(row["test_id"])][row["arm"]] = dict(row)

    def iso(v):
        return v.astimezone(timezone.utc).isoformat() if v is not None else None

    items = [{"id": t["id"], "running": t["stopped_at"] is None, "started_at": iso(t["started_at"]),
              "stopped_at": iso(t["stopped_at"]), "long_days": int(t["long_days"]),
              **summarize(by[t["id"]], int(t["long_days"]))} for t in tests]
    return {"items": items, "window_days": WINDOW_DAYS, "long_pct": LONG_PCT, "default_long_days": DEFAULT_LONG_DAYS}
