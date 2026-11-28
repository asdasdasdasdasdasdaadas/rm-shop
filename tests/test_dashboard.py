"""«Дашборд» (app/dashboard.py): people by VPN access, and the money by period before and after fees.
The database test needs TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import dashboard, db, fees, revenue

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)  # 15:00 in Moscow
RATES = fees.validate_fees({"sbp": {"percent": 2}})
SETTINGS = SimpleNamespace(topup_rub_for_code=lambda code: 0)


def pay(uid, at, rub, n=[0]):
    n[0] += 1
    return {"id": f"d{n[0]}", "telegram_id": uid, "at": at, "currency": "RUB", "native": rub, "rub": rub,
            "plan_code": "b", "method": "sbp"}


def events():
    rows = [pay(1, NOW - timedelta(hours=2), 500), pay(2, NOW - timedelta(days=1), 100),
            pay(1, NOW - timedelta(days=10), 300), pay(3, NOW - timedelta(days=40), 200),
            pay(3, datetime(2025, 3, 1, 9, tzinfo=timezone.utc), 1000)]
    return fees.apply(revenue.normalize(rows, SETTINGS), RATES)


class MoneyTest(unittest.TestCase):
    def test_cards(self):
        m = dashboard.build(events(), NOW, "14d", "day")
        self.assertEqual((m["day"]["gross"], m["day"]["fee"], m["day"]["net"], m["day"]["avg"]), (500, 10, 490, 500))
        self.assertEqual(m["yesterday"]["net"], 98)
        self.assertEqual((m["mrr"]["gross"], m["mrr"]["previous"]), (900, 200))
        self.assertEqual(m["rolling_7"]["payments"], 2)
        self.assertEqual(m["all_time"]["net"], 2100 - 42)
        p = m["period"]
        self.assertEqual((p["from"], p["to"], p["days"], p["net"]), ("2026-11-15", "2026-11-28", 14, 882))
        self.assertEqual(len(m["series"]), 14)
        self.assertTrue(m["series"][-1]["partial"])

    def test_grains_and_custom_period(self):
        months = dashboard.build(events(), NOW, "all", "month")["series"]
        self.assertEqual(months[0]["start"], "2025-03-01")
        self.assertEqual(sum(r["gross"] for r in months), 2100)
        years = dashboard.build(events(), NOW, "all", "year")["series"]
        self.assertEqual([(r["start"], r["gross"]) for r in years], [("2025-01-01", 1000), ("2026-01-01", 1100)])
        weeks = dashboard.build(events(), NOW, "custom", "week", date(2026, 11, 18), date(2026, 11, 28))["series"]
        self.assertEqual((weeks[0]["start"], weeks[0]["from"]), ("2026-11-16", "2026-11-18"))  # cut to the period
        self.assertEqual(sum(r["gross"] for r in weeks), 900)
        for bad in (("custom", "day", None, None), ("1d", "day", None, None), ("7d", "hour", None, None)):
            with self.assertRaises(ValueError):
                dashboard.build(events(), NOW, bad[0], bad[1], bad[2], bad[3])


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class PeopleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        s = SimpleNamespace(vpn_day_price_rub=6)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=s),
                        patch.object(dashboard, 'get_settings', return_value=s)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_access_groups_match_the_client_list(self):
        old = datetime.now(timezone.utc) - timedelta(days=5)
        rows = [
            (1, 100, True, True, None, None),   # paid, has money
            (2, 0, True, True, None, None),     # paid, money ran out
            (3, 30, True, False, None, None),   # gift balance
            (4, 50, False, False, 1, None),     # promo / referral balance, invited
            (5, 0, False, False, None, None),   # nothing
            (6, 500, True, True, None, old),    # banned
        ]
        for uid, bal, trial, paid, ref, banned in rows:
            await self.pool.execute(
                "INSERT INTO users (telegram_id, balance_rub, trial_used, has_paid_topup, referred_by, blocked_at, created_at) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)", uid, bal, trial, paid, ref, banned, old)
        p = await dashboard.people()
        self.assertEqual((p["total"], p["banned"], p["referred"]), (6, 1, 1))
        self.assertEqual((p["active"], p["paid"], p["free"], p["trial"]), (3, 1, 1, 1))
        self.assertEqual((p["none"], p["lapsed"], p["none_pct"]), (3, 2, 50.0))
        for group, ids in (("paid", [1]), ("lapsed", [2, 6]), ("trial", [3]), ("free", [4])):
            items, total = await db.admin_list_users("", 50, 0, {"access": group})
            self.assertEqual(sorted(i["telegram_id"] for i in items), ids, group)
        with self.assertRaises(ValueError):
            await db.admin_list_users("", 50, 0, {"access": "vip"})


if __name__ == "__main__":
    unittest.main()
