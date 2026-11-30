"""The panel's expiry is the day the balance runs out (app/balance.sync_runway_expiry): Happ and Incy show it
as «days left». The database test needs TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import asyncpg

from app import balance, db
from app.remnawave import RemnawaveError

DSN = os.environ.get('TEST_DATABASE_URL')
BILLED = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
LEASE = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)  # the 3-day lease from 1 Dec, 09:30


def row(i=1, balance_rub=60, devices=1, expire=LEASE, billed=BILLED):
    return {"id": i, "telegram_id": 7, "remnawave_id": 100 + i, "remnawave_uuid": f"u{i}",
            "last_billed_at": billed, "expire_at": expire, "balance_rub": balance_rub, "devices": devices}


class RunwayTest(unittest.TestCase):
    def test_days_the_balance_covers(self):
        # 60 ₽ at 6 ₽ a day: the paid day plus 10 more, from the moment of the charge, at noon UTC.
        self.assertEqual(balance.runway_expire(BILLED, 60, 1, 6, LEASE), datetime(2026, 12, 12, 12, tzinfo=timezone.utc))
        self.assertEqual(balance.runway_expire(BILLED, 60, 2, 6, LEASE), datetime(2026, 12, 7, 12, tzinfo=timezone.utc))
        self.assertEqual(balance.runway_expire(BILLED, 5, 1, 6, LEASE), LEASE)  # never shorter than the lease
        self.assertEqual(balance.runway_expire(BILLED.replace(tzinfo=None), 0, 0, 6, LEASE), LEASE)

    def test_which_devices_move(self):
        far = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
        targets = balance.runway_targets([
            row(1),                                   # 10 days covered, panel says 3: raise
            row(2, expire=far),                       # already right: leave
            row(3, balance_rub=6),                    # on the lease: the keepalive's
            row(4, balance_rub=0, expire=far),        # money gone since: back to the lease
            row(5, expire=None),
        ], 6, LEASE)
        self.assertEqual({k: [r["id"] for r in v] for k, v in targets.items()}, {far: [1, 5], LEASE: [4]})


class SyncTest(unittest.IsolatedAsyncioTestCase):
    async def run_sync(self, rows, rw):
        with patch.object(balance.db, "flag_on", AsyncMock(return_value=False)), \
             patch.object(balance.db, "devices_for_runway", AsyncMock(return_value=rows)), \
             patch.object(balance.db, "mark_devices_billed", AsyncMock()) as marked, \
             patch.object(balance, "get_settings", return_value=SimpleNamespace(vpn_day_price_rub=6)), \
             patch.object(balance, "_lease_until", return_value=LEASE):
            n = await balance.sync_runway_expiry(rw, 7)
        return n, marked

    async def test_bulk_then_one_by_one(self):
        far = datetime(2026, 12, 12, 12, tzinfo=timezone.utc)
        rw = SimpleNamespace(bulk_update_users=AsyncMock(), set_panel_expire=AsyncMock())
        n, marked = await self.run_sync([row(1), row(2)], rw)
        self.assertEqual(n, 2)
        rw.bulk_update_users.assert_awaited_once_with([101, 102], {"status": "ACTIVE", "expireAt": "2026-12-12T12:00:00.000Z"}, uuids=["u1", "u2"])
        marked.assert_awaited_once_with([1, 2], expire_at=far, touch_billed=False)

        rw = SimpleNamespace(bulk_update_users=AsyncMock(side_effect=RemnawaveError("no bulk")),
                             set_panel_expire=AsyncMock(side_effect=[None, RemnawaveError("gone")]))
        n, marked = await self.run_sync([row(1), row(2)], rw)
        self.assertEqual(n, 1)  # the device the panel refused keeps its stored date
        marked.assert_awaited_once_with([1], expire_at=far, touch_billed=False)

    async def test_paused_billing_changes_nothing(self):
        rw = SimpleNamespace(bulk_update_users=AsyncMock())
        with patch.object(balance.db, "flag_on", AsyncMock(return_value=True)):
            self.assertEqual(await balance.sync_runway_expiry(rw), 0)
        rw.bulk_update_users.assert_not_awaited()


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class DevicesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        p = patch.object(db, '_pool', self.pool)
        p.start()
        self.addCleanup(p.stop)

    async def test_only_charged_devices_that_are_on(self):
        old = datetime.now(timezone.utc) - timedelta(days=1)
        await self.pool.execute("""INSERT INTO users (telegram_id, balance_rub, billing_paused_at, blocked_at) VALUES
            (1, 60, NULL, NULL), (2, 60, NOW(), NULL), (3, 60, NULL, NOW())""")
        await self.pool.execute("""INSERT INTO devices (telegram_id, title, remnawave_id, panel_status, kind, last_billed_at) VALUES
            (1, 'a', 11, 'ACTIVE', 'phone', $1), (1, 'b', 12, 'ACTIVE', 'phone', $1), (1, 'off', 13, 'DISABLED', 'phone', $1),
            (1, 'router', 14, 'ACTIVE', 'router', $1), (1, 'new', 15, 'ACTIVE', 'phone', NULL),
            (2, 'paused', 21, 'ACTIVE', 'phone', $1), (3, 'banned', 31, 'ACTIVE', 'phone', $1)""", old)
        rows = await db.devices_for_runway()
        self.assertEqual([(r["remnawave_id"], r["devices"], r["balance_rub"]) for r in rows], [(11, 2, 60), (12, 2, 60)])
        self.assertEqual(len(await db.devices_for_runway(2)), 0)


if __name__ == "__main__":
    unittest.main()
