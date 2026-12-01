from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from html import escape

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions

from app import db, runtime
from app.config import get_settings
from app.remnawave import (
    PANEL_LEASE_DAYS,
    PANEL_LEASE_REFRESH_HOURS,
    RemnawaveClient,
    RemnawaveError,
    is_subscription_active,
    iso_expire,
    panel_lease_until,
)
from app.trust import collect_due_trusts
from app.notices import notice_text
from app.reminder_tracking import send_reminder
from app.texts import rub_text
from app.tg_err import fail_extra

logger = logging.getLogger("rm-shop.balance")
CABINET_LINK_DAYS = 10


BILL_PERIOD = timedelta(hours=24)


def _lease_until() -> datetime:
    return panel_lease_until()


def _billed_recently(last_billed_at, last_billed_on=None) -> bool:
    if last_billed_at is None and last_billed_on is None:
        return False
    dt = last_billed_at
    if dt is None:
        if isinstance(last_billed_on, datetime):
            dt = last_billed_on
        else:
            dt = datetime.combine(last_billed_on, datetime.min.time(), tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return datetime.now(timezone.utc) < dt + BILL_PERIOD


async def _offer_browser(tg_id: int) -> bool:
    """Mention the browser cabinet only to someone who has never logged in there, and only if it is served."""
    from app.cabinet_login import site_url
    if not site_url():
        return False
    try:
        return not await db.has_cabinet_session(tg_id)
    except Exception:
        return False


async def _notify_empty(bot: Bot | None, tg_id: int, price: int, warned: set[int]) -> None:
    if not bot or tg_id in warned:
        return
    warned.add(tg_id)
    if not await db.nudge_delivery_allowed(tg_id, "low_balance"):
        return
    if await db.claim_low_balance_notice(tg_id):
        from app.autopay import offer_ok
        from app.balance_notifications import balance_keyboard, with_autopay
        from app import trial_week
        body = await trial_week.ended_text(tg_id) or notice_text("low_balance", price=rub_text(price))
        from app.trust import promise_available
        promise = await promise_available(tg_id)
        browser = await _offer_browser(tg_id)
        if browser:
            body = f"{body}\n\n{notice_text('low_balance_browser')}"
        try:
            from app.quick_pay import with_sbp
            markup = with_autopay(balance_keyboard(promise=promise, browser=browser), await offer_ok(tg_id))
            await send_reminder(bot, tg_id, body, kind="low_balance", title="Мало баланса",
                                reply_markup=with_sbp(markup, tg_id), preserve=True)
            await db.log_bot_message(
                kind="low_balance",
                source="auto",
                telegram_id=tg_id,
                title="Мало баланса",
                body=body,
                status="sent",
            )
        except Exception as exc:
            await db.release_low_balance_notice(tg_id)
            logger.warning("Не удалось отправить «мало баланса» %s", tg_id, exc_info=True)
            await db.log_bot_message(
                kind="low_balance",
                source="auto",
                telegram_id=tg_id,
                title="Мало баланса",
                body=body,
                status="failed",
                extra=fail_extra(exc),
            )


GRACE_NOTE = "Подписка: VPN не выключился, сутки без списания"
TRIAL_NOTE = "Пробная неделя, сутки без списания"


async def _subscription_grace(tg_id: int) -> bool:
    try:
        from app.autopay import grace
        return await grace(tg_id)
    except Exception:
        logger.warning("Подписка: не проверили отсрочку для %s", tg_id, exc_info=True)
        return False


async def _bill_due_device(
    rw: RemnawaveClient,
    bot: Bot | None,
    item: dict,
    price: int,
    paused: bool,
    warned: set[int],
    source: str = "cron",
    pause_note: str = "Пауза тарификации, сутки без списания",
) -> str:
    tg_id = int(item["telegram_id"])
    panel_id = int(item["remnawave_id"])
    device_id = int(item["id"])
    title = str(item.get("title") or "")
    local = await db.get_user(tg_id)
    if local and local.get("trial_waiting_connection"):
        try:
            await rw.enable_panel_user(panel_id)
            await db.mark_devices_billed([device_id], status="ACTIVE", expire_at=_lease_until(), touch_billed=False)
            return "extended"
        except RemnawaveError:
            logger.exception("Не удалось включить устройство с ожидающим подарком %s", device_id)
            return "error"
    if paused:
        try:
            await rw.extend_panel_user(panel_id, PANEL_LEASE_DAYS)
            await db.mark_devices_billed([device_id], status="ACTIVE", expire_at=_lease_until())
            await db.log_billing_event(
                tg_id,
                "pause",
                source=source,
                device_id=device_id,
                device_title=title,
                note=pause_note,
            )
            return "extended"
        except RemnawaveError:
            logger.exception("Не удалось продлить устройство %s при паузе тарификации", item["id"])
            await db.log_billing_event(
                tg_id,
                "error",
                source=source,
                device_id=device_id,
                device_title=title,
                note="Панель не продлила устройство при паузе",
            )
            return "error"
    previous = await db.charge_device_day(tg_id, device_id, price)
    if previous is not None:
        try:
            await rw.extend_panel_user(panel_id, PANEL_LEASE_DAYS)
            await db.mark_devices_billed([device_id], status="ACTIVE", expire_at=_lease_until())
            await db.log_billing_event(
                tg_id,
                "charge",
                source=source,
                amount=-price,
                device_id=device_id,
                device_title=title,
                note="Списание за сутки VPN",
            )
            return "extended"
        except RemnawaveError:
            await db.add_balance_rub(tg_id, price)
            await db.restore_device_billed(device_id, previous)
            logger.exception("Не удалось продлить устройство %s", item["id"])
            await db.log_billing_event(
                tg_id,
                "error",
                source=source,
                device_id=device_id,
                device_title=title,
                note="Панель не продлила, деньги вернули",
            )
            return "error"
    if await _subscription_grace(tg_id):
        return await _bill_due_device(rw, bot, item, price, True, warned, source=source, pause_note=GRACE_NOTE)
    from app import debt_day
    if await debt_day.take(tg_id, price) is not None:
        # «Сутки в долг»: the day is lent once, so the second pass charges it (or switches off if it cannot).
        result = await _bill_due_device(rw, bot, item, price, paused, warned, source=source)
        if result == "extended":
            await debt_day.notify(bot, tg_id, price)
        return result
    try:
        await rw.disable_panel_user(panel_id)
    except RemnawaveError:
        logger.exception("Не удалось отключить устройство %s", item["id"])
        await db.log_billing_event(
            tg_id,
            "error",
            source=source,
            device_id=device_id,
            device_title=title,
            note="Панель не отключила устройство",
        )
        return "error"
    await db.mark_devices_billed([device_id], status="DISABLED", touch_billed=False)
    await db.log_billing_event(
        tg_id,
        "disable",
        source=source,
        device_id=device_id,
        device_title=title,
        note="Не хватило баланса на сутки",
    )
    await _notify_empty(bot, tg_id, price, warned)
    return "disabled"


def _chunks(items: list, size: int):
    n = max(1, int(size))
    for i in range(0, len(items), n):
        yield items[i : i + n]


def _panel_keys(items: list[dict]) -> tuple[list[int], list[str]]:
    pids: list[int] = []
    uuids: list[str] = []
    for item in items:
        if item.get("remnawave_id") is not None:
            pids.append(int(item["remnawave_id"]))
        raw = str(item.get("remnawave_uuid") or "").strip()
        if raw:
            uuids.append(raw)
    return pids, uuids


def _panel_mode(used_bulk: bool, used_one: bool) -> str:
    if used_bulk and used_one:
        return "смешано"
    if used_bulk:
        return "пакет"
    if used_one:
        return "по одному"
    return "нет"


async def _decide_user_devices(devices: list[dict], price: int, paused: bool) -> tuple[list[dict], list[dict]]:
    if not devices:
        return [], []
    if paused:
        return list(devices), []
    balances: list[int] = []
    previous: dict = {}
    paid = await db.take_device_charges(int(devices[0]["telegram_id"]), price, len(devices), balances=balances,
                                        device_ids=[int(item["id"]) for item in devices], previous=previous)
    devices = [dict(item) for item in devices]
    for item, after in zip(devices[:paid], balances):
        item["charge_balance_after"] = after
        item["prev_billed"] = previous.get(int(item["id"]))
    return devices[:paid], devices[paid:]


async def _extend_already_charged(
    rw: RemnawaveClient,
    item: dict,
    price: int,
    paused: bool,
    source: str,
) -> bool:
    tg_id = int(item["telegram_id"])
    panel_id = int(item["remnawave_id"])
    device_id = int(item["id"])
    title = str(item.get("title") or "")
    try:
        await rw.extend_panel_user(panel_id, PANEL_LEASE_DAYS)
        await db.mark_devices_billed([device_id], status="ACTIVE", expire_at=_lease_until())
        await db.log_billing_event(
            tg_id,
            "pause" if paused else "charge",
            source=source,
            amount=0 if paused else -price,
            balance_after=item.get("charge_balance_after") if not paused else None,
            device_id=device_id,
            device_title=title,
            note="Пауза тарификации, сутки без списания" if paused else "Списание за сутки VPN",
        )
    except RemnawaveError:
        if not paused:
            await db.add_balance_rub(tg_id, price)
            await db.restore_device_billed(device_id, item.get("prev_billed"))
        logger.exception("Не удалось продлить устройство %s", device_id)
        await db.log_billing_event(
            tg_id,
            "error",
            source=source,
            device_id=device_id,
            device_title=title,
            note="Панель не продлила устройство при паузе" if paused else "Панель не продлила, деньги вернули",
        )
        return False
    return True


async def _commit_extends(
    rw: RemnawaveClient,
    items: list[dict],
    *,
    price: int,
    paused: bool,
    source: str,
    chunk: int,
    note: str | None = None,
) -> tuple[int, str]:
    if not items:
        return 0, "нет"
    ok = 0
    used_bulk = False
    used_one = False
    kind = "pause" if paused else "charge"
    note = note or ("Пауза тарификации, сутки без списания" if paused else "Списание за сутки VPN")
    amount = 0 if paused else -price
    for part in _chunks(items, chunk):
        pids, uuids = _panel_keys(part)
        try:
            await rw.bulk_refresh_lease(pids, PANEL_LEASE_DAYS, uuids=uuids)
            used_bulk = True
        except RemnawaveError:
            logger.warning("Пакетное продление недоступно, иду по одному (%s шт.)", len(part))
            used_one = True
            for item in part:
                if await _extend_already_charged(rw, item, price, paused, source):
                    ok += 1
            continue
        await db.mark_devices_billed(
            [int(x["id"]) for x in part],
            status="ACTIVE",
            expire_at=_lease_until(),
        )
        await db.log_billing_events(
            [
                {
                    "telegram_id": int(item["telegram_id"]),
                    "kind": kind,
                    "source": source,
                    "amount": amount,
                    "balance_after": item.get("charge_balance_after") if not paused else None,
                    "device_id": int(item["id"]),
                    "device_title": str(item.get("title") or ""),
                    "note": note,
                }
                for item in part
            ]
        )
        ok += len(part)
    return ok, _panel_mode(used_bulk, used_one)


async def _commit_keepalives(
    rw: RemnawaveClient,
    items: list[dict],
    *,
    chunk: int,
) -> tuple[int, str]:
    if not items:
        return 0, "нет"
    ok = 0
    used_bulk = False
    used_one = False
    until = _lease_until()
    for part in _chunks(items, chunk):
        pids, uuids = _panel_keys(part)
        try:
            await rw.bulk_refresh_lease(pids, PANEL_LEASE_DAYS, uuids=uuids)
            used_bulk = True
        except RemnawaveError:
            logger.warning("Пакетное продление оплаченных устройств недоступно, иду по одному (%s шт.)", len(part))
            used_one = True
            for item in part:
                try:
                    await rw.enable_panel_user(int(item["remnawave_id"]))
                except RemnawaveError:
                    logger.exception("Не удалось продлить оплаченное устройство %s", item["id"])
                    await db.log_billing_event(
                        int(item["telegram_id"]),
                        "error",
                        source="cron",
                        device_id=int(item["id"]),
                        device_title=str(item.get("title") or ""),
                        note="Панель не продлила уже оплаченное устройство",
                    )
                    continue
                await db.mark_devices_billed(
                    [int(item["id"])],
                    status="ACTIVE",
                    expire_at=until,
                    touch_billed=False,
                )
                ok += 1
            continue
        await db.mark_devices_billed(
            [int(x["id"]) for x in part],
            status="ACTIVE",
            expire_at=until,
            touch_billed=False,
        )
        ok += len(part)
    return ok, _panel_mode(used_bulk, used_one)


async def _disable_one(
    rw: RemnawaveClient,
    bot: Bot | None,
    item: dict,
    price: int,
    warned: set[int],
    source: str,
) -> bool:
    tg_id = int(item["telegram_id"])
    panel_id = int(item["remnawave_id"])
    device_id = int(item["id"])
    title = str(item.get("title") or "")
    try:
        await rw.disable_panel_user(panel_id)
    except RemnawaveError:
        logger.exception("Не удалось отключить устройство %s", device_id)
        await db.log_billing_event(
            tg_id,
            "error",
            source=source,
            device_id=device_id,
            device_title=title,
            note="Панель не отключила устройство",
        )
        return False
    await db.mark_devices_billed([device_id], status="DISABLED", touch_billed=False)
    await db.log_billing_event(
        tg_id,
        "disable",
        source=source,
        device_id=device_id,
        device_title=title,
        note="Не хватило баланса на сутки",
    )
    await _notify_empty(bot, tg_id, price, warned)
    return True


async def _commit_disables(
    rw: RemnawaveClient,
    items: list[dict],
    *,
    bot: Bot | None,
    price: int,
    source: str,
    chunk: int,
) -> tuple[int, str]:
    if not items:
        return 0, "нет"
    warned: set[int] = set()
    ok = 0
    used_bulk = False
    used_one = False
    for part in _chunks(items, chunk):
        pids, uuids = _panel_keys(part)
        try:
            await rw.bulk_update_users(pids, {"status": "DISABLED"}, uuids=uuids)
            used_bulk = True
        except RemnawaveError:
            logger.warning("Пакетное отключение недоступно, иду по одному (%s шт.)", len(part))
            used_one = True
            for item in part:
                if await _disable_one(rw, bot, item, price, warned, source):
                    ok += 1
            continue
        await db.mark_devices_billed(
            [int(x["id"]) for x in part],
            status="DISABLED",
            touch_billed=False,
        )
        await db.log_billing_events(
            [
                {
                    "telegram_id": int(item["telegram_id"]),
                    "kind": "disable",
                    "source": source,
                    "amount": 0,
                    "device_id": int(item["id"]),
                    "device_title": str(item.get("title") or ""),
                    "note": "Не хватило баланса на сутки",
                }
                for item in part
            ]
        )
        for item in part:
            await _notify_empty(bot, int(item["telegram_id"]), price, warned)
            ok += 1
    return ok, _panel_mode(used_bulk, used_one)


async def charge_due_devices(rw: RemnawaveClient, bot: Bot | None = None) -> None:
    settings = get_settings()
    await collect_due_trusts(bot)
    flags = await db.get_flags()
    maintenance = bool(flags.get("maintenance"))
    price = max(1, settings.vpn_day_price_rub)
    paused = bool(flags.get("billing_paused"))
    started = time.monotonic()
    seen: set[int] = set()
    pending: list[dict] = []
    if not maintenance:
        for item in await db.devices_due_for_billing():
            seen.add(int(item["id"]))
            pending.append(item)
        for item in await db.devices_to_retry_disable():
            if int(item["id"]) in seen:
                continue
            seen.add(int(item["id"]))
            pending.append(item)
        # Switched off for lack of money, and the balance has been topped up since: charge and turn on again.
        for item in await db.devices_to_reenable(price, paused=paused):
            if int(item["id"]) in seen:
                continue
            seen.add(int(item["id"]))
            pending.append(dict(item, reenable=True))
    chunk = max(20, min(200, settings.billing_bulk_chunk))
    extended = 0
    disabled = 0
    extend_mode = "нет"
    disable_mode = "нет"
    disable_ids: set[int] = set()
    if pending:
        groups: dict[int, list[dict]] = defaultdict(list)
        for item in pending:
            groups[int(item["telegram_id"])].append(item)
        for rows in groups.values():
            # Devices that are on now get the money first; switched-off ones are turned on with what is left.
            rows.sort(key=lambda x: (bool(x.get("reenable")), int(x["id"])))
        sem = asyncio.Semaphore(max(1, settings.billing_concurrency))

        async def decide(tg_id: int, devices: list[dict]) -> tuple[list[dict], list[dict], bool, list[dict]]:
            async with sem:
                user_paused = paused or any(bool(item.get("billing_paused")) for item in devices)
                ext, dis = await _decide_user_devices(devices, price, user_paused)
                off = [item for item in dis if not item.get("reenable")]
                if off and not user_paused and not await _subscription_grace(tg_id):
                    from app import debt_day
                    lend = price * len(off)
                    if await debt_day.take(tg_id, lend) is not None:
                        # «Сутки в долг»: the first empty balance lends a day instead of switching off.
                        more, still = await _decide_user_devices(off, price, False)
                        ext = ext + more
                        dis = [item for item in dis if item.get("reenable")] + still
                        if more:
                            debts.append((tg_id, lend))
                kept: list[dict] = []
                if dis and any(not item.get("reenable") for item in dis) and await _subscription_grace(tg_id):
                    # «Подписка»: around the monthly charge the VPN stays on even when the balance is empty.
                    kept = [item for item in dis if not item.get("reenable")]
                    dis = [item for item in dis if item.get("reenable")]
                return ext, dis, user_paused, kept

        debts: list[tuple[int, int]] = []
        keys = list(groups.items())
        decided: list[tuple[list[dict], list[dict], bool, list[dict]]] = []
        for part in _chunks(keys, 400):
            decided.extend(
                await asyncio.gather(*[decide(tg, rows) for tg, rows in part])
            )
        extend_free: list[dict] = []
        extend_pay: list[dict] = []
        disable: list[dict] = []
        extend_grace: list[dict] = []
        extend_trial: list[dict] = []
        for ext, dis, user_paused, kept in decided:
            extend_grace.extend(kept)
            if user_paused:
                for item in ext:
                    (extend_trial if item.get("trial") and not paused and not item.get("admin_paused") else extend_free).append(item)
            else:
                extend_pay.extend(ext)
            # An already disabled device the money does not cover stays off, without a second «баланс кончился».
            disable.extend(item for item in dis if not item.get("reenable"))
        extended_free, free_mode = await _commit_extends(
            rw, extend_free, price=price, paused=True, source="cron", chunk=chunk
        )
        extended_pay, pay_mode = await _commit_extends(
            rw, extend_pay, price=price, paused=False, source="cron", chunk=chunk
        )
        extended_grace, _ = await _commit_extends(
            rw, extend_grace, price=price, paused=True, source="cron", chunk=chunk, note=GRACE_NOTE
        )
        extended_trial, _ = await _commit_extends(
            rw, extend_trial, price=price, paused=True, source="cron", chunk=chunk, note=TRIAL_NOTE
        )
        extended = extended_free + extended_pay + extended_grace + extended_trial
        if extended_trial:
            await db.clamp_trial_billing()
        if debts:
            from app import debt_day
            for tg_id, lend in debts:
                await debt_day.notify(bot, tg_id, lend)
        extend_mode = free_mode if extended_free else pay_mode
        if extended_free and extended_pay:
            extend_mode = f"{free_mode}/{pay_mode}"
        disabled, disable_mode = await _commit_disables(
            rw, disable, bot=bot, price=price, source="cron", chunk=chunk
        )
        disable_ids = {int(item["id"]) for item in disable}
    keep = [
        item
        for item in await db.devices_needing_revive(refresh_hours=PANEL_LEASE_REFRESH_HOURS)
        if int(item["id"]) not in disable_ids
    ]
    kept, keep_mode = await _commit_keepalives(rw, keep, chunk=chunk)
    try:
        runway = await sync_runway_expiry(rw)
    except Exception:
        logger.exception("Не удалось выставить сроки по балансу")
        runway = 0
    if not maintenance:
        await _sync_router_slots(rw)
    logger.info(
        "Списание: к оплате %s, продлили %s, отключили %s, поддержали %s",
        len(pending),
        extended,
        disabled,
        kept,
    )
    await db.set_job_report(
        "billing",
        {
            "pending": len(pending),
            "extended": extended,
            "disabled": disabled,
            "revived": kept,
            "runway": runway,
            "extend_mode": extend_mode,
            "disable_mode": disable_mode,
            "revive_mode": keep_mode,
            "paused": paused,
            "maintenance": maintenance,
            "seconds": round(time.monotonic() - started, 1),
        },
    )


# The panel's expiry is moved only when it is this far from where it should be: no rewrite every run.
RUNWAY_SLACK = timedelta(hours=12)


def runway_expire(last_billed_at: datetime, balance: int, devices: int, price: int,
                  lease: datetime, trial_until: datetime | None = None) -> datetime:
    """When the device's access really ends: the paid day, plus the whole days the balance covers for all the
    owner's devices, rounded up to noon UTC like the lease (the panel may keep only the date). Never before
    the short lease, which still covers a late billing run."""
    if last_billed_at.tzinfo is None:
        last_billed_at = last_billed_at.replace(tzinfo=timezone.utc)
    days = max(0, int(balance or 0)) // (max(1, int(price)) * max(1, int(devices or 1)))
    start = last_billed_at + timedelta(days=1)
    if trial_until is not None:
        if trial_until.tzinfo is None:
            trial_until = trial_until.replace(tzinfo=timezone.utc)
        start = max(start, trial_until)
    end = start + timedelta(days=days)
    at_noon = end.replace(hour=12, minute=0, second=0, microsecond=0)
    if at_noon < end:
        at_noon += timedelta(days=1)
    return max(lease, at_noon)


def runway_targets(rows: list[dict], price: int, lease: datetime) -> dict[datetime, list[dict]]:
    """Devices whose panel expiry should move, grouped by the new expiry.

    Raised when the balance covers more than the lease; lowered back when it was set further than the balance
    now covers (a new device, money taken off). A device on the plain lease is left to the keepalive."""
    out: dict[datetime, list[dict]] = defaultdict(list)
    for row in rows:
        target = runway_expire(row["last_billed_at"], row["balance_rub"], row["devices"], price, lease,
                               row.get("trial_until"))
        stored = row.get("expire_at")
        if stored is not None and stored.tzinfo is None:
            stored = stored.replace(tzinfo=timezone.utc)
        if target > lease + RUNWAY_SLACK:
            if stored is None or abs(stored - target) > RUNWAY_SLACK:
                out[target].append(row)
        elif stored is not None and stored > lease + RUNWAY_SLACK:
            out[lease].append(row)
    return out


async def sync_runway_expiry(rw: RemnawaveClient, telegram_id: int | None = None) -> int:
    """Happ, Incy and other apps show the panel's expiry as «days left»: make it the day the balance runs out,
    not the 3-day lease. Switching off when the money ends is still done by the billing, not by this date."""
    if await db.flag_on("billing_paused"):
        return 0
    price = max(1, get_settings().vpn_day_price_rub)
    rows = await db.devices_for_runway(telegram_id)
    moved = 0
    for target, items in runway_targets(rows, price, _lease_until()).items():
        for part in _chunks(items, 100):
            pids, uuids = _panel_keys(part)
            done: list[int] = []
            try:
                await rw.bulk_update_users(pids, {"status": "ACTIVE", "expireAt": iso_expire(target)}, uuids=uuids)
                done = [int(x["id"]) for x in part]
            except RemnawaveError:
                for item in part:
                    try:
                        await rw.set_panel_expire(int(item["remnawave_id"]), target)
                        done.append(int(item["id"]))
                    except RemnawaveError:
                        logger.warning("Не удалось выставить срок по балансу устройству %s", item["id"], exc_info=True)
            await db.mark_devices_billed(done, expire_at=target, touch_billed=False)
            moved += len(done)
    return moved


async def _sync_router_slots(rw: RemnawaveClient) -> None:
    from app.billing import apply_router_slot

    for item in await db.list_router_devices():
        try:
            await apply_router_slot(rw, int(item["telegram_id"]), item.get("router_expire_at"))
        except RemnawaveError:
            logger.exception("Не удалось синхронизировать отдельное устройство %s", item.get("id"))


async def sync_user_billing(
    rw: RemnawaveClient,
    telegram_id: int,
    bot: Bot | None = None,
    *,
    source: str = "admin",
) -> dict:
    settings = get_settings()
    result = {"extended": 0, "disabled": 0, "revived": 0}
    if await db.user_is_blocked(telegram_id):
        return result
    price = max(1, settings.vpn_day_price_rub)
    admin_paused = bool(await db.flag_on("billing_paused") or await db.user_billing_paused(telegram_id))
    trial = not admin_paused and await db.user_trial_on(telegram_id)
    paused = admin_paused or trial
    note = TRIAL_NOTE if trial else "Пауза тарификации, сутки без списания"
    warned: set[int] = set()
    for item in await db.list_devices(telegram_id):
        if not item.get("remnawave_id"):
            continue
        if str(item.get("kind") or "") == "router":
            from app.billing import apply_router_slot

            try:
                await apply_router_slot(rw, telegram_id)
            except RemnawaveError:
                logger.exception("Не удалось синхронизировать отдельное устройство %s", item.get("id"))
            continue
        row = {
            "id": item["id"],
            "telegram_id": telegram_id,
            "remnawave_id": item["remnawave_id"],
            "title": item.get("title") or "",
        }
        if paused or not _billed_recently(item.get("last_billed_at"), item.get("last_billed_on")):
            status = await _bill_due_device(rw, bot, row, price, paused, warned, source=source, pause_note=note)
            if status == "extended":
                result["extended"] += 1
            elif status == "disabled":
                result["disabled"] += 1
            continue
        local_status = str(item.get("panel_status") or "").upper()
        if local_status not in {"DISABLED", "EXPIRED", ""}:
            expire = item.get("expire_at")
            if expire is not None:
                if getattr(expire, "tzinfo", None) is None:
                    expire = expire.replace(tzinfo=timezone.utc)
                if expire > datetime.now(timezone.utc) + timedelta(hours=PANEL_LEASE_REFRESH_HOURS):
                    continue
        try:
            panel = await rw.get_user_by_id(int(item["remnawave_id"]))
        except RemnawaveError:
            logger.exception("Не удалось проверить устройство %s после смены баланса", item["id"])
            continue
        if is_subscription_active(panel):
            continue
        try:
            await rw.enable_panel_user(int(item["remnawave_id"]))
            result["revived"] += 1
            await db.mark_devices_billed(
                [int(item["id"])],
                status="ACTIVE",
                expire_at=_lease_until(),
                touch_billed=False,
            )
            await db.log_billing_event(
                telegram_id,
                "revive",
                source=source,
                device_id=int(item["id"]),
                device_title=str(item.get("title") or ""),
                note="Включили устройство: оплаченные сутки ещё не кончились",
            )
        except RemnawaveError:
            logger.exception("Не удалось включить устройство %s после правки баланса", item["id"])
            result["disabled"] += 1
    if trial:
        await db.clamp_trial_billing(telegram_id)
    try:
        await sync_runway_expiry(rw, telegram_id)
    except Exception:
        logger.exception("Не удалось выставить срок по балансу для %s", telegram_id)
    if bot:
        await db.purge_expired_cabinet_tokens()
    return result


async def send_cabinet_link_to(
    bot: Bot,
    telegram_id: int,
    *,
    force: bool = False,
    source: str = "auto",
) -> bool:
    settings = get_settings()
    if not force:
        price = max(1, settings.vpn_day_price_rub)
        if telegram_id not in await db.users_needing_cabinet_link(price):
            return False
    sent = await _issue_and_send_cabinet_link(bot, telegram_id, source=source)
    return sent > 0


def _cabinet_public_base() -> str:
    settings = get_settings()
    return (settings.webapp_public_url or runtime.webapp_url or "").rstrip("/")


async def _issue_and_send_cabinet_link(bot: Bot, telegram_id: int, *, source: str = "auto") -> int:
    base = _cabinet_public_base()
    if not base.startswith("https://"):
        logger.warning(
            "Ссылку на кабинет не отправить %s: нужен HTTPS в WEBAPP_PUBLIC_URL",
            telegram_id,
        )
        if source == "manual":
            raise ValueError("Нужен HTTPS в WEBAPP_PUBLIC_URL")
        return 0
    token = await db.issue_cabinet_token(telegram_id, CABINET_LINK_DAYS)
    url = f"{base}/?t={token}"
    text = notice_text("cabinet_link", url=escape(url, quote=True))
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Открыть кабинет", url=url, style="success")]]
    )
    origin = "manual" if source == "manual" else "auto"
    try:
        await bot.send_message(
            telegram_id,
            text,
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        await db.log_bot_message(
            kind="cabinet_link",
            source=origin,
            telegram_id=telegram_id,
            title="Ссылка на кабинет",
            body=text,
            status="sent",
        )
        return 1
    except Exception as exc:
        await db.delete_cabinet_token(token)
        logger.warning("Ссылка на кабинет не ушла %s", telegram_id, exc_info=True)
        await db.log_bot_message(
            kind="cabinet_link",
            source=origin,
            telegram_id=telegram_id,
            title="Ссылка на кабинет",
            body=text,
            status="failed",
            extra=fail_extra(exc),
        )
        return 0
