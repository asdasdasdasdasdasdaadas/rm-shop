"""Finance «Метрики»: MRR, ARPPU, LTV, churn and cohorts, per currency (app/revenue.py).
The database test needs TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import db, revenue

DSN = os.environ.get('TEST_DATABASE_URL')
TODAY = date(2026, 11, 28)
SETTINGS = SimpleNamespace(topup_rub_for_code=lambda code: {"b100": 100, "s50": 90}.get(code, 0))


def pay(uid, day, rub, currency="RUB", native=None, plan="b100", n=[0]):
    n[0] += 1
    return {"id": f"x{n[0]}", "telegram_id": uid, "at": datetime(day.year, day.month, day.day, 9, tzinfo=timezone.utc),
            "currency": currency, "native": rub if native is None and currency == "RUB" else native,
            "rub": rub, "plan_code": plan}


def events():
    rows = [
        pay(1, date(2026, 9, 10), 100), pay(1, date(2026, 10, 10), 200), pay(1, date(2026, 11, 10), 300),
        pay(2, date(2026, 9, 20), 100),  # paid once, then left
        pay(3, date(2026, 10, 5), 500), pay(3, date(2026, 11, 20), 100),
        pay(4, date(2026, 11, 25), None, currency="XTR", native=50, plan="s50"),  # Stars: rubles from the plan
        pay(5, date(2026, 11, 26), 120, currency="TON", native=0.0123),
    ]
    return revenue.normalize(rows, SETTINGS)


class MetricsTest(unittest.TestCase):
    def test_all_currencies_in_rubles(self):
        m = revenue.build(events(), TODAY, "all", "month")
        by = {r["label"]: r for r in m["series"]}
        self.assertEqual((by["сен 2026"]["revenue"], by["сен 2026"]["payers"], by["сен 2026"]["new"]), (200, 2, 2))
        self.assertEqual((by["окт 2026"]["revenue"], by["окт 2026"]["new"], by["окт 2026"]["returning"]), (700, 1, 1))
        self.assertEqual(by["окт 2026"]["churn_pay"], 50.0)  # user 2 paid in September, not in October
        self.assertIsNone(by["ноя 2026"]["churn_pay"])  # November is still going
        self.assertTrue(by["ноя 2026"]["partial"])
        k = m["kpi"]
        # The last 30 days: 30.10–28.11 → 300 + 100 + 90 (Stars by plan) + 120 (TON) from 4 people.
        self.assertEqual((k["mrr"], k["payers_30"], k["arppu_30"]), (610, 4, 152.5))
        self.assertEqual((k["payers_all"], k["revenue_all"], k["ltv_real"]), (5, 1510, 302))
        self.assertEqual(k["estimated"], 1)
        self.assertEqual(k["repeat_share"], 40.0)
        self.assertEqual([c["currency"] for c in m["currencies"]], ["RUB", "XTR", "TON"])

    def test_one_currency_counts_its_own_units_and_payers(self):
        ton = revenue.build(events(), TODAY, "TON", "month")
        self.assertEqual((ton["unit"], ton["kpi"]["mrr"], ton["kpi"]["payers_all"]), ("TON", 0.0123, 1))
        stars = revenue.build(events(), TODAY, "XTR", "month")
        self.assertEqual((stars["kpi"]["revenue_all"], stars["unit"]), (50, "Stars"))
        rub = revenue.build(events(), TODAY, "RUB", "month")
        self.assertEqual(rub["kpi"]["payers_all"], 3)
        self.assertTrue(revenue.build([], TODAY, "RUB", "month")["empty"])
        with self.assertRaises(ValueError):
            revenue.build(events(), TODAY, "USD", "month")

    def test_cohorts_and_ltv_curve(self):
        m = revenue.build(events(), TODAY, "RUB", "month")
        sep = next(c for c in m["cohorts"] if c["label"] == "сен 2026")
        self.assertEqual(sep["size"], 2)
        self.assertEqual([c["paid_pct"] for c in sep["cells"]], [100.0, 50.0, 50.0])
        self.assertEqual([c["ltv"] for c in sep["cells"]], [100.0, 200.0, 350.0])
        self.assertTrue(sep["cells"][-1]["partial"])
        self.assertIsNone(sep["cells"][1]["used_pct"])  # online days were not collected then

    def test_usage_churn_only_where_online_days_exist(self):
        online = {1: {date(2026, 11, 17)}, 3: {date(2026, 11, 18), date(2026, 11, 24)}}
        m = revenue.build(events(), TODAY, "RUB", "week", online, date(2026, 11, 16))
        weeks = {r["period"]: r for r in m["series"]}
        self.assertIsNone(weeks["2026-11-16"]["churn_use"])  # the week before it is unknown
        self.assertIsNone(weeks["2026-11-23"]["churn_use"])  # still going
        m = revenue.build(events(), date(2026, 12, 1), "RUB", "week", online, date(2026, 11, 16))
        w = {r["period"]: r for r in m["series"]}["2026-11-23"]
        # Online or paid in 16–22.11: users 1 and 3; in 23–29.11 user 3 was online, user 1 was not.
        self.assertEqual((w["base_use"], w["churned_use"], w["churn_use"]), (2, 1, 50.0))

    def test_periods(self):
        self.assertEqual(revenue.back(date(2026, 2, 1), "month", 3), date(2025, 11, 1))
        self.assertEqual(revenue.next_period(date(2026, 12, 1), "month"), date(2027, 1, 1))
        self.assertEqual(revenue.period_of(date(2026, 11, 28), "week"), date(2026, 11, 23))
        self.assertEqual(revenue.periods_between(date(2026, 9, 1), date(2026, 11, 1), "month"), 2)


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class MetricsDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(revenue, 'get_settings', return_value=SETTINGS)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def test_every_way_to_pay_is_counted(self):
        await self.pool.execute("INSERT INTO users (telegram_id) VALUES (1), (2), (3)")
        await self.pool.execute("INSERT INTO pay_orders (order_id, telegram_id, plan_code, payment_id, pay_url, status, "
                                "paid_at, amount_kop) VALUES ('o1', 1, 'b100', 'cis:1', '', 'granted', NOW(), 25000), "
                                "('o2', 1, 'b100', 'cis:2', '', 'created', NOW(), 9900)")
        await self.pool.execute("INSERT INTO ton_orders (order_id, telegram_id, rub, nano, rate_rub, status, valid_until, "
                                "paid_nano, credited_rub, paid_at) VALUES ('t1', 2, 150, 1500000000, 100, 'paid', NOW(), "
                                "1500000000, 150, NOW())")
        await self.pool.execute("INSERT INTO payments (telegram_id, plan_code, stars, telegram_payment_id) "
                                "VALUES (3, 's50', 50, 'tg1')")
        await self.pool.execute("INSERT INTO autopay (telegram_id, subscription_id, status, amount_rub, interval_days) "
                                "VALUES (1, 's1', 'active', 300, 30)")
        m = await revenue.overview("all", "month")
        self.assertEqual((m["kpi"]["mrr"], m["kpi"]["payers_30"], m["kpi"]["mrr_autopay"]), (250 + 150 + 90, 3, 300))
        ton = await revenue.overview("TON", "week")
        self.assertEqual(ton["kpi"]["revenue_all"], 1.5)
        with self.assertRaises(ValueError):
            await revenue.overview("all", "day")


if __name__ == "__main__":
    unittest.main()
