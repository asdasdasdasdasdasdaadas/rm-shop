"""«Статистика» on a real database: deleted devices stay in the history, TON payments count, and rubles are
the amounts paid (the plan's price only when the payment kept none). Needs TEST_DATABASE_URL."""
import os
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import db

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
DAY = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class SourcesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        s = SimpleNamespace(topup_rub_for_code=lambda code: {'b500': 500}.get(code, 0))
        for p in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=s),
                  patch.object(db, '_utc_now', return_value=NOW)):
            p.start()
            self.addCleanup(p.stop)
        await self.pool.execute("INSERT INTO users (telegram_id, created_at) VALUES (1, $1)", DAY)

    async def day(self):
        d = await db.admin_statistics(7)
        return next(p for p in d['series'] if p['day'] == '2026-11-30')

    async def test_deleted_devices_stay_counted(self):
        await self.pool.execute("""INSERT INTO devices (telegram_id, title, kind, created_at) VALUES
            (1, 'a', 'phone', $1), (1, 'b', 'phone', $1)""", DAY)
        await self.pool.execute("DELETE FROM devices WHERE title = 'a'")
        self.assertEqual((await self.day())['devices'], 2)
        # A second run of the schema (every boot) copies nothing twice.
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        self.assertEqual((await self.day())['devices'], 2)

    async def test_ton_and_the_amount_really_paid(self):
        await self.pool.execute("""INSERT INTO pay_orders (order_id, telegram_id, plan_code, status, amount_kop, created_at, paid_at) VALUES
            ('a', 1, 'b100', 'granted', 12000, $1, $1), ('old', 1, 'b500', 'granted', NULL, $1, $1),
            ('no', 1, 'b100', 'created', 10000, $1, NULL)""", DAY)
        await self.pool.execute("""INSERT INTO ton_orders (order_id, telegram_id, rub, nano, rate_rub, status, valid_until, credited_rub, paid_at, created_at)
            VALUES ('VPN-1', 1, 300, 1, 300, 'paid', $1, 310, $1, $1), ('VPN-2', 1, 300, 1, 300, 'pending', $1, NULL, NULL, $1)""", DAY)
        day = await self.day()
        self.assertEqual((day['payments'], day['rub']), (3, 120 + 500 + 310))


if __name__ == "__main__":
    unittest.main()
