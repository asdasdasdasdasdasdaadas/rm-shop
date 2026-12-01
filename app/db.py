from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import hashlib
from decimal import Decimal, InvalidOperation
import json
import logging
import re
import secrets

import asyncpg
from typing import Any

from app.config import get_settings
from app.tg_err import is_user_blocked_bot, is_user_deactivated
from app.remnawave import panel_lifetime_traffic_bytes, panel_online_at, panel_used_traffic_bytes

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

_pool: asyncpg.Pool | None = None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_dict(row: asyncpg.Record | None) -> dict | None:
    if row is None:
        return None
    return dict(row)


async def init_db() -> None:
    global _pool
    settings = get_settings()
    _pool = await asyncpg.create_pool(
        settings.database_url,
        min_size=1,
        max_size=max(20, int(settings.billing_concurrency) + 8),
    )
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    async with _pool.acquire() as conn:
        # PostgreSQL must parse statement boundaries: semicolons can also occur
        # inside comments, strings and function bodies. asyncpg supports scripts.
        await conn.execute(schema)
    await _ensure_nudge_defaults()


async def migrate_legacy_promo_codes() -> None:
    if not get_settings().promo_enabled:
        return
    if (await get_kv("promo_codes_migrated_v1")) == "1":
        return
    settings = get_settings()
    for code, days in settings.promo_map.items():
        clean = str(code or "").strip().upper()
        try:
            day_n = int(days)
        except (TypeError, ValueError):
            continue
        if not clean or day_n < 1:
            continue
        await _pool_req().execute(
            """
            INSERT INTO promo_codes (code, days, enabled)
            VALUES ($1, $2, TRUE)
            ON CONFLICT (code) DO NOTHING
            """,
            clean,
            day_n,
        )
    await set_kv("promo_codes_migrated_v1", "1")


async def close_db() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def _ensure_nudge_defaults() -> None:
    if (await get_kv("nudge_defaults_v2")) != "1":
        for key in ("trial_nudge", "invite_nudge", "info_nudge"):
            await set_flag(key, True)
        await set_kv("nudge_defaults_v2", "1")
    if (await get_kv("nudge_defaults_v4")) != "1":
        await set_flag("story_nudge", False)
        await _pool_req().execute(
            """
            UPDATE users u
            SET story_nudge_sent_at = NULL
            WHERE u.story_nudge_sent_at IS NOT NULL
              AND u.story_rewarded_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM message_log m
                  WHERE m.telegram_id = u.telegram_id
                    AND m.kind = 'nudge_story'
                    AND m.status = 'sent'
              )
            """
        )
        await set_kv("nudge_defaults_v4", "1")
        await set_kv("nudge_defaults_v3", "1")
    if (await get_kv("nudge_defaults_v5")) != "1":
        await _pool_req().execute(
            """
            UPDATE users
            SET story_nudge_sent_at = NULL
            WHERE story_nudge_sent_at IS NOT NULL
              AND story_rewarded_at IS NULL
              AND story_pending_at IS NULL
              AND first_online_at IS NULL
            """
        )
        await set_kv("nudge_defaults_v5", "1")
    if (await get_kv("nudge_defaults_v6")) != "1":
        await set_flag("legal_nudge", True)
        await set_kv("nudge_defaults_v6", "1")
    if (await get_kv("welcome_intro_backfill")) != "1":
        await _pool_req().execute(
            """
            UPDATE users
            SET welcome_intro_sent_at = COALESCE(created_at, timezone('utc', now()))
            WHERE welcome_intro_sent_at IS NULL
            """
        )
        await set_kv("welcome_intro_backfill", "1")


def _pool_req() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("База не инициализирована")
    return _pool


async def upsert_user(
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    referred_by: int | None = None,
    ad_link_id: int | None = None,
    *,
    entry: str = "other",
    payload: str | None = None,
) -> dict | None:
    """`entry`/`payload` say how a brand-new user first reached us; they are kept only on the first insert."""
    pool = _pool_req()
    ref = referred_by if referred_by and referred_by != telegram_id else None
    payload = None if payload is None else str(payload).strip()[:128]
    ad_id = int(ad_link_id) if ad_link_id else None
    row = await pool.fetchrow(
        """
        WITH before AS (
            SELECT referred_by FROM users WHERE telegram_id = $1
        ),
        upsert AS (
            INSERT INTO users (telegram_id, username, first_name, referred_by, ad_link_id,
                               first_entry_via, first_start_payload)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = EXCLUDED.username,
                first_name = EXCLUDED.first_name,
                referred_by = CASE
                    WHEN users.referred_by IS NOT NULL THEN users.referred_by
                    WHEN EXCLUDED.referred_by IS NULL THEN users.referred_by
                    WHEN users.referral_rewarded
                      OR COALESCE(users.has_paid_topup, FALSE)
                      OR users.remnawave_id IS NOT NULL
                      OR EXISTS (
                          SELECT 1 FROM devices d WHERE d.telegram_id = users.telegram_id
                      )
                    THEN users.referred_by
                    ELSE EXCLUDED.referred_by
                END,
                -- Only a newcomer is the ad's: an old user pressing an ad link was not brought by it.
                ad_link_id = CASE WHEN users.ad_link_id IS NULL AND users.created_at >= NOW() - INTERVAL '10 minutes'
                                  THEN EXCLUDED.ad_link_id ELSE users.ad_link_id END,
                bot_blocked_at = NULL
            RETURNING telegram_id, username, first_name, referred_by
        )
        SELECT
            u.telegram_id,
            u.username,
            u.first_name,
            u.referred_by,
            (b.referred_by IS NULL AND u.referred_by IS NOT NULL) AS referral_attached
        FROM upsert u
        LEFT JOIN before b ON TRUE
        """,
        telegram_id,
        username,
        first_name,
        ref,
        ad_id,
        str(entry or "other")[:16],
        payload,
    )
    if ref and row:
        try:
            await pool.execute(
                """INSERT INTO referral_link_visits (referrer_id, visitor_id, attached)
                SELECT $1, $2, $3 WHERE EXISTS (SELECT 1 FROM users WHERE telegram_id = $1)
                ON CONFLICT (referrer_id, visitor_id) DO UPDATE
                SET attached = referral_link_visits.attached OR EXCLUDED.attached""",
                ref, telegram_id, row["referred_by"] == ref,
            )
        except Exception:
            logging.getLogger("rm-shop.db").exception("referral visit %s -> %s", ref, telegram_id)
    return _as_dict(row)


async def get_user(telegram_id: int) -> dict | None:
    row = await _pool_req().fetchrow("SELECT * FROM users WHERE telegram_id = $1", telegram_id)
    return _as_dict(row)


async def get_user_by_username(username: str) -> dict | None:
    nick = (username or "").strip().lstrip("@").lower()
    if not nick:
        return None
    row = await _pool_req().fetchrow(
        """
        SELECT *
        FROM users
        WHERE username IS NOT NULL
          AND lower(ltrim(username, '@')) = $1
        ORDER BY COALESCE(last_synced_at, created_at) DESC, telegram_id DESC
        LIMIT 1
        """,
        nick,
    )
    return _as_dict(row)


async def activate_connected_trial(telegram_id: int) -> None:
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            activated = await conn.fetchval("""UPDATE users SET trial_waiting_connection=FALSE
                WHERE telegram_id=$1 AND trial_waiting_connection AND first_online_at IS NOT NULL
                RETURNING telegram_id""", telegram_id)
            if activated:
                await conn.execute("""UPDATE devices SET last_billed_at=NULL,last_billed_on=NULL
                    WHERE telegram_id=$1 AND COALESCE(kind,'') <> 'router'""", telegram_id)


async def claim_first_online(telegram_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET first_online_at = COALESCE(first_online_at, timezone('utc', now()))
        WHERE telegram_id = $1
          AND (first_online_at IS NULL OR trial_waiting_connection)
        RETURNING telegram_id, username, first_name
        """,
        telegram_id,
    )
    if row:
        await activate_connected_trial(telegram_id)
    return _as_dict(row)


async def claim_first_online_for_panel_ids(panel_ids: list[int]) -> list[dict]:
    if not panel_ids:
        return []
    rows = await _pool_req().fetch(
        """
        UPDATE users u
        SET first_online_at = COALESCE(first_online_at, timezone('utc', now()))
        WHERE (u.first_online_at IS NULL OR u.trial_waiting_connection)
          AND (
              u.remnawave_id = ANY($1::bigint[])
              OR EXISTS (
                  SELECT 1
                  FROM devices d
                  WHERE d.telegram_id = u.telegram_id
                    AND d.remnawave_id = ANY($1::bigint[])
              )
          )
        RETURNING u.telegram_id, u.username, u.first_name
        """,
        panel_ids,
    )
    for row in rows:
        await activate_connected_trial(int(row["telegram_id"]))
    return [dict(r) for r in rows]


_AD_SLUG_RE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
_AD_RU = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
        "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
        "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
        "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
        "я": "ya",
    }
)


def normalize_ad_slug(raw: str, *, title: str = "") -> str:
    text = (raw or "").strip().lower().replace(" ", "_")
    if text.startswith("ad_"):
        text = text[3:]
    if not text:
        text = (title or "").strip().lower().translate(_AD_RU)
        text = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    if not text or not _AD_SLUG_RE.fullmatch(text) or len(text) > 32:
        text = "ad" + secrets.token_hex(3)
    return text[:32]


async def note_tg_profile(telegram_id: int, premium: bool | None, lang: str | None) -> None:
    """What Telegram tells about the person at /start: Premium and the interface language (app/tg_fraud.py)."""
    await _pool_req().execute(
        "UPDATE users SET tg_premium = $2, tg_lang = $3 WHERE telegram_id = $1",
        telegram_id, None if premium is None else bool(premium), (lang or "")[:8] or None)


async def touch_ad_link(slug: str) -> int | None:
    clean = (slug or "").strip().lower()
    if not _AD_SLUG_RE.fullmatch(clean):
        return None
    row = await _pool_req().fetchrow(
        """
        UPDATE ad_links
        SET clicks = COALESCE(clicks, 0) + 1
        WHERE slug = $1
        RETURNING id
        """,
        clean,
    )
    return int(row["id"]) if row else None


async def create_ad_link(
    title: str, slug: str = "", *, kind: str = "manual", partner_id: int | None = None
) -> dict:
    name = str(title or "").strip()
    if len(name) < 2:
        raise ValueError("Укажите название ссылки")
    if len(name) > 80:
        raise ValueError("Название слишком длинное")
    link_kind = str(kind or "manual").strip().lower() or "manual"
    if link_kind not in {"manual", "story"}:
        raise ValueError("Неизвестный тип ссылки")
    raw_slug = str(slug or "").strip()
    if raw_slug:
        candidate = raw_slug.lower()
        if candidate.startswith("ad_"):
            candidate = candidate[3:]
        candidate = candidate.replace(" ", "_")
        if not _AD_SLUG_RE.fullmatch(candidate) or not (2 <= len(candidate) <= 32):
            raise ValueError("Код: латиница, цифры и подчёркивание, от 2 до 32 знаков")
        if link_kind == "manual" and candidate.startswith("st_"):
            raise ValueError("Код st_ зарезервирован для сторис")
        base = candidate
    else:
        base = normalize_ad_slug("", title=name)
        if link_kind == "manual" and base.startswith("st_"):
            base = "ad" + secrets.token_hex(3)
    pool = _pool_req()
    for i in range(8):
        candidate = base if i == 0 else f"{base[:24]}_{secrets.token_hex(2)}"
        try:
            row = await pool.fetchrow(
                """
                INSERT INTO ad_links (slug, title, kind, partner_id)
                VALUES ($1, $2, $3, $4)
                RETURNING id, slug, title, kind, clicks, created_at, archived_at, partner_id
                """,
                candidate,
                name,
                link_kind,
                int(partner_id) if partner_id else None,
            )
            return dict(row)
        except asyncpg.exceptions.UniqueViolationError:
            continue
    raise ValueError("Не удалось подобрать код ссылки, задайте другой")


async def ensure_story_ad_link(
    telegram_id: int,
    *,
    username: str | None = None,
    first_name: str | None = None,
) -> dict:
    tid = int(telegram_id)
    slug = f"st_{tid}"
    if len(slug) > 32:
        slug = f"st{tid}"[:32]
    if username:
        title = f"Сторис @{str(username).lstrip('@')}"[:80]
    elif first_name:
        title = f"Сторис {first_name}"[:80]
    else:
        title = f"Сторис {tid}"[:80]
    pool = _pool_req()
    row = await pool.fetchrow(
        """
        INSERT INTO ad_links (slug, title, kind)
        VALUES ($1, $2, 'story')
        ON CONFLICT (slug) DO UPDATE SET
            title = EXCLUDED.title,
            kind = 'story',
            archived_at = NULL
        RETURNING id, slug, title, kind, clicks, created_at, archived_at
        """,
        slug,
        title,
    )
    return dict(row)


async def set_ad_link_spend(link_id: int, spend_rub: int | None) -> bool:
    return bool(await _pool_req().fetchval(
        "UPDATE ad_links SET spend_rub = $2 WHERE id = $1 RETURNING id", int(link_id), spend_rub))


async def archive_ad_link(link_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE ad_links
        SET archived_at = timezone('utc', now())
        WHERE id = $1 AND archived_at IS NULL AND COALESCE(kind, 'manual') = 'manual'
        RETURNING id
        """,
        int(link_id),
    )
    return bool(row)


async def save_tg_ads(ads: list[dict], currency: str, rate, slug_of) -> int:
    """Upsert Telegram Ads ads; ties each to the ad link with the slug of its URL. Returns how many are tied."""
    from decimal import Decimal
    pool = _pool_req()
    links = {r["slug"]: int(r["id"]) for r in await pool.fetch("SELECT id, slug FROM ad_links")}
    matched, seen = 0, []
    jdump = lambda v: json.dumps(v, ensure_ascii=False) if v else None  # noqa: E731
    for ad in ads:
        try:
            ad_id = int(ad.get("ad_id"))
        except (TypeError, ValueError):
            continue
        seen.append(ad_id)
        slug = slug_of(ad.get("promote_url"))
        link_id = links.get(slug) if slug else None
        matched += link_id is not None
        spent = Decimal(str(ad.get("spent_budget") or 0))
        created = ad.get("created_date")
        decline = ad.get("decline_reason") or {}
        await pool.execute(
            """INSERT INTO tg_ads (ad_id, title, promote_url, slug, ad_link_id, status, currency, cpm, spent, spent_rub,
                                    views, clicks, actions, created_at, synced_at, ad_text, remaining, daily_limit,
                                    is_paused, placement, target, schedule, decline_reason, gone_at)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,NOW(),$15,$16,$17,$18,$19,
                       $20::jsonb,$21::jsonb,$22,NULL)
               ON CONFLICT (ad_id) DO UPDATE SET title=EXCLUDED.title, promote_url=EXCLUDED.promote_url,
                   slug=EXCLUDED.slug, ad_link_id=EXCLUDED.ad_link_id, status=EXCLUDED.status,
                   currency=EXCLUDED.currency, cpm=EXCLUDED.cpm, spent=EXCLUDED.spent,
                   spent_rub=COALESCE(EXCLUDED.spent_rub, tg_ads.spent_rub), views=EXCLUDED.views,
                   clicks=EXCLUDED.clicks, actions=EXCLUDED.actions, created_at=EXCLUDED.created_at, synced_at=NOW(),
                   ad_text=EXCLUDED.ad_text, remaining=EXCLUDED.remaining, daily_limit=EXCLUDED.daily_limit,
                   is_paused=EXCLUDED.is_paused, placement=EXCLUDED.placement,
                   target=COALESCE(EXCLUDED.target, tg_ads.target), schedule=EXCLUDED.schedule,
                   decline_reason=EXCLUDED.decline_reason, gone_at=NULL""",
            ad_id, str(ad.get("title") or "")[:256], str(ad.get("promote_url") or "")[:512], slug, link_id,
            str(ad.get("status") or ""), str(ad.get("currency") or currency), Decimal(str(ad.get("cpm") or 0)), spent,
            int(round(spent * Decimal(rate))) if rate else None,
            int(ad.get("views") or 0), int(ad.get("clicks") or 0), int(ad.get("actions") or ad.get("joins") or 0),
            datetime.fromtimestamp(int(created), timezone.utc) if str(created or "").isdigit() else None,
            str(ad.get("text") or "")[:400], Decimal(str(ad.get("remaining_budget") or 0)),
            Decimal(str(ad.get("daily_budget_limit") or 0)), bool(ad.get("is_paused")),
            str(ad.get("placement") or ""), jdump(ad.get("target")), jdump(ad.get("schedule")),
            str(decline.get("text") or "")[:300] or None)
    if seen:
        await pool.execute("UPDATE tg_ads SET gone_at = NOW() WHERE gone_at IS NULL AND NOT (ad_id = ANY($1::bigint[]))",
                           seen)
    return matched


async def ad_link_greeting(link_id: int, telegram_id: int) -> str:
    """The link's greeting, only for a person this link brought (an old user tapping the ad gets none)."""
    return str(await _pool_req().fetchval(
        """SELECT l.greeting FROM ad_links l JOIN users u ON u.ad_link_id = l.id
           WHERE l.id = $1 AND u.telegram_id = $2""", int(link_id), int(telegram_id)) or "").strip()


async def tg_ads_unmatched() -> list[dict]:
    rows = await _pool_req().fetch(
        """SELECT ad_id, title, promote_url, status, views, clicks, spent, currency FROM tg_ads
           WHERE ad_link_id IS NULL ORDER BY spent DESC, ad_id DESC LIMIT 50""")
    return [dict(r) for r in rows]


# The ads page: «пользуются» — some device online within AD_ACTIVE_DAYS; «держатся» — of those who came at least
# AD_RETAIN_DAYS ago, the share still using it (fresh links are not flattered by people on their free days).
AD_ACTIVE_DAYS = 7
AD_RETAIN_DAYS = 14


async def list_ad_links(
    *, include_archived: bool = False, kind: str = "manual", partner_id: int | None = None
) -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT
            l.id,
            l.partner_id,
            p.title AS partner_title,
            l.slug,
            l.title,
            COALESCE(l.kind, 'manual') AS kind,
            COALESCE(l.clicks, 0)::int AS clicks,
            l.created_at,
            l.archived_at,
            COUNT(u.telegram_id)::int AS users,
            COUNT(u.telegram_id) FILTER (WHERE u.trial_used)::int AS trial,
            COUNT(u.telegram_id) FILTER (WHERE u.first_online_at IS NOT NULL)::int AS connected,
            COUNT(u.telegram_id) FILTER (WHERE EXISTS (
                SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND d.last_online_at > $4::timestamptz))::int AS active,
            COUNT(u.telegram_id) FILTER (WHERE COALESCE(u.has_paid_topup, FALSE) AND EXISTS (
                SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND d.last_online_at > $4::timestamptz))::int AS paying_active,
            COUNT(u.telegram_id) FILTER (WHERE u.created_at <= $5::timestamptz)::int AS matured,
            COUNT(u.telegram_id) FILTER (WHERE u.created_at <= $5::timestamptz AND EXISTS (
                SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND d.last_online_at > $4::timestamptz))::int AS retained,
            COUNT(u.telegram_id) FILTER (WHERE COALESCE(u.has_paid_topup, FALSE))::int AS paid,
            l.spend_rub,
            COALESCE((SELECT SUM(r.amount) FROM payment_receipts r JOIN users x ON x.telegram_id = r.telegram_id
                      WHERE x.ad_link_id = l.id), 0)::int AS revenue,
            (SELECT COUNT(*) FROM tg_ads a WHERE a.ad_link_id = l.id)::int AS tg_ads,
            (SELECT SUM(a.views) FROM tg_ads a WHERE a.ad_link_id = l.id)::int AS tg_views,
            (SELECT SUM(a.clicks) FROM tg_ads a WHERE a.ad_link_id = l.id)::int AS tg_clicks,
            (SELECT SUM(a.spent) FROM tg_ads a WHERE a.ad_link_id = l.id)::float AS tg_spent,
            (SELECT MIN(a.currency) FROM tg_ads a WHERE a.ad_link_id = l.id) AS tg_currency,
            (SELECT SUM(a.spent_rub) FROM tg_ads a WHERE a.ad_link_id = l.id)::int AS tg_spent_rub
        FROM ad_links l
        LEFT JOIN ad_partners p ON p.id = l.partner_id
        LEFT JOIN users u ON u.ad_link_id = l.id
        WHERE COALESCE(l.kind, 'manual') = $2
          AND ($1::bool OR l.archived_at IS NULL)
          AND ($3::bigint IS NULL OR l.partner_id = $3)
        GROUP BY l.id, p.title
        ORDER BY l.created_at DESC, l.id DESC
        """,
        bool(include_archived),
        str(kind or "manual"),
        int(partner_id) if partner_id else None,
        datetime.now(timezone.utc) - timedelta(days=AD_ACTIVE_DAYS),
        datetime.now(timezone.utc) - timedelta(days=AD_RETAIN_DAYS),
    )
    return [dict(r) for r in rows]


async def story_share_stats() -> dict:
    pool = _pool_req()
    summary = await pool.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (
                WHERE u.story_pending_at IS NOT NULL OR u.story_rewarded_at IS NOT NULL
            )::int AS shared,
            COUNT(*) FILTER (
                WHERE u.story_pending_at IS NOT NULL AND u.story_rewarded_at IS NULL
            )::int AS pending,
            COUNT(*) FILTER (WHERE u.story_rewarded_at IS NOT NULL)::int AS rewarded,
            COALESCE(SUM(COALESCE(l.clicks, 0)) FILTER (WHERE l.id IS NOT NULL), 0)::int AS clicks,
            COUNT(attr.telegram_id)::int AS users,
            COUNT(attr.telegram_id) FILTER (WHERE attr.trial_used)::int AS trial,
            COUNT(attr.telegram_id) FILTER (
                WHERE COALESCE(attr.has_paid_topup, FALSE)
            )::int AS paid
        FROM users u
        LEFT JOIN ad_links l
            ON l.slug = ('st_' || u.telegram_id::text)
           AND COALESCE(l.kind, 'manual') = 'story'
        LEFT JOIN users attr ON attr.ad_link_id = l.id
        WHERE u.story_pending_at IS NOT NULL
           OR u.story_rewarded_at IS NOT NULL
           OR l.id IS NOT NULL
        """
    )
    rows = await pool.fetch(
        """
        SELECT
            u.telegram_id,
            u.username,
            u.first_name,
            u.story_pending_at,
            u.story_rewarded_at,
            l.id AS ad_link_id,
            l.slug,
            COALESCE(l.clicks, 0)::int AS clicks,
            COUNT(attr.telegram_id)::int AS users,
            COUNT(attr.telegram_id) FILTER (WHERE attr.trial_used)::int AS trial,
            COUNT(attr.telegram_id) FILTER (
                WHERE COALESCE(attr.has_paid_topup, FALSE)
            )::int AS paid
        FROM users u
        LEFT JOIN ad_links l
            ON l.slug = ('st_' || u.telegram_id::text)
           AND COALESCE(l.kind, 'manual') = 'story'
        LEFT JOIN users attr ON attr.ad_link_id = l.id
        WHERE u.story_pending_at IS NOT NULL
           OR u.story_rewarded_at IS NOT NULL
           OR l.id IS NOT NULL
        GROUP BY u.telegram_id, l.id
        ORDER BY COALESCE(u.story_rewarded_at, u.story_pending_at, l.created_at) DESC NULLS LAST
        LIMIT 200
        """
    )
    return {"summary": dict(summary) if summary else {}, "items": [dict(r) for r in rows]}


async def claim_referral_reward(telegram_id: int, *, require_paid: bool = True) -> int | None:
    paid_sql = "AND COALESCE(has_paid_topup, FALSE)" if require_paid else ""
    row = await _pool_req().fetchrow(
        f"""
        UPDATE users
        SET referral_rewarded = TRUE
        WHERE telegram_id = $1
          AND referred_by IS NOT NULL
          AND referral_rewarded = FALSE
          {paid_sql}
        RETURNING referred_by
        """,
        telegram_id,
    )
    if not row:
        return None
    return int(row["referred_by"])


async def unclaim_referral_reward(telegram_id: int) -> None:
    await _pool_req().execute(
        "UPDATE users SET referral_rewarded = FALSE WHERE telegram_id = $1",
        telegram_id,
    )


async def claim_invitee_payment_bonus(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET referral_invitee_bonus_at = timezone('utc', now())
        WHERE telegram_id = $1
          AND referred_by IS NOT NULL
          AND referral_invitee_bonus_at IS NULL
          AND COALESCE(has_paid_topup, FALSE)
        RETURNING telegram_id
        """,
        int(telegram_id),
    )
    return bool(row)


async def start_story_check(telegram_id: int) -> bool:
    return False


async def approve_story_reward(telegram_id: int, amount: int) -> int | None:
    return None


async def reject_story_check(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET story_pending_at = NULL
        WHERE telegram_id = $1
          AND story_rewarded_at IS NULL
          AND story_pending_at IS NOT NULL
        RETURNING telegram_id
        """,
        telegram_id,
    )
    return bool(row)


def _mod_msg_key(kind: str, item_id: int) -> str:
    prefix = "story_mod" if kind == "story" else f"{kind}_mod"
    return f"{prefix}:{int(item_id)}"


async def set_mod_messages(kind: str, item_id: int, items: list[dict]) -> None:
    payload = json.dumps(items, ensure_ascii=False) if items else ""
    await set_kv(_mod_msg_key(kind, item_id), payload)


async def pop_mod_messages(kind: str, item_id: int) -> list[dict]:
    key = _mod_msg_key(kind, item_id)
    pool = _pool_req()
    async with pool.acquire() as conn:
        async with conn.transaction():
            raw = await conn.fetchval(
                "SELECT value FROM app_flags WHERE key = $1 FOR UPDATE",
                key,
            )
            await conn.execute(
                """
                INSERT INTO app_flags (key, value) VALUES ($1, '')
                ON CONFLICT (key) DO UPDATE SET value = ''
                """,
                key,
            )
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            out.append(
                {
                    "chat_id": int(item["chat_id"]),
                    "message_id": int(item["message_id"]),
                    "html": str(item.get("html") or ""),
                }
            )
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def set_story_mod_messages(telegram_id: int, items: list[dict]) -> None:
    await set_mod_messages("story", telegram_id, items)


async def pop_story_mod_messages(telegram_id: int) -> list[dict]:
    return await pop_mod_messages("story", telegram_id)


async def payout_due_story_rewards(minutes: int, amount: int) -> list[dict]:
    if minutes < 1 or amount <= 0:
        return []
    rows = await _pool_req().fetch(
        """
        UPDATE users
        SET story_rewarded_at = timezone('utc', now()),
            balance_rub = COALESCE(balance_rub, 0) + $2
        WHERE story_rewarded_at IS NULL
          AND story_pending_at IS NOT NULL
          AND story_pending_at <= timezone('utc', now()) - ($1::int * INTERVAL '1 minute')
        RETURNING telegram_id, balance_rub, first_name
        """,
        minutes,
        amount,
    )
    return [dict(r) for r in rows]


async def claim_story_reward(telegram_id: int, amount: int) -> int | None:
    if amount <= 0:
        return None
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET story_rewarded_at = timezone('utc', now()),
            balance_rub = COALESCE(balance_rub, 0) + $2
        WHERE telegram_id = $1
          AND story_rewarded_at IS NULL
        RETURNING balance_rub
        """,
        telegram_id,
        amount,
    )
    if not row:
        return None
    return int(row["balance_rub"])


async def accept_legal(telegram_id: int) -> None:
    await _pool_req().execute(
        "UPDATE users SET accepted_legal_at = $1 WHERE telegram_id = $2 AND accepted_legal_at IS NULL",
        _utc_now(),
        telegram_id,
    )


async def mark_bot_started(telegram_id: int) -> None:
    await _pool_req().execute(
        "UPDATE users SET bot_started_at = $1 WHERE telegram_id = $2 AND bot_started_at IS NULL",
        _utc_now(), telegram_id,
    )


async def mark_legal_notice(telegram_id: int) -> None:
    await _pool_req().execute(
        "UPDATE users SET legal_notice_at = $1 WHERE telegram_id = $2 AND legal_notice_at IS NULL",
        _utc_now(), telegram_id,
    )


async def accept_legal_after_notice(telegram_id: int) -> None:
    """Record a subsequent user action, never registration or elapsed time alone."""
    await _pool_req().execute(
        """UPDATE users SET accepted_legal_at = $1
           WHERE telegram_id = $2 AND accepted_legal_at IS NULL
             AND legal_notice_at IS NOT NULL""",
        _utc_now(), telegram_id,
    )


async def claim_welcome_intro(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET welcome_intro_sent_at = timezone('utc', now()), welcome_support_pending=TRUE
        WHERE telegram_id = $1
          AND welcome_intro_sent_at IS NULL
        RETURNING telegram_id
        """,
        int(telegram_id),
    )
    return bool(row)


async def set_welcome_sticker_file_id(file_id: str) -> None:
    await set_kv("welcome_sticker_file_id", str(file_id or "").strip())


async def mark_trial_used(telegram_id: int, remnawave_id: int | None = None) -> None:
    if remnawave_id is not None:
        await _pool_req().execute(
            "UPDATE users SET trial_used = TRUE, remnawave_id = $1 WHERE telegram_id = $2",
            remnawave_id,
            telegram_id,
        )
    else:
        await _pool_req().execute(
            "UPDATE users SET trial_used = TRUE WHERE telegram_id = $1",
            telegram_id,
        )


async def claim_trial_balance(telegram_id: int, amount: int, *, signup_only: bool = False) -> int | None:
    if amount < 1:
        return None
    extra = ""
    if signup_only:
        extra = """
          AND COALESCE(has_paid_topup, FALSE) = FALSE
          AND remnawave_id IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM devices d WHERE d.telegram_id = users.telegram_id
          )
        """
    row = await _pool_req().fetchrow(
        f"""
        UPDATE users SET
            trial_used = TRUE,
            gift_claimed_at = NOW(),
            trial_waiting_connection = first_online_at IS NULL,
            balance_rub = COALESCE(balance_rub, 0) + $2,
            low_balance_notified_at = NULL
        WHERE telegram_id = $1
          AND trial_used = FALSE
          {extra}
        RETURNING balance_rub
        """,
        telegram_id,
        amount,
    )
    if not row:
        return None
    return int(row["balance_rub"])


async def save_panel_id(telegram_id: int, remnawave_id: int) -> None:
    await _pool_req().execute(
        "UPDATE users SET remnawave_id = $1 WHERE telegram_id = $2",
        remnawave_id,
        telegram_id,
    )


async def save_panel_snapshot(telegram_id: int, panel: dict | None) -> None:
    if not panel:
        await _pool_req().execute(
            "UPDATE users SET last_synced_at = $1 WHERE telegram_id = $2",
            _utc_now(),
            telegram_id,
        )
        return
    raw_id = panel.get("id")
    remnawave_id = None
    try:
        if raw_id is not None and str(raw_id).isdigit():
            remnawave_id = int(raw_id)
    except (TypeError, ValueError):
        remnawave_id = None
    uuid = str(panel.get("uuid") or "") or None
    expire_raw = panel.get("expireAt")
    expire_at = None
    if expire_raw:
        try:
            expire_at = datetime.fromisoformat(str(expire_raw).replace("Z", "+00:00"))
        except ValueError:
            expire_at = None
    used = panel_used_traffic_bytes(panel)
    life = panel_lifetime_traffic_bytes(panel)
    await _pool_req().execute(
        """
        UPDATE users SET
            remnawave_id = COALESCE($2, remnawave_id),
            remnawave_uuid = COALESCE($3, remnawave_uuid),
            expire_at = $4,
            panel_status = $5,
            subscription_url = $6,
            last_synced_at = $7,
            used_traffic_bytes = COALESCE($8, used_traffic_bytes),
            lifetime_traffic_bytes = GREATEST(COALESCE($9::bigint, 0::bigint), COALESCE(lifetime_traffic_bytes, 0::bigint))
        WHERE telegram_id = $1
        """,
        telegram_id,
        remnawave_id,
        uuid,
        expire_at,
        str(panel.get("status") or "") or None,
        panel.get("subscriptionUrl") or None,
        _utc_now(),
        used,
        life,
    )
    if remnawave_id is not None:
        await _pool_req().execute(
            """
            UPDATE devices SET
                used_traffic_bytes = COALESCE($2, used_traffic_bytes),
                lifetime_traffic_bytes = GREATEST(COALESCE($3::bigint, 0::bigint), COALESCE(lifetime_traffic_bytes, 0::bigint))
            WHERE remnawave_id = $1
            """,
            remnawave_id,
            used,
            life,
        )


def _panel_sync_tuple(panel: dict) -> tuple | None:
    raw_id = panel.get("id")
    remnawave_id = None
    try:
        if raw_id is not None and str(raw_id).isdigit():
            remnawave_id = int(raw_id)
    except (TypeError, ValueError):
        remnawave_id = None
    uuid = str(panel.get("uuid") or "") or None
    expire_raw = panel.get("expireAt")
    expire_at = None
    if expire_raw:
        try:
            expire_at = datetime.fromisoformat(str(expire_raw).replace("Z", "+00:00"))
        except ValueError:
            expire_at = None
    status = str(panel.get("status") or "") or None
    sub = panel.get("subscriptionUrl") or None
    online = panel_online_at(panel)
    used = panel_used_traffic_bytes(panel)
    life = panel_lifetime_traffic_bytes(panel)
    if remnawave_id is None and not uuid:
        return None
    from app.remnawave import panel_sub_opened_at, panel_user_agent
    opened = panel_sub_opened_at(panel)
    agent = (panel_user_agent(panel) or "")[:120] or None
    return remnawave_id, uuid, expire_at, status, sub, online, used, life, opened, agent


async def apply_panel_snapshots(panels: list[dict]) -> int:
    rows = []
    seen: set[tuple] = set()
    for panel in panels:
        if not isinstance(panel, dict):
            continue
        parsed = _panel_sync_tuple(panel)
        if not parsed:
            continue
        key = (parsed[0], parsed[1])
        if key in seen:
            continue
        seen.add(key)
        rows.append(parsed)
    if not rows:
        return 0
    ids = [r[0] for r in rows]
    uuids = [r[1] for r in rows]
    expires = [r[2] for r in rows]
    statuses = [r[3] for r in rows]
    subs = [r[4] for r in rows]
    onlines = [r[5] for r in rows]
    used = [r[6] for r in rows]
    life = [r[7] for r in rows]
    opened = [r[8] for r in rows]
    agents = [r[9] for r in rows]
    now = _utc_now()
    pool = _pool_req()
    await pool.execute(
        """
        UPDATE devices d SET
            remnawave_uuid = COALESCE(v.uuid, d.remnawave_uuid),
            subscription_url = COALESCE(v.sub, d.subscription_url),
            expire_at = COALESCE(v.expire_at, d.expire_at),
            panel_status = COALESCE(v.status, d.panel_status),
            last_online_at = CASE
                WHEN v.online_at IS NULL THEN d.last_online_at
                WHEN d.last_online_at IS NULL OR v.online_at > d.last_online_at THEN v.online_at
                ELSE d.last_online_at
            END,
            used_traffic_bytes = COALESCE(v.used_bytes, d.used_traffic_bytes),
            lifetime_traffic_bytes = GREATEST(COALESCE(v.life_bytes, 0), COALESCE(d.lifetime_traffic_bytes, 0)),
            sub_opened_at = CASE
                WHEN v.opened_at IS NULL THEN d.sub_opened_at
                WHEN d.sub_opened_at IS NULL OR v.opened_at < d.sub_opened_at THEN v.opened_at
                ELSE d.sub_opened_at
            END,
            sub_app = COALESCE(d.sub_app, v.agent)
        FROM unnest(
            $1::bigint[], $2::text[], $3::timestamptz[], $4::text[], $5::text[],
            $6::timestamptz[], $7::bigint[], $8::bigint[], $9::timestamptz[], $10::text[]
        ) AS v(pid, uuid, expire_at, status, sub, online_at, used_bytes, life_bytes, opened_at, agent)
        WHERE d.remnawave_id IS NOT NULL AND d.remnawave_id = v.pid
        """,
        ids,
        uuids,
        expires,
        statuses,
        subs,
        onlines,
        used,
        life,
        opened,
        agents,
    )
    result = await pool.execute(
        """
        UPDATE users u SET
            remnawave_uuid = COALESCE(v.uuid, u.remnawave_uuid),
            expire_at = v.expire_at,
            panel_status = v.status,
            subscription_url = COALESCE(v.sub, u.subscription_url),
            last_synced_at = $8,
            used_traffic_bytes = COALESCE(v.used_bytes, u.used_traffic_bytes),
            lifetime_traffic_bytes = GREATEST(COALESCE(v.life_bytes, 0), COALESCE(u.lifetime_traffic_bytes, 0))
        FROM unnest(
            $1::bigint[], $2::text[], $3::timestamptz[], $4::text[], $5::text[],
            $6::bigint[], $7::bigint[]
        ) AS v(pid, uuid, expire_at, status, sub, used_bytes, life_bytes)
        WHERE u.remnawave_id IS NOT NULL AND u.remnawave_id = v.pid
        """,
        ids,
        uuids,
        expires,
        statuses,
        subs,
        used,
        life,
        now,
    )
    await pool.execute(
        """
        UPDATE users u SET
            remnawave_id = COALESCE(u.remnawave_id, v.pid),
            remnawave_uuid = COALESCE(v.uuid, u.remnawave_uuid),
            expire_at = v.expire_at,
            panel_status = v.status,
            subscription_url = COALESCE(v.sub, u.subscription_url),
            last_synced_at = $8,
            used_traffic_bytes = COALESCE(v.used_bytes, u.used_traffic_bytes),
            lifetime_traffic_bytes = GREATEST(COALESCE(v.life_bytes, 0), COALESCE(u.lifetime_traffic_bytes, 0))
        FROM unnest(
            $1::bigint[], $2::text[], $3::timestamptz[], $4::text[], $5::text[],
            $6::bigint[], $7::bigint[]
        ) AS v(pid, uuid, expire_at, status, sub, used_bytes, life_bytes)
        WHERE COALESCE(u.remnawave_uuid, '') <> ''
          AND v.uuid IS NOT NULL
          AND u.remnawave_uuid = v.uuid
          AND (u.remnawave_id IS NULL OR u.remnawave_id = v.pid)
        """,
        ids,
        uuids,
        expires,
        statuses,
        subs,
        used,
        life,
        now,
    )
    await track_reminder_connections()
    try:
        return int(str(result).split()[-1])
    except (TypeError, ValueError, IndexError):
        return len(rows)


async def list_stale_panel_telegram_ids(limit: int) -> list[int]:
    rows = await _pool_req().fetch(
        """
        SELECT telegram_id FROM users
        WHERE remnawave_id IS NOT NULL OR COALESCE(remnawave_uuid, '') <> ''
        ORDER BY last_synced_at NULLS FIRST, telegram_id
        LIMIT $1
        """,
        limit,
    )
    return [int(r["telegram_id"]) for r in rows]


async def save_device_subscription(remnawave_id: int, panel: dict | None) -> str | None:
    if not panel:
        return None
    uuid = str(panel.get("uuid") or "") or None
    expire_raw = panel.get("expireAt")
    expire_at = None
    if expire_raw:
        try:
            expire_at = datetime.fromisoformat(str(expire_raw).replace("Z", "+00:00"))
        except ValueError:
            expire_at = None
    row = await _pool_req().fetchrow(
        """
        UPDATE devices SET
            remnawave_uuid = COALESCE($2, remnawave_uuid),
            subscription_url = $3,
            expire_at = COALESCE($4, expire_at),
            panel_status = COALESCE($5, panel_status),
            used_traffic_bytes = COALESCE($6, used_traffic_bytes),
            lifetime_traffic_bytes = GREATEST(COALESCE($7::bigint, 0::bigint), COALESCE(lifetime_traffic_bytes, 0::bigint))
        WHERE remnawave_id = $1
        RETURNING title
        """,
        remnawave_id,
        uuid,
        panel.get("subscriptionUrl") or None,
        expire_at,
        str(panel.get("status") or "") or None,
        panel_used_traffic_bytes(panel),
        panel_lifetime_traffic_bytes(panel),
    )
    return str(row["title"]) if row and row.get("title") else None


async def list_devices_for_users(telegram_ids: list[int]) -> list[dict]:
    if not telegram_ids:
        return []
    rows = await _pool_req().fetch(
        "SELECT * FROM devices WHERE telegram_id = ANY($1::bigint[]) ORDER BY id",
        telegram_ids,
    )
    return [dict(r) for r in rows]


async def set_device_last_online(device_id: int, online_at) -> None:
    await _pool_req().execute(
        "UPDATE devices SET last_online_at = $2 WHERE id = $1",
        device_id,
        online_at,
    )
    await track_reminder_connections()


async def list_panel_telegram_ids() -> list[int]:
    rows = await _pool_req().fetch(
        """
        SELECT telegram_id FROM users
        WHERE remnawave_id IS NOT NULL OR remnawave_uuid IS NOT NULL
        """
    )
    return [int(r["telegram_id"]) for r in rows]


async def list_panel_accounts() -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT telegram_id, remnawave_id, remnawave_uuid, NULL::text AS title
        FROM users
        WHERE remnawave_id IS NOT NULL OR COALESCE(remnawave_uuid, '') <> ''
        UNION ALL
        SELECT telegram_id, remnawave_id, NULL, title
        FROM devices
        WHERE remnawave_id IS NOT NULL
        """
    )
    seen: set[str] = set()
    out: list[dict] = []
    for row in rows:
        item = dict(row)
        key = str(item.get("remnawave_id") or item.get("remnawave_uuid") or "")
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def save_payment(telegram_id: int, plan_code: str, stars: int, payment_id: str) -> bool:
    try:
        await _pool_req().execute(
            """
            INSERT INTO payments (telegram_id, plan_code, stars, telegram_payment_id)
            VALUES ($1, $2, $3, $4)
            """,
            telegram_id,
            plan_code,
            stars,
            payment_id,
        )
        return True
    except asyncpg.exceptions.UniqueViolationError:
        return False


async def add_balance_days(telegram_id: int, days: int) -> int:
    row = await _pool_req().fetchrow(
        """
        UPDATE users SET balance_days = COALESCE(balance_days, 0) + $2
        WHERE telegram_id = $1
        RETURNING balance_days
        """,
        telegram_id,
        days,
    )
    return int(row["balance_days"]) if row else 0


async def credit_referral_rub(telegram_id: int, amount: int) -> int:
    if amount < 1:
        local = await get_user(telegram_id)
        return int((local or {}).get("balance_rub") or 0)
    row = await _pool_req().fetchrow(
        """
        UPDATE users SET
            balance_rub = COALESCE(balance_rub, 0) + $2,
            referral_earned = COALESCE(referral_earned, 0) + $2,
            low_balance_notified_at = NULL
        WHERE telegram_id = $1
        RETURNING balance_rub
        """,
        telegram_id,
        amount,
    )
    return int(row["balance_rub"]) if row else 0


async def ensure_referral_earned(telegram_id: int, amount: int) -> int:
    need = max(0, int(amount or 0))
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET referral_earned = $2
        WHERE telegram_id = $1
          AND COALESCE(referral_earned, 0) < $2
        RETURNING referral_earned
        """,
        int(telegram_id),
        need,
    )
    if row:
        return int(row["referral_earned"] or 0)
    local = await get_user(telegram_id)
    return int((local or {}).get("referral_earned") or 0)


async def referral_credit_sum(telegram_id: int) -> int:
    val = await _pool_req().fetchval(
        """
        SELECT COALESCE(SUM(amount), 0)::int
        FROM billing_events
        WHERE telegram_id = $1
          AND kind = 'referral'
          AND amount > 0
        """,
        int(telegram_id),
    )
    return int(val or 0)


async def referral_wallet(telegram_id: int) -> dict:
    row = await _pool_req().fetchrow(
        """
        SELECT
            COALESCE(u.balance_rub, 0)::int AS balance_rub,
            COALESCE(u.referral_earned, 0)::int AS referral_earned,
            COALESCE(u.referral_withdrawn, 0)::int AS referral_withdrawn,
            COALESCE((
                SELECT SUM(p.amount)::int
                FROM referral_payouts p
                WHERE p.telegram_id = u.telegram_id AND p.status = 'pending'
            ), 0) AS pending
        FROM users u
        WHERE u.telegram_id = $1
        """,
        telegram_id,
    )
    if not row:
        return {
            "balance_rub": 0,
            "earned": 0,
            "withdrawn": 0,
            "pending": 0,
            "available": 0,
        }
    earned = int(row["referral_earned"] or 0)
    withdrawn = int(row["referral_withdrawn"] or 0)
    pending = int(row["pending"] or 0)
    leftover = max(0, earned - withdrawn - pending)
    balance = int(row["balance_rub"] or 0)
    return {
        "balance_rub": balance,
        "earned": earned,
        "withdrawn": withdrawn,
        "pending": pending,
        "available": min(max(0, balance), leftover),
    }


async def list_referred_friends(telegram_id: int, limit: int = 80) -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT
            first_name,
            username,
            COALESCE(has_paid_topup, FALSE) AS paid,
            created_at
        FROM users
        WHERE referred_by = $1
        ORDER BY COALESCE(has_paid_topup, FALSE) ASC, created_at DESC
        LIMIT $2
        """,
        int(telegram_id),
        max(1, min(int(limit), 80)),
    )
    friends: list[dict] = []
    for row in rows:
        name = str(row["first_name"] or "").strip() or "друг"
        handle = str(row["username"] or "").strip().lstrip("@")
        paid = bool(row["paid"])
        friends.append(
            {
                "name": name[:64],
                "username": handle[:32] if handle else None,
                "paid": paid,
                "status": "есть оплата" if paid else "ещё без оплаты",
            }
        )
    return friends


async def referral_stats(telegram_id: int) -> dict:
    row = await _pool_req().fetchrow(
        """
        SELECT
            COUNT(*)::int AS invited,
            COUNT(*) FILTER (WHERE referral_rewarded)::int AS rewarded
        FROM users
        WHERE referred_by = $1
        """,
        int(telegram_id),
    )
    if not row:
        return {"invited": 0, "rewarded": 0}
    return {
        "invited": int(row["invited"] or 0),
        "rewarded": int(row["rewarded"] or 0),
    }


async def create_referral_payout(telegram_id: int, amount: int, details: str) -> dict | None:
    if amount < 1:
        return None
    note = (details or "").strip()
    pool = _pool_req()
    async with pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                """
                SELECT
                    COALESCE(balance_rub, 0)::int AS balance_rub,
                    COALESCE(referral_earned, 0)::int AS referral_earned,
                    COALESCE(referral_withdrawn, 0)::int AS referral_withdrawn
                FROM users
                WHERE telegram_id = $1
                FOR UPDATE
                """,
                telegram_id,
            )
            if not user:
                return None
            exists = await conn.fetchval(
                """
                SELECT 1 FROM referral_payouts
                WHERE telegram_id = $1 AND status = 'pending'
                """,
                telegram_id,
            )
            if exists:
                return None
            leftover = max(
                0,
                int(user["referral_earned"]) - int(user["referral_withdrawn"]),
            )
            available = min(int(user["balance_rub"]), leftover)
            if available < amount:
                return None
            spent = await conn.fetchrow(
                """
                UPDATE users SET balance_rub = balance_rub - $2
                WHERE telegram_id = $1 AND COALESCE(balance_rub, 0) >= $2
                RETURNING balance_rub
                """,
                telegram_id,
                amount,
            )
            if not spent:
                return None
            row = await conn.fetchrow(
                """
                INSERT INTO referral_payouts (telegram_id, amount, details, status)
                VALUES ($1, $2, $3, 'pending')
                RETURNING *
                """,
                telegram_id,
                amount,
                note,
            )
    return _jsonable(dict(row)) if row else None


async def get_referral_payout(payout_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        "SELECT * FROM referral_payouts WHERE id = $1",
        payout_id,
    )
    return _jsonable(dict(row)) if row else None


async def resolve_referral_payout(
    payout_id: int, action: str, admin_id: int | None = None
) -> str:
    if action not in {"paid", "rejected"}:
        return "Неизвестное действие"
    pool = _pool_req()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM referral_payouts WHERE id = $1 FOR UPDATE",
                payout_id,
            )
            if not row:
                return "Заявка не найдена"
            if row["status"] != "pending":
                return "Заявка уже обработана"
            telegram_id = int(row["telegram_id"])
            amount = int(row["amount"])
            if action == "rejected":
                await conn.execute(
                    """
                    UPDATE users SET
                        balance_rub = COALESCE(balance_rub, 0) + $2,
                        low_balance_notified_at = NULL
                    WHERE telegram_id = $1
                    """,
                    telegram_id,
                    amount,
                )
            else:
                await conn.execute(
                    """
                    UPDATE users SET
                        referral_withdrawn = COALESCE(referral_withdrawn, 0) + $2
                    WHERE telegram_id = $1
                    """,
                    telegram_id,
                    amount,
                )
            await conn.execute(
                """
                UPDATE referral_payouts
                SET status = $2, resolved_at = timezone('utc', now()), resolved_by = $3
                WHERE id = $1
                """,
                payout_id,
                action,
                admin_id,
            )
    return "ok"


async def admin_list_payouts(
    query: str, limit: int, offset: int, extra: dict | None = None
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = extra or {}
    clauses: list[str] = []
    args: list = []
    q = query.strip()
    if q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(p.telegram_id::text LIKE ${n}
               OR COALESCE(u.username, '') ILIKE ${n}
               OR COALESCE(u.first_name, '') ILIKE ${n}
               OR COALESCE(p.details, '') ILIKE ${n})"""
        )
    status = str(extra.get("status") or "").strip()
    if status:
        args.append(status)
        clauses.append(f"p.status = ${len(args)}")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = await pool.fetchval(
        f"""
        SELECT COUNT(*)::int
        FROM referral_payouts p
        JOIN users u ON u.telegram_id = p.telegram_id
        {where}
        """,
        *args,
    )
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT
            p.*,
            u.username,
            u.first_name,
            COALESCE(u.referral_earned, 0)::int AS referral_earned,
            COALESCE(u.referral_withdrawn, 0)::int AS referral_withdrawn,
            COALESCE(u.balance_rub, 0)::int AS balance_rub
        FROM referral_payouts p
        JOIN users u ON u.telegram_id = p.telegram_id
        {where}
        ORDER BY
            CASE WHEN p.status = 'pending' THEN 0 ELSE 1 END,
            p.created_at DESC
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args,
        limit,
        offset,
    )
    return [_jsonable(dict(r)) for r in rows], int(total or 0)


async def add_balance_rub(telegram_id: int, amount: int) -> int:
    if amount == 0:
        local = await get_user(telegram_id)
        return int((local or {}).get("balance_rub") or 0)
    row = await _pool_req().fetchrow(
        """
        UPDATE users SET
            balance_rub = COALESCE(balance_rub, 0) + $2,
            low_balance_notified_at = CASE
                WHEN $2 > 0 THEN NULL
                ELSE low_balance_notified_at
            END
        WHERE telegram_id = $1
        RETURNING balance_rub
        """,
        telegram_id,
        amount,
    )
    return int(row["balance_rub"]) if row else 0


async def claim_low_balance_notice(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET low_balance_notified_at = timezone('utc', now())
        WHERE telegram_id = $1
          AND bot_started_at IS NOT NULL AND bot_blocked_at IS NULL
          AND blocked_at IS NULL AND billing_paused_at IS NULL
          AND (
            low_balance_notified_at IS NULL
            OR low_balance_notified_at <= timezone('utc', now()) - INTERVAL '24 hours'
          )
          AND NOT EXISTS (SELECT 1 FROM message_log m WHERE m.telegram_id=users.telegram_id
              AND m.status='sent' AND m.kind IN ('low_balance','cabinet_link','nudge_first_online')
              AND m.created_at > timezone('utc', now()) - INTERVAL '24 hours')
        RETURNING telegram_id
        """,
        telegram_id,
    )
    return row is not None


async def mark_paid_topup(telegram_id: int) -> None:
    await _pool_req().execute(
        """UPDATE users SET has_paid_topup = TRUE, checkout_started_at = NULL, first_paid_at = COALESCE(first_paid_at, NOW()),
        trial_end_nudge_at=CASE WHEN COALESCE(balance_rub,0) > $2 * GREATEST(1,
          (SELECT COUNT(*) FROM devices WHERE telegram_id=$1 AND COALESCE(kind,'') <> 'router'))
          THEN NULL ELSE trial_end_nudge_at END WHERE telegram_id = $1""",
        telegram_id, max(1,get_settings().vpn_day_price_rub),
    )


async def flag_on(key: str, *, default: bool = False) -> bool:
    val = await _pool_req().fetchval("SELECT value FROM app_flags WHERE key = $1", key)
    if val is None or str(val).strip() == "":
        return default
    return str(val).lower() in {"1", "true", "on", "yes"}


async def set_flag(key: str, on: bool) -> None:
    await set_kv(key, "1" if on else "0")


async def get_kv(key: str) -> str:
    val = await _pool_req().fetchval("SELECT value FROM app_flags WHERE key = $1", key)
    return str(val or "")


async def set_kv(key: str, value: str) -> None:
    await _pool_req().execute(
        """
        INSERT INTO app_flags (key, value) VALUES ($1, $2)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """,
        key,
        value,
    )


async def get_flags() -> dict:
    rows = await _pool_req().fetch("SELECT key, value FROM app_flags")
    data = {str(r["key"]): str(r["value"] or "") for r in rows}

    def _on(key: str) -> bool:
        return data.get(key, "").lower() in {"1", "true", "on", "yes"}

    return {
        "maintenance": _on("maintenance"),
        "billing_paused": _on("billing_paused"),
        "trial_nudge": _on("trial_nudge"),
        "payment_nudge": _on("payment_nudge"),
        "invite_nudge": _on("invite_nudge"),
        "info_nudge": _on("info_nudge"),
        "story_nudge": False,
        "legal_nudge": _on("legal_nudge"),
        "maintenance_notice": data.get("maintenance_notice") or "",
    }


async def set_job_report(name: str, payload: dict) -> None:
    data = dict(payload)
    data["at"] = _utc_now().isoformat()
    await set_kv(f"job:{name}", json.dumps(data, ensure_ascii=False, default=str))


async def get_job_report(name: str) -> dict | None:
    raw = (await get_kv(f"job:{name}")).strip()
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


async def open_trust_loan(telegram_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """
        SELECT * FROM trust_loans
        WHERE telegram_id = $1 AND collected_at IS NULL
        ORDER BY id DESC
        LIMIT 1
        """,
        telegram_id,
    )
    return _as_dict(row)


async def trust_unlocked_by_topup(telegram_id: int) -> bool:
    """A later loan needs a paid balance top-up after the previous one. The first still needs a payment, checked separately."""
    taken_at = await _pool_req().fetchval(
        """
        SELECT taken_at FROM trust_loans
        WHERE telegram_id = $1
        ORDER BY taken_at DESC, id DESC
        LIMIT 1
        """,
        telegram_id,
    )
    if taken_at is None:
        return True
    return bool(
        await _pool_req().fetchval(
            """
            SELECT 1 FROM payment_receipts
            WHERE telegram_id = $1
              AND COALESCE(router_days, 0) = 0
              AND amount > 0
              AND created_at > $2
            LIMIT 1
            """,
            telegram_id,
            taken_at,
        )
    )


async def take_trust_loan(telegram_id: int, credit: int, due_at, debt: int | None = None) -> dict:
    repay = int(debt if debt is not None else credit)
    row = await _pool_req().fetchrow(
        """
        INSERT INTO trust_loans (telegram_id, amount, due_at)
        VALUES ($1, $2, $3)
        RETURNING *
        """,
        telegram_id,
        repay,
        due_at,
    )
    await add_balance_rub(telegram_id, int(credit))
    return dict(row) if row else {"amount": repay, "due_at": due_at}


async def due_trust_loans() -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT * FROM trust_loans
        WHERE collected_at IS NULL AND due_at <= timezone('utc', now())
        ORDER BY id
        """
    )
    return [dict(r) for r in rows]


async def collect_trust_loan(loan_id: int, telegram_id: int, amount: int) -> None:
    await add_balance_rub(telegram_id, -abs(amount))
    await _pool_req().execute(
        "UPDATE trust_loans SET collected_at = timezone('utc', now()) WHERE id = $1 AND collected_at IS NULL",
        loan_id,
    )


async def user_is_blocked(telegram_id: int) -> bool:
    val = await _pool_req().fetchval(
        "SELECT blocked_at IS NOT NULL FROM users WHERE telegram_id = $1",
        telegram_id,
    )
    return bool(val)


async def user_billing_paused(telegram_id: int) -> bool:
    val = await _pool_req().fetchval(
        "SELECT billing_paused_at IS NOT NULL FROM users WHERE telegram_id = $1",
        telegram_id,
    )
    return bool(val)


async def set_user_billing_paused(telegram_id: int, paused: bool) -> bool:
    pool = _pool_req()
    if paused:
        result = await pool.execute(
            """
            UPDATE users
            SET billing_paused_at = COALESCE(billing_paused_at, $2)
            WHERE telegram_id = $1
            """,
            telegram_id,
            _utc_now(),
        )
    else:
        result = await pool.execute(
            "UPDATE users SET billing_paused_at = NULL WHERE telegram_id = $1",
            telegram_id,
        )
    return result == "UPDATE 1"


async def set_user_blocked(telegram_id: int, blocked: bool, reason: str | None = None) -> bool:
    pool = _pool_req()
    if blocked:
        note = (reason or "").strip()[:500] or None
        result = await pool.execute(
            """
            UPDATE users
            SET blocked_at = COALESCE(blocked_at, $2),
                blocked_reason = $3
            WHERE telegram_id = $1
            """,
            telegram_id,
            _utc_now(),
            note,
        )
    else:
        result = await pool.execute(
            "UPDATE users SET blocked_at = NULL, blocked_reason = NULL WHERE telegram_id = $1",
            telegram_id,
        )
    return result == "UPDATE 1"


async def mark_bot_blocked(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET bot_blocked_at = COALESCE(bot_blocked_at, $2)
        WHERE telegram_id = $1
        RETURNING telegram_id
        """,
        int(telegram_id),
        _utc_now(),
    )
    if not row:
        return False
    return True


async def mark_tg_deleted(telegram_id: int) -> bool:
    """A deleted Telegram account: no more messages (bot_blocked_at too), waits for «Удалённые аккаунты» cleanup."""
    row = await _pool_req().fetchrow(
        """UPDATE users SET tg_deleted_at = COALESCE(tg_deleted_at, $2), bot_blocked_at = COALESCE(bot_blocked_at, $2)
           WHERE telegram_id = $1 RETURNING telegram_id""",
        int(telegram_id), _utc_now(),
    )
    if not row:
        return False
    return True


_PAID_SQL = """(COALESCE(has_paid_topup, FALSE)
    OR EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = users.telegram_id)
    OR EXISTS (SELECT 1 FROM pay_orders o WHERE o.telegram_id = users.telegram_id AND o.status = 'granted'))"""


async def deleted_accounts_summary(admin_ids: list[int]) -> dict:
    row = await _pool_req().fetchrow(
        f"""SELECT
              COUNT(*) FILTER (WHERE tg_deleted_at IS NOT NULL AND NOT {_PAID_SQL})::int AS unpaid,
              COUNT(*) FILTER (WHERE tg_deleted_at IS NOT NULL AND {_PAID_SQL} AND blocked_at IS NULL)::int AS paid,
              COUNT(*) FILTER (WHERE tg_deleted_at IS NULL AND bot_blocked_at IS NOT NULL)::int AS unchecked
            FROM users WHERE NOT (telegram_id = ANY($1::bigint[]))""",
        [int(x) for x in admin_ids],
    )
    return dict(row) if row else {"unpaid": 0, "paid": 0, "unchecked": 0}


async def list_unchecked_blockers(limit: int, after: int = 0) -> list[int]:
    rows = await _pool_req().fetch(
        """SELECT telegram_id FROM users WHERE tg_deleted_at IS NULL AND bot_blocked_at IS NOT NULL
           AND telegram_id > $2 ORDER BY telegram_id LIMIT $1""", int(limit), int(after))
    return [int(r["telegram_id"]) for r in rows]


async def list_deleted_accounts(limit: int) -> list[dict]:
    """Deleted Telegram accounts still in the base: unpaid ones are removed, paid ones only switched off."""
    rows = await _pool_req().fetch(
        f"""SELECT telegram_id, {_PAID_SQL} AS paid FROM users
            WHERE tg_deleted_at IS NOT NULL AND NOT ({_PAID_SQL} AND blocked_at IS NOT NULL)
            ORDER BY tg_deleted_at, telegram_id LIMIT $1""", int(limit))
    return [dict(r) for r in rows]


async def list_idle_bot_blockers(limit: int) -> tuple[list[int], int]:
    cap = max(1, min(500, int(limit)))
    pool = _pool_req()
    total = await pool.fetchval(
        """
        SELECT COUNT(*)::int FROM users
        WHERE bot_blocked_at IS NOT NULL
          AND NOT trial_used
          AND NOT COALESCE(has_paid_topup, FALSE)
        """
    )
    rows = await pool.fetch(
        """
        SELECT telegram_id
        FROM users
        WHERE bot_blocked_at IS NOT NULL
          AND NOT trial_used
          AND NOT COALESCE(has_paid_topup, FALSE)
        ORDER BY bot_blocked_at ASC, telegram_id
        LIMIT $1
        """,
        cap,
    )
    return [int(r["telegram_id"]) for r in rows], int(total or 0)


async def list_panel_ids_for_user(telegram_id: int) -> list[int]:
    local = await get_user(telegram_id)
    if not local:
        return []
    ids: list[int] = []
    if local.get("remnawave_id"):
        ids.append(int(local["remnawave_id"]))
    for item in await list_devices(telegram_id):
        if item.get("remnawave_id"):
            ids.append(int(item["remnawave_id"]))
    return list(dict.fromkeys(ids))


async def clear_device_billing(telegram_id: int) -> None:
    await _pool_req().execute(
        "UPDATE devices SET last_billed_on = NULL, last_billed_at = NULL WHERE telegram_id = $1",
        telegram_id,
    )


async def delete_user(telegram_id: int) -> bool:
    pool = _pool_req()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Serialize with referral rewards and lock the parent before cleanup; old promotion rows still reference users.
            await conn.execute('SELECT pg_advisory_xact_lock(73619420)')
            exists = await conn.fetchval("SELECT 1 FROM users WHERE telegram_id = $1 FOR UPDATE", telegram_id)
            if not exists:
                return False
            await conn.execute("DELETE FROM referral_campaign_messages WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM referral_campaign_awards WHERE referrer_id = $1", telegram_id)
            await conn.execute("DELETE FROM referral_campaign_friends WHERE invitee_id = $1 OR referrer_id = $1", telegram_id)
            await conn.execute("DELETE FROM cabinet_login_challenges WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM trust_loans WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM vpn_reports WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM promo_uses WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM payments WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM pay_orders WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM cabinet_tokens WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM billing_events WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM referral_payouts WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM message_log WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM devices WHERE telegram_id = $1", telegram_id)
            await conn.execute("DELETE FROM users WHERE telegram_id = $1", telegram_id)
    return True


async def spend_balance_rub(telegram_id: int, amount: int) -> bool:
    if amount < 1:
        return True
    row = await _pool_req().fetchrow(
        """
        UPDATE users SET balance_rub = balance_rub - $2
        WHERE telegram_id = $1 AND COALESCE(balance_rub, 0) >= $2
        RETURNING telegram_id
        """,
        telegram_id,
        amount,
    )
    return row is not None


_MARK_PAID_DAY = """
    UPDATE devices d
    SET last_billed_on = (timezone('utc', now()))::date, last_billed_at = timezone('utc', now())
    FROM (SELECT id, last_billed_at, last_billed_on FROM devices WHERE id = ANY($1::bigint[]) FOR UPDATE) old
    WHERE d.id = old.id
    RETURNING d.id, old.last_billed_at AS prev_at, old.last_billed_on AS prev_on
"""


async def take_device_charges(telegram_id: int, price: int, count: int, *, balances: list[int] | None = None,
                              device_ids: list[int] | None = None, previous: dict | None = None) -> int:
    """Take a day's price for up to `count` devices. With `device_ids`, the devices paid for (the first ones)
    are marked billed in the same transaction: a restart between the charge and the panel can't charge twice.
    `previous` gets each marked device's old billing time, to put back if the panel refuses."""
    n = max(0, int(count))
    unit = max(0, int(price))
    if n < 1:
        return 0
    if unit < 1:
        return n
    pool = _pool_req()
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT COALESCE(balance_rub, 0) AS bal
                FROM users
                WHERE telegram_id = $1
                FOR UPDATE
                """,
                telegram_id,
            )
            if not row:
                return 0
            paid = min(n, int(row["bal"]) // unit)
            if paid < 1:
                return 0
            await conn.execute(
                "UPDATE users SET balance_rub = COALESCE(balance_rub, 0) - $2 WHERE telegram_id = $1",
                telegram_id,
                paid * unit,
            )
            if device_ids:
                for marked in await conn.fetch(_MARK_PAID_DAY, [int(x) for x in device_ids[:paid]]):
                    if previous is not None:
                        previous[int(marked["id"])] = (marked["prev_at"], marked["prev_on"])
            if balances is not None:
                balances.extend(int(row["bal"]) - unit * (i + 1) for i in range(paid))
            return paid


async def charge_device_day(telegram_id: int, device_id: int, price: int) -> tuple | None:
    """Take a day's price for one device and mark it billed in one transaction.
    Returns the device's old billing time (to put back if the panel refuses), or None without enough money."""
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            spent = await conn.fetchval(
                """UPDATE users SET balance_rub = balance_rub - $2
                   WHERE telegram_id = $1 AND COALESCE(balance_rub, 0) >= $2 RETURNING telegram_id""",
                telegram_id, int(price))
            if not spent:
                return None
            marked = await conn.fetchrow(_MARK_PAID_DAY, [int(device_id)])
            return (marked["prev_at"], marked["prev_on"]) if marked else (None, None)


async def restore_device_billed(device_id: int, previous: tuple | None) -> None:
    """The panel did not extend a device that was charged: its day counts as unpaid again."""
    prev_at, prev_on = previous or (None, None)
    await _pool_req().execute(
        "UPDATE devices SET last_billed_at = $2, last_billed_on = $3 WHERE id = $1", int(device_id), prev_at, prev_on)


async def spend_balance_day(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users SET balance_days = balance_days - 1
        WHERE telegram_id = $1 AND balance_days >= 1
        RETURNING telegram_id
        """,
        telegram_id,
    )
    return row is not None


async def list_devices(telegram_id: int) -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT *
        FROM devices
        WHERE telegram_id = $1
        ORDER BY CASE WHEN COALESCE(kind, '') = 'router' THEN 1 ELSE 0 END, id
        """,
        telegram_id,
    )
    return [dict(r) for r in rows]


async def add_device(
    telegram_id: int,
    title: str,
    remnawave_id: int,
    platform: str | None = None,
    client: str | None = None,
    kind: str | None = None,
) -> dict:
    row = await _pool_req().fetchrow(
        """
        WITH added AS (
            INSERT INTO devices (telegram_id, title, remnawave_id, last_billed_on, last_billed_at, platform, client, kind)
            VALUES ($1, $2, $3, (timezone('utc', now()))::date, timezone('utc', now()), $4, $5, $6)
            RETURNING *
        ), milestone AS (
            UPDATE users u SET first_device_at = a.created_at
            FROM added a WHERE u.telegram_id = a.telegram_id AND u.first_device_at IS NULL
        )
        SELECT * FROM added
        """,
        telegram_id,
        title,
        remnawave_id,
        platform,
        client,
        str(kind or ""),
    )
    if row:
        try:
            await _pool_req().execute("""UPDATE reminder_deliveries SET device_added_at=COALESCE(device_added_at,NOW())
                WHERE token=(SELECT c.token FROM reminder_clicks c
                    JOIN reminder_deliveries r ON r.token=c.token
                    WHERE r.telegram_id=$1 AND r.status='sent'
                      AND c.clicked_at BETWEEN NOW()-INTERVAL '7 days' AND NOW()
                    ORDER BY c.clicked_at DESC,c.id DESC LIMIT 1)""", telegram_id)
        except Exception:
            logging.getLogger("rm-shop.db").debug("Device attribution unavailable",exc_info=True)
    return dict(row) if row else {"title": title, "remnawave_id": remnawave_id}


async def get_device(telegram_id: int, device_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        "SELECT * FROM devices WHERE id = $1 AND telegram_id = $2",
        device_id,
        telegram_id,
    )
    return _as_dict(row)


async def rename_device(
    telegram_id: int, device_id: int, title: str | None, icon: str | None = None, client: str | None = None
) -> dict | None:
    """The customer's name, icon and VPN app for a device (None leaves a field as is); None when the device is not theirs."""
    row = await _pool_req().fetchrow(
        """
        UPDATE devices SET title = COALESCE($3, title), icon = COALESCE($4, icon), client = COALESCE($5, client)
        WHERE id = $1 AND telegram_id = $2
        RETURNING id, title, icon, client
        """,
        device_id,
        telegram_id,
        title,
        icon,
        client,
    )
    return _as_dict(row)


async def delete_device(telegram_id: int, device_id: int) -> dict | None:
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "DELETE FROM devices WHERE id=$1 AND telegram_id=$2 RETURNING *", device_id, telegram_id,
            )
            return dict(row) if row else None


async def device_count(telegram_id: int) -> int:
    val = await _pool_req().fetchval(
        "SELECT COUNT(*) FROM devices WHERE telegram_id = $1",
        telegram_id,
    )
    return int(val or 0)


async def billable_device_count(telegram_id: int) -> int:
    val = await _pool_req().fetchval(
        """
        SELECT COUNT(*)
        FROM devices
        WHERE telegram_id = $1
          AND COALESCE(kind, '') <> 'router'
        """,
        telegram_id,
    )
    return int(val or 0)


async def get_router_device(telegram_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """
        SELECT *
        FROM devices
        WHERE telegram_id = $1
          AND kind = 'router'
        LIMIT 1
        """,
        telegram_id,
    )
    return _as_dict(row)


async def extend_router_expire(telegram_id: int, days: int) -> datetime | None:
    n = max(1, int(days or 0))
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET router_expire_at =
            GREATEST(
                COALESCE(router_expire_at, timezone('utc', now())),
                timezone('utc', now())
            ) + ($2::int * INTERVAL '1 day')
        WHERE telegram_id = $1
        RETURNING router_expire_at
        """,
        telegram_id,
        n,
    )
    if not row:
        return None
    return row["router_expire_at"]


async def list_router_devices() -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.title, d.remnawave_id, d.remnawave_uuid,
               d.panel_status, u.router_expire_at
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.kind = 'router'
          AND d.remnawave_id IS NOT NULL
          AND u.blocked_at IS NULL
        ORDER BY d.id
        """
    )
    return [dict(r) for r in rows]


async def devices_due_for_billing() -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.title, d.remnawave_id, d.remnawave_uuid,
               (u.billing_paused_at IS NOT NULL) AS billing_paused
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.remnawave_id IS NOT NULL
          AND COALESCE(d.kind, '') <> 'router'
          AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED'
          AND (d.last_billed_at IS NULL OR d.last_billed_at <= timezone('utc', now()) - INTERVAL '24 hours')
          AND (d.last_billed_at IS NOT NULL OR d.last_billed_on IS NULL OR d.last_billed_on < (timezone('utc', now()))::date)
          AND u.blocked_at IS NULL
          AND NOT u.trial_waiting_connection
        ORDER BY d.id
        """
    )
    return [dict(r) for r in rows]


async def devices_for_runway(telegram_id: int | None = None) -> list[dict]:
    """Charged devices that are on, with the owner's balance and count of paid devices: the panel's expiry
    shows the day the balance runs out (app/balance.sync_runway_expiry). Paused, blocked and routers are left out."""
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.remnawave_id, d.remnawave_uuid, d.last_billed_at, d.expire_at,
               COALESCE(u.balance_rub, 0) AS balance_rub,
               COUNT(*) OVER (PARTITION BY d.telegram_id)::int AS devices
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.remnawave_id IS NOT NULL
          AND COALESCE(d.kind, '') <> 'router'
          AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED'
          AND d.last_billed_at IS NOT NULL
          AND u.blocked_at IS NULL
          AND u.billing_paused_at IS NULL
          AND NOT u.trial_waiting_connection
          AND ($1::bigint IS NULL OR d.telegram_id = $1)
        ORDER BY d.id
        """,
        telegram_id,
    )
    return [dict(r) for r in rows]


async def devices_to_reenable(price: int, *, paused: bool = False, telegram_id: int | None = None) -> list[dict]:
    """Devices switched off for lack of money whose owner can now pay for a day (or billing is paused).

    The daily charge skips DISABLED devices, and only the sync run at the moment of a payment turned them back on.
    A credit without that sync (a referral bonus) or a panel error during it left the device off for good."""
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.title, d.remnawave_id, d.remnawave_uuid,
               (u.billing_paused_at IS NOT NULL) AS billing_paused
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.remnawave_id IS NOT NULL
          AND COALESCE(d.kind, '') <> 'router'
          AND UPPER(COALESCE(d.panel_status, '')) = 'DISABLED'
          -- A day paid less than 24 hours ago is turned back on for free by devices_needing_revive.
          AND (d.last_billed_at IS NULL OR d.last_billed_at <= timezone('utc', now()) - INTERVAL '24 hours')
          AND u.blocked_at IS NULL
          AND NOT u.trial_waiting_connection
          AND ($2 OR u.billing_paused_at IS NOT NULL OR COALESCE(u.balance_rub, 0) >= $1)
          AND ($3::bigint IS NULL OR d.telegram_id = $3)
        ORDER BY d.id
        """,
        max(1, int(price)),
        bool(paused),
        telegram_id,
    )
    return [dict(r) for r in rows]


async def devices_needing_revive(*, refresh_hours: int = 36) -> list[dict]:
    hours = max(6, int(refresh_hours))
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.title, d.remnawave_id, d.remnawave_uuid
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.remnawave_id IS NOT NULL
          AND COALESCE(d.kind, '') <> 'router'
          AND u.blocked_at IS NULL
          AND (u.trial_waiting_connection OR (d.last_billed_at IS NOT NULL
          AND d.last_billed_at > timezone('utc', now()) - INTERVAL '24 hours'))
          AND (
            d.expire_at IS NULL
            OR d.expire_at <= timezone('utc', now()) + ($1::int * INTERVAL '1 hour')
            OR UPPER(COALESCE(d.panel_status, '')) <> 'ACTIVE'
          )
        ORDER BY d.id
        """,
        hours,
    )
    return [dict(r) for r in rows]


async def devices_to_retry_disable() -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT d.id, d.telegram_id, d.title, d.remnawave_id, d.remnawave_uuid,
               (u.billing_paused_at IS NOT NULL) AS billing_paused
        FROM devices d
        JOIN users u ON u.telegram_id = d.telegram_id
        WHERE d.remnawave_id IS NOT NULL
          AND COALESCE(d.kind, '') <> 'router'
          AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED'
          AND (d.last_billed_at IS NULL OR d.last_billed_at <= timezone('utc', now()) - INTERVAL '24 hours')
          AND u.blocked_at IS NULL
          AND NOT u.trial_waiting_connection
          AND EXISTS (
            SELECT 1
            FROM billing_events e
            WHERE e.device_id = d.id
              AND e.kind = 'error'
              AND COALESCE(e.note, '') = 'Панель не отключила устройство'
              AND e.created_at >= (timezone('utc', now()))::date
          )
          AND NOT EXISTS (
            SELECT 1
            FROM billing_events e
            WHERE e.device_id = d.id
              AND e.kind IN ('disable', 'charge', 'pause', 'revive')
              AND e.created_at >= (timezone('utc', now()))::date
          )
        ORDER BY d.id
        """
    )
    return [dict(r) for r in rows]


async def mark_device_billed(device_id: int) -> None:
    await mark_devices_billed([device_id])


async def mark_devices_billed(
    device_ids: list[int],
    *,
    status: str | None = None,
    expire_at: datetime | None = None,
    touch_billed: bool = True,
) -> None:
    ids = [int(x) for x in device_ids if x is not None]
    if not ids:
        return
    if touch_billed:
        await _pool_req().execute(
            """
            UPDATE devices
            SET last_billed_on = (timezone('utc', now()))::date,
                last_billed_at = timezone('utc', now()),
                panel_status = COALESCE($2, panel_status),
                expire_at = COALESCE($3, expire_at)
            WHERE id = ANY($1::bigint[])
            """,
            ids,
            status,
            expire_at,
        )
        return
    await _pool_req().execute(
        """
        UPDATE devices
        SET panel_status = COALESCE($2, panel_status),
            expire_at = COALESCE($3, expire_at)
        WHERE id = ANY($1::bigint[])
        """,
        ids,
        status,
        expire_at,
    )


async def save_pay_order(
    order_id: str,
    telegram_id: int,
    plan_code: str,
    payment_id: str,
    pay_url: str,
    method: str | None = None,
    amount_kop: int | None = None,
) -> None:
    # CISPay orders (ids «cis:…»); the table keeps its old name, older rows are the previous provider's. method — sbp / card / crypto.
    await _pool_req().execute(
        """
        INSERT INTO pay_orders (order_id, telegram_id, plan_code, payment_id, pay_url, status, method, amount_kop)
        VALUES ($1, $2, $3, $4, $5, 'created', $6, $7)
        """,
        order_id,
        telegram_id,
        plan_code,
        payment_id,
        pay_url,
        method,
        amount_kop,
    )
    await track_checkout(telegram_id, payment_id, pay_url)
    await add_user_event(telegram_id, "checkout", {"order_id": order_id, "method": method, "plan": plan_code,
                                                   "rub": int(amount_kop or 0) // 100})


USER_EVENT_KINDS = {"checkout", "pay_failed", "bot_buy", "cab_topup", "cab_method", "cab_paychoice", "cab_plus",
                    "cab_autopay", "cab_promise"}


async def add_user_event(telegram_id: int, kind: str, meta: dict | None = None, *, dedupe_minutes: int = 0) -> bool:
    """One signal of a purchase decision; with dedupe_minutes a repeat of the same kind that soon is skipped.
    Never raises: statistics must not break a payment."""
    if kind not in USER_EVENT_KINDS:
        raise ValueError("Unknown user event")
    try:
        status = await _pool_req().execute(
            """INSERT INTO user_events (telegram_id, kind, meta)
               SELECT $1, $2, $3::jsonb
               WHERE $4::int <= 0 OR NOT EXISTS (
                   SELECT 1 FROM user_events WHERE telegram_id = $1 AND kind = $2
                     AND created_at > NOW() - make_interval(mins => $4::int))""",
            int(telegram_id), kind, json.dumps(meta, ensure_ascii=False) if meta else None, int(dedupe_minutes))
        return str(status).endswith(" 1")
    except Exception:
        logging.getLogger(__name__).warning("Событие %s не записано", kind, exc_info=True)
        return False


async def track_checkout(telegram_id: int, payment_id: str | None = None, pay_url: str | None = None) -> None:
    await _pool_req().execute(
        """UPDATE users SET checkout_token = $2, checkout_started_at = NOW(),
           checkout_payment_id = $3, checkout_url = $4, checkout_nudge_at = NULL,
           first_checkout_at = COALESCE(first_checkout_at, NOW()) WHERE telegram_id = $1""",
        telegram_id, secrets.token_hex(16), payment_id, pay_url,
    )


_PAYMENT_NUDGE_DUE = """
    u.checkout_started_at <= NOW() - INTERVAL '10 minutes'
    AND u.checkout_started_at > NOW() - INTERVAL '24 hours'
    AND u.checkout_nudge_at IS NULL
    AND (u.payment_nudge_at IS NULL OR u.payment_nudge_at <= NOW() - INTERVAL '24 hours')
    AND u.bot_started_at IS NOT NULL AND u.blocked_at IS NULL AND u.bot_blocked_at IS NULL
    AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id
                    AND p.created_at >= u.checkout_started_at)
"""


async def list_due_payment_nudges(limit: int = 80, skip_ids: list[int] | None = None) -> list[dict]:
    skip_clause = " AND NOT (u.telegram_id = ANY($2::bigint[]))" if skip_ids else ""
    args = [int(limit)] + ([skip_ids] if skip_ids else [])
    rows = await _pool_req().fetch(
        f"SELECT u.* FROM users u WHERE {_PAYMENT_NUDGE_DUE}{skip_clause} ORDER BY u.checkout_started_at LIMIT $1", *args,
    )
    return [dict(row) for row in rows]


async def claim_payment_nudge(telegram_id: int, token: str) -> bool:
    row = await _pool_req().fetchrow(
        f"""UPDATE users u SET checkout_nudge_at = NOW(), payment_nudge_at = NOW()
            WHERE u.telegram_id = $1 AND u.checkout_token = $2 AND {_PAYMENT_NUDGE_DUE}
            RETURNING telegram_id""", telegram_id, token,
    )
    return row is not None


async def cancel_payment_nudge(telegram_id: int, token: str) -> None:
    await _pool_req().execute(
        "UPDATE users SET checkout_started_at = NULL WHERE telegram_id = $1 AND checkout_token = $2",
        telegram_id, token,
    )


async def get_pay_order(order_id: str) -> dict | None:
    row = await _pool_req().fetchrow("SELECT * FROM pay_orders WHERE order_id = $1", order_id)
    return _as_dict(row)


async def get_order_by_payment(payment_id: str) -> dict | None:
    row = await _pool_req().fetchrow("SELECT * FROM pay_orders WHERE payment_id = $1", payment_id)
    return _as_dict(row)


async def unpaid_cispay_orders(hours: int, limit: int) -> list[dict]:
    """CISPay invoices not credited yet, from the last `hours`: the ones checked longest ago come first."""
    rows = await _pool_req().fetch(
        """UPDATE pay_orders SET checked_at = NOW() WHERE order_id IN (
               SELECT order_id FROM pay_orders WHERE payment_id LIKE 'cis:%' AND status NOT IN ('granted', 'expired', 'mismatch')
                 AND created_at >= NOW() - make_interval(hours => $1)
               ORDER BY checked_at NULLS FIRST, created_at DESC LIMIT $2)
           RETURNING *""",
        int(hours), int(limit))
    return [dict(r) for r in rows]


async def mark_order_expired(order_id: str) -> None:
    """The invoice can no longer be paid: stop asking the provider about it."""
    await _pool_req().execute("UPDATE pay_orders SET status = 'expired' WHERE order_id = $1 AND status <> 'granted'", order_id)


async def mark_order_mismatch(order_id: str) -> None:
    """Paid, but not the invoiced amount: never credit it automatically, an admin sorts it out."""
    await _pool_req().execute("UPDATE pay_orders SET status = 'mismatch' WHERE order_id = $1 AND status <> 'granted'", order_id)


async def claim_order_fail_notice(order_id: str) -> bool:
    """True once per unpaid order: the caller then tells the buyer the payment failed."""
    row = await _pool_req().fetchval(
        """UPDATE pay_orders SET fail_notice_at = NOW()
           WHERE order_id = $1 AND fail_notice_at IS NULL AND status <> 'granted' RETURNING 1""", order_id)
    return bool(row)


async def mark_order_paid(order_id: str) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE pay_orders SET status = 'granted', paid_at = NOW()
        WHERE order_id = $1 AND status <> 'granted'
        RETURNING order_id
        """,
        order_id,
    )
    return row is not None


_PROMO_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,31}$")
_PROMO_GEN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def normalize_promo_code(raw: str) -> str:
    return str(raw or "").strip().upper().replace(" ", "")


def generate_promo_code() -> str:
    chunk = lambda n: "".join(secrets.choice(_PROMO_GEN_ALPHABET) for _ in range(n))
    return f"{chunk(4)}-{chunk(4)}-{chunk(4)}"


async def list_promo_codes(*, include_archived: bool = False) -> list[dict]:
    rows = await _pool_req().fetch(
        """
        SELECT
            id, code, days, max_uses, used_count, enabled, expires_at, created_at, archived_at, recipient_telegram_id
        FROM promo_codes
        WHERE ($1::bool OR archived_at IS NULL)
        ORDER BY created_at DESC, id DESC
        """,
        bool(include_archived),
    )
    return [dict(r) for r in rows]


async def create_promo_code(
    *,
    code: str = "",
    days: int,
    max_uses: int | None = None,
    expires_at: datetime | None = None,
    enabled: bool = True,
) -> dict:
    day_n = int(days)
    if day_n < 1 or day_n > 3650:
        raise ValueError("Дни: от 1 до 3650")
    if max_uses is not None:
        max_uses = int(max_uses)
        if max_uses < 1:
            raise ValueError("Лимит активаций должен быть больше нуля")
    clean = normalize_promo_code(code)
    pool = _pool_req()
    for _ in range(8):
        if not clean:
            clean = generate_promo_code()
        if not _PROMO_CODE_RE.fullmatch(clean):
            raise ValueError("Код: латиница, цифры, _ и -, от 2 до 32 знаков")
        try:
            row = await pool.fetchrow(
                """
                INSERT INTO promo_codes (code, days, max_uses, expires_at, enabled)
                VALUES ($1, $2, $3, $4, $5)
                RETURNING id, code, days, max_uses, used_count, enabled, expires_at, created_at, archived_at
                """,
                clean,
                day_n,
                max_uses,
                expires_at,
                bool(enabled),
            )
            return dict(row)
        except asyncpg.exceptions.UniqueViolationError:
            if code:
                raise ValueError("Такой промокод уже есть") from None
            clean = ""
            continue
    raise ValueError("Не удалось подобрать код")


async def update_promo_code(
    promo_id: int,
    *,
    days: int | None = None,
    max_uses: int | None = ...,
    expires_at: datetime | None = ...,
    enabled: bool | None = None,
) -> dict | None:
    row = await _pool_req().fetchrow(
        "SELECT * FROM promo_codes WHERE id = $1 AND archived_at IS NULL",
        int(promo_id),
    )
    if not row:
        return None
    if row.get('recipient_telegram_id') is not None:
        raise ValueError("Условия персонального подарка зафиксированы при отправке. Его можно отправить в архив.")
    next_days = int(row["days"] if days is None else days)
    if next_days < 1 or next_days > 3650:
        raise ValueError("Дни: от 1 до 3650")
    if max_uses is ...:
        next_max = row["max_uses"]
    elif max_uses is None:
        next_max = None
    else:
        next_max = int(max_uses)
        if next_max < 1:
            raise ValueError("Лимит активаций должен быть больше нуля")
        if next_max < int(row["used_count"] or 0):
            raise ValueError("Лимит не может быть меньше уже использованных")
    if expires_at is ...:
        next_exp = row["expires_at"]
    else:
        next_exp = expires_at
    next_enabled = bool(row["enabled"] if enabled is None else enabled)
    updated = await _pool_req().fetchrow(
        """
        UPDATE promo_codes
        SET days = $2,
            max_uses = $3,
            expires_at = $4,
            enabled = $5
        WHERE id = $1 AND archived_at IS NULL
        RETURNING id, code, days, max_uses, used_count, enabled, expires_at, created_at, archived_at
        """,
        int(promo_id),
        next_days,
        next_max,
        next_exp,
        next_enabled,
    )
    return dict(updated) if updated else None


async def archive_promo_code(promo_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE promo_codes
        SET archived_at = timezone('utc', now()), enabled = FALSE
        WHERE id = $1 AND archived_at IS NULL
        RETURNING id
        """,
        int(promo_id),
    )
    return bool(row)


async def redeem_promo_code(telegram_id: int, code: str) -> dict:
    if not get_settings().promo_enabled:
        raise ValueError("Промокоды больше не используются")
    """Consume the code and credit the balance in the same transaction."""
    clean = normalize_promo_code(code)
    if not clean:
        raise ValueError("Промокод не найден")
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow('SELECT balance_rub FROM users WHERE telegram_id=$1 FOR UPDATE',telegram_id)
            if not user:
                raise ValueError("Пользователь не найден")
            row = await conn.fetchrow("""SELECT p.*,p.expires_at <= NOW() AS expired,
                p.recipient_telegram_id AS recipient_id,w.gift_rub,w.device_count,w.id AS offer_id
                FROM promo_codes p LEFT JOIN winback_offers w ON w.promo_id=p.id
                WHERE p.code=$1 FOR UPDATE OF p""",clean)
            if not row or row['archived_at'] is not None:
                raise ValueError("Промокод не найден")
            if row['recipient_id'] is not None and int(row['recipient_id']) != telegram_id:
                raise ValueError("Этот промокод предназначен другому пользователю")
            if row['recipient_id'] is not None and row['offer_id'] is None:
                raise ValueError("Промокод больше недоступен")
            if not row['enabled']:
                raise ValueError("Промокод выключен")
            if row['expired']:
                raise ValueError("Срок промокода истёк")
            if row['max_uses'] is not None and row['used_count'] >= row['max_uses']:
                raise ValueError("Лимит активаций исчерпан")
            taken = await conn.fetchval("""INSERT INTO promo_uses(telegram_id,code) VALUES ($1,$2)
                ON CONFLICT DO NOTHING RETURNING code""",telegram_id,clean)
            if not taken:
                raise ValueError("Промокод уже использован")
            days = int(row['days'])
            debt = max(0,-int(user['balance_rub'] or 0)) if row['recipient_id'] is not None else 0
            gift = int(row['gift_rub']) if row['recipient_id'] is not None else days*max(1,get_settings().vpn_day_price_rub)
            amount = gift+debt
            if row['offer_id'] is not None:
                await conn.execute("UPDATE winback_offers SET activated_at=NOW(),debt_repaid_rub=$2 WHERE id=$1",row['offer_id'],debt)
            balance = await conn.fetchval("""UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2,
                low_balance_notified_at=NULL,trial_end_nudge_at=NULL WHERE telegram_id=$1 RETURNING balance_rub""",telegram_id,amount)
            await conn.execute('UPDATE promo_codes SET used_count=used_count+1 WHERE id=$1',row['id'])
            await conn.execute("""INSERT INTO billing_events(telegram_id,kind,source,amount,balance_after,note)
                VALUES($1,'promo','user',$2,$3,$4)""",telegram_id,amount,balance,
                f"Промокод {clean}: подарок {gift} ₽, погашение минуса {debt} ₽")
            return {'days':days,'credited_rub':amount,'balance_rub':int(balance),
                    'gift_rub':gift,'debt_repaid_rub':debt,'device_count':row['device_count']}


async def claim_promo_code(telegram_id: int, code: str) -> int:
    return (await redeem_promo_code(telegram_id, code))['days']


async def use_promo(telegram_id: int, code: str) -> bool:
    try:
        await claim_promo_code(telegram_id, code)
        return True
    except ValueError:
        return False


def _jsonable(row: dict) -> dict:
    out = {}
    for key, value in row.items():
        if key == "devices":
            items = value
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except ValueError:
                    items = []
            if not isinstance(items, list):
                items = []
            cleaned = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                cleaned.append(
                    {
                        k: v.isoformat() if hasattr(v, "isoformat") else v
                        for k, v in item.items()
                    }
                )
            out[key] = cleaned
            continue
        if hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


def _msg_error(extra) -> str:
    data = extra
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError:
            return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("error") or data.get("error_raw") or "").strip()


def _msg_row(row: dict) -> dict:
    item = _jsonable(row)
    extra = item.get("extra")
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
            item["extra"] = extra
        except ValueError:
            extra = {}
    item["error"] = _msg_error(extra)
    return item


async def log_bot_message(
    *,
    kind: str,
    source: str = "auto",
    telegram_id: int | None = None,
    username: str | None = None,
    first_name: str | None = None,
    title: str = "",
    body: str = "",
    status: str = "sent",
    extra: dict | None = None,
) -> None:
    try:
        await _pool_req().execute(
            """
            INSERT INTO message_log (
                kind, source, telegram_id, username, first_name, title, body, status, extra
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb)
            """,
            str(kind or "")[:40],
            "manual" if source == "manual" else "auto",
            int(telegram_id) if telegram_id else None,
            (username or "")[:64] or None,
            (first_name or "")[:128] or None,
            str(title or "")[:160],
            str(body or "")[:3500],
            str(status or "sent")[:20],
            json.dumps(extra or {}, ensure_ascii=False, default=str),
        )
    except Exception:
        logging.getLogger("rm-shop.db").debug("Не удалось записать журнал сообщений", exc_info=True)
        return
    if str(status or "") == "failed" and telegram_id and is_user_deactivated(extra=extra or {}):
        try:
            await mark_tg_deleted(int(telegram_id))
        except Exception:
            logging.getLogger("rm-shop.db").debug("Не удалось отметить удалённый аккаунт %s", telegram_id, exc_info=True)
    elif str(status or "") == "failed" and telegram_id and is_user_blocked_bot(extra=extra or {}):
        try:
            await mark_bot_blocked(int(telegram_id))
        except Exception:
            logging.getLogger("rm-shop.db").debug("Не удалось отметить блок бота %s", telegram_id, exc_info=True)


_STATISTICS_EVENTS = """
    WITH events AS (
        SELECT created_at AS at, 'registered' AS kind, '' AS code, 1::bigint AS value FROM users
        UNION ALL SELECT bot_started_at, 'started', '', 1 FROM users
        UNION ALL SELECT first_online_at, 'connected', '', 1 FROM users
        UNION ALL SELECT created_at, 'referred', '', 1 FROM users WHERE referred_by IS NOT NULL
        UNION ALL SELECT created_at, 'devices', '', 1 FROM device_births
        UNION ALL SELECT created_at, 'promo', '', 1 FROM promo_uses
        UNION ALL SELECT COALESCE(paid_at, created_at), 'payments', '', 1
            FROM pay_orders WHERE status = 'granted'
        UNION ALL SELECT COALESCE(o.paid_at, o.created_at),
                CASE WHEN COALESCE(r.amount, o.amount_kop / 100.0) IS NULL THEN 'rub_plan' ELSE 'rub' END,
                CASE WHEN COALESCE(r.amount, o.amount_kop / 100.0) IS NULL THEN o.plan_code ELSE '' END,
                COALESCE(ROUND(COALESCE(r.amount, o.amount_kop / 100.0))::bigint, 1)
            FROM pay_orders o LEFT JOIN payment_receipts r ON r.payment_key = 'order:' || o.order_id
            WHERE o.status = 'granted'
        UNION ALL SELECT COALESCE(paid_at, created_at), 'payments', '', 1 FROM ton_orders WHERE status = 'paid'
        UNION ALL SELECT COALESCE(paid_at, created_at), 'rub', '', ROUND(COALESCE(credited_rub, rub))::bigint
            FROM ton_orders WHERE status = 'paid'
        UNION ALL SELECT created_at, 'stars', '', stars FROM payments
        UNION ALL SELECT created_at, 'star_payments', '', 1 FROM payments
    )
"""
_STATISTICS_KEYS = ('registered', 'started', 'connected', 'referred', 'devices', 'promo', 'payments', 'stars',
                    'star_payments', 'rub')


def _add_statistics_row(point: dict, row, settings) -> None:
    """«payments» are paid CISPay/RollyPay invoices and TON payments; «rub» is what they really brought.
    An old RollyPay payment that kept no amount («rub_plan») counts at its plan's price."""
    if row['kind'] == 'rub_plan':
        point['rub'] += settings.topup_rub_for_code(row['code']) * int(row['value'])
        return
    point[row['kind']] += int(row['value'])


async def admin_statistics(days: int = 30) -> dict:
    """Calendar-day event history in Moscow; no synthetic online history.

    «previous» is the same stretch of time right before the period: its totals stop at the same
    moment of the day as now, so a half-finished today is compared with an equally short day."""
    if days not in (7, 30, 90, 365):
        raise ValueError("Unsupported statistics period")
    from zoneinfo import ZoneInfo
    moscow = ZoneInfo("Europe/Moscow")
    today = _utc_now().astimezone(moscow).date()
    start_day = today - timedelta(days=days - 1)
    prev_day = start_day - timedelta(days=days)
    start = datetime.combine(start_day, datetime.min.time(), moscow)
    prev_start = datetime.combine(prev_day, datetime.min.time(), moscow)
    end = _utc_now()
    pool = _pool_req()
    rows = await pool.fetch(
        _STATISTICS_EVENTS + """
        SELECT (at AT TIME ZONE 'Europe/Moscow')::date AS day, kind, code, SUM(value)::bigint AS value
        FROM events WHERE at >= $1 AND at < $2
        GROUP BY 1, 2, 3 ORDER BY 1
        """, prev_start, end,
    )
    prev_rows = await pool.fetch(
        _STATISTICS_EVENTS + """
        SELECT kind, code, SUM(value)::bigint AS value
        FROM events WHERE at >= $1 AND at < $2
        GROUP BY 1, 2
        """, prev_start, end - timedelta(days=days),
    )
    keys = _STATISTICS_KEYS
    series = {(start_day + timedelta(days=i)).isoformat(): dict.fromkeys(keys, 0) for i in range(days)}
    previous = {(prev_day + timedelta(days=i)).isoformat(): dict.fromkeys(keys, 0) for i in range(days)}
    settings = get_settings()
    for row in rows:
        day = row['day'].isoformat()
        point = series.get(day) or previous.get(day)
        if point is not None:
            _add_statistics_row(point, row, settings)
    previous_totals = dict.fromkeys(keys, 0)
    for row in prev_rows:
        _add_statistics_row(previous_totals, row, settings)
    snapshot = await pool.fetchrow(f'''
        SELECT COALESCE(SUM({_ADMIN_TRAFFIC_SQL}), 0)::bigint AS traffic_bytes,
            (SELECT COUNT(*) FROM devices)::int AS devices_total FROM users u
    ''')
    return {
        'snapshot': dict(snapshot) if snapshot else {},
        'days': days, 'from': start.isoformat(), 'to': end.isoformat(),
        'series': [dict(day=day, **point) for day, point in series.items()],
        'totals': {key: sum(point[key] for point in series.values()) for key in keys},
        'previous': {
            'from': prev_start.isoformat(), 'to': (end - timedelta(days=days)).isoformat(),
            'series': [dict(day=day, **point) for day, point in previous.items()],
            'totals': previous_totals,
        },
    }


PAY_SOON_DAYS = 3
# «Пользуется регулярно»: online within this many hours, first connected at least this many days ago,
# and at least this much traffic in total — not someone who tried the gift once.
PAY_SOON_ONLINE_HOURS = 24
PAY_SOON_SINCE_DAYS = 3
PAY_SOON_MIN_TRAFFIC = 100 * 1024 * 1024


def _pay_soon_sql(select: str) -> str:
    return f"""
        SELECT {select}
        FROM (
            SELECT
                u.telegram_id,
                COALESCE(u.username, '') AS username,
                COALESCE(u.first_name, '') AS first_name,
                COALESCE(u.balance_rub, 0)::int AS balance_rub,
                dev.n AS devices,
                loan.amount AS trust_amount,
                loan.due_at,
                (loan.amount IS NOT NULL) AS trust_open,
                (
                    u.billing_paused_at IS NULL
                    AND dev.n > 0
                    AND COALESCE(u.balance_rub, 0) <= $1::int * dev.n
                ) AS low_balance
            FROM users u
            -- Only devices the VPN is on for right now: charged within the last day and not switched off.
            -- Someone whose access ended days ago is not «about to run out» and stays out of the list.
            CROSS JOIN LATERAL (
                SELECT COUNT(*)::int AS n,
                       BOOL_OR(d.last_online_at > timezone('utc', now()) - INTERVAL '{PAY_SOON_ONLINE_HOURS} hours') AS used
                FROM devices d
                WHERE d.telegram_id = u.telegram_id
                  AND COALESCE(d.kind, '') <> 'router'
                  AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED'
                  AND d.last_billed_at > timezone('utc', now()) - INTERVAL '24 hours'
            ) dev
            LEFT JOIN LATERAL (
                SELECT t.amount, t.due_at
                FROM trust_loans t
                WHERE t.telegram_id = u.telegram_id AND t.collected_at IS NULL
                LIMIT 1
            ) loan ON TRUE
            WHERE u.first_online_at IS NOT NULL
              AND u.blocked_at IS NULL
              AND u.bot_blocked_at IS NULL
              AND dev.n > 0
              AND COALESCE(dev.used, FALSE)
              AND u.first_online_at <= timezone('utc', now()) - INTERVAL '{PAY_SOON_SINCE_DAYS} days'
              AND (SELECT COALESCE(SUM(GREATEST(COALESCE(d.lifetime_traffic_bytes, 0), COALESCE(d.used_traffic_bytes, 0))), 0)
                   FROM devices d WHERE d.telegram_id = u.telegram_id) >= {PAY_SOON_MIN_TRAFFIC}
        ) s
        WHERE s.low_balance OR s.trust_open
    """


def _pay_soon_person(row, price: int) -> dict:
    row = dict(row)
    # «devices» here is a count; _jsonable treats that key as a device list, so take the number first.
    devices = int(row.get("devices") or 0)
    item = _jsonable(row)
    item["devices"] = devices
    balance = int(item.get("balance_rub") or 0)
    item["days_left"] = round(balance / (price * devices), 1) if devices else None
    reasons = []
    if item.get("low_balance"):
        reasons.append("Баланс заканчивается")
    if item.get("trust_open"):
        reasons.append("Обещанный платёж")
    item["reason"] = " · ".join(reasons)
    return item


async def admin_pay_soon_counts(day_price: int) -> dict:
    """People who use the VPN regularly (on and charged today, online in the last day, connected for 3+ days,
    100+ MB of traffic) whose balance covers at most three days, or who have an open trust loan."""
    price = max(1, int(day_price or 1))
    row = await _pool_req().fetchrow(
        _pay_soon_sql(
            """
            COUNT(*)::int AS total,
            COUNT(*) FILTER (WHERE low_balance)::int AS low_balance,
            COUNT(*) FILTER (WHERE trust_open)::int AS trust
            """
        ),
        PAY_SOON_DAYS * price,
    )
    return {
        "days": PAY_SOON_DAYS,
        "day_price_rub": price,
        "total": int((row and row["total"]) or 0),
        "low_balance": int((row and row["low_balance"]) or 0),
        "trust": int((row and row["trust"]) or 0),
    }


TRIAL_ENDED_DAYS = 7


async def admin_trial_ending(day_price: int, limit: int = 30) -> dict:
    """The gift (trial) of people who connected but never paid: whose ends within PAY_SOON_DAYS days,
    and whose already ended within TRIAL_ENDED_DAYS days with no payment yet («ждём оплату»).
    The end is an estimate: balance ÷ (day price × devices on), or the last charge + 24 h once it ran out."""
    from app.recovery_funnel import PAID
    price = max(1, int(day_price or 1))
    rows = await _pool_req().fetch(
        f"""
        SELECT * FROM (
            SELECT u.telegram_id, COALESCE(u.username, '') AS username, COALESCE(u.first_name, '') AS first_name,
                   COALESCE(u.balance_rub, 0)::int AS balance_rub, dev.n AS active, dev.last_billed,
                   COALESCE(u.checkout_started_at > timezone('utc', now()) - INTERVAL '3 days', FALSE) AS checkout
            FROM users u
            CROSS JOIN LATERAL (
                SELECT COUNT(*) FILTER (WHERE d.last_billed_at > timezone('utc', now()) - INTERVAL '24 hours'
                                          AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED')::int AS n,
                       MAX(d.last_billed_at) AS last_billed
                FROM devices d
                WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind, '') <> 'router'
            ) dev
            WHERE NOT {PAID}
              AND u.first_online_at IS NOT NULL
              AND u.blocked_at IS NULL AND u.bot_blocked_at IS NULL
              AND u.billing_paused_at IS NULL
              AND dev.last_billed IS NOT NULL
        ) s
        WHERE (s.active > 0 AND s.balance_rub <= $1::int * s.active)
           OR (s.active = 0 AND s.balance_rub < $2::int
               AND s.last_billed > timezone('utc', now()) - INTERVAL '{TRIAL_ENDED_DAYS + 1} days')
        """,
        PAY_SOON_DAYS * price, price,
    )
    now = datetime.now(timezone.utc)
    people = []
    for row in rows:
        active, balance = int(row["active"] or 0), int(row["balance_rub"] or 0)
        last = row["last_billed"]
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        if active:
            ends = now + timedelta(days=balance / (price * active))
        else:
            ends = (last or now) + timedelta(hours=24)
        if not active and ends < now - timedelta(days=TRIAL_ENDED_DAYS):
            continue
        people.append({
            "telegram_id": row["telegram_id"], "username": row["username"], "first_name": row["first_name"],
            "balance_rub": balance, "devices": active, "ended": not active,
            "checkout": bool(row["checkout"]), "ends_at": ends.isoformat(),
        })
    # Already waiting for a payment first (most recent first), then the ones ending soonest.
    people.sort(key=lambda p: (not p["ended"], -_ts(p["ends_at"]) if p["ended"] else _ts(p["ends_at"])))
    return {
        "days": PAY_SOON_DAYS, "ended_days": TRIAL_ENDED_DAYS,
        "ending": sum(1 for p in people if not p["ended"]),
        "waiting": sum(1 for p in people if p["ended"]),
        "people": people[:limit],
    }


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


async def admin_daily_users(limit: int = 6) -> dict:
    """Who really uses the VPN every day, from online_days: 7 of the last 7 days, 5–6 of 7, online today,
    and the steadiest people with their week, streak of days in a row and balance."""
    from datetime import date as _date, timedelta as _td
    rows = await _pool_req().fetch(
        """
        WITH d AS (
            SELECT o.telegram_id, ARRAY_AGG(o.day ORDER BY o.day DESC) AS days,
                   COUNT(*) FILTER (WHERE o.day > (timezone('utc', now()))::date - 7)::int AS week
            FROM online_days o
            WHERE o.day > (timezone('utc', now()))::date - 60
            GROUP BY o.telegram_id
        )
        SELECT d.telegram_id, d.days, d.week, (timezone('utc', now()))::date AS today,
               COALESCE(u.username, '') AS username, COALESCE(u.first_name, '') AS first_name,
               COALESCE(u.balance_rub, 0)::int AS balance_rub
        FROM d JOIN users u ON u.telegram_id = d.telegram_id
        WHERE u.blocked_at IS NULL AND d.week >= 1
        """
    )
    every = most = today_n = 0
    people = []
    for row in rows:
        today = row["today"]
        if isinstance(today, str):
            today = _date.fromisoformat(today[:10])
        days = {(_date.fromisoformat(str(x)[:10]) if not isinstance(x, _date) else x) for x in (row["days"] or [])}
        week = int(row["week"] or 0)
        if today in days:
            today_n += 1
        if week >= 7:
            every += 1
        elif week >= 5:
            most += 1
        if week < 5:
            continue
        # Days in a row up to today (or up to yesterday, if today has not shown up yet).
        start = today if today in days else today - _td(days=1)
        streak = 0
        while start - _td(days=streak) in days:
            streak += 1
        people.append({
            "telegram_id": int(row["telegram_id"]), "username": row["username"], "first_name": row["first_name"],
            "balance_rub": int(row["balance_rub"] or 0), "week": week, "streak": streak,
            "days": [today - _td(days=6 - i) in days for i in range(7)],
        })
    people.sort(key=lambda p: (-p["week"], -p["streak"], -p["balance_rub"], p["telegram_id"]))
    return {"every_day": every, "most_days": most, "today": today_n, "people": people[:max(1, int(limit))]}


async def admin_list_pay_soon(day_price: int) -> list[dict]:
    price = max(1, int(day_price or 1))
    rows = await _pool_req().fetch(
        _pay_soon_sql(
            """
            telegram_id, username, first_name, balance_rub, devices,
            trust_open, trust_amount, due_at, low_balance
            """
        )
        + """
        ORDER BY
            CASE WHEN devices > 0 THEN balance_rub::numeric / devices ELSE 1000000 END,
            due_at NULLS LAST,
            telegram_id
        """,
        PAY_SOON_DAYS * price,
    )
    return [_pay_soon_person(row, price) for row in rows]


_PAYING_USERS_SQL = """
WITH first_payments AS (
    SELECT telegram_id, MIN(paid_at) AS first_paid_at FROM (
        SELECT telegram_id, created_at AS paid_at FROM payments
        UNION ALL
        SELECT telegram_id, COALESCE(paid_at, created_at) AS paid_at
        FROM pay_orders WHERE status = 'granted'
    ) events GROUP BY telegram_id
)
SELECT COUNT(*)::int AS total,
       COUNT(*) FILTER (
           WHERE first_paid_at >= ($1::timestamptz AT TIME ZONE 'Europe/Moscow')::date
                                  AT TIME ZONE 'Europe/Moscow'
             AND first_paid_at <= $1::timestamptz
       )::int AS new_today
FROM first_payments
"""


async def admin_paying_users() -> dict:
    row = await _pool_req().fetchrow(_PAYING_USERS_SQL, _utc_now())
    return dict(row) if row else {'total': 0, 'new_today': 0}


async def admin_badges() -> dict:
    """The few counters the admin menu shows, in one cheap query (the full admin_stats is heavy)."""
    row = await _pool_req().fetchrow(
        """
        SELECT
            (SELECT COUNT(*)::int FROM tickets WHERE status = 'open') AS tickets_open,
            (SELECT COUNT(*)::int FROM referral_payouts WHERE status = 'pending') AS payouts_pending,
            (SELECT COUNT(*)::int FROM pay_orders
              WHERE status = 'mismatch' AND created_at >= NOW() - INTERVAL '30 days') AS mismatch_orders,
            (SELECT COUNT(*)::int FROM billing_events
              WHERE kind = 'error'
                AND created_at >= ((CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow')::date)
                    AT TIME ZONE 'Europe/Moscow') AS billing_errors
        """
    )
    return {key: int(value or 0) for key, value in dict(row or {}).items()}


# Midnight today in Moscow, as a timestamptz: «сегодня» in the admin.
# date_trunc keeps a timestamp (Moscow wall clock), which AT TIME ZONE turns back into the real instant. Going through
# ::date instead silently uses the server's own time zone (UTC on the server) — that gave «today from 06:00 MSK».
MSK_MIDNIGHT_SQL = "(date_trunc('day', CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow') AT TIME ZONE 'Europe/Moscow')"


async def admin_signups_today_hourly() -> list[dict]:
    """New users today by Moscow hour, from 00:00 to the current hour (empty hours are zeros): the card's bars."""
    rows = await _pool_req().fetch(
        f"""
        WITH h AS (
            SELECT generate_series(0, EXTRACT(HOUR FROM CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow')::int) AS hour
        ), today AS (
            SELECT EXTRACT(HOUR FROM created_at AT TIME ZONE 'Europe/Moscow')::int AS hour
            FROM users WHERE created_at >= {MSK_MIDNIGHT_SQL}
        )
        SELECT h.hour, COUNT(today.hour)::int AS registered
        FROM h LEFT JOIN today ON today.hour = h.hour
        GROUP BY h.hour ORDER BY h.hour
        """
    )
    return [{"hour": int(r["hour"]), "registered": int(r["registered"])} for r in rows]


async def admin_stats() -> dict:
    pool = _pool_req()
    users = await pool.fetchrow(
        f"""
        SELECT
            COUNT(*)::int AS users_total,
            COUNT(*) FILTER (WHERE accepted_legal_at IS NOT NULL)::int AS legal_ok,
            COUNT(*) FILTER (WHERE trial_used)::int AS trial_used,
            -- Billing is by balance, so expire_at means nothing: active = a device was online in the last day.
            COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id=users.telegram_id
                AND d.last_online_at > NOW() - INTERVAL '1 day'))::int AS active,
            -- «Сегодня»: since midnight in Moscow, not the last 24 hours (the admin reads it as today).
            COUNT(*) FILTER (WHERE created_at >= {MSK_MIDNIGHT_SQL})::int AS new_1d,
            COUNT(*) FILTER (WHERE created_at >= NOW() - INTERVAL '7 days')::int AS new_7d,
            COUNT(*) FILTER (WHERE created_at >= NOW() - INTERVAL '30 days')::int AS new_30d,
            COUNT(*) FILTER (WHERE referred_by IS NOT NULL)::int AS referred,
            COUNT(*) FILTER (WHERE referral_rewarded)::int AS referral_rewarded,
            COUNT(*) FILTER (WHERE blocked_at IS NOT NULL)::int AS blocked,
            COUNT(*) FILTER (WHERE bot_blocked_at IS NOT NULL)::int AS bot_blocked,
            COUNT(*) FILTER (
                WHERE bot_blocked_at IS NOT NULL
                  AND NOT trial_used
                  AND NOT COALESCE(has_paid_topup, FALSE)
            )::int AS bot_blocked_idle,
            COALESCE((SELECT COUNT(*)::int FROM referral_payouts WHERE status = 'pending'), 0) AS payouts_pending
        FROM users
        """
    )
    orders = await pool.fetch("SELECT status, COUNT(*)::int AS n FROM pay_orders GROUP BY status")
    plans = await pool.fetch(
        """
        SELECT plan_code, COUNT(*)::int AS n
        FROM pay_orders
        WHERE status = 'granted'
        GROUP BY plan_code
        """
    )
    promo = await pool.fetchval("SELECT COUNT(*)::int FROM promo_uses")
    stars = await pool.fetchval("SELECT COUNT(*)::int FROM payments")
    billing_today = await pool.fetchrow(
        """
        SELECT
            COUNT(*) FILTER (WHERE kind = 'charge')::int AS charges,
            COUNT(*) FILTER (WHERE kind = 'error')::int AS errors,
            COALESCE(SUM(amount) FILTER (WHERE amount > 0), 0)::int AS credited
        FROM billing_events
        WHERE created_at >= ((CURRENT_TIMESTAMP AT TIME ZONE 'Europe/Moscow')::date)
              AT TIME ZONE 'Europe/Moscow'
        """
    )
    online = await pool.fetchrow(
        """
        WITH seen AS (
            SELECT telegram_id, MAX(last_online_at) AS last_seen
            FROM devices
            WHERE last_online_at IS NOT NULL
            GROUP BY telegram_id
        )
        SELECT
            COUNT(*) FILTER (WHERE last_seen >= NOW() - INTERVAL '1 day')::int AS day,
            COUNT(*) FILTER (
                WHERE last_seen >= NOW() - INTERVAL '2 days'
                  AND last_seen < NOW() - INTERVAL '1 day'
            )::int AS day_prev,
            COUNT(*) FILTER (WHERE last_seen >= NOW() - INTERVAL '7 days')::int AS week,
            COUNT(*) FILTER (
                WHERE last_seen >= NOW() - INTERVAL '14 days'
                  AND last_seen < NOW() - INTERVAL '7 days'
            )::int AS week_prev,
            COUNT(*) FILTER (WHERE last_seen >= NOW() - INTERVAL '30 days')::int AS month,
            COUNT(*) FILTER (
                WHERE last_seen >= NOW() - INTERVAL '60 days'
                  AND last_seen < NOW() - INTERVAL '30 days'
            )::int AS month_prev,
            -- the panel counts devices (each is its own panel user), the card counts people: both are shown
            (SELECT COUNT(*) FROM devices WHERE last_online_at >= NOW() - INTERVAL '1 day')::int AS day_devices
        FROM seen
        """
    )
    broadcast_users = await pool.fetchval(
        "SELECT COUNT(*)::int FROM users WHERE blocked_at IS NULL"
    )
    broadcast_using = await pool.fetchval(
        """
        SELECT COUNT(*)::int FROM users u
        WHERE u.blocked_at IS NULL
          AND EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id)
        """
    )
    broadcast_unused = await pool.fetchval(
        """
        SELECT COUNT(*)::int FROM users u
        WHERE u.blocked_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id)
        """
    )
    return {
        "users": dict(users) if users else {},
        "signups_hourly": await admin_signups_today_hourly(),
        "paying_users": await admin_paying_users(),
        "orders": {r["status"]: r["n"] for r in orders},
        "plans": {r["plan_code"]: r["n"] for r in plans},
        "promo_uses": int(promo or 0),
        "stars_payments": int(stars or 0),
        "vpn_reports": int(await pool.fetchval("SELECT COUNT(*)::int FROM vpn_reports") or 0),
        "tickets_open": int(
            await pool.fetchval("SELECT COUNT(*)::int FROM tickets WHERE status = 'open'") or 0
        ),
        "billing_today": dict(billing_today) if billing_today else {},
        "online": dict(online) if online else {},
        "broadcast_users": int(broadcast_users or 0),
        "broadcast_using": int(broadcast_using or 0),
        "broadcast_unused": int(broadcast_unused or 0),
        "pay_soon": {
            **await admin_pay_soon_counts(get_settings().vpn_day_price_rub),
            "people": await admin_list_pay_soon(get_settings().vpn_day_price_rub),
        },
        "trial_ending": await admin_trial_ending(get_settings().vpn_day_price_rub),
        "daily_users": await admin_daily_users(limit=500),
        "referrals": await admin_referrals(),
        "frog_cases": await admin_frog_cases(),
        "cabinet": await admin_cabinet_visits(),
        "sleepers": await admin_sleepers(),
        "activation": await admin_activation(),
        "funnel": await admin_funnel(),
        "onboarding_steps": await admin_onboarding_steps(),
        "cohort_outcomes": await admin_cohort_outcomes(),
        "journey_comparison": await admin_journey_comparison(),
        "reminder_results": await admin_reminder_results(),
    }


# One set of predicates powers both counters and drill-down lists.
_ACCESS_EXHAUSTED = """(NOT u.trial_waiting_connection AND u.billing_paused_at IS NULL
         AND COALESCE(u.balance_rub,0) < {price}
         AND NOT EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id=u.telegram_id
             AND COALESCE(d.kind,'') <> 'router'
             AND d.last_billed_at > NOW() - INTERVAL '24 hours')
         AND (u.router_expire_at IS NULL OR u.router_expire_at <= NOW())
         AND NOT EXISTS (SELECT 1 FROM app_flags WHERE key='billing_paused' AND value='1'))"""


# «Дашборд» and the client list share these: who has VPN access right now, and of what kind.
# Access is the billing's own rule (not _ACCESS_EXHAUSTED); a person banned in the shop has none.
_EVER_PAID_SQL = """(COALESCE(u.has_paid_topup, FALSE)
    OR EXISTS (SELECT 1 FROM pay_orders o WHERE o.telegram_id = u.telegram_id AND o.status = 'granted')
    OR EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id = u.telegram_id)
    OR EXISTS (SELECT 1 FROM ton_orders t WHERE t.telegram_id = u.telegram_id AND t.status = 'paid'))"""


def access_predicates(price: int) -> dict[str, str]:
    has = f"(u.blocked_at IS NULL AND NOT {_ACCESS_EXHAUSTED.format(price=int(price))})"
    return {
        "active": has,
        "paid": f"({has} AND {_EVER_PAID_SQL})",
        "trial": f"({has} AND NOT {_EVER_PAID_SQL} AND COALESCE(u.trial_used, FALSE))",
        "free": f"({has} AND NOT {_EVER_PAID_SQL} AND NOT COALESCE(u.trial_used, FALSE))",
        "none": f"(NOT {has})",
        "lapsed": f"(NOT {has} AND {_EVER_PAID_SQL})",
    }


async def admin_access_counts(price: int) -> dict:
    """People by access: the «Пользователи», «Активные» and «Без активной подписки» cards."""
    preds = access_predicates(price)
    groups = ",\n".join(f"COUNT(*) FILTER (WHERE {sql})::int AS {key}" for key, sql in preds.items())
    row = await _pool_req().fetchrow(
        f"""SELECT COUNT(*)::int AS total,
            COUNT(*) FILTER (WHERE u.created_at >= {MSK_MIDNIGHT_SQL})::int AS new_today,
            COUNT(*) FILTER (WHERE u.blocked_at IS NOT NULL)::int AS banned,
            COUNT(*) FILTER (WHERE u.referred_by IS NOT NULL)::int AS referred,
            COUNT(*) FILTER (WHERE u.referred_by IS NOT NULL AND u.created_at >= {MSK_MIDNIGHT_SQL})::int AS referred_today,
            {groups}
        FROM users u"""
    )
    return dict(row or {})


_FUNNEL_CTE_TEMPLATE = """
WITH all_flags AS (
    SELECT u.telegram_id, u.bot_started_at, u.referred_by,
        COALESCE(u.gift_claimed_at,u.bot_started_at) AS gift_at,
        COALESCE(u.first_device_at,(SELECT MIN(d.created_at) FROM devices d WHERE d.telegram_id=u.telegram_id),u.bot_started_at) AS device_at,
        COALESCE(u.first_checkout_at,u.bot_started_at) AS checkout_at,
        {access_exhausted} AS access_exhausted,
        u.referred_by IS NOT NULL AS from_ref,
        u.ad_link_id IS NOT NULL AS from_ad,
        u.referred_by IS NULL AND u.ad_link_id IS NULL AS organic,
        u.accepted_legal_at IS NOT NULL AS legal,
        COALESCE(u.trial_used, FALSE) AS trial,
        u.blocked_at IS NOT NULL AS blocked,
        (u.first_device_at IS NOT NULL OR EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id=u.telegram_id)) AS has_device,
        u.first_online_at IS NOT NULL AS connected,
        (u.first_checkout_at IS NOT NULL OR EXISTS (
            SELECT 1 FROM pay_orders o WHERE o.telegram_id=u.telegram_id)) AS checkout,
        (COALESCE(u.has_paid_topup,FALSE) OR
            EXISTS (SELECT 1 FROM pay_orders o WHERE o.telegram_id=u.telegram_id AND o.status='granted') OR
            EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id=u.telegram_id)) AS paid,
        ((SELECT COUNT(*) FROM pay_orders o WHERE o.telegram_id=u.telegram_id AND o.status='granted') +
         (SELECT COUNT(*) FROM payments p WHERE p.telegram_id=u.telegram_id)) >= 2 AS repeat_paid,
        EXISTS (SELECT 1 FROM payments p WHERE p.telegram_id=u.telegram_id) AS paid_stars,
        EXISTS (SELECT 1 FROM pay_orders o WHERE o.telegram_id=u.telegram_id AND o.status='granted') AS paid_rub,
        EXISTS (SELECT 1 FROM users inv WHERE inv.referred_by=u.telegram_id AND inv.bot_started_at IS NOT NULL) AS invited,
        EXISTS (SELECT 1 FROM promo_uses p WHERE p.telegram_id=u.telegram_id) AS promo
    FROM users u
), flags AS (
    SELECT * FROM all_flags WHERE bot_started_at IS NOT NULL
        AND ($1::timestamptz IS NULL OR bot_started_at >= $1)
        AND ($2::timestamptz IS NULL OR bot_started_at < $2)
), invitees AS (
    SELECT * FROM all_flags WHERE bot_started_at IS NOT NULL
        AND referred_by IN (SELECT telegram_id FROM flags)
)
"""
def _funnel_cte() -> str:
    return _FUNNEL_CTE_TEMPLATE.replace("{access_exhausted}", _ACCESS_EXHAUSTED).replace("{price}", str(max(1, get_settings().vpn_day_price_rub)))


_FUNNEL_PREDICATES = {
    "entered": "TRUE", "from_ref": "from_ref", "from_ad": "from_ad", "organic": "organic",
    "legal": "legal", "trial": "trial",
    # A connection needs a device, so people who connected count here even after deleting it.
    "device": "has_device OR connected", "connected": "connected",
    "checkout": "checkout OR paid", "paid": "paid", "repeat_paid": "repeat_paid",
    "paid_stars": "paid_stars", "paid_rub": "paid_rub",
    "referred": "invited", "promo": "promo", "blocked": "blocked",
    "device_no_online": "has_device AND NOT connected AND device_at <= NOW() - INTERVAL '24 hours'",
    "checkout_drop": "checkout AND NOT paid AND checkout_at <= NOW() - INTERVAL '20 minutes'", "no_legal": "NOT legal",
    "no_gift": "NOT trial AND NOT paid AND bot_started_at <= NOW() - INTERVAL '24 hours'", "gift_no_online": "trial AND NOT connected AND gift_at <= NOW() - INTERVAL '24 hours'",
    "online_no_paid": "connected AND NOT paid AND access_exhausted", "paid_no_repeat": "paid AND NOT repeat_paid AND access_exhausted",
    "paid_empty": "paid AND access_exhausted",
    "progress_paid_empty": "paid AND NOT access_exhausted",
    "progress_no_gift": "NOT trial AND NOT paid AND bot_started_at > NOW() - INTERVAL '24 hours'",
    "progress_gift_no_online": "trial AND NOT connected AND gift_at > NOW() - INTERVAL '24 hours'",
    "progress_device_no_online": "has_device AND NOT connected AND device_at > NOW() - INTERVAL '24 hours'",
    "progress_checkout_drop": "checkout AND NOT paid AND checkout_at > NOW() - INTERVAL '20 minutes'",
    "progress_online_no_paid": "connected AND NOT paid AND NOT access_exhausted",
    "progress_paid_no_repeat": "paid AND NOT repeat_paid AND NOT access_exhausted",
    "trial_transition": "trial", "device_transition": "trial AND (has_device OR connected)",
    "connected_transition": "connected",
    "checkout_transition": "connected AND (checkout OR paid)",
    "paid_transition": "paid", "repeat_paid_transition": "repeat_paid",
}
_FUNNEL_INV_KEYS = ("entered", "legal", "trial", "device", "connected", "checkout", "paid")
_FUNNEL_KEYS = tuple(_FUNNEL_PREDICATES) + tuple("inv_" + k for k in _FUNNEL_INV_KEYS)
_FUNNEL_SELECT = "SELECT " + ",\n".join(
    [f"(SELECT COUNT(*) FROM flags WHERE {condition})::int AS {key}"
     for key, condition in _FUNNEL_PREDICATES.items()] +
    [f"(SELECT COUNT(*) FROM invitees WHERE {_FUNNEL_PREDICATES[key]})::int AS inv_{key}"
     for key in _FUNNEL_INV_KEYS]
)


def _funnel_row(row) -> dict:
    if not row:
        return {k: 0 for k in _FUNNEL_KEYS}
    return {k: int(row[k] or 0) for k in _FUNNEL_KEYS}


async def admin_funnel() -> dict:
    pool = _pool_req()
    now = await pool.fetchval("SELECT now()")

    async def window(start, end):
        row = await pool.fetchrow(_funnel_cte() + _FUNNEL_SELECT, start, end)
        return _funnel_row(row)

    d1 = timedelta(days=1)
    d7 = timedelta(days=7)
    d30 = timedelta(days=30)
    d90 = timedelta(days=90)
    result = {
        "1d": {
            "label": "сутки",
            "compare": "к предыдущим суткам",
            "current": await window(now - d1, now),
            "previous": await window(now - d1 - d1, now - d1),
        },
        "7d": {
            "label": "7 дней",
            "compare": "к прошлым 7 дням",
            "current": await window(now - d7, now),
            "previous": await window(now - d7 - d7, now - d7),
        },
        "30d": {
            "label": "30 дней",
            "compare": "к прошлым 30 дням",
            "current": await window(now - d30, now),
            "previous": await window(now - d30 - d30, now - d30),
        },
        "90d": {
            "label": "90 дней",
            "compare": "к прошлым 90 дням",
            "current": await window(now - d90, now),
            "previous": await window(now - d90 - d90, now - d90),
        },
        "all": {
            "label": "всё время",
            "compare": "",
            "current": await window(None, None),
            "previous": None,
        },
    }
    for key, duration in (("1d", d1), ("7d", d7), ("30d", d30), ("90d", d90)):
        result[key]["from"] = (now - duration).isoformat()
        result[key]["to"] = now.isoformat()
    return result


_ADMIN_TRAFFIC_SQL = """CAST(GREATEST(
    COALESCE((SELECT SUM(GREATEST(COALESCE(d.used_traffic_bytes, 0),
        COALESCE(d.lifetime_traffic_bytes, 0))) FROM devices d
        WHERE d.telegram_id = u.telegram_id), 0),
    COALESCE(u.used_traffic_bytes, 0), COALESCE(u.lifetime_traffic_bytes, 0)) AS BIGINT)"""


_ADMIN_REAL_PAID_SQL = """(
    SELECT COALESCE(SUM(r.amount), 0)::bigint FROM payment_receipts r WHERE r.telegram_id = u.telegram_id
)"""


def _admin_users_order(extra: dict | None = None) -> str:
    # The client list's status column: deleted, banned, bot blocked, no access, active.
    access = f"""CASE
        WHEN u.tg_deleted_at IS NOT NULL THEN 0
        WHEN u.blocked_at IS NOT NULL THEN 1
        WHEN u.bot_blocked_at IS NOT NULL THEN 2
        WHEN {access_predicates(get_settings().vpn_day_price_rub)["active"]} THEN 4
        ELSE 3 END"""
    return {
        "created_desc": "u.created_at DESC, u.telegram_id DESC",
        "created_asc": "u.created_at ASC, u.telegram_id ASC",
        "payments_desc": "real_paid_count DESC, u.telegram_id DESC",
        "payments_asc": "real_paid_count ASC, u.telegram_id DESC",
        "balance_desc": "COALESCE(u.balance_rub, 0) DESC, u.telegram_id DESC",
        "balance_asc": "COALESCE(u.balance_rub, 0) ASC, u.telegram_id DESC",
        "devices_desc": "device_count DESC, u.telegram_id DESC",
        "devices_asc": "device_count ASC, u.telegram_id DESC",
        "status_desc": f"{access} DESC, u.telegram_id DESC",
        "status_asc": f"{access} ASC, u.telegram_id DESC",
        "traffic_desc": "traffic_total_bytes DESC, u.telegram_id DESC",
        "traffic_asc": "traffic_total_bytes ASC, u.telegram_id DESC",
        "online_desc": "last_online_at DESC NULLS LAST, u.telegram_id DESC",
        "online_asc": "last_online_at ASC NULLS LAST, u.telegram_id DESC",
        "paid_desc": f"{_ADMIN_REAL_PAID_SQL} DESC, u.telegram_id DESC",
        "paid_asc": f"{_ADMIN_REAL_PAID_SQL} ASC, u.telegram_id DESC",
        "invited_desc": "invited_count DESC, u.telegram_id DESC",
        "invited_asc": "invited_count ASC, u.telegram_id DESC",
    }.get((extra or {}).get("sort"), "u.created_at DESC, u.telegram_id DESC")


def _admin_users_filter(query: str, extra: dict | None = None) -> tuple[str, list]:
    clauses: list[str] = []
    args: list = []
    q = (query or "").strip()
    extra = extra or {}
    stage = str(extra.get("funnel_step") or "")
    if stage and stage not in _FUNNEL_KEYS:
        raise ValueError("Unknown funnel stage")
    if stage in _FUNNEL_KEYS:
        invited = stage.startswith("inv_")
        key = stage[4:] if invited else stage
        start = datetime.fromisoformat(extra["funnel_from"]) if extra.get("funnel_from") else None
        end = datetime.fromisoformat(extra["funnel_to"]) if extra.get("funnel_to") else None
        args.extend([start, end])
        dataset = "invitees" if invited else "flags"
        clauses.append(f"u.telegram_id IN ({_funnel_cte()} SELECT telegram_id FROM {dataset} WHERE {_FUNNEL_PREDICATES[key]})")
    if extra.get("ids") is not None:
        args.append([int(i) for i in extra["ids"]])
        clauses.append(f"u.telegram_id = ANY(${len(args)}::bigint[])")
    if q.lower() in {"блок", "blocked", "ban"}:
        clauses.append("u.blocked_at IS NOT NULL")
    elif q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(
            u.username ILIKE ${n} OR u.first_name ILIKE ${n} OR u.telegram_id::text LIKE ${n}
               OR u.referred_by::text LIKE ${n} OR ref.username ILIKE ${n} OR ref.first_name ILIKE ${n}
            )"""
        )
    status = str(extra.get("status") or "").strip()
    if status == "block":
        clauses.append("u.blocked_at IS NOT NULL")
    elif status == "bot_block":
        clauses.append("u.bot_blocked_at IS NOT NULL")
    elif status == "ok":
        clauses.append("u.blocked_at IS NULL AND u.bot_blocked_at IS NULL")
    elif status == "billing_pause":
        clauses.append("u.billing_paused_at IS NOT NULL")
    access = str(extra.get("access") or "").strip()
    if access:
        preds = access_predicates(get_settings().vpn_day_price_rub)
        if access not in preds:
            raise ValueError("Unknown access group")
        clauses.append(preds[access])
    trial = str(extra.get("trial") or "").strip()
    if trial == "yes":
        clauses.append("u.trial_used")
    elif trial == "no":
        clauses.append("NOT u.trial_used")
    devices = str(extra.get("devices") or "").strip()
    if devices == "yes":
        clauses.append("EXISTS (SELECT 1 FROM devices d0 WHERE d0.telegram_id = u.telegram_id)")
    elif devices == "no":
        clauses.append("NOT EXISTS (SELECT 1 FROM devices d0 WHERE d0.telegram_id = u.telegram_id)")
    paid = str(extra.get("paid") or "").strip()
    if paid == "yes":
        clauses.append(
            """EXISTS (
                SELECT 1 FROM pay_orders o
                WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
            )"""
        )
    elif paid == "no":
        clauses.append(
            """NOT EXISTS (
                SELECT 1 FROM pay_orders o
                WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
            )"""
        )
    bal_sign = str(extra.get("bal_sign") or "").strip()
    if bal_sign == "pos":
        clauses.append("COALESCE(u.balance_rub, 0) > 0")
    elif bal_sign == "zero":
        clauses.append("COALESCE(u.balance_rub, 0) = 0")
    elif bal_sign == "neg":
        clauses.append("COALESCE(u.balance_rub, 0) < 0")
    for key, op in (("bal_min", ">="), ("bal_max", "<=")):
        raw = str(extra.get(key) or "").strip()
        if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
            args.append(int(raw))
            clauses.append(f"COALESCE(u.balance_rub, 0) {op} ${len(args)}")
    for key, op in (("traffic_min", ">="), ("traffic_max", "<=")):
        raw = str(extra.get(key) or "").strip()
        if not raw:
            continue
        try:
            gb = Decimal(raw.replace(",", "."))
            if not gb.is_finite() or gb < 0 or gb > 1_000_000_000:
                continue
        except InvalidOperation:
            continue
        args.append(int(gb * (1024 ** 3)))
        clauses.append(f"{_ADMIN_TRAFFIC_SQL} {op} ${len(args)}")
    invited_by = str(extra.get("invited_by") or "").strip()
    if invited_by.isdigit():
        args.append(int(invited_by))
        clauses.append(f"u.referred_by = ${len(args)}")
    online = str(extra.get("online") or "").strip()
    online_sql = {
        "now": "INTERVAL '15 minutes'",
        "1h": "INTERVAL '1 hour'",
        "1d": "INTERVAL '1 day'",
        "7d": "INTERVAL '7 days'",
        "30d": "INTERVAL '30 days'",
    }.get(online)
    if online == "never":
        clauses.append(
            """
            NOT EXISTS (
                SELECT 1 FROM devices d0
                WHERE d0.telegram_id = u.telegram_id AND d0.last_online_at IS NOT NULL
            )
            """
        )
    elif online_sql:
        clauses.append(
            f"""
            EXISTS (
                SELECT 1 FROM devices d0
                WHERE d0.telegram_id = u.telegram_id
                  AND d0.last_online_at >= NOW() - {online_sql}
            )
            """
        )
    inactive_days = {"inactive_1d": 1, "inactive_7d": 7, "inactive_30d": 30}.get(online)
    if inactive_days:
        args.append(inactive_days)
        clauses.append(f"""(SELECT MAX(d0.last_online_at) FROM devices d0
            WHERE d0.telegram_id = u.telegram_id) < NOW() - (${len(args)} * INTERVAL '1 day')""")
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"u.created_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"u.created_at < (${len(args)}::date + INTERVAL '1 day')")
    if not clauses:
        return "", []
    return "WHERE " + " AND ".join(clauses), args


async def admin_list_users(
    query: str, limit: int, offset: int, extra: dict | None = None
) -> tuple[list[dict], int]:
    pool = _pool_req()
    where, args = _admin_users_filter(query, extra)
    total_sql = f"""
        SELECT COUNT(*)::int FROM users u
        LEFT JOIN users ref ON ref.telegram_id = u.referred_by
        {where}
    """
    list_sql = f"""
        SELECT u.*,
               ref.username AS referrer_username,
               ref.first_name AS referrer_name,
               (
                   SELECT COUNT(*)::int FROM devices d WHERE d.telegram_id = u.telegram_id
               ) AS device_count,
               (
                   SELECT COALESCE(string_agg(d.title, ', ' ORDER BY d.id), '')
                   FROM devices d
                   WHERE d.telegram_id = u.telegram_id
               ) AS device_titles,
               (
                   SELECT COALESCE(
                       json_agg(
                           json_build_object(
                               'id', d.id,
                               'title', COALESCE(NULLIF(d.title, ''), 'Устройство'),
                               'platform', COALESCE(d.platform, ''),
                               'status', COALESCE(d.panel_status, ''),
                               'last_online_at', d.last_online_at,
                               'used_traffic_bytes', GREATEST(
                                   COALESCE(d.used_traffic_bytes, 0),
                                   COALESCE(d.lifetime_traffic_bytes, 0)
                               ),
                               'lifetime_traffic_bytes', GREATEST(
                                   COALESCE(d.lifetime_traffic_bytes, 0),
                                   COALESCE(d.used_traffic_bytes, 0)
                               )
                           )
                           ORDER BY d.id
                       ),
                       '[]'::json
                   )
                   FROM devices d
                   WHERE d.telegram_id = u.telegram_id
               ) AS devices,
               (
                   SELECT MAX(d.last_online_at)
                   FROM devices d
                   WHERE d.telegram_id = u.telegram_id
               ) AS last_online_at,
               {_ADMIN_TRAFFIC_SQL} AS traffic_total_bytes,
               GREATEST(
                   COALESCE(
                       (
                           SELECT SUM(
                               GREATEST(
                                   COALESCE(d.lifetime_traffic_bytes, 0),
                                   COALESCE(d.used_traffic_bytes, 0)
                               )
                           )::bigint
                           FROM devices d
                           WHERE d.telegram_id = u.telegram_id
                       ),
                       0
                   ),
                   COALESCE(u.lifetime_traffic_bytes, 0),
                   COALESCE(u.used_traffic_bytes, 0)
               ) AS lifetime_traffic_bytes,
               (
                   SELECT COUNT(*)::int FROM users inv WHERE inv.referred_by = u.telegram_id
               ) AS invited_count,
               (
                   SELECT COUNT(*)::int FROM users inv
                   WHERE inv.referred_by = u.telegram_id AND inv.first_online_at IS NOT NULL
               ) AS invited_connected,
               (
                   SELECT COUNT(*)::int FROM users inv
                   WHERE inv.referred_by = u.telegram_id AND inv.has_paid_topup
               ) AS invited_paid,
               (
                   SELECT COALESCE(SUM(r.amount), 0)::bigint FROM payment_receipts r
                   JOIN users inv ON inv.telegram_id = r.telegram_id
                   WHERE inv.referred_by = u.telegram_id
               ) AS invited_paid_rub,
               (
                   SELECT COUNT(*)::int FROM invitation_card_events e
                   WHERE e.telegram_id = u.telegram_id AND e.action = 'share'
               ) AS invite_shares,
               (
                   SELECT COUNT(*)::int FROM invitation_card_events e
                   WHERE e.telegram_id = u.telegram_id AND e.action = 'copy'
               ) AS invite_copies,
               (
                   SELECT COUNT(*)::int FROM referral_link_visits v
                   WHERE v.referrer_id = u.telegram_id AND NOT v.attached
               ) AS invite_missed,
               {_ADMIN_REAL_PAID_SQL} AS real_paid_receipts_rub,
               (
                   SELECT COUNT(*)::int FROM payment_receipts r WHERE r.telegram_id = u.telegram_id
               ) AS real_paid_count,
               (
                   SELECT COALESCE(json_agg(o.plan_code), '[]'::json)
                   FROM pay_orders o
                   WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
                     AND NOT EXISTS (SELECT 1 FROM payment_receipts r WHERE r.payment_key = 'order:' || o.order_id)
               ) AS legacy_plan_codes,
               (
                   SELECT COUNT(*)::int
                   FROM pay_orders o
                   WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
               ) AS paid_topup_count,
               (SELECT COUNT(*)::int FROM payments p WHERE p.telegram_id=u.telegram_id) AS stars_payment_count,
               (SELECT COALESCE(SUM(p.stars),0) FROM payments p WHERE p.telegram_id=u.telegram_id) AS paid_stars_amount,
               (
                   SELECT MAX(o.created_at)
                   FROM pay_orders o
                   WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
               ) AS last_paid_at,
               (
                   SELECT COALESCE(json_agg(o.plan_code), '[]'::json)
                   FROM pay_orders o
                   WHERE o.telegram_id = u.telegram_id AND o.status = 'granted'
               ) AS paid_plan_codes,
               -- the client list: VPN works right now (billing's rule), and the devices the balance pays for
               {access_predicates(get_settings().vpn_day_price_rub)["active"]} AS has_access,
               {_EVER_PAID_SQL} AS ever_paid,
               (
                   SELECT COUNT(*)::int FROM devices d
                   WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind, '') <> 'router'
               ) AS billable_devices
        FROM users u
        LEFT JOIN users ref ON ref.telegram_id = u.referred_by
        {where}
        ORDER BY {_admin_users_order(extra)}
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
    """
    total = await pool.fetchval(total_sql, *args)
    rows = await pool.fetch(list_sql, *args, limit, offset)
    settings = get_settings()
    items = []
    for r in rows:
        item = _jsonable(dict(r))
        item["used_traffic_bytes"] = item.pop("traffic_total_bytes", 0)
        codes = item.pop("paid_plan_codes", None) or []
        if isinstance(codes, str):
            try:
                codes = json.loads(codes)
            except ValueError:
                codes = []
        if not isinstance(codes, list):
            codes = []
        item["paid_topup_rub"] = sum(settings.topup_rub_for_code(c) for c in codes)
        legacy = item.pop("legacy_plan_codes", None) or []
        if isinstance(legacy, str):
            try:
                legacy = json.loads(legacy)
            except ValueError:
                legacy = []
        legacy = legacy if isinstance(legacy, list) else []
        # Real money: every provider receipt (card, SBP, Stars, TON) plus card orders from before receipts existed.
        item["real_paid_rub"] = int(item.pop("real_paid_receipts_rub", 0) or 0) + sum(
            settings.topup_rub_for_code(c) for c in legacy)
        item["real_paid_count"] = int(item.get("real_paid_count") or 0) + len(legacy)
        item.update(balance_runway(item.get("balance_rub"), item.get("billable_devices"), settings.vpn_day_price_rub,
                                   bool(item.get("billing_paused_at"))))
        items.append(item)
    return items, int(total or 0)


def balance_runway(balance: Any, devices: Any, price: Any, paused: bool = False, now: datetime | None = None) -> dict:
    """How long the balance lasts: whole days at the day price for every device, and the day it runs out.
    No devices or paused billing — nothing is charged, so it does not run out."""
    bal, n, p = int(balance or 0), int(devices or 0), max(1, int(price or 1))
    if paused or n <= 0:
        return {"balance_days": None, "balance_until": None}
    days = max(0, bal // (p * n))
    return {"balance_days": days, "balance_until": ((now or _utc_now()) + timedelta(days=days)).isoformat()}


async def admin_user_ids(query: str, limit: int, extra: dict | None = None) -> tuple[list[int], int]:
    pool = _pool_req()
    where, args = _admin_users_filter(query, extra)
    total = await pool.fetchval(
        f"""
        SELECT COUNT(*)::int FROM users u
        LEFT JOIN users ref ON ref.telegram_id = u.referred_by
        {where}
        """,
        *args,
    )
    rows = await pool.fetch(
        f"""
        SELECT u.telegram_id FROM users u
        LEFT JOIN users ref ON ref.telegram_id = u.referred_by
        {where}
        ORDER BY u.created_at DESC
        LIMIT ${len(args) + 1}
        """,
        *args,
        limit,
    )
    return [int(r["telegram_id"]) for r in rows], int(total or 0)


async def admin_list_referrals(
    query: str, limit: int, offset: int, extra: dict | None = None
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = extra or {}
    q = query.strip()
    where = "WHERE u.referred_by IS NOT NULL"
    args: list = []
    if q:
        pattern = f"%{q}%"
        args.append(pattern)
        n = len(args)
        where += f"""
            AND (
                u.username ILIKE ${n} OR u.first_name ILIKE ${n} OR u.telegram_id::text LIKE ${n}
                OR r.username ILIKE ${n} OR r.first_name ILIKE ${n} OR r.telegram_id::text LIKE ${n}
            )
        """
    reward = str(extra.get("reward") or "").strip()
    if reward == "yes":
        where += " AND u.referral_rewarded"
    elif reward == "no":
        where += " AND NOT u.referral_rewarded"
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        where += f" AND u.created_at >= ${len(args)}::date"
    if to_d:
        args.append(to_d)
        where += f" AND u.created_at < (${len(args)}::date + INTERVAL '1 day')"
    total = await pool.fetchval(
        f"""
        SELECT COUNT(*)::int
        FROM users u
        JOIN users r ON r.telegram_id = u.referred_by
        {where}
        """,
        *args,
    )
    rows = await pool.fetch(
        f"""
        SELECT
            u.telegram_id AS invitee_id,
            u.username AS invitee_username,
            u.first_name AS invitee_name,
            u.created_at AS invitee_at,
            u.referral_rewarded,
            r.telegram_id AS referrer_id,
            r.username AS referrer_username,
            r.first_name AS referrer_name
        FROM users u
        JOIN users r ON r.telegram_id = u.referred_by
        {where}
        ORDER BY u.created_at DESC
        LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}
        """,
        *args,
        limit,
        offset,
    )
    return [_jsonable(dict(r)) for r in rows], int(total or 0)


def _old_closed_ticket(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}status = 'closed' AND COALESCE("
        f"{prefix}closed_at, {prefix}last_message_at, {prefix}created_at"
        f") < NOW() - INTERVAL '1 month'"
    )


async def admin_list_orders(
    query: str, limit: int, offset: int, extra: dict | None = None
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = extra or {}
    clauses: list[str] = []
    args: list = []
    q = query.strip()
    if q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(o.order_id ILIKE ${n} OR COALESCE(o.payment_id, '') ILIKE ${n}
               OR o.telegram_id::text LIKE ${n} OR o.status ILIKE ${n}
               OR COALESCE(o.plan_code, '') ILIKE ${n}
               OR COALESCE(u.username, '') ILIKE ${n}
               OR COALESCE(u.first_name, '') ILIKE ${n})"""
        )
    status = str(extra.get("status") or "").strip()
    if status:
        args.append(status)
        clauses.append(f"o.status = ${len(args)}")
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"o.created_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"o.created_at < (${len(args)}::date + INTERVAL '1 day')")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = await pool.fetchval(
        f"""
        SELECT COUNT(*)::int FROM pay_orders o
        LEFT JOIN users u ON u.telegram_id = o.telegram_id
        {where}
        """,
        *args,
    )
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT o.*, u.username, u.first_name
        FROM pay_orders o
        LEFT JOIN users u ON u.telegram_id = o.telegram_id
        {where}
        ORDER BY o.created_at DESC
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args,
        limit,
        offset,
    )
    settings = get_settings()
    items = []
    for r in rows:
        item = _jsonable(dict(r))
        item["amount_rub"] = settings.topup_rub_for_code(item.get("plan_code"))
        items.append(item)
    return items, int(total or 0)


async def admin_topup_summary(limit: int = 50) -> dict:
    pool = _pool_req()
    rows = await pool.fetch(
        """
        SELECT o.telegram_id, u.username, u.first_name, o.plan_code,
               COUNT(*)::int AS n, MAX(o.created_at) AS last_paid_at
        FROM pay_orders o
        LEFT JOIN users u ON u.telegram_id = o.telegram_id
        WHERE o.status = 'granted'
        GROUP BY o.telegram_id, u.username, u.first_name, o.plan_code
        """
    )
    settings = get_settings()
    by_user: dict[int, dict] = {}
    for r in rows:
        tid = int(r["telegram_id"])
        rec = by_user.setdefault(
            tid,
            {
                "telegram_id": tid,
                "username": r["username"],
                "first_name": r["first_name"],
                "payments": 0,
                "amount_rub": 0,
                "last_paid_at": None,
            },
        )
        n = int(r["n"] or 0)
        rec["payments"] += n
        rec["amount_rub"] += settings.topup_rub_for_code(r["plan_code"]) * n
        ts = r["last_paid_at"]
        if ts and (rec["last_paid_at"] is None or ts > rec["last_paid_at"]):
            rec["last_paid_at"] = ts
    items = sorted(by_user.values(), key=lambda x: (-int(x["amount_rub"]), x["telegram_id"]))
    cap = max(1, min(200, int(limit)))
    return {
        "payers": len(items),
        "payments": sum(int(x["payments"]) for x in items),
        "amount_rub": sum(int(x["amount_rub"]) for x in items),
        "items": [_jsonable(x) for x in items[:cap]],
    }


async def reset_trial(telegram_id: int) -> bool:
    result = await _pool_req().execute(
        "UPDATE users SET trial_used = FALSE WHERE telegram_id = $1",
        telegram_id,
    )
    return result == "UPDATE 1"


async def list_due_story_nudges(limit: int = 80, skip_ids: list[int] | None = None) -> list[dict]:
    skip = [int(x) for x in (skip_ids or [])]
    rows = await _pool_req().fetch(
        """
        SELECT u.telegram_id, u.first_name
        FROM users u
        WHERE u.story_nudge_sent_at IS NULL
          AND u.blocked_at IS NULL
          AND u.story_rewarded_at IS NULL
          AND u.story_pending_at IS NULL
          AND u.first_online_at IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM devices d
              WHERE d.telegram_id = u.telegram_id
          )
          AND NOT (u.telegram_id = ANY($2::bigint[]))
        ORDER BY u.created_at
        LIMIT $1
        """,
        int(limit),
        skip,
    )
    return [dict(r) for r in rows]


async def mark_nudge_sent(telegram_id: int, kind: str) -> None:
    col = {
        "trial": "trial_nudge_sent_at",
        "invite": "invite_nudge_sent_at",
        "info": "info_nudge_sent_at",
        "story": "story_nudge_sent_at",
    }.get(kind)
    if not col:
        return
    await _pool_req().execute(
        f"""
        UPDATE users
        SET {col} = timezone('utc', now())
        WHERE telegram_id = $1 AND {col} IS NULL
        """,
        int(telegram_id),
    )


async def take_story_nudge(telegram_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET story_nudge_sent_at = timezone('utc', now())
        WHERE telegram_id = $1
          AND story_nudge_sent_at IS NULL
          AND blocked_at IS NULL
          AND story_rewarded_at IS NULL
          AND story_pending_at IS NULL
          AND first_online_at IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM devices d
              WHERE d.telegram_id = users.telegram_id
          )
        RETURNING telegram_id, first_name
        """,
        int(telegram_id),
    )
    return dict(row) if row else None


async def restore_story_nudge(telegram_id: int) -> None:
    await _pool_req().execute(
        """
        UPDATE users
        SET story_nudge_sent_at = NULL
        WHERE telegram_id = $1
          AND story_rewarded_at IS NULL
        """,
        int(telegram_id),
    )


async def mark_first_device_thanks_pending(telegram_id: int) -> None:
    await _pool_req().execute(
        """
        UPDATE users
        SET first_device_thanks_pending = TRUE
        WHERE telegram_id = $1
          AND first_device_thanks_sent_at IS NULL
        """,
        int(telegram_id),
    )


async def take_first_device_thanks(telegram_id: int) -> bool:
    row = await _pool_req().fetchrow(
        """
        UPDATE users
        SET first_device_thanks_pending = FALSE,
            first_device_thanks_sent_at = timezone('utc', now())
        WHERE telegram_id = $1
          AND first_device_thanks_pending = TRUE
          AND first_device_thanks_sent_at IS NULL
        RETURNING telegram_id
        """,
        int(telegram_id),
    )
    return bool(row)


async def restore_first_device_thanks(telegram_id: int) -> None:
    await _pool_req().execute(
        """
        UPDATE users
        SET first_device_thanks_pending = TRUE,
            first_device_thanks_sent_at = NULL
        WHERE telegram_id = $1
          AND first_device_thanks_sent_at IS NOT NULL
        """,
        int(telegram_id),
    )


async def list_due_legal_nudges(limit: int = 80, skip_ids: list[int] | None = None) -> list[dict]:
    skip = [int(x) for x in (skip_ids or [])]
    rows = await _pool_req().fetch(
        """
        SELECT u.telegram_id, u.first_name, COALESCE(u.legal_nudge_count, 0) AS legal_nudge_count
        FROM users u
        WHERE u.blocked_at IS NULL
          AND u.accepted_legal_at IS NULL
          AND COALESCE(u.legal_nudge_count, 0) < 3
          AND NOT (u.telegram_id = ANY($2::bigint[]))
          AND (
            (
              COALESCE(u.legal_nudge_count, 0) = 0
              AND u.created_at <= timezone('utc', now()) - INTERVAL '30 minutes'
              AND u.created_at > timezone('utc', now()) - INTERVAL '36 hours'
            )
            OR (
              COALESCE(u.legal_nudge_count, 0) IN (1, 2)
              AND u.legal_nudge_at IS NOT NULL
              AND u.legal_nudge_at <= timezone('utc', now()) - INTERVAL '24 hours'
            )
          )
        ORDER BY u.created_at
        LIMIT $1
        """,
        int(limit),
        skip,
    )
    return [dict(r) for r in rows]


async def mark_legal_nudge_sent(telegram_id: int) -> None:
    await _pool_req().execute(
        """
        UPDATE users
        SET legal_nudge_count = LEAST(COALESCE(legal_nudge_count, 0) + 1, 3),
            legal_nudge_at = timezone('utc', now())
        WHERE telegram_id = $1
        """,
        int(telegram_id),
    )


async def list_due_trial_end_nudges(
    day_price: int,
    limit: int = 80,
    skip_ids: list[int] | None = None,
) -> list[dict]:
    skip = [int(x) for x in (skip_ids or [])]
    price = max(1, int(day_price or 1))
    rows = await _pool_req().fetch(
        """
        WITH due AS (
        SELECT
            u.telegram_id,
            u.first_name,
            u.first_online_at,
            COALESCE(u.balance_rub, 0) AS balance_rub,
            (
                SELECT COUNT(*)::int FROM devices d WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind, '') <> 'router'
            ) AS device_count,
            COALESCE(u.has_paid_topup, FALSE) AS paid,
            u.balance_warn3_at,
            -- Last daily charge of each device that is on: the forecast of when the VPN switches off.
            ARRAY(SELECT d.last_billed_at FROM devices d WHERE d.telegram_id = u.telegram_id
                  AND COALESCE(d.kind, '') <> 'router' AND UPPER(COALESCE(d.panel_status, '')) <> 'DISABLED'
                  AND d.last_billed_at IS NOT NULL) AS billed
        FROM users u
        WHERE u.trial_end_nudge_at IS NULL
          AND u.first_online_at IS NOT NULL
          AND (u.low_balance_notified_at IS NULL OR u.low_balance_notified_at <= NOW() - INTERVAL '24 hours')
          AND u.blocked_at IS NULL
          AND u.billing_paused_at IS NULL
          AND u.bot_started_at IS NOT NULL
          AND u.bot_blocked_at IS NULL
          AND COALESCE(u.balance_rub, 0) > 0
          AND EXISTS (
              SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind, '') <> 'router'
          )
          AND COALESCE(u.balance_rub, 0) <= $3 * 3 * GREATEST(
              (SELECT COUNT(*)::int FROM devices d WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind, '') <> 'router'),
              1
          )
          AND NOT (u.telegram_id = ANY($2::bigint[]))
        )
        -- Stage 1: the switch-off is close (everyone); nudge.py decides the moment from the forecast.
        -- Stage 3: up to three days left, for people who paid before. Closest to running out first.
        SELECT telegram_id, first_name, balance_rub, device_count, paid, billed, balance_warn3_at,
               CASE WHEN balance_rub <= $3 * 2 * GREATEST(device_count, 1) THEN 1 ELSE 3 END AS stage
        FROM due
        WHERE balance_rub <= $3 * 2 * GREATEST(device_count, 1) OR (paid AND balance_warn3_at IS NULL)
        ORDER BY balance_rub * 1.0 / GREATEST(device_count, 1), first_online_at
        LIMIT $1
        """,
        int(limit),
        skip,
        price,
    )
    return [dict(r) for r in rows]


async def mark_trial_end_nudge_sent(telegram_id: int) -> None:
    await _pool_req().execute(
        """
        UPDATE users
        SET trial_end_nudge_at = timezone('utc', now())
        WHERE telegram_id = $1 AND trial_end_nudge_at IS NULL
        """,
        int(telegram_id),
    )


# «Спящие»: never online and never paid, and the funnel had its three weeks (sleep_at: an old «Пока не нужен»
# answer from the retired survey). A device added or a checkout started in the last week wakes them.
# Automatic messages skip them, broadcasts too, except announcements and the «Спящие» audience.
SLEEPER = """(u.first_online_at IS NULL AND NOT COALESCE(u.has_paid_topup, FALSE)
    AND (COALESCE(u.sleep_at > NOW() - INTERVAL '90 days', FALSE)
         OR COALESCE(u.bot_started_at, u.created_at) < NOW() - INTERVAL '21 days')
    AND (u.checkout_started_at IS NULL OR u.checkout_started_at < NOW() - INTERVAL '7 days')
    AND NOT EXISTS (SELECT 1 FROM devices sd WHERE sd.telegram_id = u.telegram_id
                    AND sd.created_at > NOW() - INTERVAL '7 days'))"""
_NEVER_ONLINE_DEVICE = """EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind,'') <> 'router')
        AND NOT EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id AND COALESCE(d.kind,'') <> 'router'
            AND (d.last_online_at IS NOT NULL OR d.legacy_last_online_at IS NOT NULL
                 OR COALESCE(d.lifetime_traffic_bytes,0) > 0 OR COALESCE(d.used_traffic_bytes,0) > 0))"""

# Who a broadcast goes to. Each is a condition on users u; {price} is the day price of one device.
_LIVE_DEVICE = "d.telegram_id = u.telegram_id AND COALESCE(d.kind,'') <> 'router'"
_ACTIVE_DEVICES = f"(SELECT COUNT(*) FROM devices d WHERE {_LIVE_DEVICE} AND d.last_billed_at > NOW() - INTERVAL '24 hours')"
BROADCAST_SEGMENTS = {
    "all": "TRUE",
    "using": "EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id)",
    "unused": "NOT EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id)",
    # Added a device but VPN never carried traffic: they need help to connect, not a sale.
    "not_connected": f"""EXISTS (SELECT 1 FROM devices d WHERE {_LIVE_DEVICE})
        AND u.first_online_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM devices d WHERE {_LIVE_DEVICE}
            AND (d.last_online_at IS NOT NULL OR d.legacy_last_online_at IS NOT NULL
                 OR COALESCE(d.lifetime_traffic_bytes,0) > 0 OR COALESCE(d.used_traffic_bytes,0) > 0))""",
    # Used VPN, then it switched off because the money ran out.
    "zero_off": f"""u.first_online_at IS NOT NULL
        AND EXISTS (SELECT 1 FROM devices d WHERE {_LIVE_DEVICE})
        AND {_ACCESS_EXHAUSTED}""",
    # VPN is on and the balance covers less than 3 days for the devices that are on.
    # VPN carried traffic in the last 30 days and the person has never logged in to the cabinet in a browser.
    "no_browser": f"""EXISTS (SELECT 1 FROM devices d WHERE {_LIVE_DEVICE}
            AND d.last_online_at > timezone('utc', now()) - INTERVAL '30 days')
        AND NOT EXISTS (SELECT 1 FROM cabinet_tokens t WHERE t.telegram_id = u.telegram_id)""",
    "sleepers": SLEEPER,
    # Announcements (big news): everyone, sleepers included.
    "everyone": "TRUE",
    "low_balance": f"""NOT u.trial_waiting_connection AND u.billing_paused_at IS NULL
        AND {_ACTIVE_DEVICES} > 0
        AND COALESCE(u.balance_rub,0) < 3 * {{price}} * {_ACTIVE_DEVICES}
        AND NOT EXISTS (SELECT 1 FROM app_flags WHERE key='billing_paused' AND value='1')""",
}
_REACHABLE = "u.blocked_at IS NULL AND u.quiet_notifications = FALSE"


# Segments that reach sleepers; every other one leaves them out.
WITH_SLEEPERS = {"sleepers", "everyone"}


def _segment_sql(audience: str) -> str:
    key = str(audience or "all").strip()
    cond = BROADCAST_SEGMENTS.get(key)
    if cond is None:
        raise ValueError("Неизвестная аудитория")
    if key not in WITH_SLEEPERS:
        cond = f"({cond}) AND NOT {SLEEPER}"
    return cond.replace("{price}", "$1::int")


async def broadcast_audience_counts() -> dict:
    price = max(1, get_settings().vpn_day_price_rub)
    cols = ",\n".join(f"COUNT(*) FILTER (WHERE {_segment_sql(k)})::int AS {k}" for k in BROADCAST_SEGMENTS)
    row = await _pool_req().fetchrow(f"SELECT {cols} FROM users u WHERE {_REACHABLE} AND $1::int > 0", price)
    return {k: int((row and row[k]) or 0) for k in BROADCAST_SEGMENTS}


async def list_broadcast_targets(audience: str = "all") -> list[dict]:
    price = max(1, get_settings().vpn_day_price_rub)
    rows = await _pool_req().fetch(
        f"""
        SELECT u.telegram_id, u.first_name
        FROM users u
        WHERE {_REACHABLE} AND $1::int > 0 AND ({_segment_sql(audience)})
        ORDER BY u.telegram_id
        """,
        price,
    )
    return [dict(r) for r in rows]


async def broadcast_run_recipients(run_id: int) -> set[int]:
    """Everyone a broadcast was sent to (for «отправить остальным» after a test),
    and its A/B control group: they were picked to get nothing, «остальным» must not write to them either."""
    rows = await _pool_req().fetch(
        """SELECT telegram_id FROM reminder_deliveries WHERE broadcast_id=$1 AND status='sent'
           UNION SELECT telegram_id FROM broadcast_arms WHERE run_id=$1""", run_id)
    return {int(r["telegram_id"]) for r in rows}


async def broadcast_child_exists(run_id: int) -> bool:
    return bool(await _pool_req().fetchval(
        "SELECT EXISTS (SELECT 1 FROM broadcast_runs WHERE spec->>'parent' = $1::text)", str(run_id)))


async def get_broadcast_run(run_id: int) -> dict | None:
    return _as_dict(await _pool_req().fetchrow("SELECT * FROM broadcast_runs WHERE id=$1", run_id))


async def list_broadcast_ids(audience: str = "all") -> list[int]:
    return [int(r["telegram_id"]) for r in await list_broadcast_targets(audience)]


async def last_vpn_report_at(telegram_id: int):
    return await _pool_req().fetchval(
        "SELECT created_at FROM vpn_reports WHERE telegram_id = $1 ORDER BY created_at DESC LIMIT 1",
        telegram_id,
    )


async def count_vpn_reports_today() -> int:
    return int(
        await _pool_req().fetchval(
            """
            SELECT COUNT(*)::int
            FROM vpn_reports
            WHERE created_at >= (timezone('Europe/Moscow', now())::date)::timestamp
                  AT TIME ZONE 'Europe/Moscow'
            """
        )
        or 0
    )


async def save_vpn_report(
    telegram_id: int,
    username: str | None,
    first_name: str | None,
    expire_at,
    panel_status: str | None,
    subscription_url: str | None,
    remnawave_uuid: str | None,
    payload: dict | None = None,
) -> dict:
    row = await _pool_req().fetchrow(
        """
        INSERT INTO vpn_reports (
            telegram_id, username, first_name, expire_at, panel_status, subscription_url, remnawave_uuid, payload
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
        RETURNING *
        """,
        telegram_id,
        username,
        first_name,
        expire_at,
        panel_status,
        subscription_url,
        remnawave_uuid,
        json.dumps(payload or {}, ensure_ascii=False, default=str),
    )
    return _jsonable(dict(row)) if row else {}


def _cabinet_token_hash(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


async def issue_cabinet_token(telegram_id: int, days: int = 10, *, replace: bool = False, device: str = "") -> str:
    raw = secrets.token_urlsafe(32)
    expires = _utc_now() + timedelta(days=max(1, days))
    pool = _pool_req()
    if replace:
        await pool.execute("DELETE FROM cabinet_tokens WHERE telegram_id = $1", int(telegram_id))
    await pool.execute(
        """
        INSERT INTO cabinet_tokens (token_hash, telegram_id, expires_at, device)
        VALUES ($1, $2, $3, $4)
        """,
        _cabinet_token_hash(raw),
        int(telegram_id),
        expires,
        (device or "")[:80],
    )
    return raw


def cabinet_token_ref(raw: str) -> str:
    """A short id of a browser session that fits in a bot button: 16 hex chars of the token hash."""
    return _cabinet_token_hash(raw)[:16]


async def end_cabinet_session(telegram_id: int, ref: str) -> bool:
    """«Это был не я»: the browser that got this session is logged out. Only the owner's own sessions."""
    ref = (ref or "").strip().lower()
    if len(ref) != 16 or any(c not in "0123456789abcdef" for c in ref):
        return False
    row = await _pool_req().fetchrow(
        "DELETE FROM cabinet_tokens WHERE telegram_id = $1 AND left(token_hash, 16) = $2 RETURNING token_hash",
        int(telegram_id),
        ref,
    )
    return row is not None


async def delete_cabinet_token(raw: str) -> None:
    await _pool_req().execute(
        "DELETE FROM cabinet_tokens WHERE token_hash = $1",
        _cabinet_token_hash(raw),
    )


async def get_cabinet_token_user(raw: str) -> int | None:
    token = (raw or "").strip()
    if not token:
        return None
    row = await _pool_req().fetchrow(
        """
        SELECT telegram_id FROM cabinet_tokens
        WHERE token_hash = $1 AND expires_at > timezone('utc', now())
        """,
        _cabinet_token_hash(token),
    )
    if not row:
        return None
    return int(row["telegram_id"])


async def has_cabinet_session(telegram_id: int) -> bool:
    """Whether the person is logged in to the cabinet in some browser right now."""
    return bool(await _pool_req().fetchval(
        "SELECT EXISTS (SELECT 1 FROM cabinet_tokens WHERE telegram_id = $1 AND expires_at > timezone('utc', now()))",
        int(telegram_id),
    ))


async def purge_expired_cabinet_tokens() -> None:
    await _pool_req().execute("DELETE FROM cabinet_tokens WHERE expires_at <= timezone('utc', now())")
    await _pool_req().execute(
        "DELETE FROM cabinet_login_challenges WHERE expires_at <= timezone('utc', now())"
    )


def _ip_hash(ip: str) -> str:
    return hashlib.sha256((ip or "").encode("utf-8")).hexdigest()


async def create_cabinet_login_challenge(telegram_id: int | None, ip: str, device: str = "") -> str:
    """A login request. Without telegram_id the account is filled in later, when the bot gets /start lk_<id>."""
    challenge_id = secrets.token_urlsafe(16)
    expires = _utc_now() + timedelta(minutes=10)
    pool = _pool_req()
    if telegram_id is not None:
        await pool.execute(
            """
            UPDATE cabinet_login_challenges
            SET status = 'expired'
            WHERE telegram_id = $1 AND status = 'pending'
            """,
            int(telegram_id),
        )
    await pool.execute(
        """
        INSERT INTO cabinet_login_challenges (id, telegram_id, ip_hash, status, expires_at, device)
        VALUES ($1, $2, $3, 'pending', $4, $5)
        """,
        challenge_id,
        int(telegram_id) if telegram_id is not None else None,
        _ip_hash(ip),
        expires,
        (device or "")[:80],
    )
    return challenge_id


async def bind_cabinet_login_challenge(challenge_id: str, telegram_id: int) -> dict | None:
    """The person opened the bot from «Войти через Telegram»: the request becomes theirs. Someone else's or stale — None."""
    row = await _pool_req().fetchrow(
        """
        UPDATE cabinet_login_challenges
        SET telegram_id = $2
        WHERE id = $1 AND status = 'pending' AND expires_at > timezone('utc', now())
          AND (telegram_id IS NULL OR telegram_id = $2)
        RETURNING *
        """,
        (challenge_id or "").strip(),
        int(telegram_id),
    )
    return _as_dict(row) if row else None


async def get_cabinet_login_challenge(challenge_id: str, ip: str | None = None) -> dict | None:
    cid = (challenge_id or "").strip()
    if not cid:
        return None
    row = await _pool_req().fetchrow(
        "SELECT * FROM cabinet_login_challenges WHERE id = $1",
        cid,
    )
    data = _as_dict(row)
    if not data:
        return None
    if ip is not None and data.get("ip_hash") and data["ip_hash"] != _ip_hash(ip):
        return None
    status = str(data.get("status") or "")
    expires = data.get("expires_at")
    if status == "pending" and expires and expires <= _utc_now():
        await _pool_req().execute(
            "UPDATE cabinet_login_challenges SET status = 'expired' WHERE id = $1 AND status = 'pending'",
            cid,
        )
        data["status"] = "expired"
    return data


async def approve_cabinet_login_challenge(challenge_id: str, telegram_id: int, days: int = 365) -> str | None:
    cid = (challenge_id or "").strip()
    row = await _pool_req().fetchrow(
        """
        SELECT * FROM cabinet_login_challenges
        WHERE id = $1 AND telegram_id = $2
        """,
        cid,
        int(telegram_id),
    )
    if not row or str(row["status"]) != "pending":
        return None
    if row["expires_at"] and row["expires_at"] <= _utc_now():
        await _pool_req().execute(
            "UPDATE cabinet_login_challenges SET status = 'expired' WHERE id = $1 AND status = 'pending'",
            cid,
        )
        return None
    token = await issue_cabinet_token(int(telegram_id), days, replace=False, device=str(row["device"] or ""))
    await _pool_req().execute(
        """
        UPDATE cabinet_login_challenges
        SET status = 'approved',
            session_token = $2,
            expires_at = $3
        WHERE id = $1 AND status = 'pending'
        """,
        cid,
        token,
        _utc_now() + timedelta(minutes=10),
    )
    return token


async def decline_cabinet_login_challenge(challenge_id: str, telegram_id: int) -> bool:
    cid = (challenge_id or "").strip()
    row = await _pool_req().fetchrow(
        """
        UPDATE cabinet_login_challenges
        SET status = 'declined'
        WHERE id = $1 AND telegram_id = $2 AND status = 'pending'
        RETURNING id
        """,
        cid,
        int(telegram_id),
    )
    return row is not None


async def users_needing_cabinet_link(day_price: int) -> list[int]:
    price = max(1, int(day_price))
    rows = await _pool_req().fetch(
        """
        SELECT u.telegram_id
        FROM users u
        JOIN devices d ON d.telegram_id = u.telegram_id
        WHERE u.blocked_at IS NULL
        GROUP BY u.telegram_id, u.balance_rub
        HAVING COUNT(d.id) > 0
           AND COALESCE(u.balance_rub, 0) < (2 * $1 * COUNT(d.id))
           AND NOT EXISTS (
               SELECT 1 FROM message_log m
               WHERE m.telegram_id = u.telegram_id
                 AND m.kind = 'cabinet_link'
                 AND m.created_at > timezone('utc', now()) - INTERVAL '10 days'
           )
        ORDER BY u.telegram_id
        """,
        price,
    )
    return [int(r["telegram_id"]) for r in rows]


async def log_billing_event(
    telegram_id: int,
    kind: str,
    *,
    source: str = "cron",
    amount: int = 0,
    balance_after: int | None = None,
    device_id: int | None = None,
    device_title: str | None = None,
    note: str | None = None,
) -> None:
    try:
        after = balance_after
        if after is None:
            local = await get_user(telegram_id)
            after = int((local or {}).get("balance_rub") or 0) if local else None
        await _pool_req().execute(
            """
            INSERT INTO billing_events (
                telegram_id, kind, source, amount, balance_after, device_id, device_title, note
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """,
            telegram_id,
            kind,
            source,
            int(amount or 0),
            after,
            int(device_id) if device_id is not None else None,
            (device_title or "").strip() or None,
            (note or "").strip() or None,
        )
    except Exception:
        logging.getLogger("rm-shop.db").exception("Не удалось записать событие биллинга")


async def log_billing_events(events: list[dict]) -> None:
    if not events:
        return
    rows = [
        (
            int(item["telegram_id"]),
            str(item.get("kind") or ""),
            str(item.get("source") or "cron"),
            int(item.get("amount") or 0),
            item.get("balance_after"),
            int(item["device_id"]) if item.get("device_id") is not None else None,
            (str(item.get("device_title") or "").strip() or None),
            (str(item.get("note") or "").strip() or None),
        )
        for item in events
    ]
    try:
        await _pool_req().executemany(
            """
            INSERT INTO billing_events (
                telegram_id, kind, source, amount, balance_after, device_id, device_title, note
            )
            VALUES ($1, $2, $3, $4, COALESCE($5::integer, (SELECT balance_rub FROM users WHERE telegram_id=$1)), $6, $7, $8)
            """,
            rows,
        )
    except Exception:
        logging.getLogger("rm-shop.db").exception("Не удалось записать события биллинга")


async def purge_old_closed_tickets(*, batch: int = 200) -> int:
    """Remove closed support tickets older than a month, including their files."""
    limit = max(20, min(500, int(batch)))
    pool = _pool_req()
    rows = await pool.fetch(
        f"""
        SELECT id FROM tickets
        WHERE {_old_closed_ticket()}
        ORDER BY id
        LIMIT $1
        """,
        limit,
    )
    ids = [int(row["id"]) for row in rows]
    if not ids:
        return 0
    files = await pool.fetch(
        """
        SELECT ta.stored_name
        FROM ticket_attachments ta
        JOIN ticket_messages tm ON tm.id = ta.message_id
        WHERE tm.ticket_id = ANY($1::bigint[])
        """,
        ids,
    )
    await pool.execute("DELETE FROM tickets WHERE id = ANY($1::bigint[])", ids)
    from app.ticket_files import unlink_stored

    for row in files:
        try:
            unlink_stored(str(row["stored_name"] or ""))
        except Exception:
            logging.getLogger("rm-shop.db").debug(
                "Не удалось удалить файл обращения", exc_info=True
            )
    return len(ids)


async def purge_old_billing_events(
    keep_days: int, *, batch: int = 8000, max_batches: int = 40
) -> int:
    days = int(keep_days)
    if days <= 0:
        return 0
    limit = max(500, min(20000, int(batch)))
    rounds = max(1, min(80, int(max_batches)))
    deleted = 0
    pool = _pool_req()
    for _ in range(rounds):
        status = await pool.execute(
            """
            DELETE FROM billing_events
            WHERE id IN (
                SELECT id FROM billing_events
                WHERE created_at < timezone('utc', now()) - ($1::int * INTERVAL '1 day')
                ORDER BY id
                LIMIT $2
            )
            """,
            days,
            limit,
        )
        try:
            n = int(str(status).split()[-1])
        except (TypeError, ValueError, IndexError):
            n = 0
        deleted += n
        if n < limit:
            break
    return deleted


def _admin_billing_filter(
    query: str, telegram_id: int | None = None, extra: dict | None = None
) -> tuple[str, list]:
    args: list = []
    clauses: list[str] = []
    extra = extra or {}
    if telegram_id is not None:
        args.append(int(telegram_id))
        clauses.append(f"e.telegram_id = ${len(args)}")
    q = (query or "").strip()
    if q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(
               e.telegram_id::text LIKE ${n}
               OR e.kind ILIKE ${n}
               OR e.source ILIKE ${n}
               OR COALESCE(e.device_title, '') ILIKE ${n}
               OR COALESCE(e.note, '') ILIKE ${n}
               OR COALESCE(u.username, '') ILIKE ${n}
               OR COALESCE(u.first_name, '') ILIKE ${n}
            )"""
        )
    kind = str(extra.get("kind") or "").strip()
    if kind:
        args.append(kind)
        clauses.append(f"e.kind = ${len(args)}")
    source = str(extra.get("source") or "").strip()
    if source:
        args.append(source)
        clauses.append(f"e.source = ${len(args)}")
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"e.created_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"e.created_at < (${len(args)}::date + INTERVAL '1 day')")
    if not clauses:
        return "", []
    return "WHERE " + " AND ".join(clauses), args


async def admin_list_billing(
    query: str,
    limit: int,
    offset: int,
    telegram_id: int | None = None,
    extra: dict | None = None,
) -> tuple[list[dict], int]:
    pool = _pool_req()
    where, args = _admin_billing_filter(query, telegram_id, extra)
    total = await pool.fetchval(
        f"""
        SELECT COUNT(*)::int
        FROM billing_events e
        LEFT JOIN users u ON u.telegram_id = e.telegram_id
        {where}
        """,
        *args,
    )
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT e.*, u.username, u.first_name
        FROM billing_events e
        LEFT JOIN users u ON u.telegram_id = e.telegram_id
        {where}
        ORDER BY e.id DESC
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args,
        limit,
        offset,
    )
    return [_jsonable(dict(r)) for r in rows], int(total or 0)


_USER_BILLING_KINDS = (
    "charge",
    "pause",
    "disable",
    "revive",
    "trial",
    "admin_balance",
    "admin_grant",
    "trust",
    "trust_collect",
    "device_delete",
    "referral",
    "referral_payout",
    "referral_revoke",
    "story",
    "topup",
    "router",
    "promo",
    "first_bonus",
    "return_bonus",
    "sharing",
    "case_bonus",
)


async def user_billing_history(telegram_id: int, *, days: int = 7) -> list[dict]:
    window = max(1, min(31, int(days)))
    rows = await _pool_req().fetch(
        """
        SELECT id, kind, amount, balance_after, device_title, note, created_at
        FROM billing_events
        WHERE telegram_id = $1
          AND created_at >= timezone('utc', now()) - ($2::int * INTERVAL '1 day')
          AND kind = ANY($3::text[])
        ORDER BY created_at DESC, id DESC
        LIMIT 600
        """,
        int(telegram_id),
        window,
        list(_USER_BILLING_KINDS),
    )
    items = [_jsonable(dict(r)) for r in rows]
    settings = get_settings()
    for item in items:
        # Payments keep the tariff code (b300, 1m) as the note: meaningless to the customer.
        if item.get("kind") in ("topup", "router") and settings.plan_by_code(str(item.get("note") or "")):
            item["note"] = None
    return items


async def admin_list_reports(
    limit: int, offset: int, extra: dict | None = None
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = extra or {}
    clauses: list[str] = []
    args: list = []
    status = str(extra.get("status") or "").strip()
    if status == "empty":
        clauses.append("(panel_status IS NULL OR panel_status = '')")
    elif status:
        args.append(status)
        clauses.append(f"panel_status = ${len(args)}")
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"created_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"created_at < (${len(args)}::date + INTERVAL '1 day')")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = await pool.fetchval(f"SELECT COUNT(*)::int FROM vpn_reports {where}", *args)
    n = len(args)
    rows = await pool.fetch(
        f"SELECT * FROM vpn_reports {where} ORDER BY created_at DESC LIMIT ${n + 1} OFFSET ${n + 2}",
        *args,
        limit,
        offset,
    )
    return [_jsonable(dict(r)) for r in rows], int(total or 0)


def _message_log_filters(query: str, extra: dict | None = None) -> tuple[list[str], list]:
    extra = extra or {}
    clauses: list[str] = []
    args: list = []
    if extra.get("telegram_id") is not None:
        args.append(int(extra["telegram_id"]))
        clauses.append(f"telegram_id = ${len(args)}")
    channel = str(extra.get("channel") or "").strip()
    if channel == "announce":
        clauses.append("kind NOT IN ('maintenance_hit', 'maintenance_out')")
    elif channel == "maint":
        clauses.append("kind IN ('maintenance_hit', 'maintenance_out')")
    source = str(extra.get("source") or "").strip()
    if source in {"auto", "manual"}:
        args.append(source)
        clauses.append(f"source = ${len(args)}")
    kind = str(extra.get("kind") or "").strip()
    if kind:
        args.append(kind)
        clauses.append(f"kind = ${len(args)}")
    status = str(extra.get("status") or "").strip()
    if status:
        args.append(status)
        clauses.append(f"status = ${len(args)}")
    q = (query or "").strip()
    if q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(
            COALESCE(username, '') ILIKE ${n}
            OR COALESCE(first_name, '') ILIKE ${n}
            OR COALESCE(title, '') ILIKE ${n}
            OR COALESCE(body, '') ILIKE ${n}
            OR telegram_id::text LIKE ${n}
            )"""
        )
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"created_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"created_at < (${len(args)}::date + INTERVAL '1 day')")
    return clauses, args


async def get_message_log(msg_id: int) -> dict | None:
    row = await _pool_req().fetchrow("SELECT * FROM message_log WHERE id = $1", int(msg_id))
    return _msg_row(dict(row)) if row else None


async def admin_list_messages(
    query: str,
    limit: int,
    offset: int,
    extra: dict | None = None,
) -> tuple[list[dict], int]:
    pool = _pool_req()
    clauses, args = _message_log_filters(query, extra)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = await pool.fetchval(f"SELECT COUNT(*)::int FROM message_log {where}", *args)
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT * FROM message_log
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args,
        limit,
        offset,
    )
    return [_msg_row(dict(r)) for r in rows], int(total or 0)


async def admin_list_failed_messages(
    query: str,
    limit: int,
    extra: dict | None = None,
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = dict(extra or {})
    extra["status"] = "failed"
    clauses, args = _message_log_filters(query, extra)
    clauses.append("telegram_id IS NOT NULL")
    clauses.append("kind <> 'maintenance_hit'")
    where = "WHERE " + " AND ".join(clauses)
    total = await pool.fetchval(f"SELECT COUNT(*)::int FROM message_log {where}", *args)
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT * FROM message_log
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ${n + 1}
        """,
        *args,
        limit,
    )
    return [_msg_row(dict(r)) for r in rows], int(total or 0)


async def has_open_ticket(telegram_id: int) -> bool:
    return bool(await _pool_req().fetchval(
        "SELECT EXISTS (SELECT 1 FROM tickets WHERE telegram_id = $1 AND status <> 'closed')", int(telegram_id)))


async def open_or_get_ticket(
    telegram_id: int,
    username: str | None = None,
    first_name: str | None = None,
) -> tuple[dict, bool]:
    pool = _pool_req()
    row = await pool.fetchrow(
        """
        SELECT * FROM tickets
        WHERE telegram_id = $1 AND status <> 'closed'
        ORDER BY last_message_at DESC, id DESC
        LIMIT 1
        """,
        int(telegram_id),
    )
    if row:
        await pool.execute(
            """
            UPDATE tickets
            SET username = COALESCE($2, username), first_name = COALESCE($3, first_name)
            WHERE id = $1
            """,
            int(row["id"]),
            (username or "")[:64] or None,
            (first_name or "")[:128] or None,
        )
        fresh = await pool.fetchrow("SELECT * FROM tickets WHERE id = $1", int(row["id"]))
        return _jsonable(dict(fresh)), False
    try:
        new = await pool.fetchrow(
            """
            INSERT INTO tickets (telegram_id, username, first_name, status)
            VALUES ($1, $2, $3, 'open')
            RETURNING *
            """,
            int(telegram_id),
            (username or "")[:64] or None,
            (first_name or "")[:128] or None,
        )
    except asyncpg.UniqueViolationError:
        return await open_or_get_ticket(telegram_id, username, first_name)
    return _jsonable(dict(new)), True


_TICKET_LAST_BODY = """
            COALESCE(
                NULLIF(tm.body, ''),
                (
                    SELECT CASE ta.kind
                        WHEN 'photo' THEN 'Фото'
                        WHEN 'video' THEN 'Видео'
                        ELSE COALESCE(NULLIF(ta.original_name, ''), 'Файл')
                    END
                    FROM ticket_attachments ta
                    WHERE ta.message_id = tm.id
                    ORDER BY ta.id
                    LIMIT 1
                ),
                ''
            )
"""


async def add_ticket_message(
    ticket_id: int,
    author: str,
    body: str,
    *,
    user_waiting: bool | None = None,
) -> dict:
    pool = _pool_req()
    who = "admin" if author == "admin" else "user"
    if user_waiting is None:
        status = "open" if who == "user" else "pending"
    else:
        status = "open" if user_waiting else "pending"
    row = await pool.fetchrow(
        """
        INSERT INTO ticket_messages (ticket_id, author, body)
        VALUES ($1, $2, $3)
        RETURNING *
        """,
        int(ticket_id),
        who,
        str(body or "")[:2000],
    )
    await pool.execute(
        """
        UPDATE tickets
        SET status = $2,
            last_message_at = timezone('utc', now()),
            closed_at = NULL
        WHERE id = $1
        """,
        int(ticket_id),
        status,
    )
    return _jsonable(dict(row))


async def add_ticket_attachment(message_id: int, meta: dict) -> dict:
    row = await _pool_req().fetchrow(
        """
        INSERT INTO ticket_attachments (
            message_id, stored_name, original_name, mime, kind, size_bytes
        )
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING *
        """,
        int(message_id),
        str(meta.get("stored_name") or ""),
        str(meta.get("original_name") or "")[:120],
        str(meta.get("mime") or "application/octet-stream")[:120],
        str(meta.get("kind") or "file")[:16],
        int(meta.get("size_bytes") or 0),
    )
    return _jsonable(dict(row))


async def get_ticket_attachment(att_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """
        SELECT ta.*, t.id AS ticket_id, t.telegram_id
        FROM ticket_attachments ta
        JOIN ticket_messages tm ON tm.id = ta.message_id
        JOIN tickets t ON t.id = tm.ticket_id
        WHERE ta.id = $1
        """,
        int(att_id),
    )
    return _jsonable(dict(row)) if row else None


async def set_ticket_status(ticket_id: int, status: str) -> None:
    st = str(status or "open")
    if st not in {"open", "pending", "closed"}:
        st = "open"
    closed_sql = "timezone('utc', now())" if st == "closed" else "NULL"
    await _pool_req().execute(
        f"""
        UPDATE tickets
        SET status = $2, closed_at = {closed_sql}
        WHERE id = $1
        """,
        int(ticket_id),
        st,
    )


async def get_ticket(ticket_id: int) -> dict | None:
    row = await _pool_req().fetchrow("SELECT * FROM tickets WHERE id = $1", int(ticket_id))
    return _jsonable(dict(row)) if row else None


async def list_ticket_messages(ticket_id: int) -> list[dict]:
    pool = _pool_req()
    rows = await pool.fetch(
        """
        SELECT * FROM ticket_messages
        WHERE ticket_id = $1
        ORDER BY id ASC
        """,
        int(ticket_id),
    )
    messages = [_jsonable(dict(r)) for r in rows]
    if not messages:
        return messages
    atts = await pool.fetch(
        """
        SELECT * FROM ticket_attachments
        WHERE message_id = ANY($1::bigint[])
        ORDER BY id ASC
        """,
        [int(m["id"]) for m in messages],
    )
    by_msg: dict[int, list[dict]] = {}
    for row in atts:
        item = _jsonable(dict(row))
        by_msg.setdefault(int(row["message_id"]), []).append(item)
    for msg in messages:
        msg["attachments"] = by_msg.get(int(msg["id"]), [])
    return messages


async def user_list_tickets(telegram_id: int, limit: int = 20) -> list[dict]:
    rows = await _pool_req().fetch(
        f"""
        SELECT t.*,
            (
                SELECT {_TICKET_LAST_BODY}
                FROM ticket_messages tm
                WHERE tm.ticket_id = t.id
                ORDER BY tm.id DESC LIMIT 1
            ) AS last_body
        FROM tickets t
        WHERE t.telegram_id = $1
          AND NOT ({_old_closed_ticket('t')})
        ORDER BY t.last_message_at DESC, t.id DESC
        LIMIT $2
        """,
        int(telegram_id),
        int(limit),
    )
    return [_jsonable(dict(r)) for r in rows]


async def mark_ticket_seen(ticket_id: int) -> None:
    await _pool_req().execute("UPDATE tickets SET admin_seen_at = timezone('utc', now()) WHERE id = $1", int(ticket_id))


async def support_reply_seconds(days: int = 14) -> tuple[float | None, int]:
    """Median time from a client's message to support's answer over recent dialogs, and how many answers it is based on."""
    row = await _pool_req().fetchrow(
        """
        WITH m AS (
            SELECT author, created_at,
                   LAG(author) OVER w AS prev_author, LAG(created_at) OVER w AS prev_at
            FROM ticket_messages
            WHERE created_at > timezone('utc', now()) - make_interval(days => $1)
            WINDOW w AS (PARTITION BY ticket_id ORDER BY id)
        )
        SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM created_at - prev_at))::float AS median,
               COUNT(*)::int AS n
        FROM m WHERE author = 'admin' AND prev_author = 'user'
        """,
        int(days),
    )
    return (row["median"] if row else None), int(row["n"] or 0) if row else 0


async def admin_ticket_counts() -> dict:
    """How many dialogs wait for an answer, for the inbox tabs."""
    row = await _pool_req().fetchrow(
        f"""SELECT COUNT(*) FILTER (WHERE status = 'open')::int AS open,
                   COUNT(*) FILTER (WHERE status = 'pending')::int AS pending
            FROM tickets WHERE NOT ({_old_closed_ticket()})"""
    )
    return dict(row) if row else {"open": 0, "pending": 0}


async def admin_ticket_history(telegram_id: int) -> dict:
    """The client's dialogs with support: how many and the average rating."""
    row = await _pool_req().fetchrow(
        "SELECT COUNT(*)::int AS total, AVG(support_rating)::float AS rating FROM tickets WHERE telegram_id = $1",
        int(telegram_id),
    )
    return {"total": int(row["total"] or 0), "rating": round(float(row["rating"]), 1) if row and row["rating"] else None}


async def admin_list_tickets(
    query: str,
    limit: int,
    offset: int,
    extra: dict | None = None,
) -> tuple[list[dict], int]:
    pool = _pool_req()
    extra = extra or {}
    clauses: list[str] = [f"NOT ({_old_closed_ticket()})"]
    args: list = []
    status = str(extra.get("status") or "").strip()
    if status in {"open", "pending", "closed"}:
        args.append(status)
        clauses.append(f"status = ${len(args)}")
    q = (query or "").strip()
    if q:
        args.append(f"%{q}%")
        n = len(args)
        clauses.append(
            f"""(
            COALESCE(username, '') ILIKE ${n}
            OR COALESCE(first_name, '') ILIKE ${n}
            OR telegram_id::text LIKE ${n}
            OR id::text LIKE ${n}
            OR EXISTS (SELECT 1 FROM ticket_messages sm WHERE sm.ticket_id = t.id AND sm.body ILIKE ${n})
            )"""
        )
    from_d = str(extra.get("from") or "").strip()
    to_d = str(extra.get("to") or "").strip()
    if from_d:
        args.append(from_d)
        clauses.append(f"last_message_at >= ${len(args)}::date")
    if to_d:
        args.append(to_d)
        clauses.append(f"last_message_at < (${len(args)}::date + INTERVAL '1 day')")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = await pool.fetchval(f"SELECT COUNT(*)::int FROM tickets t {where}", *args)
    n = len(args)
    rows = await pool.fetch(
        f"""
        SELECT t.*,
            (
                SELECT {_TICKET_LAST_BODY}
                FROM ticket_messages tm
                WHERE tm.ticket_id = t.id
                ORDER BY tm.id DESC LIMIT 1
            ) AS last_body,
            (SELECT tm.author FROM ticket_messages tm WHERE tm.ticket_id = t.id ORDER BY tm.id DESC LIMIT 1) AS last_author,
            -- A picture in the last message, shown as a thumbnail in the inbox.
            (
                SELECT ta.id FROM ticket_attachments ta
                WHERE ta.message_id = (SELECT MAX(lm.id) FROM ticket_messages lm WHERE lm.ticket_id = t.id)
                  AND (ta.kind = 'photo' OR COALESCE(ta.mime, '') LIKE 'image/%')
                ORDER BY ta.id LIMIT 1
            ) AS last_photo_id,
            -- Client messages since the last answer.
            (
                SELECT COUNT(*)::int FROM ticket_messages um
                WHERE um.ticket_id = t.id AND um.author <> 'admin'
                  AND um.id > COALESCE((SELECT MAX(am.id) FROM ticket_messages am WHERE am.ticket_id = t.id AND am.author = 'admin'), 0)
            ) AS unread
        FROM tickets t
        {where}
        ORDER BY
            CASE t.status WHEN 'open' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
            t.last_message_at DESC, t.id DESC
        LIMIT ${n + 1} OFFSET ${n + 2}
        """,
        *args,
        limit,
        offset,
    )
    return [_jsonable(dict(r)) for r in rows], int(total or 0)


async def nudge_suppressed_ids(hours: int = 24) -> list[int]:
    """Persist cooldown across loop iterations and restarts; checkout has priority."""
    rows = await _pool_req().fetch(
        """SELECT u.telegram_id FROM users u
        WHERE u.bot_started_at IS NULL OR u.blocked_at IS NOT NULL OR u.bot_blocked_at IS NOT NULL
           OR u.checkout_started_at > NOW() - INTERVAL '20 minutes'
           OR EXISTS (SELECT 1 FROM message_log m WHERE m.telegram_id = u.telegram_id
               AND m.status = 'sent' AND (m.kind LIKE 'nudge_%' OR m.kind IN ('broadcast', 'low_balance'))
               AND m.created_at > NOW() - ($1 * INTERVAL '1 hour'))""", hours,
    )
    return [int(r['telegram_id']) for r in rows]


async def reward_referral_payment(invitee_id: int, payment_key: str, amount: int,
                                  *, enabled: bool, first_payment: bool, paid_at: datetime | None = None) -> dict | None:
    """Record paused payments too; credit each provider payment at most once."""
    if not payment_key or amount <= 0:
        return None
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            await conn.execute('SELECT pg_advisory_xact_lock(73619420)')
            invitee = await conn.fetchrow(
                "SELECT referred_by, referral_rewarded FROM users WHERE telegram_id=$1 FOR UPDATE", invitee_id)
            if not invitee:
                return None
            referrer_id = invitee['referred_by']
            inserted = await conn.fetchrow(
                """INSERT INTO referral_payment_rewards (payment_key, invitee_id, referrer_id, topup_rub, enabled)
                   VALUES ($1,$2,$3,$4,$5) ON CONFLICT (payment_key) DO NOTHING RETURNING payment_key""",
                payment_key, invitee_id, referrer_id, amount, enabled)
            if not inserted:
                return None
            if not enabled or not referrer_id or referrer_id == invitee_id:
                return None
            referrer = await conn.fetchrow(
                "SELECT referral_fraction FROM users WHERE telegram_id=$1 FOR UPDATE", referrer_id)
            if not referrer:
                return None
            percent, fraction = 0, int(referrer['referral_fraction'] or 0)  # Preserve historical remainder; no new percentage rewards.
            bonus = 50 if first_payment and not invitee['referral_rewarded'] else 0
            reward = bonus + percent
            after = await conn.fetchval(
                """UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2,
                   referral_earned=COALESCE(referral_earned,0)+$2, referral_fraction=$3,
                   low_balance_notified_at=CASE WHEN $2 > 0 THEN NULL ELSE low_balance_notified_at END
                   WHERE telegram_id=$1 RETURNING balance_rub""", referrer_id, reward, fraction)
            if bonus:
                await conn.execute("UPDATE users SET referral_rewarded=TRUE WHERE telegram_id=$1", invitee_id)
            await conn.execute("UPDATE referral_payment_rewards SET reward_rub=$2 WHERE payment_key=$1", payment_key,reward)
            if reward:
                await conn.execute(
                    """INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                       VALUES ($1,'referral','payment',$2,$3,$4)""", referrer_id,reward,after,
                    f"Друг {invitee_id}: бонус за первую оплату {bonus} ₽; {payment_key}")
            return {'referrer_id':referrer_id,'amount':reward,'bonus':bonus,'percent':percent}


async def nudge_delivery_allowed(telegram_id: int, kind: str) -> bool:
    """Respect notification settings and retry limits, including direct sender calls."""
    if not await notification_allowed(telegram_id, kind):
        return False
    return bool(await _pool_req().fetchval(
        """SELECT COUNT(*) < 3
            AND COALESCE(MAX(created_at + GREATEST(120,
                COALESCE((extra->>'retry_after')::int, 120)) * INTERVAL '1 second') <= NOW(), TRUE)
            AND NOT COALESCE(BOOL_OR(COALESCE((extra->>'permanent')::boolean, FALSE)), FALSE)
        FROM message_log WHERE telegram_id=$1 AND kind=$2 AND status='failed'
          AND created_at > NOW() - INTERVAL '24 hours'""", telegram_id, kind,
    ))


async def release_payment_nudge(telegram_id: int, token: str) -> None:
    await _pool_req().execute(
        """UPDATE users SET checkout_nudge_at=NULL, payment_nudge_at=NULL
        WHERE telegram_id=$1 AND checkout_token=$2""", telegram_id, token,
    )


async def nudge_retry_suppressed_ids() -> list[int]:
    """Exclude recipients before batching so failed chats cannot starve the queue."""
    rows = await _pool_req().fetch(
        """SELECT DISTINCT telegram_id FROM message_log
        WHERE status='failed' AND created_at > NOW() - INTERVAL '24 hours'
          AND (kind LIKE 'nudge_%' OR kind='first_device_thanks')
        GROUP BY telegram_id, kind
        HAVING COUNT(*) >= 3
            OR MAX(created_at + GREATEST(120, COALESCE((extra->>'retry_after')::int, 120))
                * INTERVAL '1 second') > NOW()
            OR BOOL_OR(COALESCE((extra->>'permanent')::boolean, FALSE))"""
    )
    return [int(row['telegram_id']) for row in rows if row['telegram_id'] is not None]


async def release_low_balance_notice(telegram_id: int) -> None:
    await _pool_req().execute("UPDATE users SET low_balance_notified_at=NULL WHERE telegram_id=$1", telegram_id)


async def create_reminder_delivery(telegram_id: int, kind: str, title: str, body: str, *, broadcast_id: int | None = None,
                                   step_id: str | None = None) -> str:
    token=secrets.token_urlsafe(18)
    await _pool_req().execute(
        "INSERT INTO reminder_deliveries (token,telegram_id,kind,title,body,broadcast_id,step_id) VALUES ($1,$2,$3,$4,$5,$6,$7)",
        token,telegram_id,kind,title,body,broadcast_id,(step_id or None) and str(step_id)[:40],
    )
    return token


async def finish_reminder_delivery(token: str, status: str, message_id: int | None) -> None:
    await _pool_req().execute(
        """UPDATE reminder_deliveries SET status=$2,message_id=$3,
        sent_at=CASE WHEN $2='sent' THEN NOW() ELSE NULL END WHERE token=$1""",token,status,message_id,
    )


async def record_reminder_click(telegram_id: int, *, token: str | None = None, message_id: int | None = None) -> None:
    await _pool_req().execute(
        """WITH clicked AS (
            UPDATE reminder_deliveries SET clicked_at=COALESCE(clicked_at,NOW()),
                cabinet_opened_at=CASE WHEN $2::text IS NOT NULL THEN COALESCE(cabinet_opened_at,NOW()) ELSE cabinet_opened_at END
            WHERE telegram_id=$1 AND status='sent'
              AND (($2::text IS NOT NULL AND token=$2) OR ($3::bigint IS NOT NULL AND message_id=$3))
              AND sent_at >= NOW() - INTERVAL '30 days' RETURNING token
        ) INSERT INTO reminder_clicks (token) SELECT token FROM clicked""",telegram_id,token,message_id,
    )


_REMINDER_CLICKS_SQL = """
WITH clicks AS (
    SELECT c.id,c.token,c.clicked_at,r.telegram_id FROM reminder_clicks c
    JOIN reminder_deliveries r ON r.token=c.token WHERE r.status='sent'
)
"""


async def track_reminder_connections() -> None:
    try:
        await _pool_req().execute(_REMINDER_CLICKS_SQL + """
        UPDATE reminder_deliveries SET connected_at=(
            SELECT MIN(d.last_online_at) FROM devices d JOIN clicks c ON c.telegram_id=d.telegram_id
            WHERE c.token=reminder_deliveries.token
              AND d.last_online_at >= c.clicked_at AND d.last_online_at <= c.clicked_at + INTERVAL '7 days'
              AND NOT EXISTS (SELECT 1 FROM clicks later WHERE later.telegram_id=c.telegram_id
                  AND (later.clicked_at > c.clicked_at OR (later.clicked_at=c.clicked_at AND later.id>c.id))
                  AND later.clicked_at <= d.last_online_at)
        ) WHERE status='sent' AND clicked_at IS NOT NULL AND connected_at IS NULL
            AND created_at >= NOW() - INTERVAL '38 days'""")

    except Exception:
        logging.getLogger("rm-shop.db").debug("Reminder connection tracking failed", exc_info=True)

_REMINDER_RESULTS_SQL = _REMINDER_CLICKS_SQL.rstrip() + """,
payments_seen AS (
    SELECT telegram_id, created_at AS paid_at FROM payments
    UNION ALL SELECT telegram_id, paid_at FROM pay_orders WHERE status='granted' AND paid_at IS NOT NULL
), results AS (
    SELECT r.*,
      EXISTS (SELECT 1 FROM payment_receipts p WHERE p.first_payment AND p.telegram_id=r.telegram_id AND EXISTS (SELECT 1 FROM clicks c
        WHERE c.token=r.token AND p.created_at BETWEEN c.clicked_at AND c.clicked_at+INTERVAL '7 days'
        AND NOT EXISTS (SELECT 1 FROM clicks later WHERE later.telegram_id=c.telegram_id
            AND (later.clicked_at>c.clicked_at OR (later.clicked_at=c.clicked_at AND later.id>c.id))
            AND later.clicked_at<=p.created_at))) AS first_paid_after,
      COALESCE((SELECT SUM(p.amount) FROM payment_receipts p WHERE p.telegram_id=r.telegram_id AND EXISTS (SELECT 1 FROM clicks c
        WHERE c.token=r.token AND p.created_at BETWEEN c.clicked_at AND c.clicked_at+INTERVAL '7 days'
        AND NOT EXISTS (SELECT 1 FROM clicks later WHERE later.telegram_id=c.telegram_id
            AND (later.clicked_at>c.clicked_at OR (later.clicked_at=c.clicked_at AND later.id>c.id))
            AND later.clicked_at<=p.created_at))),0) AS paid_rub,
      EXISTS (SELECT 1 FROM payments_seen p JOIN clicks c ON c.telegram_id=p.telegram_id
        WHERE c.token=r.token AND p.paid_at >= c.clicked_at AND p.paid_at <= c.clicked_at + INTERVAL '7 days'
        AND NOT EXISTS (SELECT 1 FROM clicks later WHERE later.telegram_id=c.telegram_id
            AND (later.clicked_at > c.clicked_at OR (later.clicked_at=c.clicked_at AND later.id>c.id))
            AND later.clicked_at <= p.paid_at)) AS paid_after
    FROM reminder_deliveries r WHERE r.created_at >= NOW() - INTERVAL '30 days'
)
"""


async def admin_reminder_results() -> dict:
    pool=_pool_req()
    grouped=await pool.fetch(_REMINDER_RESULTS_SQL + """
        SELECT kind, COUNT(*) FILTER (WHERE status='sent')::int AS sent,
          COUNT(*) FILTER (WHERE status='failed')::int AS failed,
          COUNT(DISTINCT telegram_id) FILTER (WHERE status='sent')::int AS recipients,
          COUNT(DISTINCT telegram_id) FILTER (WHERE status='sent' AND clicked_at IS NOT NULL)::int AS clicked,
          COUNT(DISTINCT telegram_id) FILTER (WHERE connected_at IS NOT NULL)::int AS connected,
          COUNT(DISTINCT telegram_id) FILTER (WHERE paid_after)::int AS paid,
          COUNT(DISTINCT telegram_id) FILTER (WHERE status='sent' AND cabinet_opened_at IS NOT NULL)::int AS opened,
          COUNT(DISTINCT telegram_id) FILTER (WHERE status='sent' AND device_added_at IS NOT NULL)::int AS devices,
          COUNT(DISTINCT telegram_id) FILTER (WHERE first_paid_after)::int AS first_paid,
          COALESCE(SUM(paid_rub),0)::bigint AS paid_rub
        FROM results GROUP BY kind ORDER BY sent DESC,kind""")
    recent=await pool.fetch(_REMINDER_RESULTS_SQL + """
        SELECT telegram_id,kind,title,body,created_at,status,clicked_at,connected_at,paid_after
        FROM results ORDER BY created_at DESC LIMIT 30""")
    return {"groups":[dict(row) for row in grouped],"recent":[_jsonable(dict(row)) for row in recent]}


BALANCE_WARN_EARLY_DAYS = 3


async def rearm_balance_warnings(day_price: int) -> None:
    """A balance that grew back past a warning threshold (payment, bonus, admin credit) gets that warning again."""
    await _pool_req().execute("""UPDATE users AS u SET
            trial_end_nudge_at = CASE WHEN COALESCE(u.balance_rub,0) > $1 * 2 * n.c THEN NULL ELSE u.trial_end_nudge_at END,
            balance_warn3_at = CASE WHEN COALESCE(u.balance_rub,0) > $1 * $2 * n.c THEN NULL ELSE u.balance_warn3_at END
        FROM (SELECT d.telegram_id, GREATEST(COUNT(*),1) AS c FROM devices d
              WHERE COALESCE(d.kind,'')<>'router' GROUP BY d.telegram_id) n
        WHERE n.telegram_id=u.telegram_id
          AND (u.trial_end_nudge_at IS NOT NULL OR u.balance_warn3_at IS NOT NULL)
          AND COALESCE(u.balance_rub,0) > $1 * n.c""", max(1, int(day_price)), BALANCE_WARN_EARLY_DAYS)


async def claim_balance_ending_notice(telegram_id: int, day_price: int, *, stage: int = 1) -> bool:
    """Reserve one balance warning: stage 1 when less than a day is left, stage 3 three days ahead (paid before)."""
    if stage == 3:
        row = await _pool_req().fetchrow("""UPDATE users AS u SET balance_warn3_at=NOW()
            WHERE telegram_id=$1 AND balance_warn3_at IS NULL AND trial_end_nudge_at IS NULL
              AND COALESCE(has_paid_topup,FALSE)
              AND bot_started_at IS NOT NULL AND first_online_at IS NOT NULL
              AND bot_blocked_at IS NULL AND blocked_at IS NULL AND billing_paused_at IS NULL
              AND EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id=u.telegram_id AND COALESCE(d.kind,'')<>'router')
              AND balance_rub > $2 * (SELECT COUNT(*) FROM devices d
                  WHERE d.telegram_id=u.telegram_id AND COALESCE(d.kind,'')<>'router')
              AND balance_rub <= $2 * $3 * (SELECT COUNT(*) FROM devices d
                  WHERE d.telegram_id=u.telegram_id AND COALESCE(d.kind,'')<>'router')
              AND NOT EXISTS (SELECT 1 FROM message_log m WHERE m.telegram_id=u.telegram_id
                  AND m.kind='nudge_trial_end' AND m.status='sent' AND m.created_at>NOW()-INTERVAL '24 hours')
            RETURNING telegram_id""", telegram_id, max(1, day_price), BALANCE_WARN_EARLY_DAYS)
        return row is not None
    row = await _pool_req().fetchrow("""UPDATE users AS u SET trial_end_nudge_at=NOW()
        WHERE telegram_id=$1 AND trial_end_nudge_at IS NULL
          AND bot_started_at IS NOT NULL AND first_online_at IS NOT NULL
          AND bot_blocked_at IS NULL AND blocked_at IS NULL AND billing_paused_at IS NULL
          AND COALESCE(balance_rub,0)>0
          AND EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id=u.telegram_id AND COALESCE(d.kind,'')<>'router')
          AND balance_rub <= $2 * 2 * (SELECT COUNT(*) FROM devices d
              WHERE d.telegram_id=u.telegram_id AND COALESCE(d.kind,'')<>'router')
          AND NOT EXISTS (SELECT 1 FROM message_log m WHERE m.telegram_id=u.telegram_id
              AND m.kind='nudge_trial_end' AND m.status='sent' AND m.created_at>NOW()-INTERVAL '24 hours')
        RETURNING telegram_id""", telegram_id,max(1,day_price))
    return row is not None


async def release_balance_ending_notice(telegram_id: int, *, stage: int = 1) -> None:
    column = "balance_warn3_at" if stage == 3 else "trial_end_nudge_at"
    await _pool_req().execute(f'UPDATE users SET {column}=NULL WHERE telegram_id=$1', telegram_id)


async def complete_welcome_support(telegram_id: int) -> None:
    await _pool_req().execute('UPDATE users SET welcome_support_pending=FALSE WHERE telegram_id=$1',telegram_id)


async def create_broadcast_run(title: str, body: str, template: str, scope: str, spec: dict | None = None) -> int:
    return int(await _pool_req().fetchval(
        'INSERT INTO broadcast_runs(title,body,template,scope,spec) VALUES ($1,$2,$3,$4,$5::jsonb) RETURNING id',
        title, body, template, scope, json.dumps(spec or {}, ensure_ascii=False),
    ))


async def update_broadcast_run(run_id: int, job: dict, *, finished: bool = False) -> None:
    await _pool_req().execute('''UPDATE broadcast_runs SET total=$2,sent=$3,failed=$4,error=$5,skipped=$7,
        finished_at=CASE WHEN $6 THEN NOW() ELSE finished_at END WHERE id=$1''',
        run_id, int(job.get('total') or 0), int(job.get('sent') or 0), int(job.get('failed') or 0), job.get('error'), finished, int(job.get('skipped') or 0))


_BROADCAST_PAYMENTS_SQL = _REMINDER_CLICKS_SQL.rstrip() + ''', payment_events AS (
    SELECT 'rub' AS currency, plan_code, telegram_id, paid_at, 0::bigint AS stars
    FROM pay_orders WHERE status='granted' AND paid_at IS NOT NULL
    UNION ALL SELECT 'stars', plan_code, telegram_id, created_at, stars FROM payments
), attributed AS (
    SELECT p.*, r.broadcast_id FROM payment_events p
    JOIN reminder_deliveries r ON r.token=(
        SELECT c.token FROM clicks c WHERE c.telegram_id=p.telegram_id
          AND c.clicked_at <= p.paid_at AND c.clicked_at >= p.paid_at - INTERVAL '7 days'
        ORDER BY c.clicked_at DESC,c.id DESC LIMIT 1
    )
    WHERE r.broadcast_id=ANY($1::bigint[])
)
'''


async def admin_broadcast_results(page: int = 1) -> dict:
    pool = _pool_req()
    total = int(await pool.fetchval('SELECT COUNT(*) FROM broadcast_runs') or 0)
    rows = await pool.fetch('''SELECT b.*,
        COUNT(r.token) FILTER (WHERE r.status='sent')::int AS tracked,
        COUNT(DISTINCT r.telegram_id) FILTER (WHERE r.status='sent' AND r.clicked_at IS NOT NULL)::int AS clicked,
        COUNT(DISTINCT r.telegram_id) FILTER (WHERE r.connected_at IS NOT NULL)::int AS connected
        FROM (SELECT * FROM broadcast_runs ORDER BY id DESC LIMIT 20 OFFSET $1) b
        LEFT JOIN reminder_deliveries r ON r.broadcast_id=b.id
        GROUP BY b.id,b.title,b.body,b.template,b.scope,b.created_at,b.finished_at,b.total,b.sent,b.failed,b.error,b.skipped,b.spec
        ORDER BY b.id DESC''', (page - 1) * 20)
    items = {r['id']: dict(r, payers=0, payments=0, rub=0, stars=0, browser_logins=0) for r in rows}
    if items:
        amounts = await pool.fetch(_BROADCAST_PAYMENTS_SQL + '''
            SELECT broadcast_id,currency,plan_code,COUNT(*)::int AS n,COALESCE(SUM(stars),0)::bigint AS stars
            FROM attributed GROUP BY broadcast_id,currency,plan_code''', list(items))
        payers = await pool.fetch(_BROADCAST_PAYMENTS_SQL + '''
            SELECT broadcast_id,COUNT(DISTINCT telegram_id)::int AS n FROM attributed GROUP BY broadcast_id''', list(items))
        settings = get_settings()
        for row in amounts:
            item = items[row['broadcast_id']]
            item['payments'] += row['n']
            if row['currency'] == 'rub':
                item['rub'] += settings.topup_rub_for_code(row['plan_code']) * row['n']
            else:
                item['stars'] += int(row['stars'])
        for row in payers:
            items[row['broadcast_id']]['payers'] = row['n']
        # Logged in to the cabinet in a browser within 3 days after the broadcast (the «кабинет в браузере» goal).
        browser = await pool.fetch('''SELECT r.broadcast_id, COUNT(DISTINCT r.telegram_id)::int AS n
            FROM reminder_deliveries r JOIN broadcast_runs b ON b.id = r.broadcast_id
            WHERE r.broadcast_id = ANY($1::bigint[]) AND r.status = 'sent'
              AND EXISTS (SELECT 1 FROM cabinet_tokens t WHERE t.telegram_id = r.telegram_id
                  AND t.created_at >= b.created_at AND t.created_at < b.created_at + INTERVAL '3 days')
            GROUP BY r.broadcast_id''', list(items))
        for row in browser:
            items[row['broadcast_id']]['browser_logins'] = row['n']
    return {'items': [_jsonable(item) for item in items.values()], 'total': total, 'page': page, 'limit': 20}


async def has_funded_access(telegram_id: int) -> bool:
    condition = _ACCESS_EXHAUSTED.replace("{price}", "$2::int")
    return bool(await _pool_req().fetchval(
        f"SELECT NOT {condition} FROM users u WHERE u.telegram_id=$1",
        telegram_id, max(1, get_settings().vpn_day_price_rub)))


BROADCAST_GAP_DAYS = 7


async def got_broadcast_recently(telegram_id: int, run_id: int | None = None) -> bool:
    """A broadcast already reached this person in the last week (another run than this one)."""
    return bool(await _pool_req().fetchval(
        """SELECT EXISTS (SELECT 1 FROM message_log WHERE telegram_id=$1 AND kind='broadcast' AND status='sent'
             AND created_at > NOW() - ($2::int * INTERVAL '1 day')
             AND (extra->>'broadcast_id') IS DISTINCT FROM $3::text)""",
        int(telegram_id), BROADCAST_GAP_DAYS, str(run_id) if run_id else None))


async def record_onboarding_event(telegram_id: int, stage: str) -> None:
    if stage not in {'welcome_continue','channel_passed','cabinet','gift_view','wizard_1','wizard_2','wizard_3','wizard_4',
                     'connect_open','connect_found','connect_none','connect_store','connect_copy'}:
        raise ValueError('Unknown onboarding stage')
    try:
        await _pool_req().execute('''INSERT INTO onboarding_events(telegram_id,stage)
            SELECT telegram_id,$2 FROM users WHERE telegram_id=$1
            ON CONFLICT (telegram_id,stage) DO NOTHING''', telegram_id, stage)
    except Exception:
        logging.getLogger(__name__).debug('Onboarding event unavailable', exc_info=True)


async def admin_onboarding_steps() -> dict:
    rows = await _pool_req().fetch('''WITH cohort AS (
        SELECT * FROM users WHERE bot_started_at >= GREATEST(NOW() - INTERVAL '30 days', (SELECT started_at FROM onboarding_tracking_epoch WHERE singleton))
    ) SELECT e.stage,COUNT(*)::int AS users FROM onboarding_events e
      JOIN cohort u ON u.telegram_id=e.telegram_id GROUP BY e.stage''')
    summary = await _pool_req().fetchrow('''SELECT COUNT(*)::int AS started,
        COUNT(*) FILTER (WHERE trial_used)::int AS gift_claimed,
        COUNT(*) FILTER (WHERE first_online_at IS NOT NULL)::int AS connected,
        percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM first_online_at-bot_started_at)/60)
          FILTER (WHERE first_online_at >= bot_started_at) AS median_minutes
        FROM users WHERE bot_started_at >= GREATEST(NOW() - INTERVAL '30 days', (SELECT started_at FROM onboarding_tracking_epoch WHERE singleton)) ''')
    return {'stages':{r['stage']:r['users'] for r in rows}, **dict(summary or {})}


_COHORT_OUTCOMES_SQL = """
WITH first_payments AS (
    SELECT telegram_id, MIN(paid_at) AS first_paid_at FROM (
        SELECT telegram_id, created_at AS paid_at FROM payments
        UNION ALL
        SELECT telegram_id, paid_at FROM pay_orders WHERE status='granted' AND paid_at IS NOT NULL
    ) p GROUP BY telegram_id
), periods AS (
    SELECT 'before' AS period, $1::timestamptz - INTERVAL '28 days' AS starts, $1::timestamptz AS ends
    UNION ALL SELECT 'after', $1::timestamptz, LEAST($1::timestamptz + INTERVAL '28 days', $2::timestamptz)
)
SELECT p.period,p.starts,p.ends,COUNT(u.telegram_id)::int AS users,
    COUNT(u.telegram_id) FILTER (WHERE u.bot_started_at <= $2 - INTERVAL '24 hours')::int AS online_mature,
    COUNT(u.telegram_id) FILTER (WHERE u.bot_started_at <= $2 - INTERVAL '24 hours'
        AND u.first_online_at >= u.bot_started_at AND u.first_online_at <= u.bot_started_at + INTERVAL '24 hours')::int AS online_success,
    COUNT(u.telegram_id) FILTER (WHERE u.bot_started_at <= $2 - INTERVAL '7 days')::int AS paid_mature,
    COUNT(u.telegram_id) FILTER (WHERE u.bot_started_at <= $2 - INTERVAL '7 days'
        AND f.first_paid_at >= u.bot_started_at AND f.first_paid_at <= u.bot_started_at + INTERVAL '7 days')::int AS paid_success
FROM periods p LEFT JOIN users u ON u.bot_started_at >= p.starts AND u.bot_started_at < p.ends
    AND u.bot_started_at < $2
LEFT JOIN first_payments f ON f.telegram_id=u.telegram_id
GROUP BY p.period,p.starts,p.ends ORDER BY p.period DESC
"""


async def admin_cohort_outcomes() -> dict:
    pool = _pool_req()
    epoch = await pool.fetchval('SELECT started_at FROM onboarding_tracking_epoch WHERE singleton')
    if not epoch:
        return {'items': [], 'started_at': None}
    rows = await pool.fetch(_COHORT_OUTCOMES_SQL, epoch, _utc_now())
    items = []
    for row in rows:
        item = dict(row)
        for metric in ('online', 'paid'):
            mature = int(item[metric + '_mature'])
            item[metric + '_pending'] = int(item['users']) - mature
            item[metric + '_rate'] = round(item[metric + '_success'] * 100 / mature, 1) if mature else None
        items.append(_jsonable(item))
    return {'items': items, 'started_at': epoch.isoformat()}


async def remember_legal_message(telegram_id: int, message_id: int, body: str, markup: str | None) -> None:
    await _pool_req().execute(
        """INSERT INTO pending_legal_messages (telegram_id, message_id, body, markup)
           VALUES ($1, $2, $3, $4) ON CONFLICT (telegram_id, message_id)
           DO UPDATE SET body = EXCLUDED.body, markup = EXCLUDED.markup""",
        telegram_id, message_id, body, markup,
    )


async def pending_legal_messages(telegram_id: int) -> list[dict]:
    return [dict(row) for row in await _pool_req().fetch(
        "SELECT message_id, body, markup FROM pending_legal_messages WHERE telegram_id = $1", telegram_id,
    )]


async def forget_legal_message(telegram_id: int, message_id: int) -> None:
    await _pool_req().execute(
        "DELETE FROM pending_legal_messages WHERE telegram_id = $1 AND message_id = $2", telegram_id, message_id,
    )


async def close_user_ticket(telegram_id: int, ticket_id: int) -> dict | None:
    row = await _pool_req().fetchrow(
        """UPDATE tickets SET status = 'closed', closed_at = timezone('utc', now())
           WHERE id = $1 AND telegram_id = $2 AND status <> 'closed' RETURNING *""",
        ticket_id, telegram_id,
    )
    return _jsonable(dict(row)) if row else None


async def rate_user_ticket(telegram_id: int, ticket_id: int, rating: int) -> dict | None:
    if type(rating) is not int or not 1 <= rating <= 5:
        raise ValueError("Выберите оценку от 1 до 5")
    row = await _pool_req().fetchrow(
        """UPDATE tickets SET support_rating = $3, rated_at = timezone('utc', now())
           WHERE id = $1 AND telegram_id = $2 AND status = 'closed'
             AND support_rating IS NULL RETURNING *""", ticket_id, telegram_id, rating,
    )
    return _jsonable(dict(row)) if row else None


async def notification_allowed(telegram_id: int, kind: str) -> bool:
    optional = (kind.startswith('nudge_') and kind != 'nudge_trial_end') or kind in {'broadcast', 'first_device_thanks'}
    if not optional:
        return True
    return not bool(await _pool_req().fetchval(
        "SELECT quiet_notifications FROM users WHERE telegram_id=$1", telegram_id))


async def quiet_notification_ids() -> list[int]:
    rows = await _pool_req().fetch("SELECT telegram_id FROM users WHERE quiet_notifications = TRUE")
    return [int(row['telegram_id']) for row in rows]


async def set_quiet_notifications(telegram_id: int, quiet: bool) -> bool:
    row = await _pool_req().fetchrow(
        """UPDATE users SET quiet_notifications=$2 WHERE telegram_id=$1
           AND COALESCE(has_paid_topup,FALSE) = TRUE RETURNING telegram_id""", telegram_id, quiet)
    return row is not None


async def credit_payment_once(telegram_id: int, plan_code: str, payment_key: str,
                              amount: int, router_days: int = 0, stars: int = 0) -> dict | None:
    """Atomic receipt, credit, accounting and provider state, serialized per customer."""
    if not payment_key or amount < 0 or (not router_days and amount < 1):
        raise ValueError('Invalid payment')
    settings = get_settings()
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            local = await conn.fetchrow('SELECT * FROM users WHERE telegram_id=$1 FOR UPDATE', telegram_id)
            if not local:
                raise ValueError('Unknown payment user')
            if await conn.fetchval('SELECT 1 FROM payment_receipts WHERE payment_key=$1', payment_key):
                return None
            provider, provider_id = payment_key.split(':', 1)
            if provider == 'order':
                order = await conn.fetchrow('SELECT * FROM pay_orders WHERE order_id=$1 FOR UPDATE', provider_id)
                if not order or order['telegram_id'] != telegram_id or order['plan_code'] != plan_code:
                    raise ValueError('Payment order mismatch')
                if order['status'] == 'granted':
                    return None  # Historical payments predate receipts.
            elif provider == 'stars':
                # Existing historic Stars receipts must never be credited again.
                inserted = await conn.fetchval('''INSERT INTO payments
                    (telegram_id,plan_code,stars,telegram_payment_id) VALUES ($1,$2,$3,$4)
                    ON CONFLICT (telegram_payment_id) DO NOTHING RETURNING id''',
                    telegram_id, plan_code, stars, provider_id)
                if not inserted:
                    return None
            elif provider == 'ton':
                order = await conn.fetchrow('SELECT * FROM ton_orders WHERE order_id=$1 FOR UPDATE', provider_id)
                if not order or order['telegram_id'] != telegram_id:
                    raise ValueError('Payment order mismatch')
                if order['status'] == 'paid':
                    return None
            else:
                raise ValueError('Unknown payment provider')
            first_bonus = 0
            if not router_days:
                from app.first_bonus import bonus_for_payment
                first_bonus = bonus_for_payment(dict(local), amount)
            return_bonus = 0
            if not router_days and not first_bonus and local['has_paid_topup']:
                from app.return_bonus import for_payment as return_bonus_for
                return_bonus = await return_bonus_for(conn, telegram_id, amount)
            receipt = await conn.fetchrow('''INSERT INTO payment_receipts
                (payment_key,telegram_id,plan_code,amount,router_days,first_payment,referral_enabled,invitee_bonus,notice_status,first_bonus_rub,return_bonus_rub)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'pending',$9,$10) RETURNING *''',
                payment_key,telegram_id,plan_code,amount,router_days,not local['has_paid_topup'],
                settings.referral_program_enabled, max(0, settings.referral_invitee_reward_rub), first_bonus, return_bonus)
            if router_days:
                await conn.execute('''UPDATE users SET router_expire_at=
                    GREATEST(COALESCE(router_expire_at,NOW()),NOW())+($2::int * INTERVAL '1 day')
                    WHERE telegram_id=$1''', telegram_id,router_days)
                after = int(local['balance_rub'] or 0)
            else:
                after = await conn.fetchval('''UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2,
                    low_balance_notified_at=NULL WHERE telegram_id=$1 RETURNING balance_rub''',telegram_id,amount)
            await conn.execute('''UPDATE users SET has_paid_topup=TRUE,checkout_started_at=NULL,first_paid_at=COALESCE(first_paid_at,NOW()),
                trial_end_nudge_at=CASE WHEN COALESCE(balance_rub,0) > $2 * GREATEST(1,
                  (SELECT COUNT(*) FROM devices WHERE telegram_id=$1 AND COALESCE(kind,'') <> 'router'))
                  THEN NULL ELSE trial_end_nudge_at END WHERE telegram_id=$1''', telegram_id,max(1,settings.vpn_day_price_rub))
            await conn.execute('''INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                VALUES ($1,$2,'pay',$3,$4,$5)''',telegram_id,'router' if router_days else 'topup',amount,after,plan_code)
            if first_bonus:
                after = await conn.fetchval('''UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2
                    WHERE telegram_id=$1 RETURNING balance_rub''', telegram_id, first_bonus)
                await conn.execute('''INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                    VALUES ($1,'first_bonus','pay',$2,$3,'Бонус за первую оплату')''', telegram_id, first_bonus, after)
            if return_bonus:
                after = await conn.fetchval('''UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2
                    WHERE telegram_id=$1 RETURNING balance_rub''', telegram_id, return_bonus)
                await conn.execute('''INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                    VALUES ($1,'return_bonus','pay',$2,$3,'Бонус за возвращение')''', telegram_id, return_bonus, after)
            if provider == 'order':
                await conn.execute("UPDATE pay_orders SET status='granted',paid_at=NOW() WHERE order_id=$1", provider_id)
            elif provider == 'ton':
                await conn.execute("UPDATE ton_orders SET status='paid',paid_at=NOW(),credited_rub=$2 WHERE order_id=$1",
                                   provider_id, amount)
            return dict(receipt)


async def pending_payment_effects() -> list[dict]:
    return [dict(row) for row in await _pool_req().fetch('''SELECT * FROM payment_receipts
        WHERE effects_done_at IS NULL AND retry_at <= NOW() ORDER BY created_at LIMIT 50''')]


async def claim_payment_effects(payment_key: str) -> bool:
    return bool(await _pool_req().fetchval('''UPDATE payment_receipts SET retry_at=NOW()+INTERVAL '5 minutes'
        WHERE payment_key=$1 AND effects_done_at IS NULL AND retry_at <= NOW() RETURNING payment_key''',payment_key))


async def finish_payment_effects(payment_key: str) -> None:
    await _pool_req().execute('UPDATE payment_receipts SET effects_done_at=NOW() WHERE payment_key=$1', payment_key)


async def reward_referral_menu(invitee_id: int, amount: int) -> dict | None:
    """Pay the invited friend once, when they first reach the main menu. Whoever invited them is paid
    later, when the friend first connects VPN (claim_referral_connect_rewards)."""
    if amount < 1:
        return None
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            invitee = await conn.fetchrow(
                """UPDATE users SET referral_menu_bonus_at=NOW()
                   WHERE telegram_id=$1 AND referral_menu_bonus_at IS NULL
                     AND referred_by IS NOT NULL AND referred_by <> telegram_id
                     AND referral_invitee_bonus_at IS NULL
                     AND created_at > NOW() - INTERVAL '1 day'
                     AND EXISTS (SELECT 1 FROM users r WHERE r.telegram_id=users.referred_by AND r.blocked_at IS NULL)
                   RETURNING referred_by, first_name""", invitee_id)
            if not invitee:
                return None
            # referral_invitee_bonus_at keeps the payment-time friend bonus from paying twice.
            friend_after = await conn.fetchval(
                """UPDATE users SET referral_invitee_bonus_at=NOW(),
                   balance_rub=COALESCE(balance_rub,0)+$2, low_balance_notified_at=NULL
                   WHERE telegram_id=$1 RETURNING balance_rub""", invitee_id, amount)
            await conn.execute(
                """INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                   VALUES ($1,'referral','invitee',$2,$3,'Бонус за приход по ссылке друга')""",
                invitee_id, amount, friend_after)
            return {'referrer_id': int(invitee['referred_by']), 'invitee_id': invitee_id, 'amount': amount,
                    'friend_name': invitee['first_name']}


async def claim_referral_connect_rewards(amount: int, limit: int = 50) -> list[dict]:
    """Pay whoever invited a friend once that friend first connects VPN. One payment per friend:
    referral_connect_bonus_at marks it, and referral_rewarded stops the first-payment bonus from paying again."""
    if amount < 1:
        return []
    out: list[dict] = []
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """UPDATE users u SET referral_connect_bonus_at=NOW(), referral_rewarded=TRUE
                   WHERE u.telegram_id IN (
                       SELECT i.telegram_id FROM users i JOIN users r ON r.telegram_id=i.referred_by
                       WHERE i.referral_connect_bonus_at IS NULL AND i.first_online_at IS NOT NULL
                         AND i.referred_by <> i.telegram_id AND NOT i.referral_rewarded
                         AND r.blocked_at IS NULL
                       ORDER BY i.first_online_at LIMIT $1 FOR UPDATE OF i SKIP LOCKED)
                   RETURNING u.telegram_id, u.referred_by, u.first_name""", limit)
            for row in rows:
                referrer_id = int(row['referred_by'])
                after = await conn.fetchval(
                    """UPDATE users SET balance_rub=COALESCE(balance_rub,0)+$2,
                       referral_earned=COALESCE(referral_earned,0)+$2, low_balance_notified_at=NULL
                       WHERE telegram_id=$1 RETURNING balance_rub""", referrer_id, amount)
                await conn.execute(
                    """INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                       VALUES ($1,'referral','connect',$2,$3,$4)""",
                    referrer_id, amount, after, f'Друг {row["telegram_id"]} подключил VPN')
                out.append({'referrer_id': referrer_id, 'invitee_id': int(row['telegram_id']),
                            'amount': amount, 'friend_name': row['first_name']})
    return out


async def credit_invitee_bonus_once(telegram_id: int, amount: int) -> int | None:
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            after = await conn.fetchval('''UPDATE users SET referral_invitee_bonus_at=NOW(),
                balance_rub=COALESCE(balance_rub,0)+$2,low_balance_notified_at=NULL
                WHERE telegram_id=$1 AND referred_by IS NOT NULL AND referral_invitee_bonus_at IS NULL
                AND has_paid_topup RETURNING balance_rub''',telegram_id,amount)
            if after is None:
                return None
            await conn.execute('''INSERT INTO billing_events (telegram_id,kind,source,amount,balance_after,note)
                VALUES ($1,'referral','invitee',$2,$3,'Бонус другу за первую оплату по ссылке')''',telegram_id,amount,after)
            return int(after)


async def queue_connection_complaint(conn, telegram_id: int) -> None:
    """Called with the user row locked; keep repeated complaints in one support ticket."""
    ticket_id = await conn.fetchval("SELECT id FROM tickets WHERE telegram_id=$1 AND status<>'closed' ORDER BY id DESC LIMIT 1", telegram_id)
    if ticket_id is None:
        ticket_id = await conn.fetchval("""INSERT INTO tickets (telegram_id,username,first_name,status)
            SELECT telegram_id,username,first_name,'open' FROM users WHERE telegram_id=$1
            ON CONFLICT DO NOTHING RETURNING id""", telegram_id)
        if ticket_id is None:
            ticket_id = await conn.fetchval("SELECT id FROM tickets WHERE telegram_id=$1 AND status<>'closed' LIMIT 1", telegram_id)
    await conn.execute("""INSERT INTO ticket_messages (ticket_id,author,body)
        SELECT $1,'user',$2 WHERE NOT EXISTS (
            SELECT 1 FROM ticket_messages WHERE ticket_id=$1 AND body=$2)""", ticket_id,
        'Нужна помощь с подключением: пользователь нажал «Не заработало». Подробности пока не указаны.')
    await conn.execute("UPDATE tickets SET status='open',last_message_at=NOW() WHERE id=$1", ticket_id)


def is_marketing_message(kind: str) -> bool:
    return kind == 'broadcast' or (
        kind.startswith('nudge_') and kind not in {'nudge_payment', 'nudge_trial_end'})


async def reserve_optional_message(telegram_id: int, kind: str, *, manual: bool = False) -> int | None:
    """One/day, three/week across automatic, manual and campaign senders.

    manual=True is a broadcast the admin sends by hand: it goes ahead of automatic reminders. Only another
    broadcast in the last 24 hours holds it back (no weekly cap); the automatic ones wait 24 hours after it.
    Open tickets, a marketing pause and a checkout in progress still hold it back.
    """
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow('SELECT * FROM users WHERE telegram_id=$1 FOR UPDATE', telegram_id)
            if not user or user['quiet_notifications'] or user['blocked_at'] or user['bot_blocked_at'] or not user['bot_started_at']:
                return None
            if manual:
                allowed = await conn.fetchval('''SELECT
                    NOT EXISTS (SELECT 1 FROM users WHERE telegram_id=$1 AND marketing_pause_until > NOW())
                    AND NOT EXISTS (SELECT 1 FROM tickets WHERE telegram_id=$1 AND status <> 'closed')
                    AND NOT EXISTS (SELECT 1 FROM users WHERE telegram_id=$1
                        AND checkout_started_at > NOW()-INTERVAL '20 minutes')
                    AND NOT EXISTS (SELECT 1 FROM optional_message_slots WHERE telegram_id=$1
                        AND sent_at IS NULL AND created_at > NOW()-INTERVAL '10 minutes')
                    AND NOT EXISTS (SELECT 1 FROM optional_message_slots WHERE telegram_id=$1
                        AND kind='broadcast' AND sent_at > NOW()-INTERVAL '24 hours')
                    AND NOT EXISTS (SELECT 1 FROM message_log WHERE telegram_id=$1 AND status='sent'
                        AND kind='broadcast' AND created_at > NOW()-INTERVAL '24 hours')''', telegram_id)
                if not allowed:
                    return None
                return await conn.fetchval('INSERT INTO optional_message_slots (telegram_id,kind) VALUES ($1,$2) RETURNING id', telegram_id, kind)
            if await conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM users u WHERE u.telegram_id=$1 AND {SLEEPER})", telegram_id):
                return None  # «Спящие»: the funnel is over for them
            allowed = await conn.fetchval('''SELECT
                NOT EXISTS (SELECT 1 FROM users WHERE telegram_id=$1 AND marketing_pause_until > NOW())
                AND
                NOT EXISTS (SELECT 1 FROM tickets WHERE telegram_id=$1 AND status <> 'closed')
                AND NOT EXISTS (SELECT 1 FROM users WHERE telegram_id=$1
                    AND checkout_started_at > NOW()-INTERVAL '20 minutes')
                AND NOT EXISTS (SELECT 1 FROM optional_message_slots WHERE telegram_id=$1
                    AND (sent_at > NOW()-INTERVAL '24 hours' OR (sent_at IS NULL AND created_at > NOW()-INTERVAL '10 minutes')))
                AND (SELECT COUNT(*) FROM optional_message_slots WHERE telegram_id=$1
                    AND sent_at > NOW()-INTERVAL '7 days') < 3
                AND NOT EXISTS (SELECT 1 FROM message_log WHERE telegram_id=$1 AND status='sent'
                    AND (kind LIKE 'nudge_%' OR kind IN ('broadcast','low_balance'))
                    AND created_at > NOW()-INTERVAL '24 hours')
                AND (SELECT COUNT(*) FROM message_log WHERE telegram_id=$1 AND status='sent'
                    AND (kind='broadcast' OR (kind LIKE 'nudge_%' AND kind NOT IN ('nudge_payment','nudge_trial_end')))
                    AND created_at > NOW()-INTERVAL '7 days') < 3''',telegram_id)
            if not allowed:
                return None
            return await conn.fetchval('INSERT INTO optional_message_slots (telegram_id,kind) VALUES ($1,$2) RETURNING id',telegram_id,kind)


async def finish_optional_message(slot: int, sent: bool) -> None:
    if sent:
        await _pool_req().execute('UPDATE optional_message_slots SET sent_at=NOW() WHERE id=$1',slot)
    else:
        await _pool_req().execute('DELETE FROM optional_message_slots WHERE id=$1 AND sent_at IS NULL',slot)


async def marketing_suppressed_ids() -> list[int]:
    """Filter before LIMIT so capped users cannot starve the next batch."""
    rows = await _pool_req().fetch('''SELECT u.telegram_id FROM users u WHERE
        u.quiet_notifications OR u.marketing_pause_until > NOW()
        OR EXISTS (SELECT 1 FROM tickets t WHERE t.telegram_id=u.telegram_id AND t.status <> 'closed')
        OR EXISTS (SELECT 1 FROM optional_message_slots s WHERE s.telegram_id=u.telegram_id
            AND (s.sent_at > NOW()-INTERVAL '24 hours' OR (s.sent_at IS NULL AND s.created_at > NOW()-INTERVAL '10 minutes')))
        OR (SELECT COUNT(*) FROM optional_message_slots s WHERE s.telegram_id=u.telegram_id AND s.sent_at > NOW()-INTERVAL '7 days') >= 3
        OR (SELECT COUNT(*) FROM message_log m WHERE m.telegram_id=u.telegram_id AND m.status='sent'
            AND (m.kind='broadcast' OR (m.kind LIKE 'nudge_%' AND m.kind NOT IN ('nudge_payment','nudge_trial_end')))
            AND m.created_at > NOW()-INTERVAL '7 days') >= 3''')
    return [int(row['telegram_id']) for row in rows]


async def backfill_balance_exhaustion() -> None:
    # A historical crossing after the latest positive balance is reliable evidence.
    # Without history we start observing now instead of inventing an old date.
    await _pool_req().execute('''UPDATE users u SET balance_exhausted_at=COALESCE(
        (SELECT MIN(e.created_at) FROM billing_events e WHERE e.telegram_id=u.telegram_id
            AND e.balance_after <= 0 AND e.created_at >= COALESCE(
                (SELECT MAX(p.created_at) FROM billing_events p WHERE p.telegram_id=u.telegram_id AND p.balance_after > 0),u.created_at)),
        NOW()) WHERE u.balance_rub <= 0 AND u.balance_exhausted_at IS NULL
        AND (u.trial_used OR u.has_paid_topup OR EXISTS (SELECT 1 FROM billing_events b
            WHERE b.telegram_id=u.telegram_id AND b.kind='charge' AND b.amount < 0))''')


async def admin_winback_statistics(days: int = 30, page: int = 1) -> dict:
    """Send-date cohorts; successful payments within seven days of activation."""
    if days not in (7, 30, 90, 365) or page < 1:
        raise ValueError('Invalid period or page')
    query = '''WITH offers AS (
        SELECT w.*,p.code,p.expires_at,u.first_name,u.username,
          CASE WHEN w.activated_at IS NOT NULL THEN 'activated'
               WHEN w.status='cancelled' OR p.archived_at IS NOT NULL THEN 'cancelled'
               WHEN w.status<>'sent' THEN 'pending'
               WHEN p.expires_at<=NOW() THEN 'expired' ELSE 'available' END AS state,
          COALESCE(pay.n,0)::int AS payments,COALESCE(pay.amount,0)::bigint AS paid_credit_rub,
          w.activated_at+INTERVAL '7 days'<=NOW() AS mature
        FROM winback_offers w JOIN promo_codes p ON p.id=w.promo_id
        JOIN users u ON u.telegram_id=w.telegram_id
        LEFT JOIN LATERAL (
          SELECT COUNT(*) AS n,SUM(r.amount) AS amount FROM payment_receipts r
          WHERE r.telegram_id=w.telegram_id AND r.created_at>=w.activated_at
            AND r.created_at<w.activated_at+INTERVAL '7 days'
        ) pay ON TRUE
        WHERE COALESCE(w.sent_at,w.created_at)>=
          (date_trunc('day',NOW() AT TIME ZONE 'Europe/Moscow')-($1-1)*INTERVAL '1 day') AT TIME ZONE 'Europe/Moscow'
    ) '''
    pool = _pool_req()
    summary = dict(await pool.fetchrow(query+'''SELECT COUNT(*)::int AS total,
      COUNT(*) FILTER(WHERE sent_at IS NOT NULL OR activated_at IS NOT NULL)::int AS sent,
      COUNT(DISTINCT telegram_id) FILTER(WHERE sent_at IS NOT NULL OR activated_at IS NOT NULL)::int AS recipients,
      COUNT(*) FILTER(WHERE activated_at IS NOT NULL)::int AS activated,
      COUNT(*) FILTER(WHERE connected_at IS NOT NULL)::int AS connected,
      COUNT(*) FILTER(WHERE payments>0)::int AS paid,
      COUNT(*) FILTER(WHERE mature)::int AS mature,
      COUNT(*) FILTER(WHERE activated_at IS NOT NULL AND NOT mature)::int AS observing,
      COUNT(*) FILTER(WHERE state='pending')::int AS pending,
      COUNT(*) FILTER(WHERE state='expired')::int AS expired,
      COUNT(*) FILTER(WHERE state='available')::int AS available,
      COALESCE(SUM(gift_rub) FILTER(WHERE activated_at IS NOT NULL),0)::bigint AS gift_rub,
      COALESCE(SUM(debt_repaid_rub),0)::bigint AS debt_rub,
      COUNT(*) FILTER(WHERE activated_at IS NOT NULL AND debt_repaid_rub IS NULL)::int AS unknown_debt,
      COALESCE(SUM(paid_credit_rub),0)::bigint AS paid_credit_rub
      FROM offers''',days))
    items = [dict(r) for r in await pool.fetch(query+'''SELECT * FROM offers
        ORDER BY COALESCE(sent_at,created_at) DESC,id DESC LIMIT 25 OFFSET $2''',days,(page-1)*25)]
    series = [dict(r) for r in await pool.fetch(query+'''SELECT
      to_char(COALESCE(sent_at,created_at) AT TIME ZONE 'Europe/Moscow','YYYY-MM-DD') AS day,
      COUNT(*) FILTER(WHERE sent_at IS NOT NULL OR activated_at IS NOT NULL)::int AS sent,
      COUNT(*) FILTER(WHERE activated_at IS NOT NULL)::int AS activated,
      COUNT(*) FILTER(WHERE connected_at IS NOT NULL)::int AS connected,
      COUNT(*) FILTER(WHERE payments>0)::int AS paid FROM offers GROUP BY 1 ORDER BY 1''',days)]
    for row in items:
        for key,value in row.items():
            if hasattr(value,'isoformat'):
                row[key]=value.isoformat()
    return {'summary':summary,'items':items,'series':series,'page':page,'total':summary['total']}


async def pending_payment_notices() -> list[dict]:
    return [dict(r) for r in await _pool_req().fetch("SELECT * FROM payment_receipts WHERE notice_status='pending' AND notice_retry_at<=NOW() ORDER BY created_at LIMIT 50")]


async def claim_payment_notice(key: str) -> bool:
    return bool(await _pool_req().fetchval("UPDATE payment_receipts SET notice_retry_at=NOW()+INTERVAL '5 minutes' WHERE payment_key=$1 AND notice_status='pending' AND notice_retry_at<=NOW() RETURNING payment_key",key))


async def finish_payment_notice(key: str, status: str, delay: int = 300) -> None:
    await _pool_req().execute("""UPDATE payment_receipts SET notice_status=$2,
        notice_sent_at=CASE WHEN $2='sent' THEN NOW() ELSE notice_sent_at END,
        notice_retry_at=NOW()+($3::int*INTERVAL '1 second') WHERE payment_key=$1""",key,status,delay)


async def reserve_setup_assistance(telegram_id: int) -> int | None:
    """Setup help: once per stage, at most two/day and one hour between messages."""
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            await conn.fetchval('SELECT telegram_id FROM users WHERE telegram_id=$1 FOR UPDATE',telegram_id)
            allowed = await conn.fetchval("""SELECT EXISTS (SELECT 1 FROM users u WHERE u.telegram_id=$1
                AND u.bot_started_at IS NOT NULL AND u.blocked_at IS NULL AND u.bot_blocked_at IS NULL
                AND NOT u.quiet_notifications AND u.billing_paused_at IS NULL
                AND (u.marketing_pause_until IS NULL OR u.marketing_pause_until<=NOW())
                AND (u.checkout_started_at IS NULL OR u.checkout_started_at<=NOW()-INTERVAL '20 minutes'))
                AND NOT EXISTS (SELECT 1 FROM tickets WHERE telegram_id=$1 AND status<>'closed')
                AND NOT EXISTS (SELECT 1 FROM optional_message_slots WHERE telegram_id=$1
                    AND (sent_at>NOW()-INTERVAL '1 hour' OR (sent_at IS NULL AND created_at>NOW()-INTERVAL '10 minutes')))
                AND NOT EXISTS (SELECT 1 FROM message_log WHERE telegram_id=$1 AND status='sent'
                    AND (kind LIKE 'nudge_%' OR kind IN ('broadcast','low_balance')) AND created_at>NOW()-INTERVAL '1 hour')
                AND (SELECT COUNT(*) FROM optional_message_slots WHERE telegram_id=$1 AND kind='nudge_setup_assist'
                    AND sent_at>NOW()-INTERVAL '24 hours')<2""",telegram_id)
            if not allowed:
                return None
            return await conn.fetchval("INSERT INTO optional_message_slots(telegram_id,kind) VALUES($1,'nudge_setup_assist') RETURNING id",telegram_id)


async def record_invitation_card_event(telegram_id: int, action: str) -> None:
    if action not in {'share','copy'}:
        raise ValueError('Unknown invitation action')
    await _pool_req().execute("""INSERT INTO invitation_card_events(telegram_id,action)
        SELECT telegram_id,$2 FROM users WHERE telegram_id=$1""", telegram_id, action)


async def invitation_card_statistics(days: int = 30) -> dict:
    if days not in {7,30,90,365}:
        raise ValueError('Invalid period')
    cutoff = "((NOW() AT TIME ZONE 'Europe/Moscow')::date - ($1::int - 1))::timestamp AT TIME ZONE 'Europe/Moscow'"
    row = await _pool_req().fetchrow(f"""SELECT COUNT(*)::int AS clicks,
        COUNT(DISTINCT telegram_id)::int AS users,
        COUNT(*) FILTER(WHERE action='share')::int AS share,
        COUNT(*) FILTER(WHERE action='copy')::int AS copy,
        COUNT(DISTINCT telegram_id) FILTER(WHERE action='share')::int AS share_users,
        COUNT(DISTINCT telegram_id) FILTER(WHERE action='copy')::int AS copy_users
        FROM invitation_card_events WHERE created_at >= {cutoff}""", days)
    return dict(row)


async def admin_journey_comparison():
    from app.funnel_journey_metrics import metrics
    return await metrics(_pool_req(), _utc_now())


async def store_device_ips(seen: dict[int, dict[str, datetime]]) -> int:
    """Upsert {panel user id: {ip: last seen}} into device_ips; each panel user is one device."""
    pids, ips, when = [], [], []
    for pid, items in seen.items():
        for ip, at in items.items():
            pids.append(int(pid))
            ips.append(str(ip))
            when.append(at.astimezone(timezone.utc).isoformat())
    if not pids:
        return 0
    await _pool_req().execute(
        """INSERT INTO device_ips (device_id, ip, last_seen)
           SELECT DISTINCT ON (d.id, x.ip) d.id, x.ip, x.seen::timestamptz
           FROM unnest($1::bigint[], $2::text[], $3::text[]) AS x(pid, ip, seen)
           JOIN devices d ON d.remnawave_id = x.pid
           ORDER BY d.id, x.ip, x.seen::timestamptz DESC
           ON CONFLICT (device_id, ip) DO UPDATE SET last_seen = GREATEST(device_ips.last_seen, EXCLUDED.last_seen)""",
        pids, ips, when)
    return len(pids)


SHARING_SUSTAIN_CHECKS = 3   # «at once» counts when it lasted this many 10-minute checks within a day


def _sharing_stats(simultaneous_param: str, extra: str = "") -> str:
    """CTE `st`: per device over the last 24 hours —
    now_ips   the most networks seen at once in one check,
    together  how many 10-minute checks had at least `simultaneous` networks at once,
    multi     how many checks had 2+ networks at once,
    day_ips   distinct networks, day_addrs distinct addresses (just for the card).
    A network is ip_net(): one phone on mobile data gets many IPs, but from its operator's few networks."""
    bucket = "floor(extract(epoch FROM at) / 600)"
    return f"""s AS (
               SELECT i.device_id, COUNT(DISTINCT ip_net(i.ip))::int AS day_ips, COUNT(*)::int AS day_addrs
               FROM device_ips i WHERE i.last_seen > NOW() - INTERVAL '24 hours' GROUP BY i.device_id),
           p AS (
               SELECT device_id, MAX(nets)::int AS peak,
                      COUNT(DISTINCT {bucket}) FILTER (WHERE nets >= {simultaneous_param})::int AS together,
                      COUNT(DISTINCT {bucket})::int AS multi
               FROM device_ip_peaks WHERE at > NOW() - INTERVAL '24 hours' GROUP BY device_id),
           st AS (
               SELECT s.device_id, COALESCE(p.peak, 1) AS now_ips, s.day_ips, s.day_addrs,
                      COALESCE(p.together, 0) AS together, COALESCE(p.multi, 0) AS multi{extra}
               FROM s LEFT JOIN p ON p.device_id = s.device_id)"""


def _sharing_hit(simultaneous_param: str, daily_param: str, *, strict: bool) -> str:
    """Many networks at once for a while, or many networks a day.
    strict (the block): the daily count also needs 2+ networks at once for a while — a phone that only moves
    between Wi-Fi and mobile data is never at two networks for long, so nobody is punished for travelling.
    Not strict (the warning): the daily count alone is enough, so a key used by turns in the day is still seen."""
    daily = f"st.day_ips >= {daily_param}"
    if strict:
        daily = f"({daily} AND st.multi >= {SHARING_SUSTAIN_CHECKS})"
    return f"(st.together >= {SHARING_SUSTAIN_CHECKS} OR {daily})"


async def record_ip_peaks(now_minutes: int = 10) -> int:
    """After a check: remember every device seen from 2+ networks within the last now_minutes."""
    return int(await _pool_req().fetchval(
        """WITH ins AS (
               INSERT INTO device_ip_peaks (device_id, at, nets)
               SELECT device_id, NOW(), COUNT(DISTINCT ip_net(ip))::int FROM device_ips
               WHERE last_seen > NOW() - make_interval(mins => $1::int)
               GROUP BY device_id HAVING COUNT(DISTINCT ip_net(ip)) >= 2
               ON CONFLICT DO NOTHING RETURNING 1)
           SELECT COUNT(*) FROM ins""", int(now_minutes)) or 0)


async def claim_sharing_alerts(simultaneous: int, daily: int, now_minutes: int = 10, repeat_days: int = 3,
                               limit: int = 20) -> list[dict]:
    """Devices over a threshold (see _sharing_hit) that were not reported within repeat_days (or whose count grew
    by half since the last report); marks them reported and returns who, which device and the counts."""
    rows = await _pool_req().fetch(
        f"""WITH {_sharing_stats("$1")},
           hit AS (
               SELECT st.* FROM st JOIN devices d ON d.id = st.device_id JOIN users u ON u.telegram_id = d.telegram_id
               WHERE {_sharing_hit("$1", "$2", strict=False)} AND u.blocked_at IS NULL
                 AND (d.sharing_alert_at IS NULL OR d.sharing_alert_at < NOW() - ($3::int * INTERVAL '1 day')
                      OR GREATEST(st.now_ips, st.day_ips) * 2 >= COALESCE(d.sharing_alert_ips, 0) * 3)
               ORDER BY st.together DESC, st.now_ips DESC, st.day_ips DESC LIMIT $4)
           UPDATE devices d SET sharing_alert_at = NOW(), sharing_alert_ips = GREATEST(hit.now_ips, hit.day_ips)
           FROM hit, users u
           WHERE d.id = hit.device_id AND u.telegram_id = d.telegram_id
           RETURNING d.id AS device_id, d.telegram_id, u.username, u.first_name, d.title, d.platform, d.client,
                     d.created_at, d.used_traffic_bytes, d.lifetime_traffic_bytes, hit.now_ips, hit.day_ips,
                     hit.day_addrs, hit.together""",
        int(simultaneous), int(daily), int(repeat_days), int(limit))
    return [dict(r) for r in rows]


async def device_ips_recent(device_id: int) -> list[dict]:
    rows = await _pool_req().fetch(
        """SELECT ip, last_seen FROM device_ips WHERE device_id=$1 AND last_seen > NOW() - INTERVAL '24 hours'
           ORDER BY last_seen DESC, ip""", int(device_id))
    return [dict(r) for r in rows]


async def sharing_offenders(simultaneous: int, daily: int, now_minutes: int = 10, limit: int = 20) -> list[dict]:
    """Not-yet-blocked people with a device over the block thresholds: one row each, their worst device."""
    rows = await _pool_req().fetch(
        f"""WITH {_sharing_stats("$1")}
           SELECT DISTINCT ON (d.telegram_id)
                  d.id AS device_id, d.telegram_id, u.username, u.first_name, d.title, d.platform, d.client,
                  d.created_at, d.used_traffic_bytes, d.lifetime_traffic_bytes, st.now_ips, st.day_ips,
                  st.day_addrs, st.together
           FROM st JOIN devices d ON d.id = st.device_id JOIN users u ON u.telegram_id = d.telegram_id
           WHERE {_sharing_hit("$1", "$2", strict=True)} AND u.blocked_at IS NULL
           ORDER BY d.telegram_id, st.together DESC, st.now_ips DESC, st.day_ips DESC
           LIMIT $3""",
        int(simultaneous), int(daily), int(limit))
    return [dict(r) for r in rows]


SHARING_BALANCE_RUB = -100_000


async def mark_sharing(telegram_id: int) -> None:
    await _pool_req().execute("UPDATE users SET sharing_at = NOW() WHERE telegram_id = $1", int(telegram_id))


async def apply_sharing_penalty(telegram_id: int, target: int = SHARING_BALANCE_RUB) -> tuple[int, int]:
    """Mark «Шеринг» and bring the balance down to `target`. Returns (taken, balance after);
    taken is 0 when the balance was already that low."""
    row = await _pool_req().fetchrow(
        """WITH old AS (SELECT telegram_id, COALESCE(balance_rub, 0) AS before FROM users WHERE telegram_id = $1 FOR UPDATE)
           UPDATE users u SET balance_rub = LEAST(old.before, $2),
                  sharing_at = NOW(),
                  sharing_penalty_rub = COALESCE(u.sharing_penalty_rub, 0) + (old.before - LEAST(old.before, $2))
           FROM old WHERE u.telegram_id = old.telegram_id
           RETURNING old.before - u.balance_rub AS taken, u.balance_rub AS after""",
        int(telegram_id), min(0, int(target)))
    return (int(row["taken"]), int(row["after"])) if row else (0, 0)


async def refund_sharing_penalty(telegram_id: int) -> tuple[int, int]:
    """Give back what apply_sharing_penalty took (the mark stays). Returns (given, balance after)."""
    row = await _pool_req().fetchrow(
        """WITH old AS (SELECT telegram_id, COALESCE(sharing_penalty_rub, 0) AS back FROM users WHERE telegram_id = $1 FOR UPDATE)
           UPDATE users u SET balance_rub = COALESCE(u.balance_rub, 0) + old.back, sharing_penalty_rub = NULL
           FROM old WHERE u.telegram_id = old.telegram_id
           RETURNING old.back AS given, u.balance_rub AS after""",
        int(telegram_id))
    return (int(row["given"]), int(row["after"])) if row else (0, 0)


async def sharing_top(limit: int = 10) -> list[dict]:
    """Devices with the most networks at once / today, for «Проверить сейчас»: who is close to the thresholds."""
    rows = await _pool_req().fetch(
        f"""WITH {_sharing_stats("2")}
           SELECT d.id AS device_id, d.telegram_id, u.username, u.first_name, d.title, st.now_ips, st.day_ips,
                  st.day_addrs, st.together, (u.blocked_at IS NOT NULL) AS blocked
           FROM st JOIN devices d ON d.id = st.device_id JOIN users u ON u.telegram_id = d.telegram_id
           ORDER BY st.multi DESC, st.now_ips DESC, st.day_ips DESC, d.id LIMIT $1""", int(limit))
    return [dict(r) for r in rows]


async def clear_device_ips(telegram_id: int) -> None:
    """Forget a person's IPs, so an unblocked person is not caught again on yesterday's addresses."""
    await _pool_req().execute(
        "DELETE FROM device_ips WHERE device_id IN (SELECT id FROM devices WHERE telegram_id = $1)", int(telegram_id))
    await _pool_req().execute(
        "DELETE FROM device_ip_peaks WHERE device_id IN (SELECT id FROM devices WHERE telegram_id = $1)", int(telegram_id))


async def prune_device_ips(keep_days: int = 30) -> None:
    await _pool_req().execute("DELETE FROM device_ips WHERE last_seen < NOW() - ($1::int * INTERVAL '1 day')", int(keep_days))
    await _pool_req().execute("DELETE FROM device_ip_peaks WHERE at < NOW() - INTERVAL '2 days'")


CABINET_VISIT_GAP_MINUTES = 3


async def note_cabinet_seen(telegram_id: int) -> None:
    """The cabinet is on screen: extend the current visit, or start a new one after a gap of more than 3 minutes."""
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('cabinet_visit'), $1::int)", int(telegram_id) % 2147483647)
            done = await conn.fetchval(
                f"""UPDATE cabinet_visits SET seen_at=NOW()
                    WHERE id=(SELECT id FROM cabinet_visits WHERE telegram_id=$1 ORDER BY id DESC LIMIT 1)
                      AND seen_at > NOW() - INTERVAL '{CABINET_VISIT_GAP_MINUTES} minutes'
                    RETURNING id""", int(telegram_id))
            if not done:
                await conn.execute("INSERT INTO cabinet_visits (telegram_id) VALUES ($1)", int(telegram_id))


_MSK_DAY = "(timezone('Europe/Moscow', now()))::date"


async def admin_cabinet_visits(days: int = 14) -> dict:
    """Cabinet opens and time spent in it: per Moscow day for the chart, and today / 7 / 30 days."""
    pool = _pool_req()
    rows = await pool.fetch(
        f"""SELECT g.day::date AS day, COUNT(v.id)::int AS opens, COUNT(DISTINCT v.telegram_id)::int AS people,
                   COALESCE(SUM(EXTRACT(EPOCH FROM v.seen_at - v.started_at)), 0)::float AS seconds
            FROM generate_series({_MSK_DAY} - ($1::int - 1), {_MSK_DAY}, INTERVAL '1 day') g(day)
            LEFT JOIN cabinet_visits v ON (timezone('Europe/Moscow', v.started_at))::date = g.day::date
            GROUP BY g.day ORDER BY g.day""", max(1, int(days)))

    async def total(span: str) -> dict:
        row = await pool.fetchrow(
            f"""SELECT COUNT(*)::int AS opens, COUNT(DISTINCT telegram_id)::int AS people,
                       COALESCE(SUM(EXTRACT(EPOCH FROM seen_at - started_at)), 0)::float AS seconds
                FROM cabinet_visits WHERE {span}""")
        return {"opens": int(row["opens"]), "people": int(row["people"]), "hours": round(float(row["seconds"]) / 3600, 1)}

    since = await pool.fetchval("SELECT MIN(started_at) FROM cabinet_visits")
    return {
        "today": await total(f"started_at >= ({_MSK_DAY})::timestamp AT TIME ZONE 'Europe/Moscow'"),
        "week": await total("started_at > NOW() - INTERVAL '7 days'"),
        "month": await total("started_at > NOW() - INTERVAL '30 days'"),
        "days": [{"day": r["day"].isoformat(), "opens": int(r["opens"]), "people": int(r["people"]),
                  "hours": round(float(r["seconds"]) / 3600, 1)} for r in rows],
        "since": since.isoformat() if since else None,
    }


async def admin_referrals(top: int = 5) -> dict:
    """Friends who came by someone's link over 30 days and how far they got, the bonuses paid out, the best inviters."""
    pool = _pool_req()
    invited = "u.referred_by IS NOT NULL AND u.referred_by <> u.telegram_id"
    row = await pool.fetchrow(
        f"""SELECT COUNT(*) FILTER (WHERE u.created_at > NOW() - INTERVAL '7 days')::int AS week,
                   COUNT(*) FILTER (WHERE u.created_at > NOW() - INTERVAL '30 days')::int AS month,
                   COUNT(*) FILTER (WHERE u.created_at > NOW() - INTERVAL '30 days'
                       AND (u.referral_menu_bonus_at IS NOT NULL OR u.referral_invitee_bonus_at IS NOT NULL))::int AS menu,
                   COUNT(*) FILTER (WHERE u.created_at > NOW() - INTERVAL '30 days' AND u.first_online_at IS NOT NULL)::int AS connected,
                   COUNT(*) FILTER (WHERE u.created_at > NOW() - INTERVAL '30 days' AND COALESCE(u.has_paid_topup, FALSE))::int AS paid,
                   COUNT(*)::int AS total
            FROM users u WHERE {invited}""")
    paid_out = await pool.fetchval(
        "SELECT COALESCE(SUM(amount), 0)::int FROM billing_events WHERE kind='referral' AND amount > 0 "
        "AND created_at > NOW() - INTERVAL '30 days'")
    people = await pool.fetch(
        f"""SELECT r.telegram_id, COALESCE(r.username, '') AS username, COALESCE(r.first_name, '') AS first_name,
                   COUNT(*)::int AS friends,
                   COUNT(*) FILTER (WHERE u.first_online_at IS NOT NULL)::int AS connected,
                   COUNT(*) FILTER (WHERE COALESCE(u.has_paid_topup, FALSE))::int AS paid
            FROM users u JOIN users r ON r.telegram_id = u.referred_by
            WHERE {invited} AND u.created_at > NOW() - INTERVAL '30 days'
            GROUP BY r.telegram_id, r.username, r.first_name
            ORDER BY friends DESC, connected DESC, r.telegram_id LIMIT $1""", max(1, int(top)))
    return {**{k: int(row[k]) for k in ("week", "month", "menu", "connected", "paid", "total")},
            "paid_out_rub": int(paid_out or 0), "people": [dict(p) for p in people]}


async def admin_frog_cases(recent: int = 6) -> dict:
    """Кейсы с лягушкой: opened today / 7 / 30 days, given over 7 days by source, still unopened, the latest openings,
    and of the people who got cases for a payment in 30 days how many opened one. Admins (ADMIN_IDS) are left out."""
    pool = _pool_req()
    admins = sorted(get_settings().admin_id_set)
    row = await pool.fetchrow(
        f"""SELECT COUNT(*) FILTER (WHERE kind='open' AND created_at >= ({_MSK_DAY})::timestamp AT TIME ZONE 'Europe/Moscow')::int AS today,
                   COUNT(*) FILTER (WHERE kind='open' AND created_at > NOW() - INTERVAL '7 days')::int AS week,
                   COUNT(*) FILTER (WHERE kind='open' AND created_at > NOW() - INTERVAL '30 days')::int AS month,
                   COUNT(DISTINCT telegram_id) FILTER (WHERE kind='open' AND created_at > NOW() - INTERVAL '7 days')::int AS people_week,
                   COALESCE(SUM(delta) FILTER (WHERE kind<>'open' AND delta > 0 AND created_at > NOW() - INTERVAL '7 days'), 0)::int AS given_week
            FROM frog_case_log WHERE telegram_id <> ALL($1::bigint[])""", admins)
    given = await pool.fetch(
        "SELECT kind, SUM(delta)::int AS n FROM frog_case_log WHERE kind<>'open' AND delta > 0 "
        "AND created_at > NOW() - INTERVAL '7 days' AND telegram_id <> ALL($1::bigint[]) GROUP BY kind", admins)
    waiting = await pool.fetchrow(
        """SELECT COALESCE(SUM(cases_left), 0)::int AS cases, COUNT(*) FILTER (WHERE cases_left > 0)::int AS people,
                  COUNT(*) FILTER (WHERE cases_left > 0 AND updated_at < NOW() - INTERVAL '1 day')::int AS people_day
           FROM frog_case_users WHERE telegram_id <> ALL($1::bigint[])""", admins)
    paid = await pool.fetchrow(
        """WITH got AS (SELECT telegram_id, MIN(created_at) AS at FROM frog_case_log
                        WHERE kind IN ('topup', 'subscription') AND delta > 0 AND created_at > NOW() - INTERVAL '30 days'
                          AND telegram_id <> ALL($1::bigint[]) GROUP BY telegram_id)
           SELECT COUNT(*)::int AS got,
                  COUNT(*) FILTER (WHERE EXISTS (SELECT 1 FROM frog_case_log o WHERE o.telegram_id = got.telegram_id
                                                 AND o.kind = 'open' AND o.created_at >= got.at))::int AS opened
           FROM got""", admins)
    opens = await pool.fetch(
        """SELECT l.telegram_id, l.skin, l.created_at, COALESCE(u.username, '') AS username, COALESCE(u.first_name, '') AS first_name
           FROM frog_case_log l LEFT JOIN users u ON u.telegram_id = l.telegram_id
           WHERE l.kind='open' AND l.telegram_id <> ALL($2::bigint[]) ORDER BY l.id DESC LIMIT $1""", max(1, int(recent)), admins)
    from app.frog_cases import RARITY, SKINS
    items = []
    for o in opens:
        name, rarity = SKINS.get(int(o["skin"]) if o["skin"] is not None else -1, ("Лягушка", "c"))
        items.append({"telegram_id": int(o["telegram_id"]), "username": o["username"], "first_name": o["first_name"],
                      "skin": o["skin"], "frog": name, "rarity": rarity, "rarity_label": RARITY[rarity][0],
                      "at": o["created_at"].isoformat()})
    return {**{k: int(row[k]) for k in ("today", "week", "month", "people_week", "given_week")},
            "given": {g["kind"]: int(g["n"]) for g in given},
            "waiting": int(waiting["cases"]), "waiting_people": int(waiting["people"]), "waiting_day": int(waiting["people_day"]),
            "paid_got": int(paid["got"]), "paid_opened": int(paid["opened"]), "recent": items}


async def admin_sleepers() -> dict:
    """«Спящие» for the dashboard: how many, who (no device / device never online), since when."""
    pool = _pool_req()
    row = await pool.fetchrow(
        f"""SELECT COUNT(*)::int AS total,
               COUNT(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id))::int AS no_device,
               COUNT(*) FILTER (WHERE EXISTS (
                   SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id))::int AS no_online,
               COUNT(*) FILTER (WHERE COALESCE(u.bot_started_at, u.created_at) > NOW() - INTERVAL '30 days')::int AS month,
               COUNT(*) FILTER (WHERE COALESCE(u.bot_started_at, u.created_at) <= NOW() - INTERVAL '30 days'
                                  AND COALESCE(u.bot_started_at, u.created_at) > NOW() - INTERVAL '90 days')::int AS quarter,
               COUNT(*) FILTER (WHERE COALESCE(u.bot_started_at, u.created_at) <= NOW() - INTERVAL '90 days')::int AS older
           FROM users u WHERE u.blocked_at IS NULL AND u.bot_blocked_at IS NULL AND {SLEEPER}""")
    out = {k: int((row and row[k]) or 0) for k in ("total", "no_device", "no_online", "month", "quarter", "older")}
    out["cleaned"] = int(await pool.fetchval(
        "SELECT COUNT(*)::int FROM billing_events WHERE kind='device_delete' AND source='cleanup' "
        "AND created_at > NOW() - INTERVAL '30 days'") or 0)
    return out


async def never_online_devices(days: int, limit: int = 50) -> list[dict]:
    """Devices that never carried traffic for `days` days since they were added (routers aside),
    of people without an open ticket: the panel cleanup removes them."""
    rows = await _pool_req().fetch(
        """SELECT d.id, d.telegram_id, d.title, d.remnawave_id FROM devices d
           WHERE d.created_at < NOW() - ($1::int * INTERVAL '1 day') AND COALESCE(d.kind,'') <> 'router'
             AND d.last_online_at IS NULL AND d.legacy_last_online_at IS NULL AND d.first_online_at IS NULL
             AND COALESCE(d.lifetime_traffic_bytes,0) = 0 AND COALESCE(d.used_traffic_bytes,0) = 0
             AND NOT EXISTS (SELECT 1 FROM tickets t WHERE t.telegram_id = d.telegram_id AND t.status <> 'closed')
           ORDER BY d.created_at LIMIT $2""", int(days), int(limit))
    return [dict(r) for r in rows]


async def drop_never_online_device(device_id: int) -> dict | None:
    """Delete the device row only if it still never went online (no exit survey: the person did not ask)."""
    row = await _pool_req().fetchrow(
        """DELETE FROM devices WHERE id=$1 AND last_online_at IS NULL AND legacy_last_online_at IS NULL
             AND first_online_at IS NULL AND COALESCE(lifetime_traffic_bytes,0) = 0 AND COALESCE(used_traffic_bytes,0) = 0
           RETURNING id, telegram_id, title""", int(device_id))
    return dict(row) if row else None


async def device_ip_history(device_ids: list[int], days: int = 30) -> dict[int, list[dict]]:
    """IPs of these devices for the admin card: first and last seen, and how many other people
    were seen from the same IP in the same days (a shared address shows who shares)."""
    ids = [int(x) for x in device_ids if x]
    if not ids:
        return {}
    rows = await _pool_req().fetch(
        """SELECT i.device_id, i.ip, i.first_seen, i.last_seen,
                  (SELECT COUNT(DISTINCT o.telegram_id) FROM device_ips x JOIN devices o ON o.id = x.device_id
                   WHERE x.ip = i.ip AND o.telegram_id <> d.telegram_id
                     AND x.last_seen > NOW() - ($2::int * INTERVAL '1 day'))::int AS others
           FROM device_ips i JOIN devices d ON d.id = i.device_id
           WHERE i.device_id = ANY($1::bigint[]) AND i.last_seen > NOW() - ($2::int * INTERVAL '1 day')
           ORDER BY i.device_id, i.last_seen DESC""", ids, int(days))
    out: dict[int, list[dict]] = {}
    for r in rows:
        out.setdefault(int(r["device_id"]), []).append(_jsonable({
            "ip": r["ip"], "first_seen": r["first_seen"], "last_seen": r["last_seen"], "others": int(r["others"] or 0)}))
    return out


async def admin_activation(days: int = 14, min_mb: int = 1) -> dict:
    """Share of new people (by the Moscow day they started the bot) who had VPN working within 24 hours:
    online within a day of the start and at least min_mb of traffic on some device. Days whose 24 hours
    are not over yet are «pending» and left out of the rates."""
    rows = await _pool_req().fetch(
        """WITH n AS (
               SELECT (u.bot_started_at AT TIME ZONE 'Europe/Moscow')::date AS day,
                      u.bot_started_at + INTERVAL '24 hours' <= NOW() AS done,
                      (u.first_online_at IS NOT NULL AND u.first_online_at <= u.bot_started_at + INTERVAL '24 hours'
                       AND EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id
                           AND GREATEST(COALESCE(d.lifetime_traffic_bytes,0), COALESCE(d.used_traffic_bytes,0)) >= $2::bigint)) AS ok
               FROM users u
               WHERE u.bot_started_at > NOW() - ($1::int * INTERVAL '1 day') - INTERVAL '1 day')
           SELECT day, COUNT(*)::int AS new, COUNT(*) FILTER (WHERE ok)::int AS ok, BOOL_AND(done) AS done
           FROM n GROUP BY day ORDER BY day""", int(days) * 2, int(min_mb) * 1024 * 1024)
    series = [{"day": str(r["day"])[:10], "new": int(r["new"]), "ok": int(r["ok"]), "done": bool(r["done"])} for r in rows]
    done = [x for x in series if x["done"]]

    def rate(items):
        n = sum(x["new"] for x in items)
        return {"new": n, "ok": sum(x["ok"] for x in items), "pct": round(sum(x["ok"] for x in items) * 100 / n) if n else None}

    today = datetime.now(timezone(timedelta(hours=3))).date()
    week = [x for x in done if (today - date.fromisoformat(x["day"])).days <= 7]
    prev = [x for x in done if 7 < (today - date.fromisoformat(x["day"])).days <= 14]
    return {"week": rate(week), "prev": rate(prev), "days": [
        {**x, "pct": round(x["ok"] * 100 / x["new"]) if x["new"] else None} for x in series[-int(days):]]}


BLOCK_STAGES = {
    "channel": "Не прошёл подписку на канал",
    "nodevice": "Нет устройства",
    "device": "Устройство есть, VPN не подключался",
    "used": "Пользовался VPN, не платил",
    "paid": "Платил",
}


async def record_bot_block(telegram_id: int, at: datetime, *, channel_required: bool = False) -> bool:
    """The person blocked the bot (Telegram said so at that moment). Keeps the exact time on the user,
    and a snapshot: how far they got and the last message the bot had sent them. One open record a person."""
    async with _pool_req().acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                """SELECT u.telegram_id, COALESCE(u.bot_started_at, u.created_at) AS started,
                       CASE WHEN COALESCE(u.has_paid_topup, FALSE) THEN 'paid'
                            WHEN u.first_online_at IS NOT NULL THEN 'used'
                            WHEN EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id) THEN 'device'
                            WHEN $2 AND NOT EXISTS (SELECT 1 FROM onboarding_events e
                                 WHERE e.telegram_id = u.telegram_id AND e.stage = 'channel_passed') THEN 'channel'
                            ELSE 'nodevice' END AS stage
                   FROM users u WHERE u.telegram_id = $1 FOR UPDATE""", int(telegram_id), bool(channel_required))
            if not user:
                return False
            await conn.execute("UPDATE users SET bot_blocked_at = $2 WHERE telegram_id = $1", int(telegram_id), at)
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM bot_blocks WHERE telegram_id=$1 AND unblocked_at IS NULL)",
                                   int(telegram_id)):
                return True
            last = await conn.fetchrow(
                """SELECT kind, title, created_at FROM message_log
                   WHERE telegram_id = $1 AND status = 'sent' AND created_at <= $2
                   ORDER BY created_at DESC LIMIT 1""", int(telegram_id), at)
            started = user["started"]
            since = None
            if started is not None and not isinstance(started, str):
                since = max(0, int((at - started).total_seconds()))
            elif isinstance(started, str):
                from app.remnawave import parse_dt
                s = parse_dt(started)
                since = max(0, int((at - s).total_seconds())) if s else None
            await conn.execute(
                """INSERT INTO bot_blocks (telegram_id, blocked_at, stage, since_start_sec, last_kind, last_title, last_sent_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                int(telegram_id), at, user["stage"], since,
                last["kind"] if last else None, (last["title"] if last else None) or None, last["created_at"] if last else None)
    return True


async def record_bot_unblock(telegram_id: int, at: datetime) -> None:
    await _pool_req().execute("UPDATE users SET bot_blocked_at = NULL WHERE telegram_id = $1", int(telegram_id))
    await _pool_req().execute("UPDATE bot_blocks SET unblocked_at = $2 WHERE telegram_id = $1 AND unblocked_at IS NULL",
                              int(telegram_id), at)


async def admin_block_report(days: int = 30) -> dict:
    """«Когда блокируют»: blocks of the period by time since the first /start, by stage,
    and by the last message the bot had sent before."""
    pool = _pool_req()
    head = await pool.fetchrow(
        """SELECT COUNT(*)::int AS total,
               COUNT(*) FILTER (WHERE unblocked_at IS NOT NULL)::int AS unblocked,
               COUNT(*) FILTER (WHERE since_start_sec < 600)::int AS m10,
               COUNT(*) FILTER (WHERE since_start_sec >= 600 AND since_start_sec < 3600)::int AS h1,
               COUNT(*) FILTER (WHERE since_start_sec >= 3600 AND since_start_sec < 86400)::int AS d1,
               COUNT(*) FILTER (WHERE since_start_sec >= 86400 AND since_start_sec < 604800)::int AS w1,
               COUNT(*) FILTER (WHERE since_start_sec >= 604800 OR since_start_sec IS NULL)::int AS later,
               COUNT(*) FILTER (WHERE last_sent_at IS NOT NULL AND blocked_at - last_sent_at < INTERVAL '1 hour')::int AS right_after
           FROM bot_blocks WHERE blocked_at > NOW() - ($1::int * INTERVAL '1 day')""", int(days))
    stages = await pool.fetch(
        """SELECT stage, COUNT(*)::int AS n FROM bot_blocks WHERE blocked_at > NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY stage ORDER BY n DESC""", int(days))
    lasts = await pool.fetch(
        """SELECT COALESCE(last_kind, '') AS kind, MAX(COALESCE(NULLIF(last_title, ''), last_kind, '')) AS title,
                  COUNT(*)::int AS n,
                  COUNT(*) FILTER (WHERE last_sent_at IS NOT NULL AND blocked_at - last_sent_at < INTERVAL '1 hour')::int AS soon
           FROM bot_blocks WHERE blocked_at > NOW() - ($1::int * INTERVAL '1 day')
           GROUP BY 1 ORDER BY n DESC LIMIT 10""", int(days))
    total = int((head and head["total"]) or 0)
    return {
        "total": total,
        "unblocked": int((head and head["unblocked"]) or 0),
        "right_after": int((head and head["right_after"]) or 0),
        "timing": [{"label": label, "n": int((head and head[key]) or 0)} for key, label in (
            ("m10", "до 10 минут"), ("h1", "10 минут – час"), ("d1", "в первые сутки"),
            ("w1", "в первую неделю"), ("later", "позже"))],
        "stages": [{"stage": r["stage"], "label": BLOCK_STAGES.get(r["stage"], r["stage"]), "n": int(r["n"])} for r in stages],
        "last": [{"kind": r["kind"], "label": (r["title"] or r["kind"]) or "Бот ничего не присылал сам",
                  "n": int(r["n"]), "soon": int(r["soon"])} for r in lasts],
    }
