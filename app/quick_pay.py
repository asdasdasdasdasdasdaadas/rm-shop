"""«⚡ Оплатить 50 ₽ через СБП»: one tap in the chat creates an SBP invoice and sends its link.

Why: when the gift ran out, the old buttons opened the cabinet, where the person still had to pick a method and
confirm. Almost nobody got that far. This button skips the cabinet: the bot creates the RollyPay SBP invoice for the
amount on the button and answers with «Оплатить» — the bank app opens from there.
Shown only when SBP is configured and open to this person; otherwise the reminders keep their usual buttons.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from app import db

logger = logging.getLogger("rm-shop.quick_pay")

PREFIX = "sbp:"
REUSE_MINUTES = 15


def sbp_ready(telegram_id: int | None = None) -> bool:
    try:
        from app.config import get_settings
        from app.pay_methods import public_pay_methods
        if not get_settings().rub_method_ready("sbp"):
            return False
        return any(m["id"] == "sbp" for m in public_pay_methods(telegram_id))
    except Exception:
        return False


def amount() -> int:
    """The minimum top-up (50 ₽ by default): the smallest step back to a working VPN."""
    from app.config import get_settings
    return max(1, int(get_settings().balance_topup_min or 50))


def button(telegram_id: int | None = None, rub: int | None = None):
    """The «⚡ Оплатить N ₽ через СБП» button, or None when SBP cannot be paid right now."""
    if not sbp_ready(telegram_id):
        return None
    from aiogram.types import InlineKeyboardButton
    rub = int(rub or amount())
    return InlineKeyboardButton(text=f"⚡ Оплатить {rub} ₽ через СБП", callback_data=f"{PREFIX}{rub}", style="success")


def with_sbp(markup, telegram_id: int | None = None):
    """Put the SBP button on top of a reminder's keyboard (unchanged without SBP)."""
    if markup is None:
        return markup
    first = button(telegram_id)
    if first is None:
        return markup
    return markup.model_copy(update={"inline_keyboard": [[first]] + list(markup.inline_keyboard)})


async def create_rub_invoice(rp, telegram_id: int, code: str, plan: dict, method: str) -> dict:
    """A RollyPay invoice for this plan and method, saved to pay_orders. Raises ValueError with a text for people."""
    from app.payment_client import PaymentError, kopecks
    from app.config import get_settings
    settings = get_settings()
    if not settings.rub_method_ready(method):
        raise ValueError("Оплата в рублях не настроена")
    if rp is None:
        raise ValueError("Оплата не настроена")
    order_id = uuid.uuid4().hex
    try:
        data = await rp.create_payment(
            amount_rub=plan["rub_str"],
            order_id=order_id,
            description=f"{settings.brand_name}: {plan['title']}",
            customer_id=str(telegram_id),
            metadata={"telegram_id": str(telegram_id), "plan": code},
            payment_method=method,
        )
    except PaymentError as exc:
        logger.exception("RollyPay create failed: %s", exc)
        raise ValueError("Не удалось создать платёж") from exc
    pay_url = str(data.get("pay_url") or "")
    payment_id = str(data.get("payment_id") or "")
    if not pay_url or not payment_id:
        raise ValueError("Не удалось получить ссылку на оплату")
    await db.save_pay_order(order_id, telegram_id, code, payment_id, pay_url, method,
                            amount_kop=kopecks(plan["rub_str"]))
    return {"pay_url": pay_url, "order_id": order_id, "payment_id": payment_id}


async def _fresh_invoice(telegram_id: int, code: str) -> str | None:
    """The link of this person's SBP invoice for the same amount from the last minutes, so taps do not pile up."""
    user = await db.get_user(telegram_id)
    if not user or not user.get("checkout_payment_id") or not user.get("checkout_url"):
        return None
    started = user.get("checkout_started_at")
    if not started:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - started > timedelta(minutes=REUSE_MINUTES):
        return None
    order = await db.get_order_by_payment(user["checkout_payment_id"])
    if not str((order or {}).get("payment_id") or "").startswith("rolly:"):
        return None
    if order.get("status") != "created" or order.get("method") != "sbp" or order.get("plan_code") != code:
        return None
    return str(user["checkout_url"])


async def sbp_invoice(rp, telegram_id: int, rub: int) -> str:
    """The pay link for an SBP top-up of `rub`. Raises ValueError with a text for people."""
    from app.config import get_settings
    settings = get_settings()
    if not sbp_ready(telegram_id):
        raise ValueError("Оплата по СБП сейчас недоступна")
    step = max(1, int(settings.balance_topup_step or 50))
    if rub < amount() or rub % step:
        raise ValueError("Сумма устарела")
    code = f"b{int(rub)}"
    plan = settings.plan_by_code(code)
    if not plan:
        raise ValueError("Сумма устарела")
    reused = await _fresh_invoice(telegram_id, code)
    if reused:
        return reused
    return (await create_rub_invoice(rp, telegram_id, code, plan, "sbp"))["pay_url"]
