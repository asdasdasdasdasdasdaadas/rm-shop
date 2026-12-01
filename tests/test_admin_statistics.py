import unittest
from datetime import timedelta, datetime, date, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from app import db

class PaySoonStatisticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_counts_online_users_near_zero_or_on_trust(self):
        pool = SimpleNamespace(fetchrow=AsyncMock(return_value={'total': 4, 'low_balance': 3, 'trust': 2}))
        with patch.object(db, '_pool_req', return_value=pool):
            result = await db.admin_pay_soon_counts(6)
        self.assertEqual(result, {'days': 3, 'day_price_rub': 6, 'total': 4, 'low_balance': 3, 'trust': 2})
        sql, horizon = pool.fetchrow.call_args.args
        self.assertEqual(horizon, 18)
        self.assertIn('first_online_at IS NOT NULL', sql)
        self.assertIn('trust_loans', sql)
        self.assertIn("COALESCE(d.kind, '') <> 'router'", sql)
        self.assertIn('billing_paused_at IS NULL', sql)

    async def test_lists_people_soonest_balance_first(self):
        pool = SimpleNamespace(fetch=AsyncMock(return_value=[{
            'telegram_id': 7,
            'username': 'ann',
            'first_name': 'Анна',
            'balance_rub': 12,
            'devices': 1,
            'trust_open': True,
            'trust_amount': 18,
            'due_at': datetime(2026, 10, 4, 9, tzinfo=timezone.utc),
            'low_balance': True,
        }]))
        with patch.object(db, '_pool_req', return_value=pool):
            people = await db.admin_list_pay_soon(6)
        self.assertEqual(people[0]['telegram_id'], 7)
        self.assertEqual(people[0]['days_left'], 2.0)
        self.assertEqual(people[0]['reason'], 'Баланс заканчивается · Обещанный платёж')
        self.assertEqual(pool.fetch.call_args.args[1], 18)
        self.assertIn('ORDER BY', pool.fetch.call_args.args[0])


class AdminStatisticsTest(unittest.IsolatedAsyncioTestCase):
    async def test_moscow_days_zero_fill_and_separate_currencies(self):
        pool = SimpleNamespace(fetch=AsyncMock(side_effect=[[
            {'day': date(2026, 9, 27), 'kind': 'payments', 'code': '', 'value': 3},
            {'day': date(2026, 9, 27), 'kind': 'rub', 'code': '', 'value': 200},
            {'day': date(2026, 9, 27), 'kind': 'rub_plan', 'code': 'topup_250', 'value': 1},
            {'day': date(2026, 9, 27), 'kind': 'stars', 'code': '', 'value': 70},
            {'day': date(2026, 9, 21), 'kind': 'registered', 'code': '', 'value': 3},
            {'day': date(2026, 9, 15), 'kind': 'registered', 'code': '', 'value': 4},
        ], [
            {'kind': 'registered', 'code': '', 'value': 4},
            {'kind': 'payments', 'code': '', 'value': 1},
            {'kind': 'rub', 'code': '', 'value': 100},
        ]]), fetchrow=AsyncMock(return_value={'traffic_bytes': 100, 'devices_total': 2}))
        settings = SimpleNamespace(topup_rub_for_code=lambda c: {'topup_250': 250}[c])
        with patch.object(db, '_pool_req', return_value=pool), patch.object(db, 'get_settings', return_value=settings), patch.object(db, '_utc_now', return_value=datetime(2026, 9, 26, 22, tzinfo=timezone.utc)):
            result = await db.admin_statistics(7)
        self.assertEqual(len(result['series']), 7)
        self.assertEqual(result['series'][0]['day'], '2026-09-21')
        self.assertEqual(result['series'][-1]['day'], '2026-09-27')
        self.assertEqual(result['series'][1]['payments'], 0)
        self.assertEqual(result['totals']['rub'], 450)
        self.assertEqual(result['totals']['payments'], 3)
        self.assertEqual(result['totals']['stars'], 70)
        self.assertEqual(result['totals']['registered'], 3)
        sql, start, end = pool.fetch.call_args_list[0].args
        # one query covers both periods: the week before starts on 14.09 Moscow time
        self.assertEqual(start.astimezone(timezone.utc).isoformat(), '2026-09-13T21:00:00+00:00')
        self.assertEqual(result['from'], '2026-09-21T00:00:00+03:00')
        self.assertEqual(result['previous']['series'][1]['registered'], 4)
        self.assertEqual(result['series'][0]['registered'], 3)
        # previous totals stop at the same moment of the day, a week earlier
        _, prev_start, prev_end = pool.fetch.call_args_list[1].args
        self.assertEqual(prev_end, end - timedelta(days=7))
        self.assertEqual(result['previous']['totals']['registered'], 4)
        self.assertEqual(result['previous']['totals']['rub'], 100)
        self.assertIn("status = 'granted'", sql)
        self.assertIn('COALESCE(paid_at, created_at)', sql)
        self.assertIn('ton_orders', sql)
        self.assertIn('device_births', sql)
        self.assertIn('at >= $1 AND at < $2', sql)

    async def test_unsupported_period_rejected_before_database(self):
        with patch.object(db, '_pool_req') as pool:
            for days in (0, -7, 9999):
                with self.assertRaises(ValueError):
                    await db.admin_statistics(days)
            pool.assert_not_called()

    async def test_endpoint_authentication_and_period_validation(self):
        from app import admin
        from aiohttp import web
        request = SimpleNamespace(query={'days': 'invalid'})
        with patch.object(admin, '_need_auth', return_value=None), patch.object(db, 'admin_statistics', new_callable=AsyncMock) as fetch:
            response = await admin.api_statistics(request)
            self.assertEqual(response.status, 400)
            fetch.assert_not_called()
        denied = web.json_response({'ok': False}, status=401)
        with patch.object(admin, '_need_auth', return_value=denied), patch.object(db, 'admin_statistics', new_callable=AsyncMock) as fetch:
            response = await admin.api_statistics(request)
            self.assertEqual(response.status, 401)
            fetch.assert_not_called()
