"""Telegram Ads «Защита от накрутки» (app/tg_fraud.py): people scored as bots, ads judged and paused.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import asyncpg

from app import db, tg_autobid, tg_fraud

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def person(**kw):
    base = {"telegram_id": 9_000_000_001, "username": None, "created_at": NOW - timedelta(hours=3), "bot_blocked_at": None,
            "premium": None, "paid": False, "connected": False, "acted": False, "pack": 1}
    base.update(kw)
    return base


class PersonTest(unittest.TestCase):
    def test_farm_account(self):
        score, why = tg_fraud.person_score(person(pack=7, bot_blocked_at=NOW - timedelta(hours=2)), NOW)
        self.assertEqual(score, 100)
        self.assertEqual(why, ["нет username", "свежий аккаунт", "ничего не нажал", "заблокировал бота", "пачкой: 7 за 90 с"])

    def test_people(self):
        self.assertEqual(tg_fraud.person_score(person(connected=True, pack=9), NOW), (0, []))
        self.assertEqual(tg_fraud.person_score(person(paid=True), NOW)[0], 0)
        self.assertLess(tg_fraud.person_score(person(premium=True), NOW)[0], tg_fraud.BOT_SCORE)
        self.assertLess(tg_fraud.person_score(person(username="nika", telegram_id=500, acted=True), NOW)[0], 20)
        # Just came: «ничего не нажал» waits an hour.
        self.assertNotIn("ничего не нажал", tg_fraud.person_score(person(created_at=NOW - timedelta(minutes=5)), NOW)[1])


class AdTest(unittest.TestCase):
    def test_bot_clicks(self):
        v = tg_fraud.ad_verdict(2515, 985, 10, [(66, 50), (40, 39), (43, 36), (10, 1)], None, None)
        self.assertEqual((v["verdict"], v["score"]), ("fraud", 100))
        self.assertEqual(v["reasons"][1], "3 всплеска: за 5 минут кликов почти столько же, сколько показов")
        self.assertEqual(v["reasons"][2], "985 кликов, а бота запустили 10")

    def test_live_audience_and_bot_people(self):
        self.assertEqual(tg_fraud.ad_verdict(5000, 60, 20, [(100, 2)] * 50, 18, 2)["verdict"], "ok")
        self.assertEqual(tg_fraud.ad_verdict(100, 1, 1, [], 1, 0)["verdict"], "early")
        bots = tg_fraud.ad_verdict(3000, 30, 12, [], 10, 8)
        self.assertEqual((bots["verdict"], bots["reasons"]), ("suspect", ["8 из 10 пришедших похожи на ботов"]))
        self.assertEqual(tg_fraud.ad_verdict(3000, 300, 12, [], 10, 8)["verdict"], "fraud")

    def test_views_without_people(self):
        dry = tg_fraud.ad_verdict(5530, 20, 0, [], 0, 0)
        self.assertEqual(dry["verdict"], "suspect")   # an alert, not a pause: it may be a weak ad
        self.assertTrue(dry["reasons"][0].startswith("5530 показов, а пришло 0"))
        self.assertEqual(tg_fraud.ad_verdict(5000, 20, 1, [], None, None)["verdict"], "suspect")   # shared link: Telegram's starts
        self.assertEqual(tg_fraud.ad_verdict(7800, 13, 6, [], 6, 0)["verdict"], "ok")             # 0,8 per 1000 is a person
        self.assertEqual(tg_fraud.ad_verdict(2800, 20, 0, [], 0, 0)["verdict"], "ok")             # too few views to judge
        # 4229 views and one person of ours, but Telegram counted 12 starts: people came, the link lost them.
        self.assertEqual(tg_fraud.ad_verdict(4229, 30, 12, [], 1, 0)["verdict"], "ok")
        # Many clicks and nobody: said once, not counted twice.
        both = tg_fraud.ad_verdict(5530, 57, 0, [], 0, 0)
        self.assertEqual((both["verdict"], len(both["reasons"])), ("suspect", 1))

    def test_alert_has_buttons(self):
        self.assertIsNotNone(tg_autobid.alert_buttons("fraud", 5))
        text = tg_fraud.alert_text({"ad_id": 5, "title": "C", "verdict": "fraud", "reasons": ["CTR 39%"]}, True)
        self.assertIn("поставлено на паузу", text)


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class RunTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        p = patch.object(db, '_pool', self.pool)
        p.start()
        self.addCleanup(p.stop)
        await self.pool.execute("INSERT INTO ad_links (id, slug, title) VALUES (1, 'cat', 'Каталоги'), (2, 'art', 'Арт')")
        await self.pool.execute("""INSERT INTO tg_ads (ad_id, title, ad_link_id, status, views, clicks, actions) VALUES
            (39, 'Каталоги', 1, 'active', 2000, 900, 6), (11, 'Арт', 2, 'active', 3000, 40, 15)""")
        base = NOW - timedelta(hours=10)
        for i in range(12):
            await self.pool.execute("INSERT INTO tg_ad_stats (ad_id, ts, views, clicks, actions) VALUES (39, $1, 60, 50, 0), (11, $1, 80, 1, 1)",
                                    base + timedelta(minutes=5 * i))
        # Six newcomers from the catalog link within a minute, none did anything; a real person from the art link.
        for i in range(6):
            await self.pool.execute("INSERT INTO users (telegram_id, ad_link_id, created_at) VALUES ($1, 1, $2)",
                                    9_100_000_000 + i, base + timedelta(seconds=10 * i))
        await self.pool.execute("INSERT INTO users (telegram_id, username, ad_link_id, created_at, first_online_at) VALUES (77, 'nika', 2, $1, $1)", base)

    async def test_pass(self):
        cabinet = SimpleNamespace(set_paused=AsyncMock())
        bot = object()
        import app
        with patch.dict("sys.modules", {"app.tg_cabinet": cabinet}), patch.object(app, "tg_cabinet", cabinet, create=True), \
             patch.object(tg_autobid, "_send", AsyncMock()) as sent:
            report = await tg_fraud.run(bot, NOW)
            again = await tg_fraud.run(bot, NOW)
        self.assertEqual((report["bots"], report["fraud"], report["paused"], report["alerted"]), (6, 1, 1, 1))
        cabinet.set_paused.assert_awaited_once_with(39, True)
        self.assertEqual((again["paused"], again["alerted"]), (0, 0))   # once per «накрутка»
        self.assertEqual(sent.await_count, 1)
        row = await self.pool.fetchrow("SELECT verdict, paused_at, reasons FROM tg_ad_fraud WHERE ad_id = 39")
        self.assertEqual(row["verdict"], "fraud")
        self.assertIsNotNone(row["paused_at"])
        self.assertIn("6 из 6 пришедших похожи на ботов", json.loads(row["reasons"]))
        self.assertEqual(await self.pool.fetchval("SELECT verdict FROM tg_ad_fraud WHERE ad_id = 11"), "ok")
        self.assertEqual(await self.pool.fetchval("SELECT ad_bot_score FROM users WHERE telegram_id = 77"), 0)
        self.assertEqual(await tg_fraud.fraud_ads(), {39})

    async def test_autopause_off_still_alerts(self):
        await db.set_flag(tg_fraud.AUTOPAUSE_FLAG, False)
        cabinet = SimpleNamespace(set_paused=AsyncMock())
        import app
        with patch.dict("sys.modules", {"app.tg_cabinet": cabinet}), patch.object(app, "tg_cabinet", cabinet, create=True), \
             patch.object(tg_autobid, "_send", AsyncMock()) as sent:
            report = await tg_fraud.run(object(), NOW)
        cabinet.set_paused.assert_not_awaited()
        self.assertEqual((report["paused"], report["autopause"]), (0, False))
        self.assertIn("Авто-пауза выключена", sent.await_args.args[1])

    async def test_old_user_is_not_the_ads(self):
        await db.upsert_user(77, "nika", "Ника", ad_link_id=1, entry="start")   # already came from «Арт»
        await self.pool.execute("INSERT INTO users (telegram_id, created_at) VALUES (78, NOW() - INTERVAL '30 days')")
        await db.upsert_user(78, None, None, ad_link_id=1, entry="start")
        await db.upsert_user(79, None, None, ad_link_id=1, entry="start")
        got = {r["telegram_id"]: r["ad_link_id"] for r in await self.pool.fetch("SELECT telegram_id, ad_link_id FROM users WHERE telegram_id IN (77, 78, 79)")}
        self.assertEqual(got, {77: 2, 78: None, 79: 1})


if __name__ == "__main__":
    unittest.main()
