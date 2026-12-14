"""
Core scan orchestrator.
Called from app.py in a background thread.
"""
import logging, time
from collections import deque
from datetime import datetime, timezone

import db, keepa_client, discord_client, profit_engine

RECHECK_DAYS = 7   # re-check unchanged products on Keepa after this many days
from scrapers import get_scraper

log = logging.getLogger(__name__)

# In-memory per-scan log buffer  {scan_id: deque of (iso_ts, message) tuples}
_scan_logs: dict[int, deque] = {}
_MAX_LOG_LINES = 500   # per scan
_MAX_SCANS_KEPT = 20   # how many completed scans to keep logs for


def get_scan_logs(scan_id: int) -> list[dict]:
    """Return log lines for a scan as a list of {ts, msg} dicts."""
    buf = _scan_logs.get(scan_id)
    if not buf:
        return []
    return [{"ts": ts, "msg": msg} for ts, msg in buf]


def _slog(scan_id: int, msg: str):
    """Append a log line to the in-memory buffer for this scan."""
    if scan_id not in _scan_logs:
        _scan_logs[scan_id] = deque(maxlen=_MAX_LOG_LINES)
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    _scan_logs[scan_id].append((ts, msg))
    log.info("[scan#%d] %s", scan_id, msg)


def _prune_old_logs():
    """Keep only the most recent _MAX_SCANS_KEPT scan logs."""
    if len(_scan_logs) > _MAX_SCANS_KEPT:
        oldest = sorted(_scan_logs.keys())[:-_MAX_SCANS_KEPT]
        for k in oldest:
            del _scan_logs[k]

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

    # ── Load settings from DB (fall back to defaults / env) ────────────────────────────────────────────────
    settings = db.get_all_settings()

    keepa_key = settings.get("keepa_api_key", "").strip()
    if keepa_key:
        keepa_client.configure(keepa_key)

    webhook = settings.get("discord_webhook", "").strip()
    if webhook:
        discord_client.configure(webhook)

    filters = profit_engine.load_filters(settings)

    _slog(scan_id, f"Scan started — site={site['name']} mode={mode}")
    _slog(scan_id, f"Filters: {profit_engine.describe_filters(filters)}")

    try:
        config  = __import__("json").loads(site.get("config_json") or "{}")
        scraper = get_scraper(site["scraper_key"], config)

        _slog(scan_id, "Fetching product list from site…")
        db.update_scan(scan_id, phase="collecting")

        def _collected(n):
            if n % 5 == 0:
                db.update_scan(scan_id, products_seen=n)
            if n % 50 == 0:
                _slog(scan_id, f"  …{n} products collected so far")
        scraper.progress = _collected
        scraper.known_ean = lambda ext: db.get_known_ean(site["id"], ext)

        products = (
            scraper.fetch_all_products() if mode == "full"
            else scraper.fetch_new_arrivals()
        )

        total = len(products)
        db.update_scan(scan_id, products_seen=total, products_checked=0, phase="checking")
        _slog(scan_id, f"Found {total} products to process")

        new_count  = 0
        lead_count = 0
        keepa_hits = 0
        no_ean     = 0
        skipped_known = 0

        for idx, raw in enumerate(products, 1):
            # Persist product — detect if new
            checked_at, checked_price = db.get_product_check(site["id"], raw.external_id)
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

            # Live counter for the dashboard (cheap SQLite update)
            if idx % 3 == 0 or idx == total:
                db.update_scan(scan_id, products_checked=idx, keepa_hits=keepa_hits,
                               leads_found=lead_count, new_products=new_count)

            # Progress log every 10 products
            if idx % 10 == 0 or idx == total:
                _slog(scan_id,
                      f"[{idx}/{total}] processed — {new_count} new, "
                      f"{keepa_hits} Keepa hits, {lead_count} leads so far")

            # Only run Keepa on products that have an EAN
            if not raw.ean or raw.price_ex <= 0:
                no_ean += 1
                continue

            # Skip products already checked unless their price dropped
            # (or the last check is older than RECHECK_DAYS — Amazon prices move too)
            if checked_at and checked_price is not None:
                dropped = raw.price_ex < checked_price - 0.005
                try:
                    ts = datetime.fromisoformat(checked_at)
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    age_days = (datetime.now(timezone.utc) - ts).days
                except Exception:
                    age_days = RECHECK_DAYS
                if not dropped and age_days < RECHECK_DAYS:
                    skipped_known += 1
                    continue
                if dropped:
                    _slog(scan_id, f"  📉 {raw.title[:40] if raw.title else raw.ean} — price dropped "
                                   f"£{checked_price:.2f} → £{raw.price_ex:.2f}, re-checking")

            db.mark_keepa_checked(product_id, raw.price_ex)
            try:
                kdata = keepa_client.lookup_by_ean(raw.ean)
            except Exception as exc:
                log.exception("Keepa lookup crashed for %s", raw.ean)
                kdata = None
            if not kdata:
                _slog(scan_id, f"  ↓ {raw.title[:50] if raw.title else raw.ean} — no Keepa data")
                time.sleep(1)   # Keepa rate limit even on miss
                continue

            keepa_hits += 1
            sell = kdata.get("amazon_price")
            bsr  = kdata.get("bsr")
            if not sell:
                _slog(scan_id, f"  ↓ {kdata.get('asin','?')} — no FBA / Buy Box / New price on Amazon")
                time.sleep(1)
                continue

            fba  = _fba_fee(kdata.get("category", ""), kdata.get("fba_fee"))
            calc = profit_engine.calculate(raw.price_ex, sell, fba)

            reason = profit_engine.check_filters(calc, kdata, filters)
            if reason:
                _slog(scan_id, f"  ↓ {kdata.get('asin','?')} — skipped: {reason}")
                time.sleep(1)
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
                "sell_source":   kdata.get("sell_source", ""),
                "fba_price":     kdata.get("fba_price"),
                "buybox_price":  kdata.get("buybox_price"),
            }
            lead_id = db.insert_lead(product_id, scan_id, lead_data)
            lead_count += 1
            _slog(scan_id,
                  f"  ✅ LEAD: {kdata.get('asin','?')} sell=£{sell:.2f} ({kdata.get('sell_source','')}) "
                  f"roi={calc['roi']*100:.1f}% profit=£{calc['profit']:.2f} bsr={bsr}")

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
            phase="done",
            products_checked=total,
            keepa_hits=keepa_hits,
            new_products=new_count,
            leads_found=lead_count,
            finished_at=datetime.now(timezone.utc).isoformat()
        )
        _slog(scan_id,
              f"✔ Scan complete — {total} products, {new_count} new, "
              f"{keepa_hits} Keepa hits, {no_ean} no-EAN skipped, "
              f"{skipped_known} unchanged skipped, {lead_count} leads found")
        _prune_old_logs()

    except Exception as exc:
        log.exception("Scan #%d failed: %s", scan_id, exc)
        _slog(scan_id, f"❌ Scan failed: {exc}")
        db.update_scan(scan_id, status="error",
                       finished_at=datetime.now(timezone.utc).isoformat())

    return scan_id
