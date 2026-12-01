from __future__ import annotations

import time

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import db
from app.keyboards import help_connect_reply_keyboard, help_ticket_cancel_keyboard
from app.notices import notice_text
from app.tickets import attachments_from_message, receive_user_message

router = Router()

# Who pressed «Поддержка» (or another «write to us» button) and when: only then does a chat message become a ticket.
SUPPORT_SECONDS = 30 * 60
HINT_SECONDS = 5 * 60
_support_until: dict[int, float] = {}
_hinted: dict[int, float] = {}


def open_support(telegram_id: int) -> None:
    _support_until[int(telegram_id)] = time.monotonic() + SUPPORT_SECONDS


def close_support(telegram_id: int) -> None:
    _support_until.pop(int(telegram_id), None)


def support_open(telegram_id: int) -> bool:
    return _support_until.get(int(telegram_id), 0) > time.monotonic()


def _support_hint_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Написать в поддержку", callback_data="support_ticket")],
        [InlineKeyboardButton(text="Главное меню", callback_data="profile")],
    ])


@router.callback_query(F.data == "support_ticket")
async def support_hint(callback: CallbackQuery) -> None:
    await callback.answer()
    await start_support(callback.message, callback.from_user.id)


@router.callback_query(F.data == "help:connect")
async def help_connect(callback: CallbackQuery) -> None:
    await callback.answer()
    n = 0
    if callback.from_user:
        n = await db.device_count(callback.from_user.id)
    key = "help_connect_has_device" if n else "help_connect_no_device"
    await callback.message.answer(
        notice_text(key),
        reply_markup=help_connect_reply_keyboard(),
    )


@router.callback_query(F.data == "help:other")
async def help_other(callback: CallbackQuery) -> None:
    await callback.answer()
    await start_support(callback.message, callback.from_user.id, topic="other")


# ---------- short questions before the first message ----------
# telegram id -> {"topic", "answers", "qs", "at"}: what the person picked with the buttons; the answers go
# with their first message to support. Kept as long as the support window.
_flows: dict[int, dict] = {}


def _flow(telegram_id: int) -> dict | None:
    item = _flows.get(int(telegram_id))
    if item and time.monotonic() - item["at"] > SUPPORT_SECONDS:
        _flows.pop(int(telegram_id), None)
        return None
    return item


def pop_answers(telegram_id: int) -> str:
    """«Уточнения» for the ticket, once: the first message after the questions carries them."""
    from app import support_questions
    item = _flow(telegram_id)
    _flows.pop(int(telegram_id), None)
    if not item or not item.get("topic"):
        return ""
    return support_questions.summary(item["topic"], item.get("answers"), item.get("qs") or [])


def _topics_keyboard() -> InlineKeyboardMarkup:
    from app.support_questions import TOPICS
    rows = [[InlineKeyboardButton(text=f"{e} {label}", callback_data=f"sq:t:{key}")] for key, e, label in TOPICS]
    rows.append([InlineKeyboardButton(text="Сразу написать", callback_data="sq:w")])
    rows.append([InlineKeyboardButton(text="Отменить", callback_data="help_ticket_cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _question_keyboard(q: dict) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    for i, label in enumerate(q["options"]):
        row.append(InlineKeyboardButton(text=label, callback_data=f"sq:a:{q['id']}:{i}"))
        # short labels two in a row, long ones alone
        if len(row) == 2 or len(label) > 18:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="Пропустить вопросы", callback_data="sq:w")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


TOPIC_PROMPT = "💬 Что случилось? Выберите тему — так поддержка поможет быстрее.\n\nИли просто напишите сообщение."


async def start_support(message: Message, telegram_id: int, *, topic: str | None = None) -> None:
    """«Поддержка»: the next message goes to support; with no open dialog, a few questions with buttons first."""
    open_support(telegram_id)
    if await db.has_open_ticket(telegram_id):
        _flows.pop(int(telegram_id), None)
        await message.answer(notice_text("help_other"), reply_markup=help_ticket_cancel_keyboard())
        return
    from app import support_questions
    _flows[int(telegram_id)] = {"topic": None, "answers": {}, "qs": await support_questions.for_user(telegram_id),
                                "at": time.monotonic()}
    if topic:
        _flows[int(telegram_id)]["topic"] = topic
        text, markup = _next_step(int(telegram_id))
        await message.answer(text, reply_markup=markup)
        return
    await message.answer(TOPIC_PROMPT, reply_markup=_topics_keyboard())


def _next_step(telegram_id: int) -> tuple[str, InlineKeyboardMarkup]:
    from app import support_questions
    item = _flows.get(telegram_id) or {}
    picked = item.get("answers") or {}
    left = [q for q in support_questions.plan(item.get("topic") or "", item.get("qs") or []) if q["id"] not in picked]
    if left:
        q = left[0]
        return q["q"], _question_keyboard(q)
    return notice_text("help_other"), help_ticket_cancel_keyboard()


async def _show(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await callback.message.edit_text(text, reply_markup=markup)
    except Exception:
        await callback.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("sq:"))
async def support_question(callback: CallbackQuery) -> None:
    from app.support_questions import TOPIC_LABEL
    uid = callback.from_user.id
    parts = (callback.data or "").split(":")
    await callback.answer()
    open_support(uid)
    item = _flow(uid)
    if parts[1] == "w" or item is None:
        # «Сразу написать», or the questions are too old: just the message.
        await _show(callback, notice_text("help_other"), help_ticket_cancel_keyboard())
        return
    item["at"] = time.monotonic()
    if parts[1] == "t" and len(parts) == 3 and parts[2] in TOPIC_LABEL:
        item["topic"], item["answers"] = parts[2], {}
    elif parts[1] == "a" and len(parts) == 4 and parts[3].isdigit():
        item["answers"][parts[2]] = int(parts[3])
    text, markup = _next_step(uid)
    await _show(callback, text, markup)


@router.callback_query(F.data.startswith("ticket_close:"))
async def user_close_prompt(callback: CallbackQuery) -> None:
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    try:
        ticket_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректное обращение", show_alert=True)
        return
    ticket = await db.get_ticket(ticket_id)
    if not ticket or int(ticket["telegram_id"]) != callback.from_user.id:
        await callback.answer("Обращение не найдено", show_alert=True)
        return
    await callback.answer()
    await callback.message.answer("Закрыть обращение? Чтобы написать снова, нажмите «Поддержка» в меню.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Да, закрыть", callback_data=f"ticket_finish:{ticket_id}"),
        InlineKeyboardButton(text="Отмена", callback_data="ticket_cancel")]]))


@router.callback_query(F.data == "ticket_cancel")
async def user_close_cancel(callback: CallbackQuery) -> None:
    await callback.answer("Отменено")
    await callback.message.edit_text("Закрытие отменено.")


@router.callback_query(F.data.startswith("ticket_finish:"))
async def user_close_ticket(callback: CallbackQuery) -> None:
    from app.tickets import ticket_rating_keyboard
    try:
        ticket_id = int(callback.data.split(":")[1])
    except (ValueError, IndexError):
        await callback.answer("Некорректное обращение", show_alert=True)
        return
    updated = await db.close_user_ticket(callback.from_user.id, ticket_id)
    if not updated:
        await callback.answer("Обращение уже закрыто или недоступно", show_alert=True)
        return
    await callback.answer("Обращение закрыто")
    close_support(callback.from_user.id)
    from app.tickets import note_closed
    await note_closed(callback.bot, ticket_id, by_user=True)
    await callback.message.edit_text(f"Обращение №{ticket_id} закрыто.\nОцените помощь: 1 — плохо, 5 — отлично.", reply_markup=ticket_rating_keyboard(ticket_id))


# ---------- the «Канал обращений»: «Ответить» and «Закрыть» under a ticket's post ----------

@router.callback_query(F.data.startswith("tkc:"))
async def channel_ticket_action(callback: CallbackQuery) -> None:
    from app.config import get_settings
    from app import widgets_more
    from app.tickets import close_ticket
    uid = callback.from_user.id
    parts = (callback.data or "").split(":")
    if uid not in get_settings().admin_id_set:
        await callback.answer("Отвечать могут только администраторы бота", show_alert=True)
        return
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Некорректное обращение", show_alert=True)
        return
    action, tid = parts[1], int(parts[2])
    if action == "x":
        widgets_more.stop_reply(uid)
        await callback.answer("Отменено")
        try:
            await callback.message.edit_text(f"Ответ на обращение #{tid} отменён.")
        except Exception:
            pass
        return
    ticket = await widgets_more._ticket(tid)
    if not ticket:
        await callback.answer("Обращение не найдено", show_alert=True)
        return
    if action == "c":
        await close_ticket(callback.bot, tid)
        widgets_more.stop_reply(uid)
        await callback.answer("Обращение закрыто")
        return
    if action != "r":
        await callback.answer()
        return
    # «Ответить»: the admin's next message to the bot goes to the client, as with «Ответить здесь» on the card.
    widgets_more._replying[uid] = (tid, time.monotonic() + widgets_more.REPLY_SECONDS)
    from html import escape
    from app.tickets import preview
    last = preview(str(ticket.get("last_user_body") or ""), 300)
    name = escape(str(ticket.get("first_name") or "клиент"))
    try:
        await callback.bot.send_message(
            uid,
            f"✍️ <b>Ответ на обращение #{tid}</b> · {name}\n\n"
            f"Последнее сообщение: {escape(last)}\n\n"
            "Напишите ответ следующим сообщением — он уйдёт клиенту. Можно с фото или файлом.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Отменить", callback_data=f"tkc:x:{tid}")]]),
        )
    except Exception:
        widgets_more.stop_reply(uid)
        await callback.answer("Не могу написать вам в личку: откройте бота и нажмите «Старт», потом снова «Ответить».",
                              show_alert=True)
        return
    await callback.answer("Напишите ответ в личке бота")


@router.callback_query(F.data.startswith("ticket_rate:"))
async def user_rate_ticket(callback: CallbackQuery) -> None:
    try:
        _, raw_id, raw_rating = callback.data.split(":")
        updated = await db.rate_user_ticket(callback.from_user.id, int(raw_id), int(raw_rating))
    except (ValueError, TypeError):
        updated = None
    if not updated:
        await callback.answer("Оценка уже поставлена или обращение недоступно", show_alert=True)
        return
    await callback.answer("Спасибо за оценку!")
    await callback.message.edit_text(f"Обращение №{updated['id']} закрыто. Ваша оценка: {updated['support_rating']} из 5. Спасибо!")


@router.message(F.chat.type == "private")
async def ticket_from_chat(message: Message) -> None:
    if not message.from_user or message.from_user.is_bot:
        return
    text = (message.text or message.caption or "").strip()
    if text.startswith("/"):
        return
    files: list[dict] = []
    try:
        if message.photo or message.video or message.document or message.animation:
            files = await attachments_from_message(message.bot, message)
    except ValueError as exc:
        await message.answer(str(exc))
        return
    except Exception:
        if not text:
            await message.answer("Не удалось принять файл. Пришлите фото, PDF или ZIP.")
            return
    if not text and not files:
        return
    uid = message.from_user.id
    from app import widgets_more
    reply_to = widgets_more.reply_target(uid)
    if reply_to is not None:
        # An admin pressed «Ответить здесь» on a ticket card: this message is the answer.
        from app.config import get_settings
        from app.tickets import receive_admin_reply
        widgets_more.stop_reply(uid)
        if uid in get_settings().admin_id_set:
            try:
                await receive_admin_reply(message.bot, reply_to, text, files, admin_id=uid)
            except (KeyError, ValueError) as exc:
                await message.answer(f"Ответ не отправлен: {exc}")
                return
            await message.answer(f"✅ Ответ отправлен в обращение #{reply_to}.")
            return
    if not support_open(uid) and not await db.has_open_ticket(uid):
        # A message out of the blue is not a support request: point to the button instead of opening a ticket.
        now = time.monotonic()
        if now - _hinted.get(uid, -HINT_SECONDS) >= HINT_SECONDS:
            _hinted[uid] = now
            await message.answer(
                "Это сообщение никто не увидит: я бот и не читаю переписку.\n\n"
                "Нужна помощь — нажмите «Написать в поддержку», и следующее сообщение получит команда.",
                reply_markup=_support_hint_keyboard())
        return
    try:
        await receive_user_message(
            message.bot,
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            first_name=message.from_user.first_name,
            body=text + pop_answers(uid),
            source="bot",
            attachments=files,
        )
    except ValueError:
        return
