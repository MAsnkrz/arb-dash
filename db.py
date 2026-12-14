"""SQLite database layer for the arbitrage dashboard."""
import sqlite3, json, os
from datetime import datetime, timezone

DB_PATH = os.environ.get("DB_PATH", "arb_dash.db")


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS sites (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL UNIQUE,
            base_url    TEXT NOT NULL,
            scraper_key TEXT NOT NULL,
            enabled     INTEGER NOT NULL DEFAULT 1,
            config_json TEXT NOT NULL DEFAULT '{}',
            created_at  TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS products (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            site_id     INTEGER NOT NULL REFERENCES sites(id),
            external_id TEXT NOT NULL,
            url         TEXT NOT NULL,
            title       TEXT,
            ean         TEXT,
            price_ex    REAL,
            first_seen  TEXT NOT NULL DEFAULT (datetime('now')),
            last_seen   TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(site_id, external_id)
        );

        CREATE TABLE IF NOT EXISTS leads (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id   INTEGER NOT NULL REFERENCES products(id),
            scan_id      INTEGER NOT NULL REFERENCES scans(id),
            asin         TEXT,
            amazon_price REAL,
            cost_ex      REAL,
            cost_inc     REAL,
            fba_fee      REAL,
            ref_pct      REAL,
            total_fees   REAL,
            vat_due      REAL,
            profit       REAL,
            roi          REAL,
            bsr          INTEGER,
            monthly_sales INTEGER,
            sellers      INTEGER,
            category     TEXT,
            discord_sent INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS scans (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            site_id      INTEGER NOT NULL REFERENCES sites(id),
            mode         TEXT NOT NULL DEFAULT 'new_arrivals',
            status       TEXT NOT NULL DEFAULT 'running',
            products_seen INTEGER NOT NULL DEFAULT 0,
            new_products  INTEGER NOT NULL DEFAULT 0,
            leads_found   INTEGER NOT NULL DEFAULT 0,
            started_at   TEXT NOT NULL DEFAULT (datetime('now')),
            finished_at  TEXT
        );

        CREATE TABLE IF NOT EXISTS settings (
            key        TEXT PRIMARY KEY,
            value      TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE INDEX IF NOT EXISTS idx_products_site ON products(site_id);
        CREATE INDEX IF NOT EXISTS idx_leads_scan ON leads(scan_id);
        CREATE INDEX IF NOT EXISTS idx_leads_roi ON leads(roi DESC);
        """)
        # Live progress columns (added Dec 2026) — safe to run on an existing DB
        existing = {r[1] for r in conn.execute("PRAGMA table_info(scans)")}
        for col, ddl in (("products_checked", "INTEGER NOT NULL DEFAULT 0"),
                         ("keepa_hits",       "INTEGER NOT NULL DEFAULT 0"),
                         ("phase",            "TEXT NOT NULL DEFAULT ''")):
            if col not in existing:
                conn.execute(f"ALTER TABLE scans ADD COLUMN {col} {ddl}")
        # Remember when each product was last checked on Keepa, and at what price,
        # so later scans can skip unchanged products.
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(products)")}
        if "keepa_checked_at" not in pcols:
            conn.execute("ALTER TABLE products ADD COLUMN keepa_checked_at TEXT")
            conn.execute("ALTER TABLE products ADD COLUMN keepa_price_ex REAL")
            # Everything already in the DB was checked by the scan that added it
            conn.execute("UPDATE products SET keepa_checked_at=last_seen, keepa_price_ex=price_ex")


# ── Sites ──────────────────────────────────────────────────────────────────────────────

def upsert_site(name, base_url, scraper_key, config=None):
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO sites (name, base_url, scraper_key, config_json)
            VALUES (?,?,?,?)
            ON CONFLICT(name) DO UPDATE SET
                base_url=excluded.base_url,
                scraper_key=excluded.scraper_key,
                config_json=excluded.config_json
        """, (name, base_url, scraper_key, json.dumps(config or {})))


def get_sites():
    with get_conn() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM sites ORDER BY name")]


def toggle_site(site_id, enabled):
    with get_conn() as conn:
        conn.execute("UPDATE sites SET enabled=? WHERE id=?", (1 if enabled else 0, site_id))


def delete_site(site_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM sites WHERE id=?", (site_id,))


# ── Products ───────────────────────────────────────────────────────────────────────────────

def upsert_product(site_id, external_id, url, title=None, ean=None, price_ex=None):
    """Returns (product_id, is_new)."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM products WHERE site_id=? AND external_id=?",
            (site_id, external_id)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE products SET last_seen=?, title=?, ean=?, price_ex=? WHERE id=?",
                (now, title, ean, price_ex, existing["id"])
            )
            return existing["id"], False
        else:
            cur = conn.execute("""
                INSERT INTO products (site_id, external_id, url, title, ean, price_ex, first_seen, last_seen)
                VALUES (?,?,?,?,?,?,?,?)
            """, (site_id, external_id, url, title, ean, price_ex, now, now))
            return cur.lastrowid, True


def get_product_check(site_id, external_id):
    """(keepa_checked_at, keepa_price_ex) for a known product, or (None, None)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT keepa_checked_at, keepa_price_ex FROM products WHERE site_id=? AND external_id=?",
            (site_id, external_id)).fetchone()
    return (row["keepa_checked_at"], row["keepa_price_ex"]) if row else (None, None)


def get_known_ean(site_id, external_id):
    with get_conn() as conn:
        row = conn.execute("SELECT ean FROM products WHERE site_id=? AND external_id=?",
                           (site_id, external_id)).fetchone()
    return (row["ean"] or "") if row else ""


def mark_keepa_checked(product_id, price_ex):
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE products SET keepa_checked_at=?, keepa_price_ex=? WHERE id=?",
                     (now, price_ex, product_id))


def get_products(site_id=None, limit=200):
    with get_conn() as conn:
        if site_id:
            rows = conn.execute(
                "SELECT p.*, s.name as site_name FROM products p JOIN sites s ON s.id=p.site_id "
                "WHERE p.site_id=? ORDER BY p.last_seen DESC LIMIT ?", (site_id, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT p.*, s.name as site_name FROM products p JOIN sites s ON s.id=p.site_id "
                "ORDER BY p.last_seen DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


# ── Scans ──────────────────────────────────────────────────────────────────────────────

def start_scan(site_id, mode="new_arrivals"):
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO scans (site_id, mode) VALUES (?,?)", (site_id, mode)
        )
        return cur.lastrowid


def update_scan(scan_id, **kwargs):
    allowed = {"status", "products_seen", "new_products", "leads_found", "finished_at",
               "products_checked", "keepa_hits", "phase"}
    sets = ", ".join(f"{k}=?" for k in kwargs if k in allowed)
    vals = [v for k, v in kwargs.items() if k in allowed]
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(f"UPDATE scans SET {sets} WHERE id=?", vals + [scan_id])


def get_scans(limit=50):
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT sc.*, s.name as site_name
            FROM scans sc JOIN sites s ON s.id=sc.site_id
            ORDER BY sc.id DESC LIMIT ?
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


# ── Leads ──────────────────────────────────────────────────────────────────────────────

def insert_lead(product_id, scan_id, data: dict):
    with get_conn() as conn:
        cur = conn.execute("""
            INSERT INTO leads
              (product_id, scan_id, asin, amazon_price, cost_ex, cost_inc, fba_fee,
               ref_pct, total_fees, vat_due, profit, roi, bsr, monthly_sales, sellers, category)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            product_id, scan_id,
            data.get("asin"), data.get("amazon_price"), data.get("cost_ex"),
            data.get("cost_inc"), data.get("fba_fee"), data.get("ref_pct"),
            data.get("total_fees"), data.get("vat_due"), data.get("profit"),
            data.get("roi"), data.get("bsr"), data.get("monthly_sales"),
            data.get("sellers"), data.get("category"),
        ))
        return cur.lastrowid


def mark_discord_sent(lead_id):
    with get_conn() as conn:
        conn.execute("UPDATE leads SET discord_sent=1 WHERE id=?", (lead_id,))


def get_leads(limit=200, min_roi=0.0):
    with get_conn() as conn:
        rows = conn.execute("""
            SELECT l.*, p.title, p.url as cc_url, p.ean, s.name as site_name
            FROM leads l
            JOIN products p ON p.id = l.product_id
            JOIN sites s ON s.id = p.site_id
            WHERE l.roi >= ?
            ORDER BY l.roi DESC
            LIMIT ?
        """, (min_roi, limit)).fetchall()
        return [dict(r) for r in rows]


# ── Settings ──────────────────────────────────────────────────────────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO settings (key, value, updated_at)
            VALUES (?,?,?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """, (key, value, now))


def get_all_settings() -> dict:
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def get_stats():
    with get_conn() as conn:
        total_products = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        total_leads    = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
        total_scans    = conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
        top_roi        = conn.execute("SELECT MAX(roi) FROM leads").fetchone()[0] or 0
        return {
            "total_products": total_products,
            "total_leads": total_leads,
            "total_scans": total_scans,
            "top_roi": top_roi,
        }
