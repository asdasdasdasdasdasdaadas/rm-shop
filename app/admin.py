from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from html import escape

from aiohttp import web
from aiogram import Bot
from aiogram.types import LinkPreviewOptions

from app.referral_terms import referral_terms
from app.reminder_tracking import tracked_keyboard, _finish as finish_tracked_delivery
from app import db, runtime
from app.balance import sync_user_billing
from app.backup import (
    MAX_UPLOAD,
    backup_path,
    create_backup,
    delete_backup,
    prune_old_backups,
    list_backups,
    restore_backup,
    seconds_until_msk_0001,
)
from app.config import ROOT, get_settings
from app.shop_config import save_shop_overlay, save_referral_settings, snapshot as shop_snapshot
from app.keyboards import (
    cabinet_keyboard,
    payment_nudge_keyboard,
    onboarding_keyboard,
    legal_keyboard,
    share_keyboard,
    with_referral_share,
    story_nudge_keyboard,
)
from app.maintenance import clear_photo, has_photo, photo_path, save_photo
from app.notices import notice_text
from app.remnawave import (
    RemnawaveClient,
    RemnawaveError,
    fetch_device_network,
    panel_display_traffic_bytes,
    panel_first_connected_at,
    panel_lifetime_traffic_bytes,
    panel_online_at,
    panel_sub_opened_at,
    panel_used_traffic_bytes,
    panel_user_agent,
)
from app.texts import rub_text
from app.tg_err import fail_extra, telegram_fail_reason

logger = logging.getLogger("rm-shop.admin")
ADMIN_DIR = ROOT / "admin"
COOKIE = "rm_admin"
COOKIE_TTL = 7 * 24 * 3600
_NO_STORE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}


def _secret() -> bytes:
    settings = get_settings()
    return hashlib.sha256((settings.admin_password + settings.bot_token).encode("utf-8")).digest()


def _make_token() -> str:
    # Never before the last «Выйти»: a sign-in in the same second as it must still work.
    ts = str(max(int(time.time()), _sessions_from))
    sig = hmac.new(_secret(), ts.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"


# «Выйти» ends every admin session: cookies issued before this moment stop working.
# Kept in app_flags so a restart does not bring old sessions back.
SESSIONS_FROM_KEY = "admin_sessions_from"
_sessions_from = 0


async def _load_sessions_from(_app: web.Application | None = None) -> None:
    global _sessions_from
    try:
        _sessions_from = int(await db.get_kv(SESSIONS_FROM_KEY) or 0)
    except Exception:
        logger.exception("Не удалось прочитать время отзыва сессий админки")


def _token_ok(value: str | None) -> bool:
    settings = get_settings()
    if not settings.admin_password or not value or "." not in value:
        return False
    ts, sig = value.split(".", 1)
    expected = hmac.new(_secret(), ts.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        return False
    try:
        issued = int(ts)
    except ValueError:
        return False
    return -5 <= time.time() - issued <= COOKIE_TTL and issued >= _sessions_from


# Password guessing: an address gets LOGIN_TRIES wrong passwords per LOGIN_WINDOW, then waits.
LOGIN_TRIES = 5
LOGIN_WINDOW = 15 * 60
_login_fails: dict[str, list[float]] = {}


def _login_ip(request: web.Request) -> str:
    """The caller's address. Behind our own proxy (Caddy/nginx on the same host) it is the last
    X-Forwarded-For hop, the one the proxy added; earlier hops come from the client and can be forged."""
    import ipaddress
    remote = request.remote or ""
    try:
        local = ipaddress.ip_address(remote).is_private or ipaddress.ip_address(remote).is_loopback
    except ValueError:
        local = False
    hops = [h.strip() for h in (request.headers.get("X-Forwarded-For") or "").split(",") if h.strip()]
    return hops[-1] if local and hops else remote or "?"


def _login_wait(ip: str, now: float) -> int:
    """Seconds this address must wait before trying again; 0 when it may try."""
    fails = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW]
    if fails:
        _login_fails[ip] = fails
    else:
        _login_fails.pop(ip, None)
    if len(fails) < LOGIN_TRIES:
        return 0
    return max(1, int(fails[0] + LOGIN_WINDOW - now))


def _login_failed(ip: str, now: float) -> None:
    if len(_login_fails) > 10000:  # many addresses at once: forget the oldest rather than grow without end
        for key in sorted(_login_fails, key=lambda k: _login_fails[k][-1])[:5000]:
            _login_fails.pop(key, None)
    _login_fails.setdefault(ip, []).append(now)


def _authed(request: web.Request) -> bool:
    return _token_ok(request.cookies.get(COOKIE))


def _need_auth(request: web.Request) -> web.Response | None:
    if _authed(request):
        return None
    return web.json_response({"ok": False, "error": "Нужна авторизация"}, status=401)


async def admin_redirect(_request: web.Request) -> web.Response:
    raise web.HTTPFound("/admin/")


_ASSET_VERSION_RE = re.compile(r"(/admin/static/ui/admin-ui\.(?:js|css))\?v=[\w-]+")
_index_cache: tuple[tuple[float, ...], str] | None = None


def _admin_index_html() -> str:
    """index.html with ?v= on admin-ui.js/.css taken from the built files themselves.

    A hand-kept number was easy to forget on a rebuild: browsers then kept the old admin-ui.js, which asks for
    chunk files the new build no longer has, and the admin opened as a white screen."""
    global _index_cache
    files = [ADMIN_DIR / "index.html", ADMIN_DIR / "ui" / "admin-ui.js", ADMIN_DIR / "ui" / "admin-ui.css"]
    stamp = tuple(f.stat().st_mtime if f.exists() else 0.0 for f in files)
    if _index_cache and _index_cache[0] == stamp:
        return _index_cache[1]

    def version(match: re.Match[str]) -> str:
        f = ADMIN_DIR / "ui" / match.group(1).rsplit("/", 1)[1]
        digest = hashlib.sha1(f.read_bytes()).hexdigest()[:10] if f.exists() else "0"
        return f"{match.group(1)}?v={digest}"

    html = _ASSET_VERSION_RE.sub(version, files[0].read_text(encoding="utf-8"))
    _index_cache = (stamp, html)
    return html


async def admin_index(_request: web.Request) -> web.Response:
    return web.Response(text=_admin_index_html(), content_type="text/html", charset="utf-8", headers=_NO_STORE)


async def api_admin_build(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "build": "123"})


async def api_login(request: web.Request) -> web.Response:
    settings = get_settings()
    if not settings.admin_password:
        return web.json_response({"ok": False, "error": "Задайте ADMIN_PASSWORD в .env"}, status=503)
    ip = _login_ip(request)
    wait = _login_wait(ip, time.time())
    if wait:
        return web.json_response(
            {"ok": False, "error": f"Слишком много попыток. Попробуйте через {max(1, round(wait / 60))} мин."},
            status=429, headers={"Retry-After": str(wait)},
        )
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    password = str((body or {}).get("password") or "") if isinstance(body, dict) else ""
    given = hashlib.sha256(password.encode("utf-8")).digest()
    expected = hashlib.sha256(settings.admin_password.encode("utf-8")).digest()
    if not hmac.compare_digest(given, expected):
        _login_failed(ip, time.time())
        logger.warning("Админка: неверный пароль с %s", ip)
        await asyncio.sleep(1)
        return web.json_response({"ok": False, "error": "Неверный пароль"}, status=403)
    _login_fails.pop(ip, None)
    resp = web.json_response({"ok": True, "brand": settings.brand_name})
    resp.set_cookie(
        COOKIE,
        _make_token(),
        max_age=COOKIE_TTL,
        httponly=True,
        samesite="Lax",
        path="/",
        secure=settings.webapp_public_url.startswith("https://"),
    )
    return resp


async def api_logout(request: web.Request) -> web.Response:
    global _sessions_from
    if _authed(request):
        # Every device signed in with the password is signed out, a stolen cookie included.
        _sessions_from = int(time.time()) + 1
        await db.set_kv(SESSIONS_FROM_KEY, str(_sessions_from))
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


async def api_session(request: web.Request) -> web.Response:
    if not _authed(request):
        return web.json_response({"ok": False, "auth": False}, status=401)
    settings = get_settings()
    return web.json_response({"ok": True, "auth": True, "brand": settings.brand_name})


async def api_winback_statistics(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        data = await db.admin_winback_statistics(int(request.query.get("days", "30")), int(request.query.get("page", "1")))
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректный период или страница"}, status=400)
    return web.json_response({"ok": True, **data})


async def api_statistics(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        data = await db.admin_statistics(int(request.query.get("days", "30")))
        data["invitation_card"] = await db.invitation_card_statistics(int(request.query.get("days", "30")))
        data["blocks"] = await db.admin_block_report(int(request.query.get("days", "30")))
    except ValueError:
        return web.json_response({"ok": False, "error": "Выберите период: 7, 30, 90 или 365 дней"}, status=400)
    return web.json_response({"ok": True, **data})


async def api_churn(request: web.Request) -> web.Response:
    """«Почему уходят»: the funnel of one registration period, and one reason for everyone who stopped."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import churn
    try:
        data = await churn.overview(int(request.query.get("days", "30")), str(request.query.get("source") or "all"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **data})


def _iso_json(o) -> str:
    def default(v):
        if isinstance(v, datetime):
            return (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat()
        if isinstance(v, date):
            return v.isoformat()
        return str(v)
    return json.dumps(o, default=default, ensure_ascii=False)


async def api_revenue_metrics(request: web.Request) -> web.Response:
    """Finance «Метрики»: MRR, ARPPU, LTV, churn and payer cohorts for all money or one currency."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import revenue
    try:
        data = await revenue.overview(str(request.query.get("currency") or "all"), str(request.query.get("grain") or "month"),
                                      str(request.query.get("basis") or "gross"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **data}, dumps=_iso_json)


async def api_user_one(request: web.Request) -> web.Response:
    """One client for the client page: the same fields as the list, plus the counts and links the page shows."""
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    items, _ = await db.admin_list_users("", 1, 0, {"ids": [telegram_id]})
    if not items:
        return web.json_response({"ok": False, "error": "Клиент не найден"}, status=404)
    from app.keyboards import invite_url
    pool = db._pool_req()
    user = items[0]
    user["activity_count"] = int(await pool.fetchval(
        "SELECT (SELECT COUNT(*) FROM activity_log WHERE telegram_id = $1 OR target_id = $1)"
        " + (SELECT COUNT(*) FROM user_events WHERE telegram_id = $1 AND kind <> 'bot_buy')", telegram_id) or 0)
    ref = await pool.fetchrow("SELECT telegram_id, username, first_name FROM users WHERE telegram_id = $1",
                              user.get("referred_by")) if user.get("referred_by") else None
    user["referrer"] = dict(ref) if ref else None
    user["ref_link"] = invite_url(telegram_id)
    user["autopay_status"] = await pool.fetchval(
        "SELECT status FROM autopay WHERE telegram_id = $1 ORDER BY updated_at DESC NULLS LAST LIMIT 1", telegram_id)
    return web.json_response({"ok": True, "user": user}, dumps=_iso_json)


_avatars: dict[int, tuple[float, bytes | None]] = {}
_avatar_gate = asyncio.Semaphore(4)
AVATAR_TTL = 12 * 60 * 60


async def api_user_avatar(request: web.Request) -> web.StreamResponse:
    """The client's Telegram profile photo, small, cached for 12 hours; 404 when there is none or it is hidden."""
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    now = time.monotonic()
    cached = _avatars.get(telegram_id)
    if not cached or now - cached[0] > AVATAR_TTL:
        data: bytes | None = None
        bot = request.app.get("bot")
        if bot is not None and hasattr(bot, "get_user_profile_photos"):
            async with _avatar_gate:
                try:
                    photos = await bot.get_user_profile_photos(telegram_id, limit=1)
                    if photos.photos:
                        sizes = sorted(photos.photos[0], key=lambda x: x.width)
                        size = next((x for x in sizes if x.width >= 160), sizes[-1])
                        file = await bot.get_file(size.file_id)
                        buf = await bot.download_file(file.file_path)
                        data = buf.read() if buf else None
                except Exception:
                    logger.debug("Аватар %s не получен", telegram_id, exc_info=True)
        if len(_avatars) > 3000:
            _avatars.clear()
        _avatars[telegram_id] = cached = (now, data)
    if not cached[1]:
        return web.Response(status=404, headers={"Cache-Control": "private, max-age=3600"})
    return web.Response(body=cached[1], content_type="image/jpeg", headers={"Cache-Control": "private, max-age=43200"})


async def api_activity(request: web.Request) -> web.Response:
    """«Логи активности»: the bot, the cabinet, payments, support and admin actions, newest first."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import activity
    q = request.query
    try:
        data = await activity.listing(str(q.get("user") or ""), str(q.get("group") or ""), str(q.get("kind") or ""),
                                      str(q.get("from") or ""), str(q.get("to") or ""), int(q.get("page") or 1),
                                      int(q.get("limit") or 50), str(q.get("order") or "desc"))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **data}, dumps=_iso_json)


async def api_dashboard(request: web.Request) -> web.Response:
    """«Дашборд»: people by access, and the money for a period by day, week, month or year."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import dashboard
    q = request.query
    try:
        data = await dashboard.overview(str(q.get("range") or "14d"), str(q.get("grain") or "day"),
                                        str(q.get("from") or ""), str(q.get("to") or ""))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **data}, dumps=_iso_json)


async def api_cispay_fees(request: web.Request) -> web.Response:
    """The percent CISPay itself states for each of its methods, to fill «Комиссии платёжных систем»."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import fees
    from app.cispay import CISPayClient, CISPayError
    if not get_settings().cispay_configured:
        return web.json_response({"ok": False, "error": "CISPay не настроен"}, status=400)
    client = CISPayClient()
    try:
        rates = fees.from_cispay(await client.capabilities())
    except CISPayError as exc:
        return web.json_response({"ok": False, "error": f"CISPay не ответил: {exc}"}, status=502)
    finally:
        await client.aclose()
    if not rates:
        return web.json_response({"ok": False, "error": "CISPay не прислал ставки"}, status=502)
    return web.json_response({"ok": True, "rates": rates})


async def api_leads(request: web.Request) -> web.Response:
    """«Лиды»: purchase intent of non-payers and renewal risk of payers, each with its signals."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import leads
    return web.json_response({"ok": True, **await leads.overview()}, dumps=_iso_json)


async def api_user_timeline(request: web.Request) -> web.Response:
    """«История» in the client card: every known event, newest first, and the person's score."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import leads, timeline
    telegram_id = int(request.match_info["telegram_id"])
    try:
        data = await timeline.events(telegram_id)
    except LookupError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=404)
    return web.json_response({"ok": True, **data, "score": await leads.for_user(telegram_id)}, dumps=_iso_json)


async def api_revenue_forecast(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app.revenue_forecast import report
    return web.json_response({'ok': True, **await report()})


async def api_finance(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app.finance import overview
    try:
        result = await overview(int(request.query.get('days','30')), int(request.query.get('page','1')),
                                int(request.query.get('horizon','3')), int(request.query.get('due_page','1')))
    except ValueError:
        return web.json_response({'ok': False, 'error': 'Некорректный период или страница'}, status=400)
    return web.json_response({'ok': True, **result})


async def api_stats(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    settings = get_settings()
    raw = await db.admin_stats()
    topups = await db.admin_topup_summary()
    revenue = float(topups.get("amount_rub") or 0)
    if not revenue:
        for code, count in (raw.get("plans") or {}).items():
            plan = settings.plan_by_code(code) or settings.plans.get(code)
            if plan:
                revenue += float(plan["rub"]) * int(count)
    return web.json_response(
        {
            "ok": True,
            **raw,
            "topups": topups,
            "revenue_rub": round(revenue, 2),
            "jobs": {
                "billing": await db.get_job_report("billing"),
                "panel_sync": await db.get_job_report("panel_sync"),
            },
        }
    )


async def api_badges(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    return web.json_response({"ok": True, **await db.admin_badges()})


def _query_extra(request: web.Request, *keys: str) -> dict:
    out: dict[str, str] = {}
    for key in keys:
        val = str(request.query.get(key) or "").strip()
        if val:
            out[key] = val
    return out


async def api_users(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 30)))
    extra = _query_extra(
        request,
        "funnel_step", "funnel_from", "funnel_to",
        "status",
        "trial",
        "devices",
        "online",
        "sort",
        "traffic_min",
        "traffic_max",
        "bal_sign",
        "bal_min",
        "bal_max",
        "from",
        "to",
        "paid",
        "access",
        "invited_by",
    )
    reason = str(request.query.get("churn") or "")
    if reason:
        # «Почему уходят» → the people with this reason in that period (app/churn.py).
        from app import churn
        try:
            extra["ids"] = await churn.ids_for(reason, int(request.query.get("churn_days") or 30),
                                               str(request.query.get("churn_source") or "all"))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
    lead = str(request.query.get("lead") or "")
    if lead:
        # «Лиды» → the people of one group (hot / warm / cold, high / mid / low risk; app/leads.py).
        from app import leads
        try:
            ids = await leads.ids_for(lead)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        extra["ids"] = [i for i in ids if i in set(extra["ids"])] if extra.get("ids") is not None else ids
    try:
        items, total = await db.admin_list_users(q, limit, (page - 1) * limit, extra)
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректный период"}, status=400)
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit})


def _iso_value(value) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _device_base(item: dict) -> dict:
    return {
        "id": item.get("id"),
        "title": item.get("title") or "Устройство",
        "platform": item.get("platform") or "",
        "status": str(item.get("panel_status") or item.get("status") or ""),
        "last_online_at": _iso_value(item.get("last_online_at")),
        "first_connected_at": None,
        "used_traffic_bytes": item.get("used_traffic_bytes"),
        "lifetime_traffic_bytes": item.get("lifetime_traffic_bytes"),
        "user_agent": "",
        "sub_last_opened_at": None,
        "node": None,
        "sessions": [],
    }


async def _enrich_device_network(rw: RemnawaveClient, item: dict) -> dict:
    out = _device_base(item)
    remnawave_id = item.get("remnawave_id")
    try:
        panel_id = int(remnawave_id) if remnawave_id is not None else None
    except (TypeError, ValueError):
        panel_id = None
    uuid = str(item.get("remnawave_uuid") or "").strip() or None
    try:
        extra = await fetch_device_network(rw, remnawave_id=panel_id, uuid=uuid)
    except Exception:
        logger.exception("device network telegram=%s device=%s", item.get("telegram_id"), item.get("id"))
        return out
    panel = extra.get("panel") if isinstance(extra.get("panel"), dict) else None
    if panel:
        online = panel_online_at(panel)
        first = panel_first_connected_at(panel)
        used = panel_used_traffic_bytes(panel)
        life = panel_lifetime_traffic_bytes(panel)
        shown = panel_display_traffic_bytes(panel)
        status = str(panel.get("status") or "").strip()
        if online:
            out["last_online_at"] = online.isoformat()
        if first:
            out["first_connected_at"] = first.isoformat()
        if shown is not None:
            out["used_traffic_bytes"] = shown
        elif used is not None:
            out["used_traffic_bytes"] = used
        if life is not None:
            out["lifetime_traffic_bytes"] = life
        elif shown is not None:
            out["lifetime_traffic_bytes"] = shown
        if status:
            out["status"] = status
        out["user_agent"] = panel_user_agent(panel)
        opened = panel_sub_opened_at(panel)
        if opened:
            out["sub_last_opened_at"] = opened.isoformat()
    node = extra.get("node")
    if isinstance(node, dict):
        out["node"] = node
    sessions = extra.get("hwid")
    if isinstance(sessions, list):
        out["sessions"] = sessions
    return out


async def api_user_devices(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        telegram_id = int(request.match_info["telegram_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    local = await db.get_user(telegram_id)
    if not local:
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    rows = await db.list_devices(telegram_id)
    if not rows and local.get("remnawave_id"):
        rows = [
            {
                "id": None,
                "title": "Подписка",
                "platform": "",
                "panel_status": str(local.get("panel_status") or ""),
                "last_online_at": None,
                "used_traffic_bytes": local.get("used_traffic_bytes"),
                "lifetime_traffic_bytes": local.get("lifetime_traffic_bytes"),
                "remnawave_id": local.get("remnawave_id"),
                "remnawave_uuid": local.get("remnawave_uuid"),
                "telegram_id": telegram_id,
            }
        ]
    rw: RemnawaveClient = request.app["rw"]
    sem = asyncio.Semaphore(4)

    async def one(row: dict) -> dict:
        async with sem:
            return await _enrich_device_network(rw, row)

    items = list(await asyncio.gather(*(one(row) for row in rows))) if rows else []
    try:
        ips = await db.device_ip_history([int(x["id"]) for x in items if x.get("id")])
    except Exception:
        logger.exception("IP устройств не загрузились для %s", telegram_id)
        ips = {}
    from app import ip_isp
    for item in items:
        if item.get("id"):
            item["ips"] = [{**v, "isp": ip_isp.text(ip_isp.lookup(v["ip"]))} for v in ips.get(int(item["id"]), [])]
    return web.json_response({"ok": True, "items": items})


async def api_device_reissue(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        telegram_id = int(request.match_info["telegram_id"])
        device_id = int(request.match_info["device_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)
    item = await db.get_device(telegram_id, device_id)
    if not item or not item.get("remnawave_id"):
        return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)
    rw = request.app["rw"]
    try:
        panel = await rw.get_user_by_id(int(item["remnawave_id"]))
        if not panel:
            return web.json_response({"ok": False, "error": "Устройство не найдено в панели"}, status=404)
        updated = await rw.revoke_subscription(panel)
    except RemnawaveError:
        return web.json_response({"ok": False, "error": "Не удалось перевыпустить ссылку в панели"}, status=502)
    warning = ""
    try:
        await db.save_device_subscription(int(item["remnawave_id"]), updated)
    except Exception:
        logger.exception("Cannot save reissued device telegram=%s device=%s", telegram_id, device_id)
        warning = "Ссылка уже перевыпущена в панели, но не сохранена в базе. Проверьте логи bot; повторный перевыпуск не нужен."
    url = str(updated.get("subscriptionUrl") or "")
    title = str(item.get("title") or "Устройство")
    if not url:
        return web.json_response({"ok": True, "notified": False, "error": "Панель перевыпустила ссылку, но не вернула новый адрес. Проверьте устройство в панели."})
    body = (
        "🔑 <b>Поддержка перевыпустила вашу ссылку</b>\n\n"
        f"Устройство: {escape(title)}\n\n"
        f"Новая ссылка для подключения:\n<code>{escape(url)}</code>\n\n"
        "Старая ссылка больше не действует. Замените подписку в VPN-приложении новой ссылкой и подключитесь снова."
    )
    extra = {"device_id": device_id}
    error = ""
    try:
        await request.app["bot"].send_message(
            telegram_id, body, parse_mode="HTML", reply_markup=cabinet_keyboard(),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception as exc:
        error = telegram_fail_reason(exc)
        extra = fail_extra(exc, extra)
    try:
        await db.log_bot_message(
            kind="device_reissued", source="manual", telegram_id=telegram_id,
            title="Поддержка перевыпустила ссылку", body=body,
            status="failed" if error else "sent", extra=extra,
        )
    except Exception:
        logger.exception("Cannot log device reissue notification telegram=%s device=%s", telegram_id, device_id)
    return web.json_response({"ok": True, "notified": not bool(error), "error": error, "warning": warning})


async def api_referrals(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 30)))
    items, total = await db.admin_list_referrals(
        q, limit, (page - 1) * limit, _query_extra(request, "reward", "from", "to")
    )
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit})


def _ad_public(row: dict) -> dict:
    settings = get_settings()
    slug = str(row.get("slug") or "")
    # Typed by hand wins; otherwise what Telegram Ads spent on the ads promoting this link.
    manual = row.get("spend_rub")
    spend = manual if manual is not None else row.get("tg_spent_rub")
    tg_views, tg_clicks = int(row.get("tg_views") or 0), int(row.get("tg_clicks") or 0)
    return {
        "id": int(row["id"]),
        "slug": slug,
        "kind": row.get("kind") or "manual",
        "title": row.get("title") or "",
        "url": f"https://t.me/{settings.bot_username}?start=ad_{slug}",
        "partner": row.get("partner_title") or "",
        "clicks": int(row.get("clicks") or 0),
        "users": int(row.get("users") or 0),
        "trial": int(row.get("trial") or 0),
        "paid": int(row.get("paid") or 0),
        "connected": int(row.get("connected") or 0),
        "active": int(row.get("active") or 0),
        "paying_active": int(row.get("paying_active") or 0),
        "matured": int(row.get("matured") or 0),
        "retained": int(row.get("retained") or 0),
        "retained_pct": round(int(row["retained"]) * 100 / int(row["matured"])) if row.get("matured") else None,
        # Payback: what the placement cost against what its people paid.
        "spend_rub": spend,
        "spend_manual": manual,
        "spend_auto": manual is None and spend is not None,
        "tg": {"ads": int(row.get("tg_ads") or 0), "views": tg_views, "clicks": tg_clicks,
               "ctr": round(tg_clicks * 100 / tg_views, 2) if tg_views else None,
               "spent": row.get("tg_spent"), "currency": row.get("tg_currency")} if row.get("tg_ads") else None,
        "revenue": int(row.get("revenue") or 0),
        "payer_cost": round(int(spend) / int(row["paid"])) if spend and row.get("paid") else None,
        "user_cost": round(int(spend) / int(row["users"])) if spend and row.get("users") else None,
        "live_payer_cost": round(int(spend) / int(row["paying_active"])) if spend and row.get("paying_active") else None,
        # LTV so far: everything the link's people have paid, per person and per paying person.
        "ltv": round(int(row.get("revenue") or 0) / int(row["users"])) if row.get("users") else None,
        "payer_ltv": round(int(row.get("revenue") or 0) / int(row["paid"])) if row.get("paid") else None,
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "archived": bool(row.get("archived_at")),
    }


def _promo_public(row: dict) -> dict:
    max_uses = row.get("max_uses")
    used = int(row.get("used_count") or 0)
    return {
        "id": int(row["id"]),
        "code": row.get("code") or "",
        "recipient_telegram_id": row.get("recipient_telegram_id"),
        "days": int(row.get("days") or 0),
        "max_uses": int(max_uses) if max_uses is not None else None,
        "used_count": used,
        "remaining": (int(max_uses) - used) if max_uses is not None else None,
        "enabled": bool(row.get("enabled")),
        "expires_at": row["expires_at"].isoformat() if row.get("expires_at") else None,
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "archived": bool(row.get("archived_at")),
    }


def _parse_promo_expires(raw) -> object:
    text = str(raw or "").strip()
    if not text:
        return None
    from datetime import datetime, timezone

    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("Неверная дата срока") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


async def api_ad_links(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    if request.method == "GET":
        archived = str(request.query.get("archived") or "") in {"1", "true", "yes"}
        items = [
            _ad_public(r)
            for r in await db.list_ad_links(include_archived=archived, kind="manual")
        ]
        return web.json_response({"ok": True, "items": items})
    try:
        body = await request.json()
    except Exception:
        body = {}
    title = str(body.get("title") or "").strip()
    if not title and body.get("autogen"):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        try:
            now = datetime.now(ZoneInfo("Europe/Moscow"))
        except Exception:
            from datetime import timezone

            now = datetime.now(timezone.utc)
        title = f"Реклама {now.strftime('%d.%m %H:%M')}"
    try:
        row = await db.create_ad_link(title, str(body.get("slug") or ""), kind="manual")
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    item = _ad_public({**row, "users": 0, "trial": 0, "paid": 0, "clicks": int(row.get("clicks") or 0)})
    return web.json_response({"ok": True, "item": item})


async def api_ad_link_spend(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        link_id = int(request.match_info["link_id"])
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Ссылка не найдена"}, status=404)
    raw = str(body.get("spend_rub") if body.get("spend_rub") is not None else "").strip().replace(" ", "")
    if raw and (not raw.isdigit() or int(raw) > 100_000_000):
        return web.json_response({"ok": False, "error": "Расход — целое число рублей"}, status=400)
    if not await db.set_ad_link_spend(link_id, int(raw) if raw else None):
        return web.json_response({"ok": False, "error": "Ссылка не найдена"}, status=404)
    return web.json_response({"ok": True})


async def api_ad_link_archive(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        link_id = int(request.match_info["link_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Ссылка не найдена"}, status=404)
    if not await db.archive_ad_link(link_id):
        return web.json_response({"ok": False, "error": "Ссылка уже скрыта или не найдена"}, status=404)
    return web.json_response({"ok": True})


def _partner_public(request: web.Request, row: dict) -> dict:
    settings = get_settings()
    base = (settings.webapp_public_url or "").rstrip("/") or str(request.url.origin()).rstrip("/")
    return {
        "id": int(row["id"]),
        "title": row.get("title") or "",
        "url": f"{base}/partner/{row['token']}",
        "links": int(row.get("links") or 0),
        "clicks": int(row.get("clicks") or 0),
        "users": int(row.get("users") or 0),
        "revoked": bool(row.get("revoked_at")),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
    }


async def api_partners(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import partners

    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            row = await partners.create_partner(body.get("title") if isinstance(body, dict) else "")
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "item": _partner_public(request, row)})
    items = [_partner_public(request, r) for r in await partners.list_partners()]
    return web.json_response({"ok": True, "items": items})


async def api_partner_revoke(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import partners

    try:
        partner_id = int(request.match_info["partner_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Рекламодатель не найден"}, status=404)
    if not await partners.revoke_partner(partner_id):
        return web.json_response({"ok": False, "error": "Доступ уже отключён"}, status=404)
    return web.json_response({"ok": True})


async def api_story_stats(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    settings = get_settings()
    data = await db.story_share_stats()
    summary = data.get("summary") or {}
    items = []
    for row in data.get("items") or []:
        slug = str(row.get("slug") or "")
        status = "none"
        if row.get("story_rewarded_at"):
            status = "rewarded"
        elif row.get("story_pending_at"):
            status = "pending"
        items.append(
            {
                "telegram_id": int(row["telegram_id"]),
                "username": row.get("username"),
                "first_name": row.get("first_name"),
                "status": status,
                "story_pending_at": row["story_pending_at"].isoformat() if row.get("story_pending_at") else None,
                "story_rewarded_at": row["story_rewarded_at"].isoformat() if row.get("story_rewarded_at") else None,
                "slug": slug,
                "url": (
                    f"https://t.me/{settings.bot_username}?start=ad_{slug}" if slug else None
                ),
                "clicks": int(row.get("clicks") or 0),
                "users": int(row.get("users") or 0),
                "trial": int(row.get("trial") or 0),
                "paid": int(row.get("paid") or 0),
            }
        )
    return web.json_response(
        {
            "ok": True,
            "summary": {
                "shared": int(summary.get("shared") or 0),
                "pending": int(summary.get("pending") or 0),
                "rewarded": int(summary.get("rewarded") or 0),
                "clicks": int(summary.get("clicks") or 0),
                "users": int(summary.get("users") or 0),
                "trial": int(summary.get("trial") or 0),
                "paid": int(summary.get("paid") or 0),
            },
            "items": items,
        }
    )


async def api_promo_codes(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    if request.method == "GET":
        archived = str(request.query.get("archived") or "") in {"1", "true", "yes"}
        items = [_promo_public(r) for r in await db.list_promo_codes(include_archived=archived)]
        return web.json_response({"ok": True, "items": items})
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        expires = _parse_promo_expires(body.get("expires_at"))
        max_uses = body.get("max_uses")
        if max_uses in ("", None):
            max_uses = None
        else:
            max_uses = int(max_uses)
        row = await db.create_promo_code(
            code=str(body.get("code") or ""),
            days=int(body.get("days") or 0),
            max_uses=max_uses,
            expires_at=expires,
            enabled=bool(body.get("enabled", True)),
        )
    except (TypeError, ValueError) as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, "item": _promo_public(row)})


async def api_promo_code_update(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        promo_id = int(request.match_info["promo_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Промокод не найден"}, status=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    kwargs: dict = {}
    if "days" in body:
        try:
            kwargs["days"] = int(body.get("days"))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "Неверные дни"}, status=400)
    if "max_uses" in body:
        raw = body.get("max_uses")
        if raw in ("", None):
            kwargs["max_uses"] = None
        else:
            try:
                kwargs["max_uses"] = int(raw)
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "Неверный лимит"}, status=400)
    if "expires_at" in body:
        try:
            kwargs["expires_at"] = _parse_promo_expires(body.get("expires_at"))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if "enabled" in body:
        kwargs["enabled"] = bool(body.get("enabled"))
    try:
        row = await db.update_promo_code(promo_id, **kwargs)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if not row:
        return web.json_response({"ok": False, "error": "Промокод не найден"}, status=404)
    return web.json_response({"ok": True, "item": _promo_public(row)})


async def api_promo_code_archive(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        promo_id = int(request.match_info["promo_id"])
    except (KeyError, TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Промокод не найден"}, status=404)
    if not await db.archive_promo_code(promo_id):
        return web.json_response({"ok": False, "error": "Промокод уже скрыт или не найден"}, status=404)
    return web.json_response({"ok": True})


async def api_payouts(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 30)))
    items, total = await db.admin_list_payouts(
        q, limit, (page - 1) * limit, _query_extra(request, "status")
    )
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit})


async def api_payout_resolve(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    payout_id = int(request.match_info["payout_id"])
    body = await request.json()
    action = str(body.get("action") or "").strip()
    if action not in {"paid", "rejected"}:
        return web.json_response({"ok": False, "error": "Нужно paid или rejected"}, status=400)
    from app.payouts import finish_referral_payout

    bot: Bot = request.app["bot"]
    result = await finish_referral_payout(bot, payout_id, action, None)
    if result not in {"Выплачено", "Отказано"}:
        return web.json_response({"ok": False, "error": result}, status=400)
    return web.json_response({"ok": True, "result": result})


async def api_orders(request: web.Request) -> web.Response:
    """«Финансы → Платежи»: CISPay, RollyPay, Stars and TON invoices and payments, paid or not."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import payments_admin
    g = request.query.get
    try:
        data = await payments_admin.listing(
            str(g("q") or ""), str(g("status") or ""), str(g("provider") or ""), str(g("user") or ""),
            str(g("from") or ""), str(g("to") or ""), str(g("sort") or "date_desc"),
            max(1, int(g("page") or 1)), min(100, max(1, int(g("limit") or 30))))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **data}, dumps=_iso_json)


async def api_order_one(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import payments_admin
    item = await payments_admin.one(request.match_info["key"])
    if not item:
        return web.json_response({"ok": False, "error": "Платёж не найден"}, status=404)
    return web.json_response({"ok": True, "item": item}, dumps=_iso_json)


async def api_user_messages(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        telegram_id = int(request.match_info["telegram_id"])
        page = max(1, int(request.query.get("page", "1")))
    except (ValueError, KeyError):
        return web.json_response({"ok": False, "error": "Некорректный пользователь или страница"}, status=400)
    extra = {"telegram_id": telegram_id, **_query_extra(request, "source", "status")}
    items, total = await db.admin_list_messages("", 20, (page - 1) * 20, extra)
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": 20})


async def api_messages(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 40)))
    items, total = await db.admin_list_messages(
        q,
        limit,
        (page - 1) * limit,
        _query_extra(request, "channel", "source", "kind", "from", "to"),
    )
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit})


MSG_RETRY_MAX = 80
_MSG_RETRY_SKIP = {"maintenance_hit", "nudge_payment", "nudge_story"}


async def _retry_markup_base(kind: str, telegram_id: int, extra: dict | None):
    extra = extra if isinstance(extra, dict) else {}
    settings = get_settings()
    if kind == "broadcast":
        tpl = str(extra.get("template") or "")
        if tpl == "invite":
            return share_keyboard(settings.bot_username, telegram_id)
        if tpl == "unused":
            return cabinet_keyboard()
        return None
    if kind == "nudge_payment":
        return payment_nudge_keyboard()
    if kind.startswith("referral_"):
        return with_referral_share(telegram_id, cabinet_keyboard())
    if kind == "nudge_invite":
        return share_keyboard(settings.bot_username, telegram_id)
    if kind == "nudge_trial":
        user = await db.get_user(telegram_id)
        already = bool(user and user.get("trial_used"))
        return onboarding_keyboard(gift=not already)
    if kind == "nudge_story":
        return story_nudge_keyboard()
    if kind == "first_device_thanks":
        return onboarding_keyboard(has_device=True)
    if kind == "nudge_device":
        return onboarding_keyboard(has_device=True)
    if kind == "nudge_legal":
        return legal_keyboard()
    if kind in {"low_balance", "nudge_first_online", "nudge_trial_end"}:
        return payment_nudge_keyboard(label="Пополнить баланс")
    if kind == "nudge_idle":
        if extra.get("segment") == "topup":
            return payment_nudge_keyboard(label="Пополнить баланс")
        user = await db.get_user(telegram_id)
        return onboarding_keyboard(gift=extra.get("segment") == "setup" and not (user or {}).get("trial_used"), has_device=True)
    if kind in {"nudge_info", "welcome_intro"}:
        return cabinet_keyboard()
    return None


async def _retry_markup(kind: str, telegram_id: int, extra: dict | None):
    from app.funnel_ui import funnel_keyboard
    return funnel_keyboard(await _retry_markup_base(kind, telegram_id, extra))


async def retry_logged_message(bot: Bot, row: dict) -> tuple[bool, str]:
    kind = str(row.get("kind") or "")
    telegram_id = row.get("telegram_id")
    if kind == "nudge_winback":
        return False, "Промокоды на возвращение больше не отправляются"
    if row.get("source") == "campaign":
        return False, "Сообщения прошлых акций повторно не отправляются"
    if kind in _MSG_RETRY_SKIP:
        return False, "Это входящее обращение, его нельзя отправить"
    if not telegram_id:
        return False, "Нет получателя"
    telegram_id = int(telegram_id)
    if not await db.notification_allowed(telegram_id, kind):
        return False, "Пользователь включил режим тишины"
    if await db.user_is_blocked(telegram_id):
        return False, "Пользователь заблокирован в магазине"
    extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
    if extra.get("template") == "update":
        return False, "Отправка анонсов отключена"
    origin = "manual"
    referral_invite = kind == "nudge_invite" or (kind == "broadcast" and extra.get("template") == "invite")
    if referral_invite and not get_settings().referral_program_enabled:
        return False, "Реферальная программа приостановлена: приглашение с обещанием награды не отправлено"
    if kind == "cabinet_link":
        from app.balance import send_cabinet_link_to

        try:
            ok = await send_cabinet_link_to(bot, telegram_id, force=True, source="manual")
        except ValueError as exc:
            return False, str(exc)
        return (True, "") if ok else (False, "Не удалось отправить ссылку")
    body = str(row.get("body") or "").strip()
    if kind == "nudge_invite":
        from app.nudge import invite_nudge_text
        body = invite_nudge_text(telegram_id, row.get("first_name"))
    elif referral_invite:
        body = _broadcast_payload("invite", "", telegram_id, row.get("first_name"), get_settings())[0]
    if not body:
        return False, "Пустой текст"
    from app.funnel_ui import funnel_body
    body = funnel_body(body)
    markup = await _retry_markup(kind, telegram_id, extra)
    title = str(row.get("title") or "")[:160]
    log_extra = {"retry_of": int(row["id"])}
    if extra.get("template"):
        log_extra["template"] = extra.get("template")
    if extra.get("step") is not None:
        log_extra["step"] = extra.get("step")
    slot = None
    if db.is_marketing_message(kind):
        slot = await db.reserve_optional_message(telegram_id, kind)
        if slot is None:
            return False, "Отправка отложена: лимит сообщений, незавершённая оплата или обращение в поддержку"
    try:
        await _deliver_broadcast(bot, telegram_id, body, markup)
    except Exception as exc:
        if slot is not None:
            await db.finish_optional_message(slot, False)
        await db.log_bot_message(
            kind=kind,
            source=origin,
            telegram_id=telegram_id,
            username=row.get("username"),
            first_name=row.get("first_name"),
            title=title,
            body=body,
            status="failed",
            extra=fail_extra(exc, log_extra),
        )
        return False, telegram_fail_reason(exc)
    if slot is not None:
        await db.finish_optional_message(slot, True)
    await db.log_bot_message(
        kind=kind,
        source=origin,
        telegram_id=telegram_id,
        username=row.get("username"),
        first_name=row.get("first_name"),
        title=title,
        body=body,
        status="sent",
        extra=log_extra,
    )
    return True, ""


async def api_message_retry(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        row = await db.get_message_log(int(request.match_info["msg_id"]))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Запись не найдена"}, status=404)
    if not row:
        return web.json_response({"ok": False, "error": "Запись не найдена"}, status=404)
    if str(row.get("status") or "") != "failed":
        return web.json_response({"ok": False, "error": "Повторить можно только ошибку"}, status=400)
    ok, err = await retry_logged_message(request.app["bot"], row)
    if not ok:
        return web.json_response({"ok": False, "error": err or "Не удалось отправить"}, status=502)
    return web.json_response({"ok": True})


async def api_messages_retry_failed(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    extra = _query_extra(request, "channel", "source", "kind", "from", "to")
    items, total = await db.admin_list_failed_messages(q, MSG_RETRY_MAX, extra)
    if not items:
        return web.json_response({"ok": False, "error": "Ошибок по фильтру нет"}, status=400)
    sent = 0
    failed = 0
    last_error = ""
    bot: Bot = request.app["bot"]
    for row in items:
        ok, err = await retry_logged_message(bot, row)
        if ok:
            sent += 1
        else:
            failed += 1
            last_error = err or last_error
        await asyncio.sleep(0.035)
    return web.json_response(
        {
            "ok": True,
            "sent": sent,
            "failed": failed,
            "tried": len(items),
            "total": total,
            "capped": total > len(items),
            "error": last_error or None,
        }
    )


async def api_tickets(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 40)))
    items, total = await db.admin_list_tickets(
        q,
        limit,
        (page - 1) * limit,
        _query_extra(request, "status", "from", "to"),
    )
    counts = await db.admin_ticket_counts()
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit, "counts": counts})


async def api_ticket_client(request: web.Request) -> web.Response:
    """Everything support needs next to a dialog: balance, how long it lasts, devices, last payments, past dialogs."""
    denied = _need_auth(request)
    if denied:
        return denied
    ticket = await db.get_ticket(int(request.match_info["ticket_id"]))
    if not ticket:
        return web.json_response({"ok": False, "error": "Тикет не найден"}, status=404)
    telegram_id = int(ticket["telegram_id"])
    local = await db.get_user(telegram_id) or {}
    raw = await db.list_devices(telegram_id)
    from app.web import balance_runway

    balance = int(local.get("balance_rub") or 0)
    days, hours = balance_runway(local, raw, balance)
    devices = [
        db._jsonable({k: d.get(k) for k in ("id", "title", "platform", "app", "kind", "status", "panel_status", "last_online_at")})
        for d in raw
    ]
    orders, _ = await db.admin_list_orders(str(telegram_id), 10, 0, {"status": "granted"})
    payments = [
        {"amount_rub": o.get("amount_rub"), "provider": o.get("provider") or o.get("method") or "", "created_at": o.get("granted_at") or o.get("created_at")}
        for o in orders if int(o.get("telegram_id") or 0) == telegram_id
    ][:3]
    return web.json_response({
        "ok": True,
        "user": {
            "telegram_id": telegram_id,
            "first_name": local.get("first_name"),
            "username": local.get("username"),
            "balance_rub": balance,
            "days_left": days,
            "hours_left": hours,
            "blocked": bool(local.get("blocked_at")),
            "created_at": db._jsonable({"x": local.get("created_at")})["x"],
        },
        "devices": devices,
        "payments": payments,
        "history": await db.admin_ticket_history(telegram_id),
    })


async def api_ticket_one(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    ticket_id = int(request.match_info["ticket_id"])
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        return web.json_response({"ok": False, "error": "Тикет не найден"}, status=404)
    from app.tickets import serialize_messages

    await db.mark_ticket_seen(ticket_id)
    messages = serialize_messages(await db.list_ticket_messages(ticket_id), for_admin=True)
    return web.json_response({"ok": True, "ticket": ticket, "messages": messages})


async def api_ticket_act(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    ticket_id = int(request.match_info["ticket_id"])
    from app.tickets import close_ticket, parse_ticket_request, receive_admin_reply, serialize_messages

    text, action, files = await parse_ticket_request(request)
    if action == "typing":
        from app.tickets import set_typing
        set_typing(ticket_id)
        return web.json_response({"ok": True})
    bot: Bot = request.app["bot"]
    try:
        if action == "close":
            ticket = await close_ticket(bot, ticket_id)
            from app import activity
            activity.record_soon("support:close", "Закрыл обращение", actor="admin",
                                 target_id=int(ticket["telegram_id"]), meta={"ticket": ticket_id})
        else:
            from app.tickets import set_typing
            set_typing(ticket_id, False)
            ticket = await receive_admin_reply(bot, ticket_id, text, attachments=files)
    except KeyError:
        return web.json_response({"ok": False, "error": "Тикет не найден"}, status=404)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    messages = serialize_messages(await db.list_ticket_messages(ticket_id), for_admin=True)
    return web.json_response({"ok": True, "ticket": ticket, "messages": messages})


async def api_ticket_file(request: web.Request) -> web.StreamResponse:
    denied = _need_auth(request)
    if denied:
        return denied
    from app.tickets import http_file_response

    try:
        att_id = int(request.match_info["att_id"])
    except (KeyError, ValueError, TypeError):
        return web.json_response({"ok": False, "error": "Файл не найден"}, status=404)
    row = await db.get_ticket_attachment(att_id)
    if not row:
        return web.json_response({"ok": False, "error": "Файл не найден"}, status=404)
    return http_file_response(row)


async def api_billing(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    q = str(request.query.get("q") or "")
    telegram_id = None
    raw_tid = str(request.query.get("telegram_id") or "").strip()
    if raw_tid.isdigit():
        telegram_id = int(raw_tid)
    page = max(1, int(request.query.get("page") or 1))
    limit = min(100, max(1, int(request.query.get("limit") or 40)))
    items, total = await db.admin_list_billing(
        q,
        limit,
        (page - 1) * limit,
        telegram_id,
        _query_extra(request, "kind", "source", "from", "to"),
    )
    return web.json_response({"ok": True, "items": items, "total": total, "page": page, "limit": limit})


async def _notify_credit(bot, telegram_id: int, amount: int) -> None:
    """Tell the client about rubles added from the admin panel: a receipt card, text where widgets don't work."""
    if bot is None or amount <= 0:
        return
    from aiogram.exceptions import TelegramForbiddenError
    from app.keyboards import cabinet_keyboard
    from app.widgets_more import send_admin_credit_widget
    markup = cabinet_keyboard()
    try:
        await send_admin_credit_widget(bot, telegram_id, amount, reply_markup=markup)
        return
    except TelegramForbiddenError:
        return
    except Exception:
        logger.info("Виджет начисления не отправился, шлём текст: %s", telegram_id, exc_info=True)
    try:
        local = await db.get_user(telegram_id) or {}
        await bot.send_message(telegram_id, f"💰 На баланс начислено {amount} ₽. Баланс: {int(local.get('balance_rub') or 0)} ₽.",
                               reply_markup=markup)
    except Exception:
        logger.warning("Сообщение о начислении не доставлено: %s", telegram_id, exc_info=True)


async def api_grant(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    body = await request.json()
    days = int(body.get("days") or 0)
    if days < 1 or days > 3650:
        return web.json_response({"ok": False, "error": "Укажите число от 1 до 3650"}, status=400)
    if not await db.get_user(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    total = await db.add_balance_rub(telegram_id, days)
    await db.log_billing_event(
        telegram_id,
        "admin_grant",
        source="admin",
        amount=days,
        balance_after=total,
        note="Начисление из админки",
    )
    billing = await sync_user_billing(request.app["rw"], telegram_id, request.app.get("bot"))
    await _notify_credit(request.app.get("bot"), telegram_id, days)
    return web.json_response({"ok": True, "balance_rub": total, "billing": billing})


async def api_balance(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    body = await request.json()
    try:
        amount = int(body.get("amount"))
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "error": "Укажите сумму в рублях"}, status=400)
    if amount == 0 or abs(amount) > 1_000_000:
        return web.json_response({"ok": False, "error": "Сумма от -1000000 до 1000000, не ноль"}, status=400)
    if not await db.get_user(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    total = await db.add_balance_rub(telegram_id, amount)
    await db.log_billing_event(
        telegram_id,
        "admin_balance",
        source="admin",
        amount=amount,
        balance_after=total,
        note="Правка баланса в админке",
    )
    billing = await sync_user_billing(request.app["rw"], telegram_id, request.app.get("bot"))
    await _notify_credit(request.app.get("bot"), telegram_id, amount)
    return web.json_response({"ok": True, "balance_rub": total, "billing": billing})


async def _purge_user(rw: RemnawaveClient, telegram_id: int) -> str:
    if telegram_id in get_settings().admin_id_set:
        return "skipped"
    local = await db.get_user(telegram_id)
    if not local:
        return "missing"
    for panel_id in await db.list_panel_ids_for_user(telegram_id):
        try:
            await rw.disable_panel_user(panel_id)
        except RemnawaveError:
            logger.exception("Не удалось отключить панель %s при удалении %s", panel_id, telegram_id)
    if not await db.delete_user(telegram_id):
        return "missing"
    return "ok"


async def _apply_block(
    rw: RemnawaveClient,
    telegram_id: int,
    blocked: bool,
    reason: str | None = None,
    bot: Bot | None = None,
) -> str:
    """Blocking is total: the bot and the cabinet stop answering (block.py), the bot writes nothing to them, every
    device is deleted (panel and here), their own panel key is switched off, and they are removed from the channel."""
    if telegram_id in get_settings().admin_id_set:
        return "skipped"
    if not await db.get_user(telegram_id):
        return "missing"
    if blocked:
        await db.set_user_blocked(telegram_id, True, reason)   # first, so nothing switches back on meanwhile
        for item in await db.list_devices(telegram_id):
            device_id = int(item["id"])
            try:
                if item.get("remnawave_id"):
                    await rw.delete_panel_user(int(item["remnawave_id"]))
            except RemnawaveError:
                logger.exception("Не удалось удалить устройство %s в панели при блоке %s", device_id, telegram_id)
                continue   # it stays here and is switched off below
            if await db.delete_device(telegram_id, device_id):
                await db.log_billing_event(telegram_id, "device_delete", source="admin", device_id=device_id,
                                           device_title=str(item.get("title") or ""), note="Удалено при блокировке")
        for panel_id in await db.list_panel_ids_for_user(telegram_id):
            try:
                await rw.disable_panel_user(panel_id)
            except RemnawaveError:
                logger.exception("Не удалось отключить панель %s при блоке %s", panel_id, telegram_id)
        await _channel_member(bot, telegram_id, banned=True)
    else:
        await db.set_user_blocked(telegram_id, False)
        await db.clear_device_billing(telegram_id)
        await db.clear_device_ips(telegram_id)   # or the sharing check blocks them again on the old IPs
        given, after = await db.refund_sharing_penalty(telegram_id)
        if given:
            await db.log_billing_event(telegram_id, "sharing", source="admin", amount=given, balance_after=after,
                                       note="Разблокирован: баланс за шеринг возвращён")
        await _channel_member(bot, telegram_id, banned=False)
    return "ok"


async def _channel_member(bot: Bot | None, telegram_id: int, *, banned: bool) -> None:
    """Out of the Telegram channel while blocked (a ban, so the link does not let them back); unblock lifts it."""
    channel = str(get_settings().required_channel_id or "").strip()
    if not bot or not channel:
        return
    try:
        if banned:
            await bot.ban_chat_member(channel, telegram_id)
        else:
            await bot.unban_chat_member(channel, telegram_id, only_if_banned=True)
    except Exception:
        logger.warning("Канал: не удалось %s %s", "исключить" if banned else "разбанить", telegram_id, exc_info=True)


async def api_delete_user(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    result = await _purge_user(request.app["rw"], telegram_id)
    if result == "missing":
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if result == "skipped":
        return web.json_response({"ok": False, "error": "Админа удалить нельзя"}, status=400)
    return web.json_response({"ok": True})


async def api_region_filter(request: web.Request) -> web.Response:
    """Пользователи из Ирана. GET — who is in the base and looks Iranian, and who was turned away.
    POST {action: "purge", ids} — delete those people with their devices (panel too) and turn them away from now on;
    POST {action: "allow", telegram_id} — let a turned-away person in."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import region_filter
    if request.method == "POST":
        body = await request.json()
        if body.get("action") == "allow":
            if not await region_filter.allow(int(body.get("telegram_id") or 0)):
                return web.json_response({"ok": False, "error": "Не найден"}, status=404)
        elif body.get("action") == "purge":
            wanted = {int(x) for x in body.get("ids") or []}
            current = {int(c["telegram_id"]): c for c in (await region_filter.overview())["candidates"]}
            rw: RemnawaveClient = request.app["rw"]
            done = 0
            for telegram_id in wanted & current.keys():   # only the ones that still match: Persian name, never paid
                for item in await db.list_devices(telegram_id):
                    try:
                        if item.get("remnawave_id"):
                            await rw.delete_panel_user(int(item["remnawave_id"]))
                    except RemnawaveError:
                        logger.exception("Устройство %s не удалено в панели (регион, %s)", item.get("id"), telegram_id)
                c = current[telegram_id]
                if await _purge_user(rw, telegram_id) == "ok":
                    await region_filter.remember(telegram_id, c.get("first_name"), c.get("username"), "чистка в админке")
                    done += 1
                await asyncio.sleep(0.02)
            return web.json_response({"ok": True, "deleted": done, **await region_filter.overview()})
        else:
            return web.json_response({"ok": False, "error": "Неизвестное действие"}, status=400)
    return web.json_response({"ok": True, **await region_filter.overview()})


async def api_purge_bot_blockers(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    ids, total = await db.list_idle_bot_blockers(200)
    rw: RemnawaveClient = request.app["rw"]
    deleted = 0
    skipped = 0
    for telegram_id in ids:
        if telegram_id in get_settings().admin_id_set:
            skipped += 1
            continue
        status = await _purge_user(rw, telegram_id)
        if status == "ok":
            deleted += 1
        else:
            skipped += 1
        await asyncio.sleep(0.02)
    remaining = max(0, int(total) - deleted)
    return web.json_response(
        {
            "ok": True,
            "deleted": deleted,
            "skipped": skipped,
            "total": total,
            "remaining": remaining,
        }
    )


async def api_deleted_accounts(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    summary = await db.deleted_accounts_summary(sorted(get_settings().admin_id_set))
    return web.json_response({"ok": True, **summary})


DELETED_PROBE_MAX = 300
DELETED_PURGE_MAX = 200


async def api_purge_deleted_accounts(request: web.Request) -> web.Response:
    """Deleted Telegram accounts: first ask Telegram about those who stopped receiving messages (a «typing» action,
    nobody sees it in a chat with a blocked bot), then remove profiles that never paid and switch off paid ones
    (their VPN and billing stop, payments stay in the books)."""
    denied = _need_auth(request)
    if denied:
        return denied
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from app.tg_err import is_user_deactivated
    bot: Bot = request.app["bot"]
    rw: RemnawaveClient = request.app["rw"]
    admins = get_settings().admin_id_set
    found = 0
    checked = 0
    for telegram_id in await db.list_unchecked_blockers(DELETED_PROBE_MAX):
        if telegram_id in admins:
            continue
        try:
            await bot.send_chat_action(telegram_id, "typing")
        except TelegramRetryAfter as exc:
            await asyncio.sleep(min(30, float(exc.retry_after or 1)))
            continue
        except TelegramForbiddenError as exc:
            if is_user_deactivated(exc):
                await db.mark_tg_deleted(telegram_id)
                found += 1
        except Exception:
            logger.debug("Проверка аккаунта %s не удалась", telegram_id, exc_info=True)
        checked += 1
        await asyncio.sleep(0.04)
    deleted = 0
    switched_off = 0
    skipped = 0
    for row in await db.list_deleted_accounts(DELETED_PURGE_MAX):
        telegram_id = int(row["telegram_id"])
        if telegram_id in admins:
            skipped += 1
            continue
        if row["paid"]:
            status = await _apply_block(rw, telegram_id, True, "Аккаунт Telegram удалён")
            switched_off += status == "ok"
        else:
            status = await _purge_user(rw, telegram_id)
            deleted += status == "ok"
        if status != "ok":
            skipped += 1
        await asyncio.sleep(0.02)
    summary = await db.deleted_accounts_summary(sorted(admins))
    return web.json_response({"ok": True, "checked": checked, "found": found, "deleted": deleted,
                              "switched_off": switched_off, "skipped": skipped, **summary})


async def api_export_xlsx(request: web.Request) -> web.Response:
    """All statistics in one Excel file; the panel sends its labels so the file reads like the screens."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import stats_export
    # The sections call the screens' handlers with copies of this request; aiohttp copies only an unread one.
    base = request.clone(method="GET")
    try:
        body = await request.json()
    except Exception:
        body = {}
    try:
        days = int(body.get("days", 30))
    except (TypeError, ValueError):
        days = 30
    if days not in stats_export.PERIODS:
        return web.json_response({"ok": False, "error": "Период: 7, 30, 90, 365 дней или всё время"}, status=400)
    labels = body.get("labels") if isinstance(body.get("labels"), dict) else {}
    data = await stats_export.build(base, days, labels)
    from datetime import datetime as _dt
    name = f"statistics-{_dt.now().strftime('%Y-%m-%d')}-{days or 'all'}d.xlsx"
    return web.Response(body=data, headers={
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
    })


async def api_block_user(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    body = await request.json()
    blocked = bool(body.get("blocked"))
    reason = str(body.get("reason") or "").strip() or None
    result = await _apply_block(request.app["rw"], telegram_id, blocked, reason, request.app.get("bot"))
    if result == "missing":
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if result == "skipped":
        return web.json_response({"ok": False, "error": "Админа заблокировать нельзя"}, status=400)
    return web.json_response({"ok": True, "blocked": blocked})


async def api_user_billing_pause(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    if telegram_id in get_settings().admin_id_set:
        return web.json_response({"ok": False, "error": "Админу тарификацию не отключают"}, status=400)
    if not await db.get_user(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    body = await request.json()
    paused = bool(body.get("paused"))
    await db.set_user_billing_paused(telegram_id, paused)
    await db.log_billing_event(
        telegram_id,
        "admin_pause" if paused else "admin_resume",
        source="admin",
        note="Тарификация отключена админом" if paused else "Тарификация включена админом",
    )
    billing = None
    if not paused:
        billing = await sync_user_billing(request.app["rw"], telegram_id, request.app.get("bot"))
    return web.json_response({"ok": True, "paused": paused, "billing": billing})


async def api_user_gift_unlimited(request: web.Request) -> web.Response:
    """Lets a user gift any amount free of charge, like an admin; the admin can take it back."""
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    if not await db.get_user(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    body = await request.json()
    on = bool(body.get("on"))
    await db._pool_req().execute("UPDATE users SET gift_unlimited=$2 WHERE telegram_id=$1", telegram_id, on)
    await db.log_billing_event(
        telegram_id, "admin_gift_unlimited" if on else "admin_gift_limited", source="admin",
        note="Админ разрешил дарить подарки без ограничений" if on else "Админ убрал безлимит подарков",
    )
    return web.json_response({"ok": True, "gift_unlimited": on})


async def api_user_node_logs(request: web.Request) -> web.Response:
    """Xray logs from the nodes: GET — verdicts and lines; POST {device_id} — watch that device for 24 hours."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import node_logs
    telegram_id = int(request.match_info["telegram_id"])
    if request.method == "POST":
        body = await request.json()
        device_id = int(body.get("device_id") or 0)
        if not await db._pool_req().fetchval("SELECT 1 FROM devices WHERE id=$1 AND telegram_id=$2", device_id, telegram_id):
            return web.json_response({"ok": False, "error": "Устройство не найдено"}, status=404)
        await node_logs.watch_device(device_id, 24)
    view = await node_logs.user_view(telegram_id)
    if request.method == "GET":
        from app import ip_isp, panel_diag
        rw = request.app.get("rw")
        sem = asyncio.Semaphore(4)

        async def one(item: dict) -> None:
            async with sem:
                item["panel"] = await panel_diag.diagnose(rw, item["id"])
                item["isp"] = ", ".join(ip_isp.text(x) for x in await ip_isp.device_providers(item["id"]))

        await asyncio.gather(*(one(x) for x in view["devices"]))
    from urllib.parse import urlsplit
    public = urlsplit(str(get_settings().webapp_public_url or ""))
    view["bot_url"] = f"{public.scheme}://{public.netloc}" if public.netloc else ""
    return web.json_response({"ok": True, **view})


async def api_user_cases(request: web.Request) -> web.Response:
    """Кейсы с лягушкой: GET — how many wait and what was dropped; POST {count, note, notify} gives cases."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import frog_cases
    telegram_id = int(request.match_info["telegram_id"])
    if not await db.get_user(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    if request.method == "GET":
        return web.json_response({"ok": True, **await frog_cases.admin_view(telegram_id)})
    body = await request.json()
    notify = bool(body.get("notify", True))
    note = str(body.get("note") or "").strip()[:300]
    try:
        count = int(body.get("count") or 0)
        left = await frog_cases.grant(telegram_id, count, "admin", note=note, notify=notify)
    except (TypeError, ValueError) as exc:
        return web.json_response({"ok": False, "error": str(exc) or "Некорректное число"}, status=400)
    await db.log_billing_event(telegram_id, "admin_cases", source="admin",
                               note=f"Админ подарил {count} {frog_cases.case_word(count)} с лягушкой" + (f": {note}" if note else ""))
    error = await frog_cases.send_gift(request.app["bot"], telegram_id, count, note) if notify else ""
    return web.json_response({"ok": True, "left": left, "sent": notify and not error, "error_sent": error,
                              **await frog_cases.admin_view(telegram_id)})


BULK_MAX = 500


async def api_users_bulk(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    body = await request.json()
    action = str(body.get("action") or "").strip()
    if action not in {
        "delete",
        "trial_reset",
        "message",
        "block",
        "unblock",
        "reissue",
        "cabinet_link",
        "pause_billing",
        "resume_billing",
    }:
        return web.json_response({"ok": False, "error": "Неизвестное действие"}, status=400)
    ids: list[int] = []
    if body.get("all_matching"):
        extra = {}
        for key in ("status", "trial", "devices", "online", "traffic_min", "traffic_max", "paid", "access", "invited_by", "bal_sign", "bal_min", "bal_max", "from", "to"):
            val = str(body.get(key) or "").strip()
            if val:
                extra[key] = val
        q = str(body.get("q") or "")
        ids, total = await db.admin_user_ids(q, BULK_MAX + 1, extra)
        if total > BULK_MAX:
            return web.json_response(
                {
                    "ok": False,
                    "error": f"Слишком много совпадений ({total}). Уточните поиск, максимум {BULK_MAX}.",
                },
                status=400,
            )
    else:
        raw = body.get("ids") or []
        if not isinstance(raw, list) or not raw:
            return web.json_response({"ok": False, "error": "Никого не выбрано"}, status=400)
        for item in raw[: BULK_MAX + 1]:
            try:
                ids.append(int(item))
            except (TypeError, ValueError):
                continue
        ids = list(dict.fromkeys(ids))
        if len(ids) > BULK_MAX:
            return web.json_response(
                {"ok": False, "error": f"За раз не больше {BULK_MAX} пользователей"},
                status=400,
            )
    if not ids:
        return web.json_response({"ok": False, "error": "Никого не выбрано"}, status=400)
    if action == "cabinet_link":
        from app.balance import _cabinet_public_base

        if not _cabinet_public_base().startswith("https://"):
            return web.json_response(
                {"ok": False, "error": "Нужен HTTPS в WEBAPP_PUBLIC_URL"},
                status=400,
            )
    ok_n = 0
    skipped = 0
    failed = 0
    rw: RemnawaveClient = request.app["rw"]
    bot: Bot = request.app["bot"]
    text = str(body.get("text") or "").strip()
    if action == "message":
        if not text:
            return web.json_response({"ok": False, "error": "Пустой текст"}, status=400)
        if len(text) > 3500:
            return web.json_response({"ok": False, "error": "Текст слишком длинный"}, status=400)
        job = _bc_job(request.app)
        if job.get("running"):
            return web.json_response({"ok": False, "error": "Рассылка уже идёт", **job}, status=409)
        started = _start_broadcast_job(request.app, text, ids)
        return web.json_response({"ok": True, "queued": True, **started})
    for telegram_id in ids:
        try:
            if action == "delete":
                result = await _purge_user(rw, telegram_id)
                if result == "ok":
                    ok_n += 1
                elif result == "skipped":
                    skipped += 1
                else:
                    failed += 1
            elif action == "block":
                result = await _apply_block(rw, telegram_id, True, bot=bot)
                if result == "ok":
                    ok_n += 1
                elif result == "skipped":
                    skipped += 1
                else:
                    failed += 1
            elif action == "unblock":
                result = await _apply_block(rw, telegram_id, False, bot=bot)
                if result == "ok":
                    ok_n += 1
                elif result == "skipped":
                    skipped += 1
                else:
                    failed += 1
            elif action == "trial_reset":
                if await db.reset_trial(telegram_id):
                    ok_n += 1
                else:
                    failed += 1
            elif action == "reissue":
                links = await _reissue_user_subscriptions(rw, telegram_id)
                await _notify_reissued(bot, {telegram_id: links})
                ok_n += 1
            elif action == "cabinet_link":
                from app.balance import send_cabinet_link_to

                if await send_cabinet_link_to(bot, telegram_id, force=True, source="manual"):
                    ok_n += 1
                else:
                    failed += 1
            elif action in {"pause_billing", "resume_billing"}:
                if telegram_id in get_settings().admin_id_set:
                    skipped += 1
                    continue
                paused = action == "pause_billing"
                if await db.set_user_billing_paused(telegram_id, paused):
                    await db.log_billing_event(
                        telegram_id,
                        "admin_pause" if paused else "admin_resume",
                        source="admin",
                        note="Тарификация отключена админом" if paused else "Тарификация включена админом",
                    )
                    ok_n += 1
                else:
                    failed += 1
            else:
                continue
        except Exception:
            logger.exception("Массовое действие %s не удалось для %s", action, telegram_id)
            failed += 1
    return web.json_response(
        {"ok": True, "action": action, "done": ok_n, "skipped": skipped, "failed": failed, "total": len(ids)}
    )


async def api_trial_reset(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    if not await db.reset_trial(telegram_id):
        return web.json_response({"ok": False, "error": "Пользователь не найден"}, status=404)
    return web.json_response({"ok": True})


async def api_message(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    body = await request.json()
    text = str(body.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "Пустой текст"}, status=400)
    bot: Bot = request.app["bot"]
    try:
        await bot.send_message(telegram_id, text)
    except Exception as exc:
        await db.log_bot_message(
            kind="admin_dm",
            source="manual",
            telegram_id=telegram_id,
            title="Сообщение из админки",
            body=text,
            status="failed",
            extra=fail_extra(exc),
        )
        return web.json_response({"ok": False, "error": str(exc)}, status=502)
    await db.log_bot_message(
        kind="admin_dm",
        source="manual",
        telegram_id=telegram_id,
        title="Сообщение из админки",
        body=text,
        status="sent",
    )
    return web.json_response({"ok": True})


async def api_cabinet_link(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    telegram_id = int(request.match_info["telegram_id"])
    from app.balance import send_cabinet_link_to

    try:
        ok = await send_cabinet_link_to(
            request.app["bot"],
            telegram_id,
            force=True,
            source="manual",
        )
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if not ok:
        return web.json_response({"ok": False, "error": "Не удалось отправить ссылку"}, status=502)
    return web.json_response({"ok": True})


async def _broadcast_all(
    bot: Bot,
    text: str,
    job: dict,
    ids: list[int] | None = None,
    template: str | None = None,
) -> None:
    tpl = str(template or "").strip()
    if tpl in TEMPLATE_AUDIENCE:
        targets = await db.list_broadcast_targets(TEMPLATE_AUDIENCE[tpl])
    elif tpl in ANNOUNCE_TEMPLATES:
        targets = await db.list_broadcast_targets("everyone")  # big news reaches sleepers too
    elif ids is not None:
        targets = [{"telegram_id": int(item), "first_name": None} for item in ids]
    else:
        targets = await db.list_broadcast_targets("all")
    if ids is not None and (tpl in TEMPLATE_AUDIENCE or tpl in ANNOUNCE_TEMPLATES):
        keep = set(ids)  # a test share or «остальным» of a template broadcast
        targets = [row for row in targets if int(row["telegram_id"]) in keep]
    media = job.get("media") if tpl in MEDIA_TEMPLATES else None
    media_kw = {"media": media, "cache": {}} if media else {}
    spec = job.get("spec") or {}
    holdout = int(spec.get("holdout") or 0)
    variant_b = str(spec.get("variant_b") or "") if not tpl else ""
    ab = bool(holdout or variant_b)
    job["total"] = len(targets)
    if job.get("run_id"):
        await db.update_broadcast_run(job["run_id"], job)
    settings = get_settings()
    for row in targets:
        if not job.get("running"):
            break
        settings = get_settings()
        if tpl in {"invite", "referral_news"} and not settings.referral_program_enabled:
            break
        telegram_id = int(row["telegram_id"])
        if not await db.notification_allowed(telegram_id, "broadcast"):
            job["skipped"] = int(job.get("skipped") or 0) + 1
            continue
        if await db.got_broadcast_recently(telegram_id, job.get("run_id")):
            # At most one broadcast a week per person, announcements and gifts included.
            job["skipped"] = int(job.get("skipped") or 0) + 1
            job["skipped_week"] = int(job.get("skipped_week") or 0) + 1
            continue
        announce = tpl in ANNOUNCE_TEMPLATES
        slot = None
        if not announce:
            slot = await db.reserve_optional_message(telegram_id, "broadcast", manual=True)
            if slot is None:
                job["skipped"] = int(job.get("skipped") or 0) + 1
                continue
        arm = None
        if not announce and ab and job.get("run_id"):
            from app import experiments
            arm = experiments.broadcast_arm(job["run_id"], telegram_id, holdout, bool(variant_b))
            await experiments.assign_broadcast(job["run_id"], telegram_id, arm)
            if arm == "control":
                # Control: nothing is sent, the daily slot is given back.
                job["control"] = int(job.get("control") or 0) + 1
                await db.finish_optional_message(slot, False)
                continue
        gift_id = None
        if tpl == "gift3":
            from app import funnel_gifts
            try:
                gift_id = await funnel_gifts.issue_for_broadcast(telegram_id, job.get("run_id"))
            except Exception:
                logger.exception("Broadcast gift was not issued for %s", telegram_id)
                job["failed"] = int(job.get("failed") or 0) + 1
                continue
            body, markup = text, _announce_keyboard(tpl, gift_id)
        elif announce:
            body, markup = text, _announce_keyboard(tpl)
        else:
            body, markup = _broadcast_payload(tpl, variant_b if arm == "b" else text, telegram_id,
                                              row.get("first_name"), settings)
        extra = {"template": tpl or "custom", "broadcast_id": job.get("run_id")}
        if arm:
            extra["arm"] = arm
        if gift_id:
            extra["gift_id"] = gift_id
        if media:
            extra["media"] = media["kind"]
        token = None
        if announce and job.get("run_id"):
            try:
                token = await db.create_reminder_delivery(telegram_id, "broadcast", _broadcast_title(tpl), body, broadcast_id=job["run_id"])
            except Exception:
                logger.exception("Broadcast tracking setup failed")
        elif job.get("run_id"):
            try:
                token = await db.create_reminder_delivery(telegram_id, "broadcast", _broadcast_title(tpl), body, broadcast_id=job["run_id"])
                # Keep scenario buttons and add a trackable cabinet entry when absent.
                cabinet = cabinet_keyboard()
                if markup is None:
                    markup = cabinet
                elif not any(button.web_app for row in markup.inline_keyboard for button in row):
                    markup = markup.model_copy(update={"inline_keyboard": markup.inline_keyboard + cabinet.inline_keyboard})
                markup = tracked_keyboard(markup, token)
            except Exception:
                logger.exception("Broadcast tracking setup failed")
        try:
            if gift_id:
                message = await _flood_retry(lambda: _send_gift(bot, telegram_id, gift_id, body, markup))
            elif announce and media:
                # «Подарок на Новый год»: the animated card with the text as its caption, uploaded once per broadcast.
                from app.broadcast_media import send as send_media
                message = await _flood_retry(lambda: send_media(bot, telegram_id, media, body, markup, media_kw["cache"]))
            elif announce:
                message = await _flood_retry(lambda: bot.send_message(telegram_id, body, reply_markup=markup))
            else:
                message = await _flood_retry(lambda: _deliver_broadcast(bot, telegram_id, body, markup, **media_kw))
        except Exception as exc:
            job["failed"] = int(job.get("failed") or 0) + 1
            status = "failed"
            if gift_id:
                from app import funnel_gifts
                try:
                    await funnel_gifts.cancel(gift_id)
                except Exception:
                    logger.exception("Undelivered broadcast gift %s was not cancelled", gift_id)
            extra = fail_extra(exc, extra)
            if token:
                await finish_tracked_delivery(token, status, None)
        else:
            job["sent"] = int(job.get("sent") or 0) + 1
            status = "sent"
            if arm:
                try:
                    from app import experiments
                    await experiments.broadcast_delivered(job["run_id"], telegram_id)
                except Exception:
                    logger.exception("Broadcast arm delivery was not saved")
            if token:
                await finish_tracked_delivery(token, status, getattr(message, "message_id", None))
        if slot is not None:
            await db.finish_optional_message(slot, status == "sent")
        try:
            await db.log_bot_message(kind="broadcast", source="manual", telegram_id=telegram_id,
                first_name=row.get("first_name"), title=_broadcast_title(tpl), body=body, status=status, extra=extra)
            if job.get("run_id"):
                await db.update_broadcast_run(job["run_id"], job)
        except Exception:
            logger.exception("Broadcast progress persistence failed")
        await asyncio.sleep(BROADCAST_PAUSE)


# About 20 messages a second: under Telegram's 30/s, so «Too Many Requests» stays rare.
BROADCAST_PAUSE = 0.05
FLOOD_RETRIES = 3


async def _flood_retry(send):
    """Telegram's «Too Many Requests, retry after N»: wait N seconds and send again, so the person still gets it."""
    from aiogram.exceptions import TelegramRetryAfter
    for attempt in range(FLOOD_RETRIES + 1):
        try:
            return await send()
        except TelegramRetryAfter as exc:
            if attempt == FLOOD_RETRIES:
                raise
            wait = min(float(getattr(exc, "retry_after", 1) or 1), 60.0) + 0.5
            logger.warning("Рассылка: лимит Telegram, жду %.1f с", wait)
            await asyncio.sleep(wait)


async def _send_gift(bot: Bot, telegram_id: int, gift_id: int, body: str, markup):
    """Gift as a widget with «Забрать» inside; the button under it stays for apps without widgets."""
    from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
    from app.widgets import send_gift_widget
    try:
        return await send_gift_widget(bot, telegram_id, gift_id, caption=body, reply_markup=markup)
    except (TelegramForbiddenError, TelegramRetryAfter):
        raise
    except Exception:
        logger.warning("Gift widget was not sent to %s, sending text", telegram_id, exc_info=True)
    return await bot.send_message(telegram_id, body, reply_markup=markup)


async def _deliver_broadcast(bot: Bot, telegram_id: int, body: str, markup, media: dict | None = None,
                             cache: dict | None = None):
    from app.funnel_ui import funnel_body, funnel_keyboard
    body, markup = funnel_body(body), funnel_keyboard(markup)
    if media:
        # Photo, GIF or video with the text as its caption; the file goes up to Telegram once per broadcast.
        from app.broadcast_media import send
        return await send(bot, telegram_id, media, body, markup, cache)
    return await bot.send_message(telegram_id, body, reply_markup=markup)


# Admin announcements to everyone: own buttons, no daily/weekly cap of optional messages.
ANNOUNCE_TEMPLATES = {"gift3", "referral_news", "gift_ny", "friend_nft"}
# Stored templates that always go to their own segment.
TEMPLATE_AUDIENCE = {"invite": "using", "unused": "unused", "browser": "no_browser"}
# A photo, GIF or video can go with one's own text and with «кабинет в браузере» (a screen recording of the login).
MEDIA_TEMPLATES = {"", "browser", "gift_ny", "friend_nft"}
# What a template sends when the admin attaches nothing: «Кабинет в браузере» shows the QR login as a looping clip.
TEMPLATE_MEDIA = {"browser": {"id": "browser-login.mp4", "kind": "animation"},
                  "gift_ny": {"id": "gift-ny.mp4", "kind": "animation"},
                  "friend_nft": {"id": "friend-nft.mp4", "kind": "animation"}}
ANNOUNCE_DEFAULTS = {
    "gift3": (
        "🎁 <b>Дарим 3 дня VPN</b>\n\n"
        "Нажмите кнопку ниже — начислим на баланс 3 дня бесплатного VPN для ваших устройств. "
        "Подарок можно забрать в течение 7 дней."
    ),
    "gift_ny": (
        "🎄 <b>Подарите близким VPN на Новый год</b>\n\n"
        "Выберите сумму и новогоднее оформление, добавьте поздравление. Друг откроет подарок прямо в Telegram, "
        "деньги сразу упадут ему на баланс."
    ),
    "friend_nft": (
        "💎 <b>NFT-подарки за друзей</b>\n\n"
        "Зовите друзей в Лягушка VPN и получайте настоящие коллекционные подарки Telegram.\n\n"
        "5 друзей — первый подарок, дальше за 10, 15 и 25. За 40 — главный подарок на чёрном фоне.\n\n"
        "Друг засчитывается, когда сам оплатит VPN и пользуется им неделю. Подарки на витрине меняются "
        "каждые 3 дня, а заработанный остаётся вашим навсегда — оставьте себе, подарите или продайте."
    ),
    "referral_news": (
        "👥 <b>Новая реферальная программа</b>\n\n"
        "Пригласите друга по своей ссылке: другу 50 ₽ на баланс сразу, "
        "вам 50 ₽, когда он подключит VPN."
    ),
}


def _announce_keyboard(template: str, gift_id: int | None = None):
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    if template == "gift3":
        button = InlineKeyboardButton(text="Забрать 3 дня бесплатно", callback_data=f"fgift:{gift_id}", style="success")
    elif template == "gift_ny":
        from app.keyboards import mini_app_screen
        app = mini_app_screen("giftsend")
        if not app:
            return cabinet_keyboard()
        button = InlineKeyboardButton(text="🎁 Выбрать подарок", web_app=app, style="success")
    elif template == "friend_nft":
        from app.keyboards import mini_app_screen
        app = mini_app_screen("friends")
        if not app:
            return cabinet_keyboard()
        button = InlineKeyboardButton(text="💎 Получить подарок", web_app=app, style="success")
    else:
        button = InlineKeyboardButton(text="Пригласить друзей", callback_data="share", style="success")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


def _broadcast_title(template: str) -> str:
    if template == "gift3":
        return "Рассылка: +3 дня всем"
    if template == "referral_news":
        return "Рассылка: новая реферальная программа"
    if template == "gift_ny":
        return "Рассылка: подарок на Новый год"
    if template == "friend_nft":
        return "Рассылка: NFT-подарки за друзей"
    if template == "invite":
        return "Рассылка: пользуются VPN"
    if template == "unused":
        return "Рассылка: не подключались"
    if template == "browser":
        return "Рассылка: кабинет в браузере"
    return "Рассылка"


def _browser_keyboard():
    """«🌐 Открыть в браузере» (the site, to open on a computer) and «Как войти» (the steps in the cabinet)."""
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from app.cabinet_login import site_url
    from app.keyboards import mini_app_screen
    rows = []
    url = site_url()
    if url:
        rows.append([InlineKeyboardButton(text="🌐 Открыть в браузере", url=url)])
    app = mini_app_screen("browser")
    if app:
        rows.append([InlineKeyboardButton(text="Как войти", web_app=app)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else cabinet_keyboard()


def _referral_reward_label() -> str:
    return "другу 50 ₽ сразу, вам 50 ₽ после подключения"


def _broadcast_payload(
    template: str,
    text: str,
    telegram_id: int,
    first_name: str | None,
    settings,
) -> tuple[str, object]:
    if template == "invite":
        if not settings.referral_program_enabled:
            return referral_terms(settings)["note"], share_keyboard(settings.bot_username, telegram_id)
        terms = referral_terms(settings)
        details = terms["when"] + (" " + terms["friend"] if terms["friend"] else "")
        link = f"https://t.me/{settings.bot_username}?start=ref_{telegram_id}"
        body = notice_text(
            "broadcast_invite",
            reward=_referral_reward_label(),
            terms=details,
            link=link,
            name=escape(str(first_name or "друг")),
        )
        if details not in body:
            body += "\n\nАктуальные условия: " + details
        return body, share_keyboard(settings.bot_username, telegram_id)
    if template == "unused":
        body = notice_text(
            "broadcast_unused",
            name=escape(str(first_name or "друг")),
        )
        return body, cabinet_keyboard()
    if template == "browser":
        return notice_text("broadcast_browser"), _browser_keyboard()
    return text, None


async def _run_broadcast_job(
    app: web.Application,
    text: str,
    ids: list[int] | None = None,
    template: str | None = None,
) -> None:
    job = _bc_job(app)
    bot: Bot = app["bot"]
    try:
        stored = text
        if job.get("media"):
            from app.broadcast_media import KIND_LABEL
            stored = f"[{KIND_LABEL[job['media']['kind']]}] {text}".strip()
        job["run_id"] = await db.create_broadcast_run(_broadcast_title(template or ""), stored, template or "custom",
                                                     job.get("scope", "all"), job.get("spec"))
        await _broadcast_all(bot, text, job, ids, template)
        prefix = "Выбранным. " if job.get("scope") == "selected" else ""
        job["message"] = f"{prefix}Отправлено: {job.get('sent') or 0}, ошибок: {job.get('failed') or 0}"
    except Exception as exc:
        logger.exception("Рассылка не удалась")
        job["error"] = str(exc)
        job["message"] = f"Сбой: {exc}"
    finally:
        job["running"] = False
        if job.get("run_id"):
            try:
                await db.update_broadcast_run(job["run_id"], job, finished=True)
            except Exception:
                logger.exception("Broadcast completion persistence failed")


def _new_bc_job() -> dict:
    return {
        "running": False,
        "run_id": None,
        "scope": "all",
        "template": "",
        "total": 0,
        "sent": 0,
        "failed": 0,
        "error": None,
        "message": "",
        "media": None,
    }


def _bc_job(app: web.Application) -> dict:
    job = app.get("broadcast_job")
    if not isinstance(job, dict):
        job = _new_bc_job()
        app["broadcast_job"] = job
    return job


def _start_broadcast_job(
    app: web.Application,
    text: str,
    ids: list[int] | None = None,
    template: str | None = None,
    media: dict | None = None,
    spec: dict | None = None,
) -> dict:
    job = _bc_job(app)
    job.update(_new_bc_job())
    job["media"] = media
    job["spec"] = {k: v for k, v in (spec or {}).items() if k in {"audience", "sample", "parent", "template", "text", "media", "holdout", "variant_b"}}
    job["running"] = True
    job["scope"] = "selected" if ids is not None else "all"
    job["template"] = str(template or "")
    if ids is not None:
        job["total"] = len(ids)
    job["message"] = "Запущено"
    asyncio.create_task(_run_broadcast_job(app, text, ids, template))
    return job


def _broadcast_template_preview(template: str) -> str:
    settings = get_settings()
    if template in ANNOUNCE_DEFAULTS:
        return ANNOUNCE_DEFAULTS[template]
    if template == "invite":
        return _broadcast_payload("invite", "", 0, "друг", settings)[0].replace("ref_0", "ref_…")
    if template == "unused":
        return notice_text("broadcast_unused", name="друг")
    if template == "browser":
        return notice_text("broadcast_browser")
    return ""


async def api_experiments(request: web.Request) -> web.Response:
    """A/B tests of the automatic messages: list with results, or start one (POST)."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import experiments, funnel_board
    graph = await funnel_board.load()
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
        steps = {s["id"]: s for s in experiments.testable_steps(graph)}
        try:
            exp_id = await experiments.create(experiments.check(body, steps))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        return web.json_response({"ok": True, "id": exp_id})
    return web.json_response({"ok": True, **await experiments.overview(graph)})


async def api_auto_gift(request: web.Request) -> web.Response:
    """The «подарок сразу на балансе» A/B test: results (GET), start or stop (POST {action})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import auto_gift
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = (body or {}).get("action") if isinstance(body, dict) else None
        if action == "start":
            if not get_settings().trial_enabled:
                return web.json_response({"ok": False, "error": "Стартовый подарок выключен в настройках"}, status=400)
            try:
                await auto_gift.start()
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        elif action == "stop":
            await auto_gift.stop()
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **await auto_gift.overview()})


async def api_gift_test(request: web.Request) -> web.Response:
    """A/B test of the start gift's length (app/gift_test.py): results (GET), start or stop (POST {action, long_days})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import gift_test
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        action = body.get("action")
        if action == "start":
            if not get_settings().trial_enabled:
                return web.json_response({"ok": False, "error": "Стартовый подарок выключен в настройках"}, status=400)
            try:
                await gift_test.start(int(body.get("long_days") or gift_test.DEFAULT_LONG_DAYS))
            except (TypeError, ValueError) as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        elif action == "stop":
            await gift_test.stop()
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **await gift_test.overview()})


async def api_welcome_test(request: web.Request) -> web.Response:
    """A/B test of the first message after /start: results (GET), start or stop (POST {action})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import welcome_test
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = (body or {}).get("action") if isinstance(body, dict) else None
        if action == "start":
            try:
                await welcome_test.start()
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        elif action == "stop":
            await welcome_test.stop()
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **await welcome_test.overview()})


async def api_install_test(request: web.Request) -> web.Response:
    """A/B test of the cabinet's install step: results (GET), start or stop (POST {action})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import install_test
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = (body or {}).get("action") if isinstance(body, dict) else None
        if action == "start":
            try:
                await install_test.start()
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        elif action == "stop":
            await install_test.stop()
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **await install_test.overview()})


async def api_frog_test(request: web.Request) -> web.Response:
    """A/B test of the living frog on the cabinet's home card: results (GET), start or stop (POST {action})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import frog_test
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = (body or {}).get("action") if isinstance(body, dict) else None
        if action == "start":
            try:
                await frog_test.start()
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
        elif action == "stop":
            await frog_test.stop()
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **await frog_test.overview()})


async def api_expenses(request: web.Request) -> web.Response:
    """«Затраты»: the service's regular bills (GET list and summary, POST a new one)."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import expenses
    if request.method == "POST":
        try:
            await expenses.create(expenses.clean(await _expense_body(request)))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **await expenses.overview()})


async def _expense_body(request: web.Request):
    try:
        return await request.json()
    except Exception:
        return None


async def api_expense_act(request: web.Request) -> web.Response:
    """One bill: POST /expenses/{id} saves it, /paid marks it paid, /delete removes it."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import expenses
    try:
        expense_id = int(request.match_info["expense_id"])
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректный id"}, status=400)
    action = request.match_info.get("action") or "save"
    try:
        if action == "save":
            found = await expenses.update(expense_id, expenses.clean(await _expense_body(request)))
        elif action == "paid":
            await expenses.mark_paid(expense_id)
            found = True
        elif action == "delete":
            found = await expenses.delete(expense_id)
        else:
            return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
    except LookupError:
        found = False
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if not found:
        return web.json_response({"ok": False, "error": "Затрата не найдена"}, status=404)
    return web.json_response({"ok": True, **await expenses.overview()})


async def api_expenses_notify(request: web.Request) -> web.Response:
    """The reminder switch and days on the «Затраты» page."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import expenses
    try:
        await expenses.save_notify(await _expense_body(request))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, **await expenses.overview()})


async def api_autopay(request: web.Request) -> web.Response:
    """«Финансы → Подписки»: автопополнение (CISPay subscriptions) — totals and the list."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import autopay
    try:
        out = await autopay.admin_overview(str(request.query.get("status") or ""), int(request.query.get("page") or 1))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc) or "Некорректный запрос"}, status=400)
    return web.json_response({"ok": True, **out})


async def api_user_autopay(request: web.Request) -> web.Response:
    """The person's subscription in the user card (GET); POST {action: refresh|cancel}."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import autopay
    from app.cispay import CISPayError
    try:
        telegram_id = int(request.match_info["telegram_id"])
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "Некорректный ID"}, status=400)
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = body.get("action") if isinstance(body, dict) else None
        rp = request.app.get("rp")
        try:
            if action == "refresh":
                await autopay.refresh(rp, await autopay.get(telegram_id), request.app.get("bot"))
            elif action == "cancel":
                if not await autopay.admin_cancel(rp, telegram_id, request.app.get("bot")):
                    return web.json_response({"ok": False, "error": "Подписка уже выключена"}, status=400)
            else:
                return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
        except (CISPayError, ValueError) as exc:
            logger.warning("Admin autopay %s for %s failed: %s", action, telegram_id, exc)
            return web.json_response({"ok": False, "error": f"CISPay: {exc}"}, status=502)
    return web.json_response({"ok": True, "autopay": await autopay.admin_user(telegram_id)})


async def api_sharing_check(request: web.Request) -> web.Response:
    """«Проверить сейчас»: a full sharing pass right away (POST), and who has the most IPs (GET and after the pass)."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import sharing_alert
    out: dict = {"ok": True}
    if request.method == "POST":
        out = await sharing_alert.run_check(request.app["rw"], request.app.get("bot"))
    out["top"] = await db.sharing_top(10)
    return web.json_response(out, dumps=lambda o: json.dumps(o, default=str), status=200 if out.get("ok") else 502)


async def api_tg_ads(request: web.Request) -> web.Response:
    """Telegram Ads: last sync and ads without our link (GET); sync now (POST)."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import tg_ads
    out: dict = {"ok": True}
    if request.method == "POST":
        out = await tg_ads.sync_locked()
    configured = bool((get_settings().tg_ads_token or "").strip())
    out.update({"configured": configured, "report": await db.get_job_report("tg_ads"),
                "unmatched": await db.tg_ads_unmatched() if configured else []})
    return web.json_response(out, dumps=lambda o: json.dumps(o, default=str), status=200 if out.get("ok") else 502)


def _tg_json(out: dict, status: int = 200) -> web.Response:
    def default(o):
        if isinstance(o, Decimal):
            return float(o)
        if hasattr(o, "isoformat"):
            return o.isoformat()
        return str(o)
    return web.json_response(out, dumps=lambda o: json.dumps(o, default=default, ensure_ascii=False), status=status)


async def api_tg_cabinet(request: web.Request) -> web.Response:
    """The Telegram Ads cabinet in «Рост»: GET cabinet / hours / places / targets; POST actions on ads and links."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import tg_ads, tg_cabinet
    what = request.match_info.get("what", "")
    try:
        if request.method == "GET":
            if what == "cabinet":
                return _tg_json(await tg_cabinet.cabinet(str(request.query.get("period") or "7d")))
            if what == "hours":
                return _tg_json(await tg_cabinet.hours())
            if what == "places":
                return _tg_json(await tg_cabinet.places())
            if what == "targets":
                return _tg_json(await tg_cabinet.targets())
            if what == "results":
                return _tg_json(await tg_cabinet.results())
            return _tg_json({"ok": False, "error": "Неизвестный раздел"}, 404)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if what == "places":
            if isinstance(body.get("usernames"), list):
                return _tg_json(await tg_cabinet.check_places(body["usernames"]))
            return _tg_json(await tg_cabinet.check_place(str(body.get("username") or "")))
        if what == "create":
            return _tg_json(await tg_cabinet.create(body))
        if what == "fraud":
            from app import runtime, tg_fraud
            if "autopause" in body:
                await db.set_flag(tg_fraud.AUTOPAUSE_FLAG, bool(body.get("autopause")))
            report = await tg_fraud.run(getattr(runtime, "bot", None)) if body.get("check") else None
            return _tg_json({"ok": True, "autopause": await db.flag_on(tg_fraud.AUTOPAUSE_FLAG, default=True),
                             "report": report})
        if what == "target":
            return _tg_json(await tg_cabinet.set_target(bool(body.get("auto")), body.get("rub")))
        if what == "greeting":
            return _tg_json(await tg_cabinet.set_greeting(int(body.get("link_id") or 0), str(body.get("text") or ""),
                                                          body["followup"] if "followup" in body else ...))
        if what == "ad":
            ad_id, action = int(body.get("ad_id") or 0), str(body.get("action") or "")
            if action == "cpm":
                return _tg_json(await tg_cabinet.set_cpm(ad_id, body.get("cpm")))
            if action == "autobid":
                return _tg_json(await tg_cabinet.set_autobid(
                    ad_id, bool(body.get("enabled")), body.get("max_cpm"),
                    body["max_user_rub"] if "max_user_rub" in body else ...))
            if action == "limit":
                return _tg_json(await tg_cabinet.set_daily_limit(ad_id, body.get("limit")))
            if action == "pause":
                return _tg_json(await tg_cabinet.set_paused(ad_id, bool(body.get("paused"))))
            if action == "refund":
                return _tg_json(await tg_cabinet.refund(ad_id))
            if action == "schedule":
                return _tg_json(await tg_cabinet.set_schedule(ad_id, body.get("mask")))
        return _tg_json({"ok": False, "error": "Неизвестное действие"}, 400)
    except (ValueError, InvalidOperation) as exc:
        return _tg_json({"ok": False, "error": str(exc) or "Неверное значение"}, 400)
    except tg_ads.TgAdsError as exc:
        return _tg_json({"ok": False, "error": f"Telegram Ads: {exc}"}, 502)


async def api_friend_nft(request: web.Request) -> web.Response:
    """«NFT-подарки за друзей»: config, issue queue and friend checks (GET); actions (POST {action})."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app import friend_nft
    if request.method == "POST":
        try:
            body = await request.json()
        except Exception:
            body = {}
        body = body if isinstance(body, dict) else {}
        action = body.get("action")
        bot = request.app.get("bot")
        try:
            if action == "save":
                cfg = await friend_nft.save_config(body.get("config") or {})
                if cfg["enabled"] and cfg["auto"]:
                    asyncio.create_task(friend_nft.refresh_live(await friend_nft.config()), name="friend-nft-find")
            elif action in ("rotate", "find"):
                # Fragment answers slowly (5–20 s for a showcase): the search runs on, the page reloads later.
                cfg = await friend_nft.rotate_now() if action == "rotate" else await friend_nft.config()
                if cfg["auto"]:
                    async def find() -> None:
                        try:
                            await friend_nft.refresh_live(await friend_nft.config(), force=True)
                        except Exception:
                            logger.info("NFT-витрина: поиск из админки не удался", exc_info=True)
                    asyncio.create_task(find(), name="friend-nft-find")
                    return web.json_response({"ok": True, "searching": True})
            elif action == "gift":
                gift = await friend_nft.fetch_gift(str(body.get("link") or ""), body.get("ton"))
                return web.json_response({"ok": True, "gift": gift})
            elif action == "give":
                await friend_nft.give(bot, int(body.get("id") or 0), str(body.get("link") or ""))
            elif action == "cancel":
                await friend_nft.cancel_reward(int(body.get("id") or 0), str(body.get("note") or ""))
            elif action == "friend":
                await friend_nft.set_friend(bot, int(body.get("invitee_id") or 0), str(body.get("status") or ""),
                                            str(body.get("reason") or ""))
            elif action == "run":
                await friend_nft.run_once(bot)
            else:
                return web.json_response({"ok": False, "error": "Некорректный запрос"}, status=400)
        except (TypeError, ValueError) as exc:
            return web.json_response({"ok": False, "error": str(exc) or "Некорректный запрос"}, status=400)
        except Exception:
            logger.exception("NFT-подарки: действие %s", action)
            return web.json_response({"ok": False, "error": "Не получилось, попробуйте ещё раз"}, status=500)
    return web.json_response({"ok": True, **await friend_nft.admin_overview()})


async def api_experiment_stop(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import experiments
    try:
        exp_id = int(request.match_info["exp_id"])
    except (KeyError, ValueError):
        return web.json_response({"ok": False, "error": "Тест не найден"}, status=404)
    if not await experiments.stop(exp_id):
        return web.json_response({"ok": False, "error": "Тест уже остановлен или не найден"}, status=404)
    return web.json_response({"ok": True})


async def api_broadcast_results(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        page = max(1, int(request.query.get("page", "1")))
    except ValueError:
        return web.json_response({"ok": False, "error": "Некорректная страница"}, status=400)
    data = await db.admin_broadcast_results(page)
    from app import experiments
    ab = await experiments.broadcast_results([int(i["id"]) for i in data["items"]
                                              if (_run_spec(i).get("holdout") or _run_spec(i).get("variant_b"))])
    for item in data["items"]:
        if int(item["id"]) in ab:
            item["ab"] = ab[int(item["id"])]
        spec = item["spec"] = _run_spec(item)
        if spec.get("sample") and item.get("finished_at"):
            if await db.broadcast_child_exists(int(item["id"])):
                item["rest_sent"] = True
            else:
                ids = await _broadcast_ids({**spec, "sample": None, "parent": int(item["id"])})
                item["rest"] = len(ids or [])
    return web.json_response({"ok": True, **data})


def _check_broadcast(body: dict) -> tuple[dict | None, str | None]:
    """Normalise a broadcast request without sending; returns (spec, error)."""
    template = str(body.get("template") or "").strip()
    if template not in {"", *TEMPLATE_AUDIENCE, *ANNOUNCE_TEMPLATES}:
        return None, "Неизвестный шаблон"
    if template == "browser":
        from app.cabinet_login import site_url
        if not site_url():
            return None, "Кабинет не открывается в браузере: нужен адрес https в WEBAPP_PUBLIC_URL"
    if template in {"invite", "referral_news"} and not get_settings().referral_program_enabled:
        return None, "Реферальная программа приостановлена"
    if template == "gift_ny" and not get_settings().gifts_enabled:
        return None, "Подарки другу выключены"
    text = str(body.get("text") or "").strip()
    audience = "all"
    if template in ANNOUNCE_TEMPLATES:
        text = text or ANNOUNCE_DEFAULTS[template]
    elif template:
        text = ""  # stored templates are rendered at send time
        audience = TEMPLATE_AUDIENCE.get(template, "all")
    else:
        if not text and not body.get("media"):
            return None, "Пустой текст"
        audience = str(body.get("audience") or "all").strip() or "all"
        if audience not in db.BROADCAST_SEGMENTS:
            return None, "Неизвестная аудитория"
    from app.broadcast_media import CAPTION_LIMIT, check as check_media
    no_media = body.get("media") == "none"
    media, error = check_media(None if no_media else body.get("media"))
    if error:
        return None, error
    if not media and not no_media and template in TEMPLATE_MEDIA:
        media = dict(TEMPLATE_MEDIA[template])
    if media and template not in MEDIA_TEMPLATES:
        return None, "Фото, GIF и видео можно приложить только к своему сообщению или к «Кабинет в браузере»"
    if len(text) > 3500:
        return None, "Текст слишком длинный"
    if media and len(text) > CAPTION_LIMIT - 60:
        return None, f"С вложением текст не длиннее {CAPTION_LIMIT - 60} символов: это подпись к медиа в Telegram"
    spec = {"template": template, "text": text, "audience": audience}
    if media:
        spec["media"] = media
    try:
        sample = int(body.get("sample") or 0)
    except (TypeError, ValueError):
        return None, "Неверная доля для теста"
    if sample:
        if not 1 <= sample <= 90:
            return None, "Тест — от 1 до 90% аудитории"
        spec["sample"] = sample
    if body.get("parent"):
        spec["parent"] = int(body["parent"])
    # A/B: a control group that gets nothing, and/or a second text for half of the rest (own text only).
    raw = body.get("holdout")
    if raw not in (None, "", 0, "0"):
        if isinstance(raw, bool) or not str(raw).isdigit() or not 1 <= int(raw) <= 50:
            return None, "Контрольная группа — от 1 до 50%"
        if template in ANNOUNCE_TEMPLATES:
            return None, "У объявлений нет контрольной группы: их получают все"
        spec["holdout"] = int(raw)
    variant = str(body.get("variant_b") or "").strip()
    if variant:
        if template:
            return None, "Вариант B — только для своего текста"
        if variant == text:
            return None, "Вариант B совпадает с основным текстом"
        if len(variant) > 3500 or (media and len(variant) > CAPTION_LIMIT - 60):
            return None, "Вариант B слишком длинный"
        spec["variant_b"] = variant
    return spec, None


def _run_spec(run: dict | None) -> dict:
    raw = (run or {}).get("spec") or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except ValueError:
            raw = {}
    return dict(raw) if isinstance(raw, dict) else {}


async def _rest_spec(run_id: int) -> tuple[dict | None, str | None]:
    """The same broadcast for those of its audience the test did not reach."""
    run = await db.get_broadcast_run(run_id)
    spec = _run_spec(run)
    if not run or not spec.get("sample"):
        return None, "Это не тестовая рассылка"
    if await db.broadcast_child_exists(run_id):
        return None, "Остальным уже отправлено"
    spec.pop("sample", None)
    spec["parent"] = run_id
    return spec, None


async def _broadcast_ids(spec: dict) -> list[int] | None:
    """Recipients for a test share or for «остальным»; None means the usual audience, untouched."""
    if not spec.get("sample") and not spec.get("parent"):
        return None
    audience = spec["audience"]
    if spec["template"] in ANNOUNCE_TEMPLATES:
        audience = "everyone"
    ids = await db.list_broadcast_ids(audience)
    if spec.get("parent"):
        got = await db.broadcast_run_recipients(int(spec["parent"]))
        return [i for i in ids if i not in got]
    import random
    n = max(1, round(len(ids) * int(spec["sample"]) / 100)) if ids else 0
    return sorted(random.sample(ids, n))


async def _template_off(template: str) -> str | None:
    """Why a template cannot go out right now, for checks that need the database."""
    if template == "friend_nft":
        from app import friend_nft
        if not (await friend_nft.config()).get("enabled"):
            return "Акция «NFT-подарки за друзей» выключена"
    return None


async def _launch_broadcast(app: web.Application, spec: dict) -> tuple[dict, int]:
    """Start a checked broadcast now. Returns (json payload, http status)."""
    job = _bc_job(app)
    if job.get("running"):
        return {"ok": False, "error": "Рассылка уже идёт", **job}, 409
    spec, error = _check_broadcast(spec)
    error = error or await _template_off(spec["template"])
    if error:
        return {"ok": False, "error": error}, 400
    template, text, audience = spec["template"], spec["text"], spec["audience"]
    picked = await _broadcast_ids(spec)
    if picked is not None:
        if not picked:
            return {"ok": False, "error": "Нет получателей"}, 400
        if template and template not in ANNOUNCE_TEMPLATES:
            text = _broadcast_template_preview(template)
        return {"ok": True, **_start_broadcast_job(app, text, picked, template or None, spec.get("media"), spec)}, 200
    if template in ANNOUNCE_TEMPLATES:
        if not await db.list_broadcast_ids("all"):
            return {"ok": False, "error": "Нет получателей"}, 400
        return {"ok": True, **_start_broadcast_job(app, text, None, template, None, spec)}, 200
    if template:
        ids = await db.list_broadcast_ids(audience)
        if not ids:
            return {"ok": False, "error": "Нет получателей для этого шаблона"}, 400
        return {"ok": True, **_start_broadcast_job(app, _broadcast_template_preview(template), ids, template, spec.get("media"), spec)}, 200
    ids = None if audience == "all" else await db.list_broadcast_ids(audience)
    if ids is not None and not ids:
        return {"ok": False, "error": "Нет получателей"}, 400
    return {"ok": True, **_start_broadcast_job(app, text, ids, None, spec.get("media"), spec)}, 200


SCHEDULE_KV = "scheduled_broadcasts"
SCHEDULE_MAX_DAYS = 60


async def _load_scheduled() -> list[dict]:
    try:
        data = json.loads((await db.get_kv(SCHEDULE_KV)) or "[]")
    except ValueError:
        data = []
    return [x for x in data if isinstance(x, dict) and x.get("id") and x.get("at")] if isinstance(data, list) else []


async def _save_scheduled(items: list[dict]) -> None:
    items = sorted(items, key=lambda x: x["at"])
    await db.set_kv(SCHEDULE_KV, json.dumps(items, ensure_ascii=False))


def _parse_when(raw) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else None


async def run_due_broadcasts(app: web.Application) -> None:
    """Start the earliest due scheduled broadcast; the rest wait for the running one to finish."""
    if _bc_job(app).get("running"):
        return
    items = await _load_scheduled()
    now = datetime.now(timezone.utc)
    due = [x for x in items if (_parse_when(x["at"]) or now) <= now]
    if not due:
        return
    item = due[0]
    # Drop it first so a crash or restart never sends the same broadcast twice.
    await _save_scheduled([x for x in items if x["id"] != item["id"]])
    payload, status = await _launch_broadcast(app, item)
    if status != 200:
        logger.warning("Запланированная рассылка %s не запущена: %s", item["id"], payload.get("error"))
        job = _bc_job(app)
        job["message"] = f"Запланированная рассылка не запущена: {payload.get('error')}"


async def _broadcast_scheduler(app: web.Application) -> None:
    while True:
        try:
            await run_due_broadcasts(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Планировщик рассылок")
        await asyncio.sleep(20)


async def _start_broadcast_scheduler(app: web.Application) -> None:
    app["broadcast_scheduler"] = asyncio.create_task(_broadcast_scheduler(app), name="broadcast-scheduler")


async def _stop_broadcast_scheduler(app: web.Application) -> None:
    task = app.get("broadcast_scheduler")
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def api_broadcast(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    job = _bc_job(request.app)
    audiences = {}
    if request.method == "GET" or not job.get("running"):
        audiences = await db.broadcast_audience_counts()
    if request.method == "GET":
        extra = {"audiences": audiences} if audiences else {}
        if not job.get("running"):
            extra["previews"] = {
                "invite": _broadcast_template_preview("invite"),
                "unused": _broadcast_template_preview("unused"),
                "gift3": _broadcast_template_preview("gift3"),
                "referral_news": _broadcast_template_preview("referral_news"),
                "gift_ny": _broadcast_template_preview("gift_ny"),
                "friend_nft": _broadcast_template_preview("friend_nft"),
                "browser": _broadcast_template_preview("browser"),
            }
        extra["scheduled"] = await _load_scheduled()
        return web.json_response({"ok": True, **job, **extra})
    body = await request.json()
    cancel_id = str(body.get("cancel_scheduled") or "").strip()
    if cancel_id:
        items = await _load_scheduled()
        left = [x for x in items if x["id"] != cancel_id]
        if len(left) == len(items):
            return web.json_response({"ok": False, "error": "Запланированная рассылка не найдена"}, status=404)
        await _save_scheduled(left)
        return web.json_response({"ok": True, "scheduled": left})
    if body.get("scheduled_at"):
        when = _parse_when(body.get("scheduled_at"))
        now = datetime.now(timezone.utc)
        if when is None:
            return web.json_response({"ok": False, "error": "Укажите дату и время"}, status=400)
        if when <= now + timedelta(seconds=30):
            return web.json_response({"ok": False, "error": "Время отправки уже прошло"}, status=400)
        if when > now + timedelta(days=SCHEDULE_MAX_DAYS):
            return web.json_response({"ok": False, "error": f"Не дальше чем на {SCHEDULE_MAX_DAYS} дней вперёд"}, status=400)
        spec, error = _check_broadcast(body)
        error = error or await _template_off(spec["template"])
        if error:
            return web.json_response({"ok": False, "error": error}, status=400)
        import secrets
        item = {"id": secrets.token_hex(6), "at": when.astimezone(timezone.utc).isoformat(),
                "title": _broadcast_title(spec["template"]), **spec}
        items = await _load_scheduled()
        if len(items) >= 20:
            return web.json_response({"ok": False, "error": "Не больше 20 запланированных рассылок"}, status=400)
        items.append(item)
        await _save_scheduled(items)
        return web.json_response({"ok": True, "scheduled": await _load_scheduled(), "planned": item})
    if body.get("rest_of"):
        try:
            rest, error = await _rest_spec(int(body["rest_of"]))
        except (TypeError, ValueError):
            rest, error = None, "Рассылка не найдена"
        if error:
            return web.json_response({"ok": False, "error": error}, status=400)
        body = rest
    payload, status = await _launch_broadcast(request.app, body)
    if status == 200:
        payload["audiences"] = audiences
    return web.json_response(payload, status=status)


async def api_broadcast_builtin(request: web.Request) -> web.StreamResponse:
    """A template's own clip, for the preview in the admin."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app.broadcast_media import BUILTIN
    path = BUILTIN.get(request.match_info["name"])
    if not path or not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


async def api_broadcast_media(request: web.Request) -> web.Response:
    """Multipart «file» (+ «as_gif»=1 to send a video as a looping GIF); returns {id, kind} for the broadcast."""
    denied = _need_auth(request)
    if denied:
        return denied
    from app.broadcast_media import MAX_BYTES, store
    reader = await request.multipart()
    data, filename, as_gif = b"", "", False
    async for part in reader:
        if part.name == "as_gif":
            as_gif = (await part.text()).strip() in {"1", "true", "on"}
        elif part.name == "file":
            filename = part.filename or ""
            chunks, size = [], 0
            while chunk := await part.read_chunk(1 << 16):
                size += len(chunk)
                if size > MAX_BYTES:
                    return web.json_response({"ok": False, "error": "Файл больше 50 МБ — Telegram не примет его от бота"}, status=400)
                chunks.append(chunk)
            data = b"".join(chunks)
    try:
        media = await asyncio.to_thread(store, data, filename, as_gif)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, "media": media})


async def api_referral_settings(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        return web.json_response(await save_referral_settings(await request.json()))
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception:
        logger.exception("Не удалось сохранить реферальную программу")
        return web.json_response({"ok": False, "error": "Не удалось сохранить реферальную программу"}, status=500)


async def api_settings(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    if request.method == "GET":
        from app.live import get_live_chat_hint

        data = shop_snapshot()
        data["live_chat_hint"] = await get_live_chat_hint()
        return web.json_response(data)
    old_brand = (get_settings().brand_name or "").strip()
    try:
        body = await request.json()
        data = await save_shop_overlay(body)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception:
        logger.exception("Не удалось сохранить настройки")
        return web.json_response({"ok": False, "error": "Не удалось сохранить"}, status=500)
    new_brand = (get_settings().brand_name or "").strip()[:64]
    bot = request.app.get("bot")
    if bot:
        from app import ton
        await ton.sync_bot_commands(bot)
    if bot and new_brand and new_brand != old_brand:
        try:
            await bot.set_my_name(name=new_brand)
        except Exception:
            logger.warning("Не удалось сменить имя бота в Telegram на «%s»", new_brand)
    from app.live import get_live_chat_hint

    data["live_chat_hint"] = await get_live_chat_hint()
    return web.json_response(data)


async def api_flags(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    if request.method == "GET":
        flags = await db.get_flags()
        return web.json_response({"ok": True, **flags, "maintenance_has_photo": has_photo()})
    body = await request.json()
    if "maintenance" in body:
        turning_on = bool(body.get("maintenance"))
        was_on = await db.flag_on("maintenance")
        if turning_on and not was_on:
            text = str(body.get("message") or "").strip()
            if not text:
                text = (await db.get_kv("maintenance_notice")).strip()
            if not text:
                return web.json_response(
                    {"ok": False, "error": "Сохраните текст оповещения"},
                    status=400,
                )
            if len(text) > 3500:
                return web.json_response({"ok": False, "error": "Текст слишком длинный"}, status=400)
            await db.set_kv("maintenance_notice", text)
            await db.set_flag("maintenance", True)
            flags = await db.get_flags()
            return web.json_response({"ok": True, **flags, "maintenance_has_photo": has_photo()})
        await db.set_flag("maintenance", turning_on)
    if "billing_paused" in body:
        await db.set_flag("billing_paused", bool(body.get("billing_paused")))
    if "payment_nudge" in body:
        await db.set_flag("payment_nudge", bool(body.get("payment_nudge")))
    if "trial_nudge" in body:
        await db.set_flag("trial_nudge", bool(body.get("trial_nudge")))
    if "invite_nudge" in body:
        await db.set_flag("invite_nudge", bool(body.get("invite_nudge")))
    if "info_nudge" in body:
        await db.set_flag("info_nudge", bool(body.get("info_nudge")))
    if "story_nudge" in body:
        await db.set_flag("story_nudge", False)
    if "legal_nudge" in body:
        await db.set_flag("legal_nudge", bool(body.get("legal_nudge")))
    flags = await db.get_flags()
    return web.json_response({"ok": True, **flags, "maintenance_has_photo": has_photo()})


async def api_ton(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import ton
    return web.json_response({"ok": True, **await ton.admin_list()})


async def api_ton_scan(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    from app import ton
    try:
        credited = await ton.scan(bot=request.app["bot"], rw=request.app.get("rw"), min_interval=0)
    except Exception as exc:
        logger.warning("Manual TON scan failed", exc_info=True)
        return web.json_response({"ok": False, "error": f"Toncenter недоступен: {type(exc).__name__}"}, status=502)
    return web.json_response({"ok": True, "credited": credited, **await ton.admin_list()})


async def api_backups(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    wait = seconds_until_msk_0001()
    return web.json_response(
        {
            "ok": True,
            "items": list_backups(),
            "next_in_sec": int(wait),
            "keep_days": get_settings().backup_keep_days,
        }
    )


async def api_backup_create(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    try:
        result = await create_backup(reason="админка")
    except Exception as exc:
        logger.exception("Ручной бэкап не удался")
        return web.json_response({"ok": False, "error": str(exc)[:300]}, status=500)
    return web.json_response(result)


async def api_backup_delete(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    body = await request.json()
    try:
        if body.get("action") == "prune":
            deleted = prune_old_backups()
        else:
            delete_backup(str(body.get("name") or ""))
            deleted = 1
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except OSError:
        logger.exception("Не удалось удалить бэкап")
        return web.json_response({"ok": False, "error": "Не удалось удалить файл"}, status=500)
    return web.json_response({"ok": True, "deleted": deleted, "items": list_backups()})


async def api_backup_file(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    path = backup_path(str(request.match_info["name"]))
    if not path:
        return web.json_response({"ok": False, "error": "Файл не найден"}, status=404)
    return web.FileResponse(
        path,
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
    )


async def api_backup_restore(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    filename = "dump.sql"
    data = b""
    ctype = request.content_type or ""
    try:
        if ctype.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                field = await reader.next()
                if field is None:
                    break
                if field.name != "file":
                    continue
                filename = field.filename or "dump.sql"
                data = await field.read()
                break
        else:
            body = await request.json()
            source = backup_path(str(body.get("name") or ""))
            if not source:
                return web.json_response({"ok": False, "error": "Файл бэкапа не найден"}, status=404)
            filename = source.name
            data = source.read_bytes()
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    if not data:
        return web.json_response({"ok": False, "error": "Прикрепите файл .sql или .sql.gz"}, status=400)
    if len(data) > MAX_UPLOAD:
        return web.json_response({"ok": False, "error": "Файл больше 80 МБ"}, status=400)
    try:
        result = await restore_backup(data, filename)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    except Exception as exc:
        logger.exception("Импорт бэкапа не удался")
        return web.json_response({"ok": False, "error": str(exc)[:800]}, status=500)
    return web.json_response(result)


async def api_maintenance_save(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    ctype = request.content_type or ""
    text = ""
    photo = b""
    filename = "photo.jpg"
    if ctype.startswith("multipart/"):
        reader = await request.multipart()
        while True:
            field = await reader.next()
            if field is None:
                break
            if field.name == "message":
                text = (await field.text()).strip()
            elif field.name == "file":
                filename = field.filename or "photo.jpg"
                photo = await field.read()
    else:
        body = await request.json()
        text = str(body.get("message") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "Введите текст оповещения"}, status=400)
    if len(text) > 3500:
        return web.json_response({"ok": False, "error": "Текст слишком длинный"}, status=400)
    await db.set_kv("maintenance_notice", text)
    if photo:
        try:
            await save_photo(photo, filename)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
    flags = await db.get_flags()
    return web.json_response({"ok": True, **flags, "maintenance_has_photo": has_photo()})


async def api_maintenance_photo(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    if request.method == "DELETE":
        await clear_photo()
        return web.json_response({"ok": True, "maintenance_has_photo": False})
    path = photo_path()
    if not path:
        return web.json_response({"ok": False, "error": "Картинка не загружена"}, status=404)
    ctype = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }.get(path.suffix.lower(), "application/octet-stream")
    return web.FileResponse(path, headers={"Content-Type": ctype, "Cache-Control": "no-store"})


SUB_CHUNK = 100


def _new_sub_job() -> dict:
    return {
        "running": False,
        "apply_squads": False,
        "revoke": False,
        "total": 0,
        "done": 0,
        "failed": 0,
        "error": None,
        "notified": 0,
        "message": "",
    }


def _sub_job(app: web.Application) -> dict:
    job = app.get("sub_replace_job")
    if not isinstance(job, dict):
        job = _new_sub_job()
        app["sub_replace_job"] = job
    return job


def _chunks(items: list, size: int):
    for i in range(0, len(items), size):
        yield items[i : i + size]


async def _panel_user_for_account(rw: RemnawaveClient, account: dict) -> dict | None:
    user = None
    if account.get("remnawave_id") is not None:
        user = await rw.get_user_by_id(int(account["remnawave_id"]))
    if not user and account.get("remnawave_uuid"):
        user = await rw.get_user_by_id(str(account["remnawave_uuid"]))
    return user


async def _persist_subscription(telegram_id: int, panel: dict, account: dict) -> tuple[str, str]:
    url = str(panel.get("subscriptionUrl") or "")
    title = str(account.get("title") or "")
    panel_id = panel.get("id")
    local = await db.get_user(telegram_id)
    if local and panel_id is not None and local.get("remnawave_id") is not None:
        if int(local["remnawave_id"]) == int(panel_id):
            await db.save_panel_snapshot(telegram_id, panel)
    if panel_id is not None:
        device_title = await db.save_device_subscription(int(panel_id), panel)
        if device_title:
            title = device_title
    return title, url


async def _replace_one(
    rw: RemnawaveClient,
    account: dict,
    apply_squads: bool,
    revoke: bool,
    squads: list[str],
) -> tuple[str, str]:
    user = await _panel_user_for_account(rw, account)
    if not user:
        raise RemnawaveError("Учётка в панели не найдена")
    if apply_squads and squads:
        await rw.update_user(user, {"activeInternalSquads": squads})
    if revoke:
        user = await rw.revoke_subscription(user)
    return await _persist_subscription(int(account["telegram_id"]), user, account)


async def _notify_reissued(bot: Bot, by_user: dict[int, list[tuple[str, str]]]) -> int:
    sent = 0
    for telegram_id, links in by_user.items():
        if await db.user_is_blocked(telegram_id):
            continue
        seen: set[str] = set()
        unique: list[tuple[str, str]] = []
        for title, url in links:
            key = url or title
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append((title, url))
        try:
            from app.widgets_care import notify_new_key
            await notify_new_key(bot, telegram_id, unique)
            sent += 1
        except Exception:
            logger.debug("Не удалось написать о перевыпуске %s", telegram_id, exc_info=True)
        await asyncio.sleep(0.035)
    return sent


async def _sync_links_from_panel(
    rw: RemnawaveClient, accounts: list[dict]
) -> dict[int, list[tuple[str, str]]]:
    by_user: dict[int, list[tuple[str, str]]] = {}
    for account in accounts:
        telegram_id = int(account["telegram_id"])
        try:
            user = await _panel_user_for_account(rw, account)
            if not user:
                continue
            title, url = await _persist_subscription(telegram_id, user, account)
            by_user.setdefault(telegram_id, []).append((title, url))
        except Exception:
            logger.exception("Не удалось обновить ссылку в ЛК для %s", account)
    return by_user


async def _reissue_user_subscriptions(rw: RemnawaveClient, telegram_id: int) -> list[tuple[str, str]]:
    ids = await db.list_panel_ids_for_user(telegram_id)
    if not ids:
        raise RemnawaveError("Нет подписки в панели")
    links: list[tuple[str, str]] = []
    for panel_id in ids:
        panel = await rw.get_user_by_id(panel_id)
        if not panel:
            continue
        panel = await rw.revoke_subscription(panel)
        title, url = await _persist_subscription(
            telegram_id, panel, {"title": "", "remnawave_id": panel_id}
        )
        links.append((title, url))
    if not links:
        raise RemnawaveError("Учётка в панели не найдена")
    return links


async def _try_bulk_ids(
    rw: RemnawaveClient,
    ids: list[int],
    apply_squads: bool,
    revoke: bool,
    squads: list[str],
) -> bool:
    if not ids:
        return True
    try:
        if apply_squads:
            for chunk in _chunks(ids, SUB_CHUNK):
                await rw.bulk_update_squads(chunk, squads)
        if revoke:
            for chunk in _chunks(ids, SUB_CHUNK):
                await rw.bulk_revoke_subscription(chunk)
        return True
    except RemnawaveError:
        logger.exception("Массовая замена подписок через bulk API не удалась, иду по одной")
        return False


async def _run_replace_job(app: web.Application, apply_squads: bool, revoke: bool) -> None:
    job = _sub_job(app)
    rw: RemnawaveClient = app["rw"]
    squads = get_settings().squad_uuids
    try:
        job["message"] = "Жду очередь панели"
        async with runtime.panel_cron_lock():
            job["message"] = "Идёт замена"
            accounts = await db.list_panel_accounts()
            job["total"] = len(accounts)
            if not accounts:
                job["message"] = "Нет учёток в панели"
                return
            ids = [int(a["remnawave_id"]) for a in accounts if a.get("remnawave_id") is not None]
            uuid_only = [a for a in accounts if a.get("remnawave_id") is None]
            bulk_ok = await _try_bulk_ids(rw, ids, apply_squads, revoke, squads)
            if bulk_ok:
                job["done"] = len(ids)
                rest = uuid_only
            else:
                rest = accounts
                job["done"] = 0
            by_user: dict[int, list[tuple[str, str]]] = {}
            for account in rest:
                try:
                    title, url = await _replace_one(rw, account, apply_squads, revoke, squads)
                    job["done"] += 1
                    if revoke:
                        by_user.setdefault(int(account["telegram_id"]), []).append((title, url))
                except Exception:
                    job["failed"] += 1
                    logger.exception("Не удалось заменить подписку для %s", account)
            if revoke:
                if bulk_ok:
                    synced = await _sync_links_from_panel(rw, [a for a in accounts if a.get("remnawave_id") is not None])
                    for telegram_id, links in synced.items():
                        by_user.setdefault(telegram_id, []).extend(links)
                bot: Bot = app["bot"]
                job["notified"] = await _notify_reissued(bot, by_user)
            parts = [f"Готово: {job['done']} из {job['total']}"]
            if job["failed"]:
                parts.append(f"ошибок {job['failed']}")
            if revoke:
                parts.append(f"уведомлений {job['notified']}")
            job["message"] = ", ".join(parts)
    except Exception as exc:
        logger.exception("Сбой массовой замены подписок")
        job["error"] = str(exc)
        job["message"] = f"Сбой: {exc}"
    finally:
        job["running"] = False


async def api_replace_subscriptions(request: web.Request) -> web.Response:
    denied = _need_auth(request)
    if denied:
        return denied
    job = _sub_job(request.app)
    if request.method == "GET":
        return web.json_response({"ok": True, **job})
    if job.get("running"):
        return web.json_response({"ok": False, "error": "Уже выполняется", **job}, status=409)
    body = await request.json()
    apply_squads = bool(body.get("apply_squads"))
    revoke = bool(body.get("revoke"))
    if not apply_squads and not revoke:
        return web.json_response(
            {"ok": False, "error": "Включите сквады и/или перевыпуск ссылок"},
            status=400,
        )
    if apply_squads and not get_settings().squad_uuids:
        return web.json_response(
            {"ok": False, "error": "В .env пустой REMNAWAVE_SQUAD_UUIDS"},
            status=400,
        )
    job.update(_new_sub_job())
    job["running"] = True
    job["apply_squads"] = apply_squads
    job["revoke"] = revoke
    job["message"] = "Запущено"
    asyncio.create_task(_run_replace_job(request.app, apply_squads, revoke))
    return web.json_response({"ok": True, **job})


def mount_admin(app: web.Application) -> None:
    app.on_startup.append(_load_sessions_from)
    app.on_startup.append(_start_broadcast_scheduler)
    app.on_cleanup.append(_stop_broadcast_scheduler)
    app.router.add_get("/admin", admin_redirect)
    app.router.add_get("/admin/", admin_index)
    app.router.add_get("/admin/stats", admin_index)
    app.router.add_get("/admin/promo", admin_index)
    app.router.add_get("/admin/api/build", api_admin_build)
    app.router.add_post("/admin/api/login", api_login)
    app.router.add_post("/admin/api/logout", api_logout)
    app.router.add_get("/admin/api/session", api_session)
    app.router.add_get("/admin/api/stats", api_stats)
    app.router.add_post("/admin/api/export.xlsx", api_export_xlsx)
    app.router.add_get("/admin/api/badges", api_badges)
    app.router.add_get("/admin/api/statistics/winback", api_winback_statistics)
    app.router.add_get("/admin/api/statistics", api_statistics)
    app.router.add_get("/admin/api/statistics/churn", api_churn)
    app.router.add_get("/admin/api/statistics/leads", api_leads)
    app.router.add_get("/admin/api/finance/metrics", api_revenue_metrics)
    app.router.add_get("/admin/api/finance/fees/cispay", api_cispay_fees)
    app.router.add_get("/admin/api/dashboard", api_dashboard)
    app.router.add_get("/admin/api/activity", api_activity)
    app.router.add_get(r"/admin/api/users/{telegram_id:\d+}", api_user_one)
    app.router.add_get(r"/admin/api/users/{telegram_id:\d+}/avatar", api_user_avatar)
    app.router.add_get("/admin/api/users/{telegram_id}/timeline", api_user_timeline)
    app.router.add_get("/admin/api/users", api_users)
    app.router.add_get("/admin/api/users/{telegram_id}/devices", api_user_devices)
    app.router.add_post("/admin/api/users/{telegram_id}/devices/{device_id}/reissue", api_device_reissue)
    app.router.add_post("/admin/api/users/bulk", api_users_bulk)
    app.router.add_get("/admin/api/referrals", api_referrals)
    app.router.add_get("/admin/api/ads", api_ad_links)
    app.router.add_post("/admin/api/ads", api_ad_links)
    app.router.add_post("/admin/api/ads/{link_id}/archive", api_ad_link_archive)
    app.router.add_post("/admin/api/ads/{link_id}/spend", api_ad_link_spend)
    app.router.add_get("/admin/api/partners", api_partners)
    app.router.add_post("/admin/api/partners", api_partners)
    app.router.add_post("/admin/api/partners/{partner_id}/revoke", api_partner_revoke)
    app.router.add_get("/admin/api/story-stats", api_story_stats)
    app.router.add_get("/admin/api/promos", api_promo_codes)
    app.router.add_get("/admin/api/payouts", api_payouts)
    app.router.add_post("/admin/api/payouts/{payout_id}", api_payout_resolve)
    app.router.add_get("/admin/api/finance", api_finance)
    app.router.add_get("/admin/api/revenue-forecast", api_revenue_forecast)
    app.router.add_get("/admin/api/orders", api_orders)
    app.router.add_get(r"/admin/api/orders/{key:(order|ton|stars):[^/]+}", api_order_one)
    app.router.add_get("/admin/api/users/{telegram_id}/messages", api_user_messages)
    app.router.add_get("/admin/api/messages", api_messages)
    app.router.add_post("/admin/api/messages/retry-failed", api_messages_retry_failed)
    app.router.add_post("/admin/api/messages/{msg_id}/retry", api_message_retry)
    app.router.add_get("/admin/api/tickets", api_tickets)
    app.router.add_get("/admin/api/tickets/files/{att_id}", api_ticket_file)
    app.router.add_get("/admin/api/tickets/{ticket_id}", api_ticket_one)
    app.router.add_get("/admin/api/tickets/{ticket_id}/client", api_ticket_client)
    app.router.add_post("/admin/api/tickets/{ticket_id}", api_ticket_act)
    app.router.add_get("/admin/api/billing", api_billing)
    app.router.add_get("/admin/api/settings", api_settings)
    app.router.add_post("/admin/api/settings", api_settings)
    app.router.add_post("/admin/api/settings/referrals", api_referral_settings)
    app.router.add_post("/admin/api/users/purge-bot-blockers", api_purge_bot_blockers)
    app.router.add_get("/admin/api/users/deleted-accounts", api_deleted_accounts)
    app.router.add_post("/admin/api/users/purge-deleted-accounts", api_purge_deleted_accounts)
    app.router.add_post("/admin/api/users/{telegram_id}/grant", api_grant)
    app.router.add_post("/admin/api/users/{telegram_id}/balance", api_balance)
    app.router.add_post("/admin/api/users/{telegram_id}/trial-reset", api_trial_reset)
    app.router.add_post("/admin/api/users/{telegram_id}/message", api_message)
    app.router.add_post("/admin/api/users/{telegram_id}/cabinet-link", api_cabinet_link)
    app.router.add_post("/admin/api/users/{telegram_id}/delete", api_delete_user)
    app.router.add_get("/admin/api/region-filter", api_region_filter)
    app.router.add_post("/admin/api/region-filter", api_region_filter)
    app.router.add_post("/admin/api/users/{telegram_id}/block", api_block_user)
    app.router.add_post("/admin/api/users/{telegram_id}/billing-pause", api_user_billing_pause)
    app.router.add_post("/admin/api/users/{telegram_id}/gift-unlimited", api_user_gift_unlimited)
    app.router.add_get("/admin/api/users/{telegram_id}/cases", api_user_cases)
    app.router.add_get("/admin/api/users/{telegram_id}/node-logs", api_user_node_logs)
    app.router.add_post("/admin/api/users/{telegram_id}/node-logs", api_user_node_logs)
    app.router.add_post("/admin/api/users/{telegram_id}/cases", api_user_cases)
    app.router.add_get("/admin/api/flags", api_flags)
    app.router.add_post("/admin/api/flags", api_flags)
    app.router.add_get("/admin/api/subscriptions/replace", api_replace_subscriptions)
    app.router.add_post("/admin/api/subscriptions/replace", api_replace_subscriptions)
    app.router.add_post("/admin/api/maintenance", api_maintenance_save)
    app.router.add_get("/admin/api/maintenance/photo", api_maintenance_photo)
    app.router.add_delete("/admin/api/maintenance/photo", api_maintenance_photo)
    app.router.add_get("/admin/api/broadcast-results", api_broadcast_results)
    app.router.add_get("/admin/api/experiments", api_experiments)
    app.router.add_post("/admin/api/experiments", api_experiments)
    app.router.add_post("/admin/api/experiments/{exp_id}/stop", api_experiment_stop)
    app.router.add_get("/admin/api/auto-gift", api_auto_gift)
    app.router.add_get("/admin/api/gift-test", api_gift_test)
    app.router.add_post("/admin/api/gift-test", api_gift_test)
    app.router.add_post("/admin/api/auto-gift", api_auto_gift)
    app.router.add_get("/admin/api/tg-ads", api_tg_ads)
    app.router.add_post("/admin/api/tg-ads", api_tg_ads)
    app.router.add_get("/admin/api/tg-ads/{what}", api_tg_cabinet)
    app.router.add_post("/admin/api/tg-ads/{what}", api_tg_cabinet)
    app.router.add_get("/admin/api/sharing-check", api_sharing_check)
    app.router.add_post("/admin/api/sharing-check", api_sharing_check)
    app.router.add_get("/admin/api/install-test", api_install_test)
    app.router.add_get("/admin/api/welcome-test", api_welcome_test)
    app.router.add_post("/admin/api/welcome-test", api_welcome_test)
    app.router.add_post("/admin/api/install-test", api_install_test)
    app.router.add_get("/admin/api/autopay", api_autopay)
    app.router.add_get("/admin/api/users/{telegram_id}/autopay", api_user_autopay)
    app.router.add_post("/admin/api/users/{telegram_id}/autopay", api_user_autopay)
    app.router.add_get("/admin/api/frog-test", api_frog_test)
    app.router.add_post("/admin/api/frog-test", api_frog_test)
    app.router.add_get("/admin/api/expenses", api_expenses)
    app.router.add_post("/admin/api/expenses", api_expenses)
    app.router.add_post("/admin/api/expenses/notify", api_expenses_notify)
    app.router.add_post(r"/admin/api/expenses/{expense_id:\d+}", api_expense_act)
    app.router.add_post(r"/admin/api/expenses/{expense_id:\d+}/{action}", api_expense_act)
    app.router.add_get("/admin/api/friend-nft", api_friend_nft)
    app.router.add_post("/admin/api/friend-nft", api_friend_nft)
    app.router.add_get("/admin/api/broadcast", api_broadcast)
    app.router.add_post("/admin/api/broadcast", api_broadcast)
    app.router.add_post("/admin/api/broadcast/media", api_broadcast_media)
    app.router.add_get("/admin/api/broadcast/builtin/{name}", api_broadcast_builtin)
    app.router.add_get("/admin/api/backups", api_backups)
    app.router.add_get("/admin/api/ton", api_ton)
    app.router.add_post("/admin/api/ton/scan", api_ton_scan)
    app.router.add_post("/admin/api/backups", api_backup_create)
    app.router.add_post("/admin/api/backups/restore", api_backup_restore)
    app.router.add_post("/admin/api/backups/delete", api_backup_delete)
    app.router.add_get("/admin/api/backups/{name}", api_backup_file)
    app.router.add_static("/admin/static", ADMIN_DIR)
