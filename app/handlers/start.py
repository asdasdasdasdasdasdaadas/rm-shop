from __future__ import annotations

import logging
from app.funnel_ui import answer_funnel, edit_funnel

import re

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest

from app.tg_err import WidgetsOff
from aiogram.filters import Command, CommandObject, CommandStart
from app.cabinet_login import start_challenge_id
from aiogram.types import CallbackQuery, LinkPreviewOptions, Message

from app import db, friend_gifts
# Customers (paid or have a device) pass the channel check even after leaving the channel.
from app.access import channel_gate_passed as is_channel_member
from app.config import get_settings
from app.live import invited as live_invited
from app.keyboards import (
    channel_keyboard,
    profile_keyboard,
    profile_text,
    welcome_text,
)
from app.referrals import trial_is_available
from app.welcome import send_welcome_intro, send_welcome_continuation
from app.remnawave import RemnawaveClient
from app.sync import fetch_panel, has_access

async def _maybe_live_invite(row: dict | None) -> None:
    if not row or not row.get("referral_attached") or not row.get("referred_by"):
        return
    referrer = await db.get_user(int(row["referred_by"]))
    live_invited(referrer, row)


router = Router()


async def ack(callback: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    try:
        await callback.answer(text, show_alert=alert)
    except TelegramBadRequest:
        pass


def _parse_ref(payload: str | None) -> int | None:
    raw = (payload or "").strip()
    if raw.startswith("/start"):
        parts = raw.split(maxsplit=1)
        raw = parts[1] if len(parts) > 1 else ""
    if raw.startswith("ref_"):
        raw = raw.removeprefix("ref_")
        if raw.isdigit():
            return int(raw)
    return None


def _parse_ad(payload: str | None) -> str | None:
    raw = (payload or "").strip()
    if raw.startswith("/start"):
        parts = raw.split(maxsplit=1)
        raw = parts[1] if len(parts) > 1 else ""
    if not raw.startswith("ad_"):
        return None
    slug = raw[3:].strip().lower()
    if re.fullmatch(r"[a-z0-9]+(?:_[a-z0-9]+)*", slug) and 2 <= len(slug) <= 32:
        return slug
    return None


async def show_profile(target: Message | CallbackQuery, rw: RemnawaveClient) -> None:
    message = target.message if isinstance(target, CallbackQuery) else target
    from_user = target.from_user
    panel = None
    local = None
    if from_user:
        panel = await fetch_panel(rw, from_user.id)
        local = await db.get_user(from_user.id)
        if (local or {}).get("referred_by") and not (local or {}).get("referral_menu_bonus_at"):
            from app.referrals import maybe_reward_menu
            if await maybe_reward_menu(message.bot, from_user.id):
                local = await db.get_user(from_user.id)
    granted = None
    if from_user and trial_is_available(local):
        from app import auto_gift
        granted = await auto_gift.grant_if_auto(from_user.id)
        if granted is not None:
            local = await db.get_user(from_user.id)
    trial_available = trial_is_available(local)
    access = has_access(local, panel)
    text = profile_text(
        from_user.first_name if from_user else None,
        balance_rub=int((local or {}).get("balance_rub") or 0) if local else 0,
    )
    kb = profile_keyboard(
        trial_available=trial_available,
        has_access=access,
    )
    if isinstance(target, CallbackQuery):
        await ack(target)
        try:
            await edit_funnel(message,
                text, reply_markup=kb, preserve=True, link_preview_options=LinkPreviewOptions(is_disabled=True)
            )
        except TelegramBadRequest:
            await answer_funnel(message,
                text, reply_markup=kb, preserve=True, link_preview_options=LinkPreviewOptions(is_disabled=True)
            )
    else:
        await answer_funnel(message,
            text, reply_markup=kb, preserve=True, link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
    if granted is not None:
        from app import auto_gift
        from app.keyboards import onboarding_keyboard
        await answer_funnel(message, auto_gift.granted_text(), reply_markup=onboarding_keyboard(), preserve=True)
    if from_user:
        await db.mark_legal_notice(from_user.id)


async def gate_or_continue(event: Message | CallbackQuery) -> bool:
    user = event.from_user
    bot = event.bot
    if not await is_channel_member(bot, user.id):
        text = welcome_text()
        kb = channel_keyboard()
        if isinstance(event, CallbackQuery):
            await edit_funnel(event.message,
                text, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True)
            )
            await ack(event, "Сначала подпишитесь на канал", alert=True)
        else:
            await event.answer(
                text, reply_markup=kb, link_preview_options=LinkPreviewOptions(is_disabled=True)
            )
        await db.mark_legal_notice(user.id)
        return False
    await db.accept_legal_after_notice(user.id)
    await db.record_onboarding_event(user.id, "channel_passed")
    return True


async def _ad_greeting(message: Message, ad_id: int | None) -> None:
    """A newcomer from an ad link with its own greeting (Рост → Telegram Ads) reads it before the usual welcome."""
    if not ad_id or not message.from_user:
        return
    text = await db.ad_link_greeting(ad_id, message.from_user.id)
    if not text:
        return
    try:
        await message.answer(text, link_preview_options=LinkPreviewOptions(is_disabled=True))
    except TelegramBadRequest:
        await message.answer(text, parse_mode=None, link_preview_options=LinkPreviewOptions(is_disabled=True))


@router.message(CommandStart())
async def cmd_start(message: Message, rw: RemnawaveClient, command: CommandObject) -> None:
    payload = command.args or message.text
    login_id = start_challenge_id(command.args)
    ref = _parse_ref(payload)
    ad_id = None
    slug = _parse_ad(payload)
    if slug:
        ad_id = await db.touch_ad_link(slug)
    row = await db.upsert_user(
        message.from_user.id,
        message.from_user.username,
        message.from_user.first_name,
        referred_by=ref,
        ad_link_id=ad_id,
        entry="start",
        payload="lk" if login_id else command.args or "",
    )
    await db.mark_bot_started(message.from_user.id)
    await db.note_tg_profile(message.from_user.id, getattr(message.from_user, "is_premium", None),
                             getattr(message.from_user, "language_code", None))
    if login_id:
        # «Войти через Telegram» on the site: ask «Это вы?» and nothing else.
        from app.handlers.cabinet_login import open_from_start

        await open_from_start(message, login_id)
        return
    await _maybe_live_invite(row)
    gift_code = friend_gifts.code_from_start(command.args)
    if gift_code:
        # A gift link: the gift card is the answer. Newcomers still get the welcome and the channel step,
        # but nobody gets the profile on top of the card.
        await friend_gifts.send_gift_card(message, gift_code)
    in_channel = await is_channel_member(message.bot, message.from_user.id)
    if await db.claim_welcome_intro(message.from_user.id):
        await _ad_greeting(message, ad_id)
        ok = await send_welcome_intro(
            message,
            in_channel=in_channel,
        )
        if ok:
            return
    if not in_channel:
        await answer_funnel(message,
            welcome_text(), reply_markup=channel_keyboard(), link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
        await db.mark_legal_notice(message.from_user.id)
        return
    if gift_code:
        return
    await show_profile(message, rw)


@router.callback_query(F.data == "welcome:continue")
async def welcome_continue(callback: CallbackQuery) -> None:
    await ack(callback, "Спасибо! Продолжим 🤝")
    local=await db.get_user(callback.from_user.id)
    if not local:
        return
    await send_welcome_continuation(callback.message, callback.from_user.id,
        in_channel=await is_channel_member(callback.bot,callback.from_user.id))
    await db.complete_welcome_support(callback.from_user.id)
    await db.record_onboarding_event(callback.from_user.id, "welcome_continue")
    if await is_channel_member(callback.bot, callback.from_user.id):
        await db.record_onboarding_event(callback.from_user.id, "channel_passed")
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "check_sub")
async def check_sub(callback: CallbackQuery, rw: RemnawaveClient) -> None:
    await db.upsert_user(
        callback.from_user.id,
        callback.from_user.username,
        callback.from_user.first_name,
    )
    if not await is_channel_member(callback.bot, callback.from_user.id, force=True):
        await ack(callback, "Подписка не найдена. Подпишитесь и нажмите ещё раз.", alert=True)
        return
    await db.accept_legal_after_notice(callback.from_user.id)
    await db.record_onboarding_event(callback.from_user.id, "channel_passed")
    await show_profile(callback, rw)


@router.callback_query(F.data == "accept_legal")
async def accept_legal(callback: CallbackQuery, rw: RemnawaveClient) -> None:
    if not await is_channel_member(callback.bot, callback.from_user.id):
        await edit_funnel(callback.message,
            welcome_text(), reply_markup=channel_keyboard(), link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
        await ack(callback, "Сначала подпишитесь на канал", alert=True)
        return
    await db.upsert_user(
        callback.from_user.id,
        callback.from_user.username,
        callback.from_user.first_name,
    )
    await db.accept_legal(callback.from_user.id)
    await show_profile(callback, rw)


@router.callback_query(F.data == "profile")
async def open_profile(callback: CallbackQuery, rw: RemnawaveClient) -> None:
    if not await gate_or_continue(callback):
        return
    await show_profile(callback, rw)


@router.callback_query(F.data == "try_again")
async def try_again(callback: CallbackQuery, rw: RemnawaveClient) -> None:
    user = callback.from_user
    await ack(callback)
    await db.upsert_user(user.id, user.username, user.first_name)
    if not await is_channel_member(callback.bot, user.id):
        await answer_funnel(callback.message,
            welcome_text(), reply_markup=channel_keyboard(), link_preview_options=LinkPreviewOptions(is_disabled=True)
        )
        await db.mark_legal_notice(user.id)
        return
    await db.accept_legal_after_notice(user.id)
    await show_profile(callback, rw)


@router.message(Command("welcome_sticker"))
async def cmd_welcome_sticker(message: Message) -> None:
    settings = get_settings()
    if message.from_user.id not in settings.admin_id_set:
        return
    sticker = None
    replied = message.reply_to_message
    if replied and replied.sticker:
        sticker = replied.sticker
    elif message.sticker:
        sticker = message.sticker
    if not sticker:
        await message.answer(
            "Ответьте командой /welcome_sticker на стикер — его покажем при первом запуске бота."
        )
        return
    await db.set_welcome_sticker_file_id(sticker.file_id)
    await message.answer("Стикер для первого запуска сохранён.")


@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    settings = get_settings()
    if message.from_user.id not in settings.admin_id_set:
        return
    base = (settings.webapp_public_url or "").rstrip("/") or f"http://127.0.0.1:{settings.webapp_port}"
    await message.answer(f"Админка: {base}/admin")


@router.message(Command("widget"))
async def cmd_widget(message: Message) -> None:
    """Test of the Bot API 10.4 balance widget; admins only until it is rolled out."""
    if message.from_user.id not in get_settings().admin_id_set:
        return
    from app.widgets import send_balance_widget
    try:
        await send_balance_widget(message.bot, message.from_user.id)
    except TelegramBadRequest as exc:
        await message.answer(f"Виджет не отправился: {exc.message}")
    except WidgetsOff:
        await message.answer("Виджеты выключены: Настройки → Сервис и поддержка → «Карточки-виджеты в чате».")


@router.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    """Live service numbers for today as a widget; admins only."""
    if message.from_user.id not in get_settings().admin_id_set:
        return
    from app.widgets import send_stats_widget
    try:
        await send_stats_widget(message.bot, message.from_user.id)
    except TelegramBadRequest as exc:
        await message.answer(f"Виджет не отправился: {exc.message}")
    except WidgetsOff:
        await message.answer("Виджеты выключены: Настройки → Сервис и поддержка → «Карточки-виджеты в чате».")
    except Exception as exc:
        logging.getLogger(__name__).exception("Виджет статистики не собрался")
        await message.answer(f"Статистика не собралась: {type(exc).__name__}")


@router.message(Command("forecast"))
async def cmd_forecast(message: Message) -> None:
    """Expected repeat payments for 7 and 30 days and whose balance ends soon, as a widget; admins only."""
    if message.from_user.id not in get_settings().admin_id_set:
        return
    from app.widgets_more import send_forecast_widget
    try:
        await send_forecast_widget(message.bot, message.from_user.id)
    except TelegramBadRequest as exc:
        await message.answer(f"Виджет не отправился: {exc.message}")
    except WidgetsOff:
        await message.answer("Виджеты выключены: Настройки → Сервис и поддержка → «Карточки-виджеты в чате».")
    except Exception as exc:
        logging.getLogger(__name__).exception("Виджет прогноза не собрался")
        await message.answer(f"Прогноз не собрался: {type(exc).__name__}")


@router.message(Command("digest"))
async def cmd_digest(message: Message) -> None:
    """Yesterday's results (Moscow time) as a widget; admins only."""
    if message.from_user.id not in get_settings().admin_id_set:
        return
    from datetime import datetime, timedelta
    from app.widgets_more import MSK, send_digest_widget
    day = datetime.now(MSK).date() - timedelta(days=1)
    try:
        await send_digest_widget(message.bot, message.from_user.id, day)
    except TelegramBadRequest as exc:
        await message.answer(f"Виджет не отправился: {exc.message}")
    except WidgetsOff:
        await message.answer("Виджеты выключены: Настройки → Сервис и поддержка → «Карточки-виджеты в чате».")
    except Exception as exc:
        logging.getLogger(__name__).exception("Виджет итогов дня не собрался")
        await message.answer(f"Итоги не собрались: {type(exc).__name__}")


@router.message(Command("ton"))
async def cmd_ton(message: Message, command: CommandObject) -> None:
    """Top up in TON: «/ton 2,5» sends the card at once, bare «/ton» asks how much.
    Admins can use it before the switch in the admin panel is on."""
    from app import ton
    if not ton.allowed(message.from_user.id):
        return
    try:
        if command.args:
            error = await ton.amount_reply(message.bot, message.from_user.id, command.args)
            if error:
                await message.answer(error)
        else:
            await ton.ask_amount(message.bot, message.from_user.id)
    except Exception as exc:
        logging.getLogger(__name__).warning("Оплата TON не открылась", exc_info=True)
        if message.from_user.id in get_settings().admin_id_set:
            await message.answer(f"Карточка Gram (TON) не отправилась: {getattr(exc, 'message', None) or type(exc).__name__}")


@router.message(Command("pay"))
async def cmd_pay(message: Message) -> None:
    """/pay from the command menu: the balance and one button straight to the top-up screen."""
    if not await gate_or_continue(message):
        return
    from app import funnel_board
    from app.texts import rub_text
    uid = message.from_user.id
    local = await db.get_user(uid) or {}
    buttons = [{"action": "topup", "text": "Пополнить баланс"}]
    bonus = await funnel_board.first_bonus_for(uid, buttons)
    body = (f"💳 <b>Пополнение баланса</b>\n\nБаланс: <b>{rub_text(int(local.get('balance_rub') or 0))}</b> · "
            f"{rub_text(get_settings().vpn_day_price_rub)} в день за устройство.")
    await answer_funnel(message, funnel_board.with_first_bonus(body, bonus),
                        reply_markup=funnel_board.markup(buttons, uid, bonus=bonus))


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    """/help from the command menu: the next message goes to support."""
    from app.handlers.tickets import open_support
    from app.keyboards import help_ticket_cancel_keyboard
    from app.notices import notice_text
    open_support(message.from_user.id)
    await message.answer(notice_text("help_other"), reply_markup=help_ticket_cancel_keyboard())


def _ton_amount_message(message: Message) -> bool:
    """The answer to «Сколько TON отправить?»: a number, or anything sent as a reply to that question."""
    from app import ton
    text = message.text or ""
    if not message.from_user or text.startswith("/") or not ton.awaiting_amount(message.from_user.id):
        return False
    reply = message.reply_to_message
    return ton.parse_amount(text) is not None or bool(reply and reply.from_user and reply.from_user.is_bot)


@router.message(F.chat.type == "private", F.text, _ton_amount_message)
async def ton_amount(message: Message) -> None:
    from app import ton
    try:
        error = await ton.amount_reply(message.bot, message.from_user.id, message.text)
    except Exception:
        logging.getLogger(__name__).warning("Виджет TON не отправился", exc_info=True)
        error = "Не получилось открыть оплату в Gram (TON), попробуйте позже"
    if error:
        await message.answer(error)


@router.callback_query(F.data == "ton_pay")
async def ton_pay_button(callback: CallbackQuery) -> None:
    from app import ton
    if not ton.allowed(callback.from_user.id):
        await ack(callback, "Оплата в Gram (TON) сейчас недоступна", alert=True)
        return
    try:
        await ton.ask_amount(callback.bot, callback.from_user.id)
    except Exception:
        logging.getLogger(__name__).warning("Виджет TON не отправился", exc_info=True)
        await ack(callback, "Не получилось открыть оплату в Gram (TON), попробуйте позже", alert=True)
        return
    await ack(callback)


