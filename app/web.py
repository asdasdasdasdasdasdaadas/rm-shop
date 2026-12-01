from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

from aiohttp import web
from aiogram import Bot
from aiogram.types import LabeledPrice
from aiogram.utils.web_app import safe_parse_webapp_init_data

from app import db, runtime
from app.admin import mount_admin
from app.partners import mount_partners
from app.billing import fulfill_pay_order
from app.config import ROOT, get_settings
from app.faq import faq_items
from app.cabinet_login import START_PREFIX, device_label, request_text as login_request_text, send_site_link, site_url
from app.keyboards import (
    cabinet_login_keyboard,
    invite_copy_text,
    invite_share_text,
    invite_url,
    support_url,
)
from app.referral_terms import referral_terms
from app.referrals import (
    referral_payout_public,
    trial_grant_rub,
    trial_is_available,
)
from app.remnawave import (
    PANEL_LEASE_DAYS,
    RemnawaveClient,
    RemnawaveError,
    days_remaining,
    is_subscription_active,
    parse_dt,
    parse_expire,
    panel_lease_until,
    username_taken,
)
from app.cispay import CISPayClient, CISPayError, resolve_payment_method
from app.sync import fetch_panel
from app import webassets
from app.texts import days_text, minutes_text, rub_text
from app.trial_week import view as trial_week_view
from app.balance import sync_user_billing
from app import first_bonus, friend_gifts, friend_nft
from app.block import blocked_notice
from app.maintenance import current_text
from app.pay_methods import public_pay_methods, stars_price
from app.vpn_apps import public_vpn_apps
from app.android_dl import mount_android
from app.trust import take_trust, trust_info

logger = logging.getLogger("rm-shop.web")
WEBAPP_DIR = ROOT / "webapp"
_PHOTO_TTL = 600.0
_photo_cache: dict[int, tuple[float, str]] = {}
_CABINET_LOGIN_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")
_cabinet_login_hits: dict[str, list[float]] = {}


def _is_router_device(item: dict | None) -> bool:
    if not item:
        return False
    return str(item.get("kind") or "").strip().lower() == "router" or str(
        item.get("platform") or ""
    ).strip().lower() == "router"


_TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
     "kh", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya"],
))


def device_panel_username(telegram_id: int, nick: str | None, first_name: str | None, n: int = 1) -> str:
    """Panel name of a device: Telegram nick (or the first name in Latin), Telegram ID and the device number.

    ivan_petrov_123456789, then ivan_petrov_123456789_2 for the second device; tg_123456789 without a name.
    Remnawave takes 3–36 characters of [A-Za-z0-9_-], so a long name is cut, never the ID."""
    raw = str(nick or "").strip().lstrip("@")
    if not raw:
        raw = "".join(_TRANSLIT.get(ch, ch) for ch in str(first_name or "").strip().lower())
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_-") or "tg"
    tail = f"_{int(telegram_id)}" + (f"_{int(n)}" if int(n) > 1 else "")
    return name[: max(1, 36 - len(tail))].rstrip("_-") + tail


def device_connected(item: dict) -> bool:
    """Whether VPN ever went through this device's key: the panel saw it online or counted traffic."""
    if item.get("last_online_at") or item.get("legacy_last_online_at"):
        return True
    return any(int(item.get(key) or 0) > 0 for key in ("lifetime_traffic_bytes", "used_traffic_bytes"))


def _device_as_panel(item: dict) -> dict:
    expire = parse_dt(item.get("expire_at"))
    if expire is None:
        billed = parse_dt(item.get("last_billed_at"))
        if billed:
            expire = billed + timedelta(days=PANEL_LEASE_DAYS)
    return {
        "username": "",
        "subscriptionUrl": item.get("subscription_url") or "",
        "status": str(item.get("panel_status") or "") or "ACTIVE",
        "expireAt": expire.isoformat() if expire else None,
    }


# The cabinet does not wait on Telegram or the panel longer than this: what is not back by then finishes in the
# background and shows on the next /api/me (the cabinet asks again every 15 s while it is open).
_OUTSIDE_BUDGET = 0.8
_background_tasks: set[asyncio.Task] = set()


def _background(coro, name: str = "") -> asyncio.Task:
    """A task that outlives the request (kept referenced until it ends; its error only goes to the debug log)."""
    task = asyncio.ensure_future(coro)
    if name:
        task.set_name(name)
    _background_tasks.add(task)

    def done(t: asyncio.Task) -> None:
        _background_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            logger.debug("Фоновая задача %s", name or t.get_name(), exc_info=t.exception())

    task.add_done_callback(done)
    return task


async def _within(task: asyncio.Task, default, budget: float | None = None):
    """The task's result if it is ready within the budget, else the default (the task goes on)."""
    done, _pending = await asyncio.wait({task}, timeout=_OUTSIDE_BUDGET if budget is None else budget)
    if task in done and not task.cancelled() and task.exception() is None:
        return task.result()
    return default


async def _fetch_avatar(bot: Bot, telegram_id: int) -> str:
    photo = ""
    try:
        photos = await bot.get_user_profile_photos(telegram_id, limit=1)
        if photos.total_count and photos.photos:
            file_id = photos.photos[0][-1].file_id
            photo = f"/api/avatar?uid={telegram_id}&f={file_id}"
    except Exception:
        photo = ""
    _photo_cache[telegram_id] = (time.monotonic(), photo)
    return photo


_avatar_inflight: dict[int, asyncio.Task] = {}


async def _avatar_url(bot: Bot, telegram_id: int) -> str:
    """The profile photo. An old one is shown while the new one is asked; a first one is waited for a moment only."""
    hit = _photo_cache.get(telegram_id)
    if hit and time.monotonic() - hit[0] < _PHOTO_TTL:
        return hit[1]
    task = _avatar_inflight.get(telegram_id)
    if task is None or task.done():
        task = _background(_fetch_avatar(bot, telegram_id), f"avatar-{telegram_id}")
        _avatar_inflight[telegram_id] = task
        task.add_done_callback(lambda _t: _avatar_inflight.pop(telegram_id, None))
    if hit:
        return hit[1]
    return await _within(task, "")


def _init_data(request: web.Request) -> str:
    return request.headers.get("X-Init-Data") or request.query.get("initData") or ""


def _lk_token(request: web.Request) -> str:
    header = (request.headers.get("X-Lk-Token") or "").strip()
    if header:
        return header
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.query.get("t") or "").strip()


async def _resolve_telegram_id(request: web.Request):
    settings = get_settings()
    raw = _init_data(request)
    if raw:
        try:
            parsed = safe_parse_webapp_init_data(settings.bot_token, raw)
            if parsed.user:
                return int(parsed.user.id), parsed
        except ValueError:
            pass
    token = _lk_token(request)
    if token:
        uid = await db.get_cabinet_token_user(token)
        if uid:
            return uid, None
    return None, None


def json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


async def _if_down() -> web.Response | None:
    if await db.flag_on("maintenance"):
        return json_error(await current_text(), 503)
    return None


async def _if_blocked(telegram_id: int) -> web.Response | None:
    if await db.user_is_blocked(telegram_id):
        return json_error(blocked_notice(), 403)
    return None


async def _require_tg(request: web.Request) -> tuple[int | None, web.Response | None]:
    denied = await _if_down()
    if denied is not None:
        return None, denied
    telegram_id, _parsed = await _resolve_telegram_id(request)
    if not telegram_id:
        return None, json_error("Ссылка недействительна или истекла", 401)
    denied = await _if_blocked(telegram_id)
    if denied is not None:
        return None, denied
    return telegram_id, None


def _public_origin(request: web.Request) -> str:
    settings = get_settings()
    base = (settings.webapp_public_url or "").rstrip("/")
    if base:
        return base
    return str(request.url.origin).rstrip("/")


_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}


async def index(request: web.Request) -> web.Response:
    # Never cached itself; it links cab.js/cab.css by the hash of their content (app/webassets.py).
    return webassets.page(request, "index.html")


async def webapp_qrcode(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEBAPP_DIR / "qrcode.min.js", headers=_NO_STORE)


async def webapp_open(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEBAPP_DIR / "open.html", headers=_NO_STORE)


_CONNECT_HEADERS = {**_NO_STORE, "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex, nofollow"}
_CONNECT_STAGES = {"open": "connect_open", "found": "connect_found", "none": "connect_none",
                   "store": "connect_store", "copy": "connect_copy"}


_CONNECT_OS = {"ios", "android", "macos", "windows", "linux"}


def _found_kv(telegram_id: int) -> str:
    return f"connect_found:{int(telegram_id)}"


async def _found_apps(telegram_id: int) -> dict[str, str]:
    """{system: app} the connect page found at this person's before — tried first next time."""
    try:
        got = json.loads(await db.get_kv(_found_kv(telegram_id)) or "{}")
    except (ValueError, TypeError):
        return {}
    return {k: v for k, v in got.items() if k in _CONNECT_OS and isinstance(v, str)} if isinstance(got, dict) else {}


async def _remember_found(telegram_id: int, device: dict, app_id: object, os_id: object) -> None:
    known = {a.get("id") for a in public_vpn_apps()}
    if not isinstance(app_id, str) or app_id not in known:
        return
    # The cabinet hides «Завершим подключение?» from this moment: the key is in the app.
    await db.set_kv(f"connect_found_at:{int(telegram_id)}", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    if isinstance(os_id, str) and os_id in _CONNECT_OS:
        found = await _found_apps(telegram_id)
        if found.get(os_id) != app_id:
            found[os_id] = app_id
            await db.set_kv(_found_kv(telegram_id), json.dumps(found))
    if device.get("client") != app_id:
        await db.rename_device(telegram_id, int(device["id"]), None, None, app_id)


CONNECT_FOUND_TRUST = timedelta(minutes=30)


async def _connect_found_at(telegram_id: int, now: datetime | None = None) -> str | None:
    """When the connect page put the key into an app — for half an hour. The cabinet hides «Завершим подключение?»
    meanwhile; no traffic after that means the key did not take (or VPN was never switched on): the card is back."""
    try:
        raw = await db.get_kv(f"connect_found_at:{int(telegram_id)}") or None
    except Exception:
        logger.debug("connect_found_at не прочитали", exc_info=True)
        return None
    try:
        at = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None
    if at is None or (now or datetime.now(timezone.utc)) - at > CONNECT_FOUND_TRUST:
        return None
    return raw


async def webapp_connect(request: web.Request) -> web.Response:
    # The page holds no key (it comes in the fragment and goes in a header); its cab.css is the cabinet's cached one.
    return webassets.page(request, "connect.html", _CONNECT_HEADERS)


def _connect_url(request: web.Request, telegram_id: int, device_id: int, app: str = "") -> str:
    from app.connect_link import connect_url
    try:
        return connect_url(_public_origin(request), telegram_id, device_id, app)
    except Exception:
        # The link is a convenience: without it the cabinet falls back to copying the key.
        logging.getLogger(__name__).debug("Ссылка /connect не собралась", exc_info=True)
        return ""


async def _connect_device(request: web.Request) -> tuple[int | None, dict | None, web.Response | None]:
    from app.connect_link import read_token
    denied = await _if_down()
    if denied:
        return None, None, denied
    claim = read_token(request.headers.get("X-Connect-Token") or "")
    if not claim:
        return None, None, json_error("Ссылка недействительна или истекла. Откройте её заново из бота или кабинета.", 401)
    telegram_id, device_id = claim
    denied = await _if_blocked(telegram_id)
    if denied:
        return None, None, denied
    device = await db.get_device(telegram_id, device_id)
    if not device:
        return None, None, json_error("Это устройство уже удалено. Откройте ссылку заново из бота или кабинета.", 404)
    return telegram_id, device, None


async def api_connect(request: web.Request) -> web.Response:
    telegram_id, device, denied = await _connect_device(request)
    if denied:
        return denied
    key = str(device.get("subscription_url") or "")
    if not key:
        return json_error("Ключ ещё готовится. Обновите страницу через минуту.", 409)
    from app import store_check
    await db.record_onboarding_event(telegram_id, "connect_open")
    settings = get_settings()
    return web.json_response(
        {
            "ok": True,
            "key": key,
            "apps": store_check.mark(public_vpn_apps(), await store_check.status()),
            "device_title": str(device.get("title") or ""),
            "platform": str(device.get("platform") or ""),
            "client": str(device.get("client") or ""),
            "found": await _found_apps(telegram_id),
            "bot_url": f"https://t.me/{settings.bot_username}",
        },
        headers=_CONNECT_HEADERS,
    )


async def api_connect_event(request: web.Request) -> web.Response:
    telegram_id, device, denied = await _connect_device(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректное событие", 400)
    kind = body.get("kind") if isinstance(body, dict) else None
    stage = _CONNECT_STAGES.get(kind) if isinstance(kind, str) else None
    if not stage:
        return json_error("Некорректное событие", 400)
    await db.record_onboarding_event(telegram_id, stage)
    if kind == "found":
        try:
            await _remember_found(telegram_id, device, body.get("app"), body.get("os"))
        except Exception:
            logger.warning("Не запомнили найденное приложение", exc_info=True)
    return web.json_response({"ok": True})


async def webapp_story(_request: web.Request) -> web.FileResponse:
    raise web.HTTPGone()


def _hours_until(when) -> int:
    dt = when if isinstance(when, datetime) else parse_dt(when)
    if dt is None:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    sec = (dt - datetime.now(timezone.utc)).total_seconds()
    return max(0, int(sec // 3600))


def _trial_notice(
    local: dict | None,
    *,
    devices: list,
    balance_rub: int,
    days_left: int,
    gift: tuple[int, int] | None = None,
) -> dict | None:
    """gift: (days, rub) of this person's start gift (app/gift_test.py may give a longer one)."""
    settings = get_settings()
    if trial_is_available(local, require_bot_start=False):
        days, rub = gift or (settings.trial_days, trial_grant_rub())
        return {
            "kind": "claim" if local.get("bot_started_at") else "start_bot",
            "rub": rub,
            "days": days,
        }
    if (
        local
        and local.get("trial_used")
        and not local.get("has_paid_topup")
        and not devices
        and int(balance_rub or 0) > 0
    ):
        return {
            "kind": "granted",
            "rub": int(balance_rub),
            "days": max(0, int(days_left or 0)),
        }
    return None


def _client_ip(request: web.Request) -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or request.remote or "0.0.0.0"


def _cabinet_login_limited(ip: str, limit: int = 12) -> bool:
    now = time.time()
    window = 600.0
    hits = [t for t in _cabinet_login_hits.get(ip, []) if now - t < window]
    if len(hits) >= limit:
        _cabinet_login_hits[ip] = hits
        return True
    hits.append(now)
    _cabinet_login_hits[ip] = hits
    return False


async def api_cabinet_login(request: web.Request) -> web.Response:
    empty = web.json_response({"ok": True})
    if await db.flag_on("maintenance"):
        return empty
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    via_tg = payload.get("via") == "tg"
    # The login page asks for a Telegram link on every open and it messages no one, so many people
    # behind one mobile-carrier IP get a looser limit than nickname logins.
    if _cabinet_login_limited(("tg:" if via_tg else "") + _client_ip(request), 60 if via_tg else 12):
        return empty
    device = device_label(request.headers.get("User-Agent"))
    if via_tg:
        # «Войти через Telegram» / QR: no nickname, the bot learns who it is from /start lk_<id>.
        wait_id = await db.create_cabinet_login_challenge(None, _client_ip(request), device)
        link = f"https://t.me/{get_settings().bot_username.lstrip('@')}?start={START_PREFIX}{wait_id}"
        return web.json_response({"ok": True, "wait": wait_id, "link": link})
    nick = str(payload.get("username") or payload.get("q") or "").strip().lstrip("@").strip()
    if not _CABINET_LOGIN_RE.match(nick):
        return empty
    user = await db.get_user_by_username(nick)
    if not user or user.get("blocked_at"):
        return empty
    bot: Bot | None = request.app.get("bot")
    if not bot:
        return empty
    wait_id = await db.create_cabinet_login_challenge(int(user["telegram_id"]), _client_ip(request), device)
    try:
        await bot.send_message(
            int(user["telegram_id"]),
            login_request_text(device),
            reply_markup=cabinet_login_keyboard(wait_id),
        )
    except Exception:
        logger.debug("Не удалось отправить подтверждение входа %s", user["telegram_id"], exc_info=True)
        await db.decline_cabinet_login_challenge(wait_id, int(user["telegram_id"]))
        return empty
    return web.json_response({"ok": True, "wait": wait_id})


async def api_cabinet_login_status(request: web.Request) -> web.Response:
    empty = web.json_response({"ok": True, "status": "pending"})
    wait_id = str(request.query.get("id") or "").strip()
    if not wait_id:
        return empty
    row = await db.get_cabinet_login_challenge(wait_id, _client_ip(request))
    if not row:
        return empty
    status = str(row.get("status") or "pending")
    if status == "approved":
        token = str(row.get("session_token") or "")
        if token:
            return web.json_response({"ok": True, "status": "approved", "token": token})
        return empty
    if status in {"declined", "expired"}:
        return web.json_response({"ok": True, "status": status})
    return empty


async def _return_offer(telegram_id: int, local: dict | None) -> dict | None:
    """«Возвращайтесь с бонусом» in the cabinet: the same banner and top-up badge as the first-payment bonus."""
    from app import return_bonus
    try:
        return await return_bonus.offer(telegram_id, local)
    except Exception:
        logger.exception("Бонус за возвращение не прочитался %s", telegram_id)
        return None


def balance_runway(local: dict | None, raw_devices: list[dict], balance_rub: int) -> tuple[int, int]:
    """How long the balance lasts: (days, hours). Routers are paid separately and don't count."""
    price = max(1, get_settings().vpn_day_price_rub)
    billable = [item for item in raw_devices if not _is_router_device(item)]
    if billable:
        hours_money = int(balance_rub) * 24 // (price * len(billable))
        paid = []
        for item in billable:
            billed = parse_dt(item.get("last_billed_at"))
            if billed and not (local or {}).get("trial_waiting_connection"):
                paid.append(_hours_until(billed + timedelta(hours=24)))
        hours_left = hours_money + (min(paid) if paid else 0)
        week_end = parse_dt((local or {}).get("trial_until"))
        if week_end and week_end > datetime.now(timezone.utc):
            # The free week: its hours first, then the money (the billing marks no day past the week's end).
            hours_left = max(hours_left, _hours_until(week_end) + hours_money)
    else:
        hours_left = int(balance_rub) * 24 // price
    hours_left = max(0, int(hours_left))
    return hours_left // 24, hours_left


async def _frog_view(telegram_id: int) -> dict:
    """Whether the home card shows the living frog, and the A/B group while its test runs (app/frog_test.py)."""
    try:
        from app import frog_cases, frog_test
        view = await frog_test.view(telegram_id)
        if not view.get("on") and await frog_cases.skin(telegram_id) is not None:
            view = {**view, "on": True}   # a frog picked from a case stays on the home card
        return view
    except Exception:
        logging.getLogger(__name__).exception("Лягушка: не определили, показывать ли")
        return {"on": False, "ab": None}


def _plus_view(ap: dict | None) -> dict | None:
    """«Подписка» is автопополнение on the monthly amount: what the cabinet's subscription screen shows."""
    if not ap:
        return None
    status = ap.get("status") or "off"
    return {"status": status, "price": int(ap.get("amount") or 0) if status != "off" and ap.get("amount") else int(ap.get("monthly") or 0),
            "next_at": ap.get("next_charge_at"), "pay_url": ap.get("pay_url")}


async def _cases_view(telegram_id: int) -> dict | None:
    try:
        from app import frog_cases
        return await frog_cases.view(telegram_id)
    except Exception:
        logging.getLogger(__name__).exception("Кейсы: не загрузились")
        return None


async def _install_arm(telegram_id: int, has_devices: bool) -> str | None:
    """Which install step the cabinet shows while its A/B test runs (app/install_test.py)."""
    try:
        from app import install_test
        return await install_test.arm_for(telegram_id, has_devices)
    except Exception:
        logging.getLogger(__name__).exception("Тест шага установки: группа не определилась")
        return None


_FIRST_CHECK_SECONDS = 10.0
_first_checked: dict[int, float] = {}


async def _check_first_connection(rw: RemnawaveClient, telegram_id: int, devices: list[dict]) -> bool:
    """Not connected yet: ask the panel about this person's device keys right away. The panel-wide sync runs every
    10 minutes, so without this the home card keeps saying «Завершим подключение?» long after VPN went on.
    At most once per 10 s per person; True when something was read from the panel."""
    from app.live import note_first_online_from_panels
    ids = [int(d["remnawave_id"]) for d in devices if d.get("remnawave_id")][:5]
    now = time.monotonic()
    if not ids or now - _first_checked.get(telegram_id, 0.0) < _FIRST_CHECK_SECONDS:
        return False
    _first_checked[telegram_id] = now
    if len(_first_checked) > 5000:
        for key in [k for k, t in _first_checked.items() if now - t > _FIRST_CHECK_SECONDS]:
            _first_checked.pop(key, None)

    async def one(panel_id: int) -> dict | None:
        try:
            return await asyncio.wait_for(rw.get_user_by_id(panel_id), timeout=5)
        except Exception:
            return None

    panels = [p for p in await asyncio.gather(*(one(i) for i in ids)) if isinstance(p, dict)]
    if not panels:
        return False
    try:
        await db.apply_panel_snapshots(panels)
        await note_first_online_from_panels(panels)
    except Exception:
        logger.debug("Проверка первого подключения %s", telegram_id, exc_info=True)
    return True


async def api_me(request: web.Request) -> web.Response:
    settings = get_settings()
    telegram_id, parsed = await _resolve_telegram_id(request)
    if not telegram_id:
        return json_error("Ссылка недействительна или истекла", 401)
    if await db.flag_on("maintenance"):
        return web.json_response(
            {
                "ok": True,
                "maintenance": True,
                "notice": await current_text(),
                "brand_name": settings.brand_name,
            }
        )
    if await db.user_is_blocked(telegram_id):
        return web.json_response(
            {
                "ok": True,
                "blocked": True,
                "notice": blocked_notice(),
                "brand_name": settings.brand_name,
            }
        )
    reminder_token = str(request.headers.get("X-Reminder-Token") or "")
    if reminder_token and len(reminder_token) <= 100:
        try:
            await db.record_reminder_click(telegram_id, token=reminder_token)
        except Exception:
            logging.getLogger(__name__).debug("Reminder open tracking failed", exc_info=True)
    bot: Bot = request.app["bot"]
    rw: RemnawaveClient = request.app["rw"]
    tg_user = parsed.user if parsed else None
    from app.region_filter import REPLY, allow_web_user
    if tg_user and not await allow_web_user(tg_user):
        return web.json_response({"ok": True, "blocked": True, "notice": REPLY, "brand_name": settings.brand_name})
    if tg_user:
        await db.upsert_user(telegram_id, tg_user.username, tg_user.first_name,
                             entry="app", payload=getattr(parsed, "start_param", None) or "")
    await db.accept_legal_after_notice(telegram_id)
    _hide_legal_later(bot, telegram_id)
    _note_web_ip(request, telegram_id)
    # Telegram and CISPay calls that do not depend on each other run alongside the panel and database work.
    side = asyncio.gather(_avatar_url(bot, telegram_id), _autopay_view(telegram_id, request.app.get("rp")))
    try:
        return await _api_me_body(request, settings, telegram_id, tg_user, bot, rw, side)
    finally:
        if not side.done():
            side.cancel()


_legal_inflight: set[int] = set()


def _proxied_ip(request: web.Request) -> str:
    """The caller's address: behind our own proxy, the X-Forwarded-For hop that proxy added (the last one)."""
    import ipaddress
    remote = request.remote or ""
    try:
        addr = ipaddress.ip_address(remote)
        local = addr.is_private or addr.is_loopback
    except ValueError:
        local = False
    hops = [h.strip() for h in (request.headers.get("X-Forwarded-For") or "").split(",") if h.strip()]
    return hops[-1] if local and hops else remote


def _note_web_ip(request: web.Request, telegram_id: int) -> None:
    """Where the person opens the cabinet from: the node agents watch that address for failed handshakes."""
    from app import node_logs
    ip = _proxied_ip(request)
    if node_logs.usable_ip(ip):
        asyncio.get_running_loop().create_task(node_logs.note_web_ip(telegram_id, ip))


def _hide_legal_later(bot: Bot, telegram_id: int) -> None:
    """The legal footers under old bot messages are edited away in the background: the cabinet does not wait on it."""
    if telegram_id in _legal_inflight:
        return
    from app.legal_notice import hide_legal_messages
    _legal_inflight.add(telegram_id)

    async def run() -> None:
        try:
            await _quietly(hide_legal_messages(bot, telegram_id), "legal")
        finally:
            _legal_inflight.discard(telegram_id)

    _background(run(), f"legal-{telegram_id}")


async def _quietly(coro, what: str):
    try:
        return await coro
    except Exception:
        logger.debug("Кабинет: %s не выполнилось", what, exc_info=True)
        return None


async def _api_me_body(request, settings, telegram_id, tg_user, bot, rw, side) -> web.Response:
    local = await db.get_user(telegram_id)
    await _note_cabinet(telegram_id)
    await fetch_panel(rw, telegram_id, local=local, allow_stale=True)
    raw_devices = await db.list_devices(telegram_id)
    if local and not local.get("first_online_at"):
        # Not connected yet: the panel is asked right away, but waited for only briefly (it finishes in the background).
        check = _background(_check_first_connection(rw, telegram_id, raw_devices), f"first-online-{telegram_id}")
        if await _within(check, False):
            local = await db.get_user(telegram_id)
            raw_devices = await db.list_devices(telegram_id)

    balance_rub = int((local or {}).get("balance_rub") or 0) if local else 0
    devices = []
    for item in raw_devices:
        panel_dev = _device_as_panel(item)
        expire = parse_expire(panel_dev.get("expireAt"))
        devices.append(
            {
                "id": item["id"],
                "title": item["title"],
                "username": panel_dev.get("username") or "",
                "subscription_url": panel_dev.get("subscriptionUrl") or "",
                "days": days_remaining(panel_dev),
                "active": is_subscription_active(panel_dev),
                # «Подключено» only once traffic went through this key; a fresh key is «ещё не подключали».
                "connected": device_connected(item),
                "icon": item.get("icon") or "",
                "created_at": item["created_at"].isoformat() if item.get("created_at") else None,
                "online_at": item["last_online_at"].isoformat() if item.get("last_online_at") else None,
                "expire_at": expire.isoformat() if expire else None,
                "platform": item.get("platform") or "",
                "client": item.get("client") or "",
                "kind": "router" if _is_router_device(item) else "",
                "connect_url": _connect_url(request, telegram_id, item["id"]),
            }
        )

    photo, ap_view = await side

    name = " ".join(x for x in [tg_user.first_name, tg_user.last_name] if x) if tg_user else ""
    username = f"@{tg_user.username}" if tg_user and tg_user.username else ""
    if not username and local and local.get("username"):
        nick = str(local["username"])
        username = nick if nick.startswith("@") else f"@{nick}"
    # Reads that do not depend on each other go to the base together.
    (trust, wallet, refs, friends, from_events, nft_view, found_at, return_offer, browser_login, cases, install_ab,
     frog) = await asyncio.gather(
        trust_info(telegram_id, local, sum(1 for d in devices if d.get("kind") != "router")),
        db.referral_wallet(telegram_id),
        db.referral_stats(telegram_id),
        db.list_referred_friends(telegram_id),
        db.referral_credit_sum(telegram_id),
        friend_nft.user_view(telegram_id),
        _connect_found_at(telegram_id),
        _return_offer(telegram_id, local),
        db.has_cabinet_session(telegram_id),
        _cases_view(telegram_id),
        _install_arm(telegram_id, bool(devices)),
        _frog_view(telegram_id),
    )
    billable_raw = [item for item in raw_devices if not _is_router_device(item)]
    days_left, hours_left = balance_runway(local, raw_devices, balance_rub)
    if trial_is_available(local, require_bot_start=False):
        from app import gift_test
        gift_days = await gift_test.gift_days(telegram_id, local)
        gift = (gift_days, gift_days * max(1, int(settings.vpn_day_price_rub or 1)))
    else:
        gift = (settings.trial_days, trial_grant_rub())
    router_expire = (local or {}).get("router_expire_at") if local else None
    if router_expire is not None and getattr(router_expire, "tzinfo", None) is None:
        router_expire = router_expire.replace(tzinfo=timezone.utc)
    router_active = bool(router_expire and router_expire > datetime.now(timezone.utc))
    ref_view = referral_payout_public(wallet)
    earned = max(int(ref_view.get("referral_earned") or 0), from_events)
    if earned > int(ref_view.get("referral_earned") or 0):
        await db.ensure_referral_earned(telegram_id, earned)
    ref_view["referral_earned"] = earned

    return web.json_response(
        {
            "ok": True,
            "maintenance": False,
            "user": {
                "id": telegram_id,
                "name": name or (local or {}).get("first_name") or "Пользователь",
                "username": username,
                "photo": photo,
            },
            "brand_name": settings.brand_name,
            "balance_enabled": True,
            "notification_settings_available": bool((local or {}).get("has_paid_topup")),
            "quiet_notifications": bool((local or {}).get("quiet_notifications")),
            "trial_available": trial_is_available(local),
            "bot_start_url": f"https://t.me/{settings.bot_username}?start=gift",
            "trial_days": gift[0],
            "trial_rub": gift[1],
            "trial_waiting_connection": bool((local or {}).get("trial_waiting_connection")),
            "trial_week": trial_week_view(local),
            "trial_notice": _trial_notice(
                local,
                gift=gift,
                devices=devices,
                balance_rub=balance_rub,
                days_left=days_left,
            ),
            "days": days_left,
            "days_left": days_left,
            "hours_left": hours_left,
            "billing_active": bool(billable_raw),
            "billing_paused": bool((local or {}).get("billing_paused_at")),
            "balance_rub": balance_rub,
            "vpn_day_price_rub": settings.vpn_day_price_rub,
            "cabinet_price_enabled": bool(settings.cabinet_price_enabled),
            "pay_crypto": False,
            "pay_methods": public_pay_methods(telegram_id),
            "traffic_limit_gb": int(settings.remnawave_traffic_limit_gb or 0),
            "max_devices": settings.max_devices,
            "has_access": bool(balance_rub > 0 or devices or router_active),
            "subscription_url": "",
            "invite_url": invite_url(telegram_id),
            "invite_share_text": invite_share_text(),
            "invite_copy_text": invite_copy_text(telegram_id),
            "invited_count": int(refs.get("invited") or 0),
            "referrals": friends,
            "referral_rewarded_count": int(refs.get("rewarded") or 0),
            "referral_reward_days": settings.referral_reward_days,
            "referral_invitee_days": settings.referral_invitee_days,
            "referral_terms": referral_terms(settings),
            "referral_reward_rub": 50,
            "referral_program_enabled": settings.referral_program_enabled,
            "referral_percent": 0,
            "referral_invitee_reward_rub": (
                # Nothing more at the first payment once the friend took the menu bonus.
                int(settings.referral_invitee_reward_rub or 0)
                if settings.referral_program_enabled and not (local or {}).get("referral_invitee_bonus_at") else 0
            ),
            "referred": bool((local or {}).get("referred_by")),
            "friend_nft": nft_view,
            **ref_view,
            "has_paid_topup": bool((local or {}).get("has_paid_topup")),
            "connect_found_at": found_at,
            "first_bonus": first_bonus.offer(local, balance_rub=balance_rub, hours_left=hours_left) or return_offer,
            "first_online_at": (
                local.get("first_online_at").isoformat()
                if local and local.get("first_online_at") and hasattr(local.get("first_online_at"), "isoformat")
                else (str(local.get("first_online_at")) if local and local.get("first_online_at") else None)
            ),
            "story_reward_enabled": False,
            # «Кабинет есть и в браузере»: shown in Telegram until the person logs in on a computer once.
            "browser_login": browser_login,
            "cabinet_site_url": site_url(),
            "legal": {
                "offer": settings.legal_offer_url,
                "privacy": settings.legal_privacy_url,
                "support": support_url(),
            },
            "plans": [
                {
                    "code": code,
                    "title": p["title"],
                    "days": p["days"],
                    "stars": p["stars"],
                    "rub": p["rub_str"],
                    "topup_rub": int(p.get("topup_rub") or 0),
                }
                for code, p in settings.shop_plans.items()
            ],
            "topup_min": settings.balance_topup_min,
            "topup_max": settings.balance_topup_max,
            "topup_step": settings.balance_topup_step,
            "gifts_enabled": bool(settings.gifts_enabled),
            "gift_min": friend_gifts.limits(telegram_id, local)[0],
            "gift_max": friend_gifts.limits(telegram_id, local)[1],
            "gift_season": "ny" if friend_gifts.ny_season() else "",
            "gift_admin": friend_gifts.is_admin(telegram_id, local),
            "gift_granted": friend_gifts.is_granted(telegram_id, local),
            "devices": devices,
            "trust": trust,
            "autopay": ap_view,
            "plus": _plus_view(ap_view),
            "cases": cases,
            "faq": faq_items(),
            "vpn_apps": public_vpn_apps(),
            "first_device_thanks_pending": bool((local or {}).get("first_device_thanks_pending")),
            "install_ab": install_ab,
            "frog": frog,
            # The cabinet's script version now (app/webassets.py): an open cabinet on an older one reloads itself.
            "build": webassets.version("static", "cab.js"),
        },
        headers=webassets.NO_STORE,
    )


async def api_avatar(request: web.Request) -> web.Response:
    bot: Bot = request.app["bot"]
    file_id = request.query.get("f")
    if not file_id:
        raise web.HTTPNotFound()
    try:
        tg_file = await bot.get_file(file_id)
        buf = BytesIO()
        await bot.download(tg_file, destination=buf)
        data = buf.getvalue()
    except Exception:
        raise web.HTTPNotFound()
    return web.Response(body=data, content_type="image/jpeg")


async def api_invitation_card_event(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректное событие", 400)
    action = body.get('action') if isinstance(body, dict) else None
    if not isinstance(action, str) or action not in {'share','copy'}:
        return json_error("Некорректное событие", 400)
    await db.record_invitation_card_event(telegram_id, action)
    from app.live import web_user_action
    await web_user_action(telegram_id, action)
    return web.json_response({'ok': True})


async def api_frog_event(request: web.Request) -> web.Response:
    """The frog's A/B test: the cabinet reports a home open, a play with the frog, or «Пополнить» on the home card."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректное событие", 400)
    kind = body.get("kind") if isinstance(body, dict) else None
    from app import frog_test
    if not isinstance(kind, str) or kind not in frog_test.KINDS:
        return json_error("Некорректное событие", 400)
    try:
        kept = await frog_test.record(telegram_id, kind)
    except Exception:
        logging.getLogger(__name__).exception("Лягушка: не записали событие %s", kind)
        kept = False
    return web.json_response({"ok": True, "kept": kept})


_CAB_INTENT_SCREENS = {"topup", "method", "paychoice", "plus", "autopay", "promise"}


async def api_intent_event(request: web.Request) -> web.Response:
    """The cabinet opened a payment screen: a purchase-intent signal for «Лиды» and the client's history."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректное событие", 400)
    screen = body.get("screen") if isinstance(body, dict) else None
    if not isinstance(screen, str) or screen not in _CAB_INTENT_SCREENS:
        return json_error("Некорректное событие", 400)
    kept = await db.add_user_event(telegram_id, "cab_" + screen, dedupe_minutes=10)
    return web.json_response({"ok": True, "kept": kept})


async def api_onboarding_event(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректное событие", 400)
    stage = body.get("stage") if isinstance(body, dict) else None
    if not isinstance(stage, str) or stage not in {"cabinet", "gift_view", "wizard_1", "wizard_2", "wizard_3", "wizard_4"}:
        return json_error("Некорректное событие", 400)
    await db.record_onboarding_event(telegram_id, stage)
    # wizard_2 no longer enters the install-step A/B test: the step has no app to install, /connect finds it.
    if stage in {"cabinet", "gift_view"}:
        from app.live import web_user_action
        await web_user_action(telegram_id, stage)
    return web.json_response({"ok": True})


async def api_trial(request: web.Request) -> web.Response:
    async with runtime.panel_cron_lock():
        return await _api_trial_locked(request)


async def _api_trial_locked(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    settings = get_settings()
    local = await db.get_user(telegram_id)
    if not local or not local.get("bot_started_at"):
        return json_error("Сначала запустите бота, затем вернитесь за подарком", 403)
    if local["trial_used"]:
        return json_error("Вы уже пробовали бесплатно")
    if not trial_is_available(local):
        return json_error("Сейчас нельзя попробовать бесплатно")
    try:
        from app import trial_week
        row = await trial_week.claim(telegram_id, local, source="user")
        if row is None:
            return json_error("Вы уже пробовали бесплатно")
    except RemnawaveError as exc:
        return json_error(str(exc), 502)
    if row.get("trial_until") is not None:
        # Already online before: the week runs from now, so the devices go on without a charge at once.
        try:
            from app.balance import sync_user_billing
            await sync_user_billing(request.app["rw"], telegram_id, source="user")
        except Exception:
            logging.getLogger(__name__).warning("Пробная неделя: устройства не синхронизировались", exc_info=True)
    week = trial_week.view(await db.get_user(telegram_id))
    return web.json_response({"ok": True, "balance_rub": int(row.get("balance_rub") or 0),
                              "trial_waiting_connection": bool(row.get("trial_waiting_connection")),
                              "trial_week": week})


async def api_browser_link(request: web.Request) -> web.Response:
    """«Прислать ссылку в чат»: the bot sends the cabinet's address to open later on a computer."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    if _cabinet_login_limited(f"bl:{telegram_id}", 3):
        return json_error("Ссылка уже в чате с ботом", 429)
    try:
        sent = await send_site_link(request.app["bot"], telegram_id)
    except Exception:
        logging.getLogger(__name__).warning("Browser link send failed", exc_info=True)
        sent = False
    if not sent:
        return json_error("Не получилось отправить ссылку — напишите боту /start и попробуйте ещё раз")
    return web.json_response({"ok": True})


async def api_story_share(request: web.Request) -> web.Response:
    return json_error("Публикация историй больше не поддерживается", 410)


async def api_referral_payout(request: web.Request) -> web.Response:
    _telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    return json_error("Награда начисляется на баланс")


async def api_invoice(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    settings = get_settings()
    body = await request.json()
    code = str(body.get("plan") or "")
    plan = settings.plan_by_code(code)
    if not plan:
        return json_error("Тариф не найден")
    methods = public_pay_methods(telegram_id)
    allowed_ids = [item["id"] for item in methods]
    if not allowed_ids:
        return json_error("Способы оплаты выключены")
    raw_method = str(body.get("method") or "").strip()
    if raw_method == "ton":
        # TON is paid from the chat: the bot sends the card for this amount there, like a Stars invoice.
        if "ton" not in allowed_ids:
            return json_error("Способ оплаты недоступен")
        from app import ton
        try:
            rub = int(plan.get("topup_rub") or 0)
            if rub > 0:
                await ton.send_card_for_rub(request.app["bot"], telegram_id, rub)
            else:
                await ton.ask_amount(request.app["bot"], telegram_id)
        except ValueError as exc:
            return json_error(str(exc))
        except Exception:
            logger.warning("TON widget was not sent from the cabinet", exc_info=True)
            return json_error("Не удалось открыть оплату в Gram (TON)", 502)
        return web.json_response({"ok": True, "chat": True})
    if raw_method:
        try:
            pay_method = resolve_payment_method(raw_method)
        except ValueError as exc:
            return json_error(str(exc))
        if pay_method not in allowed_ids:
            return json_error("Способ оплаты недоступен")
    else:
        pay_method = allowed_ids[0]
    if pay_method in {"sbp", "card", "crypto"}:
        if not settings.rub_method_ready(pay_method):
            return json_error("Оплата в рублях не настроена")
        rp: CISPayClient | None = request.app.get("rp")
        if rp is None:
            return json_error("Оплата не настроена")
        from app.quick_pay import create_rub_invoice
        try:
            data = await create_rub_invoice(rp, telegram_id, code, plan, pay_method)
        except ValueError as exc:
            return json_error(str(exc), 502)
        return web.json_response({"ok": True, "pay_url": data["pay_url"], "order_id": data["order_id"]})
    if pay_method == "stars":
        try:
            stars_amount = stars_price(plan)
        except ValueError as exc:
            return json_error(str(exc))
        bot: Bot = request.app["bot"]
        title = "Пополнение"
        days = int(plan.get("days") or 0)
        desc = (
            f"{days_text(days)}, трафик безлимитный."
            if days > 0
            else f"Пополнение на {plan.get('title') or stars_amount}."
        )
        link = await bot.create_invoice_link(
            title=f"{title}: {plan['title']}",
            description=desc,
            payload=f"plan:{code}",
            currency="XTR",
            prices=[LabeledPrice(label=plan["title"], amount=stars_amount)],
            provider_token="",
        )
        await db.track_checkout(telegram_id, pay_url=link)
        await db.add_user_event(telegram_id, "checkout", {"method": "stars", "plan": code})
        return web.json_response({"ok": True, "invoice_url": link})
    return json_error("Неизвестный способ оплаты")


# ---------- «Подарить другу» ----------
async def _sync_after_gift(request: web.Request, telegram_id: int, source: str) -> int | None:
    """Balance went up or down: turn devices on or off now."""
    try:
        async with runtime.panel_cron_lock():
            await sync_user_billing(request.app["rw"], telegram_id, request.app.get("bot"), source=source)
        local = await db.get_user(telegram_id)
        return int((local or {}).get("balance_rub") or 0) if local else None
    except Exception:
        logger.exception("Gift moved money, the billing loop catches up within minutes: %s", telegram_id)
        return None


async def gift_landing(request: web.Request) -> web.Response:
    """The forwarded gift link: unfurls into a card in Telegram, then sends the person to the bot."""
    code = friend_gifts.clean_code(request.match_info.get("code"))
    if not code:
        raise web.HTTPNotFound()
    gift = await friend_gifts.get_gift(code)
    return web.Response(text=friend_gifts.landing_html(gift, code), content_type="text/html",
                        headers={"Cache-Control": "public, max-age=300"})


async def api_gifts(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    sent = await friend_gifts.list_sent(telegram_id)
    return web.json_response({
        "ok": True,
        "giftable_rub": await friend_gifts.giftable_rub(telegram_id),
        "sent": friend_gifts.public_sent(sent),
    })


async def api_gift_create(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    body = await request.json()
    try:
        amount = int(body.get("amount"))
        count = int(body.get("count") or 1)
    except (TypeError, ValueError):
        return json_error("Укажите сумму подарка")
    try:
        gift = await friend_gifts.create_gift(telegram_id, amount, count, friend_gifts.clean_style(body.get("style")),
                                              body.get("greeting"))
    except friend_gifts.GiftError as exc:
        return json_error(str(exc))
    balance = await _sync_after_gift(request, telegram_id, "gift")
    local = await db.get_user(telegram_id)
    name = friend_gifts.giver_name(local)
    prepared = await friend_gifts.prepare_share(request.app.get("bot"), telegram_id, gift["code"], amount, name, count, gift["style"],
                                                gift["greeting"])
    return web.json_response({
        "ok": True,
        "code": gift["code"],
        "url": friend_gifts.share_link(gift["code"]),
        "amount_rub": amount,
        "count": count,
        "style": gift["style"],
        "greeting": gift["greeting"],
        "share_text": friend_gifts.share_text(name, amount, count, gift["greeting"], gift["style"]),
        "prepared_id": prepared,
        "balance_rub": gift["balance_rub"] if balance is None else balance,
    })


async def api_gift_share(request: web.Request) -> web.Response:
    """A fresh share card for a gift that is still waiting to be opened."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    gift = await friend_gifts.get_gift(request.match_info.get("code"))
    if not gift or int(gift["from_telegram_id"]) != telegram_id:
        return json_error("Подарок не найден", 404)
    if gift["status"] != "active":
        return json_error("Этот подарок уже не ждёт друга")
    name = friend_gifts.giver_name({"first_name": gift.get("from_first_name")})
    amount, count = int(gift["amount_rub"]), int(gift.get("count") or 1)
    prepared = await friend_gifts.prepare_share(request.app.get("bot"), telegram_id, gift["code"], amount, name, count,
                                                gift.get("style"), gift.get("greeting"))
    return web.json_response({"ok": True, "code": gift["code"], "url": friend_gifts.share_link(gift["code"]),
                              "share_text": friend_gifts.share_text(name, amount, count, gift.get("greeting"), gift.get("style")),
                              "prepared_id": prepared})


async def api_gift_view(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    gift = await friend_gifts.get_gift(request.match_info.get("code"), telegram_id)
    if not gift:
        return json_error("Подарок не найден", 404)
    mine = int(gift["from_telegram_id"]) == telegram_id
    claimed_by_me = bool(gift.get("taken_by_viewer"))
    count = int(gift.get("count") or 1)
    return web.json_response({
        "ok": True,
        "code": gift["code"],
        "amount_rub": int(gift["amount_rub"]),
        "from_name": friend_gifts.giver_name({"first_name": gift.get("from_first_name")}),
        "status": gift["status"],
        "mine": mine,
        "claimed_by_me": claimed_by_me,
        "thanked": bool(gift.get("viewer_thanked_at")),
        "count": count,
        "style": friend_gifts.clean_style(gift.get("style")),
        "greeting": friend_gifts.clean_greeting(gift.get("greeting")),
        "left": max(0, count - int(gift.get("claimed_count") or 0)) if gift["status"] == "active" else 0,
        "url": friend_gifts.share_link(gift["code"]) if mine else None,
    })


async def api_gift_claim(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        result = await friend_gifts.claim_gift(telegram_id, request.match_info.get("code"))
    except friend_gifts.GiftError as exc:
        return json_error(str(exc))
    balance = await _sync_after_gift(request, telegram_id, "gift")
    if balance is not None:
        result["balance_rub"] = balance
    bot = request.app.get("bot")
    if result["count"] == 1:
        local = await db.get_user(telegram_id)
        await friend_gifts.notify_giver_claimed(bot, result["from_telegram_id"], friend_gifts.giver_name(local), result["amount_rub"])
    elif result["last"]:
        await friend_gifts.notify_giveaway_done(bot, result["from_telegram_id"], result["gift_id"], result["count"], result["amount_rub"])
    return web.json_response({"ok": True, "amount_rub": result["amount_rub"], "balance_rub": result["balance_rub"],
                              "from_name": result["from_name"], "count": result["count"],
                              "left": result["count"] - result["claimed_count"]})


async def api_gift_return(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        result = await friend_gifts.return_gift(telegram_id, request.match_info.get("code"))
    except friend_gifts.GiftError as exc:
        return json_error(str(exc))
    balance = await _sync_after_gift(request, telegram_id, "gift")
    if balance is not None:
        result["balance_rub"] = balance
    return web.json_response({"ok": True, **result})


async def api_gift_thanks(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    gift = await friend_gifts.mark_thanked(telegram_id, request.match_info.get("code"))
    if gift:
        local = await db.get_user(telegram_id)
        await friend_gifts.notify_giver_thanks(request.app.get("bot"), int(gift["from_telegram_id"]),
                                               friend_gifts.giver_name(local))
    return web.json_response({"ok": True})

async def api_add_device(request: web.Request) -> web.Response:
    async with runtime.panel_cron_lock():
        return await _api_add_device_locked(request)


async def _api_add_device_locked(request: web.Request) -> web.Response:
    denied = await _if_down()
    if denied:
        return denied
    settings = get_settings()
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    body = await request.json()
    title = str(body.get("title") or "").strip() or "Устройство"
    platform = str(body.get("platform") or "").strip()[:32] or None
    kind = str(body.get("kind") or "").strip().lower()
    if kind == "router" or (platform or "").lower() == "router":
        return json_error("Такое устройство добавить нельзя")
    cap = int(settings.max_devices or 0)
    device_n = await db.billable_device_count(telegram_id)
    was_first = device_n == 0
    if cap > 0 and device_n >= cap:
        return json_error(f"Можно подключить не больше {cap} устройств")
    price = max(1, settings.vpn_day_price_rub)
    local = await db.get_user(telegram_id)
    waiting = bool((local or {}).get("trial_waiting_connection"))
    if waiting and device_n:
        return json_error("Сначала подключите первое устройство — подарок начнётся с подключения.")
    if not waiting and not await db.spend_balance_rub(telegram_id, price):
        return json_error(f"Недостаточно средств. Нужно {rub_text(price)} за сутки.")
    rw: RemnawaveClient = request.app["rw"]
    user = None
    last_error: RemnawaveError | None = None
    nick = str((local or {}).get("username") or "").strip().lstrip("@")
    # Number after the user's current devices; a name still held in the panel by a deleted device steps it on.
    number = len(await db.list_devices(telegram_id)) + 1
    note = " · ".join(x for x in [f"tg:{telegram_id}:device", f"@{nick}" if nick else "", title] if x)[:200]
    for attempt in range(6):
        username = device_panel_username(telegram_id, nick, (local or {}).get("first_name"), number + attempt)
        if attempt == 5:
            username = f"tg_{int(telegram_id)}_{secrets.token_hex(4)}"
        try:
            user = await rw.create_user(
                telegram_id=None,
                expire_at=panel_lease_until(),
                tag="DEVICE",
                username=username,
                hwid_limit=settings.remnawave_hwid_limit,
                description=note,
            )
            break
        except RemnawaveError as exc:
            last_error = exc
            if not username_taken(exc):
                break
    if user is None:
        if not waiting:
            await db.add_balance_rub(telegram_id, price)
        return json_error(str(last_error or "Не удалось создать устройство"), 502)
    rw_id = int(user["id"])
    device = await db.add_device(telegram_id, title, rw_id, platform, clean_client_id(body.get("client")) or None)
    await db.save_device_subscription(rw_id, user)
    if was_first:
        await db.mark_first_device_thanks_pending(telegram_id)
    return web.json_response(
        {
            "ok": True,
            "first_device": was_first,
            "device_id": device.get("id"),
            "subscription_url": user.get("subscriptionUrl") or "",
            "connect_url": _connect_url(request, telegram_id, device.get("id")) if device.get("id") else "",
            "title": title,
            "platform": platform or "",
        }
    )


async def api_check_connection(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        device_id = int(request.match_info["device_id"])
    except (ValueError, KeyError):
        return json_error("Некорректное устройство", 400)
    device = await db.get_device(telegram_id, device_id)
    if not device:
        return json_error("Устройство не найдено", 404)
    from app.connection_help import connection_result
    key = device.get("remnawave_uuid") or device.get("remnawave_id")
    try:
        panel = await asyncio.wait_for(request.app["rw"].get_user_by_id(key), timeout=8) if key else None
    except Exception:
        panel = None
    if not panel:
        return web.json_response({"ok": True, "status": "unavailable"})
    return web.json_response({"ok": True, **connection_result(panel)})


def _key_to_chat(request: web.Request, telegram_id: int, links: list[tuple[str, str]]) -> None:
    """Also put the new link into the chat as a copy card, so it is at hand in Telegram; never delays the answer."""
    bot = request.app.get("bot")
    if not bot or not any(url for _title, url in links):
        return

    async def send() -> None:
        try:
            from app.widgets_care import notify_new_key
            await notify_new_key(bot, telegram_id, links)
        except Exception:
            logger.debug("Новая ссылка не отправлена в чат %s", telegram_id, exc_info=True)

    asyncio.create_task(send(), name=f"new-key-{telegram_id}")


async def api_reissue_device(request: web.Request) -> web.Response:
    denied = await _if_down()
    if denied:
        return denied
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        device_id = int(request.match_info["device_id"])
    except (KeyError, TypeError, ValueError):
        return json_error("Устройство не найдено", 404)
    item = await db.get_device(telegram_id, device_id)
    if not item or not item.get("remnawave_id"):
        return json_error("Устройство не найдено", 404)
    rw: RemnawaveClient = request.app["rw"]
    panel = await rw.get_user_by_id(int(item["remnawave_id"]))
    if not panel:
        return json_error("Устройство в панели не найдено", 404)
    try:
        user = await rw.revoke_subscription(panel)
    except RemnawaveError as exc:
        return json_error(str(exc), 502)
    await db.save_device_subscription(int(item["remnawave_id"]), user)
    _key_to_chat(request, telegram_id, [(str(item.get("title") or ""), user.get("subscriptionUrl") or "")])
    return web.json_response({"ok": True, "subscription_url": user.get("subscriptionUrl") or ""})


async def api_delete_device(request: web.Request) -> web.Response:
    denied = await _if_down()
    if denied:
        return denied
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        device_id = int(request.match_info["device_id"])
    except (KeyError, TypeError, ValueError):
        return json_error("Устройство не найдено", 404)
    item = await db.get_device(telegram_id, device_id)
    if not item:
        return json_error("Устройство не найдено", 404)
    rw: RemnawaveClient = request.app["rw"]
    if item.get("remnawave_id"):
        try:
            await rw.delete_panel_user(int(item["remnawave_id"]))
        except RemnawaveError as exc:
            return json_error(str(exc), 502)
    removed = await db.delete_device(telegram_id, device_id)
    if not removed:
        return json_error("Устройство не найдено", 404)
    await db.log_billing_event(
        telegram_id,
        "device_delete",
        source="user",
        device_id=device_id,
        device_title=str(item.get("title") or ""),
        note="Устройство удалено",
    )
    return web.json_response({"ok": True})


DEVICE_ICONS = ("📱", "💻", "🖥️", "📺", "🎮", "💼", "🏠", "⭐", "🧒", "👵")
DEVICE_TITLE_MAX = 32


def clean_device_title(raw) -> str:
    """A device name as the customer typed it: no control characters, single spaces, at most 32 characters."""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2028-\u202e\u2066-\u2069]", "", str(raw or ""))
    return re.sub(r"\s+", " ", text).strip()[:DEVICE_TITLE_MAX].strip()


def clean_client_id(raw) -> str:
    """A VPN app id from the app list (vpn_apps): short lowercase slug, '' if it does not look like one."""
    text = str(raw or "").strip().lower()
    return text if re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,31}", text) else ""


async def api_rename_device(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        device_id = int(request.match_info["device_id"])
        body = await request.json()
    except (KeyError, TypeError, ValueError):
        return json_error("Устройство не найдено", 404)
    if not isinstance(body, dict):
        return json_error("Введите название")
    title = None
    if "title" in body:
        title = clean_device_title(body.get("title"))
        if not title:
            return json_error("Введите название")
    client = None
    if "client" in body:
        client = clean_client_id(body.get("client"))
        if not client:
            return json_error("Такого приложения нет")
    if title is None and client is None and body.get("icon") is None:
        return json_error("Нечего сохранять")
    icon = body.get("icon")
    if icon is not None:
        icon = str(icon)
        if icon and icon not in DEVICE_ICONS:
            return json_error("Такой иконки нет")
    row = await db.rename_device(telegram_id, device_id, title, icon, client)
    if not row:
        return json_error("Устройство не найдено", 404)
    return web.json_response({"ok": True, "title": row["title"], "icon": row.get("icon") or "", "client": row.get("client") or ""})


async def api_reissue_subscription(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    rw: RemnawaveClient = request.app["rw"]
    panel = await fetch_panel(rw, telegram_id, force=True)
    if not panel:
        return json_error("Подписка ещё не создана")
    try:
        user = await rw.revoke_subscription(panel)
    except RemnawaveError as exc:
        return json_error(str(exc), 502)
    await db.save_panel_snapshot(telegram_id, user)
    _key_to_chat(request, telegram_id, [("", user.get("subscriptionUrl") or "")])
    return web.json_response({"ok": True, "subscription_url": user.get("subscriptionUrl") or ""})


async def api_vpn_report(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    local = await db.get_user(telegram_id)
    from app.reports import ReportCooldown, submit_vpn_report

    bot: Bot = request.app["bot"]
    rw: RemnawaveClient = request.app["rw"]
    username = (local or {}).get("username")
    first_name = (local or {}).get("first_name")
    try:
        body = await request.json()
    except Exception:
        body = {}
    context = body.get("context") if isinstance(body, dict) else None
    try:
        await submit_vpn_report(bot, rw, telegram_id, username, first_name, client_context=context)
    except ReportCooldown as exc:
        minutes = max(1, exc.wait_sec // 60)
        return json_error(f"Повторно можно через {minutes_text(minutes)}.")
    except Exception:
        logger.exception("VPN report failed")
        return json_error("Не удалось отправить", 502)
    return web.json_response({"ok": True})


async def _require_tickets(request: web.Request) -> tuple[int | None, web.Response | None]:
    telegram_id, _parsed = await _resolve_telegram_id(request)
    if not telegram_id:
        return None, json_error("Ссылка недействительна или истекла", 401)
    denied = await _if_blocked(telegram_id)
    if denied:
        return None, denied
    return telegram_id, None


async def api_tickets(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tickets(request)
    if denied:
        return denied
    from app import support_questions
    from app.tickets import is_typing, reply_minutes, serialize_messages

    items, minutes, qs = await asyncio.gather(
        db.user_list_tickets(telegram_id), reply_minutes(), support_questions.for_user(telegram_id))
    current = None
    row = next((i for i in items if i.get("status") != "closed"), None)
    if row is None and items:
        row = items[0]
    if row:
        tid = int(row["id"])
        current = {
            **row,
            "messages": serialize_messages(await db.list_ticket_messages(tid), for_admin=False),
            "typing": row.get("status") != "closed" and is_typing(tid),
        }
    return web.json_response({"ok": True, "items": items, "current": current, "reply_minutes": minutes,
                              "questions": {**support_questions.public(), "questions": qs}})


async def api_ticket_send(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tickets(request)
    if denied:
        return denied
    from app.tickets import parse_ticket_request, receive_user_message, serialize_messages

    text, _action, files = await parse_ticket_request(request)
    from app.connection_help import support_context
    if text or files:
        text += await support_context(telegram_id, request.get("connection_context"))
        answers = request.get("support_answers")
        if isinstance(answers, dict) and answers.get("topic"):
            from app import support_questions
            text += support_questions.summary(answers.get("topic"), answers.get("a"),
                                              await support_questions.for_user(telegram_id))
    local = await db.get_user(telegram_id)
    bot: Bot = request.app["bot"]

    try:
        ticket = await receive_user_message(
            bot,
            telegram_id=telegram_id,
            username=(local or {}).get("username"),
            first_name=(local or {}).get("first_name"),
            body=text,
            source="app",
            ack_user=False,
            attachments=files,
        )
    except ValueError as exc:
        return json_error(str(exc), 400)
    messages = serialize_messages(await db.list_ticket_messages(int(ticket["id"])), for_admin=False)
    items = await db.user_list_tickets(telegram_id)
    return web.json_response({"ok": True, "current": {**ticket, "messages": messages}, "items": items})


async def api_notification_settings(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        body = await request.json()
    except (ValueError, TypeError):
        return json_error("Некорректный запрос", 400)
    if not isinstance(body, dict) or type(body.get("quiet")) is not bool:
        return json_error("Укажите режим уведомлений", 400)
    quiet = body["quiet"]
    if quiet and body.get("confirmed") is not True:
        return json_error("Подтвердите включение режима тишины", 400)
    if not await db.set_quiet_notifications(telegram_id, quiet):
        return json_error("Настройка доступна после первой успешной оплаты", 403)
    return web.json_response({"ok": True, "quiet_notifications": quiet})


async def api_ticket_action(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tickets(request)
    if denied:
        return denied
    try:
        ticket_id = int(request.match_info["ticket_id"])
        body = await request.json()
    except (ValueError, TypeError, KeyError):
        return json_error("Некорректный запрос", 400)
    if not isinstance(body, dict):
        return json_error("Некорректный запрос", 400)
    ticket = await db.get_ticket(ticket_id)
    if not ticket or int(ticket["telegram_id"]) != telegram_id:
        return json_error("Обращение не найдено", 404)
    if body.get("action") == "close":
        updated = await db.close_user_ticket(telegram_id, ticket_id)
        if updated:
            from app.tickets import note_closed, notify_ticket_closed
            await notify_ticket_closed(request.app.get("bot"), updated)
            await note_closed(request.app.get("bot"), ticket_id, by_user=True)
    elif body.get("action") == "rate":
        try:
            updated = await db.rate_user_ticket(telegram_id, ticket_id, body.get("rating"))
        except ValueError as exc:
            return json_error(str(exc), 400)
        if not updated:
            return json_error("Оценка уже поставлена или обращение ещё не закрыто", 409)
    else:
        return json_error("Неизвестное действие", 400)
    return web.json_response({"ok": True})


async def api_ticket_file(request: web.Request) -> web.StreamResponse:
    from app.ticket_files import file_token_ok
    from app.tickets import http_file_response

    try:
        att_id = int(request.match_info["att_id"])
    except (KeyError, ValueError, TypeError):
        raise web.HTTPNotFound()
    row = await db.get_ticket_attachment(att_id)
    if not row:
        raise web.HTTPNotFound()
    token = str(request.query.get("t") or "")
    if not file_token_ok(att_id, token):
        telegram_id, denied = await _require_tickets(request)
        if denied or telegram_id != int(row["telegram_id"]):
            raise web.HTTPForbidden()
    return http_file_response(row)


async def _note_cabinet(telegram_id: int) -> None:
    try:
        await db.note_cabinet_seen(telegram_id)
    except Exception:
        logger.debug("Визит в кабинет не записан %s", telegram_id, exc_info=True)


async def api_cabinet_ping(request: web.Request) -> web.Response:
    """The cabinet is still on screen (every 30 s while visible): counts toward the time spent in it."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    await _note_cabinet(telegram_id)
    return web.json_response({"ok": True})


async def api_cabinet_leave(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tickets(request)
    if denied:
        return denied
    from app.nudge import send_first_device_thanks

    await send_first_device_thanks(request.app.get("bot"), telegram_id)
    return web.json_response({"ok": True})


async def api_trust(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    try:
        loan = await take_trust(telegram_id)
    except ValueError as exc:
        return json_error(str(exc))
    await sync_user_billing(request.app["rw"], telegram_id, request.app.get("bot"))
    return web.json_response({"ok": True, "loan": loan})


async def api_billing_history(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    # A month back, so the cabinet can sum up the current month; the headline stays at 7 days.
    items = await db.user_billing_history(telegram_id, days=31)
    week_ago = datetime.now(timezone.utc) - timedelta(days=7)
    charged = 0
    for item in items:
        if item.get("kind") != "charge":
            continue
        at = parse_dt(item.get("created_at"))
        if at and at < week_ago:
            continue
        try:
            amount = int(item.get("amount") or 0)
        except (TypeError, ValueError):
            amount = 0
        if amount < 0:
            charged += -amount
    return web.json_response({"ok": True, "days": 31, "charged_rub": charged, "items": items})


async def health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def _notify_payment_failed(bot: Bot, order: dict, event: dict) -> None:
    """One «Оплата не прошла» card per order; an expired invoice (the buyer just left) sends nothing."""
    if not await db.claim_order_fail_notice(order["order_id"]):
        return
    await db.add_user_event(int(order["telegram_id"]), "pay_failed",
                            {"order_id": order["order_id"], "method": order.get("method"),
                             "rub": int(order.get("amount_kop") or 0) // 100})
    from aiogram.exceptions import TelegramForbiddenError
    from app.widgets_more import fail_text, send_fail_widget
    uid = int(order["telegram_id"])
    try:
        await send_fail_widget(bot, uid, order, event)
    except TelegramForbiddenError:
        return
    except Exception:
        logger.info("Виджет ошибки оплаты не отправился, шлём текст: %s", order["order_id"], exc_info=True)
        from app.widgets_more import fail_keyboard
        try:
            await bot.send_message(uid, fail_text(), reply_markup=fail_keyboard())
        except Exception:
            logger.warning("Сообщение об ошибке оплаты не доставлено: %s", order["order_id"], exc_info=True)


async def _autopay_view(telegram_id: int, rp=None) -> dict | None:
    from app import autopay

    async def check() -> None:
        try:
            # «Ждём оплату»: the first payment is fetched from CISPay right away, not only by its webhook.
            await autopay.check_now(rp, telegram_id)
        except Exception:
            logger.warning("Autopay check failed for %s", telegram_id, exc_info=True)

    await _within(_background(check(), f"autopay-{telegram_id}"), None)
    try:
        return await autopay.public(telegram_id)
    except Exception:
        logger.warning("Autopay view failed for %s", telegram_id, exc_info=True)
        return None


async def api_autopay(request: web.Request) -> web.Response:
    """Turn автопополнение on: {amount} → the SBP page whose payment tops up and switches it on."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import autopay
    body = await request.json()
    try:
        out = await autopay.start(request.app.get("rp"), telegram_id, int(body.get("amount") or 0))
    except (TypeError, ValueError) as exc:
        return json_error(str(exc) or "Некорректная сумма")
    except CISPayError as exc:
        logger.warning("Autopay not started for %s: %s", telegram_id, exc)
        return json_error("Не удалось подключить автопополнение, попробуйте позже", 502)
    return web.json_response({"ok": True, **out})


async def api_autopay_off(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import autopay
    try:
        await autopay.stop(request.app.get("rp"), telegram_id)
    except (CISPayError, ValueError) as exc:
        logger.warning("Autopay not stopped for %s: %s", telegram_id, exc)
        return json_error("Не удалось отключить, попробуйте позже", 502)
    return web.json_response({"ok": True})


async def api_autopay_later(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import autopay
    await autopay.decline(telegram_id)
    return web.json_response({"ok": True})


async def api_plus(request: web.Request) -> web.Response:
    """«Подписка»: автопополнение on the monthly amount → {pay_url}."""
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import autopay
    if not autopay.available(telegram_id):
        return json_error("Подписка недоступна", 403)
    amount = autopay.monthly_amount(autopay.day_cost(await db.billable_device_count(telegram_id)))
    try:
        out = await autopay.start(request.app.get("rp"), telegram_id, amount)
    except (TypeError, ValueError) as exc:
        return json_error(str(exc) or "Подписка недоступна")
    except CISPayError as exc:
        logger.warning("Subscription not started for %s: %s", telegram_id, exc)
        return json_error("Не удалось подключить подписку, попробуйте позже", 502)
    return web.json_response({"ok": True, **out})


async def api_case_open(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import frog_cases
    try:
        return web.json_response({"ok": True, **await frog_cases.open_case(telegram_id)})
    except ValueError as exc:
        return json_error(str(exc))


async def api_case_skin(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import frog_cases
    try:
        body = await request.json()
        await frog_cases.set_skin(telegram_id, int(body.get("skin")))
    except (TypeError, ValueError) as exc:
        return json_error(str(exc) or "Такой лягушки нет")
    return web.json_response({"ok": True})


async def api_case_gift_seen(request: web.Request) -> web.Response:
    telegram_id, denied = await _require_tg(request)
    if denied:
        return denied
    from app import frog_cases
    await frog_cases.gift_seen(telegram_id)
    return web.json_response({"ok": True})


async def node_logs_watch(request: web.Request) -> web.Response:
    """The node agent's minute call: whom to watch (xray user names and their owners' IPs), and the agent's
    current version; the query says which node calls and what it can read there."""
    from app import node_logs
    if not await node_logs.token_ok(request.headers.get("Authorization")):
        return web.Response(status=403, text="forbidden")
    rw = request.app.get("rw")
    if request.query.get("node"):
        await node_logs.note_agent(request.query["node"], request.query)
    return web.json_response({"ok": True, "emails": await node_logs.watch_list(rw),
                              "ips": await node_logs.watch_ips(rw), "version": node_logs.agent_version()})


async def node_logs_ingest(request: web.Request) -> web.Response:
    """The node agent: {node, lines: [{f: "a"|"e", line}], traffic: {user: [up, down]}} for watched users."""
    from app import node_logs
    if not await node_logs.token_ok(request.headers.get("Authorization")):
        return web.Response(status=403, text="forbidden")
    try:
        body = await request.json()
    except Exception:
        return web.Response(status=400, text="invalid json")
    if not isinstance(body, dict) or not isinstance(body.get("lines"), list):
        return web.Response(status=400, text="lines expected")
    traffic = body.get("traffic") if isinstance(body.get("traffic"), dict) else None
    stored = await node_logs.ingest(str(body.get("node") or ""), body["lines"], traffic=traffic)
    return web.json_response({"ok": True, "stored": stored})


async def _node_agent_key_ok(request: web.Request) -> bool:
    from app import node_logs
    return await node_logs.token_ok(request.query.get("key"))


async def node_agent_install(request: web.Request) -> web.Response:
    """`curl -fsSL '<bot>/node-agent/install.sh?key=…' | sudo bash` — the command from the admin."""
    from app import node_logs
    if not await _node_agent_key_ok(request):
        return web.Response(status=403, text="echo 'Неверный ключ: скопируйте команду из админки заново'; exit 1\n")
    url = node_logs.bot_url() or f"{request.scheme}://{request.host}"
    text = node_logs.install_script(url, str(request.query["key"]))
    return web.Response(text=text, content_type="text/x-shellscript", headers={"Cache-Control": "no-store"})


async def node_agent_source(request: web.Request) -> web.Response:
    from app import node_logs
    if not await _node_agent_key_ok(request):
        return web.Response(status=403, text="forbidden")
    url = node_logs.bot_url() or f"{request.scheme}://{request.host}"
    return web.Response(text=node_logs.agent_source(url, str(request.query["key"])), content_type="text/x-python",
                        headers={"Cache-Control": "no-store"})


async def cispay_webhook(request: web.Request) -> web.Response:
    """CISPay status change: credit on PAID. Signature — hex HMAC-SHA256 of the raw body with CISPAY_API_KEY."""
    from app.cispay import is_cispay_payment, verify_webhook as verify_cispay
    settings = get_settings()
    if not settings.cispay_configured:
        return web.Response(status=503, text="cispay is not configured")
    body = await request.read()
    if not verify_cispay(body, request.headers.get("X-Signature") or "", settings.cispay_api_key):
        return web.Response(status=403, text="invalid signature")
    try:
        event = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return web.Response(status=400, text="invalid json")
    status = str(event.get("status") or "").upper() if isinstance(event, dict) else ""
    if isinstance(event, dict) and (event.get("event") or event.get("subscription_id")):
        # Автопополнение: subscription events and the charges of a subscription (app/autopay.py).
        if event.get("is_sandbox") and not settings.cispay_test:
            return web.Response(text="OK")
        from app import autopay
        try:
            if event.get("event"):
                await autopay.on_event(event, request.app.get("rp"), request.app["bot"])
                return web.Response(text="OK")
            if await autopay.on_payment(event, request.app.get("rp"), request.app["rw"], request.app["bot"]):
                return web.Response(text="OK")
        except RemnawaveError as exc:
            logger.exception("Autopay charge not credited: %s", exc)
            return web.Response(status=500, text="fulfill failed")
    if not isinstance(event, dict) or event.get("event") or status not in ("PAID", "FAILED"):
        return web.Response(text="OK")  # Subscriptions, expired and pending invoices need nothing from us.
    if event.get("is_sandbox") and not settings.cispay_test:
        logger.warning("CISPay: тестовый платёж %s пропущен (CISPAY_TEST=false)", event.get("order_id"))
        return web.Response(text="OK")
    order_id = str(event.get("order_id") or "")
    order = await db.get_pay_order(order_id) if order_id else None
    if not order and event.get("id"):
        order = await db.get_order_by_payment("cis:" + str(event["id"]))
    if not order or not is_cispay_payment(order.get("payment_id")):
        logger.warning("CISPay webhook: unknown order %s / %s", order_id, event.get("id"))
        return web.Response(text="OK")
    if order["status"] == "granted":
        return web.Response(text="OK")
    if status == "FAILED":
        await _notify_payment_failed(request.app["bot"], order, event)
        return web.Response(text="OK")
    from app.billing import refuse_short_payment
    if await refuse_short_payment(order, event, request.app["bot"]):
        return web.Response(text="OK")
    try:
        await fulfill_pay_order(order["order_id"], request.app["rw"], bot=request.app["bot"])
    except RemnawaveError as exc:
        logger.exception("CISPay fulfill failed: %s", exc)
        return web.Response(status=500, text="fulfill failed")
    return web.Response(text="OK")


# Request bodies: small by default, so anyone on the internet cannot make the bot hold a big body in memory.
# Support messages carry up to 5 files of 8 MB; the signed-in admin uploads broadcast media and backups.
BODY_LIMIT = 1024 * 1024
BODY_LIMIT_TICKETS = 48 * 1024 * 1024
BODY_LIMIT_ADMIN = 80 * 1024 * 1024
_TICKET_UPLOAD = re.compile(r"^/api/tickets(?:/\d+/action)?$")


def _body_limit(request: web.Request) -> int:
    from app.admin import _authed
    if request.path.startswith("/admin/api/") and _authed(request):
        return BODY_LIMIT_ADMIN
    if request.method == "POST" and _TICKET_UPLOAD.match(request.path):
        return BODY_LIMIT_TICKETS
    return BODY_LIMIT


@web.middleware
async def body_limit_middleware(request: web.Request, handler):
    limit = _body_limit(request)
    if request.content_length is not None and request.content_length > limit:
        return json_error("Слишком большой запрос", 413)
    if limit != request.client_max_size:
        request = request.clone(client_max_size=limit)
    try:
        return await handler(request)
    except json.JSONDecodeError:
        # A malformed body is the client's mistake, not a server error.
        return json_error("Некорректный JSON", 400)


def build_web_app() -> web.Application:
    settings = get_settings()
    from app.activity import admin_activity_middleware
    app = web.Application(client_max_size=BODY_LIMIT_ADMIN, middlewares=[body_limit_middleware, admin_activity_middleware,
                                                                         webassets.cache_middleware])
    app.router.add_get("/health", health)
    app.router.add_post("/webhooks/cispay", cispay_webhook)
    app.router.add_get("/webhooks/node-logs/watch", node_logs_watch)
    app.router.add_post("/webhooks/node-logs", node_logs_ingest)
    app.router.add_get("/node-agent/install.sh", node_agent_install)
    app.router.add_get("/node-agent/agent.py", node_agent_source)
    # The CISPay shop may still point at the address of the old cashier (RollyPay): the same handler, same signature check.
    app.router.add_post("/webhooks/rollypay", cispay_webhook)
    if settings.webapp_enabled:
        app.router.add_get("/", index)
        app.router.add_get("/qrcode.min.js", webapp_qrcode)
        app.router.add_get("/open.html", webapp_open)
        app.router.add_get("/connect", webapp_connect)
        app.router.add_get("/api/connect", api_connect)
        app.router.add_post("/api/connect/event", api_connect_event)
        app.router.add_get("/story.png", webapp_story)
        app.router.add_get("/story.jpg", webapp_story)
        app.router.add_get("/stories_img.png", webapp_story)
        app.router.add_get("/stories_img.jpg", webapp_story)
        app.router.add_get("/api/me", api_me)
        app.router.add_post("/api/cabinet-login", api_cabinet_login)
        app.router.add_get("/api/cabinet-login/status", api_cabinet_login_status)
        app.router.add_get("/api/avatar", api_avatar)
        app.router.add_post("/api/trial", api_trial)
        app.router.add_post("/api/onboarding-event", api_onboarding_event)
        app.router.add_post("/api/intent-event", api_intent_event)
        app.router.add_post("/api/frog-event", api_frog_event)
        app.router.add_post("/api/invitation-card-event", api_invitation_card_event)
        app.router.add_post("/api/invoice", api_invoice)
        app.router.add_post("/api/autopay", api_autopay)
        app.router.add_post("/api/autopay/off", api_autopay_off)
        app.router.add_post("/api/autopay/later", api_autopay_later)
        app.router.add_post("/api/plus", api_plus)
        app.router.add_post("/api/plus/off", api_autopay_off)
        app.router.add_post("/api/case/open", api_case_open)
        app.router.add_post("/api/case/skin", api_case_skin)
        app.router.add_post("/api/case/gift-seen", api_case_gift_seen)
        app.router.add_post("/api/devices", api_add_device)
        app.router.add_post("/api/devices/{device_id}/check", api_check_connection)
        app.router.add_post("/api/devices/{device_id}/reissue", api_reissue_device)
        app.router.add_delete("/api/devices/{device_id}", api_delete_device)
        app.router.add_patch("/api/devices/{device_id}", api_rename_device)
        app.router.add_post("/api/subscription/reissue", api_reissue_subscription)
        app.router.add_post("/api/trust", api_trust)
        app.router.add_get("/api/billing", api_billing_history)
        app.router.add_post("/api/vpn-report", api_vpn_report)
        app.router.add_get("/api/tickets", api_tickets)
        app.router.add_post("/api/notification-settings", api_notification_settings)
        app.router.add_post("/api/tickets", api_ticket_send)
        app.router.add_post("/api/tickets/{ticket_id}/action", api_ticket_action)
        app.router.add_get("/api/tickets/files/{att_id}", api_ticket_file)
        app.router.add_post("/api/cabinet-leave", api_cabinet_leave)
        app.router.add_post("/api/cabinet-ping", api_cabinet_ping)
        app.router.add_post("/api/story-share", api_story_share)
        app.router.add_post("/api/browser-link", api_browser_link)
        app.router.add_post("/api/referral-payout", api_referral_payout)
        app.router.add_get("/g/{code}", gift_landing)
        app.router.add_get("/api/gifts", api_gifts)
        app.router.add_post("/api/gifts", api_gift_create)
        app.router.add_get("/api/gifts/{code}", api_gift_view)
        app.router.add_post("/api/gifts/{code}/claim", api_gift_claim)
        app.router.add_post("/api/gifts/{code}/return", api_gift_return)
        app.router.add_post("/api/gifts/{code}/share", api_gift_share)
        app.router.add_post("/api/gifts/{code}/thanks", api_gift_thanks)
        app.router.add_get(r"/static/{name:[\w.-]+\.(?:js|css)}", webassets.static_text)
        app.router.add_static("/static", WEBAPP_DIR)
        mount_android(app)
    else:
        app.router.add_get("/", health)
    app.router.add_static("/icons", WEBAPP_DIR / "icons")
    mount_admin(app)
    mount_partners(app)
    return app


async def start_http(bot: Bot, rw: RemnawaveClient, rp: CISPayClient | None) -> web.AppRunner:
    settings = get_settings()
    app = build_web_app()
    app["bot"] = bot
    app["rw"] = rw
    app["rp"] = rp
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.webapp_host, settings.webapp_port)
    await site.start()
    logger.info("HTTP %s:%s (webapp=%s)", settings.webapp_host, settings.webapp_port, settings.webapp_enabled)
    return runner


