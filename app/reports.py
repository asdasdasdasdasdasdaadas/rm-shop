from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from html import escape
from typing import Any

from aiogram import Bot

from app import db
from app.billing import expire_human
from app.config import get_settings
from app.remnawave import (
    RemnawaveClient,
    fetch_user_diagnostics,
    is_subscription_active,
    panel_user_key,
    parse_expire,
)
from app.sync import fetch_panel

TG_LIMIT = 3500


class ReportCooldown(Exception):
    def __init__(self, wait_sec: int) -> None:
        self.wait_sec = wait_sec
        super().__init__("cooldown")


def _dt(value) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _clip_context(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    text = json.dumps(raw, ensure_ascii=False, default=str)
    if len(text) > 20000:
        return {"_truncated": True, "preview": text[:8000]}
    return raw


def _ago(value) -> str:
    dt = _dt(value)
    if not dt:
        return "никогда"
    delta = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
    sec = int(delta.total_seconds())
    if sec < 0:
        return "только что"
    if sec < 60:
        return f"{sec} с назад"
    if sec < 3600:
        return f"{sec // 60} мин назад"
    if sec < 86400:
        return f"{sec // 3600} ч назад"
    return f"{sec // 86400} дн назад"


def _guess(local: dict | None, devices: list[dict], panels: list[dict], flags: dict) -> list[str]:
    reasons: list[str] = []
    if flags.get("blocked"):
        reasons.append("Пользователь заблокирован в магазине")
    if flags.get("maintenance"):
        reasons.append("Сейчас включены техработы")
    if flags.get("billing_paused"):
        reasons.append("Тарификация на паузе")
    if flags.get("user_billing_paused"):
        reasons.append("Тарификация отключена этому пользователю")
    if not devices:
        reasons.append("В кабинете нет устройств")
    if local and int(local.get("balance_rub") or 0) <= 0 and devices:
        reasons.append("Баланс 0, устройства могут быть отключены")
    if not panels:
        reasons.append("В Remnawave нет учётки")
        return reasons
    for panel in panels:
        status = str(panel.get("status") or "").upper()
        title = panel.get("username") or panel.get("id") or "учётка"
        if status == "DISABLED":
            reasons.append(f"{title}: статус DISABLED")
        elif status == "EXPIRED":
            reasons.append(f"{title}: статус EXPIRED")
        elif status == "LIMITED":
            reasons.append(f"{title}: лимит трафика")
        elif not is_subscription_active(panel):
            reasons.append(f"{title}: подписка неактивна")
        expire = parse_expire(panel.get("expireAt"))
        if expire and expire <= datetime.now(timezone.utc):
            reasons.append(f"{title}: срок вышел {expire_human(panel)}")
        traffic = panel.get("userTraffic") if isinstance(panel.get("userTraffic"), dict) else {}
        online = traffic.get("onlineAt") or panel.get("onlineAt")
        first = traffic.get("firstConnectedAt") or panel.get("firstConnectedAt")
        if not first and not online:
            reasons.append(f"{title}: ни разу не подключался к ноде")
        elif online:
            dt = _dt(online)
            if dt and (datetime.now(timezone.utc) - dt).total_seconds() > 3600:
                reasons.append(f"{title}: последний онлайн {_ago(online)}")
        if not traffic.get("lastConnectedNodeUuid") and not panel.get("lastConnectedNodeUuid"):
            reasons.append(f"{title}: нет lastConnectedNodeUuid")
    if not reasons:
        reasons.append("Панель видит активную подписку — смотреть клиент, ноду и HWID")
    return reasons


def _chunks(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    size = 0
    for line in text.split("\n"):
        add = len(line) + 1
        if size + add > TG_LIMIT and buf:
            parts.append("\n".join(buf))
            buf = [line]
            size = add
        else:
            buf.append(line)
            size += add
    if buf:
        parts.append("\n".join(buf))
    return parts or [text[:TG_LIMIT]]


async def _load_panels(rw: RemnawaveClient, telegram_id: int) -> list[dict]:
    seen: set[str] = set()
    panels: list[dict] = []
    for panel_id in await db.list_panel_ids_for_user(telegram_id):
        try:
            user = await rw.get_user_by_id(panel_id)
        except Exception:
            user = None
        if not user:
            continue
        key = panel_user_key(user) or str(user.get("id"))
        if key in seen:
            continue
        seen.add(key)
        panels.append(user)
    if not panels:
        try:
            user = await fetch_panel(rw, telegram_id, force=True)
        except Exception:
            user = None
        if user:
            panels.append(user)
    return panels


async def submit_vpn_report(
    bot: Bot,
    rw: RemnawaveClient,
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    client_context: dict | None = None,
) -> dict:
    settings = get_settings()
    last = await db.last_vpn_report_at(telegram_id)
    last_dt = _dt(last)
    if last_dt:
        wait = timedelta(seconds=settings.vpn_report_cooldown_sec) - (datetime.now(timezone.utc) - last_dt)
        if wait.total_seconds() > 0:
            raise ReportCooldown(int(wait.total_seconds()))

    await db.upsert_user(telegram_id, username, first_name, entry="report")
    local = await db.get_user(telegram_id)
    devices = await db.list_devices(telegram_id)
    flags = {
        "maintenance": await db.flag_on("maintenance"),
        "billing_paused": await db.flag_on("billing_paused"),
        "user_billing_paused": bool((local or {}).get("billing_paused_at")),
        "blocked": bool((local or {}).get("blocked_at")),
    }
    ctx = _clip_context(client_context)
    panels = await _load_panels(rw, telegram_id)
    diags: list[dict] = []
    for panel in panels:
        try:
            diags.append(await fetch_user_diagnostics(rw, panel))
        except Exception as exc:
            diags.append({"user": panel, "error": str(exc)})

    reasons = _guess(local, devices, panels, flags)
    now = datetime.now().astimezone().strftime("%d.%m.%Y %H:%M:%S")
    name = first_name or "—"
    expire = _dt((panels[0] or {}).get("expireAt")) if panels else _dt((local or {}).get("expire_at"))
    status = str((panels[0] or {}).get("status") or (local or {}).get("panel_status") or "")
    sub_url = (panels[0] or {}).get("subscriptionUrl") or (local or {}).get("subscription_url") or ""
    uuid = str((panels[0] or {}).get("uuid") or (local or {}).get("remnawave_uuid") or "") or None

    payload = {
        "when": now,
        "who": {
            "telegram_id": telegram_id,
            "username": username,
            "first_name": first_name,
        },
        "why": reasons,
        "shop": {
            "local": {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in (local or {}).items()},
            "devices": [
                {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in item.items()}
                for item in devices
            ],
            "flags": flags,
        },
        "client": ctx,
        "remnawave": diags,
    }

    saved = await db.save_vpn_report(
        telegram_id,
        username,
        first_name,
        expire,
        status or None,
        sub_url or None,
        uuid,
        payload,
    )

    today = await db.count_vpn_reports_today()
    who = escape(name)
    if username:
        who += f" (@{escape(username)})"
    text = f"<b>VPN: +1</b>\nСегодня: {today}\n{who} · {telegram_id}"
    for admin_id in settings.admin_id_set:
        try:
            await bot.send_message(admin_id, text)
        except Exception:
            continue
    return saved
