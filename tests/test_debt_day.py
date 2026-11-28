"""«Сутки в долг»: the first empty balance keeps the VPN on a day, taken from the next top-up.
Needs TEST_DATABASE_URL (a disposable database)."""
import os
from contextlib import ExitStack
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import asyncpg

from app import balance, db, debt_day, trust

DSN = os.environ.get('TEST_DATABASE_URL')


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class DebtDayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        self.settings = SimpleNamespace(vpn_day_price_rub=6, debt_day_enabled=True, billing_bulk_chunk=100,
                                        billing_concurrency=4, billing_events_keep_days=30)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(db, 'get_settings', return_value=self.settings),
                        patch('app.config.get_settings', return_value=self.settings)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def user(self, uid, balance=0, paid=False):
        await self.pool.execute(
            "INSERT INTO users (telegram_id, bot_started_at, trial_used, balance_rub, has_paid_topup) "
            "VALUES ($1, NOW(), TRUE, $2, $3)", uid, balance, paid)
        await self.pool.execute(
            "INSERT INTO devices (telegram_id, title, remnawave_id) VALUES ($1, 'iPhone', $2)", uid, uid * 10)
        return dict(await self.pool.fetchrow("SELECT * FROM devices WHERE telegram_id=$1", uid))

    async def bill(self, rows):
        with ExitStack() as stack:
            stack.enter_context(patch.object(balance, "get_settings", return_value=self.settings))
            stack.enter_context(patch.object(balance, "_sync_router_slots", AsyncMock()))
            stack.enter_context(patch.object(balance, "_subscription_grace", AsyncMock(return_value=False)))
            stack.enter_context(patch.object(db, "devices_due_for_billing", AsyncMock(return_value=rows)))
            stack.enter_context(patch.object(db, "devices_to_retry_disable", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(db, "devices_to_reenable", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(db, "devices_needing_revive", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(db, "set_job_report", AsyncMock()))
            notify = stack.enter_context(patch.object(debt_day, "notify", AsyncMock(return_value=True)))
            ext = stack.enter_context(patch.object(balance, "_commit_extends", AsyncMock(return_value=(0, "нет"))))
            dis = stack.enter_context(patch.object(balance, "_commit_disables", AsyncMock(return_value=(0, "нет"))))
            await balance.charge_due_devices(SimpleNamespace(), None)
        paid = [d["id"] for call in ext.await_args_list for d in call.args[1]]
        off = [d["id"] for d in dis.await_args.args[1]]
        return paid, off, notify

    async def balance_of(self, uid):
        return int(await self.pool.fetchval("SELECT balance_rub FROM users WHERE telegram_id=$1", uid))

    async def test_first_empty_balance_lends_a_day_once(self):
        device = await self.user(1)
        paid, off, notify = await self.bill([device])
        self.assertEqual((paid, off), ([device["id"]], []))
        notify.assert_awaited_once_with(None, 1, 6)
        self.assertEqual(await self.balance_of(1), 0)
        loan = await self.pool.fetchrow("SELECT * FROM trust_loans WHERE telegram_id=1")
        self.assertEqual((loan["kind"], loan["amount"]), ("debt_day", 6))

        # A day later the debt is taken (the balance goes below zero, no second message) and the VPN switches off.
        await self.pool.execute("UPDATE trust_loans SET due_at=NOW() - INTERVAL '1 day'")
        bot = SimpleNamespace(send_message=AsyncMock())
        with patch.object(trust, "send_funnel_message", AsyncMock()) as sent:
            await trust.collect_due_trusts(bot)
        sent.assert_not_awaited()
        self.assertEqual(await self.balance_of(1), -6)
        paid, off, notify = await self.bill([device])
        self.assertEqual((paid, off), ([], [device["id"]]))
        notify.assert_not_awaited()

        # A top-up of 50 ₽ covers the debt first.
        await db.add_balance_rub(1, 50)
        self.assertEqual(await self.balance_of(1), 44)

    async def test_not_for_people_who_paid_or_with_money(self):
        payer = await self.user(2, paid=True)
        paid, off, notify = await self.bill([payer])
        self.assertEqual((paid, off), ([], [payer["id"]]))
        notify.assert_not_awaited()
        self.assertIsNone(await debt_day.take(3, 6))  # unknown person
        await self.user(4, balance=10)
        self.assertIsNone(await debt_day.take(4, 6))  # enough money for the day

    async def test_switch_off(self):
        device = await self.user(5)
        self.settings.debt_day_enabled = False
        paid, off, _ = await self.bill([device])
        self.assertEqual((paid, off), ([], [device["id"]]))
        self.assertIsNone(await self.pool.fetchval("SELECT id FROM trust_loans"))

    async def test_an_open_promise_blocks_it(self):
        await self.user(6)
        await self.pool.execute("INSERT INTO trust_loans (telegram_id, amount, due_at) VALUES (6, 30, NOW() + INTERVAL '1 day')")
        self.assertIsNone(await debt_day.take(6, 6))


if __name__ == "__main__":
    unittest.main()
