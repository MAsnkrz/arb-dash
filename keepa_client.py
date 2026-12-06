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


TOKENS_LEFT = None   # last known Keepa token balance (for logs)


def _request(endpoint: str, params: dict, max_waits: int = 6) -> dict | None:
    """GET a Keepa endpoint. If Keepa says we're out of tokens (HTTP 429),
    wait for the refill and retry instead of treating it as 'no data'."""
    global TOKENS_LEFT
    params["key"] = KEEPA_KEY
    for attempt in range(max_waits + 1):
        try:
            r = requests.get(f"{KEEPA_BASE}/{endpoint}", params=params, timeout=30)
        except Exception as exc:
            log.error("Keepa %s error: %s", endpoint, exc)
            time.sleep(5)
            continue
        try:
            body = r.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and "tokensLeft" in body:
            TOKENS_LEFT = body.get("tokensLeft")
        if r.status_code == 429:
            wait = max(int(body.get("refillIn", 0) or 0) / 1000, 5) + 2
            log.warning("Keepa out of tokens (left=%s) — waiting %.0fs for refill", TOKENS_LEFT, wait)
            time.sleep(min(wait, 120))
            continue
        if not r.ok:
            log.error("Keepa %s HTTP %s: %s", endpoint, r.status_code, str(body)[:200])
            return None
        return body
    log.error("Keepa %s: still out of tokens after %d waits", endpoint, max_waits)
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

    # stats=90 gives current lowest FBA / Buy Box / New prices and the seller
    # count at no extra cost, so we don't request the offer list (which costs
    # ~6 tokens per 10 offers). Product lookup = ~1 token.
    data = _request("product", {
        "domain": DOMAIN,
        "code": ean,
        "stats": 90,
        "buybox": 1,   # +2 tokens: current Buy Box price (offer list not needed)
    })
    if not data or not data.get("products"):
        return None

    # One EAN can match several listings (often a dead duplicate first).
    # Parse them all and keep the one that has a price and the best rank.
    results = []
    for p in data["products"] or []:
        try:
            r = _parse_product(p or {})
        except Exception as exc:   # one odd listing must never kill the scan
            log.warning("Keepa parse error for %s: %s", (p or {}).get("asin"), exc)
            continue
        if r:
            results.append(r)
    if not results:
        return None
    results.sort(key=lambda r: (r["bsr"] is None, r["bsr"] or 0, -(r["monthly_sales"] or 0)))
    return results[0]


def _parse_product(prod: dict) -> dict | None:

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

    csv   = prod.get("csv") or []
    stats = prod.get("stats", {}) or {}
    current = stats.get("current") or []

    def current_price(idx):
        """Current price for a Keepa price type from stats.current (pence -> £)."""
        val = current[idx] if len(current) > idx else -1
        return round(val / 100, 2) if val and val > 0 else None

    # Keepa price types: 0 Amazon, 1 lowest New, 10 lowest New FBA, 18 Buy Box
    fba_price    = current_price(10)
    buybox_price = current_price(18)
    if not buybox_price:
        bb = stats.get("buyBoxPrice", -1) or -1
        buybox_price = round(bb / 100, 2) if bb > 0 else None
    new_price    = current_price(1) or keepa_price(csv, 1)
    amz_price    = current_price(0) or keepa_price(csv, 0)

    # Profit is worked out on the lowest FBA offer; fall back if nobody sells FBA
    for sell, sell_source in ((fba_price, "Lowest FBA"), (buybox_price, "Buy Box"),
                              (new_price, "Lowest New"), (amz_price, "Amazon")):
        if sell:
            break
    else:
        return None

    bsr_arr = prod.get("salesRanks") or {}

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
    # Number of NEW offers: current value of Keepa's COUNT_NEW series (type 11)
    count_new = current[11] if len(current) > 11 else -1
    num_sellers = count_new if count_new and count_new > 0 else (stats.get("offerCountNew") or 0)

    # Category
    category_tree = prod.get("categoryTree") or []
    category = category_tree[-1].get("name", "") if category_tree else ""

    # FBA fee estimate (Keepa sometimes provides it)
    fba_fee = None
    fee_data = prod.get("fbaFees") or {}
    if fee_data:
        pick_fee = fee_data.get("pickAndPackFee", 0) or 0
        fba_fee  = round(pick_fee / 100, 2) if pick_fee > 0 else None

    return {
        "asin":          prod.get("asin"),
        "title":         prod.get("title") or "",
        "amazon_price":  sell,
        "bsr":           bsr,
        "monthly_sales": monthly,
        "sellers":       num_sellers,
        "category":      category,
        "fba_fee":       fba_fee,   # None if Keepa didn't return it
        "amazon_selling": amz_price is not None,
        "sell_source":   sell_source,
        "fba_price":     fba_price,
        "buybox_price":  buybox_price,
        "category_path": " > ".join(c.get("name", "") for c in category_tree if isinstance(c, dict)),
    }
