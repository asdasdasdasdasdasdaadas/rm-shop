from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    bot_token: str
    bot_username: str = "your_bot"
    required_channel_id: str
    required_channel_url: str
    required_channel_enabled: bool = False
    admin_ids: str = ""
    admin_live_chat_id: str = ""

    remnawave_base_url: str
    remnawave_token: str
    remnawave_squad_uuids: str = ""
    remnawave_hwid_limit: Optional[int] = 1
    remnawave_traffic_limit_gb: int = 0
    remnawave_traffic_strategy: str = "NO_RESET"

    trial_enabled: bool = True
    trial_days: int = 3
    referral_reward_days: int = 7
    referral_invitee_days: int = 5

    legal_offer_url: str
    legal_privacy_url: str

    plan_1m_stars: int = 150
    plan_3m_stars: int = 400
    plan_6m_stars: int = 700
    plan_12m_stars: int = 1200
    plan_1m_rub: float = 199.0
    plan_3m_rub: float = 499.0
    plan_6m_rub: float = 899.0
    plan_12m_rub: float = 1499.0
    stars_enabled: bool = False

    # CISPay (https://cispay.app/developers): the payment provider for SBP, cards and crypto.
    cispay_api_url: str = "https://api.cispay.app"
    cispay_shop_id: str = ""
    cispay_api_key: str = ""
    cispay_methods: str = "sbp,crypto,card"
    cispay_test: bool = False
    # Автопополнение через подписки CISPay (app/autopay.py). Выключено: админы видят его всегда, остальные — когда включат.
    autopay_enabled: bool = False

    # Payments in TON through the chat widget (Bot API 10.4). Off until a wallet is set in the admin panel.
    ton_enabled: bool = False
    ton_wallet: str = "UQBuU8RCIxH121MjJofAC2xyvn-7pr2LmdqIiO5d_xVkkGgT"
    ton_rate_margin_pct: float = 1.0
    toncenter_api_key: str = ""
    tg_ads_token: str = ""
    # Shared secret of deploy/node-logs/ship.py on the VPN nodes (app/node_logs.py); empty — node logs are off.
    node_logs_token: str = ""
    # Newcomers with the Persian interface or Persian letters in the name are turned away (app/region_filter.py).
    region_filter_enabled: bool = True
    tg_ads_rub_rate: int = 0

    balance_enabled: bool = True
    vpn_day_price_rub: int = 6
    max_devices: int = 5
    balance_topup_min: int = 50
    balance_topup_max: int = 100000
    balance_topup_step: int = 50
    gifts_enabled: bool = True
    gift_min_rub: int = 60
    gift_max_rub: int = 20000
    # New Year gifts (festive looks first, round amounts, the home banner): MM-DD to MM-DD, across the new year.
    new_year_gifts_from: str = "12-01"
    new_year_gifts_to: str = "01-10"
    referral_program_enabled: bool = False
    referral_reward_rub: int = 50
    referral_invitee_reward_rub: int = 30
    referral_mode: str = "classic"
    referral_payout_enabled: bool = False
    referral_payout_min: int = 2000
    story_reward_enabled: bool = False
    story_reward_rub: int = 150
    story_share_text: str = "VPN: сутки только за свои устройства. Подключайтесь в боте."
    story_check_minutes: int = 30
    trust_enabled: bool = True
    # «Сутки в долг»: the first time the balance runs out, the VPN stays on a day, taken from the next top-up.
    debt_day_enabled: bool = True
    welcome_tariff_enabled: bool = True
    welcome_support_enabled: bool = False
    cabinet_price_enabled: bool = True
    # Cards (sendWidget) in the chat; off — every card goes as an ordinary message with buttons.
    widgets_enabled: bool = True
    # The living frog on the cabinet's home card (webapp/frog.js) is the default; only its A/B test (app/frog_test.py) holds it back.
    # Who always sees it and stays out of that test: Telegram IDs and @usernames.
    frog_user_ids: str = ""
    # Кейсы с лягушкой (app/frog_cases.py): real top-ups add up, one for every case_topup_min_rub (0 — none),
    # case_subscription_count for each monthly autopay charge; a frog already owned pays case_dup_bonus_rub
    # to the balance for a common one and more for rarer ones (frog_cases.DUP_MULT).
    cases_enabled: bool = True
    case_topup_min_rub: int = 300
    case_subscription_count: int = 3
    case_dup_bonus_rub: int = 5
    # «Подписка» (an active autopay): VPN stays on this many days after the balance runs out, while the next charge comes.
    autopay_grace_days: int = 3
    trust_days: int = 3
    trust_fee_rub: int = 12
    # «+35% к первому пополнению»: the first top-up from first_bonus_min_rub before the gift runs out.
    first_bonus_enabled: bool = True
    first_bonus_min_rub: int = 200
    first_bonus_percent: int = 35
    # «Возвращайтесь с бонусом»: 10 days after a payer's money ran out, +percent to a top-up from min within days.
    return_bonus_enabled: bool = True
    return_bonus_min_rub: int = 200
    return_bonus_percent: int = 20
    return_bonus_days: int = 7
    sharing_alert_enabled: bool = True
    sharing_alert_simultaneous: int = 3
    sharing_alert_daily: int = 10
    sharing_block_enabled: bool = True
    sharing_block_simultaneous: int = 5
    sharing_block_daily: int = 25
    sharing_delete_device: bool = True
    sharing_penalty_enabled: bool = True
    sharing_penalty_balance_rub: int = -100000
    sharing_notify_user: bool = True
    no_traffic_alert_enabled: bool = True
    no_traffic_alert_min_mb: int = 1
    no_traffic_alert_after_minutes: int = 30
    connect_digest_enabled: bool = True
    panel_cleanup_enabled: bool = True
    panel_cleanup_days: int = 30
    balance_charge_interval: int = 600
    billing_concurrency: int = 12
    billing_bulk_chunk: int = 80
    promo_enabled: bool = False
    promo_codes: str = "TEST:3"
    router_enabled: bool = False
    router_rub: int = 490
    router_days: int = 30
    webapp_enabled: bool = False
    webapp_host: str = "0.0.0.0"
    webapp_port: int = 8080
    webapp_public_url: str = ""

    welcome_sticker_file_id: str = (
        "CAACAgIAAxkBAAEGvvRqovc3xHWk_tb7oHrXUIDKdJ8H2AACCAEAAjDUnRGbJRzV9mdkhT0E"
    )
    brand_name: str = "Лягушка VPN"
    support_username: str = "@way_proxy_support"
    admin_password: str = ""
    database_url: str = "postgresql://rmshop:rmshop@127.0.0.1:5432/rmshop"
    panel_sync_ttl: int = 60
    panel_sync_interval: int = 600
    panel_sync_page_size: int = 250
    panel_sync_tick_seconds: int = 20
    panel_sync_fallback_batch: int = 200
    panel_sync_concurrency: int = 8
    vpn_report_cooldown_sec: int = 900
    backup_keep_days: int = 14
    billing_events_keep_days: int = 14
    activity_log_keep_days: int = 90

    @property
    def admin_id_set(self) -> set[int]:
        return {int(x.strip()) for x in self.admin_ids.split(",") if x.strip().isdigit()}

    @property
    def squad_uuids(self) -> list[str]:
        return [x.strip() for x in self.remnawave_squad_uuids.split(",") if x.strip()]

    @property
    def cispay_configured(self) -> bool:
        return bool(self.cispay_shop_id.strip() and self.cispay_api_key.strip())

    @property
    def cispay_method_set(self) -> set[str]:
        if not self.cispay_configured:
            return set()
        return {x.strip().lower() for x in self.cispay_methods.split(",") if x.strip().lower() in {"sbp", "crypto", "card"}}

    @property
    def rub_pay_configured(self) -> bool:
        """CISPay takes rubles for at least one method."""
        return bool(self.cispay_method_set)

    def rub_method_ready(self, method: str) -> bool:
        key = str(method or "").lower()
        return key in self.cispay_method_set

    @property
    def plans(self) -> dict[str, dict]:
        return {
            "1m": {
                "title": "1 месяц",
                "days": 30,
                "stars": self.plan_1m_stars,
                "rub": self.plan_1m_rub,
                "rub_str": f"{self.plan_1m_rub:.2f}",
            },
            "3m": {
                "title": "3 месяца",
                "days": 90,
                "stars": self.plan_3m_stars,
                "rub": self.plan_3m_rub,
                "rub_str": f"{self.plan_3m_rub:.2f}",
            },
            "6m": {
                "title": "6 месяцев",
                "days": 180,
                "stars": self.plan_6m_stars,
                "rub": self.plan_6m_rub,
                "rub_str": f"{self.plan_6m_rub:.2f}",
            },
            "12m": {
                "title": "12 месяцев",
                "days": 365,
                "stars": self.plan_12m_stars,
                "rub": self.plan_12m_rub,
                "rub_str": f"{self.plan_12m_rub:.2f}",
            },
        }

    @property
    def shop_plans(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        amounts = [
            amount
            for amount in (50, 100, 150, 200, 300, 500, 1000)
            if self.balance_topup_min <= amount <= self.balance_topup_max
        ]
        if not amounts:
            amounts = [max(1, int(self.balance_topup_min or 1))]
        for amount in amounts:
            result[f"b{amount}"] = {
                "title": f"{amount} рублей",
                "days": 0,
                "stars": 0,
                "rub": float(amount),
                "rub_str": f"{amount:.2f}",
                "topup_rub": amount,
            }
        return result

    def router_plan(self) -> dict | None:
        return None

    def plan_by_code(self, code: str) -> dict | None:
        key = str(code or "").strip()
        if not key:
            return None
        if key == "router":
            return self.router_plan()
        plan = self.shop_plans.get(key)
        if plan:
            return plan
        legacy = self.plans.get(key)
        if legacy:
            try:
                rub = int(round(float(legacy.get("rub") or 0)))
            except (TypeError, ValueError):
                rub = 0
            if rub < 1:
                return None
            return {
                **legacy,
                "days": 0,
                "topup_rub": rub,
                "rub": float(rub),
                "rub_str": f"{rub:.2f}",
            }
        if not key.startswith("b"):
            return None
        raw = key[1:]
        if not raw.isdigit():
            return None
        amount = int(raw)
        if amount < self.balance_topup_min or amount > self.balance_topup_max:
            return None
        return {
            "title": f"{amount} рублей",
            "days": 0,
            "stars": 0,
            "rub": float(amount),
            "rub_str": f"{amount:.2f}",
            "topup_rub": amount,
        }

    def topup_rub_for_code(self, code: str | None) -> int:
        key = str(code or "").strip()
        if not key:
            return 0
        plan = self.plan_by_code(key) or self.plans.get(key)
        if plan:
            if plan.get("router"):
                try:
                    return int(round(float(plan.get("rub") or 0)))
                except (TypeError, ValueError):
                    return 0
            raw = plan.get("topup_rub")
            if raw in (None, ""):
                raw = plan.get("rub")
            try:
                return int(round(float(raw or 0)))
            except (TypeError, ValueError):
                return 0
        if key.startswith("b") and key[1:].isdigit():
            return int(key[1:])
        return 0

    @property
    def promo_map(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for chunk in self.promo_codes.split(","):
            part = chunk.strip()
            if not part or ":" not in part:
                continue
            code, days = part.split(":", 1)
            if code.strip() and days.strip().isdigit():
                result[code.strip().upper()] = int(days.strip())
        return result


SHOP_KEYS = frozenset(
    {
        "welcome_sticker_file_id",
        "brand_name",
        "support_username",
        "legal_offer_url",
        "legal_privacy_url",
        "vpn_day_price_rub",
        "max_devices",
        "remnawave_hwid_limit",
        "trial_enabled",
        "trial_days",
        "referral_program_enabled",
        "referral_reward_rub",
        "referral_invitee_reward_rub",
        "referral_mode",
        "referral_payout_enabled",
        "referral_payout_min",
        "story_reward_enabled",
        "story_reward_rub",
        "story_share_text",
        "story_check_minutes",
        "trust_enabled",
        "debt_day_enabled",
        "welcome_tariff_enabled",
        "welcome_support_enabled",
        "cabinet_price_enabled",
        "widgets_enabled",
        "frog_user_ids",
        "cases_enabled",
        "case_topup_min_rub",
        "case_subscription_count",
        "case_dup_bonus_rub",
        "autopay_grace_days",
        "trust_days",
        "trust_fee_rub",
        "first_bonus_enabled",
        "first_bonus_min_rub",
        "first_bonus_percent",
        "return_bonus_enabled",
        "return_bonus_min_rub",
        "return_bonus_percent",
        "return_bonus_days",
        "sharing_alert_enabled",
        "sharing_alert_simultaneous",
        "sharing_alert_daily",
        "sharing_block_enabled",
        "sharing_block_simultaneous",
        "sharing_block_daily",
        "sharing_delete_device",
        "sharing_penalty_enabled",
        "sharing_penalty_balance_rub",
        "sharing_notify_user",
        "tg_ads_rub_rate",
        "tg_ads_token",
        "no_traffic_alert_enabled",
        "no_traffic_alert_min_mb",
        "no_traffic_alert_after_minutes",
        "connect_digest_enabled",
        "panel_cleanup_enabled",
        "panel_cleanup_days",
        "referral_reward_days",
        "referral_invitee_days",
        "balance_topup_min",
        "balance_topup_max",
        "balance_topup_step",
        "promo_enabled",
        "promo_codes",
        "plan_1m_rub",
        "plan_3m_rub",
        "plan_6m_rub",
        "plan_12m_rub",
        "vpn_report_cooldown_sec",
        "admin_live_chat_id",
        "vpn_apps",
        "pay_methods",
        "payment_fees",
        "autopay_enabled",
        "notices",
        "faq_items",
        "ton_enabled",
        "ton_wallet",
        "ton_rate_margin_pct",
        "toncenter_api_key",
    }
)

_overlay: dict = {}


def set_shop_overlay(data: dict) -> None:
    global _overlay
    _overlay = {k: v for k, v in data.items() if k in SHOP_KEYS}


def shop_overlay() -> dict:
    return dict(_overlay)


@lru_cache
def _env_settings() -> Settings:
    return Settings()


def get_settings() -> Settings:
    base = _env_settings()
    update = dict(_overlay)
    # Promo redemption is always available, including installations with an old disabled setting.
    update["promo_enabled"] = False
    update["balance_enabled"] = True
    update["router_enabled"] = False
    update.pop("vpn_apps", None)
    update.pop("pay_methods", None)
    update.pop("payment_fees", None)
    update.pop("notices", None)
    update.pop("faq_items", None)
    if "remnawave_hwid_limit" in update:
        raw = update["remnawave_hwid_limit"]
        update["remnawave_hwid_limit"] = None if raw in (0, None, "") else int(raw)
    update["max_devices"] = 5
    update["balance_topup_max"] = 100000
    update["referral_mode"] = "classic"
    update["referral_payout_enabled"] = False
    if hasattr(base, "model_copy"):
        return base.model_copy(update=update)
    return base.copy(update=update)


def referral_is_payout() -> bool:
    settings = get_settings()
    mode = str(getattr(settings, "referral_mode", "") or "").strip().lower()
    if mode == "payout":
        return True
    if mode == "classic":
        return False
    return bool(settings.referral_payout_enabled)
