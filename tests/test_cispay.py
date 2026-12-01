import hashlib
import hmac
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import cispay, web as webapp
from app.config import Settings

KEY = 'cis_sec_test'


def settings(**kw):
    base = dict(cispay_shop_id='0190-shop', cispay_api_key=KEY, cispay_methods='sbp,crypto', cispay_test=False,
                cispay_api_url='https://api.cispay.app', webapp_public_url='https://vpn.test', bot_username='@frog_vpn_bot')
    base.update(kw)
    return Settings(_env_file=None, bot_token='1:x', required_channel_id='-1', required_channel_url='https://t.me/x',
                    remnawave_base_url='https://panel.test', remnawave_token='t', legal_offer_url='https://o.test',
                    legal_privacy_url='https://p.test', **base)


def signed(event):
    body = json.dumps(event, separators=(',', ':')).encode()
    return body, hmac.new(KEY.encode(), body, hashlib.sha256).hexdigest()


class HelpersTest(unittest.TestCase):
    def test_signature(self):
        body, sig = signed({'status': 'PAID'})
        self.assertTrue(cispay.verify_webhook(body, sig, KEY))
        self.assertTrue(cispay.verify_webhook(body, sig.upper(), KEY))
        self.assertFalse(cispay.verify_webhook(body + b' ', sig, KEY))
        self.assertFalse(cispay.verify_webhook(body, sig, 'other'))
        self.assertFalse(cispay.verify_webhook(body, '', KEY))

    def test_amount_in_kopecks(self):
        self.assertEqual(cispay.kopecks('150'), 15000)
        self.assertEqual(cispay.kopecks('150,49'), 15049)
        with self.assertRaises(ValueError):
            cispay.kopecks('0')

    def test_status_reads_like_the_rest_of_the_shop(self):
        from app.cispay import payment_is_paid
        paid = cispay.normalize({'id': 'abc', 'status': 'PAID', 'payment_url': 'https://pay'})
        self.assertTrue(payment_is_paid(paid))
        self.assertEqual((paid['payment_id'], paid['pay_url']), ('cis:abc', 'https://pay'))
        self.assertEqual(cispay.normalize({'status': 'EXPIRED'})['status'], 'expired')

    def test_settings_decide_which_methods_go_to_cispay(self):
        s = settings()
        self.assertEqual(s.cispay_method_set, {'sbp', 'crypto'})
        self.assertTrue(s.rub_method_ready('sbp') and s.rub_method_ready('crypto'))
        self.assertFalse(s.rub_method_ready('card'))
        self.assertTrue(settings(cispay_methods='sbp,crypto,card').rub_method_ready('card'))
        self.assertEqual(settings(cispay_methods='').cispay_method_set, set())
        self.assertEqual(settings(cispay_api_key='').cispay_method_set, set())


class ClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_create_sends_kopecks_method_and_customer(self):
        with patch.object(cispay, 'get_settings', return_value=settings()):
            client = cispay.CISPayClient()
            client._request = AsyncMock(return_value={'id': 'u1', 'status': 'PENDING', 'payment_url': 'https://pay/u1'})
            data = await client.create_payment(amount_rub='300', order_id='o1', description='VPN', customer_id='77',
                                               metadata={'plan': 'm300'}, payment_method='crypto')
        method, path = client._request.await_args.args
        body = client._request.await_args.kwargs['json']
        self.assertEqual((method, path), ('POST', '/payments'))
        self.assertEqual((body['amount'], body['currency'], body['payment_method'], body['customer_id']),
                         (30000, 'RUB', 'CRYPTO', '77'))
        self.assertEqual(body['redirect_success_url'], 'https://t.me/frog_vpn_bot')
        self.assertEqual(body['redirect_fail_url'], 'https://t.me/frog_vpn_bot')
        self.assertEqual((data['payment_id'], data['pay_url'], data['status']), ('cis:u1', 'https://pay/u1', 'pending'))

    async def test_status_strips_the_prefix(self):
        with patch.object(cispay, 'get_settings', return_value=settings()):
            client = cispay.CISPayClient()
        client._request = AsyncMock(return_value={'id': 'u1', 'status': 'PAID'})
        self.assertEqual((await client.get_payment('cis:u1'))['status'], 'paid')
        self.assertEqual(client._request.await_args.kwargs['params'], {'id': 'u1'})


class MethodsTest(unittest.IsolatedAsyncioTestCase):
    def test_method_choice(self):
        self.assertEqual(cispay.resolve_payment_method(None), 'sbp')
        self.assertEqual(cispay.resolve_payment_method('card'), 'card')
        self.assertEqual(cispay.resolve_payment_method('crypto'), 'crypto')
        for raw in ('usdt', 'unknown'):
            with self.assertRaises(ValueError):
                cispay.resolve_payment_method(raw)

    async def test_methods_outside_cispay_methods_are_refused(self):
        with patch.object(cispay, 'get_settings', return_value=settings()):
            client = cispay.CISPayClient()
            client._request = AsyncMock()
            with self.assertRaises(cispay.CISPayError):
                await client.create_payment(amount_rub='300', order_id='o', description='d', customer_id='1',
                                            payment_method='card')
        client._request.assert_not_awaited()

    async def test_old_provider_invoices_are_not_sent_to_cispay(self):
        with patch.object(cispay, 'get_settings', return_value=settings()):
            client = cispay.CISPayClient()
        client._request = AsyncMock()
        with self.assertRaises(cispay.CISPayError):
            await client.get_payment('rp-123')
        client._request.assert_not_awaited()


class WebhookTest(unittest.IsolatedAsyncioTestCase):
    def request(self, event, sig=None):
        body, good = signed(event)
        async def read():
            return body
        return SimpleNamespace(read=read, headers={'X-Signature': good if sig is None else sig},
                               app={'rw': object(), 'bot': object()})

    async def call(self, req, order, **kw):
        with patch.object(webapp, 'get_settings', return_value=settings(**kw)), \
                patch.object(webapp.db, 'get_pay_order', AsyncMock(return_value=order)), \
                patch.object(webapp.db, 'get_order_by_payment', AsyncMock(return_value=None)), \
                patch.object(webapp, 'fulfill_pay_order', AsyncMock()) as fulfill:
            resp = await webapp.cispay_webhook(req)
        return resp, fulfill

    ORDER = {'order_id': 'o1', 'payment_id': 'cis:u1', 'status': 'created'}

    async def test_paid_credits_the_order(self):
        resp, fulfill = await self.call(self.request({'id': 'u1', 'order_id': 'o1', 'status': 'PAID'}), self.ORDER)
        self.assertEqual(resp.status, 200)
        fulfill.assert_awaited_once()
        self.assertEqual(fulfill.await_args.args[0], 'o1')

    async def test_bad_signature_is_refused(self):
        resp, fulfill = await self.call(self.request({'order_id': 'o1', 'status': 'PAID'}, sig='00'), self.ORDER)
        self.assertEqual(resp.status, 403)
        fulfill.assert_not_awaited()

    async def test_nothing_to_do_without_payment(self):
        for event in ({'order_id': 'o1', 'status': 'PENDING'}, {'event': 'subscription.cancelled', 'status': 'PAID'},
                      {'order_id': 'o1', 'status': 'PAID', 'is_sandbox': True}):
            resp, fulfill = await self.call(self.request(event), self.ORDER)
            self.assertEqual(resp.status, 200)
            fulfill.assert_not_awaited()

    async def test_sandbox_counts_in_test_mode(self):
        _, fulfill = await self.call(self.request({'order_id': 'o1', 'status': 'PAID', 'is_sandbox': True}),
                                     self.ORDER, cispay_test=True)
        fulfill.assert_awaited_once()

    async def test_other_or_paid_orders_are_left_alone(self):
        for order in ({'order_id': 'o1', 'payment_id': 'rp-1', 'status': 'created'},
                      dict(self.ORDER, status='granted'), None):
            _, fulfill = await self.call(self.request({'order_id': 'o1', 'status': 'PAID'}), order)
            fulfill.assert_not_awaited()


class ShortPaymentTest(unittest.IsolatedAsyncioTestCase):
    ORDER = {'order_id': 'o1', 'payment_id': 'cis:u1', 'status': 'created', 'telegram_id': 5, 'amount_kop': 30000}

    def test_amount_rules(self):
        order = self.ORDER
        self.assertIsNone(cispay.amount_problem(order, {'amount': 30000, 'currency': 'RUB'}))
        self.assertIsNone(cispay.amount_problem(order, {'amount': 30100, 'currency': 'RUB'}))
        self.assertIn('299.00', cispay.amount_problem(order, {'amount': 29900, 'currency': 'RUB'}))
        # Orders from before the amount was stored, and transactions without a ruble amount, go through.
        self.assertIsNone(cispay.amount_problem(dict(order, amount_kop=None), {'amount': 1, 'currency': 'RUB'}))
        self.assertIsNone(cispay.amount_problem(order, {'currency': 'RUB'}))
        self.assertIsNone(cispay.amount_problem(order, {'amount': 350, 'currency': 'USD'}))

    async def test_webhook_sets_a_short_payment_aside_and_tells_admins(self):
        body, sig = signed({'id': 'u1', 'order_id': 'o1', 'status': 'PAID', 'amount': 100, 'currency': 'RUB'})
        async def read():
            return body
        bot = AsyncMock()
        req = SimpleNamespace(read=read, headers={'X-Signature': sig}, app={'rw': object(), 'bot': bot})
        from app import billing
        with patch.object(webapp, 'get_settings', return_value=settings()), \
                patch.object(billing, 'get_settings', return_value=SimpleNamespace(admin_id_set={9})), \
                patch.object(webapp.db, 'get_pay_order', AsyncMock(return_value=self.ORDER)), \
                patch.object(billing.db, 'mark_order_mismatch', AsyncMock()) as mark, \
                patch.object(webapp, 'fulfill_pay_order', AsyncMock()) as fulfill:
            resp = await webapp.cispay_webhook(req)
        self.assertEqual(resp.status, 200)
        fulfill.assert_not_awaited()
        mark.assert_awaited_once_with('o1')
        self.assertEqual(bot.send_message.await_args.args[0], 9)
        self.assertIn('1.00 ₽ вместо 300.00 ₽', bot.send_message.await_args.args[1])

    async def test_reconcile_skips_a_short_payment(self):
        from app import billing
        rp = SimpleNamespace(get_payment=AsyncMock(return_value={'status': 'paid', 'amount': 100, 'currency': 'RUB'}))
        with patch.object(billing.db, 'unpaid_cispay_orders', AsyncMock(return_value=[self.ORDER])), \
                patch.object(billing.db, 'mark_order_mismatch', AsyncMock()) as mark, \
                patch.object(billing, 'fulfill_pay_order', AsyncMock()) as fulfill:
            self.assertEqual(await billing.reconcile_cispay_orders(rp, object(), None), 0)
        fulfill.assert_not_awaited()
        mark.assert_awaited_once_with('o1')


class FailedPaymentTest(unittest.IsolatedAsyncioTestCase):
    ORDER = {'order_id': 'o1', 'payment_id': 'cis:u1', 'status': 'created', 'telegram_id': 5,
             'plan_code': 'b300', 'method': 'card'}

    async def call(self, event, *, claimed=True, order=None, bot=None):
        body, sig = signed(event)
        async def read():
            return body
        bot = bot or AsyncMock()
        req = SimpleNamespace(read=read, headers={'X-Signature': sig}, app={'rw': object(), 'bot': bot})
        with patch.object(webapp, 'get_settings', return_value=settings()), \
                patch.object(webapp.db, 'get_pay_order', AsyncMock(return_value=order or self.ORDER)), \
                patch.object(webapp.db, 'get_order_by_payment', AsyncMock(return_value=None)), \
                patch.object(webapp.db, 'claim_order_fail_notice', AsyncMock(return_value=claimed)) as claim, \
                patch.object(webapp, 'fulfill_pay_order', AsyncMock()) as fulfill, \
                patch('app.widgets_more.get_settings', return_value=SimpleNamespace(
                    plan_by_code=lambda code: {'topup_rub': 300}, brand_name='VPN')), \
                patch('app.widgets.get_settings', return_value=SimpleNamespace(brand_name='VPN', widgets_enabled=True)), \
                patch('app.keyboards.mini_app_url', return_value='https://vpn.test/app'):
            resp = await webapp.cispay_webhook(req)
        return resp, bot, claim, fulfill

    async def test_failed_payment_sends_one_widget(self):
        resp, bot, claim, fulfill = await self.call({'order_id': 'o1', 'status': 'FAILED'})
        self.assertEqual(resp.status, 200)
        claim.assert_awaited_once_with('o1')
        fulfill.assert_not_awaited()
        method = bot.await_args.args[0]
        self.assertEqual(method.__api_method__, 'sendWidget')
        self.assertEqual(json.loads(method.chat_data), {'a': 300, 'm': 'card'})
        texts = [b.text for row in method.reply_markup.inline_keyboard for b in row]
        self.assertEqual(texts, ['Попробовать снова', 'Поддержка'])

    async def test_repeated_or_late_failures_stay_quiet(self):
        _, bot, _, _ = await self.call({'order_id': 'o1', 'status': 'FAILED'}, claimed=False)
        bot.assert_not_awaited()
        _, bot, claim, _ = await self.call({'order_id': 'o1', 'status': 'FAILED'}, order=dict(self.ORDER, status='granted'))
        claim.assert_not_awaited()
        bot.assert_not_awaited()

    async def test_expired_invoice_sends_nothing(self):
        _, bot, claim, _ = await self.call({'order_id': 'o1', 'status': 'EXPIRED'})
        claim.assert_not_awaited()
        bot.assert_not_awaited()

    async def test_old_telegram_gets_text(self):
        bot = AsyncMock(side_effect=RuntimeError('no widgets'))
        bot.send_message = AsyncMock()
        await self.call({'order_id': 'o1', 'status': 'FAILED'}, bot=bot)
        self.assertIn('не прошла', bot.send_message.await_args.args[1])


class ReconcileTest(unittest.IsolatedAsyncioTestCase):
    async def test_paid_invoices_without_webhook_are_credited(self):
        from app import billing
        orders = [{'order_id': 'paid', 'payment_id': 'cis:1'}, {'order_id': 'gone', 'payment_id': 'cis:2'},
                  {'order_id': 'wait', 'payment_id': 'cis:3'}, {'order_id': 'err', 'payment_id': 'cis:4'}]
        answers = {'cis:1': {'status': 'paid'}, 'cis:2': {'status': 'expired'}, 'cis:3': {'status': 'pending'}}

        async def get_payment(pid):
            if pid not in answers:
                raise cispay.CISPayError('timeout')
            return answers[pid]
        rp = SimpleNamespace(get_payment=get_payment)
        with patch.object(billing.db, 'unpaid_cispay_orders', AsyncMock(return_value=orders)), \
                patch.object(billing.db, 'mark_order_expired', AsyncMock()) as expired, \
                patch.object(billing, 'fulfill_pay_order', AsyncMock(return_value={'ok': 1})) as fulfill:
            self.assertEqual(await billing.reconcile_cispay_orders(rp, object(), None), 1)
        self.assertEqual([c.args[0] for c in fulfill.await_args_list], ['paid'])
        expired.assert_awaited_once_with('gone')

    async def test_nothing_without_cispay(self):
        from app import billing
        self.assertEqual(await billing.reconcile_cispay_orders(None, object(), None), 0)


if __name__ == '__main__':
    unittest.main()
