"""
Very Cosmetics scraper — verycosmetics.co.uk (Shopify wholesale store)

Uses Shopify's public JSON endpoints:
  - new_arrivals: /collections/new-arrivals/products.json (paged, 250 per page)
  - full:         /products.json (whole catalogue)
Prices on the site are per unit and EX VAT ("VAT (20%) added at checkout").
Barcodes (EAN) are not in the listing JSON, so they come from
/products/<handle>.json — only for products whose EAN we don't already know.
Site notes: £100 minimum order; items are sold in pack-size multiples.
"""
import time, logging
import requests
from scrapers.base import BaseScraper, RawProduct

log = logging.getLogger(__name__)

BASE = "https://www.verycosmetics.co.uk"
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "application/json",
})


def _get_json(url: str, retries: int = 4):
    for attempt in range(retries):
        try:
            r = SESSION.get(url, timeout=20)
            if r.status_code == 429:            # Shopify rate limit
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:
            log.warning("GET %s attempt %d failed: %s", url, attempt + 1, exc)
            time.sleep(2 ** attempt)
    return None


def _to_float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class VeryCosmeticsScraper(BaseScraper):

    def _barcodes(self, handle: str) -> dict:
        """{variant_id: barcode} from the product's own JSON."""
        data = _get_json(f"{BASE}/products/{handle}.json")
        time.sleep(0.4)   # be polite to Shopify
        variants = ((data or {}).get("product") or {}).get("variants") or []
        return {str(v.get("id")): (v.get("barcode") or "").strip() for v in variants}

    def _collect(self, listing_path: str) -> list[RawProduct]:
        out: list[RawProduct] = []
        seen: set[str] = set()
        for page in range(1, 100):
            data = _get_json(f"{BASE}{listing_path}?limit=250&page={page}")
            products = (data or {}).get("products") or []
            if not products:
                break
            for p in products:
                handle   = p.get("handle", "")
                variants = p.get("variants") or []
                barcodes = None
                for v in variants:
                    if not v.get("available", True):
                        continue                      # out of stock — not buyable
                    ext = str(v.get("id"))
                    if ext in seen:
                        continue
                    seen.add(ext)
                    title = p.get("title", "")
                    vt = (v.get("title") or "").strip()
                    if vt and vt.lower() != "default title":
                        title = f"{title} - {vt}"
                    # Re-use a barcode we already have; otherwise open the product JSON
                    ean = self.known_ean(ext) if self.known_ean else ""
                    if not ean:
                        if barcodes is None:
                            barcodes = self._barcodes(handle)
                        ean = barcodes.get(ext, "")
                    out.append(RawProduct(
                        external_id=ext,
                        url=f"{BASE}/products/{handle}",
                        title=title,
                        ean=ean,
                        price_ex=_to_float(v.get("price")),
                    ))
                    if len(out) % 5 == 0:
                        self._report(len(out))
            time.sleep(0.5)
        self._report(len(out))
        log.info("Very Cosmetics: %d in-stock products from %s", len(out), listing_path)
        return out

    def fetch_new_arrivals(self) -> list[RawProduct]:
        return self._collect("/collections/new-arrivals/products.json")

    def fetch_all_products(self) -> list[RawProduct]:
        return self._collect("/products.json")
