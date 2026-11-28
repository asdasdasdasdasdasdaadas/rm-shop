"""Statistics «Почему уходят»: where people stop and why, for one registration cohort.

Every person who registered in the period is followed to the furthest step they reached:
  Запустили бота → Взяли подарок → Добавили устройство → Подключились → Начали оплату → Оплатили
  → Оплатили повторно.
«Приложение получило ссылку» is known only for devices made after it started to be collected, so it is not a
funnel step: it splits the «добавили устройство, не подключились» reason instead.
A step counts everyone who reached it or any later one, so the funnel never grows.

Then everyone who stopped gets exactly one reason, the first that fits, from data the service keeps for good
(user and device columns, payments, delivered reminders, cabinet and onboarding events):
  not connected — blocked the bot before the gift, never took the gift (opened the cabinet or not), took the gift
    but added no device (found no app or not), the app never fetched the link, fetched it but never connected;
  connected, not paid — still has money, the gift ended and they blocked the bot, got no reminder, ignored the
    reminders, tapped but never opened a payment, opened a payment and did not pay.
People still inside the normal time for a step (registered less than FRESH_HOURS ago, or with money left) are
shown apart, so they are not counted as lost. Each reason can be opened as a list of people in «Пользователи».
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median

from app import db

PERIODS = (7, 30, 90, 365)
SOURCES = ("all", "ads", "referral", "organic")
SOURCE_LABELS = {"ads": "Реклама", "referral": "Приглашение", "organic": "Сами пришли"}
FRESH_HOURS = 48
PLATFORM_LABELS = {"ios": "iPhone / iPad", "android": "Android", "windows": "Windows", "macos": "macOS",
                   "linux": "Linux", "tv": "Телевизор", "": "Не выбрана"}

STEPS = (
    ("started", "Запустили бота"),
    ("gift", "Взяли подарок"),
    ("device", "Добавили устройство"),
    ("online", "Подключились к VPN"),
    ("checkout", "Начали оплату"),
    ("paid", "Оплатили"),
    ("repeat", "Оплатили повторно"),
)

CONNECT_REASONS = (
    ("c_fresh", "Ещё подключаются", "Пришли меньше 2 суток назад — пока рано считать потерянными"),
    ("c_blocked", "Заблокировали бота до подарка", "Ушли сразу, даже не взяв подарок"),
    ("c_no_cabinet", "Не открыли кабинет", "Запустили бота, но в кабинет так и не зашли"),
    ("c_no_gift", "Открыли кабинет, не взяли подарок", "Видели кабинет, но кнопку подарка не нажали"),
    ("c_no_gift_unknown", "Не взяли подарок", "Пришли до сбора данных о кабинете — не знаем, открывали ли его"),
    ("c_no_app", "Не нашли подходящее приложение", "На странице подключения не нашлось приложения для их телефона"),
    ("c_no_device", "Взяли подарок, не добавили устройство", "Подарок на балансе, но устройство не создано"),
    ("c_no_link", "Приложение не получило ссылку", "Устройство создано, но ни одно приложение не открыло ссылку подписки"),
    ("c_no_online", "Ссылка в приложении, но не подключились", "Приложение загрузило ссылку, а к серверу не вышло"),
    ("c_device_unknown", "Добавили устройство, не подключились", "Устройство создано до сбора данных о ссылке — не знаем, открыло ли его приложение"),
)
PAY_REASONS = (
    ("p_balance", "Ещё есть деньги на балансе", "Подарок или бонусы не кончились — решение ещё впереди"),
    ("p_blocked", "Подарок кончился — заблокировали бота", "Напоминания им уже не доходят"),
    ("p_no_message", "Подарок кончился — напоминаний не было", "После конца подарка бот им ничего не отправил"),
    ("p_ignored", "Получили напоминания, не нажали", "Сообщения дошли, но ни одну кнопку не нажали"),
    ("p_no_checkout", "Нажали, но оплату не открыли", "Перешли из напоминания, а счёт так и не создали"),
    ("p_not_paid", "Открыли оплату, но не оплатили", "Счёт создан, деньги не пришли"),
)
PAYER_STATES = (
    ("k_active", "Платят и пользуются", "Есть баланс или VPN был онлайн за последние 3 дня"),
    ("k_lapsed", "Платили и перестали", "Баланс кончился, VPN не включался больше 3 дней"),
)
REASONS = {key: (label, hint) for key, label, hint in CONNECT_REASONS + PAY_REASONS + PAYER_STATES}

FACTS_SQL = """
WITH base AS (
    SELECT u.telegram_id, u.first_name, u.username, u.created_at, u.bot_started_at, u.bot_blocked_at,
        u.trial_used, COALESCE(u.gift_claimed_at, CASE WHEN u.trial_used THEN u.created_at END) AS gift_at,
        u.first_device_at AS user_device_at, u.first_online_at, u.balance_exhausted_at, u.first_checkout_at,
        u.first_paid_at, COALESCE(u.has_paid_topup, FALSE) AS has_paid, COALESCE(u.balance_rub, 0) AS balance_rub,
        CASE WHEN u.ad_link_id IS NOT NULL THEN 'ads' WHEN u.referred_by IS NOT NULL THEN 'referral'
             ELSE 'organic' END AS source
    FROM users u
    WHERE u.created_at >= $1 AND u.created_at < $2 AND u.blocked_at IS NULL
)
SELECT b.*,
    COALESCE(b.user_device_at, d.first_device_at) AS device_at, d.devices, d.platform, d.client, d.sub_opened_at,
    d.traffic, d.last_online,
    (SELECT MIN(e.created_at) FROM onboarding_events e WHERE e.telegram_id = b.telegram_id AND e.stage = 'cabinet') AS cabinet_event_at,
    (SELECT MIN(v.started_at) FROM cabinet_visits v WHERE v.telegram_id = b.telegram_id) AS cabinet_visit_at,
    EXISTS (SELECT 1 FROM onboarding_events e WHERE e.telegram_id = b.telegram_id AND e.stage = 'connect_none') AS no_app_found,
    (SELECT COUNT(*) FROM online_days o WHERE o.telegram_id = b.telegram_id)::int AS online_days,
    ((SELECT COUNT(*) FROM pay_orders p WHERE p.telegram_id = b.telegram_id AND p.status = 'granted')
     + (SELECT COUNT(*) FROM ton_orders t WHERE t.telegram_id = b.telegram_id AND t.status = 'paid')
     + (SELECT COUNT(*) FROM payments s WHERE s.telegram_id = b.telegram_id))::int AS payments,
    (SELECT COALESCE(SUM(r.amount), 0) FROM payment_receipts r WHERE r.telegram_id = b.telegram_id)::int AS paid_rub,
    ((SELECT COUNT(*) FROM tickets t WHERE t.telegram_id = b.telegram_id)
     + (SELECT COUNT(*) FROM vpn_reports r WHERE r.telegram_id = b.telegram_id))::int AS complaints,
    rem.sent AS reminders_after_end, rem.clicked AS clicks_after_end
FROM base b
LEFT JOIN LATERAL (
    SELECT MIN(x.created_at) AS first_device_at, COUNT(*)::int AS devices,
        (ARRAY_AGG(COALESCE(x.platform, '') ORDER BY x.created_at))[1] AS platform,
        (ARRAY_AGG(COALESCE(x.client, '') ORDER BY x.created_at))[1] AS client,
        MIN(x.sub_opened_at) AS sub_opened_at, SUM(COALESCE(x.lifetime_traffic_bytes, 0))::bigint AS traffic,
        MAX(x.last_online_at) AS last_online
    FROM devices x WHERE x.telegram_id = b.telegram_id AND COALESCE(x.kind, '') <> 'router'
) d ON TRUE
LEFT JOIN LATERAL (
    SELECT COUNT(*)::int AS sent, COUNT(r.clicked_at)::int AS clicked FROM reminder_deliveries r
    WHERE r.telegram_id = b.telegram_id AND r.status = 'sent' AND b.balance_exhausted_at IS NOT NULL
      AND r.sent_at >= b.balance_exhausted_at - INTERVAL '1 day'
) rem ON TRUE
"""

TRACKING_SQL = """
SELECT
    (SELECT started_at FROM onboarding_tracking_epoch LIMIT 1) AS onboarding,
    (SELECT MIN(started_at) FROM cabinet_visits) AS cabinet_visits,
    (SELECT started_at FROM stats_tracking WHERE key = 'sub_opened') AS sub_opened,
    (SELECT MIN(day) FROM online_days) AS online_days,
    (SELECT MIN(created_at) FROM reminder_deliveries) AS reminders
"""


def _utc(value):
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _iso(value):
    value = _utc(value)
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _flags(r: dict, tracking: dict) -> dict:
    """The steps one person reached, each counted as reached when any later step was."""
    paid = bool(r.get("first_paid_at") or r.get("has_paid") or int(r.get("payments") or 0) > 0)
    repeat = int(r.get("payments") or 0) >= 2
    checkout = bool(r.get("first_checkout_at")) or paid
    online = bool(r.get("first_online_at"))
    link = bool(r.get("sub_opened_at")) or online
    device = bool(r.get("device_at")) or link
    gift = bool(r.get("trial_used")) or device
    started = bool(r.get("bot_started_at")) or gift
    own = {"started": started, "gift": gift, "device": device, "link": link, "online": online,
           "checkout": checkout, "paid": paid, "repeat": repeat}
    out, later = {}, False
    for key, _ in reversed(STEPS):
        later = later or own[key]
        out[key] = later
    out["link"] = link
    return out


def _link_tracked(r: dict, tracking: dict) -> bool:
    since = _utc(tracking.get("sub_opened"))
    device_at = _utc(r.get("device_at"))
    return bool(since and device_at and device_at >= since)


def _cabinet_seen(r: dict, tracking: dict) -> bool | None:
    """True / False when known, None for people who came before the cabinet was tracked."""
    if r.get("cabinet_event_at") or r.get("cabinet_visit_at") or r.get("trial_used"):
        return True
    since = _utc(tracking.get("onboarding"))
    created = _utc(r.get("created_at"))
    return False if since and created and created >= since else None


def reason_of(r: dict, flags: dict, now: datetime, tracking: dict) -> str | None:
    """The one reason this person stopped (or where they are now when they did not stop)."""
    created = _utc(r.get("created_at"))
    fresh = bool(created and now - created < timedelta(hours=FRESH_HOURS)) and not r.get("bot_blocked_at")
    if flags["paid"]:
        last = _utc(r.get("last_online"))
        active = int(r.get("balance_rub") or 0) > 0 or bool(last and now - last < timedelta(days=3))
        return "k_active" if active else "k_lapsed"
    if not flags["online"]:
        if not flags["started"]:
            return None  # never started the bot: not part of the funnel
        if fresh:
            return "c_fresh"
        if not flags["gift"] and not flags["device"]:
            if r.get("bot_blocked_at"):
                return "c_blocked"
            seen = _cabinet_seen(r, tracking)
            return "c_no_gift" if seen else "c_no_cabinet" if seen is False else "c_no_gift_unknown"
        if not flags["device"]:
            return "c_no_app" if r.get("no_app_found") else "c_no_device"
        if not flags["link"]:
            return "c_no_link" if _link_tracked(r, tracking) else "c_device_unknown"
        return "c_no_online"
    if int(r.get("balance_rub") or 0) > 0 or not r.get("balance_exhausted_at"):
        return "p_balance"
    if flags["checkout"]:
        return "p_not_paid"
    if r.get("bot_blocked_at"):
        return "p_blocked"
    if not int(r.get("reminders_after_end") or 0):
        return "p_no_message"
    if not int(r.get("clicks_after_end") or 0):
        return "p_ignored"
    return "p_no_checkout"


def _hours(a, b) -> float | None:
    a, b = _utc(a), _utc(b)
    if not a or not b or b < a:
        return None
    return (b - a).total_seconds() / 3600


def _median(values: list[float]) -> float | None:
    return round(median(values), 1) if values else None


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 1) if whole else 0.0


def _traffic_bucket(b: int) -> str:
    if b <= 0:
        return "0"
    if b < 100 * 2 ** 20:
        return "<100MB"
    if b < 2 ** 30:
        return "100MB-1GB"
    if b < 5 * 2 ** 30:
        return "1-5GB"
    return ">5GB"


TRAFFIC_LABELS = {"0": "Нет трафика", "<100MB": "до 100 МБ", "100MB-1GB": "100 МБ – 1 ГБ",
                  "1-5GB": "1–5 ГБ", ">5GB": "больше 5 ГБ"}


def build(rows: list[dict], now: datetime, tracking: dict) -> dict:
    people = []
    for r in rows:
        flags = _flags(r, tracking)
        people.append((r, flags, reason_of(r, flags, now, tracking)))
    started = [p for p in people if p[1]["started"]]

    # 1. The funnel.
    steps, prev = [], None
    for key, label in STEPS:
        count = sum(1 for _, f, _ in started if f[key])
        steps.append({"key": key, "label": label, "count": count, "share": _pct(count, len(started)),
                      "conv": None if prev is None else _pct(count, prev),
                      "lost": 0 if prev is None else max(0, prev - count)})
        prev = count

    # 2. Time between steps (medians in hours).
    pairs = (
        ("Запуск → подарок", "bot_started_at", "gift_at"),
        ("Подарок → устройство", "gift_at", "device_at"),
        ("Устройство → подключение", "device_at", "first_online_at"),
        ("Подключение → конец подарка", "first_online_at", "balance_exhausted_at"),
        ("Подключение → первая оплата", "first_online_at", "first_paid_at"),
    )
    timing = []
    for label, a, b in pairs:
        values = [h for h in (_hours(r.get(a), r.get(b)) for r, _, _ in started) if h is not None]
        timing.append({"label": label, "median_hours": _median(values), "people": len(values)})

    # 3. Reasons, each with its people's platform and app.
    reason_count = Counter(reason for _, _, reason in started if reason)
    by_platform: dict[str, Counter] = defaultdict(Counter)
    by_client: dict[str, Counter] = defaultdict(Counter)
    extra: dict[str, Counter] = defaultdict(Counter)
    for r, _, reason in started:
        if not reason:
            continue
        if reason in {"c_no_link", "c_no_online", "c_device_unknown", "c_no_app"}:
            by_platform[reason][PLATFORM_LABELS.get(r.get("platform") or "", r.get("platform") or "Другая")] += 1
            if r.get("client"):
                by_client[reason][str(r["client"])] += 1
        if int(r.get("complaints") or 0):
            extra[reason]["complained"] += 1
        if r.get("bot_blocked_at"):
            extra[reason]["blocked"] += 1

    def reason_rows(spec, base):
        out = []
        for key, label, hint in spec:
            n = reason_count.get(key, 0)
            out.append({"key": key, "label": label, "hint": hint, "count": n, "share": _pct(n, base),
                        "complained": extra[key]["complained"], "blocked": extra[key]["blocked"],
                        "platforms": by_platform[key].most_common(5), "clients": by_client[key].most_common(5)})
        return out

    not_online = sum(1 for _, f, _ in started if not f["online"])
    online_unpaid = sum(1 for _, f, _ in started if f["online"] and not f["paid"])
    payers = sum(1 for _, f, _ in started if f["paid"])

    # 4. How much the connected non-payers used the VPN before stopping.
    usage = Counter()
    usage_days = Counter()
    for r, f, reason in started:
        if f["online"] and not f["paid"] and reason != "p_balance":
            usage[_traffic_bucket(int(r.get("traffic") or 0))] += 1
            days = int(r.get("online_days") or 0)
            usage_days["0–1" if days <= 1 else "2–3" if days <= 3 else "4–7" if days <= 7 else "8+"] += 1
    paid_traffic = Counter(_traffic_bucket(int(r.get("traffic") or 0)) for r, f, _ in started if f["paid"])

    # 5. The same funnel by source and by the first device's platform.
    def segment(key_of) -> list[dict]:
        groups: dict[str, list] = defaultdict(list)
        for p in started:
            groups[key_of(p[0])].append(p[1])
        out = []
        for name, fl in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            n = len(fl)
            out.append({"name": name, "users": n, **{k: sum(1 for f in fl if f[k]) for k, _ in STEPS},
                        "online_pct": _pct(sum(1 for f in fl if f["online"]), n),
                        "paid_pct": _pct(sum(1 for f in fl if f["paid"]), n)})
        return out

    gift_ended = [p for p in started if p[0].get("balance_exhausted_at")]
    after_end = {"ended": len(gift_ended),
                 "paid_after": sum(1 for r, f, _ in gift_ended if f["paid"] and _utc(r.get("first_paid_at"))
                                   and _utc(r["first_paid_at"]) >= _utc(r["balance_exhausted_at"])),
                 "reminded": sum(1 for r, _, _ in gift_ended if int(r.get("reminders_after_end") or 0)),
                 "clicked": sum(1 for r, _, _ in gift_ended if int(r.get("clicks_after_end") or 0)),
                 "checkout": sum(1 for r, f, _ in gift_ended if f["checkout"]),
                 "blocked": sum(1 for r, _, _ in gift_ended if r.get("bot_blocked_at"))}

    return {
        "users": len(started),
        "not_online": not_online, "online_unpaid": online_unpaid, "payers": payers,
        "paid_rub": sum(int(r.get("paid_rub") or 0) for r, _, _ in started),
        "steps": steps,
        "timing": timing,
        "connect": reason_rows(CONNECT_REASONS, not_online),
        "pay": reason_rows(PAY_REASONS, online_unpaid),
        "payer_states": reason_rows(PAYER_STATES, payers),
        "after_end": after_end,
        "usage": [{"key": k, "label": TRAFFIC_LABELS[k], "unpaid": usage.get(k, 0), "paid": paid_traffic.get(k, 0)}
                  for k in TRAFFIC_LABELS],
        "usage_days": [{"label": k, "count": usage_days.get(k, 0)} for k in ("0–1", "2–3", "4–7", "8+")],
        "by_source": segment(lambda r: SOURCE_LABELS.get(r.get("source") or "", "—")),
        "by_platform": segment(lambda r: PLATFORM_LABELS.get(r.get("platform") or "", r.get("platform") or "Другая")
                               if r.get("device_at") else "Без устройства"),
    }


def _window(days: int, now: datetime) -> tuple[datetime, datetime]:
    if days not in PERIODS:
        raise ValueError("Выберите период: 7, 30, 90 или 365 дней")
    return now - timedelta(days=days), now


async def _rows(days: int, source: str, now: datetime) -> list[dict]:
    if source not in SOURCES:
        raise ValueError("Неизвестный источник")
    start, end = _window(days, now)
    rows = [dict(r) for r in await db._pool_req().fetch(FACTS_SQL, start, end)]
    return rows if source == "all" else [r for r in rows if r.get("source") == source]


async def _tracking() -> dict:
    row = await db._pool_req().fetchrow(TRACKING_SQL)
    return dict(row) if row else {}


async def overview(days: int = 30, source: str = "all") -> dict:
    now = datetime.now(timezone.utc)
    tracking = await _tracking()
    data = build(await _rows(days, source, now), now, tracking)
    notes = []
    if tracking.get("sub_opened"):
        notes.append({"key": "sub_opened", "since": _iso(tracking["sub_opened"]),
                      "text": "«Приложение получило ссылку» видно для устройств, созданных с этой даты; "
                              "у более старых — причина «не знаем, открыло ли приложение ссылку»."})
    if tracking.get("onboarding"):
        notes.append({"key": "onboarding", "since": _iso(tracking["onboarding"]),
                      "text": "Шаги кабинета и страницы подключения («не нашли приложение») пишутся с этой даты."})
    if tracking.get("online_days"):
        notes.append({"key": "online_days", "since": _iso(tracking["online_days"]),
                      "text": "Дни в сети считаются с этой даты, поэтому у ранних пользователей их меньше, чем было."})
    return {"days": days, "source": source, "fresh_hours": FRESH_HOURS, "notes": notes, **data}


async def ids_for(reason: str, days: int = 30, source: str = "all") -> list[int]:
    """People with this reason, for the «Пользователи» list."""
    if reason not in REASONS:
        raise ValueError("Неизвестная причина")
    now = datetime.now(timezone.utc)
    tracking = await _tracking()
    out = []
    for r in await _rows(days, source, now):
        flags = _flags(r, tracking)
        if flags["started"] and reason_of(r, flags, now, tracking) == reason:
            out.append(int(r["telegram_id"]))
    return out


def reason_label(reason: str) -> str:
    return REASONS.get(reason, ("", ""))[0]
