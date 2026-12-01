from __future__ import annotations

import logging
from html import escape

from aiogram import Bot

from app import db
from app.keyboards import with_referral_share
from app.notices import notice_text
from app.texts import rub_text

logger = logging.getLogger("rm-shop.payouts")


async def _edit_payout_posts(bot: Bot, items: list[dict], result: str) -> None:
    line = escape((result or "").rstrip(".")) + "."
    for item in items:
        html = str(item.get("html") or "").strip()
        text = f"{html}\n\n{line}" if html else line
        try:
            await bot.edit_message_text(
                text,
                chat_id=int(item["chat_id"]),
                message_id=int(item["message_id"]),
                reply_markup=None,
            )
        except Exception:
            try:
                await bot.edit_message_reply_markup(
                    chat_id=int(item["chat_id"]),
                    message_id=int(item["message_id"]),
                    reply_markup=None,
                )
            except Exception:
                logger.debug(
                    "Не удалось обновить заявку вывода %s/%s",
                    item.get("chat_id"),
                    item.get("message_id"),
                    exc_info=True,
                )


async def close_payout_admin_messages(bot: Bot, payout_id: int, result: str) -> None:
    items = await db.pop_mod_messages("payout", payout_id)
    await _edit_payout_posts(bot, items, result)


async def finish_referral_payout(bot: Bot, payout_id: int, action: str, admin_id: int | None) -> str:
    payout = await db.get_referral_payout(payout_id)
    if not payout:
        await close_payout_admin_messages(bot, payout_id, "Заявка не найдена")
        return "Заявка не найдена"
    result = await db.resolve_referral_payout(payout_id, action, admin_id)
    if result != "ok":
        await close_payout_admin_messages(bot, payout_id, result)
        return result
    telegram_id = int(payout["telegram_id"])
    amount = rub_text(int(payout["amount"] or 0))
    after = await db.get_user(telegram_id)
    balance_after = int((after or {}).get("balance_rub") or 0)
    if action == "paid":
        await db.log_billing_event(
            telegram_id,
            "referral_payout",
            source="admin",
            amount=0,
            balance_after=balance_after,
            note=f"Выплата #{payout_id}",
        )
        text = notice_text("referral_payout_paid", amount=amount)
        label = "Выплачено"
    else:
        await db.log_billing_event(
            telegram_id,
            "referral_payout",
            source="admin",
            amount=int(payout["amount"] or 0),
            balance_after=balance_after,
            note=f"Отказ по заявке #{payout_id}",
        )
        text = notice_text("referral_payout_rejected", amount=amount)
        label = "Отказано"
    try:
        await bot.send_message(telegram_id, text, reply_markup=with_referral_share(telegram_id))
    except Exception:
        logger.debug("Не удалось написать %s про вывод", telegram_id, exc_info=True)
    await close_payout_admin_messages(bot, payout_id, label)
    return label
