"""Statistics «Почему уходят»: every person gets exactly one reason, and the data behind it is collected.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import churn, db

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
TRACKING = {"onboarding": NOW - timedelta(days=60), "sub_opened": NOW - timedelta(days=10)}


def person(**kw):
    base = {"telegram_id": 1, "created_at": NOW - timedelta(days=5), "bot_started_at": NOW - timedelta(days=5),
            "trial_used": False, "balance_rub": 0, "payments": 0}
    base.update(kw)
    return base


def reason(**kw):
    r = person(**kw)
    return churn.reason_of(r, churn._flags(r, TRACKING), NOW, TRACKING)


class ReasonTest(unittest.TestCase):
    def test_not_connected(self):
        self.assertEqual(reason(created_at=NOW - timedelta(hours=3)), "c_fresh")
        self.assertEqual(reason(bot_blocked_at=NOW - timedelta(days=4)), "c_blocked")
        self.assertEqual(reason(), "c_no_cabinet")
        self.assertEqual(reason(cabinet_visit_at=NOW - timedelta(days=4)), "c_no_gift")
        self.assertEqual(reason(created_at=NOW - timedelta(days=90)), "c_no_gift_unknown")
        self.assertEqual(reason(trial_used=True, no_app_found=True), "c_no_app")
        self.assertEqual(reason(trial_used=True), "c_no_device")
        self.assertEqual(reason(trial_used=True, device_at=NOW - timedelta(days=4)), "c_no_link")
        self.assertEqual(reason(trial_used=True, device_at=NOW - timedelta(days=20)), "c_device_unknown")
        self.assertEqual(reason(trial_used=True, device_at=NOW - timedelta(days=4), sub_opened_at=NOW - timedelta(days=4)),
                         "c_no_online")

    def test_connected_not_paid(self):
        on = dict(trial_used=True, device_at=NOW - timedelta(days=4), first_online_at=NOW - timedelta(days=4))
        ended = dict(on, balance_exhausted_at=NOW - timedelta(days=1))
        self.assertEqual(reason(**on, balance_rub=12), "p_balance")
        self.assertEqual(reason(**on), "p_balance")  # the gift never ended
        self.assertEqual(reason(**ended, bot_blocked_at=NOW), "p_blocked")
        self.assertEqual(reason(**ended), "p_no_message")
        self.assertEqual(reason(**ended, reminders_after_end=3), "p_ignored")
        self.assertEqual(reason(**ended, reminders_after_end=3, clicks_after_end=1), "p_no_checkout")
        self.assertEqual(reason(**ended, first_checkout_at=NOW), "p_not_paid")

    def test_payers(self):
        self.assertEqual(reason(first_online_at=NOW, has_paid=True, balance_rub=30), "k_active")
        self.assertEqual(reason(first_online_at=NOW - timedelta(days=30), has_paid=True,
                                last_online=NOW - timedelta(days=10)), "k_lapsed")

    def test_never_started_is_outside(self):
        r = person(bot_started_at=None)
        self.assertIsNone(churn.reason_of(r, churn._flags(r, TRACKING), NOW, TRACKING))


class BuildTest(unittest.TestCase):
    def test_funnel_never_grows_and_reasons_add_up(self):
        rows = [
            person(telegram_id=1),
            person(telegram_id=2, trial_used=True),
            person(telegram_id=3, trial_used=True, device_at=NOW - timedelta(days=4), platform="ios", client="happ"),
            # Paid without a recorded online moment still counts every step before paying.
            person(telegram_id=4, has_paid=True, payments=2, balance_rub=100),
            person(telegram_id=5, bot_started_at=None),
        ]
        out = churn.build(rows, NOW, TRACKING)
        self.assertEqual(out["users"], 4)
        counts = [s["count"] for s in out["steps"]]
        self.assertEqual(counts, [4, 3, 2, 1, 1, 1, 1])
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual((out["not_online"], out["online_unpaid"], out["payers"]), (3, 0, 1))
        self.assertEqual(sum(r["count"] for r in out["connect"]), out["not_online"])
        self.assertEqual(sum(r["count"] for r in out["payer_states"]), out["payers"])
        link = next(r for r in out["connect"] if r["key"] == "c_no_link")
        self.assertEqual((link["count"], link["platforms"], link["clients"]), (1, [("iPhone / iPad", 1)], [("happ", 1)]))


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class ChurnDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        self.settings = SimpleNamespace(vpn_day_price_rub=6)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=self.settings)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def user(self, uid, **cols):
        cols = {"bot_started_at": datetime.now(timezone.utc) - timedelta(days=5),
                "created_at": datetime.now(timezone.utc) - timedelta(days=5), **cols}
        names = ", ".join(["telegram_id", *cols])
        marks = ", ".join(f"${i}" for i in range(1, len(cols) + 2))
        await self.pool.execute(f"INSERT INTO users ({names}) VALUES ({marks})", uid, *cols.values())

    async def test_reasons_from_the_database(self):
        await self.user(1)
        await self.user(2, trial_used=True)
        await self.user(3, trial_used=True)
        await self.pool.execute("INSERT INTO devices (telegram_id, title, remnawave_id, platform) VALUES (3, 'iPhone', 30, 'ios')")
        await self.user(4, created_at=datetime.now(timezone.utc) - timedelta(days=60))  # outside 30 days

        self.assertEqual(await churn.ids_for("c_no_device", 30), [2])
        self.assertEqual(await churn.ids_for("c_no_link", 30), [3])
        out = await churn.overview(30)
        self.assertEqual(out["users"], 3)
        self.assertIn("sub_opened", [n["key"] for n in out["notes"]])
        with self.assertRaises(ValueError):
            await churn.ids_for("nope")
        with self.assertRaises(ValueError):
            await churn.overview(12)

        # The list filter in «Пользователи».
        where, args = db._admin_users_filter("", {"ids": [3, 2]})
        found = await self.pool.fetch(f"SELECT u.telegram_id FROM users u {where} ORDER BY 1", *args)
        self.assertEqual([r["telegram_id"] for r in found], [2, 3])

    async def test_panel_sync_keeps_first_link_opening(self):
        await self.user(7)
        await self.pool.execute("INSERT INTO devices (telegram_id, title, remnawave_id) VALUES (7, 'iPhone', 70)")
        first, later = "2026-11-28T10:00:00Z", "2026-11-28T11:00:00Z"
        await db.apply_panel_snapshots([{"id": 70, "subLastOpenedAt": first, "subLastUserAgent": "Happ/3.1"}])
        await db.apply_panel_snapshots([{"id": 70, "subLastOpenedAt": later, "subLastUserAgent": "v2rayTun/1"}])
        row = await self.pool.fetchrow("SELECT sub_opened_at, sub_app FROM devices WHERE remnawave_id=70")
        self.assertEqual(row["sub_opened_at"], datetime(2026, 11, 28, 10, tzinfo=timezone.utc))
        self.assertEqual(row["sub_app"], "Happ/3.1")
        self.assertEqual(await churn.ids_for("c_no_online", 30), [7])

    async def test_first_paid_at_is_set_once(self):
        await self.user(8)
        await db.mark_paid_topup(8)
        first = await self.pool.fetchval("SELECT first_paid_at FROM users WHERE telegram_id=8")
        self.assertIsNotNone(first)
        await db.mark_paid_topup(8)
        self.assertEqual(await self.pool.fetchval("SELECT first_paid_at FROM users WHERE telegram_id=8"), first)


if __name__ == "__main__":
    unittest.main()
