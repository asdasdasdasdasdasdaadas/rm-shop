"""«⚡ Оплатить 50 ₽ через СБП»: the invoice is created right in the chat."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app import quick_pay


def settings(sbp=True, **kw):
    base = dict(balance_topup_min=50, balance_topup_step=50, balance_topup_max=100000, vpn_day_price_rub=6,
                brand_name="Лягушка VPN")
    base.update(kw)
    s = SimpleNamespace(**base)
    s.rub_method_ready = lambda m: sbp and m == "sbp"
    s.plan_by_code = lambda code: ({"title": f"{code[1:]} рублей", "rub_str": f"{int(code[1:]):.2f}",
                                    "topup_rub": int(code[1:])} if code.startswith("b") else None)
    return s


class QuickPayTest(unittest.IsolatedAsyncioTestCase):
    def patches(self, s, methods=("sbp", "card")):
        return (patch("app.config.get_settings", return_value=s),
                patch("app.pay_methods.public_pay_methods", return_value=[{"id": m} for m in methods]))

    def test_button_only_with_sbp(self):
        a, b = self.patches(settings())
        with a, b:
            btn = quick_pay.button(1)
            self.assertEqual((btn.text, btn.callback_data), ("⚡ Оплатить 50 ₽ через СБП", "sbp:50"))
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Меню", callback_data="profile")]])
            self.assertEqual([r[0].text for r in quick_pay.with_sbp(kb, 1).inline_keyboard],
                             ["⚡ Оплатить 50 ₽ через СБП", "Меню"])
        a, b = self.patches(settings(sbp=False))
        with a, b:
            self.assertIsNone(quick_pay.button(1))
        a, b = self.patches(settings(), methods=("card",))
        with a, b:
            self.assertIsNone(quick_pay.button(1))

    async def test_invoice_is_created_for_sbp_and_reused(self):
        rp = SimpleNamespace(create_payment=AsyncMock(return_value={"pay_url": "https://pay/1", "payment_id": "cis:1"}))
        a, b = self.patches(settings())
        with a, b, patch.object(quick_pay, "_fresh_invoice", AsyncMock(return_value=None)), \
                patch.object(quick_pay.db, "save_pay_order", AsyncMock()) as saved:
            self.assertEqual(await quick_pay.sbp_invoice(rp, 7, 50), "https://pay/1")
        kwargs = rp.create_payment.await_args.kwargs
        self.assertEqual((kwargs["amount_rub"], kwargs["payment_method"]), ("50.00", "sbp"))
        self.assertEqual(saved.await_args.args[:3], (kwargs["order_id"], 7, "b50"))
        self.assertEqual(saved.await_args.kwargs["amount_kop"], 5000)
        with a, b, patch.object(quick_pay, "_fresh_invoice", AsyncMock(return_value="https://pay/old")):
            self.assertEqual(await quick_pay.sbp_invoice(rp, 7, 50), "https://pay/old")
        self.assertEqual(rp.create_payment.await_count, 1)

    async def test_bad_amounts_and_no_sbp(self):
        rp = SimpleNamespace(create_payment=AsyncMock())
        a, b = self.patches(settings())
        with a, b:
            for rub in (0, 10, 75):
                with self.assertRaises(ValueError):
                    await quick_pay.sbp_invoice(rp, 7, rub)
        a, b = self.patches(settings(sbp=False))
        with a, b:
            with self.assertRaises(ValueError):
                await quick_pay.sbp_invoice(rp, 7, 50)
        rp.create_payment.assert_not_awaited()

    async def test_fresh_invoice_rules(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        user = {"checkout_payment_id": "cis:1", "checkout_url": "https://pay/1", "checkout_started_at": now}
        order = {"status": "created", "method": "sbp", "plan_code": "b50"}
        with patch.object(quick_pay.db, "get_user", AsyncMock(return_value=user)), \
                patch.object(quick_pay.db, "get_order_by_payment", AsyncMock(return_value=order)):
            self.assertEqual(await quick_pay._fresh_invoice(7, "b50"), "https://pay/1")
            self.assertIsNone(await quick_pay._fresh_invoice(7, "b100"))
            user["checkout_started_at"] = now - timedelta(minutes=30)
            self.assertIsNone(await quick_pay._fresh_invoice(7, "b50"))
            user["checkout_started_at"] = now
            order["status"] = "granted"
            self.assertIsNone(await quick_pay._fresh_invoice(7, "b50"))


class FunnelButtonTest(unittest.TestCase):
    def test_quick_topup_starts_with_sbp(self):
        from app import funnel_board
        s = settings()
        with patch("app.config.get_settings", return_value=s), \
                patch("app.pay_methods.public_pay_methods", return_value=[{"id": "sbp"}]), \
                patch("app.keyboards.mini_app_url", return_value="https://cab.test/app"):
            kb = funnel_board.markup(["topup_quick", "menu"], 1)
        texts = [[b.text for b in row] for row in kb.inline_keyboard]
        self.assertEqual(texts[0], ["⚡ Оплатить 50 ₽ через СБП"])
        self.assertEqual(texts[1], ["Пополнить 50 ₽", "Пополнить 200 ₽"])


if __name__ == "__main__":
    unittest.main()
