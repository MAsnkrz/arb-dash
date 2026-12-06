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


def _iter_ld_nodes(data):
    """Yield every dict in a JSON-LD blob, including inside @graph / lists."""
    if isinstance(data, list):
        for item in data:
            yield from _iter_ld_nodes(item)
    elif isinstance(data, dict):
        yield data
        for key in ("@graph", "mainEntity", "itemListElement"):
            if key in data:
                yield from _iter_ld_nodes(data[key])


def _is_product(node: dict) -> bool:
    t = node.get("@type", "")
    return "Product" in (t if isinstance(t, list) else [t])


def _parse_product_page(html: str) -> dict:
    """Return {'title', 'ean', 'price_ex'} from a product page.

    Central Cosmetics (WooCommerce + Yoast) puts the Product inside a JSON-LD
    @graph, with gtin13 = EAN and offers.price = price ex VAT. The visible
    <bdi> prices on the page include the mini-cart (£0.00) and related
    products, so they are only used as a last resort.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = {"title": "", "ean": "", "price_ex": 0.0}

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except Exception:
            continue
        for node in _iter_ld_nodes(data):
            if not _is_product(node):
                continue
            out["title"] = out["title"] or str(node.get("name", "")).strip()
            if not out["ean"]:
                for field in ("gtin13", "gtin", "gtin8", "gtin14", "sku", "mpn"):
                    val = str(node.get(field, "") or "").strip()
                    if re.match(r"^\d{8,14}$", val):
                        out["ean"] = val
                        break
            if not out["price_ex"]:
                offers = node.get("offers") or []
                offers = offers if isinstance(offers, list) else [offers]
                for off in offers:
                    if not isinstance(off, dict):
                        continue
                    specs = off.get("priceSpecification") or []
                    specs = specs if isinstance(specs, list) else [specs]
                    for spec in specs + [off]:
                        try:
                            price = float(str(spec.get("price", "")).replace(",", ""))
                        except (TypeError, ValueError):
                            continue
                        if price > 0:
                            inc_vat = spec.get("valueAddedTaxIncluded")
                            if str(inc_vat).lower() in ("true", "1"):
                                price = round(price / 1.2, 2)
                            out["price_ex"] = price
                            break
                    if out["price_ex"]:
                        break

    text = soup.get_text(" ", strip=True)
    if not out["ean"]:
        m = re.search(r"\b(?:EAN|SKU)\s*:\s*(\d{8,14})\b", text)
        if m:
            out["ean"] = m.group(1)
    if not out["title"]:
        h1 = soup.find("h1", class_="product_title") or soup.find("h1")
        if h1:
            out["title"] = h1.get_text(strip=True)
    if not out["price_ex"]:
        el = soup.select_one(".summary p.price ins bdi, .summary p.price bdi")
        if el:
            try:
                out["price_ex"] = float(el.get_text().replace("£", "").replace(",", "").strip())
            except ValueError:
                pass
    return out


def _fetch_ean_from_page(url: str) -> str:
    """Fetch a product page and return its EAN ('' if none)."""
    r = _get(url)
    return _parse_product_page(r.text)["ean"] if r else ""


class CentralCosmeticsScraper(BaseScraper):

    def fetch_new_arrivals(self) -> list[RawProduct]:
        """Walk /new-arrivals/?product-page=N until a page has no new products.

        The site uses the Woodmart theme: each product is a div.wd-product with
        the link in .wd-entity-title (older WooCommerce markup kept as fallback).
        EAN and ex-VAT price come from the product page itself.
        """
        products: list[RawProduct] = []
        seen: set[str] = set()
        for page in range(1, 61):
            url = f"{BASE}/new-arrivals/" if page == 1 else f"{BASE}/new-arrivals/?product-page={page}"
            r = _get(url)
            if not r:
                break
            soup = BeautifulSoup(r.text, "html.parser")
            links = soup.select(
                "div.wd-product .wd-entity-title a, "
                "div.wd-product a.product-image-link, "
                "ul.products li.product a.woocommerce-LoopProduct-link"
            )
            page_urls = []
            for a in links:
                href = (a.get("href") or "").split("#")[0]
                if "/product/" in href and href not in seen:
                    seen.add(href)
                    page_urls.append((href, a.get_text(" ", strip=True)))
            if not page_urls:
                break

            for purl, card_title in page_urls:
                page_r = _get(purl)
                info = _parse_product_page(page_r.text) if page_r else {}
                time.sleep(0.3)
                products.append(RawProduct(
                    external_id=_slug_to_id(purl), url=purl,
                    title=info.get("title") or card_title,
                    ean=info.get("ean", ""), price_ex=info.get("price_ex") or 0.0,
                ))
                self._report(len(products))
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

            info = _parse_product_page(r2.text)
            title, ean, price_ex = info["title"], info["ean"], info["price_ex"]

            products.append(RawProduct(
                external_id=ext, url=purl, title=title,
                ean=ean, price_ex=price_ex
            ))
            self._report(len(products))

            # Throttle: 2 req/s
            if i % 50 == 49:
                log.info("CC full scan: %d / %d", i + 1, len(urls))
            time.sleep(0.5)

        log.info("CC full scan complete: %d products", len(products))
        return products
