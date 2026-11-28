"""«Лиды»: purchase intent and renewal risk with their signals, the daily check, and the client's history.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import db, leads, timeline

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


def person(**kw):
    base = {"telegram_id": 1, "created_at": NOW - timedelta(days=5), "bot_started_at": NOW - timedelta(days=5),
            "paid": False, "balance_rub": 0, "devices": 1}
    base.update(kw)
    return base


def texts(sc):
    return [s["text"] for s in sc["signals"]]


class IntentTest(unittest.TestCase):
    def test_a_ready_buyer_is_hot_and_says_why(self):
        sc = leads.score(person(first_online_at=NOW - timedelta(days=4), online_7=4, checkout_7=1, clicks_7=2, balance_rub=30,
                                last_online=NOW - timedelta(hours=2)), NOW, 6)
        self.assertEqual((sc["kind"], sc["level"]), ("intent", "hot"))
        self.assertEqual(sc["score"], 15 + 12 + 25 + 8)
        self.assertIn("Создал счёт и не оплатил", texts(sc))

    def test_quiet_people_cool_down(self):
        sc = leads.score(person(first_online_at=NOW - timedelta(days=20), last_online=NOW - timedelta(days=12),
                                balance_exhausted_at=NOW - timedelta(days=16)), NOW, 6)
        self.assertEqual(sc["level"], "cold")
        self.assertEqual(sc["score"], 0)  # 15 − 15 − 15, never below zero
        self.assertIn("Не в сети 12 дней", texts(sc))

    def test_who_is_not_scored(self):
        self.assertIsNone(leads.score(person(bot_blocked_at=NOW), NOW, 6))
        self.assertIsNone(leads.score(person(created_at=NOW - timedelta(days=200)), NOW, 6))  # long gone
        old_but_back = person(created_at=NOW - timedelta(days=200), online_7=2, last_online=NOW)
        self.assertEqual(leads.score(old_but_back, NOW, 6)["kind"], "intent")


class RiskTest(unittest.TestCase):
    def test_running_out_and_offline_is_high(self):
        sc = leads.score(person(paid=True, payments=1, balance_rub=3, last_online=NOW - timedelta(days=9)), NOW, 6)
        self.assertEqual((sc["kind"], sc["level"], sc["score"]), ("risk", "high", 35 + 30 + 10))

    def test_autopay_and_use_keep_it_low(self):
        sc = leads.score(person(paid=True, payments=4, balance_rub=200, autopay=True, online_7=6,
                                last_online=NOW - timedelta(hours=1)), NOW, 6)
        self.assertEqual((sc["level"], sc["score"]), ("low", 0))
        self.assertIn("Включено автопополнение", texts(sc))

    def test_using_less_is_a_signal(self):
        sc = leads.score(person(paid=True, payments=3, balance_rub=200, online_7=1, online_prev_7=6,
                                last_online=NOW - timedelta(days=1)), NOW, 6)
        self.assertTrue(any(t.startswith("Стал реже пользоваться") for t in texts(sc)))

    def test_gone_payers_are_left_to_churn(self):
        self.assertIsNone(leads.score(person(paid=True, balance_rub=0, last_online=NOW - timedelta(days=45)), NOW, 6))

    def test_days_left_counts_devices(self):
        self.assertEqual(leads.days_left(person(balance_rub=24, devices=2), 6), 2)
        self.assertIsNone(leads.days_left(person(devices=0), 6))


class TimelineTest(unittest.TestCase):
    def test_online_days_join_into_runs(self):
        d = date(2026, 11, 1)
        days = [d, d + timedelta(days=1), d + timedelta(days=2), d + timedelta(days=5), d + timedelta(days=1)]
        self.assertEqual(timeline.online_runs(days), [(d, d + timedelta(days=2)), (d + timedelta(days=5),) * 2])


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class LeadsDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        s = SimpleNamespace(vpn_day_price_rub=6)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=s),
                        patch.object(leads, 'get_settings', return_value=s)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def user(self, uid, **cols):
        cols = {"bot_started_at": datetime.now(timezone.utc) - timedelta(days=3),
                "created_at": datetime.now(timezone.utc) - timedelta(days=3), **cols}
        names = ", ".join(["telegram_id", *cols])
        marks = ", ".join(f"${i}" for i in range(1, len(cols) + 2))
        await self.pool.execute(f"INSERT INTO users ({names}) VALUES ({marks})", uid, *cols.values())

    async def test_events_dedupe_and_unknown_kinds(self):
        await self.user(1)
        self.assertTrue(await db.add_user_event(1, "cab_topup", dedupe_minutes=10))
        self.assertFalse(await db.add_user_event(1, "cab_topup", dedupe_minutes=10))
        self.assertTrue(await db.add_user_event(1, "checkout", {"rub": 100, "method": "sbp"}))
        self.assertTrue(await db.add_user_event(1, "checkout", {"rub": 100, "method": "sbp"}))
        self.assertEqual(await self.pool.fetchval("SELECT COUNT(*) FROM user_events"), 3)
        with self.assertRaises(ValueError):
            await db.add_user_event(1, "anything")

    async def test_invoice_is_kept_after_the_order_is_purged(self):
        await self.user(2)
        await db.save_pay_order("cis-o1", 2, "b100", "cis:1", "https://pay/1", "sbp", 10000)
        await self.pool.execute("DELETE FROM pay_orders")
        row = await self.pool.fetchrow("SELECT kind, meta FROM user_events WHERE telegram_id=2")
        self.assertEqual(row["kind"], "checkout")
        self.assertIn('"rub": 100', row["meta"])

    async def test_scores_lists_snapshot_and_history(self):
        now = datetime.now(timezone.utc)
        await self.user(3, first_online_at=now - timedelta(days=2), trial_used=True, balance_rub=6)
        await self.pool.execute("INSERT INTO devices (telegram_id, title, remnawave_id, last_online_at, platform) "
                                "VALUES (3, 'Мой Android', 30, NOW(), 'android')")
        await self.pool.execute("INSERT INTO online_days (telegram_id, day) VALUES (3, CURRENT_DATE), (3, CURRENT_DATE - 1) ON CONFLICT DO NOTHING")
        await db.add_user_event(3, "cab_topup")
        await db.add_user_event(3, "checkout", {"rub": 50, "method": "sbp"})
        await self.user(4, has_paid_topup=True, first_paid_at=now - timedelta(days=20), balance_rub=500)
        await self.user(5, bot_blocked_at=now)  # unreachable

        out = await leads.overview()
        self.assertEqual((out["intent"]["total"], out["risk"]["total"], out["unreachable"]), (1, 1, 1))
        top = out["intent"]["top"][0]
        self.assertEqual((top["telegram_id"], top["level"]), (3, "hot"))
        self.assertEqual(await leads.ids_for("hot"), [3])
        self.assertEqual(await leads.ids_for(out["risk"]["top"][0]["level"]), [4])
        with self.assertRaises(ValueError):
            await leads.ids_for("nope")

        self.assertEqual(await leads.snapshot(), 2)
        await leads.snapshot()
        self.assertEqual(await self.pool.fetchval("SELECT COUNT(*) FROM lead_scores"), 2)

        # A snapshot 10 days old for a person who paid 2 days after it counts as a hit for «горячие».
        old = (now - timedelta(days=10)).date()
        await self.pool.execute("INSERT INTO lead_scores (day, kind, telegram_id, score, level) VALUES ($1, 'intent', 3, 70, 'hot')", old)
        await self.pool.execute("UPDATE users SET first_paid_at = $1 WHERE telegram_id = 3",
                                datetime(old.year, old.month, old.day, tzinfo=timezone.utc) + timedelta(days=2))
        acc = {a["key"]: a for a in (await leads.overview())["intent"]["accuracy"]}
        self.assertEqual((acc["hot"]["people"], acc["hot"]["hit"]), (1, 1))

        history = await timeline.events(3)
        titles = [e["title"] for e in history["items"]]
        for t in ("Пришёл в бота", "Впервые подключился к VPN", "Добавил устройство «Мой Android»",
                  "Открыл пополнение в кабинете", "Создал счёт", "Был в сети 2 дн. подряд"):
            self.assertIn(t, titles)
        self.assertEqual(history["items"], sorted(history["items"], key=lambda e: e["at"], reverse=True))
        self.assertEqual((await leads.for_user(3))["kind"], "risk")  # paid now: a renewal question
        with self.assertRaises(LookupError):
            await timeline.events(999)


if __name__ == "__main__":
    unittest.main()
