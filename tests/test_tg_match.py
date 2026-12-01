"""People who came from a Telegram Ads ad with a plain /start are tied to it by time (app/tg_match.py).
Needs TEST_DATABASE_URL (a disposable database)."""
import os
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch

import asyncpg

from app import db, tg_match

DSN = os.environ.get('TEST_DATABASE_URL')
NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)
T = lambda minutes: NOW - timedelta(minutes=minutes)  # noqa: E731


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class MatchTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        p = patch.object(db, '_pool', self.pool)
        p.start()
        self.addCleanup(p.stop)
        await self.pool.execute("INSERT INTO ad_links (id, slug, title) VALUES (1, 'art', 'A'), (2, 'tech', 'B'), (3, 'calm', 'C')")
        await self.pool.execute("INSERT INTO tg_ads (ad_id, ad_link_id) VALUES (10, 1), (20, 2), (30, 3), (40, NULL)")
        stats = [(10, T(300), 1), (10, T(200), 2), (20, T(200), 1), (10, T(100), 1), (30, T(100), 1),
                 (40, T(50), 1), (10, T(5000), 1)]
        await self.pool.executemany("INSERT INTO tg_ad_stats (ad_id, ts, actions) VALUES ($1, $2, $3)", stats)

    async def add(self, tid, at, link=None, payload='', via='start', ref=None):
        await self.pool.execute("""INSERT INTO users (telegram_id, created_at, ad_link_id, first_start_payload, first_entry_via, referred_by)
                                   VALUES ($1, $2, $3, $4, $5, $6)""", tid, at, link, payload, via, ref)

    async def links(self):
        return {r["telegram_id"]: (r["ad_link_id"], r["ad_link_via"])
                for r in await self.pool.fetch("SELECT telegram_id, ad_link_id, ad_link_via FROM users")}

    async def test_plain_start_goes_to_the_ad_with_a_free_start(self):
        await self.add(1, T(300) + timedelta(minutes=3))             # art had a start, nobody tied: theirs
        await self.add(2, T(200) + timedelta(minutes=1), link=1)     # came by the link: takes one of art's two
        await self.add(3, T(200) + timedelta(minutes=2))             # art and tech both free at once: no guessing
        await self.add(4, T(100) - timedelta(seconds=30))            # same: art and calm at once
        await self.add(5, T(300) + timedelta(minutes=4))             # art's only start there is already taken by 1
        await self.add(6, T(50) + timedelta(minutes=1))              # the ad has no link
        await self.add(7, T(300) + timedelta(minutes=2), ref=99)     # came by a referral link
        await self.add(8, T(300) + timedelta(minutes=2), via='app')  # opened the app, not /start
        await self.add(9, T(300) + timedelta(minutes=10))            # too late for the slot
        await self.add(10, T(5000))                                  # older than the statistics
        self.assertEqual(await tg_match.run(NOW), 1)
        got = await self.links()
        self.assertEqual(got[1], (1, 'time'))
        self.assertEqual(got[2], (1, None))
        for tid in (3, 4, 5, 6, 7, 8, 9, 10):
            self.assertEqual(got[tid][0], None, tid)
        self.assertEqual(await tg_match.run(NOW), 0)   # nothing twice

    async def test_the_second_free_start_of_a_slot(self):
        await self.add(1, T(200) + timedelta(seconds=10))
        await self.add(2, T(200) + timedelta(minutes=2))
        await self.add(3, T(200) + timedelta(minutes=3))
        await self.pool.execute("DELETE FROM tg_ad_stats WHERE ad_id = 20")   # only art at that moment, 2 starts
        self.assertEqual(await tg_match.run(NOW), 2)
        got = await self.links()
        self.assertEqual([got[t] for t in (1, 2, 3)], [(1, 'time'), (1, 'time'), (None, None)])


if __name__ == "__main__":
    unittest.main()
