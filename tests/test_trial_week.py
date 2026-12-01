"""«Пробная неделя» (app/trial_week.py) against a real schema: free calendar days on every device from the first
connection, then the usual billing. Needs TEST_DATABASE_URL (a disposable database)."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import asyncpg

from app import balance, db, trial_week, web

DSN = os.environ.get('TEST_DATABASE_URL')
SETTINGS = SimpleNamespace(vpn_day_price_rub=6, trial_days=7, trial_enabled=True, billing_bulk_chunk=100,
                           billing_concurrency=2, debt_day_enabled=False, autopay_enabled=False, autopay_grace_days=0, max_devices=5)


def panel():
    names = ('bulk_refresh_lease', 'bulk_update_users', 'extend_panel_user', 'enable_panel_user',
             'disable_panel_user', 'set_panel_expire')
    return SimpleNamespace(**{n: AsyncMock() for n in names})


class ViewTest(unittest.TestCase):
    def test_waiting_running_and_ended(self):
        now = datetime(2026, 12, 2, 11, 20, tzinfo=timezone.utc)
        self.assertIsNone(trial_week.view({'trial_week_days': None}))
        waiting = trial_week.view({'trial_week_days': 7, 'trial_until': None}, now)
        self.assertTrue(waiting['waiting'])
        self.assertEqual(waiting['hours_left'], 168)
        on = trial_week.view({'trial_week_days': 7, 'trial_until': now + timedelta(days=5)}, now)
        self.assertEqual((on['active'], on['day'], on['hours_left']), (True, 3, 120))
        self.assertEqual(on['until_text'], '7 декабря, 14:20')  # Moscow time
        ended = trial_week.view({'trial_week_days': 7, 'trial_until': now - timedelta(minutes=1)}, now)
        self.assertEqual((ended['active'], ended['ended'], ended['hours_left']), (False, True, 0))

    def test_runway_counts_the_week_then_the_money(self):
        until = datetime.now(timezone.utc) + timedelta(days=3)
        local = {'trial_until': until}
        devices = [{'id': 1, 'last_billed_at': until - timedelta(hours=24)}]
        with patch.object(web, 'get_settings', return_value=SETTINGS):
            days, hours = web.balance_runway(local, devices, 12)  # 12 ₽ = 2 more days on one device
        self.assertIn(hours, (71 + 48, 72 + 48))
        self.assertEqual(days, hours // 24)
        lease = datetime.now(timezone.utc) + timedelta(days=3)
        end = balance.runway_expire(until - timedelta(hours=24), 12, 1, 6, lease, until)
        self.assertGreaterEqual(end, until + timedelta(days=2))


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class TrialWeekDbTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=3, server_settings={'timezone': 'UTC'})
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=SETTINGS),
                        patch.object(balance, 'get_settings', return_value=SETTINGS),
                        patch.object(trial_week, 'get_settings', return_value=SETTINGS),
                        patch('app.referrals.get_settings', return_value=SETTINGS),
                        patch('app.gift_test.get_settings', return_value=SETTINGS, create=True),
                        patch('app.config.get_settings', return_value=SETTINGS)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def user(self, uid, *, online=False, balance_rub=0):
        await self.pool.execute(
            """INSERT INTO users (telegram_id, bot_started_at, first_online_at, balance_rub)
               VALUES ($1, NOW(), CASE WHEN $2 THEN NOW() ELSE NULL END, $3)""", uid, online, balance_rub)

    async def device(self, uid, did, *, billed=None):
        await self.pool.execute(
            """INSERT INTO devices (id, telegram_id, title, remnawave_id, remnawave_uuid, panel_status, last_billed_at)
               VALUES ($1, $2, 'iPhone', $4, $5, 'ACTIVE', $3)""", did, uid, billed, did * 10, f"uuid-{did}")

    async def bill(self):
        rw = panel()
        with patch.object(balance, 'collect_due_trusts', AsyncMock()), \
             patch.object(balance, '_sync_router_slots', AsyncMock()):
            await balance.charge_due_devices(rw, None)
        return rw

    async def events(self, uid):
        return [(r['kind'], r['amount'], r['note']) for r in await self.pool.fetch(
            "SELECT kind, amount, note FROM billing_events WHERE telegram_id=$1 ORDER BY id", uid)]

    async def test_week_waits_for_the_first_connection_and_puts_nothing_on_the_balance(self):
        await self.user(1)
        row = await trial_week.claim(1, await db.get_user(1), source='user')
        self.assertEqual((row['trial_week_days'], row['trial_until'], row['trial_waiting_connection']), (7, None, True))
        self.assertIsNone(await trial_week.claim(1, await db.get_user(1), source='user'))  # once
        user = await db.get_user(1)
        self.assertEqual(int(user['balance_rub']), 0)
        self.assertTrue(user['trial_used'])
        self.assertEqual(await self.events(1), [('trial', 0, 'Пробная неделя: 7 дней без списаний, начнётся с первого подключения')])
        await self.device(1, 11)
        await self.bill()   # waiting: on, nothing charged, no day marked
        self.assertIsNone(await self.pool.fetchval("SELECT last_billed_at FROM devices WHERE id=11"))
        await db.claim_first_online(1)
        until = (await db.get_user(1))['trial_until']
        self.assertAlmostEqual((until - datetime.now(timezone.utc)).total_seconds(), 7 * 86400, delta=60)
        self.assertTrue(await db.user_trial_on(1))

    async def test_admin_reset_gives_a_fresh_week(self):
        await self.user(8, online=True)
        await trial_week.claim(8, await db.get_user(8), source='user')
        await self.pool.execute("UPDATE users SET trial_until=NOW() - INTERVAL '1 day', trial_mid_sent_at=NOW() WHERE telegram_id=8")
        self.assertTrue(await db.reset_trial(8))
        user = await db.get_user(8)
        self.assertEqual((user['trial_used'], user['trial_week_days'], user['trial_until'], user['trial_mid_sent_at']),
                         (False, None, None, None))
        row = await trial_week.claim(8, user, source='user')
        self.assertGreater(row['trial_until'], datetime.now(timezone.utc) + timedelta(days=6))

    async def test_someone_already_online_starts_the_week_at_once(self):
        await self.user(2, online=True)
        row = await trial_week.claim(2, await db.get_user(2), source='auto')
        self.assertFalse(row['trial_waiting_connection'])
        self.assertAlmostEqual((row['trial_until'] - datetime.now(timezone.utc)).total_seconds(), 7 * 86400, delta=60)

    async def test_free_days_on_every_device_then_billing_as_usual(self):
        await self.user(3, online=True)
        await trial_week.claim(3, await db.get_user(3), source='user')
        await self.device(3, 31)
        await self.device(3, 32)
        rw = await self.bill()
        rw.bulk_refresh_lease.assert_awaited()
        disabled = [c for c in rw.bulk_update_users.await_args_list if c.args[1].get('status') == 'DISABLED']
        self.assertEqual(disabled, [])   # nobody switched off on an empty balance
        self.assertEqual(await self.pool.fetchval(
            "SELECT COUNT(*) FROM devices WHERE telegram_id=3 AND last_billed_at > NOW() - INTERVAL '1 minute'"), 2)
        # The last day of the week: the marked day ends with the week, so the first paid day starts right then.
        await self.pool.execute("UPDATE users SET trial_until=NOW() + INTERVAL '10 hours' WHERE telegram_id=3")
        await self.pool.execute("UPDATE devices SET last_billed_at=NOW() - INTERVAL '25 hours' WHERE telegram_id=3")
        await self.bill()
        until = (await db.get_user(3))['trial_until']
        for did in (31, 32):
            billed = await self.pool.fetchval("SELECT last_billed_at FROM devices WHERE id=$1", did)
            self.assertEqual(billed, until - timedelta(hours=24))
        self.assertEqual([e[0] for e in await self.events(3)].count('pause'), 4)
        self.assertIn(balance.TRIAL_NOTE, [e[2] for e in await self.events(3)])
        self.assertEqual(int((await db.get_user(3))['balance_rub']), 0)
        # Nobody counts them as run out, and no «баланс кончился» while the week runs.
        preds = db.access_predicates(6)
        self.assertTrue(await self.pool.fetchval(f"SELECT {preds['active']} FROM users u WHERE telegram_id=3"))
        self.assertFalse(await db.claim_low_balance_notice(3))
        # The week ends: one device paid from the balance, the other switched off.
        await self.pool.execute("UPDATE users SET trial_until=NOW() - INTERVAL '1 minute', balance_rub=6 WHERE telegram_id=3")
        await self.pool.execute("UPDATE devices SET last_billed_at=NOW() - INTERVAL '25 hours' WHERE telegram_id=3")
        rw = await self.bill()
        self.assertEqual(int((await db.get_user(3))['balance_rub']), 0)
        self.assertTrue([c for c in rw.bulk_update_users.await_args_list if c.args[1].get('status') == 'DISABLED'])
        statuses = sorted(r['panel_status'] for r in await self.pool.fetch("SELECT panel_status FROM devices WHERE telegram_id=3"))
        self.assertEqual(statuses, ['ACTIVE', 'DISABLED'])
        self.assertIn("Пробная неделя закончилась", await trial_week.ended_text(3))

    async def test_old_balance_gift_is_untouched(self):
        await self.user(4, online=True)
        self.assertEqual(await db.claim_trial_balance(4, 18), 18)
        self.assertIsNone(trial_week.view(await db.get_user(4)))
        self.assertFalse(await db.user_trial_on(4))
        self.assertIsNone(await trial_week.ended_text(4))

    async def test_third_day_and_last_day_messages_once(self):
        await self.user(5, online=True)
        await self.pool.execute("""UPDATE users SET trial_used=TRUE, trial_week_days=7,
            trial_until=NOW() + INTERVAL '4 days' + INTERVAL '20 hours' WHERE telegram_id=5""")
        await self.device(5, 51)
        await self.user(6, online=True)
        await self.pool.execute("""UPDATE users SET trial_used=TRUE, trial_week_days=7,
            trial_until=NOW() + INTERVAL '10 hours' WHERE telegram_id=6""")
        await self.device(6, 61)
        await self.user(7, online=True, balance_rub=60)   # the balance carries on after the week: no warning
        await self.pool.execute("""UPDATE users SET trial_used=TRUE, trial_week_days=7,
            trial_until=NOW() + INTERVAL '10 hours' WHERE telegram_id=7""")
        await self.device(7, 71)
        sent = []

        async def send(bot, tg, body, **kw):
            sent.append((tg, kw['kind'], body))
        with patch('app.reminder_tracking.send_reminder', send), \
             patch('app.autopay.offer_ok', AsyncMock(return_value=False)), \
             patch('app.quick_pay.with_sbp', lambda markup, tg=None: markup), \
             patch('app.keyboards.cabinet_keyboard', return_value=None):
            self.assertEqual(await trial_week.send_due(None), {'mid': 1, 'last_day': 1})
            self.assertEqual(await trial_week.send_due(None), {'mid': 0, 'last_day': 0})
        self.assertEqual([(tg, kind) for tg, kind, _ in sent], [(5, 'nudge_trial_week'), (6, 'trial_week_end')])
        self.assertIn('осталось <b>5 дней</b>', sent[0][2])
        self.assertIn('пробная неделя закончится', sent[1][2])


if __name__ == '__main__':
    unittest.main()
