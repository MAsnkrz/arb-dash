"""
Keepa HTTP API wrapper.
Uses the same endpoints as the MCP tool but via direct HTTP so the
dash can run on Railway without the MCP layer.
"""
import os, time, logging, requests

log = logging.getLogger(__name__)

KEEPA_KEY  = os.environ.get("KEEPA_API_KEY", "")
KEEPA_BASE = "https://api.keepa.com"
DOMAIN     = 2   # amazon.co.uk


def configure(api_key: str):
    """Override the API key at runtime (e.g. from DB settings)."""
    global KEEPA_KEY
    if api_key:
        KEEPA_KEY = api_key


def _request(endpoint: str, params: dict) -> dict | None:
    params["key"] = KEEPA_KEY
    try:
        r = requests.get(f"{KEEPA_BASE}/{endpoint}", params=params, timeout=20)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        log.error("Keepa %s error: %s", endpoint, exc)
        return None


def lookup_by_ean(ean: str) -> dict | None:
    """
    Look up a product by EAN on amazon.co.uk.
    Returns a simplified dict with the fields we need, or None.
    """
    if not KEEPA_KEY:
        log.warning("KEEPA_API_KEY not set — skipping Keepa lookup")
        return None
    if not ean:
        return None

    data = _request("product", {
        "domain": DOMAIN,
        "code": ean,
        "stats": 90,
        "offers": 20,
        "rating": 0,
    })
    if not data or not data.get("products"):
        return None

    prod = data["products"][0]

    # Current NEW price (index 1 in Keepa's csv array)
    def keepa_price(csv_arr, idx=1):
        """Extract latest price from Keepa's sparse CSV array."""
        if not csv_arr or len(csv_arr) <= idx:
            return None
        arr = csv_arr[idx]
        if not arr:
            return None
        # Last value
        val = arr[-1] if arr else -1
        return round(val / 100, 2) if val > 0 else None

    csv       = prod.get("csv", [])
    new_price = keepa_price(csv, 1)   # NEW offers
    amz_price = keepa_price(csv, 0)   # Amazon price

    sell = new_price or amz_price
    if sell is None:
        return None

    stats = prod.get("stats", {})
    bsr_arr = prod.get("salesRanks", {})

    # BSR — take the minimum (most specific category rank)
    bsr = None
    if isinstance(bsr_arr, dict):
        vals = []
        for cat_data in bsr_arr.values():
            if isinstance(cat_data, list) and len(cat_data) >= 2:
                v = cat_data[-1]
                if v > 0:
                    vals.append(v)
        bsr = min(vals) if vals else None

    # Estimate monthly sales from drops_90 / 3
    drops90 = stats.get("outOfStockPercentageInInterval", {})
    # Keepa doesn't give drops directly in this endpoint — use rank heuristic
    # or the stats.monthlySold if available
    monthly = prod.get("monthlySold") or 0

    # Number of NEW sellers
    num_sellers = prod.get("stats", {}).get("offerCountNew", 0) or 0

    # Category
    category_tree = prod.get("categoryTree", [])
    category = category_tree[-1].get("name", "") if category_tree else ""

    # FBA fee estimate (Keepa sometimes provides it)
    fba_fee = None
    fee_data = prod.get("fbaFees", {})
    if fee_data:
        pick_fee = fee_data.get("pickAndPackFee", 0) or 0
        fba_fee  = round(pick_fee / 100, 2) if pick_fee > 0 else None

    return {
        "asin":          prod.get("asin"),
        "title":         prod.get("title", ""),
        "amazon_price":  sell,
        "bsr":           bsr,
        "monthly_sales": monthly,
        "sellers":       num_sellers,
        "category":      category,
        "fba_fee":       fba_fee,   # None if Keepa didn't return it
        "amazon_selling": amz_price is not None,
        "category_path": " > ".join(c.get("name", "") for c in category_tree if isinstance(c, dict)),
    }
