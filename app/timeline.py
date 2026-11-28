"""«История клиента»: everything the service knows about one person, as one list of events, newest first.

Built at request time from the tables that already keep it (no copy to drift): the user's own dates, bot blocks,
onboarding and cabinet steps, devices and the moment an app fetched the link, days online (joined into runs),
messages from the bot and taps on them, payment screens, invoices, payments, balance operations, loans, support,
complaints and answers. Some sources forget old rows (unpaid invoices after a week, balance operations after
billing_events_keep_days, closed tickets after a month): the durable dates on the user stay.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from app import db

GROUPS = {"start": "Регистрация и подключение", "act": "Действия", "pay": "Оплаты и баланс",
          "msg": "Сообщения бота", "support": "Поддержка"}

ONBOARDING = {"welcome_continue": "Нажал «Продолжить» в приветствии", "channel_passed": "Прошёл проверку подписки на канал",
              "cabinet": "Впервые открыл кабинет", "gift_view": "Посмотрел подарок", "wizard_1": "Мастер подключения: шаг 1",
              "wizard_2": "Мастер подключения: шаг 2", "wizard_3": "Мастер подключения: шаг 3",
              "wizard_4": "Мастер подключения: шаг 4", "connect_open": "Открыл страницу подключения",
              "connect_found": "Страница подключения нашла приложение", "connect_none": "Не нашлось подходящего приложения",
              "connect_store": "Ушёл в магазин приложений", "connect_copy": "Скопировал ключ вручную"}
USER_EVENTS = {"checkout": "Создал счёт", "pay_failed": "Оплата не прошла", "bot_buy": "Открыл оплату в боте",
               "cab_topup": "Открыл пополнение в кабинете", "cab_method": "Выбирал способ оплаты",
               "cab_paychoice": "Смотрел варианты оплаты", "cab_plus": "Смотрел подписку Плюс",
               "cab_autopay": "Открыл автопополнение", "cab_promise": "Смотрел «обещанный платёж»"}
BILLING = {"topup": "Пополнение", "trial": "Подарок", "promo": "Подарок по промокоду", "referral": "Бонус за приглашение",
           "gift_sent": "Подарок от администратора", "admin_balance": "Баланс изменён администратором",
           "admin_grant": "Начисление администратором", "first_bonus": "Бонус за первую оплату", "case_bonus": "Бонус из кейса",
           "trust": "Взял обещанный платёж", "trust_collect": "Списан обещанный платёж", "disable": "VPN отключён: кончился баланс",
           "device_delete": "Удалено устройство", "admin_cases": "Кейсы от администратора"}
METHODS = {"sbp": "СБП", "card": "карта", "crypto": "крипта", "stars": "Stars", "ton": "TON"}
PLATFORMS = {"ios": "iPhone / iPad", "android": "Android", "windows": "Windows", "macos": "macOS", "linux": "Linux", "tv": "ТВ"}


def _utc(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc) - timedelta(hours=3)  # Moscow midnight
    return value


def _rub(v) -> str:
    return f"{int(v or 0):,} ₽".replace(",", " ")


def _ev(out: list, at, group: str, title: str, detail: str = "", tone: str = "") -> None:
    at = _utc(at)
    if at is not None:
        out.append({"at": at, "group": group, "title": title, "detail": detail, "tone": tone})


def online_runs(days: list[date]) -> list[tuple[date, date]]:
    """Consecutive days online joined into (first, last) runs."""
    runs: list[list[date]] = []
    for d in sorted(set(days)):
        if runs and d - runs[-1][1] == timedelta(days=1):
            runs[-1][1] = d
        else:
            runs.append([d, d])
    return [(a, b) for a, b in runs]


async def events(telegram_id: int, limit: int = 400) -> dict:
    pool = db._pool_req()
    uid = int(telegram_id)
    u = await pool.fetchrow(
        """SELECT u.*, a.title AS ad_title, r.first_name AS ref_name, r.username AS ref_username
           FROM users u LEFT JOIN ad_links a ON a.id = u.ad_link_id LEFT JOIN users r ON r.telegram_id = u.referred_by
           WHERE u.telegram_id = $1""", uid)
    if not u:
        raise LookupError("Пользователь не найден")
    out: list[dict] = []

    # The person's own dates.
    source = (f"по рекламе «{u['ad_title']}»" if u["ad_title"] else
              f"по приглашению {u['ref_name'] or ('@' + u['ref_username'] if u['ref_username'] else u['referred_by'])}"
              if u["referred_by"] else "сам")
    _ev(out, u["created_at"], "start", "Пришёл в бота", source)
    if u["bot_started_at"] and abs((_utc(u["bot_started_at"]) - _utc(u["created_at"])).total_seconds()) > 60:
        _ev(out, u["bot_started_at"], "start", "Запустил бота")
    _ev(out, u["gift_claimed_at"], "start", "Взял подарок", tone="good")
    _ev(out, u["first_online_at"], "start", "Впервые подключился к VPN", tone="good")
    _ev(out, u["balance_exhausted_at"], "pay", "Баланс кончился", "подарок или оплаченные дни закончились", tone="bad")
    _ev(out, u["first_paid_at"], "pay", "Первая оплата", tone="good")
    _ev(out, u["blocked_at"], "support", "Заблокирован администратором", u["blocked_reason"] or "", tone="bad")

    for b in await pool.fetch("SELECT * FROM bot_blocks WHERE telegram_id = $1", uid):
        last = f"последнее сообщение: «{b['last_title']}»" if b["last_title"] else ""
        _ev(out, b["blocked_at"], "act", "Заблокировал бота", last, tone="bad")
        _ev(out, b["unblocked_at"], "act", "Разблокировал бота", tone="good")
    if u["bot_blocked_at"] and not await pool.fetchval("SELECT 1 FROM bot_blocks WHERE telegram_id = $1", uid):
        _ev(out, u["bot_blocked_at"], "act", "Заблокировал бота", tone="bad")

    for e in await pool.fetch("SELECT stage, created_at FROM onboarding_events WHERE telegram_id = $1", uid):
        _ev(out, e["created_at"], "start", ONBOARDING.get(e["stage"], e["stage"]),
            tone="bad" if e["stage"] == "connect_none" else "")

    for v in await pool.fetch("SELECT started_at, seen_at FROM cabinet_visits WHERE telegram_id = $1", uid):
        minutes = max(0, int(((_utc(v["seen_at"]) or _utc(v["started_at"])) - _utc(v["started_at"])).total_seconds() // 60))
        _ev(out, v["started_at"], "act", "Открыл кабинет", f"{minutes} мин" if minutes else "меньше минуты")

    for d in await pool.fetch(
            "SELECT title, platform, client, kind, created_at, sub_opened_at, sub_app, last_online_at, "
            "lifetime_traffic_bytes FROM devices WHERE telegram_id = $1", uid):
        what = " · ".join(x for x in (PLATFORMS.get(d["platform"] or "", d["platform"] or ""), d["client"] or "") if x)
        _ev(out, d["created_at"], "start", f"Добавил устройство «{d['title']}»" if d["kind"] != "router" else "Подключил роутер", what)
        _ev(out, d["sub_opened_at"], "start", "Приложение получило ссылку", d["sub_app"] or "")

    days = [r["day"] for r in await pool.fetch("SELECT day FROM online_days WHERE telegram_id = $1", uid)]
    for a, b in online_runs(days):
        n = (b - a).days + 1
        _ev(out, b, "act", "Был в сети" if n == 1 else f"Был в сети {n} дн. подряд",
            a.strftime("%d.%m") if n == 1 else f"{a:%d.%m} — {b:%d.%m}")

    for e in await pool.fetch("SELECT kind, created_at, meta FROM user_events WHERE telegram_id = $1", uid):
        meta = e["meta"] if isinstance(e["meta"], dict) else (json.loads(e["meta"]) if e["meta"] else {})
        detail = " · ".join(x for x in (_rub(meta.get("rub")) if meta.get("rub") else "",
                                        METHODS.get(meta.get("method") or "", meta.get("method") or "")) if x)
        _ev(out, e["created_at"], "pay" if e["kind"] in {"checkout", "pay_failed"} else "act",
            USER_EVENTS.get(e["kind"], e["kind"]), detail, tone="bad" if e["kind"] == "pay_failed" else "")

    for o in await pool.fetch("SELECT * FROM pay_orders WHERE telegram_id = $1 AND status = 'granted'", uid):
        _ev(out, o["paid_at"] or o["created_at"], "pay", "Оплатил",
            " · ".join(x for x in (_rub((o["amount_kop"] or 0) // 100) if o["amount_kop"] else o["plan_code"] or "",
                                   METHODS.get(o["method"] or "", o["method"] or "")) if x), tone="good")
    for o in await pool.fetch("SELECT * FROM ton_orders WHERE telegram_id = $1", uid):
        if o["status"] == "paid":
            _ev(out, o["paid_at"], "pay", "Оплатил", f"{_rub(o['credited_rub'] or o['rub'])} · TON", tone="good")
        else:
            _ev(out, o["created_at"], "pay", "Создал счёт", f"{_rub(o['rub'])} · TON")
    for p in await pool.fetch("SELECT * FROM payments WHERE telegram_id = $1", uid):
        _ev(out, p["created_at"], "pay", "Оплатил", f"{p['stars']} Stars · {p['plan_code']}", tone="good")

    charges: dict = {}
    for b in await pool.fetch("SELECT kind, source, amount, created_at, device_title, note FROM billing_events "
                              "WHERE telegram_id = $1", uid):
        if b["kind"] == "charge":
            day = (_utc(b["created_at"]) + timedelta(hours=3)).date()
            charges[day] = charges.get(day, 0) + abs(int(b["amount"] or 0))
        elif b["kind"] != "topup":  # a top-up is already «Оплатил»
            amount = int(b["amount"] or 0)
            _ev(out, b["created_at"], "pay", BILLING.get(b["kind"], b["kind"]),
                " · ".join(x for x in ((("+" if amount > 0 else "") + _rub(amount)) if amount else "",
                                       b["device_title"] or "") if x),
                tone="bad" if b["kind"] in {"disable", "device_delete"} else "")
    for day, rub in charges.items():
        _ev(out, _utc(day + timedelta(days=1)) - timedelta(minutes=1), "pay", "Списано за VPN", f"{_rub(rub)} за {day:%d.%m}")

    for t in await pool.fetch("SELECT * FROM trust_loans WHERE telegram_id = $1", uid):
        name = "Сутки в долг" if t["kind"] == "debt_day" else "Обещанный платёж"
        _ev(out, t["taken_at"], "pay", name, _rub(t["amount"]))
        _ev(out, t["collected_at"], "pay", f"{name}: долг списан", _rub(t["amount"]))

    for a in await pool.fetch("SELECT * FROM autopay WHERE telegram_id = $1", uid):
        _ev(out, a["created_at"], "pay", "Подключил автопополнение" if a["last_charge_at"] else "Начал подключать автопополнение", f"{_rub(a['amount_rub'])} раз в {a['interval_days']} дн.")
        _ev(out, a["ended_at"], "pay", "Автопополнение отключено", a["ended_reason"] or "", tone="bad")

    for m in await pool.fetch("SELECT kind, title, status, created_at FROM message_log WHERE telegram_id = $1 "
                              "ORDER BY created_at DESC LIMIT 300", uid):
        failed = m["status"] != "sent"
        _ev(out, m["created_at"], "msg", ("Не доставлено: " if failed else "Бот написал: ") + (m["title"] or m["kind"]),
            tone="bad" if failed else "")
    for r in await pool.fetch("SELECT title, kind, clicked_at FROM reminder_deliveries WHERE telegram_id = $1 "
                              "AND clicked_at IS NOT NULL", uid):
        _ev(out, r["clicked_at"], "act", "Нажал кнопку в сообщении", r["title"] or r["kind"], tone="good")

    for t in await pool.fetch("SELECT id, created_at, closed_at, support_rating FROM tickets WHERE telegram_id = $1", uid):
        _ev(out, t["created_at"], "support", "Написал в поддержку", f"обращение №{t['id']}")
        _ev(out, t["closed_at"], "support", "Обращение закрыто",
            f"оценка {t['support_rating']}" if t["support_rating"] else "")
    for r in await pool.fetch("SELECT created_at FROM vpn_reports WHERE telegram_id = $1", uid):
        _ev(out, r["created_at"], "support", "Пожаловался, что VPN не работает", tone="bad")
    for f in await pool.fetch("SELECT created_at, reason FROM device_exit_feedback WHERE telegram_id = $1", uid):
        _ev(out, f["created_at"], "support", "Объяснил удаление устройства", f["reason"] or "", tone="bad")
    for w in await pool.fetch("SELECT created_at, answer FROM why_answers WHERE telegram_id = $1", uid):
        _ev(out, w["created_at"], "support", "Ответил, почему не пользуется", w["answer"] or "")
    for c in await pool.fetch("SELECT created_at, reason FROM checkout_feedback WHERE telegram_id = $1", uid):
        _ev(out, c["created_at"], "support", "Ответил, почему не оплатил", c["reason"] or "")

    for w in await pool.fetch("SELECT sent_at, activated_at, gift_rub FROM winback_offers WHERE telegram_id = $1", uid):
        _ev(out, w["sent_at"], "msg", "Отправлено предложение вернуться", _rub(w["gift_rub"]) if w["gift_rub"] else "")
        _ev(out, w["activated_at"], "act", "Принял предложение вернуться", tone="good")
    for p in await pool.fetch("SELECT code, created_at FROM promo_uses WHERE telegram_id = $1", uid):
        _ev(out, p["created_at"], "act", "Ввёл промокод", p["code"])
    for f in await pool.fetch("SELECT telegram_id, first_name, username, created_at FROM users WHERE referred_by = $1", uid):
        _ev(out, f["created_at"], "act", "По его приглашению пришёл друг",
            f["first_name"] or ("@" + f["username"] if f["username"] else str(f["telegram_id"])), tone="good")

    out.sort(key=lambda e: e["at"], reverse=True)
    counts = {g: sum(1 for e in out if e["group"] == g) for g in GROUPS}
    return {"items": out[:limit], "total": len(out), "groups": [{"key": k, "label": v, "count": counts[k]}
                                                                  for k, v in GROUPS.items()]}
