"""«Логи активности»: one stream of what people do in the bot and what admins do.

Written here (activity_log):
  people in the bot — commands and button presses (with the button's own text); support messages, by length
    only (the text itself stays in support);
  admins — every change made in the web panel (path, the person it concerned, a few safe fields of the request,
    never passwords, tokens or message texts), support replies and closed tickets from the panel or Telegram.
Read together with user_events: cabinet payment screens, invoices and failed payments.

Writing never fails the action it describes: errors are logged and dropped. Old rows go after
activity_log_keep_days.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Any

from aiogram import BaseMiddleware
from aiohttp import web

from app import db
from app.config import get_settings

logger = logging.getLogger(__name__)
_tasks: set[asyncio.Task] = set()

# Group → what it shows; «cab» and «pay» are user_events.
GROUPS = {"bot": "Действия в боте", "support": "Поддержка", "cab": "Кабинет", "pay": "Оплаты", "admin": "Админ-действия"}
CAB_KINDS = ("cab_topup", "cab_method", "cab_paychoice", "cab_plus", "cab_autopay", "cab_promise")
PAY_KINDS = ("checkout", "pay_failed")
# Fields of an admin request worth keeping: amounts, switches and choices, never free text or secrets.
SAFE_FIELDS = ("amount", "days", "blocked", "paused", "enabled", "action", "status", "delta", "rub", "percent",
               "kind", "group", "ids", "count", "all_matching")

ADMIN_ROUTES: list[tuple[str, str]] = [
    (r"users/bulk", "Массовое действие с клиентами"),
    (r"users/purge-bot-blockers", "Удалил заблокировавших бота"),
    (r"users/purge-deleted-accounts", "Удалил удалённые аккаунты"),
    (r"users/\d+/devices/\d+/reissue", "Перевыпустил ключ устройства"),
    (r"users/\d+/grant", "Выдал дни"),
    (r"users/\d+/balance", "Изменил баланс"),
    (r"users/\d+/trial-reset", "Сбросил пробный период"),
    (r"users/\d+/message", "Написал клиенту"),
    (r"users/\d+/cabinet-link", "Создал ссылку в кабинет"),
    (r"users/\d+/delete", "Удалил клиента"),
    (r"users/\d+/block", "Изменил блокировку"),
    (r"users/\d+/billing-pause", "Пауза тарификации"),
    (r"users/\d+/gift-unlimited", "Безлимитный подарок"),
    (r"users/\d+/autopay", "Автопополнение клиента"),
    (r"users/\d+/cases", "Кейсы клиента"),
    (r"users/\d+/node-logs", "Логи ноды клиента"),
    (r"settings/referrals", "Изменил реферальные настройки"),
    (r"settings", "Изменил настройки"),
    (r"broadcast/media", "Загрузил медиа рассылки"),
    (r"broadcast", "Рассылка"),
    (r"messages/retry-failed", "Повторил неотправленные сообщения"),
    (r"messages/\d+/retry", "Повторил сообщение"),
    (r"payouts/\d+", "Решение по выплате"),
    (r"ads/\d+/archive", "Убрал рекламную ссылку в архив"),
    (r"ads/\d+/spend", "Указал расход на рекламу"),
    (r"ads", "Создал рекламную ссылку"),
    (r"partners/\d+/revoke", "Отозвал партнёра"),
    (r"partners", "Партнёры"),
    (r"region-filter", "Фильтр по региону"),
    (r"flags", "Переключил флаг"),
    (r"subscriptions/replace", "Заменил подписки"),
    (r"maintenance/photo", "Удалил фото техработ"),
    (r"maintenance", "Техработы"),
    (r"experiments/\d+/stop", "Остановил A/B-тест"),
    (r"experiments", "A/B-тест"),
    (r"gift-test|auto-gift|welcome-test|install-test|frog-test", "Настроил тест"),
    (r"tg-ads.*", "Telegram Ads"),
    (r"sharing-check", "Проверка шеринга"),
    (r"expenses.*", "Затраты"),
    (r"friend-nft", "NFT для друзей"),
    (r"ton/scan", "Проверил оплаты TON"),
    (r"backups/restore", "Восстановил резервную копию"),
    (r"backups/delete", "Удалил резервную копию"),
    (r"backups", "Создал резервную копию"),
    (r"export\.xlsx", "Выгрузил таблицу"),
]
# Requests that log themselves (tickets: action and target are inside a multipart body) or change nothing.
SKIP_ROUTES = re.compile(r"^/admin/api/(tickets/\d+|logout)$")


def _spawn(coro) -> None:
    try:
        task = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:
        coro.close()
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def record(kind: str, title: str, *, actor: str = "user", telegram_id: int | None = None,
                 target_id: int | None = None, meta: dict | None = None) -> None:
    try:
        await db._pool_req().execute(
            "INSERT INTO activity_log (actor, telegram_id, target_id, kind, title, meta) VALUES ($1, $2, $3, $4, $5, $6::jsonb)",
            actor, telegram_id, target_id, kind[:120], title[:300], json.dumps(meta, ensure_ascii=False, default=str) if meta else None)
    except Exception:
        logger.warning("Событие %s не записано в логи активности", kind, exc_info=True)


def record_soon(kind: str, title: str, **kw: Any) -> None:
    """Records without holding up the handler."""
    _spawn(record(kind, title, **kw))


# ---------- the bot ----------

def _button_text(callback) -> str:
    markup = getattr(getattr(callback, "message", None), "reply_markup", None)
    for row in getattr(markup, "inline_keyboard", None) or []:
        for b in row:
            if getattr(b, "callback_data", None) == callback.data:
                return str(b.text or "")
    return ""


def describe_message(message) -> tuple[str, str, dict]:
    text = message.text or message.caption or ""
    if text.startswith("/"):
        cmd = text.split()[0].split("@")[0][:40]
        arg = text[len(text.split()[0]):].strip()
        return f"command:{cmd}", f"Команда {cmd}", ({"arg": arg[:64]} if arg else {})
    if message.photo or message.document or message.video or message.voice:
        what = "фото" if message.photo else "файл" if message.document else "видео" if message.video else "голосовое"
        return "message:media", f"Прислал {what}", {}
    if message.contact:
        return "message:contact", "Поделился контактом", {}
    return "message", "Написал сообщение", {"length": len(text)}


class ActivityMiddleware(BaseMiddleware):
    """Outer middleware on messages and button presses: one row per thing a person did in the bot."""

    async def __call__(self, handler, event, data):
        try:
            user = getattr(event, "from_user", None)
            if user and not getattr(user, "is_bot", False):
                actor = "admin_bot" if user.id in get_settings().admin_id_set else "user"
                if getattr(event, "data", None) is not None:  # a button press
                    label = _button_text(event)
                    record_soon(f"callback:{str(event.data)[:60]}", f"Нажал «{label}»" if label else "Нажал кнопку",
                                actor=actor, telegram_id=user.id)
                elif getattr(event, "chat", None) is not None and event.chat.type == "private":
                    kind, title, meta = describe_message(event)
                    # Plain messages and files go to support, which records them itself (app/tickets.py).
                    if kind.startswith("command:") or kind == "message:contact":
                        record_soon(kind, title, actor=actor, telegram_id=user.id, meta=meta or None)
        except Exception:
            logger.debug("Логи активности: событие бота пропущено", exc_info=True)
        return await handler(event, data)


# ---------- the web panel ----------

def admin_title(path: str) -> str:
    rest = path.removeprefix("/admin/api/")
    for pattern, title in ADMIN_ROUTES:
        if re.fullmatch(pattern, rest):
            return title
    return rest


def _target(path: str, body: dict) -> int | None:
    m = re.search(r"/users/(\d+)", path)
    if m:
        return int(m.group(1))
    for key in ("telegram_id", "user_id"):
        try:
            return int(body.get(key)) if body.get(key) not in (None, "") else None
        except (TypeError, ValueError):
            continue
    return None


def safe_fields(body: dict) -> dict:
    out = {}
    for key in SAFE_FIELDS:
        if key in body and body[key] not in (None, ""):
            v = body[key]
            out[key] = len(v) if isinstance(v, list) and key == "ids" else v if isinstance(v, (int, float, bool)) else str(v)[:40]
    if isinstance(body.get("text"), str) and body["text"]:
        out["text_length"] = len(body["text"])
    return out


@web.middleware
async def admin_activity_middleware(request: web.Request, handler):
    path = request.path
    if request.method in ("GET", "HEAD", "OPTIONS") or not path.startswith("/admin/api/") or SKIP_ROUTES.match(path):
        return await handler(request)
    body: dict = {}
    if request.content_type == "application/json" and (request.content_length or 0) <= 65536:
        try:
            raw = await request.json()  # aiohttp keeps the body: the handler reads it again
            body = raw if isinstance(raw, dict) else {}
        except Exception:
            body = {}
    response = await handler(request)
    status = getattr(response, "status", 200)
    if path == "/admin/api/login":
        record_soon("admin:login", "Вход в панель" if status < 400 else "Неудачная попытка входа", actor="admin",
                    meta={"ip": request.remote, "ok": status < 400})
        return response
    from app.admin import _authed
    if status == 401 or not _authed(request):
        return response
    meta = {"path": path.removeprefix("/admin/api/"), "method": request.method, **safe_fields(body)}
    if status >= 400:
        meta["status"] = status
    record_soon("admin:" + meta["path"].split("/")[0], admin_title(path) + (" — не удалось" if status >= 400 else ""),
                actor="admin", target_id=_target(path, body), meta=meta)
    return response


# ---------- reading ----------

LIST_SQL = """
WITH stream AS (
    SELECT 'a' || a.id AS id, a.at, a.actor, a.telegram_id, a.target_id, a.kind, a.title, a.meta FROM activity_log a
    UNION ALL
    SELECT 'e' || e.id, e.created_at, 'user', e.telegram_id, NULL, e.kind, e.kind, e.meta FROM user_events e
    WHERE e.kind <> 'bot_buy'  -- the bot's «Оплатить» press is already a button row
)
SELECT s.*, u.username, u.first_name, t.username AS target_username, t.first_name AS target_first_name
FROM stream s
LEFT JOIN users u ON u.telegram_id = s.telegram_id
LEFT JOIN users t ON t.telegram_id = s.target_id
{where}
ORDER BY s.at {order}, s.id {order}
LIMIT {limit} OFFSET {offset}
"""
COUNT_SQL = """
WITH stream AS (
    SELECT a.at, a.actor, a.telegram_id, a.target_id, a.kind, a.title FROM activity_log a
    UNION ALL
    SELECT e.created_at, 'user', e.telegram_id, NULL, e.kind, e.kind FROM user_events e WHERE e.kind <> 'bot_buy'
)
SELECT COUNT(*)::int FROM stream s {where}
"""


def _where(user: str, group: str, kind: str, start: date | None, end: date | None) -> tuple[str, list]:
    clauses, args = [], []
    user = user.strip()
    if user:
        if user.lstrip("@").isdigit() and not user.startswith("@"):
            args.append(int(user))
            clauses.append(f"(s.telegram_id = ${len(args)} OR s.target_id = ${len(args)})")
        else:
            args.append(user.lstrip("@").lower())
            n = len(args)
            clauses.append(f"""(s.telegram_id IN (SELECT telegram_id FROM users WHERE LOWER(username) = ${n})
                OR s.target_id IN (SELECT telegram_id FROM users WHERE LOWER(username) = ${n}))""")
    if group:
        if group not in GROUPS:
            raise ValueError("Неизвестная группа событий")
        clauses.append({
            "bot": "(s.actor IN ('user', 'admin_bot') AND (s.kind LIKE 'command:%' OR s.kind LIKE 'callback:%' OR s.kind LIKE 'message%'))",
            "support": "s.kind LIKE 'support:%'",
            "cab": "s.kind IN (" + ", ".join(f"'{k}'" for k in CAB_KINDS) + ")",
            "pay": "s.kind IN (" + ", ".join(f"'{k}'" for k in PAY_KINDS) + ")",
            "admin": "s.actor IN ('admin', 'admin_bot') AND s.kind NOT LIKE 'command:%' AND s.kind NOT LIKE 'callback:%' AND s.kind NOT LIKE 'message%'",
        }[group])
    if kind:
        args.append(kind[:120])
        clauses.append(f"s.kind = ${len(args)}")
    if start:
        args.append(datetime(start.year, start.month, start.day))
        clauses.append(f"s.at >= (${len(args)}::timestamp AT TIME ZONE 'Europe/Moscow')")
    if end:
        e = end + timedelta(days=1)
        args.append(datetime(e.year, e.month, e.day))
        clauses.append(f"s.at < (${len(args)}::timestamp AT TIME ZONE 'Europe/Moscow')")
    return ("WHERE " + " AND ".join(clauses)) if clauses else "", args


def _title(row: dict, meta: dict) -> str:
    from app.timeline import USER_EVENTS
    if row["id"].startswith("e"):
        return USER_EVENTS.get(row["kind"], row["kind"])
    return row["title"]


def _detail(row: dict, meta: dict) -> str:
    from app.timeline import METHODS
    if row["id"].startswith("e"):
        parts = [f"{meta['rub']:g} ₽" if isinstance(meta.get("rub"), (int, float)) and meta["rub"] > 0 else "",
                 METHODS.get(meta.get("method") or "", meta.get("method") or ""), meta.get("reason") or ""]
        return " · ".join(p for p in parts if p)
    kind = row["kind"]
    if kind.startswith("callback:"):
        return kind.removeprefix("callback:")
    if kind.startswith("command:") and meta.get("arg"):
        return meta["arg"]
    if kind == "message" and meta.get("length"):
        return f"{meta['length']} симв."
    if row["actor"] == "admin" or kind.startswith("support:"):
        skip = {"path", "method"}
        parts = [f"{k}: {v}" for k, v in meta.items() if k not in skip]
        if meta.get("path") and kind != "admin:login":
            parts.insert(0, f"{meta.get('method', 'POST')} {meta['path']}")
        return " · ".join(parts)
    return ""


async def listing(user: str = "", group: str = "", kind: str = "", start: str = "", end: str = "",
                  page: int = 1, limit: int = 50, order: str = "desc") -> dict:
    try:
        s = date.fromisoformat(start) if start else None
        e = date.fromisoformat(end) if end else None
    except ValueError:
        raise ValueError("Дата в формате ГГГГ-ММ-ДД")
    if order not in ("asc", "desc"):
        raise ValueError("Неизвестная сортировка")
    page, limit = max(1, int(page)), max(1, min(200, int(limit)))
    where, args = _where(user, group, kind, s, e)
    pool = db._pool_req()
    total = await pool.fetchval(COUNT_SQL.format(where=where), *args)
    rows = await pool.fetch(LIST_SQL.format(where=where, order=order.upper(), limit=limit, offset=(page - 1) * limit), *args)
    items = []
    for r in rows:
        row = dict(r)
        meta = row.pop("meta")
        meta = meta if isinstance(meta, dict) else (json.loads(meta) if meta else {})
        row["title"] = _title(row, meta)
        row["detail"] = _detail(row, meta)
        row["group"] = ("cab" if row["kind"] in CAB_KINDS else "pay" if row["kind"] in PAY_KINDS
                        else "support" if row["kind"].startswith("support:")
                        else "admin" if row["actor"] == "admin" or row["kind"].startswith("admin:") else "bot")
        items.append(row)
    return {"items": items, "total": int(total or 0), "page": page, "limit": limit, "groups": GROUPS,
            "keep_days": get_settings().activity_log_keep_days}


async def purge(keep_days: int) -> int:
    if int(keep_days) <= 0:
        return 0
    result = await db._pool_req().execute(
        "DELETE FROM activity_log WHERE at < NOW() - $1::int * INTERVAL '1 day'", int(keep_days))
    return int(str(result).split()[-1] or 0)
