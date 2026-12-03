"""Profit engine — mirrors the formula used by the FBA analyser bot."""

MIN_ROI    = 0.15   # 15 %
MIN_PROFIT = 1.00   # £1.00
MAX_BSR    = 300_000

MIN_REF_FEE = 0.30  # Amazon minimum referral fee

DIGITAL_FEE_PCT = 0.007   # 0.7 % digital services fee


def ref_pct_for(sell_price: float, is_health_beauty: bool = True) -> float:
    if is_health_beauty:
        return 0.08 if sell_price <= 10.0 else 0.15
    return 0.15


def calculate(cost_ex_vat: float, sell_price: float, fba_fee: float,
              is_health_beauty: bool = True) -> dict:
    """
    Returns a dict with all profit engine outputs.
    All prices in GBP.
    """
    cost_inc = round(cost_ex_vat * 1.20, 2)
    ref_pct  = ref_pct_for(sell_price, is_health_beauty)
    ref_fee  = max(round(sell_price * ref_pct, 2), MIN_REF_FEE)
    dig_fee  = round(sell_price * DIGITAL_FEE_PCT, 2)
    total_fees = round(ref_fee + fba_fee + dig_fee, 2)

    vat_on_sale  = round(sell_price / 6, 2)
    vat_on_cost  = round(cost_inc / 6, 2)
    vat_on_fees  = round(total_fees * 0.20, 2)
    vat_due      = round(vat_on_sale - vat_on_cost - vat_on_fees, 2)

    profit = round(sell_price - cost_inc - total_fees - vat_on_fees - vat_due, 2)
    roi    = round(profit / cost_inc, 4) if cost_inc > 0 else 0.0

    return {
        "cost_inc":   cost_inc,
        "ref_pct":    ref_pct,
        "ref_fee":    ref_fee,
        "fba_fee":    fba_fee,
        "dig_fee":    dig_fee,
        "total_fees": total_fees,
        "vat_due":    vat_due,
        "profit":     profit,
        "roi":        roi,
    }


def is_profitable(result: dict, bsr: int | None,
                  min_roi: float | None = None,
                  min_profit: float | None = None,
                  max_bsr: int | None = None) -> bool:
    _min_roi    = min_roi    if min_roi    is not None else MIN_ROI
    _min_profit = min_profit if min_profit is not None else MIN_PROFIT
    _max_bsr    = max_bsr    if max_bsr    is not None else MAX_BSR
    if result["roi"] < _min_roi:
        return False
    if result["profit"] < _min_profit:
        return False
    if bsr is not None and bsr > _max_bsr:
        return False
    return True
