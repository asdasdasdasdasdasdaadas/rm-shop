"""People from Telegram Ads who arrived without the ad's mark.

Some Telegram apps open the bot from an ad and send a plain /start: the `ad_<slug>` parameter is lost, the person
is not tied to the ad, and the cabinet counts fewer people (and a dearer person) than Telegram does. Telegram's
own statistics still count that start as an action of the ad in its 5-minute slot.

So after every sync: a newcomer who pressed a plain /start (no ad, no referral) within a minute before or six
minutes after the start of a slot where an ad has starts nobody is tied to yet goes to that ad's link, with
`users.ad_link_via = 'time'`. When two different ads had such starts at that moment, nobody is guessed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app import db

WINDOW = timedelta(days=3)       # the 5-minute statistics go back three days
BEFORE = timedelta(minutes=1)    # our clock and Telegram's slot do not agree to the second
AFTER = timedelta(minutes=6)     # the slot is 5 minutes; a minute for the bot to answer


async def run(now: datetime | None = None) -> int:
    """Ties the plain-/start newcomers to the ad they came from. Returns how many were tied."""
    pool = db._pool_req()
    now = now or datetime.now(timezone.utc)
    since = now - WINDOW
    slots = [dict(r) for r in await pool.fetch(
        """SELECT a.ad_link_id AS link, s.ts, s.actions FROM tg_ad_stats s JOIN tg_ads a ON a.ad_id = s.ad_id
           WHERE s.actions > 0 AND s.ts >= $1 AND a.ad_link_id IS NOT NULL ORDER BY s.ts""", since)]
    if not slots:
        return 0
    links = sorted({s["link"] for s in slots})
    tied = await pool.fetch(
        "SELECT ad_link_id AS link, created_at FROM users WHERE ad_link_id = ANY($1::bigint[]) AND created_at >= $2",
        links, since - BEFORE)
    # Starts already explained by people tied to the ad (by its link or earlier by time) are not free.
    for s in slots:
        lo, hi = s["ts"] - BEFORE, s["ts"] + AFTER
        s["free"] = s["actions"] - sum(1 for t in tied if t["link"] == s["link"] and lo <= t["created_at"] < hi)
    plain = await pool.fetch(
        """SELECT telegram_id, created_at FROM users
           WHERE ad_link_id IS NULL AND referred_by IS NULL AND created_at >= $1
             AND first_entry_via = 'start' AND COALESCE(first_start_payload, '') = ''
           ORDER BY created_at""", since)
    matched: list[tuple[int, int]] = []
    for p in plain:
        near = [s for s in slots if s["free"] > 0 and s["ts"] - BEFORE <= p["created_at"] < s["ts"] + AFTER]
        if len({s["link"] for s in near}) != 1:
            continue   # nobody free, or two ads at once: no guessing
        near[0]["free"] -= 1
        matched.append((int(p["telegram_id"]), int(near[0]["link"])))
    if matched:
        await pool.executemany(
            "UPDATE users SET ad_link_id = $2, ad_link_via = 'time' WHERE telegram_id = $1 AND ad_link_id IS NULL",
            matched)
    return len(matched)
