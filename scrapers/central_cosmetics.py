"""
Central Cosmetics scraper — centralcosmetics.co.uk
Supports:
  - new_arrivals: paginated /new-arrivals/ listing
  - full: all 977 products via product-sitemap.xml
"""
import json, re, time, logging
import xml.etree.ElementTree as ET
import requests
from bs4 import BeautifulSoup
from scrapers.base import BaseScraper, RawProduct

log = logging.getLogger(__name__)

BASE = "https://centralcosmetics.co.uk"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def _get(url: str, retries=3) -> requests.Response | None:
    for attempt in range(retries):
        try:
            r = SESSION.get(url, timeout=15)
            r.raise_for_status()
            return r
        except Exception as exc:
            log.warning("GET %s attempt %d failed: %s", url, attempt + 1, exc)
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    return None


def _slug_to_id(url: str) -> str:
    """Extract slug from product URL as the external ID."""
    m = re.search(r"/product/([^/?#]+)", url)
    return m.group(1) if m else url.split("/")[-1] or url


def _parse_product_card(a_tag) -> tuple[str, str, str, float]:
    """Return (external_id, url, title, price_ex) from a WooCommerce product card <a>."""
    url   = a_tag.get("href", "")
    title = a_tag.get_text(separator=" ", strip=True)
    ext   = _slug_to_id(url)

    # price may be in a sibling span — try to get it from the parent li
    price_ex = 0.0
    li = a_tag.find_parent("li")
    if li:
        span = li.find("bdi")
        if span:
            txt = span.get_text().replace("£", "").replace(",", "").strip()
            try:
                price_ex = float(txt)
            except ValueError:
                pass
    return ext, url, title, price_ex


def _fetch_ean_from_page(url: str) -> str:
    """Fetch product page and extract EAN from JSON-LD."""
    r = _get(url)
    if not r:
        return ""
    soup = BeautifulSoup(r.text, "html.parser")

    # 1) JSON-LD
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
            for field in ("gtin13", "gtin", "gtin8", "sku", "mpn"):
                val = data.get(field, "")
                if val and re.match(r"^\d{8,14}$", str(val).strip()):
                    return str(val).strip()
        except Exception:
            pass

    # 2) Meta tag
    meta = soup.find("meta", {"itemprop": "gtin13"}) or soup.find("meta", {"itemprop": "sku"})
    if meta:
        val = meta.get("content", "").strip()
        if re.match(r"^\d{8,14}$", val):
            return val

    return ""


class CentralCosmeticsScraper(BaseScraper):

    def fetch_new_arrivals(self) -> list[RawProduct]:
        products: list[RawProduct] = []
        page = 1
        while True:
            url = f"{BASE}/new-arrivals/" if page == 1 else f"{BASE}/new-arrivals/?product-page={page}"
            r = _get(url)
            if not r:
                break
            soup = BeautifulSoup(r.text, "html.parser")
            cards = soup.select("ul.products li.product a.woocommerce-LoopProduct-link")
            if not cards:
                break

            for a in cards:
                ext, purl, title, price_ex = _parse_product_card(a)
                if not purl:
                    continue
                ean = _fetch_ean_from_page(purl)
                time.sleep(0.3)
                products.append(RawProduct(
                    external_id=ext, url=purl, title=title,
                    ean=ean, price_ex=price_ex
                ))

            # Check if there's a next page
            if not soup.select_one("a.next.page-numbers"):
                break
            page += 1
            time.sleep(0.5)

        log.info("CC new-arrivals: %d products", len(products))
        return products

    def fetch_all_products(self) -> list[RawProduct]:
        """Pull every product URL from the sitemap, then fetch each page for EAN."""
        sitemap_url = f"{BASE}/product-sitemap.xml"
        r = _get(sitemap_url)
        if not r:
            log.error("Could not fetch CC sitemap")
            return self.fetch_new_arrivals()

        try:
            root = ET.fromstring(r.content)
            ns   = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            urls = [loc.text.strip() for loc in root.findall(".//sm:loc", ns)
                    if "/product/" in (loc.text or "")]
        except Exception as exc:
            log.error("Sitemap parse error: %s", exc)
            return self.fetch_new_arrivals()

        log.info("CC sitemap: %d product URLs", len(urls))
        products: list[RawProduct] = []

        for i, purl in enumerate(urls):
            ext   = _slug_to_id(purl)
            r2    = _get(purl)
            if not r2:
                continue

            soup  = BeautifulSoup(r2.text, "html.parser")
            title = ""
            h1    = soup.find("h1", class_="product_title") or soup.find("h1")
            if h1:
                title = h1.get_text(strip=True)

            # Price
            price_ex = 0.0
            bdi = soup.find("bdi")
            if bdi:
                txt = bdi.get_text().replace("£", "").replace(",", "").strip()
                try:
                    price_ex = float(txt)
                except ValueError:
                    pass

            ean = _fetch_ean_from_page.__wrapped__(soup) if hasattr(_fetch_ean_from_page, "__wrapped__") else ""
            # Inline EAN extraction (we already have the soup)
            for tag in soup.find_all("script", type="application/ld+json"):
                try:
                    data = json.loads(tag.string or "")
                    for field in ("gtin13", "gtin", "gtin8", "sku", "mpn"):
                        val = data.get(field, "")
                        if val and re.match(r"^\d{8,14}$", str(val).strip()):
                            ean = str(val).strip()
                            break
                except Exception:
                    pass
                if ean:
                    break

            products.append(RawProduct(
                external_id=ext, url=purl, title=title,
                ean=ean, price_ex=price_ex
            ))

            # Throttle: 2 req/s
            if i % 50 == 49:
                log.info("CC full scan: %d / %d", i + 1, len(urls))
            time.sleep(0.5)

        log.info("CC full scan complete: %d products", len(products))
        return products
