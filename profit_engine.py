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


# ── Lead filters (editable on the Settings page) ─────────────────────────────
# Stored in the settings table as strings. 0 / blank = filter switched off.
FILTER_DEFAULTS = {
    "min_roi":            "0.15",    # fraction (0.15 = 15%)
    "min_profit":         "1.00",    # £
    "max_bsr":            "300000",  # 0 = no limit
    "min_margin":         "0",       # fraction of sell price
    "min_monthly_sales":  "0",       # Keepa monthlySold estimate
    "max_sellers":        "0",       # number of NEW offers on the listing
    "min_sell_price":     "0",       # £ Amazon sell price
    "max_sell_price":     "0",       # £ Amazon sell price
    "max_cost":           "0",       # £ buy price inc. VAT
    "exclude_amazon":     "0",       # "1" = skip listings Amazon sells on
    "exclude_categories": "",        # comma-separated words, matched on category path
}


def load_filters(settings: dict) -> dict:
    """Turn stored settings strings into typed filter values."""
    def num(key, cast=float):
        try:
            return cast(float(settings.get(key) or FILTER_DEFAULTS[key]))
        except (TypeError, ValueError):
            return cast(float(FILTER_DEFAULTS[key]))
    def frac(key):  # older saves may hold a percentage (15) instead of a fraction (0.15)
        v = num(key)
        return v / 100 if v > 2 else v
    words = settings.get("exclude_categories", FILTER_DEFAULTS["exclude_categories"]) or ""
    return {
        "min_roi":            frac("min_roi"),
        "min_profit":         num("min_profit"),
        "max_bsr":            num("max_bsr", int),
        "min_margin":         frac("min_margin"),
        "min_monthly_sales":  num("min_monthly_sales", int),
        "max_sellers":        num("max_sellers", int),
        "min_sell_price":     num("min_sell_price"),
        "max_sell_price":     num("max_sell_price"),
        "max_cost":           num("max_cost"),
        "exclude_amazon":     str(settings.get("exclude_amazon", "0")) in ("1", "true", "on"),
        "exclude_categories": [w.strip().lower() for w in words.split(",") if w.strip()],
    }


def describe_filters(f: dict) -> str:
    parts = [f"ROI≥{f['min_roi']*100:.0f}%", f"profit≥£{f['min_profit']:.2f}"]
    if f["max_bsr"]:            parts.append(f"BSR≤{f['max_bsr']:,}")
    if f["min_margin"]:         parts.append(f"margin≥{f['min_margin']*100:.0f}%")
    if f["min_monthly_sales"]:  parts.append(f"sales≥{f['min_monthly_sales']}/mo")
    if f["max_sellers"]:        parts.append(f"sellers≤{f['max_sellers']}")
    if f["min_sell_price"]:     parts.append(f"sell≥£{f['min_sell_price']:.2f}")
    if f["max_sell_price"]:     parts.append(f"sell≤£{f['max_sell_price']:.2f}")
    if f["max_cost"]:           parts.append(f"cost≤£{f['max_cost']:.2f}")
    if f["exclude_amazon"]:     parts.append("no Amazon")
    if f["exclude_categories"]: parts.append("excl: " + ", ".join(f["exclude_categories"]))
    return " | ".join(parts)


def check_filters(calc: dict, kdata: dict, f: dict) -> str | None:
    """Return None if the product passes every filter, else a short reason."""
    sell = kdata.get("amazon_price") or 0
    bsr = kdata.get("bsr")
    if calc["roi"] < f["min_roi"]:
        return f"ROI {calc['roi']*100:.1f}% < {f['min_roi']*100:.0f}%"
    if calc["profit"] < f["min_profit"]:
        return f"profit £{calc['profit']:.2f} < £{f['min_profit']:.2f}"
    if f["max_bsr"] and bsr is not None and bsr > f["max_bsr"]:
        return f"BSR {bsr:,} > {f['max_bsr']:,}"
    if f["min_margin"] and sell:
        margin = calc["profit"] / sell
        if margin < f["min_margin"]:
            return f"margin {margin*100:.1f}% < {f['min_margin']*100:.0f}%"
    if f["min_monthly_sales"]:
        sales = kdata.get("monthly_sales") or 0
        if sales < f["min_monthly_sales"]:
            return f"sales {sales}/mo < {f['min_monthly_sales']}"
    if f["max_sellers"]:
        sellers = kdata.get("sellers") or 0
        if sellers > f["max_sellers"]:
            return f"{sellers} sellers > {f['max_sellers']}"
    if f["min_sell_price"] and sell < f["min_sell_price"]:
        return f"sell £{sell:.2f} < £{f['min_sell_price']:.2f}"
    if f["max_sell_price"] and sell > f["max_sell_price"]:
        return f"sell £{sell:.2f} > £{f['max_sell_price']:.2f}"
    if f["max_cost"] and calc["cost_inc"] > f["max_cost"]:
        return f"cost £{calc['cost_inc']:.2f} > £{f['max_cost']:.2f}"
    if f["exclude_amazon"] and kdata.get("amazon_selling"):
        return "Amazon sells this"
    if f["exclude_categories"]:
        path = (kdata.get("category_path") or kdata.get("category") or "").lower()
        for w in f["exclude_categories"]:
            if w in path:
                return f"excluded category ({w})"
    return None
