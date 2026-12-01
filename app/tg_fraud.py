"""Telegram Ads: защита от накрутки.

Telegram charges for views (CPM). A placement whose audience is bots eats the budget, and its fake «people» make one
person look cheap — which makes the autobid raise the price. Each pass (after the Ads sync, every 10 minutes):

1. Every newcomer from a Telegram Ads link gets a bot score 0–100 from what a real person does and a farm does not:
   no username, a fresh Telegram account, no Premium, nothing pressed in the bot after /start, the bot blocked
   soon after, and arriving in a pack with others from the same link within a minute or two. Connecting the VPN or
   paying makes the score 0. 60 and above is «похож на бота».
2. Every ad gets a verdict over the last WINDOW from its own numbers: a CTR no real audience gives, 5-minute slots
   where nearly every view is a click, many clicks and almost nobody starting the bot, and the share of bot-like
   people among those who came. «накрутка» is paused (unless the admin turned auto-pause off) and the admins get
   an alert with the reasons and «Вернуть остаток»; «подозрительно» only alerts.
3. Bot-like people are not counted as people: the autobid's «человек не дороже» and the cabinet's price of a
   person use only the real ones, and the autobid does not touch the CPM of an ad under «накрутка».
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from app import db

logger = logging.getLogger("rm-shop.tg-fraud")

WINDOW = timedelta(hours=72)
PEOPLE_WINDOW = timedelta(days=30)
BOT_SCORE = 60                     # a person at or above this is «похож на бота»
FRESH_ID = 8_000_000_000           # Telegram ids above this were registered in 2025 and later
PACK = timedelta(seconds=90)       # this close to each other …
PACK_SIZE = 5                      # … this many newcomers from one link is a pack
QUIET_AFTER = timedelta(hours=1)   # nothing pressed this long after /start
BLOCKED_WITHIN = timedelta(days=2)

CTR_MIN_VIEWS, CTR_MIN_CLICKS, CTR_BAD = 300, 20, 8.0      # % — real channel audiences click 0.3–3%
BURST_CLICKS, BURST_SHARE, BURST_SLOTS = 8, 0.4, 3          # slots where clicks ≥ 40% of views
DEAD_CLICKS, DEAD_RATE = 40, 0.05                           # starts per click below this
BOTS_MIN_PEOPLE, BOTS_SHARE = 5, 0.6
DRY_VIEWS, DRY_PER_1000 = 3000, 0.3                         # views that bring almost nobody: bots that only «look»
FRAUD, SUSPECT = 60, 30
AUTOPAUSE_FLAG = "tg_fraud_autopause"

VERDICTS = {"ok": "Трафик чистый", "suspect": "Подозрительно", "fraud": "Накрутка", "early": "Мало данных"}


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} {one}"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return f"{n} {few}"
    return f"{n} {many}"


def person_score(u: dict, now: datetime) -> tuple[int, list[str]]:
    """How much a newcomer looks like a farm account, and why. 0 for anyone who connected or paid."""
    if u.get("paid") or u.get("connected"):
        return 0, []
    score, why = 0, []
    if not u.get("username"):
        score += 20
        why.append("нет username")
    if int(u.get("telegram_id") or 0) > FRESH_ID:
        score += 15
        why.append("свежий аккаунт")
    if u.get("premium"):
        score -= 40
    created = u["created_at"]
    if not u.get("acted") and now - created >= QUIET_AFTER:
        score += 35
        why.append("ничего не нажал")
    if u.get("bot_blocked_at") and u["bot_blocked_at"] - created <= BLOCKED_WITHIN:
        score += 15
        why.append("заблокировал бота")
    if int(u.get("pack") or 0) >= PACK_SIZE:
        score += 20
        why.append(f"пачкой: {u['pack']} за {int(PACK.total_seconds())} с")
    return max(0, min(100, score)), why


def ad_verdict(views: int, clicks: int, actions: int, slots: list[tuple[int, int]],
               people: int | None, bots: int | None) -> dict:
    """The ad's verdict from its own numbers over the window. `slots` are 5-minute (views, clicks); `people` and
    `bots` are None when the ad shares its link with another one (then who came cannot be split between them)."""
    score, reasons = 0, []
    ctr = clicks * 100 / views if views else 0.0
    if views >= CTR_MIN_VIEWS and clicks >= CTR_MIN_CLICKS and ctr >= CTR_BAD:
        score += 35
        reasons.append(f"CTR {ctr:.1f}% — живая аудитория кликает 0,3–3%".replace(".", ",", 1))
    bursts = sum(1 for v, c in slots if c >= BURST_CLICKS and c >= v * BURST_SHARE)
    if bursts >= BURST_SLOTS:
        score += 35
        reasons.append(f"{plural(bursts, 'всплеск', 'всплеска', 'всплесков')}: за 5 минут кликов почти столько же, сколько показов")
    dead = clicks >= DEAD_CLICKS and actions < clicks * DEAD_RATE
    if dead:
        score += 30
        reasons.append(f"{plural(clicks, 'клик', 'клика', 'кликов')}, а бота запустили {actions}")
    came = max(people or 0, actions)   # Telegram counts the people who pressed a plain /start, we do not
    if not dead and views >= DRY_VIEWS and came * 1000 < views * DRY_PER_1000:
        # Fake views without clicks look like a weak ad; the long «не окупается» check needs 14 days to say so.
        score += 30
        reasons.append(f"{plural(views, 'показ', 'показа', 'показов')}, а пришло {came} — проверьте ссылку"
                       " и площадки: так выглядят боты, которые только «смотрят»")
    if people is not None and people >= BOTS_MIN_PEOPLE and bots is not None and bots >= people * BOTS_SHARE:
        score += 40
        reasons.append(f"{bots} из {people} пришедших похожи на ботов")
    if score >= FRAUD:
        verdict = "fraud"
    elif score >= SUSPECT:
        verdict = "suspect"
    elif views < CTR_MIN_VIEWS and (people or 0) < BOTS_MIN_PEOPLE:
        verdict = "early"
    else:
        verdict = "ok"
    return {"verdict": verdict, "label": VERDICTS[verdict], "score": min(100, score), "reasons": reasons,
            "ctr": round(ctr, 2), "bursts": bursts, "views": views, "clicks": clicks, "actions": actions,
            "people": people, "bots": bots}


async def score_people(now: datetime | None = None) -> int:
    """Scores newcomers from Telegram Ads links of the last PEOPLE_WINDOW; returns how many look like bots."""
    now = now or datetime.now(timezone.utc)
    pool = db._pool_req()
    rows = await pool.fetch(
        """SELECT u.telegram_id, u.username, u.created_at, u.bot_blocked_at, u.tg_premium AS premium,
                  COALESCE(u.has_paid_topup, FALSE) AS paid, u.first_online_at IS NOT NULL AS connected,
                  (EXISTS (SELECT 1 FROM activity_log a WHERE a.telegram_id = u.telegram_id AND a.kind <> 'command:/start')
                   OR EXISTS (SELECT 1 FROM user_events e WHERE e.telegram_id = u.telegram_id)
                   OR EXISTS (SELECT 1 FROM devices d WHERE d.telegram_id = u.telegram_id)) AS acted,
                  (SELECT COUNT(*) FROM users o WHERE o.ad_link_id = u.ad_link_id
                     AND o.created_at BETWEEN u.created_at - $2::interval AND u.created_at + $2::interval)::int AS pack
           FROM users u
           WHERE u.ad_link_id IN (SELECT ad_link_id FROM tg_ads WHERE ad_link_id IS NOT NULL)
             AND u.created_at >= $1""", now - PEOPLE_WINDOW, PACK)
    marks = [(r["telegram_id"], *person_score(dict(r), now)) for r in rows]
    if marks:
        await pool.executemany("UPDATE users SET ad_bot_score = $2, ad_bot_reasons = $3 WHERE telegram_id = $1", marks)
    return sum(score >= BOT_SCORE for _, score, _ in marks)


async def judge_ads(now: datetime | None = None) -> list[dict]:
    """The verdict of every live ad over the last WINDOW, saved in tg_ad_fraud. Returns the saved rows."""
    now = now or datetime.now(timezone.utc)
    since = now - WINDOW
    pool = db._pool_req()
    ads = await pool.fetch(
        """SELECT a.ad_id, a.ad_link_id, a.title, a.status, a.is_paused, a.remaining, a.currency,
                  (SELECT COUNT(*) FROM tg_ads o WHERE o.ad_link_id = a.ad_link_id AND o.gone_at IS NULL)::int AS link_ads
           FROM tg_ads a WHERE a.gone_at IS NULL""")
    stats = await pool.fetch("SELECT ad_id, views, clicks, actions FROM tg_ad_stats WHERE ts >= $1", since)
    slots: dict[int, list[tuple[int, int, int]]] = {}
    for s in stats:
        slots.setdefault(int(s["ad_id"]), []).append((int(s["views"]), int(s["clicks"]), int(s["actions"])))
    out = []
    for a in ads:
        mine = slots.get(int(a["ad_id"]), [])
        people = bots = None
        if a["ad_link_id"] and a["link_ads"] == 1:
            r = await pool.fetchrow(
                """SELECT COUNT(*)::int AS people, COUNT(*) FILTER (WHERE ad_bot_score >= $3)::int AS bots
                   FROM users WHERE ad_link_id = $1 AND created_at >= $2""", a["ad_link_id"], since, BOT_SCORE)
            people, bots = r["people"], r["bots"]
        v = ad_verdict(sum(x[0] for x in mine), sum(x[1] for x in mine), sum(x[2] for x in mine),
                       [(x[0], x[1]) for x in mine], people, bots)
        await pool.execute(
            """INSERT INTO tg_ad_fraud (ad_id, verdict, score, reasons, stats, checked_at)
               VALUES ($1, $2, $3, $4::jsonb, $5::jsonb, $6)
               ON CONFLICT (ad_id) DO UPDATE SET verdict = $2, score = $3, reasons = $4::jsonb, stats = $5::jsonb,
                   checked_at = $6""",
            a["ad_id"], v["verdict"], v["score"], json.dumps(v["reasons"], ensure_ascii=False), json.dumps(v), now)
        out.append({**dict(a), **v})
    return out


def alert_text(ad: dict, paused: bool) -> str:
    title = ad.get("title") or f"Объявление {ad['ad_id']}"
    head = "🚨 <b>Накрутка</b>" if ad["verdict"] == "fraud" else "⚠️ <b>Подозрительный трафик</b>"
    lines = [f"{head} в «{title}»:"] + [f"• {r}" for r in ad["reasons"]]
    if paused:
        lines.append("Объявление поставлено на паузу. Остаток можно вернуть на баланс кабинета.")
    elif ad["verdict"] == "fraud":
        lines.append("Авто-пауза выключена — решите сами.")
    lines.append("Если таргет на каталоги или тематику — уберите её и запустите отдельным объявлением.")
    return "\n".join(lines)


async def run(bot=None, now: datetime | None = None) -> dict:
    """One pass: score people, judge ads, pause «накрутка» (if allowed) and alert once per verdict raise."""
    from app import tg_autobid, tg_cabinet
    now = now or datetime.now(timezone.utc)
    bots = await score_people(now)
    ads = await judge_ads(now)
    autopause = await db.flag_on(AUTOPAUSE_FLAG, default=True)
    pool = db._pool_req()
    paused_now = alerted = 0
    for ad in ads:
        row = await pool.fetchrow("SELECT alerted_verdict, paused_at FROM tg_ad_fraud WHERE ad_id = $1", ad["ad_id"])
        before = row["alerted_verdict"] if row else None
        live = ad["status"] == "active" and not ad["is_paused"]
        paused = False
        # Paused once per «накрутка»: if the admin turned the ad back on, that is their call.
        if ad["verdict"] == "fraud" and live and autopause and not (row and row["paused_at"]):
            try:
                await tg_cabinet.set_paused(int(ad["ad_id"]), True)
                await tg_autobid.log(ad["ad_id"], "fraud_pause", who="bot", note="; ".join(ad["reasons"])[:300])
                await pool.execute("UPDATE tg_ad_fraud SET paused_at = $2 WHERE ad_id = $1", ad["ad_id"], now)
                paused, paused_now = True, paused_now + 1
            except Exception:
                logger.exception("Не удалось поставить на паузу объявление %s с накруткой", ad["ad_id"])
        rank = {"fraud": 2, "suspect": 1}
        if rank.get(ad["verdict"], 0) > rank.get(before or "", 0) and (live or paused):
            if bot is not None:
                await tg_autobid._send(bot, alert_text(ad, paused), tg_autobid.alert_buttons("fraud", int(ad["ad_id"])))
                alerted += 1
        if ad["verdict"] != "fraud" and row and row["paused_at"]:
            await pool.execute("UPDATE tg_ad_fraud SET paused_at = NULL WHERE ad_id = $1", ad["ad_id"])
        if (before or None) != (ad["verdict"] if ad["verdict"] in rank else None):
            await pool.execute("UPDATE tg_ad_fraud SET alerted_verdict = $2 WHERE ad_id = $1",
                               ad["ad_id"], ad["verdict"] if ad["verdict"] in rank else None)
    report = {"bots": bots, "ads": len(ads), "fraud": sum(a["verdict"] == "fraud" for a in ads),
              "suspect": sum(a["verdict"] == "suspect" for a in ads), "paused": paused_now, "alerted": alerted,
              "autopause": autopause}
    await db.set_job_report("tg_fraud", report)
    return report


async def verdicts() -> dict[int, dict]:
    rows = await db._pool_req().fetch("SELECT ad_id, stats, paused_at, checked_at FROM tg_ad_fraud")
    out = {}
    for r in rows:
        s = r["stats"]
        s = json.loads(s) if isinstance(s, str) else (s or {})
        out[int(r["ad_id"])] = {**s, "paused_at": r["paused_at"], "checked_at": r["checked_at"]}
    return out


async def fraud_ads() -> set[int]:
    rows = await db._pool_req().fetch("SELECT ad_id FROM tg_ad_fraud WHERE verdict = 'fraud'")
    return {int(r["ad_id"]) for r in rows}
