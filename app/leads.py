"""«Лиды»: how likely a person who has not paid yet is to buy, and how likely a payer is not to renew.

Both are a sum of plain signals (each with its points), so the admin sees not only the number but why:
  Намерение купить (never paid, reachable): connected and uses the VPN, opened the top-up or payment screens,
    made an invoice, a payment failed, tapped reminders, the gift is ending — minus going quiet.
  Риск непродления (paid at least once, still around): the balance runs out soon, stopped going online, uses it
    less, blocked the bot, paid only once, complaints, deleted a device — minus автопополнение.
Every Moscow day the scores are saved to lead_scores, and the tab checks them against what really happened
(how many «горячих» paid within 7 days, how many «высокий риск» stopped), so the weights can be trusted or fixed.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from app import db
from app.config import get_settings

logger = logging.getLogger(__name__)

INTENT_LEVELS = (("hot", "Горячие", 55), ("warm", "Тёплые", 25), ("cold", "Холодные", 0))
RISK_LEVELS = (("high", "Высокий риск", 55), ("mid", "Средний риск", 25), ("low", "Низкий риск", 0))
LEVEL_LABELS = {k: label for k, label, _ in INTENT_LEVELS + RISK_LEVELS}
# Non-payers are scored while they are «живые»: came lately or did something lately.
INTENT_ALIVE_DAYS = 60
# Payers are scored until they are gone: no money and no VPN for this long (then they are in «Почему уходят»).
RISK_GONE_DAYS = 30

FACTS_SQL = """
WITH base AS (
    SELECT u.telegram_id, u.first_name, u.username, u.created_at, u.bot_started_at, u.bot_blocked_at,
        u.first_online_at, u.balance_exhausted_at, COALESCE(u.balance_rub, 0) AS balance_rub,
        (COALESCE(u.has_paid_topup, FALSE) OR u.first_paid_at IS NOT NULL) AS paid, u.first_paid_at
    FROM users u
    WHERE u.blocked_at IS NULL AND u.bot_started_at IS NOT NULL
      AND ($1::bigint[] IS NULL OR u.telegram_id = ANY($1::bigint[]))
)
SELECT b.*,
    d.devices, d.last_online, d.traffic,
    (SELECT COUNT(*) FROM online_days o WHERE o.telegram_id = b.telegram_id AND o.day > CURRENT_DATE - 7)::int AS online_7,
    (SELECT COUNT(*) FROM online_days o WHERE o.telegram_id = b.telegram_id
        AND o.day > CURRENT_DATE - 14 AND o.day <= CURRENT_DATE - 7)::int AS online_prev_7,
    (SELECT COUNT(*) FROM cabinet_visits v WHERE v.telegram_id = b.telegram_id AND v.started_at > NOW() - INTERVAL '7 days')::int AS cabinet_7,
    e.pay_screens_7, e.pay_screens_all, e.bot_buy_7, e.checkout_7, e.checkout_all, e.pay_failed_14, e.last_event,
    (SELECT COUNT(*) FROM reminder_deliveries r WHERE r.telegram_id = b.telegram_id AND r.clicked_at > NOW() - INTERVAL '7 days')::int AS clicks_7,
    ((SELECT COUNT(*) FROM tickets t WHERE t.telegram_id = b.telegram_id AND t.created_at > NOW() - INTERVAL '14 days')
     + (SELECT COUNT(*) FROM vpn_reports r WHERE r.telegram_id = b.telegram_id AND r.created_at > NOW() - INTERVAL '14 days'))::int AS complaints_14,
    (SELECT COUNT(*) FROM device_exit_feedback f WHERE f.telegram_id = b.telegram_id AND f.created_at > NOW() - INTERVAL '30 days')::int AS exits_30,
    (SELECT COUNT(*) FROM users f WHERE f.referred_by = b.telegram_id)::int AS invited,
    EXISTS (SELECT 1 FROM autopay a WHERE a.telegram_id = b.telegram_id AND a.status = 'active') AS autopay,
    GREATEST(p.payments, (SELECT COUNT(*) FROM payment_receipts r WHERE r.telegram_id = b.telegram_id
                          AND r.amount > 0 AND COALESCE(r.router_days, 0) = 0)::int) AS payments, p.last_paid
FROM base b
LEFT JOIN LATERAL (
    SELECT COUNT(*)::int AS devices, MAX(x.last_online_at) AS last_online,
        SUM(COALESCE(x.lifetime_traffic_bytes, 0))::bigint AS traffic
    FROM devices x WHERE x.telegram_id = b.telegram_id AND COALESCE(x.kind, '') <> 'router'
) d ON TRUE
LEFT JOIN LATERAL (
    SELECT
        COUNT(*) FILTER (WHERE kind LIKE 'cab\\_%' AND created_at > NOW() - INTERVAL '7 days')::int AS pay_screens_7,
        COUNT(*) FILTER (WHERE kind LIKE 'cab\\_%')::int AS pay_screens_all,
        COUNT(*) FILTER (WHERE kind = 'bot_buy' AND created_at > NOW() - INTERVAL '7 days')::int AS bot_buy_7,
        COUNT(*) FILTER (WHERE kind = 'checkout' AND created_at > NOW() - INTERVAL '7 days')::int AS checkout_7,
        COUNT(*) FILTER (WHERE kind = 'checkout')::int AS checkout_all,
        COUNT(*) FILTER (WHERE kind = 'pay_failed' AND created_at > NOW() - INTERVAL '14 days')::int AS pay_failed_14,
        MAX(created_at) AS last_event
    FROM user_events WHERE telegram_id = b.telegram_id
) e ON TRUE
LEFT JOIN LATERAL (
    SELECT COUNT(*)::int AS payments, MAX(at) AS last_paid FROM (
        SELECT paid_at AS at FROM pay_orders WHERE telegram_id = b.telegram_id AND status = 'granted'
        UNION ALL SELECT paid_at FROM ton_orders WHERE telegram_id = b.telegram_id AND status = 'paid'
        UNION ALL SELECT created_at FROM payments WHERE telegram_id = b.telegram_id
    ) x
) p ON TRUE
"""


def _utc(value):
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _ago_days(value, now: datetime) -> float | None:
    value = _utc(value)
    return None if value is None else (now - value).total_seconds() / 86400


def _level(score: int, levels) -> str:
    return next(key for key, _, low in levels if score >= low)


def _n(r: dict, key: str) -> int:
    return int(r.get(key) or 0)


def _days_word(n: int) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} дня"
    return f"{n} дней"


def _times(n: int) -> str:
    return f"{n} раз" if not (2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14) else f"{n} раза"


def days_left(r: dict, price: int) -> float | None:
    """How many days the balance lasts at today's devices; None without devices."""
    devices = _n(r, "devices")
    if not devices:
        return None
    return max(0, _n(r, "balance_rub")) / (max(1, price) * devices)


def kind_of(r: dict, now: datetime) -> str | None:
    """«intent», «risk» or None (not scored: blocked the bot, gone or long inactive)."""
    if r.get("bot_blocked_at") and not r.get("paid"):
        return None
    created = _ago_days(r.get("created_at"), now)
    last = min((d for d in (_ago_days(r.get("last_online"), now), _ago_days(r.get("last_event"), now)) if d is not None),
               default=None)
    if not r.get("paid"):
        alive = (created is not None and created <= INTENT_ALIVE_DAYS) or (last is not None and last <= 14) \
            or _n(r, "cabinet_7") > 0 or _n(r, "online_7") > 0
        return "intent" if alive else None
    offline = _ago_days(r.get("last_online"), now)
    gone = _n(r, "balance_rub") <= 0 and (offline is None or offline > RISK_GONE_DAYS) and not r.get("autopay")
    return None if gone else "risk"


def intent(r: dict, now: datetime, price: int) -> tuple[int, list[tuple[str, int]]]:
    s: list[tuple[str, int]] = []
    if r.get("first_online_at"):
        s.append(("Подключался к VPN", 15))
    if _n(r, "online_7"):
        s.append((f"В сети {_days_word(_n(r, 'online_7'))} за неделю", min(15, 3 * _n(r, "online_7"))))
    gb = _n(r, "traffic") / 1024 ** 3
    if gb >= 1:
        s.append((f"Пользуется: {gb:.1f} ГБ трафика", 10))
    if _n(r, "pay_screens_7"):
        s.append((f"Открывал пополнение в кабинете: {_times(_n(r, 'pay_screens_7'))} за неделю", 20))
    elif _n(r, "pay_screens_all"):
        s.append(("Открывал пополнение раньше", 8))
    if _n(r, "bot_buy_7"):
        s.append(("Открывал оплату в боте", 10))
    if _n(r, "checkout_7"):
        s.append(("Создал счёт и не оплатил", 25))
    elif _n(r, "checkout_all"):
        s.append(("Создавал счёт раньше", 8))
    if _n(r, "pay_failed_14"):
        s.append(("Оплата не прошла", 10))
    if _n(r, "clicks_7"):
        s.append(("Нажимал кнопки в напоминаниях", 8))
    if _n(r, "cabinet_7") >= 2:
        s.append((f"Заходил в кабинет {_times(_n(r, 'cabinet_7'))} за неделю", 5))
    left = days_left(r, price)
    ended = _ago_days(r.get("balance_exhausted_at"), now)
    if (left is not None and left <= 1 and r.get("first_online_at")) or (ended is not None and ended <= 3):
        s.append(("Подарок кончается — момент решения", 10))
    if _n(r, "invited"):
        s.append(("Пригласил друзей", 5))
    offline = _ago_days(r.get("last_online"), now)
    if r.get("first_online_at") and offline is not None and offline > 7:
        s.append((f"Не в сети {_days_word(int(offline))}", -15))
    if ended is not None and ended > 14 and not _n(r, "online_7") and not _n(r, "pay_screens_7"):
        s.append((f"Подарок кончился {_days_word(int(ended))} назад", -15))
    if _n(r, "complaints_14"):
        s.append(("Жаловался на работу VPN", -5))
    return max(0, min(100, sum(p for _, p in s))), s


def risk(r: dict, now: datetime, price: int) -> tuple[int, list[tuple[str, int]]]:
    s: list[tuple[str, int]] = []
    left = days_left(r, price)
    if left is None:
        s.append(("Нет устройств", 20))
    elif left <= 1:
        s.append(("Баланса меньше чем на сутки", 35))
    elif left <= 3:
        s.append((f"Баланса на {_days_word(int(left))}", 25))
    elif left <= 7:
        s.append((f"Баланса на {_days_word(int(left))}", 10))
    offline = _ago_days(r.get("last_online"), now)
    if offline is None or offline > 7:
        s.append(("Не включал VPN больше недели" if offline else "Ни разу не был в сети", 30))
    elif offline > 3:
        s.append((f"Не в сети {_days_word(int(offline))}", 15))
    if _n(r, "online_prev_7") >= 3 and _n(r, "online_7") * 2 < _n(r, "online_prev_7"):
        s.append((f"Стал реже пользоваться: {_n(r, 'online_7')} дн. против {_n(r, 'online_prev_7')} неделей раньше", 10))
    if r.get("bot_blocked_at"):
        s.append(("Заблокировал бота — напоминания не дойдут", 25))
    if _n(r, "payments") <= 1:
        s.append(("Платил только один раз", 10))
    if _n(r, "pay_failed_14"):
        s.append(("Оплата не прошла", 10))
    if _n(r, "complaints_14"):
        s.append(("Обращался в поддержку или жаловался на VPN", 10))
    if _n(r, "exits_30"):
        s.append(("Удалял устройство за последний месяц", 15))
    if r.get("autopay"):
        s.append(("Включено автопополнение", -25))
    if _n(r, "pay_screens_7") or _n(r, "checkout_7"):
        s.append(("Открывал оплату или пополнял на этой неделе", -10))
    return max(0, min(100, sum(p for _, p in s))), s


def score(r: dict, now: datetime, price: int) -> dict | None:
    kind = kind_of(r, now)
    if not kind:
        return None
    value, signals = (intent if kind == "intent" else risk)(r, now, price)
    level = _level(value, INTENT_LEVELS if kind == "intent" else RISK_LEVELS)
    return {"kind": kind, "score": value, "level": level, "level_label": LEVEL_LABELS[level],
            "signals": [{"text": t, "points": p} for t, p in signals]}


async def _facts(ids: list[int] | None = None) -> list[dict]:
    return [dict(r) for r in await db._pool_req().fetch(FACTS_SQL, ids)]


async def scored(ids: list[int] | None = None) -> list[dict]:
    now = datetime.now(timezone.utc)
    price = int(get_settings().vpn_day_price_rub)
    out = []
    for r in await _facts(ids):
        sc = score(r, now, price)
        if sc:
            out.append({**r, **sc, "days_left": days_left(r, price)})
    return out


async def for_user(telegram_id: int) -> dict | None:
    rows = await scored([int(telegram_id)])
    if not rows:
        return None
    r = rows[0]
    return {k: r[k] for k in ("kind", "score", "level", "level_label", "signals")}


def _person(r: dict) -> dict:
    return {"telegram_id": r["telegram_id"], "first_name": r.get("first_name"), "username": r.get("username"),
            "score": r["score"], "level": r["level"], "signals": r["signals"], "balance_rub": _n(r, "balance_rub"),
            "days_left": None if r.get("days_left") is None else round(r["days_left"], 1),
            "last_online": r.get("last_online"), "created_at": r.get("created_at"), "payments": _n(r, "payments")}


ACCURACY_SQL = """
SELECT s.kind, s.level, COUNT(*)::int AS people,
    COUNT(*) FILTER (WHERE s.kind = 'intent' AND u.first_paid_at > s.day::timestamptz
                       AND u.first_paid_at <= s.day::timestamptz + INTERVAL '7 days')::int AS paid,
    COUNT(*) FILTER (WHERE s.kind = 'risk'
        AND NOT EXISTS (SELECT 1 FROM online_days o WHERE o.telegram_id = s.telegram_id
                          AND o.day > s.day + 7 AND o.day <= s.day + 14)
        AND NOT EXISTS (SELECT 1 FROM user_events e WHERE e.telegram_id = s.telegram_id AND e.kind = 'checkout'
                          AND e.created_at > s.day::timestamptz AND e.created_at <= s.day::timestamptz + INTERVAL '14 days')
    )::int AS stopped,
    MIN(s.day) AS since, MAX(s.day) AS till
FROM lead_scores s JOIN users u ON u.telegram_id = s.telegram_id
WHERE (s.kind = 'intent' AND s.day <= CURRENT_DATE - 7 AND s.day > CURRENT_DATE - 37)
   OR (s.kind = 'risk' AND s.day <= CURRENT_DATE - 14 AND s.day > CURRENT_DATE - 44)
GROUP BY s.kind, s.level
"""


async def overview(limit: int = 50) -> dict:
    rows = await scored()
    out: dict = {}
    for kind, levels in (("intent", INTENT_LEVELS), ("risk", RISK_LEVELS)):
        mine = sorted((r for r in rows if r["kind"] == kind), key=lambda r: (-r["score"], -_n(r, "telegram_id")))
        out[kind] = {
            "total": len(mine),
            "levels": [{"key": k, "label": label, "min": low, "count": sum(1 for r in mine if r["level"] == k)}
                       for k, label, low in levels],
            "top": [_person(r) for r in mine[:limit]],
            # Which signal appears most among the top level: what pushes people there.
            "signals": _signal_counts([r for r in mine if r["level"] == levels[0][0]]),
        }
    acc = [dict(r) for r in await db._pool_req().fetch(ACCURACY_SQL)]
    for kind, levels in (("intent", INTENT_LEVELS), ("risk", RISK_LEVELS)):
        by = {a["level"]: a for a in acc if a["kind"] == kind}
        out[kind]["accuracy"] = [{"key": k, "label": label, "people": (by.get(k) or {}).get("people", 0),
                                  "hit": (by.get(k) or {}).get("paid" if kind == "intent" else "stopped", 0)}
                                 for k, label, _ in levels]
        days = [a for a in acc if a["kind"] == kind]
        out[kind]["accuracy_since"] = min((a["since"] for a in days), default=None)
    tracking = await db._pool_req().fetchrow(
        "SELECT (SELECT started_at FROM stats_tracking WHERE key = 'user_events') AS events,"
        " (SELECT MIN(day) FROM lead_scores) AS scores")
    out["tracking"] = {"events": tracking["events"] if tracking else None,
                       "scores": tracking["scores"] if tracking else None}
    out["unreachable"] = await db._pool_req().fetchval(
        "SELECT COUNT(*)::int FROM users WHERE blocked_at IS NULL AND bot_blocked_at IS NOT NULL"
        " AND NOT (COALESCE(has_paid_topup, FALSE) OR first_paid_at IS NOT NULL)"
        " AND created_at > NOW() - make_interval(days => $1)", INTENT_ALIVE_DAYS)
    return out


def _signal_counts(rows: list[dict]) -> list[dict]:
    from collections import Counter
    import re
    c: Counter = Counter()
    for r in rows:
        for s in r["signals"]:
            if s["points"] > 0:
                # «Баланса на 2 дня» and «Баланса на 3 дня» are one signal here.
                c[re.sub(r"[:\s]*\d[\d.,]*\s*(ГБ|раза?|дн(ей|я|ень)?\.?|день|дня|дней).*$", "", s["text"]).strip()] += 1
    return [{"text": t, "count": n} for t, n in c.most_common(8)]


async def ids_for(level: str) -> list[int]:
    if level not in LEVEL_LABELS:
        raise ValueError("Неизвестная группа")
    return [int(r["telegram_id"]) for r in await scored() if r["level"] == level]


def _msk_today() -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=3)).date()


async def snapshot(day: date | None = None) -> int:
    """Save today's scores once; a second call the same day changes nothing."""
    day = day or _msk_today()
    rows = await scored()
    if not rows:
        return 0
    await db._pool_req().execute(
        """INSERT INTO lead_scores (day, kind, telegram_id, score, level)
           SELECT $1, k, t, s, l FROM unnest($2::text[], $3::bigint[], $4::int[], $5::text[]) AS v(k, t, s, l)
           ON CONFLICT DO NOTHING""",
        day, [r["kind"] for r in rows], [int(r["telegram_id"]) for r in rows], [int(r["score"]) for r in rows],
        [r["level"] for r in rows])
    return len(rows)


async def snapshot_loop() -> None:
    await asyncio.sleep(120)
    while True:
        try:
            day = _msk_today()
            done = await db._pool_req().fetchval("SELECT 1 FROM lead_scores WHERE day = $1 LIMIT 1", day)
            if not done:
                n = await snapshot(day)
                logger.info("Лиды: сохранили оценки за %s — %s чел.", day, n)
        except Exception:
            logger.exception("Лиды: не сохранили оценки за день")
        await asyncio.sleep(3600)
