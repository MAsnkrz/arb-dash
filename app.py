"""
Arbitrage Dashboard — Flask web app
Run:  python app.py
Env:  KEEPA_API_KEY, DISCORD_WEBHOOK, SECRET_KEY, PORT (default 5000)
"""
import os, json, threading, logging
from datetime import datetime, timezone
from flask import (Flask, render_template, request, redirect, url_for,
                   jsonify, flash, abort, Response)

import db
import scanner
import profit_engine
import keepa_client
import discord_client
import bundle_finder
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
    db.upsert_site(
        name="Very Cosmetics",
        base_url="https://www.verycosmetics.co.uk",
        scraper_key="very_cosmetics",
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


# ── Bundle finder (Rayburn → Amazon bundles) ─────────────────────────────────

@app.route("/bundles")
def bundles_page():
    items = bundle_finder.load_snapshot()
    p = bundle_finder.plan(items) if items else None
    snap_time = None
    if os.path.exists(bundle_finder.SNAPSHOT_FILE):
        from datetime import datetime
        snap_time = datetime.fromtimestamp(os.path.getmtime(bundle_finder.SNAPSHOT_FILE)).strftime("%d %b %Y %H:%M")
    conf = request.args.get("conf", "lead")
    rows = bundle_finder.results()
    if conf == "lead":
        shown = [r for r in rows if r.get("lead")]
    elif conf == "all":
        shown = rows
    else:
        shown = [r for r in rows if r.get("confidence") == conf]
    for r in shown[:500]:
        r["sas"] = bundle_finder.sas_url(r)
    d = bundle_finder.diff() if items else None
    n_leads = sum(1 for r in rows if r.get("lead"))
    n_live = sum(1 for r in rows if not r.get("unavailable") and r.get("confidence") != "Check")
    return render_template("bundles.html", plan=p, snap_time=snap_time, rows=shown[:500], diff=d,
                           n_leads=n_leads, n_live=n_live, bfilt=bundle_finder.bundle_filters(),
                           total=len(rows), conf=conf, prog=bundle_finder.progress())


@app.route("/bundles/snapshot", methods=["POST"])
def bundles_snapshot():
    f = request.files.get("snapshot")
    if not f or not f.filename:
        flash("Choose the rayburn_snapshot.json file first", "warning")
        return redirect(url_for("bundles_page"))
    try:
        data = json.loads(f.read().decode("utf-8-sig"))
        assert isinstance(data, (dict, list)) and len(data) > 0
    except Exception:
        flash("That file isn't a valid Rayburn snapshot (JSON)", "error")
        return redirect(url_for("bundles_page"))
    os.makedirs(os.path.dirname(bundle_finder.SNAPSHOT_FILE), exist_ok=True)
    bundle_finder.before_new_upload()
    with open(bundle_finder.SNAPSHOT_FILE, "w") as out:
        json.dump(data, out)
    flash(f"Snapshot uploaded — {len(data):,} products", "success")
    return redirect(url_for("bundles_page"))


@app.route("/bundles/start", methods=["POST"])
def bundles_start():
    mode = request.form.get("mode", "full")
    if mode not in ("full", "update", "recheck_leads", "recheck_all", "rematch"):
        mode = "full"
    msgs = {"full": "Full run started — leave it running overnight",
            "update": "Update started — only changed brands are searched",
            "recheck_leads": "Rechecking Amazon prices for your leads",
            "recheck_all": "Rechecking Amazon prices for all matches",
            "rematch": "Re-matching saved results with the latest rules (no Keepa tokens)"}
    if not bundle_finder.load_snapshot():
        flash("Upload a Rayburn snapshot first", "warning")
    elif mode == "update" and not bundle_finder.diff():
        flash("Nothing to compare yet — run a full scan first", "warning")
    elif not bundle_finder.start(resume=request.form.get("fresh") != "1", mode=mode):
        flash("The bundle finder is already running", "warning")
    else:
        flash(msgs[mode], "success")
    return redirect(url_for("bundles_page"))


@app.route("/bundles/filters", methods=["POST"])
def bundles_filters():
    for k in bundle_finder.BUNDLE_FILTER_DEFAULTS:
        v = request.form.get(k, "").strip()
        if v.isdigit():
            db.set_setting(k, v)
    n = bundle_finder.refilter()
    flash(f"Bundle filters saved — {n} leads now pass", "success")
    return redirect(url_for("bundles_page"))


@app.route("/bundles/stop", methods=["POST"])
def bundles_stop():
    bundle_finder.stop()
    flash("Stopping after the current search…", "warning")
    return redirect(url_for("bundles_page"))


@app.route("/bundles/results.csv")
def bundles_csv():
    return Response(bundle_finder.results_csv(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=rayburn_bundles.csv"})


@app.route("/api/bundles")
def api_bundles():
    return jsonify(bundle_finder.progress())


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
    stored = db.get_all_settings()
    f = profit_engine.load_filters(stored)
    def n(v):  # tidy number for display: 2.0 -> "2", 2.5 -> "2.5"
        return ("%g" % v) if v else ""
    s = {
        "keepa_api_key":      stored.get("keepa_api_key") or os.environ.get("KEEPA_API_KEY", ""),
        "discord_webhook":    stored.get("discord_webhook") or os.environ.get("DISCORD_WEBHOOK", ""),
        "min_roi":            "%g" % round(f["min_roi"] * 100, 2),
        "min_profit":         "%.2f" % f["min_profit"],
        "max_bsr":            n(f["max_bsr"]),
        "min_margin":         n(round(f["min_margin"] * 100, 2)),
        "min_monthly_sales":  n(f["min_monthly_sales"]),
        "max_sellers":        n(f["max_sellers"]),
        "min_sell_price":     n(f["min_sell_price"]),
        "max_sell_price":     n(f["max_sell_price"]),
        "max_cost":           n(f["max_cost"]),
        "exclude_amazon":     f["exclude_amazon"],
        "exclude_categories": ", ".join(f["exclude_categories"]),
    }
    return render_template("settings.html", s=s)


@app.route("/settings", methods=["POST"])
def settings_save():
    form = request.form
    errors = []

    def number(field, label, cast=float, scale=1.0, minimum=0.0, required=False):
        raw = (form.get(field) or "").strip()
        if raw == "":
            if required:
                errors.append(f"{label} is required")
            return 0
        try:
            v = cast(float(raw))
        except ValueError:
            errors.append(f"{label} must be a number")
            return 0
        if v < minimum:
            errors.append(f"{label} can't be below {minimum:g}")
        return v * scale if scale != 1.0 else v

    values = {
        "min_roi":           number("min_roi", "Min ROI", scale=0.01, required=True),
        "min_profit":        number("min_profit", "Min profit", required=True),
        "max_bsr":           number("max_bsr", "Max BSR", int),
        "min_margin":        number("min_margin", "Min margin", scale=0.01),
        "min_monthly_sales": number("min_monthly_sales", "Min monthly sales", int),
        "max_sellers":       number("max_sellers", "Max sellers", int),
        "min_sell_price":    number("min_sell_price", "Min sell price"),
        "max_sell_price":    number("max_sell_price", "Max sell price"),
        "max_cost":          number("max_cost", "Max buy price"),
    }
    if values["max_sell_price"] and values["min_sell_price"] > values["max_sell_price"]:
        errors.append("Min sell price is higher than max sell price")

    if errors:
        for e in errors:
            flash(e, "error")
        return redirect(url_for("settings_page"))

    keepa_key = (form.get("keepa_api_key") or "").strip()
    webhook   = (form.get("discord_webhook") or "").strip()
    if keepa_key:
        db.set_setting("keepa_api_key", keepa_key)
        keepa_client.configure(keepa_key)
    if webhook:
        db.set_setting("discord_webhook", webhook)
        discord_client.configure(webhook)

    for key, v in values.items():
        db.set_setting(key, str(v))
    db.set_setting("exclude_amazon", "1" if form.get("exclude_amazon") else "0")
    cats = [c.strip() for c in (form.get("exclude_categories") or "").split(",") if c.strip()]
    db.set_setting("exclude_categories", ", ".join(cats))

    # Reset apply flag so changes take effect next request
    global _settings_applied
    _settings_applied = False

    flash("Settings saved — they apply from the next scan.", "success")
    return redirect(url_for("settings_page"))


# ── Run ─────────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    db.init_db()
    _seed_default_sites()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)

# deploy-trigger: 20261204
