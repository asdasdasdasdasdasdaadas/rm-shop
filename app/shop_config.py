from __future__ import annotations

import asyncio
import logging

from app.faq import validate_faq, default_faq_items

import json
from typing import Any

from app import db
from app.config import SHOP_KEYS, get_settings, set_shop_overlay, shop_overlay
from app.notices import NOTICE_FIELDS, public_notices, validate_notices
from app.fees import rates as fee_rates, validate_fees
from app.pay_methods import admin_pay_methods, validate_pay_methods
from app.vpn_apps import DEFAULT_VPN_APPS, admin_vpn_apps, validate_vpn_apps

KV_KEY = "shop_settings"


def _as_int(value: Any, lo: int, hi: int, name: str) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: укажите целое число")
    if n < lo or n > hi:
        raise ValueError(f"{name}: от {lo} до {hi}")
    return n


def _as_float(value: Any, lo: float, hi: float, name: str) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}: укажите число")
    if n < lo or n > hi:
        raise ValueError(f"{name}: от {lo} до {hi}")
    return n


def _as_str(value: Any, lo: int, hi: int, name: str) -> str:
    text = str(value or "").strip()
    if len(text) < lo or len(text) > hi:
        raise ValueError(f"{name}: длина от {lo} до {hi}")
    return text


def _as_url(value: Any, name: str) -> str:
    text = _as_str(value, 8, 500, name)
    if not (text.startswith("http://") or text.startswith("https://")):
        raise ValueError(f"{name}: нужна ссылка http(s)")
    return text


def _as_people(value: Any, name: str) -> str:
    """Telegram IDs and @usernames, separated by commas, spaces or new lines; kept as «123, @name»."""
    import re
    out: list[str] = []
    for token in re.split(r"[\s,;]+", str(value or "")):
        token = re.sub(r"^(https?://)?t\.me/", "@", token.strip())
        if not token:
            continue
        if token.isdigit():
            item = token
        elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", token):
            item = "@" + token.lstrip("@").lower()
        else:
            raise ValueError(f"{name}: «{token[:40]}» — не ID и не @username")
        if item not in out:
            out.append(item)
    if len(out) > 500:
        raise ValueError(f"{name}: не больше 500 человек")
    return ", ".join(out)


def _as_live_chat(value: Any) -> str:
    from app.live import parse_live_chat_id

    return parse_live_chat_id(value)


def _validate_ton(body: dict) -> dict:
    """TON fields are optional in a save: missing ones keep their current values."""
    from app.ton import normalize_wallet
    s = get_settings()
    out = {
        "ton_enabled": bool(body.get("ton_enabled", s.ton_enabled)),
        "ton_wallet": str(body.get("ton_wallet", s.ton_wallet) or "").strip(),
        "ton_rate_margin_pct": _as_float(body.get("ton_rate_margin_pct", s.ton_rate_margin_pct), 0, 20, "Запас к курсу TON"),
        "toncenter_api_key": str(body.get("toncenter_api_key", s.toncenter_api_key) or "").strip()[:200],
    }
    if out["ton_wallet"]:
        out["ton_wallet"] = normalize_wallet(out["ton_wallet"])
    if out["ton_enabled"] and not out["ton_wallet"]:
        raise ValueError("Оплата в TON: укажите адрес кошелька")
    return out


def validate_shop(body: dict) -> dict:
    out: dict[str, Any] = {}
    out["brand_name"] = _as_str(body.get("brand_name"), 1, 64, "Название")
    out["support_username"] = _as_str(body.get("support_username"), 1, 80, "Поддержка")
    out["legal_offer_url"] = _as_url(body.get("legal_offer_url"), "Оферта")
    out["legal_privacy_url"] = _as_url(body.get("legal_privacy_url"), "Политика")
    out["vpn_day_price_rub"] = _as_int(body.get("vpn_day_price_rub"), 1, 10000, "Цена суток")
    out["max_devices"] = 5
    out["remnawave_hwid_limit"] = _as_int(body.get("remnawave_hwid_limit"), 0, 20, "Лимит HWID")
    out["trial_enabled"] = bool(body.get("trial_enabled"))
    out["trial_days"] = _as_int(body.get("trial_days"), 1, 90, "Дни триала")
    out["referral_program_enabled"] = bool(body.get("referral_program_enabled"))
    out["referral_reward_rub"] = 50
    if "referral_invitee_reward_rub" in body:
        out["referral_invitee_reward_rub"] = _as_int(
            body.get("referral_invitee_reward_rub"), 0, 100000, "Реф. другу за оплату"
        )
    else:
        out["referral_invitee_reward_rub"] = int(get_settings().referral_invitee_reward_rub or 0)
    out["referral_mode"] = "classic"
    out["referral_payout_enabled"] = False
    out["referral_payout_min"] = 2000
    out["story_reward_enabled"] = False
    out["trust_enabled"] = bool(body.get("trust_enabled"))
    out["debt_day_enabled"] = bool(body.get("debt_day_enabled", get_settings().debt_day_enabled))
    out["welcome_tariff_enabled"] = bool(body.get("welcome_tariff_enabled", True))
    out["welcome_support_enabled"] = bool(body.get("welcome_support_enabled", False))
    out["cabinet_price_enabled"] = bool(body.get("cabinet_price_enabled", True))
    out["autopay_enabled"] = bool(body.get("autopay_enabled", get_settings().autopay_enabled))
    out["widgets_enabled"] = bool(body.get("widgets_enabled", get_settings().widgets_enabled))
    out["frog_user_ids"] = _as_people(body.get("frog_user_ids", get_settings().frog_user_ids), "Лягушка: кому показывать")
    out["cases_enabled"] = bool(body.get("cases_enabled", get_settings().cases_enabled))
    out["case_topup_min_rub"] = _as_int(body.get("case_topup_min_rub", get_settings().case_topup_min_rub), 0, 100000, "Кейс за каждые … ₽ пополнений")
    out["case_subscription_count"] = _as_int(body.get("case_subscription_count", get_settings().case_subscription_count), 0, 20, "Кейсов за месяц подписки")
    out["case_dup_bonus_rub"] = _as_int(body.get("case_dup_bonus_rub", get_settings().case_dup_bonus_rub), 0, 1000, "Бонус за повтор лягушки")
    out["autopay_grace_days"] = _as_int(body.get("autopay_grace_days", get_settings().autopay_grace_days), 0, 14, "Подписка: дней без выключения")
    out["trust_days"] = _as_int(body.get("trust_days"), 1, 30, "Дни обещанного платежа")
    out["trust_fee_rub"] = _as_int(body.get("trust_fee_rub"), 0, 10000, "Комиссия обещанного платежа")
    out["first_bonus_enabled"] = bool(body.get("first_bonus_enabled", get_settings().first_bonus_enabled))
    out["first_bonus_min_rub"] = _as_int(body.get("first_bonus_min_rub", get_settings().first_bonus_min_rub), 1, 100000, "Бонус: пополнение от")
    out["first_bonus_percent"] = _as_int(body.get("first_bonus_percent", get_settings().first_bonus_percent), 1, 100, "Бонус: процент")
    out["return_bonus_enabled"] = bool(body.get("return_bonus_enabled", get_settings().return_bonus_enabled))
    out["return_bonus_min_rub"] = _as_int(body.get("return_bonus_min_rub", get_settings().return_bonus_min_rub), 1, 100000, "Бонус за возвращение: от")
    out["return_bonus_percent"] = _as_int(body.get("return_bonus_percent", get_settings().return_bonus_percent), 1, 100, "Бонус за возвращение: процент")
    out["return_bonus_days"] = _as_int(body.get("return_bonus_days", get_settings().return_bonus_days), 1, 60, "Бонус за возвращение: дней")
    out["sharing_alert_enabled"] = bool(body.get("sharing_alert_enabled", get_settings().sharing_alert_enabled))
    out["sharing_alert_simultaneous"] = _as_int(body.get("sharing_alert_simultaneous", get_settings().sharing_alert_simultaneous), 2, 50, "Шеринг: IP одновременно")
    out["sharing_alert_daily"] = _as_int(body.get("sharing_alert_daily", get_settings().sharing_alert_daily), 2, 500, "Шеринг: IP за сутки")
    out["sharing_block_enabled"] = bool(body.get("sharing_block_enabled", get_settings().sharing_block_enabled))
    out["sharing_block_simultaneous"] = _as_int(body.get("sharing_block_simultaneous", get_settings().sharing_block_simultaneous), 3, 50, "Блок за шеринг: IP одновременно")
    out["sharing_block_daily"] = _as_int(body.get("sharing_block_daily", get_settings().sharing_block_daily), 5, 500, "Блок за шеринг: IP за сутки")
    out["sharing_delete_device"] = bool(body.get("sharing_delete_device", get_settings().sharing_delete_device))
    out["sharing_penalty_enabled"] = bool(body.get("sharing_penalty_enabled", get_settings().sharing_penalty_enabled))
    out["sharing_penalty_balance_rub"] = _as_int(body.get("sharing_penalty_balance_rub", get_settings().sharing_penalty_balance_rub), -1000000, 0, "Шеринг: баланс после наказания")
    out["sharing_notify_user"] = bool(body.get("sharing_notify_user", get_settings().sharing_notify_user))
    out["tg_ads_token"] = str(body.get("tg_ads_token", get_settings().tg_ads_token) or "").strip()[:512]
    out["tg_ads_rub_rate"] = _as_int(body.get("tg_ads_rub_rate", get_settings().tg_ads_rub_rate), 0, 100000, "Telegram Ads: курс")
    out["no_traffic_alert_enabled"] = bool(body.get("no_traffic_alert_enabled", get_settings().no_traffic_alert_enabled))
    out["no_traffic_alert_min_mb"] = _as_int(body.get("no_traffic_alert_min_mb", get_settings().no_traffic_alert_min_mb), 1, 1000, "Нет трафика: порог, МБ")
    out["no_traffic_alert_after_minutes"] = _as_int(body.get("no_traffic_alert_after_minutes", get_settings().no_traffic_alert_after_minutes), 10, 1440, "Нет трафика: через сколько минут")
    out["connect_digest_enabled"] = bool(body.get("connect_digest_enabled", get_settings().connect_digest_enabled))
    out["panel_cleanup_enabled"] = bool(body.get("panel_cleanup_enabled", get_settings().panel_cleanup_enabled))
    out["panel_cleanup_days"] = _as_int(body.get("panel_cleanup_days", get_settings().panel_cleanup_days), 7, 365, "Чистка панели: дней")
    out["referral_reward_days"] = _as_int(body.get("referral_reward_days"), 0, 365, "Реф. дни пригласившему")
    out["referral_invitee_days"] = _as_int(body.get("referral_invitee_days"), 0, 365, "Реф. дни другу")
    out["balance_topup_min"] = _as_int(body.get("balance_topup_min"), 1, 100000, "Мин. пополнение")
    out["balance_topup_max"] = 100000
    out["balance_topup_step"] = _as_int(body.get("balance_topup_step"), 1, 100000, "Шаг пополнения")
    if out["balance_topup_max"] < out["balance_topup_min"]:
        raise ValueError("Максимум пополнения не меньше минимума")
    out["promo_enabled"] = False
    if "promo_codes" in body:
        codes = str(body.get("promo_codes") or "").strip()
        if len(codes) > 2000:
            raise ValueError("Промокоды слишком длинные")
        out["promo_codes"] = codes
    else:
        out["promo_codes"] = str(get_settings().promo_codes or "")
    out["plan_1m_rub"] = _as_float(body.get("plan_1m_rub"), 1, 100000, "Тариф 1 месяц")
    out["plan_3m_rub"] = _as_float(body.get("plan_3m_rub"), 1, 100000, "Тариф 3 месяца")
    out["plan_6m_rub"] = _as_float(body.get("plan_6m_rub"), 1, 100000, "Тариф 6 месяцев")
    out["plan_12m_rub"] = _as_float(body.get("plan_12m_rub"), 1, 100000, "Тариф 12 месяцев")
    if "vpn_report_cooldown_sec" in body:
        out["vpn_report_cooldown_sec"] = _as_int(body.get("vpn_report_cooldown_sec"), 0, 86400, "Пауза жалобы VPN")
    else:
        out["vpn_report_cooldown_sec"] = int(get_settings().vpn_report_cooldown_sec or 0)
    if "admin_live_chat_id" in body:
        out["admin_live_chat_id"] = _as_live_chat(body.get("admin_live_chat_id"))
    else:
        out["admin_live_chat_id"] = _as_live_chat(get_settings().admin_live_chat_id)
    sticker = str(body.get("welcome_sticker_file_id") or "").strip()
    if len(sticker) > 256:
        raise ValueError("Стикер приветствия: слишком длинный id")
    out["welcome_sticker_file_id"] = sticker
    out["vpn_apps"] = validate_vpn_apps(body.get("vpn_apps"))
    out["pay_methods"] = validate_pay_methods(body["pay_methods"]) if "pay_methods" in body else admin_pay_methods()
    out["payment_fees"] = validate_fees(body["payment_fees"]) if "payment_fees" in body else fee_rates()
    out["notices"] = validate_notices(body.get("notices"))
    out["faq_items"] = validate_faq(body.get("faq_items"))
    out.update(_validate_ton(body))
    # Stories are retired and have no fields in the admin panel: keep the stored values as they are.
    for key in ("story_reward_rub", "story_share_text", "story_check_minutes"):
        out[key] = getattr(get_settings(), key)
    return {k: out[k] for k in SHOP_KEYS}


def _board_notice_keys() -> frozenset:
    from app.funnel_board import OWNED_NOTICE_KEYS
    return OWNED_NOTICE_KEYS


def snapshot() -> dict:
    s = get_settings()
    hwid = s.remnawave_hwid_limit
    return {
        "ok": True,
        "balance_enabled": s.balance_enabled,
        "notice_fields": [
            field for field in NOTICE_FIELDS
            if field["key"] not in _board_notice_keys()
        ],
        "faq_defaults": default_faq_items(),
        "vpn_app_defaults": [dict(x) for x in DEFAULT_VPN_APPS],
        "values": {
            "brand_name": s.brand_name,
            "support_username": s.support_username,
            "legal_offer_url": s.legal_offer_url,
            "legal_privacy_url": s.legal_privacy_url,
            "vpn_day_price_rub": s.vpn_day_price_rub,
            "max_devices": s.max_devices,
            "remnawave_hwid_limit": 0 if hwid is None else int(hwid),
            "trial_enabled": s.trial_enabled,
            "trial_days": s.trial_days,
            "referral_program_enabled": s.referral_program_enabled,
            "referral_reward_rub": 50,
            "referral_invitee_reward_rub": s.referral_invitee_reward_rub,
            "referral_mode": s.referral_mode if s.referral_mode in ("classic", "payout") else (
                "payout" if s.referral_payout_enabled else "classic"
            ),
            "referral_payout_enabled": s.referral_payout_enabled,
            "referral_payout_min": s.referral_payout_min,
            "story_reward_enabled": False,
            "story_reward_rub": s.story_reward_rub,
            "story_share_text": s.story_share_text,
            "story_check_minutes": s.story_check_minutes,
            "trust_enabled": s.trust_enabled,
            "debt_day_enabled": s.debt_day_enabled,
            "welcome_tariff_enabled": s.welcome_tariff_enabled,
            "welcome_support_enabled": s.welcome_support_enabled,
            "cabinet_price_enabled": s.cabinet_price_enabled,
            "autopay_enabled": s.autopay_enabled,
            "widgets_enabled": s.widgets_enabled,
            "frog_user_ids": s.frog_user_ids,
            "cases_enabled": s.cases_enabled,
            "case_topup_min_rub": s.case_topup_min_rub,
            "case_subscription_count": s.case_subscription_count,
            "case_dup_bonus_rub": s.case_dup_bonus_rub,
            "autopay_grace_days": s.autopay_grace_days,
            "trust_days": s.trust_days,
            "trust_fee_rub": s.trust_fee_rub,
            "first_bonus_enabled": s.first_bonus_enabled,
            "first_bonus_min_rub": s.first_bonus_min_rub,
            "first_bonus_percent": s.first_bonus_percent,
            "return_bonus_enabled": s.return_bonus_enabled,
            "return_bonus_min_rub": s.return_bonus_min_rub,
            "return_bonus_percent": s.return_bonus_percent,
            "return_bonus_days": s.return_bonus_days,
            "sharing_alert_enabled": s.sharing_alert_enabled,
            "sharing_alert_simultaneous": s.sharing_alert_simultaneous,
            "sharing_alert_daily": s.sharing_alert_daily,
            "sharing_block_enabled": s.sharing_block_enabled,
            "sharing_block_simultaneous": s.sharing_block_simultaneous,
            "sharing_block_daily": s.sharing_block_daily,
            "sharing_delete_device": s.sharing_delete_device,
            "sharing_penalty_enabled": s.sharing_penalty_enabled,
            "sharing_penalty_balance_rub": s.sharing_penalty_balance_rub,
            "sharing_notify_user": s.sharing_notify_user,
            "tg_ads_rub_rate": s.tg_ads_rub_rate,
            "tg_ads_token": s.tg_ads_token,
            "no_traffic_alert_enabled": s.no_traffic_alert_enabled,
            "no_traffic_alert_min_mb": s.no_traffic_alert_min_mb,
            "no_traffic_alert_after_minutes": s.no_traffic_alert_after_minutes,
            "connect_digest_enabled": s.connect_digest_enabled,
            "panel_cleanup_enabled": s.panel_cleanup_enabled,
            "panel_cleanup_days": s.panel_cleanup_days,
            "referral_reward_days": s.referral_reward_days,
            "referral_invitee_days": s.referral_invitee_days,
            "balance_topup_min": s.balance_topup_min,
            "balance_topup_max": s.balance_topup_max,
            "balance_topup_step": s.balance_topup_step,
            "promo_enabled": s.promo_enabled,
            "promo_codes": s.promo_codes,
            "plan_1m_rub": s.plan_1m_rub,
            "plan_3m_rub": s.plan_3m_rub,
            "plan_6m_rub": s.plan_6m_rub,
            "plan_12m_rub": s.plan_12m_rub,
            "vpn_report_cooldown_sec": s.vpn_report_cooldown_sec,
            "admin_live_chat_id": s.admin_live_chat_id,
            "welcome_sticker_file_id": s.welcome_sticker_file_id,
            "vpn_apps": admin_vpn_apps(),
            "pay_methods": admin_pay_methods(),
            "payment_fees": fee_rates(),
            "notices": public_notices(),
            "faq_items": shop_overlay().get("faq_items"),
            "ton_enabled": s.ton_enabled,
            "ton_wallet": s.ton_wallet,
            "ton_rate_margin_pct": s.ton_rate_margin_pct,
            "toncenter_api_key": s.toncenter_api_key,
        },
    }


async def load_shop_overlay() -> None:
    raw = (await db.get_kv(KV_KEY)).strip()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    try:
        current_limit = int(data.get("max_devices") or 0)
    except (TypeError, ValueError):
        current_limit = 0
    if current_limit != 5:
        data["max_devices"] = 5
        await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
    if not await db.get_kv("device_limit_5_v1"):
        await db.set_kv("device_limit_5_v1", "1")
    data.pop("router_enabled", None)
    data.pop("router_rub", None)
    data.pop("router_days", None)
    if not await db.get_kv("router_offer_hidden_v1"):
        await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
        await db.set_kv("router_offer_hidden_v1", "1")
    try:
        max_n = int(data.get("balance_topup_max") or 0)
    except (TypeError, ValueError):
        max_n = 0
    if max_n != 100000:
        data["balance_topup_max"] = 100000
        await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
    # The living frog is the default for everyone now: the old on/off switch goes, and a frog A/B test still running
    # is stopped once, since it would hold half the people on the still picture.
    if data.pop("frog_enabled", None) is not None:
        await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
    if not await db.get_kv("frog_for_all_v1"):
        from app import frog_test
        await frog_test.stop()
        await db.set_kv("frog_for_all_v1", "1")
    # Karing in a saved list: Mac from the App Store, not GitHub; not offered on Android at all.
    if not await db.get_kv("karing_stores_v2"):
        for app in data.get("vpn_apps") or []:
            if not (isinstance(app, dict) and app.get("id") == "karing"):
                continue
            stores = app.get("stores") if isinstance(app.get("stores"), dict) else {}
            if "github.com/KaringX" in str(stores.get("macos") or ""):
                stores["macos"] = "https://apps.apple.com/app/id6472431552"
            for p in ("android", "androidtv"):
                stores.pop(p, None)
            if isinstance(app.get("platforms"), list):
                kept = [p for p in app["platforms"] if p not in ("android", "androidtv")]
                app["platforms"] = kept or ["ios"]
        await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
        await db.set_kv("karing_stores_v2", "1")
    # Store links checked against the apps' own sites on 2026-11-24 (app/vpn_apps.py fix_saved_links).
    if not await db.get_kv("vpn_links_v3"):
        from app.vpn_apps import fix_saved_links
        if fix_saved_links(data.get("vpn_apps")):
            await db.set_kv(KV_KEY, json.dumps(data, ensure_ascii=False))
        await db.set_kv("vpn_links_v3", "1")
    set_shop_overlay(data)
    await db.migrate_legacy_promo_codes()


async def save_shop_overlay(body: dict) -> dict:
    from app.live import verify_live_chat

    cleaned = validate_shop(body)
    await verify_live_chat(cleaned.get("admin_live_chat_id") or "")
    await db.set_kv(KV_KEY, json.dumps(cleaned, ensure_ascii=False))
    await db.set_welcome_sticker_file_id(str(cleaned.get("welcome_sticker_file_id") or ""))
    set_shop_overlay(cleaned)
    _recheck_stores()
    return snapshot()


_store_task = None


def _recheck_stores() -> None:
    """New or changed app links are checked right away, not at the next 6-hour round."""
    global _store_task
    if _store_task and not _store_task.done():
        return
    from app import store_check

    async def run() -> None:
        try:
            await store_check.refresh()
        except Exception:
            logging.getLogger(__name__).exception("Проверка магазинов после сохранения не прошла")
    try:
        _store_task = asyncio.get_running_loop().create_task(run(), name="store-check-now")
    except RuntimeError:
        pass


async def save_referral_settings(body: dict) -> dict:
    """Save referral controls without validating unrelated shop integrations."""
    enabled = body.get("referral_program_enabled")
    if not isinstance(enabled, bool):
        raise ValueError("Укажите, включена ли реферальная программа")
    mode = str(body.get("referral_mode") or "classic")
    if mode not in {"classic", "payout"}:
        raise ValueError("Неизвестный режим реферальной программы")
    changes = {
        "referral_program_enabled": enabled,
        "referral_mode": "classic",
        "referral_payout_enabled": False,
        "referral_reward_rub": 50,
    }
    for key, lo, hi, label in (
        ("referral_invitee_reward_rub", 0, 100000, "Бонус другу"),
        ("referral_payout_min", 1, 1000000, "Сумма"),
        ("referral_reward_days", 0, 365, "Дни пригласившему"),
        ("referral_invitee_days", 0, 365, "Дни другу"),
    ):
        if key in body:
            changes[key] = _as_int(body[key], lo, hi, label)
    raw = await db.get_kv(KV_KEY)
    saved = json.loads(raw) if raw and raw.strip() else {}
    if not isinstance(saved, dict):
        raise ValueError("Настройки магазина повреждены")
    saved.update(changes)
    await db.set_kv(KV_KEY, json.dumps(saved, ensure_ascii=False))
    set_shop_overlay(saved)
    return {"ok": True, "values": changes}
