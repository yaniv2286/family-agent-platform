"""Deterministic financial logic. The LLM never computes numbers."""
import os
from dataclasses import dataclass, field
from typing import List

from .config import BuyBox

MIN_DOWN_PCT = 0.25
FIRPTA_RATE = 0.15


def sf_price_premium() -> float:
    return float(os.getenv("LAND_SF_PRICE_PREMIUM", "1.15"))


@dataclass
class OfferResult:
    ok: bool
    offer: float = 0.0
    reasons: List[str] = field(default_factory=list)


def compute_offer(fmv: float, asking: float, box: BuyBox) -> OfferResult:
    reasons = []
    if asking is None or asking > box.max_asking:
        reasons.append("asking_above_max")
    if fmv is None or fmv < box.fmv_min or fmv > box.fmv_max:
        reasons.append("fmv_out_of_range")
    if reasons:
        return OfferResult(ok=False, reasons=reasons)

    offer = round(fmv * box.offer_pct_target, -2)
    offer = min(max(offer, box.offer_min), box.offer_max)
    offer = min(offer, asking)

    if offer < box.offer_min:
        reasons.append("offer_below_min")
    elif fmv and not (box.offer_pct_min <= offer / fmv <= box.offer_pct_max):
        reasons.append("offer_pct_out_of_range")
    return OfferResult(ok=not reasons, offer=offer if not reasons else 0.0,
                       reasons=reasons)


def enforce_down_payment_floor(down_pct: float) -> float:
    return max(down_pct, MIN_DOWN_PCT)


def seller_finance_exit(sale_price: float, down_pct: float = 0.30,
                        annual_rate: float = 0.105,
                        term_months: int = 48) -> dict:
    if down_pct < MIN_DOWN_PCT:
        raise ValueError(
            f"down_pct {down_pct} below FIRPTA floor {MIN_DOWN_PCT}")
    if not (36 <= term_months <= 60):
        raise ValueError(
            f"term_months {term_months} outside allowed range 36..60")

    down_payment = sale_price * down_pct
    financed = sale_price - down_payment
    r = annual_rate / 12.0
    monthly_payment = financed * r / (1 - (1 + r) ** (-term_months))
    total_paid = monthly_payment * term_months
    total_interest = total_paid - financed
    firpta_withholding = FIRPTA_RATE * sale_price
    return {
        "sale_price": sale_price,
        "down_pct": down_pct,
        "down_payment": down_payment,
        "financed": financed,
        "annual_rate": annual_rate,
        "term_months": term_months,
        "monthly_payment": monthly_payment,
        "total_interest": total_interest,
        "firpta_withholding": firpta_withholding,
        "firpta_covered": down_payment >= firpta_withholding,
    }


def target_sf_price(fmv: float) -> float:
    return round(fmv * sf_price_premium(), -2)
