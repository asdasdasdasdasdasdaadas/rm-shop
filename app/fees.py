"""Payment system fees: what each way to pay keeps for itself, so finance can show the money that really arrives.

Each method has a percent of the payment and a fixed sum per payment, in rubles. Telegram Stars can instead be
counted by the rubles one Star brings on withdrawal: then the fee is the plan price minus stars × that rate.
The rates are the current ones from the settings and apply to every payment, the old ones included.
Orders made before the method was stored were all SBP (the only way to pay then).
"""
from __future__ import annotations

from typing import Any

from app.config import shop_overlay

METHODS: dict[str, str] = {
    "sbp": "СБП",
    "card": "Карта",
    "crypto": "Криптовалюта (CISPay)",
    "stars": "Telegram Stars",
    "ton": "TON",
}
CISPAY_METHODS = ("sbp", "card", "crypto")
EMPTY = {"percent": 0.0, "fixed_rub": 0.0, "star_rub": 0.0}


def _num(value: Any, lo: float, hi: float, name: str) -> float:
    try:
        n = float(str(value if value not in (None, "") else 0).replace(",", "."))
    except (TypeError, ValueError):
        raise ValueError(f"{name}: укажите число")
    if n != n or n < lo or n > hi:
        raise ValueError(f"{name}: от {lo:g} до {hi:g}")
    return round(n, 4)


def validate_fees(raw: Any) -> dict[str, dict[str, float]]:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("Комиссии: нужен объект по способам оплаты")
    out = {}
    for key, title in METHODS.items():
        item = raw.get(key) if isinstance(raw.get(key), dict) else {}
        out[key] = {
            "percent": _num(item.get("percent"), 0, 100, f"Комиссия {title}, %"),
            "fixed_rub": _num(item.get("fixed_rub"), 0, 10000, f"Комиссия {title}, ₽ за платёж"),
            "star_rub": _num(item.get("star_rub"), 0, 100, "Рублей за 1 Star") if key == "stars" else 0.0,
        }
    return out


def rates() -> dict[str, dict[str, float]]:
    try:
        return validate_fees(shop_overlay().get("payment_fees"))
    except ValueError:
        return validate_fees(None)


def configured(r: dict | None = None) -> bool:
    r = r or rates()
    return any(v["percent"] or v["fixed_rub"] or v["star_rub"] for v in r.values())


def method_of(currency: str, method: str | None) -> str:
    if currency == "XTR":
        return "stars"
    if currency == "TON":
        return "ton"
    m = (method or "sbp").strip().lower()
    return m if m in CISPAY_METHODS else "sbp"


def fee_rub(rub: float, method: str, stars: float | None = None, r: dict | None = None) -> float:
    """The fee in rubles for one payment of `rub` rubles; never more than the payment itself."""
    rub = float(rub or 0)
    if rub <= 0:
        return 0.0
    c = (r or rates()).get(method) or EMPTY
    if method == "stars" and c["star_rub"] and stars:
        fee = rub - float(stars) * c["star_rub"]
    else:
        fee = rub * c["percent"] / 100 + c["fixed_rub"]
    return round(min(rub, fee), 2)


def apply(events: list[dict], r: dict | None = None) -> list[dict]:
    """Adds method, fee_rub, net_rub and net_native to normalized payments (app/revenue.normalize)."""
    r = r or rates()
    for e in events:
        m = method_of(e["currency"], e.get("method"))
        native = float(e.get("native") or 0)
        rub = float(e.get("rub") or 0)
        fee = fee_rub(rub, m, native if m == "stars" else None, r)
        e["method"] = m
        e["fee_rub"] = fee
        e["net_rub"] = round(rub - fee, 2)
        e["net_native"] = native * (rub - fee) / rub if rub else native
    return events


def summary(events: list[dict]) -> list[dict]:
    """Fees by way to pay over the given payments."""
    out = []
    for key, title in METHODS.items():
        mine = [e for e in events if e.get("method") == key]
        if not mine:
            continue
        gross = sum(float(e["rub"] or 0) for e in mine)
        fee = sum(e["fee_rub"] for e in mine)
        out.append({"method": key, "label": title, "payments": len(mine), "gross": round(gross, 2),
                    "fee": round(fee, 2), "net": round(gross - fee, 2),
                    "share": round(fee * 100 / gross, 1) if gross else None})
    return out


def from_cispay(capabilities: dict) -> dict[str, float]:
    """Percent per CISPay method from /capabilities (system_fee_percent is in hundredths of a percent)."""
    out = {}
    for item in capabilities.get("payment_methods") or []:
        key = str(item.get("payment_method") or "").strip().lower()
        if key in CISPAY_METHODS and item.get("system_fee_percent") is not None:
            out[key] = round(int(item.get("system_fee_percent") or 0) / 100, 2)
    return out
