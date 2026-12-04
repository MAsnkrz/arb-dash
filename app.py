"""
Arbitrage Dashboard — Flask web app
Run:  python app.py
Env:  KEEPA_API_KEY, DISCORD_WEBHOOK, SECRET_KEY, PORT (default 5000)
"""
import os, json, threading, logging
from datetime import datetime, timezone
from flask import (Flask, render_template, request, redirect, url_for,
                   jsonify, flash, abort)

import db
import scanner
import keepa_client
import discord_client
from scrapers import REGISTRY

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-in-production")

# Active background scans: {scan_id: Thread}
_active_scans: dict[int, threading.Thread] = {}


# ── Bootstrap ─────────────────────────────────────────────────────────────────────────────────

@app.before_request
def _ensure_db():
    db.init_db()
    _seed_default_sites()
    _apply_settings()


_seeded = False
_settings_applied = False

def _seed_default_sites():
    global _seeded
    if _seeded:
        return
    _seeded = True
    db.upsert_site(
        name="Central Cosmetics",
        base_url="https://centralcosmetics.co.uk",
        scraper_key="central_cosmetics",
        config={},
    )

    # Seed settings defaults from env vars if not already in DB
    env_keepa   = os.environ.get("KEEPA_API_KEY", "")
    env_webhook = os.environ.get("DISCORD_WEBHOOK", "")
    if env_keepa and not db.get_setting("keepa_api_key"):
        db.set_setting("keepa_api_key", env_keepa)
    if env_webhook and not db.get_setting("discord_webhook"):
        db.set_setting("discord_webhook", env_webhook)


def _apply_settings():
    """Apply DB settings to clients (called once per process)."""
    global _settings_applied
    if _settings_applied:
        return
    _settings_applied = True
    s = db.get_all_settings()
    if s.get("keepa_api_key"):
        keepa_client.configure(s["keepa_api_key"])
    if s.get("discord_webhook"):
        discord_client.configure(s["discord_webhook"])


# ── Helpers ─────────────────────────────────────────────────────────────────────────────────

def _run_scan_bg(site: dict, mode: str):
    scan_id = scanner.run_scan(site, mode)
    _active_scans.pop(scan_id, None)


def _is_scanning(site_id: int) -> bool:
    for t in _active_scans.values():
        if t.is_alive() and getattr(t, "_site_id", None) == site_id:
            return True
    return False


# ── Routes ─────────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    sites      = db.get_sites()
    scans      = db.get_scans(limit=20)
    leads      = db.get_leads(limit=50, min_roi=0.15)
    stats      = db.get_stats()
    scan_ids   = set(_active_scans.keys())
    active_site_ids = {
        getattr(t, "_site_id", None)
        for t in _active_scans.values() if t.is_alive()
    }
    return render_template("index.html",
        sites=sites, scans=scans, leads=leads, stats=stats,
        active_site_ids=active_site_ids,
        scrapers=list(REGISTRY.keys()),
    )


@app.route("/scan/start", methods=["POST"])
def scan_start():
    site_id = int(request.form["site_id"])
    mode    = request.form.get("mode", "new_arrivals")

    sites = db.get_sites()
    site  = next((s for s in sites if s["id"] == site_id), None)
    if not site:
        flash("Site not found", "error")
        return redirect(url_for("index"))

    if _is_scanning(site_id):
        flash(f"A scan for {site['name']} is already running.", "warning")
        return redirect(url_for("index"))

    t = threading.Thread(target=_run_scan_bg, args=(site, mode), daemon=True)
    t._site_id = site_id
    # We don't know scan_id yet — track by thread
    t.start()
    # Register with a temporary key
    _active_scans[id(t)] = t

    flash(f"Scan started for {site['name']} ({mode.replace('_', ' ')})", "success")
    return redirect(url_for("index"))


@app.route("/sites/add", methods=["POST"])
def site_add():
    name        = request.form.get("name", "").strip()
    base_url    = request.form.get("base_url", "").strip()
    scraper_key = request.form.get("scraper_key", "").strip()
    config_raw  = request.form.get("config_json", "{}").strip()

    if not name or not base_url or not scraper_key:
        flash("Name, URL and scraper are required.", "error")
        return redirect(url_for("index"))
    if scraper_key not in REGISTRY:
        flash(f"Unknown scraper '{scraper_key}'", "error")
        return redirect(url_for("index"))
    try:
        config = json.loads(config_raw)
    except json.JSONDecodeError:
        flash("Config JSON is invalid.", "error")
        return redirect(url_for("index"))

    db.upsert_site(name, base_url, scraper_key, config)
    flash(f"Site '{name}' saved.", "success")
    return redirect(url_for("index"))


@app.route("/sites/<int:site_id>/toggle", methods=["POST"])
def site_toggle(site_id):
    enabled = request.form.get("enabled") == "1"
    db.toggle_site(site_id, enabled)
    return redirect(url_for("index"))


@app.route("/sites/<int:site_id>/delete", methods=["POST"])
def site_delete(site_id):
    db.delete_site(site_id)
    flash("Site removed.", "success")
    return redirect(url_for("index"))


@app.route("/leads")
def leads_page():
    min_roi = float(request.args.get("min_roi", 0.15))
    leads   = db.get_leads(limit=500, min_roi=min_roi)
    return render_template("leads.html", leads=leads, min_roi=min_roi)


@app.route("/api/stats")
def api_stats():
    return jsonify(db.get_stats())


@app.route("/api/scans")
def api_scans():
    return jsonify(db.get_scans(limit=10))


@app.route("/api/leads")
def api_leads():
    min_roi = float(request.args.get("min_roi", 0.15))
    return jsonify(db.get_leads(limit=200, min_roi=min_roi))


@app.route("/api/scan/<int:scan_id>/logs")
def api_scan_logs(scan_id):
    logs = scanner.get_scan_logs(scan_id)
    scan = next((s for s in db.get_scans(limit=100) if s["id"] == scan_id), None)
    return jsonify({
        "logs": logs,
        "status": scan["status"] if scan else "unknown",
    })


@app.route("/settings", methods=["GET"])
def settings_page():
    s = db.get_all_settings()
    defaults = {
        "keepa_api_key":  os.environ.get("KEEPA_API_KEY", ""),
        "discord_webhook": os.environ.get("DISCORD_WEBHOOK", ""),
        "min_roi":    "15",
        "min_profit": "1.00",
        "max_bsr":    "300000",
    }
    # Merge DB values over defaults
    for k, v in s.items():
        if v:
            defaults[k] = v
    # Convert stored decimals to display format
    try:
        defaults["min_roi"] = str(int(float(defaults.get("min_roi", "0.15") or "0.15") *
                                      (100 if float(defaults.get("min_roi", "1")) < 2 else 1)))
    except Exception:
        pass
    return render_template("settings.html", s=defaults)


@app.route("/settings", methods=["POST"])
def settings_save():
    keepa_key   = request.form.get("keepa_api_key", "").strip()
    webhook     = request.form.get("discord_webhook", "").strip()
    min_roi_pct = request.form.get("min_roi", "15").strip()
    min_profit  = request.form.get("min_profit", "1.00").strip()
    max_bsr     = request.form.get("max_bsr", "300000").strip()

    # Validate
    errors = []
    try:
        roi_val = float(min_roi_pct) / 100.0
        if roi_val <= 0:
            errors.append("Min ROI must be > 0")
    except ValueError:
        errors.append("Min ROI must be a number")
        roi_val = 0.15

    try:
        profit_val = float(min_profit)
    except ValueError:
        errors.append("Min profit must be a number")
        profit_val = 1.0

    try:
        bsr_val = int(max_bsr)
    except ValueError:
        errors.append("Max BSR must be an integer")
        bsr_val = 300_000

    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("settings_page"))

    if keepa_key:
        db.set_setting("keepa_api_key", keepa_key)
        keepa_client.configure(keepa_key)
    if webhook:
        db.set_setting("discord_webhook", webhook)
        discord_client.configure(webhook)
    db.set_setting("min_roi",    str(roi_val))
    db.set_setting("min_profit", str(profit_val))
    db.set_setting("max_bsr",    str(bsr_val))

    # Reset apply flag so changes take effect next request
    global _settings_applied
    _settings_applied = False

    flash("Settings saved.", "success")
    return redirect(url_for("settings_page"))


# ── Run ─────────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    db.init_db()
    _seed_default_sites()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

# deploy-trigger: 20261204
