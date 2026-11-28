"""A/B test of the start gift's length against a real schema. Needs TEST_DATABASE_URL (a disposable database)."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg

from app import db, gift_test

DSN = os.environ.get('TEST_DATABASE_URL')


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class GiftLengthTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        self.settings = SimpleNamespace(vpn_day_price_rub=6, trial_days=3, trial_enabled=True)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=self.settings),
                        patch('app.config.get_settings', return_value=self.settings)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def users(self, ids, started="NOW()"):
        for uid in ids:
            await self.pool.execute(f"INSERT INTO users (telegram_id, bot_started_at) VALUES ($1, {started})", uid)

    async def test_outside_a_test_the_gift_is_as_before(self):
        await self.users([1])
        self.assertEqual(await gift_test.gift_days(1), 3)
        self.assertEqual(await gift_test.gift_rub(1), 18)
        self.assertIsNone(await self.pool.fetchval("SELECT arm FROM gift_len_arms"))

    async def test_long_must_be_longer(self):
        with self.assertRaises(ValueError):
            await gift_test.start(3)
        with self.assertRaises(ValueError):
            await gift_test.start(31)

    async def test_groups_days_and_results(self):
        await self.users([900], "NOW() - INTERVAL '1 day'")  # came before the test: stays out
        await gift_test.start()
        with self.assertRaises(ValueError):
            await gift_test.start()
        await self.users(range(1, 61))
        rub = {uid: await gift_test.gift_rub(uid) for uid in range(1, 61)}
        arms = dict(await self.pool.fetch("SELECT telegram_id, arm FROM gift_len_arms"))
        self.assertEqual(len(arms), 60)
        self.assertTrue(10 < sum(a == 'long' for a in arms.values()) < 50)
        for uid, arm in arms.items():
            self.assertEqual(rub[uid], 42 if arm == 'long' else 18, uid)
        self.assertEqual(await gift_test.gift_rub(900), 18)
        self.assertIsNone(await self.pool.fetchval("SELECT arm FROM gift_len_arms WHERE telegram_id=900"))

        # The promise stays after the test stops; someone who already took the gift is never assigned.
        long_uid = next(u for u, a in arms.items() if a == 'long')
        await gift_test.stop()
        self.assertEqual(await gift_test.gift_days(long_uid), 7)
        await gift_test.start(10)
        await self.users([500])
        await self.pool.execute("UPDATE users SET trial_used=TRUE WHERE telegram_id=500")
        self.assertEqual(await gift_test.gift_days(500), 3)
        self.assertIsNone(await self.pool.fetchval("SELECT arm FROM gift_len_arms WHERE telegram_id=500"))

        # Results: a gift, a gift that ran out and a payment after it in the long group.
        await self.pool.execute("UPDATE users SET trial_used=TRUE, first_online_at=NOW(), balance_exhausted_at=NOW() "
                                "WHERE telegram_id=$1", long_uid)
        await self.pool.execute("INSERT INTO billing_events (telegram_id, kind, amount) VALUES ($1, 'trial', 42)", long_uid)
        await self.pool.execute("INSERT INTO payment_receipts (telegram_id, payment_key, plan_code, amount, first_payment, referral_enabled) "
                                "VALUES ($1, 'k1', 'b50', 50, TRUE, FALSE)",
                                long_uid)
        data = await gift_test.overview()
        first = next(i for i in data['items'] if not i['running'])
        long = next(a for a in first['arms'] if a['arm'] == 'long')
        self.assertEqual((long['days'], long['payers'], long['paid_after_end'], long['rub'], long['gift_rub']),
                         (7, 1, 1, 50, 42))
        self.assertEqual(long['label'], 'B · 7 дней')
        self.assertTrue(first['verdicts'])


if __name__ == "__main__":
    unittest.main()
