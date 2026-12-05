from decimal import Decimal, InvalidOperation
from typing import Any
import logging
from app.config import get_settings
from app.rollypay import RollyPayClient, RollyPayError


logger = logging.getLogger(__name__)

class PaymentError(Exception):
    pass

def amount_problem(order: dict, payment: dict | None) -> str | None:
    """Why a paid RollyPay transaction must not credit this order, or None when it may.

    RollyPay reports `amount` in kopecks with `currency` RUB, as we asked. Orders made before the
    amount was stored, and transactions that carry no RUB amount, are taken as they are."""
    expected = (order or {}).get("amount_kop")
    payment = payment or {}
    if not expected or payment.get("amount") is None:
        return None
    currency = str(payment.get("currency") or "RUB").upper()
    if currency != "RUB":
        logger.warning("RollyPay order %s paid in %s, amount not compared", order.get("order_id"), currency)
        return None
    try:
        paid = int(payment["amount"])
    except (TypeError, ValueError):
        return f"непонятная сумма {payment.get('amount')!r}"
    if paid < int(expected):
        return f"оплачено {paid / 100:.2f} ₽ вместо {int(expected) / 100:.2f} ₽"
    return None


def kopecks(amount_rub: Any) -> int:
    try:
        value = Decimal(str(amount_rub).replace(",", ".").replace(" ", ""))
    except InvalidOperation as exc:
        raise ValueError("Некорректная сумма") from exc
    result = int((value * 100).to_integral_value())
    if result <= 0:
        raise ValueError("Некорректная сумма")
    return result


class PaymentClient:
    def __init__(self):
        self.rolly = RollyPayClient() if get_settings().rub_pay_configured else None

    async def create_payment(self, **params):
        if not self.rolly:
            raise PaymentError("Касса RollyPay не настроена")
        try:
            result = await self.rolly.create_payment(**params)
        except RollyPayError as exc:
            raise PaymentError(str(exc)) from exc
        if result.get("payment_id"):
            result["payment_id"] = "rolly:" + str(result["payment_id"])
        return result

    async def get_payment(self, payment_id):
        if not self.rolly or not payment_id.startswith("rolly:"):
            raise PaymentError("Неизвестный платёж")
        try:
            result = await self.rolly.get_payment(payment_id.removeprefix("rolly:"))
            if result.get("status") in {"paid", "succeeded"}:
                if result.get("test") or result.get("currency", result.get("payment_currency")) != "RUB":
                    raise PaymentError("Неподходящий режим или валюта платежа")
                result["amount"] = kopecks(result["amount"])
        except (RollyPayError, ValueError, KeyError) as exc:
            raise PaymentError(str(exc)) from exc
        return result

    async def aclose(self):
        if self.rolly:
            await self.rolly.aclose()
