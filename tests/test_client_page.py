"""The client list and the client page: balance runway, status order, the referrals filter and the page's endpoints.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg
from aiohttp.test_utils import make_mocked_request

from app import admin, db, fees

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


class RunwayTest(unittest.TestCase):
    def test_days_left(self):
        r = db.balance_runway(100, 2, 6, now=NOW)  # 12 ₽ a day
        self.assertEqual(r["balance_days"], 8)
        self.assertEqual(r["balance_until"], (NOW + timedelta(days=8)).isoformat())
        self.assertEqual(db.balance_runway(5, 1, 6, now=NOW)["balance_days"], 0)
        self.assertEqual(db.balance_runway(-30, 1, 6, now=NOW)["balance_days"], 0)

    def test_nothing_is_charged(self):
        empty = {"balance_days": None, "balance_until": None}
        self.assertEqual(db.balance_runway(100, 0, 6), empty)  # no devices
        self.assertEqual(db.balance_runway(100, 3, 6, paused=True), empty)


def request(path, telegram_id):
    return make_mocked_request("GET", path, match_info={"telegram_id": str(telegram_id)})


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class ClientDatabaseTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        s = SimpleNamespace(vpn_day_price_rub=6, bot_username="rm_bot", topup_rub_for_code=lambda code: 150)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=s),
                        patch.object(admin, 'get_settings', return_value=s), patch('app.keyboards.get_settings', return_value=s),
                        patch.object(admin, '_authed', return_value=True),
                        patch.object(fees, 'rates', return_value=fees.validate_fees({"sbp": {"percent": 2}}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        old = datetime.now(timezone.utc) - timedelta(days=30)
        rows = [  # id, balance, paid, ref, blocked, bot blocked, deleted, registered days ago
            (1, 120, True, None, None, None, None, 30),
            (2, 0, False, 1, None, None, None, 20),
            (3, 50, False, 1, old, None, None, 10),
            (4, 40, False, None, None, old, None, 5),
            (5, 40, False, None, None, None, old, 1),
        ]
        for uid, bal, paid, ref, blocked, bot_blocked, deleted, ago in rows:
            await self.pool.execute(
                "INSERT INTO users (telegram_id, username, balance_rub, has_paid_topup, referred_by, blocked_at,"
                " bot_blocked_at, tg_deleted_at, created_at) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                uid, f"u{uid}", bal, paid, ref, blocked, bot_blocked, deleted, datetime.now(timezone.utc) - timedelta(days=ago))
        await self.pool.execute("INSERT INTO devices (telegram_id, title) VALUES (1, 'iPhone'), (1, 'Mac')")

    async def ids(self, extra):
        items, _ = await db.admin_list_users("", 50, 0, extra)
        return [i["telegram_id"] for i in items]

    async def test_list_fields_and_order(self):
        items, _ = await db.admin_list_users("", 50, 0, {"ids": [1]})
        u = items[0]
        self.assertTrue(u["has_access"])
        self.assertEqual((u["billable_devices"], u["balance_days"]), (2, 10))
        self.assertEqual(await self.ids({"sort": "status_asc"}), [5, 3, 4, 2, 1])  # deleted, banned, bot blocked, inactive, active
        self.assertEqual(await self.ids({"sort": "created_asc"}), [1, 2, 3, 4, 5])
        self.assertEqual(await self.ids({"invited_by": "1"}), [3, 2])

    async def test_client_page(self):
        await self.pool.execute("INSERT INTO user_events (telegram_id, kind) VALUES (2, 'cab_topup'), (2, 'bot_buy')")
        r = await admin.api_user_one(request("/admin/api/users/2", 2))
        u = json.loads(r.text)["user"]
        self.assertEqual(u["referrer"]["username"], "u1")
        self.assertEqual(u["ref_link"], "https://t.me/rm_bot?start=ref_2")
        self.assertEqual(u["activity_count"], 1)
        self.assertEqual((await admin.api_user_one(request("/admin/api/users/9", 9))).status, 404)


    async def test_avatar_without_bot(self):
        admin._avatars.pop(1, None)
        r = await admin.api_user_avatar(request("/admin/api/users/1/avatar", 1))  # the panel runs without a bot
        self.assertEqual(r.status, 404)
        admin._avatars.pop(1, None)


if __name__ == "__main__":
    unittest.main()
