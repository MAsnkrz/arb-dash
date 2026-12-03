"""
Core scan orchestrator.
Called from app.py in a background thread.
"""
import logging, time
from datetime import datetime, timezone

import db, keepa_client, discord_client, profit_engine
from scrapers import get_scraper

log = logging.getLogger(__name__)

# FBA fee fallback table when Keepa doesn't return one
FBA_FALLBACK = {
    "mascara":    1.49,
    "eyeshadow":  1.55,
    "lipstick":   1.49,
    "foundation": 1.65,
    "concealer":  1.55,
    "default":    1.59,
}


def _fba_fee(category: str, fba_from_keepa: float | None) -> float:
    if fba_from_keepa and fba_from_keepa > 0:
        return fba_from_keepa
    cat = (category or "").lower()
    for key, fee in FBA_FALLBACK.items():
        if key in cat:
            return fee
    return FBA_FALLBACK["default"]


def run_scan(site: dict, mode: str = "new_arrivals") -> int:
    """
    Run a full scan for one site.
    Returns the scan ID.
    """
    scan_id = db.start_scan(site["id"], mode)
    log.info("Scan #%d started — site=%s mode=%s", scan_id, site["name"], mode)

    try:
        config  = __import__("json").loads(site.get("config_json") or "{}")
        scraper = get_scraper(site["scraper_key"], config)

        products = (
            scraper.fetch_all_products() if mode == "full"
            else scraper.fetch_new_arrivals()
        )

        db.update_scan(scan_id, products_seen=len(products))

        new_count  = 0
        lead_count = 0

        for raw in products:
            # Persist product — detect if new
            product_id, is_new = db.upsert_product(
                site_id=site["id"],
                external_id=raw.external_id,
                url=raw.url,
                title=raw.title,
                ean=raw.ean,
                price_ex=raw.price_ex,
            )
            if is_new:
                new_count += 1

            # Only run Keepa on products that have an EAN
            if not raw.ean or raw.price_ex <= 0:
                continue

            kdata = keepa_client.lookup_by_ean(raw.ean)
            if not kdata:
                continue

            sell = kdata.get("amazon_price")
            bsr  = kdata.get("bsr")
            if not sell:
                continue

            fba = _fba_fee(kdata.get("category", ""), kdata.get("fba_fee"))
            calc = profit_engine.calculate(raw.price_ex, sell, fba)

            if not profit_engine.is_profitable(calc, bsr):
                continue

            # Save lead
            lead_data = {
                "asin":          kdata.get("asin"),
                "amazon_price":  sell,
                "cost_ex":       raw.price_ex,
                "cost_inc":      calc["cost_inc"],
                "fba_fee":       fba,
                "ref_pct":       calc["ref_pct"],
                "total_fees":    calc["total_fees"],
                "vat_due":       calc["vat_due"],
                "profit":        calc["profit"],
                "roi":           calc["roi"],
                "bsr":           bsr,
                "monthly_sales": kdata.get("monthly_sales"),
                "sellers":       kdata.get("sellers"),
                "category":      kdata.get("category"),
            }
            lead_id = db.insert_lead(product_id, scan_id, lead_data)
            lead_count += 1

            # Post to Discord
            product_row = {
                "title":     raw.title or kdata.get("title", ""),
                "url":       raw.url,
                "ean":       raw.ean,
                "site_name": site["name"],
            }
            sent = discord_client.post_lead(lead_data | {"id": lead_id}, product_row)
            if sent:
                db.mark_discord_sent(lead_id)
                time.sleep(1)   # rate limit Discord

            # Keepa rate limit — roughly 60 tokens/min
            time.sleep(1)

        db.update_scan(scan_id,
            status="done",
            new_products=new_count,
            leads_found=lead_count,
            finished_at=datetime.now(timezone.utc).isoformat()
        )
        log.info("Scan #%d done — %d new products, %d leads", scan_id, new_count, lead_count)

    except Exception as exc:
        log.exception("Scan #%d failed: %s", scan_id, exc)
        db.update_scan(scan_id, status="error",
                       finished_at=datetime.now(timezone.utc).isoformat())

    return scan_id
