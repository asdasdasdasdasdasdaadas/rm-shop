"""Пробная неделя: free calendar days of VPN on every device, instead of money on the balance.

Taking it (the bot's auto gift, «Подключить» in the cabinet) sets users.trial_week_days and puts nothing on the
balance. The days start at the first connection (db.activate_connected_trial sets trial_until), or at once for
someone who has already been online. While trial_until is ahead, the daily billing extends every device without
a charge, like a pause (app/balance.py), and the last marked day ends with the week, so the first paid day starts
exactly when the week ends. Then billing is the usual: the balance pays, or the VPN pauses.

The bot writes three times: on the third day (more devices are free too), a day before the end when the balance
will not carry on, and when it has ended (app/balance._notify_empty asks ended_text for the words).
People who took the old balance gift have trial_week_days NULL and nothing here touches them.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app import db
from app.config import get_settings
from app.texts import days_text, ru_plural

logger = logging.getLogger("rm-shop.trial_week")

MSK = ZoneInfo("Europe/Moscow")
LOOP_SECONDS = 600
MID_AFTER_DAYS = 2          # «3-й день недели»
ENDED_TEXT_DAYS = 3         # the «неделя закончилась» words, not the generic «не хватает баланса», this long after
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря")


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def when_text(dt: datetime, *, time: bool = True) -> str:
    """«9 декабря, 14:20» in Moscow time."""
    local = _aware(dt).astimezone(MSK)
    out = f"{local.day} {MONTHS[local.month - 1]}"
    return f"{out}, {local:%H:%M}" if time else out


def hours_text(n: int) -> str:
    return f"{n} {ru_plural(n, 'час', 'часа', 'часов')}"


def is_week(local: dict | None) -> bool:
    return bool(local and local.get("trial_week_days"))


def view(local: dict | None, now: datetime | None = None) -> dict | None:
    """What the cabinet shows of the week: None for someone who has not taken it (or took the old gift)."""
    if not is_week(local):
        return None
    now = now or datetime.now(timezone.utc)
    days = int(local["trial_week_days"])
    until = _aware(local.get("trial_until"))
    if until is None:
        return {"days": days, "waiting": True, "active": False, "ended": False, "until": None, "started_at": None,
                "hours_left": days * 24, "day": 0}
    started = until - timedelta(days=days)
    hours_left = max(0, int((until - now).total_seconds() // 3600))
    return {"days": days, "waiting": False, "active": until > now, "ended": until <= now,
            "until": until.isoformat(), "until_text": when_text(until), "started_at": started.isoformat(),
            "hours_left": hours_left, "day": min(days, max(1, int((now - started).total_seconds() // 86400) + 1))}


async def claim(telegram_id: int, local: dict | None, *, source: str) -> dict | None:
    """Give the week to this person. The length is the gift test's group (app/gift_test.py) or trial_days.
    Returns the claimed row (trial_week_days, trial_until, trial_waiting_connection, balance_rub) or None."""
    from app import gift_test
    days = await gift_test.gift_days(telegram_id, local)
    row = await db.claim_trial_week(telegram_id, days)
    if row is None:
        return None
    await gift_test.mark_granted(telegram_id)
    note = f"Пробная неделя: {days_text(days)} без списаний"
    if row.get("trial_until") is not None:
        note += f", до {when_text(row['trial_until'])}"
    else:
        note += ", начнётся с первого подключения"
    await db.log_billing_event(telegram_id, "trial", source=source, amount=0,
                               balance_after=int(row.get("balance_rub") or 0), note=note)
    return row


def granted_text(days: int) -> str:
    return (f"🎁 <b>Дарим {days_text(days)} VPN бесплатно</b> — на всех ваших устройствах, без карты.\n\n"
            "Дни пойдут, только когда вы впервые включите VPN. До этого они ждут вас.")


async def ended_text(telegram_id: int) -> str | None:
    """«Неделя закончилась» in place of the generic empty-balance message, for a few days after a week that
    was never followed by a payment."""
    try:
        local = await db.get_user(telegram_id)
    except Exception:
        return None
    if not is_week(local) or local.get("has_paid_topup"):
        return None
    until = _aware(local.get("trial_until"))
    now = datetime.now(timezone.utc)
    if until is None or until > now or until < now - timedelta(days=ENDED_TEXT_DAYS):
        return None
    price = max(1, int(get_settings().vpn_day_price_rub or 1))
    return ("🐸 <b>Пробная неделя закончилась</b>\n\n"
            "VPN на паузе. Пополните баланс — и всё заработает сразу, заново настраивать ничего не нужно.\n\n"
            f"{price} ₽ в день за устройство, без подписки: платите, только пока пользуетесь.")


MID_SQL = """
SELECT u.telegram_id, u.first_name, u.trial_until, u.trial_week_days
FROM users u
WHERE u.trial_week_days >= 5
  AND u.trial_until > NOW() + INTERVAL '2 days'
  AND u.trial_until - u.trial_week_days * INTERVAL '1 day' <= NOW() - $1 * INTERVAL '1 day'
  AND u.trial_mid_sent_at IS NULL
  AND u.bot_started_at IS NOT NULL AND u.bot_blocked_at IS NULL AND u.blocked_at IS NULL
ORDER BY u.trial_until
LIMIT 100
"""

# A day before the end, unless the balance already carries the devices past it.
LAST_DAY_SQL = """
SELECT u.telegram_id, u.first_name, u.trial_until, COALESCE(u.balance_rub, 0) AS balance_rub, n.c AS devices
FROM users u
JOIN (SELECT telegram_id, COUNT(*)::int AS c FROM devices WHERE COALESCE(kind, '') <> 'router'
      GROUP BY telegram_id) n ON n.telegram_id = u.telegram_id
WHERE u.trial_week_days IS NOT NULL
  AND u.trial_until > NOW() AND u.trial_until <= NOW() + INTERVAL '24 hours'
  AND u.trial_last_day_sent_at IS NULL
  AND COALESCE(u.balance_rub, 0) < $1 * n.c
  AND u.billing_paused_at IS NULL
  AND u.bot_started_at IS NOT NULL AND u.bot_blocked_at IS NULL AND u.blocked_at IS NULL
ORDER BY u.trial_until
LIMIT 100
"""


def mid_text(row: dict, now: datetime | None = None) -> str:
    until = _aware(row["trial_until"])
    left = max(1, -int(-(until - (now or datetime.now(timezone.utc))).total_seconds() // 86400))  # today counts
    return (f"🐸 Пробная неделя идёт: осталось <b>{days_text(left)}</b>.\n\n"
            f"Ноутбук и телевизор тоже можно подключить — бесплатно до {when_text(until, time=False)}.")


def last_day_text(row: dict) -> str:
    until = _aware(row["trial_until"])
    price = max(1, int(get_settings().vpn_day_price_rub or 1))
    local = until.astimezone(MSK)
    today = datetime.now(timezone.utc).astimezone(MSK).date()
    day = "сегодня" if local.date() == today else "завтра"
    return (f"⏳ <b>{day.capitalize()} в {local:%H:%M} пробная неделя закончится</b>\n\n"
            f"Чтобы VPN не выключился, пополните баланс: {price} ₽ в день за устройство, без подписки.")


async def _claim_mark(column: str, telegram_id: int) -> bool:
    return bool(await db._pool_req().fetchval(
        f"UPDATE users SET {column}=NOW() WHERE telegram_id=$1 AND {column} IS NULL RETURNING telegram_id",
        int(telegram_id)))


async def _send(bot, telegram_id: int, body: str, *, kind: str, title: str, markup) -> bool:
    from app.reminder_tracking import send_reminder
    from app.tg_err import fail_extra
    try:
        await send_reminder(bot, telegram_id, body, kind=kind, title=title, reply_markup=markup, preserve=True)
    except Exception as exc:
        logger.warning("Пробная неделя: «%s» не ушло %s", title, telegram_id, exc_info=True)
        await db.log_bot_message(kind=kind, source="auto", telegram_id=telegram_id, title=title, body=body,
                                 status="failed", extra=fail_extra(exc))
        return False
    await db.log_bot_message(kind=kind, source="auto", telegram_id=telegram_id, title=title, body=body, status="sent")
    return True


async def send_due(bot) -> dict:
    """One pass: the third-day note and the day-before warning, each once per person."""
    from app.keyboards import cabinet_keyboard
    sent = {"mid": 0, "last_day": 0}
    for row in await db._pool_req().fetch(MID_SQL, MID_AFTER_DAYS):
        tg = int(row["telegram_id"])
        if not await db.nudge_delivery_allowed(tg, "nudge_trial_week") or not await _claim_mark("trial_mid_sent_at", tg):
            continue
        if await _send(bot, tg, mid_text(dict(row)), kind="nudge_trial_week", title="Пробная неделя: 3-й день",
                       markup=cabinet_keyboard()):
            sent["mid"] += 1
    price = max(1, int(get_settings().vpn_day_price_rub or 1))
    for row in await db._pool_req().fetch(LAST_DAY_SQL, price):
        tg = int(row["telegram_id"])
        if not await db.nudge_delivery_allowed(tg, "trial_week_end") or not await _claim_mark("trial_last_day_sent_at", tg):
            continue
        from app.autopay import offer_ok
        from app.balance_notifications import balance_keyboard, with_autopay
        from app.quick_pay import with_sbp
        markup = with_sbp(with_autopay(balance_keyboard(), await offer_ok(tg)), tg)
        if await _send(bot, tg, last_day_text(dict(row)), kind="trial_week_end", title="Пробная неделя: последний день",
                       markup=markup):
            sent["last_day"] += 1
    return sent


async def loop(bot) -> None:
    while True:
        try:
            await send_due(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Пробная неделя: напоминания не прошли")
        await asyncio.sleep(LOOP_SECONDS)
