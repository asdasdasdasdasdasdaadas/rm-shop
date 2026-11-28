"""«Сутки в долг»: the first time the balance runs out, the VPN stays on for one more day.

Why: in November the gift ran out for 115 people and only one paid afterwards; the VPN switched off at once,
often at a bad moment. Now, once per person and only for those who have never paid, the billing lends the
price of the next day instead of switching the devices off. The loan is an ordinary trust_loans row
(kind='debt_day'): due in a day, it is taken from the balance, which goes below zero, so the next top-up
covers it first. The person gets one message with «⚡ Оплатить через СБП». A day later, without a top-up,
the devices switch off as before with the usual «мало баланса».
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app import db

logger = logging.getLogger("rm-shop.debt_day")

KIND = "debt_day"
NOTE = "Сутки в долг: VPN не выключился, вычтем из пополнения"

_TAKE_SQL = """
WITH ok AS (
    SELECT u.telegram_id FROM users u
    WHERE u.telegram_id = $1 AND NOT COALESCE(u.has_paid_topup, FALSE) AND u.blocked_at IS NULL
      AND COALESCE(u.balance_rub, 0) < $2
      AND NOT EXISTS (SELECT 1 FROM trust_loans t WHERE t.telegram_id = u.telegram_id
                      AND (t.kind = 'debt_day' OR t.collected_at IS NULL))
    FOR UPDATE
), loan AS (
    INSERT INTO trust_loans (telegram_id, amount, due_at, kind)
    SELECT telegram_id, $2, $3, 'debt_day' FROM ok
    RETURNING telegram_id
)
UPDATE users u SET balance_rub = COALESCE(u.balance_rub, 0) + $2
FROM loan WHERE u.telegram_id = loan.telegram_id
RETURNING u.balance_rub
"""


def enabled() -> bool:
    from app.config import get_settings
    return bool(getattr(get_settings(), "debt_day_enabled", False))


async def take(telegram_id: int, amount: int) -> int | None:
    """Lend `amount` (the day's price of the devices about to switch off). The new balance, or None when the
    person cannot have it: setting off, already paid once, had a debt day before, an open loan, or enough money."""
    if not enabled() or amount <= 0:
        return None
    due = datetime.now(timezone.utc) + timedelta(days=1)
    try:
        after = await db._pool_req().fetchval(_TAKE_SQL, int(telegram_id), int(amount), due)
    except Exception:
        logger.warning("Сутки в долг не оформились %s", telegram_id, exc_info=True)
        return None
    if after is None:
        return None
    try:
        await db.log_billing_event(int(telegram_id), "trust", source=KIND, amount=int(amount),
                                   balance_after=int(after), note=NOTE)
    except Exception:
        logger.warning("Сутки в долг: событие не записалось %s", telegram_id, exc_info=True)
    return int(after)


async def notify(bot, telegram_id: int, amount: int) -> bool:
    """One message: the VPN is still on, the day is owed, and the SBP button. Never raises."""
    if bot is None:
        return False
    from app.balance_notifications import balance_keyboard
    from app.notices import notice_text
    from app.quick_pay import with_sbp
    from app.reminder_tracking import send_reminder
    from app.texts import rub_text
    body = notice_text(KIND, amount=rub_text(int(amount)))
    try:
        if not await db.nudge_delivery_allowed(int(telegram_id), "low_balance"):
            return False
        await send_reminder(bot, int(telegram_id), body, kind=KIND, title="Сутки в долг",
                            reply_markup=with_sbp(balance_keyboard(), int(telegram_id)), preserve=True)
        await db.log_bot_message(kind=KIND, source="auto", telegram_id=int(telegram_id), title="Сутки в долг",
                                 body=body, status="sent")
        return True
    except Exception as exc:
        logger.warning("Сутки в долг: сообщение не ушло %s", telegram_id, exc_info=True)
        try:
            from app.tg_err import fail_extra
            await db.log_bot_message(kind=KIND, source="auto", telegram_id=int(telegram_id), title="Сутки в долг",
                                     body=body, status="failed", extra=fail_extra(exc))
        except Exception:
            pass
        return False
