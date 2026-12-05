"""«Финансы → Платежи» (app/payments_admin.py): архивная касса, RollyPay, Stars and TON in one list, paid or not.
The database tests need TEST_DATABASE_URL (a disposable database)."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asyncpg
from aiohttp.test_utils import make_mocked_request

from app import admin, db, fees, payments_admin

DSN = os.environ.get('TEST_DATABASE_URL')


@unittest.skipUnless(DSN, 'TEST_DATABASE_URL is not set')
class PaymentsListTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
        self.addAsyncCleanup(self.pool.close)
        await self.pool.execute('DROP SCHEMA public CASCADE; CREATE SCHEMA public')
        await self.pool.execute(db.SCHEMA_PATH.read_text(encoding='utf-8'))
        s = SimpleNamespace(topup_rub_for_code=lambda code: 150)
        for patcher in (patch.object(db, '_pool', self.pool), patch.object(payments_admin, 'get_settings', return_value=s),
                        patch.object(admin, '_authed', return_value=True),
                        patch.object(fees, 'rates', return_value=fees.validate_fees({"sbp": {"percent": 2}}))):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.pool.execute("INSERT INTO users (telegram_id, username, first_name) VALUES (1, 'nika', 'Ника'), (2, 'max', NULL)")
        await self.pool.execute("""INSERT INTO pay_orders (order_id, telegram_id, plan_code, status, amount_kop, method, payment_id, created_at, paid_at, fail_notice_at) VALUES
            ('paid', 1, 'b100', 'granted', 10000, 'sbp', 'cis:a', NOW() - INTERVAL '2 days', NOW() - INTERVAL '2 days', NULL),
            ('wait', 1, 'b200', 'created', 20000, 'card', 'cis:b', NOW() - INTERVAL '5 minutes', NULL, NULL),
            ('left', 1, 'b200', 'created', 20000, 'sbp', 'cis:c', NOW() - INTERVAL '10 days', NULL, NULL),
            ('gone', 2, 'b300', 'expired', 30000, 'sbp', 'cis:d', NOW() - INTERVAL '1 day', NULL, NULL),
            ('short', 2, 'b300', 'mismatch', 30000, 'sbp', 'cis:e', NOW() - INTERVAL '1 day', NULL, NULL),
            ('declined', 2, 'b300', 'created', 30000, 'sbp', 'cis:f', NOW() - INTERVAL '1 hour', NULL, NOW()),
            ('old', 2, 'b500', 'granted', NULL, NULL, '9afeca3e-c4ce', NOW() - INTERVAL '60 days', NOW() - INTERVAL '60 days', NULL)""")
        await self.pool.execute("""INSERT INTO payment_receipts (payment_key, telegram_id, plan_code, amount, first_payment, referral_enabled, first_bonus_rub)
            VALUES ('order:paid', 1, 'b100', 100, TRUE, FALSE, 35)""")
        await self.pool.execute("""INSERT INTO ton_orders (order_id, telegram_id, rub, nano, rate_rub, status, valid_until, paid_nano, credited_rub, paid_at) VALUES
            ('VPN-1', 2, 300, 1000000000, 300, 'paid', NOW() + INTERVAL '1 hour', 1000000000, 300, NOW()),
            ('VPN-2', 2, 300, 1000000000, 300, 'pending', NOW() - INTERVAL '1 hour', NULL, NULL, NULL),
            ('VPN-3', 2, 300, 1000000000, 300, 'pending', NOW() + INTERVAL '1 hour', NULL, NULL, NULL)""")
        await self.pool.execute("INSERT INTO payments (telegram_id, plan_code, stars, telegram_payment_id) VALUES (1, 'b150', 100, 'tg1')")

    async def test_every_payment_with_its_state(self):
        d = await payments_admin.listing(limit=50)
        self.assertEqual(d["total"], 11)  # nothing unpaid is hidden
        states = {i["key"]: i["state"] for i in d["items"]}
        self.assertEqual(states, {
            "order:paid": "paid", "order:wait": "pending", "order:left": "cancelled", "order:gone": "cancelled",
            "order:short": "error", "order:declined": "error", "order:old": "paid",
            "ton:VPN-1": "paid", "ton:VPN-2": "cancelled", "ton:VPN-3": "pending", "stars:tg1": "paid"})
        self.assertEqual(d["counts"], {"paid": 4, "pending": 2, "cancelled": 3, "error": 2})
        rows = {i["key"]: i for i in d["items"]}
        self.assertEqual((rows["order:old"]["provider"], rows["order:old"]["rub"], rows["order:old"]["estimated"]), ("rollypay", 150, True))
        self.assertEqual((rows["order:paid"]["bonus_rub"], rows["order:paid"]["bonus_kind"], rows["order:paid"]["fee_rub"]), (35, "first", 2))
        self.assertEqual(rows["order:wait"]["fee_rub"], 0)  # unpaid: no fee
        self.assertEqual((rows["order:wait"]["method_label"], rows["order:wait"]["rub"]), ("Карта", 200))
        self.assertEqual((rows["stars:tg1"]["native"], rows["stars:tg1"]["provider_label"]), (100, "Telegram Stars"))
        self.assertEqual(rows["ton:VPN-1"]["native"], 1)
        self.assertEqual(d["paid_rub"], 100 + 300 + 150 + 150)  # old RollyPay and Stars count at the plan price

    async def test_filters_and_sort(self):
        ids = lambda d: [i["key"] for i in d["items"]]
        self.assertEqual((await payments_admin.listing(state="error"))["total"], 2)
        self.assertEqual((await payments_admin.listing(state="granted"))["total"], 4)  # older links
        self.assertEqual((await payments_admin.listing(provider="ton"))["total"], 3)
        self.assertEqual((await payments_admin.listing(user="1"))["total"], 4)
        self.assertEqual(ids(await payments_admin.listing(q="@nika", state="pending")), ["order:wait"])
        self.assertEqual(ids(await payments_admin.listing(q="#VPN-2")), ["ton:VPN-2"])
        self.assertEqual(ids(await payments_admin.listing(sort="date_asc", limit=1)), ["order:old"])
        self.assertEqual(ids(await payments_admin.listing(sort="amount_desc", limit=1)), ["ton:VPN-1"])
        for bad in ({"state": "x"}, {"provider": "paypal"}, {"user": "@a"}, {"start": "01.11.2026"}, {"sort": "id"}):
            with self.assertRaises(ValueError):
                await payments_admin.listing(**bad)

    async def test_endpoints(self):
        r = await admin.api_orders(make_mocked_request("GET", "/admin/api/orders?status=paid&provider=legacy"))
        self.assertEqual(json.loads(r.text)["total"], 1)  # the old RollyPay payment is its own provider
        r = await admin.api_orders(make_mocked_request("GET", "/admin/api/orders?status=nope"))
        self.assertEqual(r.status, 400)
        r = await admin.api_order_one(make_mocked_request("GET", "/", match_info={"key": "ton:VPN-1"}))
        item = json.loads(r.text)["item"]
        self.assertEqual((item["state_label"], item["rate_rub"], item["username"]), ("Оплачен", 300, "max"))
        r = await admin.api_order_one(make_mocked_request("GET", "/", match_info={"key": "order:none"}))
        self.assertEqual(r.status, 404)


if __name__ == "__main__":
    unittest.main()
