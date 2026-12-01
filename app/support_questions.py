"""Short questions before a support request: topic, device, app, what happens and since when.

The bot asks them with buttons, the cabinet shows the same ones as chips. Answers come back as option
numbers, so only these labels (never free text) are attached to the ticket."""
from __future__ import annotations

from typing import Any

TOPICS: list[tuple[str, str, str]] = [
    ("connect", "🔌", "Не подключается"),
    ("slow", "🐢", "Медленно работает"),
    ("pay", "💳", "Оплата и баланс"),
    ("device", "📱", "Новое устройство"),
    ("other", "❓", "Другое"),
]
TOPIC_LABEL = {key: label for key, _e, label in TOPICS}

PLATFORM_LABELS = {"ios": "iPhone / iPad", "android": "Android", "windows": "Windows", "macos": "Mac",
                   "appletv": "Apple TV", "androidtv": "Android TV", "linux": "Linux", "tv": "Телевизор"}
GENERIC_DEVICES = ["iPhone / iPad", "Android", "Windows", "Mac", "Телевизор", "Роутер"]
OTHER = "Другое"

# id, the question, who is asked (topics), fixed options; «device» and «app» are filled per person.
_QUESTIONS: list[tuple[str, str, tuple[str, ...], list[str]]] = [
    ("what_connect", "Что происходит?", ("connect",),
     ["VPN не включается", "Включается, но сайты не открываются", "Ошибка в приложении", "Не получается добавить подписку"]),
    ("what_slow", "Что именно медленно?", ("slow",),
     ["Всё подряд", "Отдельные сайты", "Видео", "Игры и звонки"]),
    ("pay_method", "Как оплачивали?", ("pay",),
     ["СБП", "Банковская карта", "Telegram Stars", "TON", OTHER]),
    ("pay_when", "Когда оплачивали?", ("pay",),
     ["Только что", "Сегодня", "Вчера или раньше"]),
    ("device", "На каком устройстве?", ("connect", "slow", "device", "other"), []),
    ("app", "Какое приложение?", ("connect", "slow"), []),
    ("since", "С какого времени?", ("connect", "slow"),
     ["Только что", "Сегодня", "Несколько дней", "Ни разу не работало"]),
]
LABELS = {"topic": "Тема", "what_connect": "Что происходит", "what_slow": "Что медленно", "pay_method": "Оплата",
          "pay_when": "Когда оплачивали", "device": "Устройство", "app": "Приложение", "since": "С какого времени"}


def _clip(text: str, limit: int = 40) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def device_options(devices: list[dict] | None) -> list[str]:
    """The person's own devices first («Мой телефон · iPhone / iPad»), then the usual kinds and «Другое»."""
    out: list[str] = []
    for d in (devices or [])[:4]:
        kind = PLATFORM_LABELS.get(str(d.get("platform") or ""), "")
        title = _clip(d.get("title") or "", 24)
        label = _clip(f"{title} · {kind}" if title and kind else title or kind or "Моё устройство")
        if label not in out:
            out.append(label)
    for kind in GENERIC_DEVICES:
        if kind not in out and len(out) < 8:
            out.append(kind)
    return out + [OTHER]


def app_options(apps: list[dict] | None) -> list[str]:
    names: list[str] = []
    for a in apps or []:
        name = _clip(a.get("name") or "", 24)
        if name and name not in names:
            names.append(name)
    return names[:6] + [OTHER, "Ещё не установил"]


def questions(devices: list[dict] | None = None, apps: list[dict] | None = None) -> list[dict[str, Any]]:
    out = []
    for qid, text, topics, options in _QUESTIONS:
        if qid == "device":
            options = device_options(devices)
        elif qid == "app":
            options = app_options(apps)
        out.append({"id": qid, "q": text, "topics": list(topics), "options": list(options)})
    return out


def plan(topic: str, qs: list[dict]) -> list[dict]:
    """The questions for this topic, in order."""
    return [q for q in qs if topic in q["topics"]]


def public(devices: list[dict] | None = None, apps: list[dict] | None = None) -> dict[str, Any]:
    """What the cabinet shows: topics and questions, the same as the bot asks."""
    return {"topics": [{"id": k, "e": e, "label": label} for k, e, label in TOPICS],
            "questions": questions(devices, apps)}


def summary(topic: Any, answers: Any, qs: list[dict]) -> str:
    """«Уточнения» for the ticket: only known topics and option numbers that exist; anything else is dropped."""
    topic = str(topic or "")
    if topic not in TOPIC_LABEL:
        return ""
    lines = [f"{LABELS['topic']}: {TOPIC_LABEL[topic]}"]
    picked = answers if isinstance(answers, dict) else {}
    for q in plan(topic, qs):
        raw = picked.get(q["id"])
        if isinstance(raw, bool) or raw is None:
            continue
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < len(q["options"]):
            lines.append(f"{LABELS.get(q['id'], q['q'])}: {q['options'][idx]}")
    return "\n\nУточнения:\n" + "\n".join(lines)


async def for_user(telegram_id: int) -> list[dict]:
    """Questions with this person's devices and the apps the cabinet offers."""
    from app import db
    from app.vpn_apps import public_vpn_apps
    try:
        devices = await db.list_devices(int(telegram_id))
    except Exception:
        devices = []
    try:
        apps = public_vpn_apps()
    except Exception:
        apps = []
    return questions(devices, apps)
