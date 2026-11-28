"""Payment system fees (app/fees.py) and how finance shows the money after them."""
from datetime import date, datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import fees, finance, revenue, shop_config

RATES = fees.validate_fees({"sbp": {"percent": 2}, "card": {"percent": 3, "fixed_rub": 5},
                            "stars": {"star_rub": 1.2}, "ton": {"percent": 1}})
SETTINGS = SimpleNamespace(topup_rub_for_code=lambda code: {"b100": 100, "s50": 90}.get(code, 0))


def pay(uid, day, rub, currency="RUB", native=None, method=None, plan="b100", n=[0]):
    n[0] += 1
    return {"id": f"f{n[0]}", "telegram_id": uid, "at": datetime(day.year, day.month, day.day, 9, tzinfo=timezone.utc),
            "currency": currency, "native": rub if native is None and currency == "RUB" else native,
            "rub": rub, "plan_code": plan, "method": method}


class FeesTest(unittest.TestCase):
    def test_rates_are_checked(self):
        self.assertEqual(fees.validate_fees(None)["sbp"], {"percent": 0.0, "fixed_rub": 0.0, "star_rub": 0.0})
        self.assertEqual(fees.validate_fees({"sbp": {"percent": "2,5"}})["sbp"]["percent"], 2.5)
        for bad in ({"sbp": {"percent": 101}}, {"card": {"fixed_rub": -1}}, {"sbp": {"percent": "x"}}, []):
            with self.assertRaises(ValueError):
                fees.validate_fees(bad)
        self.assertFalse(fees.configured(fees.validate_fees(None)))
        self.assertTrue(fees.configured(RATES))

    def test_fee_per_method(self):
        self.assertEqual(fees.fee_rub(500, "sbp", r=RATES), 10)
        self.assertEqual(fees.fee_rub(500, "card", r=RATES), 20)
        self.assertEqual(fees.fee_rub(3, "card", r=RATES), 3)  # never more than the payment
        self.assertEqual(fees.fee_rub(90, "stars", 50, RATES), 30)  # 90 ₽ plan, 50 Stars bring 60 ₽
        self.assertEqual(fees.fee_rub(0, "sbp", r=RATES), 0)
        self.assertEqual(fees.method_of("RUB", None), "sbp")  # old orders had no method: SBP was the only one
        self.assertEqual((fees.method_of("XTR", None), fees.method_of("TON", None)), ("stars", "ton"))

    def test_cispay_rates(self):
        caps = {"payment_methods": [{"payment_method": "SBP", "system_fee_percent": 350},
                                    {"payment_method": "CARD", "system_fee_percent": 600}, {"payment_method": "QR"}]}
        self.assertEqual(fees.from_cispay(caps), {"sbp": 3.5, "card": 6.0})

    def test_saved_with_the_shop_settings(self):
        body = {**shop_config.snapshot()["values"], "payment_fees": {"sbp": {"percent": 2}}}
        with patch("app.live.verify_live_chat", return_value=None):
            cleaned = shop_config.validate_shop(body)
        self.assertEqual(cleaned["payment_fees"]["sbp"]["percent"], 2)
        self.assertEqual(cleaned["payment_fees"]["ton"]["percent"], 0)


class MetricsAfterFeesTest(unittest.TestCase):
    def events(self):
        rows = [pay(1, date(2026, 10, 10), 500, method="sbp"), pay(1, date(2026, 11, 10), 500, method="card"),
                pay(2, date(2026, 11, 20), 100),
                pay(3, date(2026, 11, 25), None, currency="XTR", native=50, plan="s50"),
                pay(4, date(2026, 11, 26), 200, currency="TON", native=0.5)]
        return fees.apply(revenue.normalize(rows, SETTINGS), RATES)

    def test_gross_and_net(self):
        today = date(2026, 11, 28)
        gross = revenue.build(self.events(), today, "all", "month")
        net = revenue.build(self.events(), today, "all", "month", basis="net")
        # Fees: 10 (SBP) + 20 (card) + 2 (SBP) + 30 (Stars) + 2 (TON) = 64 out of 1390.
        self.assertEqual((gross["kpi"]["revenue_all"], gross["kpi"]["fees_all"], gross["kpi"]["net_all"]), (1390, 64, 1326))
        self.assertEqual(net["kpi"]["revenue_all"], 1326)
        self.assertEqual(net["kpi"]["mrr"], 890 - 20 - 2 - 30 - 2)
        self.assertEqual(gross["kpi"]["fee_share"], 4.6)
        nov = {r["label"]: r for r in net["series"]}["ноя 2026"]
        self.assertEqual((nov["revenue"], nov["fees"]), (836, 54))
        by = {m["method"]: m for m in gross["methods"]}
        self.assertEqual((by["sbp"]["payments"], by["sbp"]["fee"], by["card"]["share"]), (2, 12, 4.0))
        self.assertEqual({c["currency"]: c["fee_rub"] for c in gross["currencies"]}, {"RUB": 32, "XTR": 30, "TON": 2})

    def test_one_currency_in_its_own_units(self):
        ton = revenue.build(self.events(), date(2026, 11, 28), "TON", "month", basis="net")
        self.assertEqual((ton["kpi"]["revenue_all"], ton["kpi"]["fees_all"]), (0.495, 0.005))
        with self.assertRaises(ValueError):
            revenue.build(self.events(), date(2026, 11, 28), "all", "month", basis="after")


class FinanceSummaryFeesTest(unittest.TestCase):
    def test_cards_get_net_and_fees(self):
        rows = [dict(id="r1", telegram_id=1, plan_code="b100", at=datetime(2026, 10, 28, 9, tzinfo=timezone.utc),
                     currency="RUB", amount=500, payment_number=1, method="card"),
                dict(id="s1", telegram_id=2, plan_code="s50", at=datetime(2026, 10, 28, 10, tzinfo=timezone.utc),
                     currency="XTR", amount=50, payment_number=1, method=None)]
        report = finance.payment_report(rows, date(2026, 10, 28), 1, SETTINGS, RATES)
        t = report["totals"]
        self.assertEqual((t["rub"], t["fees"], t["net"], t["fee_share"], t["star_fees_rub"]), (500, 20, 480, 4.0, 30))
        self.assertEqual([i["fee_rub"] for i in report["items"]], [20, 30])


if __name__ == "__main__":
    unittest.main()
