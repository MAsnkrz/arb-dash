"""
Bundle Finder — match Rayburn wholesale items to Amazon UK bundles/multipacks.

For every Rayburn brand that has in-stock items, search Keepa (Amazon UK) for
"<brand> pack" (and "<brand> bundle" for bigger brands), then work out which
Rayburn items each listing contains, what the bundle costs to build, and the
FBA profit. Matching is deliberately loose on wording (abbreviations, typos,
truncated names) but sizes must agree when both sides state one.

State lives in files on the persistent volume (/data) so both gunicorn
workers see the same progress, and an interrupted run can resume.
"""
import csv, difflib, io, json, logging, os, re, threading, time
from datetime import datetime, timezone

import requests

import db, keepa_client, profit_engine, discord_client

log = logging.getLogger("bundles")

DATA_DIR      = os.path.dirname(os.environ.get("DB_PATH", "/data/arb_dash.db")) or "/data"
SNAPSHOT_FILE = os.path.join(DATA_DIR, "rayburn_snapshot.json")
PROGRESS_FILE = os.path.join(DATA_DIR, "bundle_progress.json")
RESULTS_FILE  = os.path.join(DATA_DIR, "bundle_results.json")
STOP_FILE     = os.path.join(DATA_DIR, "bundle_stop.flag")
SEARCH_TOKENS = 10            # Keepa search cost per call
TOKENS_PER_MIN = 21

_thread = None
RAYBURN_URL = "https://www.rayburntrading.com/shop/search?query={}&page=1"


# ── text helpers ────────────────────────────────────────────────────────────────

ABBREV = {
    "choc": "chocolate", "chocs": "chocolate", "dig": "digestive", "digs": "digestive",
    "bisc": "biscuits", "biscs": "biscuits", "crm": "cream", "orig": "original",
    "org": "original", "straw": "strawberry", "van": "vanilla", "rasp": "raspberry",
    "carm": "caramel", "caram": "caramel", "ckn": "chicken", "chkn": "chicken",
    "veg": "vegetable", "tom": "tomato", "mush": "mushroom", "sw": "sweet",
    "slt": "salted", "sltd": "salted", "chs": "cheese", "ched": "cheddar",
    "mcvitie": "mcvities", "mcvities": "mcvities", "foxs": "foxs", "fox": "foxs",
    "jacobs": "jacobs", "jacob": "jacobs", "s/free": "sugarfree", "sf": "sugarfree",
    "w/wings": "wings", "pk": "pack", "wht": "white", "blk": "black", "grn": "green",
    "lge": "large", "lrg": "large", "sml": "small", "med": "medium", "ex": "extra",
    "xtra": "extra", "asst": "assorted", "assd": "assorted",
}

STOP = set("""the and with for of pack packs bundle x g gm ml kg ltr l new box bag bags by
each total count ct size per assorted variety selection multipack gift sharing
large mini individual individually wrapped perfect suitable vegetarians vegetarian vegan
set party booklet in from on to a an pmp rrp price marked pm""".split())

DATE_RE = re.compile(r"\b\d{1,2}/\d{2}(/\d{2,4})?\b")
PRICE_RE = re.compile(r"£\s*\d+(\.\d+)?|\b\d+p\b")


def _norm(s):
    s = (s or "").lower().replace("’", "'").replace("'", "")
    s = re.sub(r"(\d)\s*in\s*(\d)", r"\1in\2", s)          # "2 in 1" -> "2in1"
    s = DATE_RE.sub(" ", s)
    s = PRICE_RE.sub(" ", s)
    return re.sub(r"[^a-z0-9/ ]", " ", s)


def _tokens(s):
    out = []
    for w in _norm(s).split():
        w = ABBREV.get(w, w)
        if w.endswith("s") and len(w) > 4 and w not in ("mcvities", "foxs", "jacobs"):
            w = w[:-1]
        out.append(w)
    return out


def _bk(brand_key):
    """Brand key in the same normalised/stemmed form as _tokens()."""
    t = _tokens(brand_key)
    return t[0] if t else brand_key


def _distinct(s, brand=""):
    brands = {brand, _bk(brand)} if brand else set()
    return {w for w in _tokens(s) if (len(w) > 2 or w in ("2in1", "3in1", "4in1"))
            and w not in STOP and not w.isdigit() and w not in brands}


def _word_hit(w, bag):
    if w in bag:
        return True
    for b in bag:
        if len(w) >= 3 and len(b) >= 3 and (b.startswith(w) or w.startswith(b)):
            return True        # truncated names: "shor" ~ "shortbread"
        if len(w) >= 5 and difflib.SequenceMatcher(None, w, b).ratio() >= 0.84:
            return True        # typos: "crinkley" ~ "crinckley"
    return False


def size_of(text):
    m = re.search(r"(\d+(?:\.\d+)?)\s*(kg|gm|g|grams?|ml|ltr|litre|l|cl)\b", (text or "").lower())
    if not m:
        return None
    v, u = float(m.group(1)), m.group(2)
    if u in ("gm", "gram", "grams"): u = "g"
    if u == "kg": v, u = v * 1000, "g"
    if u in ("ltr", "litre", "l"): v, u = v * 1000, "ml"
    if u == "cl": v, u = v * 10, "ml"
    return (v, u)


def _size_close(a, b):
    return a[1] == b[1] and abs(a[0] - b[0]) <= max(a[0], b[0]) * 0.05


QTY_PATTERNS = [r"\d\s*(?:ml|g|gm|l|kg|cl)\s*\((\d+)\)", r"csx\s*(\d+)", r"pack of (\d+)", r"(\d+)\s*-?\s*pack\b", r"\b(\d+)\s*x\s*\d",
                r"\bx\s*(\d+)\b", r"\b(\d+)\s*x\b", r"bundle of (\d+)", r"\((\d+)-pack\)",
                r"total\s*-?\s*(\d+)", r"(\d+)\s*(?:bags|tins|boxes|tubs|packets|bottles|cans|jars)\b"]


def qty_of(title, size_field=""):
    """Number of units in the listing. The title wins over Amazon's size field."""
    for t in (title, size_field):
        t = (t or "").lower().replace("×", "x").replace("✕", "x")
        for p in QTY_PATTERNS:
            m = re.search(p, t)
            if m and 1 < int(m.group(1)) <= 48:
                return int(m.group(1))
    return None


# ── Rayburn snapshot ─────────────────────────────────────────────────────────────

def load_snapshot():
    try:
        with open(SNAPSHOT_FILE) as f:
            raw = json.load(f)
    except Exception:
        return []
    items = []
    for v in (raw.values() if isinstance(raw, dict) else raw):
        name = (v.get("name") or "").strip()
        if not name or not v.get("in_stock"):
            continue
        items.append({
            "prod_no": str(v.get("prod_no", "")), "name": name,
            "ean": str(v.get("ean") or "").strip(),
            "unit_price": float(v.get("promo_price") or v.get("unit_price") or 0),
            "case_price": float(v.get("case_price") or 0),
            "pack": str(v.get("pack") or ""), "unit": str(v.get("unit") or ""),
            "vat": float(v.get("vat_pct") or 0) / 100,
            "stock_qty": v.get("stock_qty"),
        })
    return [i for i in items if i["unit_price"] > 0]


AMBIGUOUS_FIRST = {"john", "del", "hat", "scottish", "highland", "fuel", "cafe", "gloves",
                   "the", "mr", "dr", "st", "la", "le", "uncle", "old", "big", "little",
                   "royal", "golden", "baby", "my", "pure", "real", "free"}


def brand_groups(items):
    """{brand_key: {"term": search words, "items": [...]}}"""
    groups = {}
    for it in items:
        words = _norm(it["name"]).split()
        if not words:
            continue
        key = words[0]
        term = " ".join(words[:2]) if (key in AMBIGUOUS_FIRST or len(key) <= 3) and len(words) > 1 else key
        g = groups.setdefault(key, {"term": term, "items": []})
        g["items"].append(it)
    return groups


def plan(items=None):
    items = items if items is not None else load_snapshot()
    groups = brand_groups(items)
    searches = []
    for key, g in sorted(groups.items(), key=lambda kv: -len(kv[1]["items"])):
        searches.append((key, f"{g['term']} pack"))
        if len(g["items"]) >= 3:
            searches.append((key, f"{g['term']} bundle"))
    tokens = len(searches) * SEARCH_TOKENS
    return {"items": len(items), "brands": len(groups), "searches": searches,
            "tokens": tokens, "minutes": round(tokens / TOKENS_PER_MIN)}


# ── Amazon side ──────────────────────────────────────────────────────────────────

def _cur(stats, idx):
    cur = (stats or {}).get("current") or []
    v = cur[idx] if len(cur) > idx else -1
    return v if v is not None and v > 0 else None


def _amazon_info(prod):
    stats = prod.get("stats") or {}
    bb, new, fba = _cur(stats, 18), _cur(stats, 1), _cur(stats, 10)
    price_p = bb or fba or new
    avg90 = (stats.get("avg90") or [])
    a90 = avg90[18] if len(avg90) > 18 and avg90[18] and avg90[18] > 0 else (
          avg90[1] if len(avg90) > 1 and avg90[1] and avg90[1] > 0 else None)
    fees = prod.get("fbaFees") or {}
    return {
        "asin": prod.get("asin"), "title": prod.get("title") or "",
        "brand": prod.get("brand") or "", "manufacturer": prod.get("manufacturer") or "",
        "size": prod.get("size") or "",
        "price": round(price_p / 100, 2) if price_p else None,
        "price_src": "Buy Box" if bb else ("FBA" if fba else "New"),
        "avg90": round(a90 / 100, 2) if a90 else None,
        "fba_fee": round((fees.get("pickAndPackFee") or 0) / 100, 2) or None,
        "ref_pct": (prod.get("referralFeePercentage") or 15) / 100,
        "rank": _cur(stats, 3), "sellers": _cur(stats, 11) or 0,
        "monthly": prod.get("monthlySold") or 0,
        "drops30": stats.get("salesRankDrops30") or 0,
        "category": " > ".join(c.get("name", "") for c in (prod.get("categoryTree") or [])[:3]),
    }


_rare_cache = {}


def _rare_words(brand_key, group_items):
    """Words that tell items of one brand apart (flavour/variant), per brand."""
    ck = (brand_key, len(group_items))
    if ck not in _rare_cache:
        bk = ABBREV.get(brand_key, brand_key)
        sets = [_distinct(it["name"], bk) for it in group_items]
        df = {}
        for st in sets:
            for w in st:
                df[w] = df.get(w, 0) + 1
        n = len(sets)
        _rare_cache[ck] = {it["prod_no"]: ({w for w in st if n < 3 or df[w] / n < 0.5} or st)
                           for it, st in zip(group_items, sets)}
    return _rare_cache[ck]


WEAK_VARIANT = {"fresh", "original", "classic", "regular", "normal", "plus", "extra", "new",
                "strong", "light", "active", "care", "pure", "max", "ultra", "advanced"}

FLAVOURS = set("""lemon lime orange cherry strawberry raspberry blackcurrant apple pear peach mango
pineapple coconut banana grape berry berries vanilla chocolate caramel toffee mint peppermint spearmint
lavender rose jasmine vanilla citrus ocean cotton linen fresh original sensitive cucumber aloe honey
cinnamon ginger chilli garlic onion cheese cheddar tomato chicken beef bacon prawn salt vinegar bbq
pine eucalyptus floral spring meadow tropical summer winter apricot plum fig almond hazelnut pistachio
peanut cashew walnut coffee mocha latte cappuccino regular super light heavy normal night day""".split())


COUNT_RE = re.compile(r"(\d+)\s*(?:x\s*)?(pads|towels|tampons|liners|sachets|bags|count|ct|pcs|pieces|wipes|capsules|pods|tablets)\b")


def _amazon_count(title, size):
    t = f"{title} {size}".lower().replace("×", "x")
    m = re.search(r"(\d+)\s*x\s*(\d+)", t)
    if m and int(m.group(1)) <= 48:
        return int(m.group(1)) * int(m.group(2))
    nums = [int(x[0]) for x in COUNT_RE.findall(t)]
    return max(nums) if nums else None


def match(amz, brand_key, group_items):
    """Return a match dict or None. Loose on wording, careful on size."""
    title = (amz["title"] or "").replace("×", "x")
    bag = set(_tokens(f"{title} {amz['brand']} {amz['manufacturer']}"))
    if not _word_hit(_bk(ABBREV.get(brand_key, brand_key)), bag):
        return None
    title_bag = set(_tokens(title))
    asize = size_of(title) or size_of(amz["size"])
    rare = _rare_words(brand_key, group_items)
    acount = _amazon_count(title, amz["size"])
    cands = []
    for it in group_items:
        rw = _distinct(it["name"], ABBREV.get(brand_key, brand_key))
        if not rw:
            continue
        hits = sum(1 for w in rw if _word_hit(w, title_bag))
        cover = hits / len(rw)
        if cover < 0.5:
            continue
        if not any(_word_hit(w, title_bag) for w in rare.get(it["prod_no"], rw)):
            continue                     # flavour / variant word must be there
        iflav = {w for w in rw if w in FLAVOURS}
        if iflav and not all(w in title_bag for w in iflav):
            continue                     # e.g. "Fresh Lemon" item vs "Frosted Cherry" listing
        isize = size_of(it["unit"]) or size_of(it["name"])
        if isize and asize:
            if not _size_close(isize, asize):
                continue
            size_note = "size ✓"
        elif not isize:
            n = re.search(r"(\d+)", it["unit"])
            n = int(n.group(1)) if n else None
            if n and acount:
                if acount % n:
                    continue                 # e.g. 48 pads can't be built from packs of 10
                size_note = "count ✓"
                it = dict(it, _count_qty=acount // n)
            else:
                size_note = "count ✓" if n and re.search(rf"\b{n}\b", title) else "size ?"
        else:
            size_note = "size ?"
        cands.append({"item": it, "cover": cover, "hits": hits, "misses": len(rw) - hits,
                      "size_note": size_note})
    if not cands:
        return None
    # fewest Rayburn words missing from the title first, then most words matched
    cands.sort(key=lambda c: (c["misses"], -c["hits"], c["size_note"] != "size ✓"))
    qty = qty_of(title, amz["size"])
    tl = title.lower()
    variety_words = any(w in tl for w in ("variety", "selection", "assorted", "mixed", " & ", " + ", ",", " and ", "bundle"))
    strong = [c for c in cands if c["cover"] >= 0.75]
    seen, uniq = set(), []
    for c in strong:
        if c["item"]["prod_no"] in seen:
            continue
        # a variety component needs a word that only it has, found in the title
        others = set().union(*[_distinct(o["item"]["name"]) for o in strong if o is not c] or [set()])
        own = _distinct(c["item"]["name"]) - others
        if own and any(_word_hit(w, title_bag) for w in own):
            seen.add(c["item"]["prod_no"]); uniq.append(c)
    # a variety component must be named by a specific word, not just "fresh"/"plus" etc.
    def _specific(c):
        others = set().union(*[_distinct(o["item"]["name"]) for o in uniq if o is not c] or [set()])
        own = _distinct(c["item"]["name"]) - others
        return any(_word_hit(w, title_bag) for w in own if w not in WEAK_VARIANT)
    uniq_specific = [c for c in uniq if _specific(c)]
    incomplete = False
    variety_ok = False
    if variety_words and len(uniq_specific) >= 2:
        total = qty or len(uniq_specific)
        if total % len(uniq_specific) == 0 and total >= len(uniq_specific):
            variety_ok = True
        else:
            incomplete = True            # e.g. "Bombay, Balti, London 3x" but Balti not stocked
    if variety_ok:
        per = total // len(uniq_specific)
        parts = [(c["item"], per) for c in uniq_specific]
        kind, cover = "variety", min(c["cover"] for c in uniq_specific)
        size_ok = all(c["size_note"] != "size ?" for c in uniq_specific)
    else:
        best = cands[0]
        units = best["item"].get("_count_qty") or qty or 1
        if qty and best["item"].get("_count_qty") and best["item"]["_count_qty"] != qty:
            units = max(qty, best["item"]["_count_qty"])
        parts = [(best["item"], units)]
        kind = "multipack" if units > 1 else "single"
        cover, size_ok = best["cover"], best["size_note"] != "size ?"
    misses = max(c["misses"] for c in (uniq_specific if variety_ok else [cands[0]]))
    conf = "High" if cover >= 0.99 and size_ok else ("Medium" if cover >= 0.6 and size_ok and misses <= 1 else "Low")
    if incomplete:
        conf = "Low"
    # a listing naming many different products, but only one of them matched
    sizes = {m.group(0).replace(" ", "") for m in re.finditer(r"\d+(?:\.\d+)?\s*(?:ml|g|kg|l|ltr)\b", tl)}
    if kind != "variety" and (len(sizes) >= 2 or re.search(r"\d+\s*piece", tl)) and variety_words:
        conf = "Low"                       # a kit of different products (e.g. 750ml + 350g + 300ml)
    m = re.search(r"(\d+)\s*(flavours|flavors|varieties|types|scents)", tl)
    if m and len(parts) < int(m.group(1)):
        conf = "Low"                       # listing has more flavours than we can supply
    return {"kind": kind, "parts": parts, "confidence": conf, "cover": round(cover, 2),
            "size_ok": size_ok}


def profit(amz, m):
    cost = sum(it["unit_price"] * q for it, q in m["parts"])
    vat = max(it["vat"] for it, _ in m["parts"])
    price = amz["price"]
    if not price:
        return None
    fba = amz["fba_fee"] if amz["fba_fee"] is not None else 3.00
    ref = price * amz["ref_pct"]
    pft = price - price * vat / (1 + vat) - ref - fba - cost
    roi = round(pft / cost * 100, 1) if cost else 0
    return {"cost": round(cost, 2), "vat": vat, "fees": round(ref + fba, 2),
            "profit": round(pft, 2), "roi": roi, "suspicious": roi > 400}


# ── state files ──────────────────────────────────────────────────────────────────

def _write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _read(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return default


def progress():
    p = _read(PROGRESS_FILE, {"status": "idle"})
    if p.get("status") == "running" and time.time() - p.get("heartbeat", 0) > 600:
        p["status"] = "interrupted"          # server restarted mid-run
    p["tokens_left"] = keepa_client.TOKENS_LEFT
    return p


def results():
    return _read(RESULTS_FILE, [])


def results_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Confidence", "Type", "ASIN", "Amazon title", "Rayburn items x qty", "Bundle cost",
                "Sell price", "Price source", "Avg 90d", "Fees", "VAT", "Profit", "ROI %",
                "Sellers", "Sold/mo", "Rank drops 30d", "BSR", "Category", "Amazon link", "Rayburn links", "SellerAmp"])
    for r in results():
        w.writerow([r["confidence"], r["kind"], r["asin"], r["title"], r["parts_text"], r["cost"],
                    r["price"], r["price_src"], r["avg90"], r["fees"], f"{r['vat']*100:.0f}%",
                    r["profit"], r["roi"], r["sellers"], r["monthly"], r["drops30"], r["rank"],
                    r["category"], f"https://www.amazon.co.uk/dp/{r['asin']}",
                    " | ".join(p["url"] for p in r.get("parts") or []), sas_url(r)])
    return buf.getvalue()


# ── Discord ──────────────────────────────────────────────────────────────────────

def _graph(asin):
    if not keepa_client.KEEPA_KEY:
        return None
    try:
        r = requests.get("https://api.keepa.com/graphimage", timeout=20, params={
            "key": keepa_client.KEEPA_KEY, "domain": 2, "asin": asin, "range": 180,
            "amazon": 1, "new": 1, "bb": 1, "salesrank": 1, "width": 800, "height": 400})
        if r.ok and r.headers.get("content-type", "").startswith("image/"):
            return r.content
    except Exception:
        pass
    return None


def sas_url(r):
    """SellerAmp lookup for the ASIN with the bundle cost (inc VAT) pre-filled."""
    cost_inc = r["cost"] * (1 + (r.get("vat") or 0))
    return (f"https://sas.selleramp.com/sas/lookup/?search_term={r['asin']}"
            f"&sas_cost_price={cost_inc:.2f}")


def _parts_md(r):
    lines = []
    for p in r.get("parts") or []:
        lines.append(f"**{p['qty']}×** [{p['name'][:60]}]({p['url']}) · £{p['price']:.2f} · {p['unit']} · #{p['prod_no']}")
    text = "\n".join(lines) or r["parts_text"]
    while len(text) > 1020 and lines:                # Discord field limit
        lines.pop(); text = "\n".join(lines) + "\n…"
    return text


def post_discord(r):
    hook = discord_client.WEBHOOK
    if not hook:
        return
    icon = "🔥" if r["roi"] >= 30 else "🧩"
    fields = [
        {"name": "🧩 Build from Rayburn", "inline": False, "value": _parts_md(r)},
        {"name": "🔢 ASIN (copy)", "inline": True, "value": f"`{r['asin']}`"},
        {"name": "🛒 Amazon", "inline": True,
         "value": f"[View listing](https://www.amazon.co.uk/dp/{r['asin']})"},
        {"name": "📍 SellerAmp", "inline": True, "value": f"[Open in SAS]({sas_url(r)})"},
        {"name": "💷 Bundle cost", "value": f"£{r['cost']:.2f}", "inline": True},
        {"name": f"🛒 Sell ({r['price_src']})", "value": f"£{r['price']:.2f}", "inline": True},
        {"name": "📉 Avg 90d", "value": f"£{r['avg90']:.2f}" if r["avg90"] else "—", "inline": True},
        {"name": "💰 Profit", "value": f"£{r['profit']:.2f}", "inline": True},
        {"name": "📈 ROI", "value": f"{r['roi']:.0f}%", "inline": True},
        {"name": "💸 Fees · VAT", "value": f"£{r['fees']:.2f} · {r['vat']*100:.0f}%", "inline": True},
        {"name": "👥 Sellers", "value": str(r["sellers"]), "inline": True},
        {"name": "🔔 Sold/mo", "value": str(r["monthly"] or "—"), "inline": True},
        {"name": "🎯 Match", "value": f"{r['confidence']} ({r['kind']})", "inline": True},
    ]
    embed = {"title": f"{icon} {r['title'][:240]}", "url": f"https://www.amazon.co.uk/dp/{r['asin']}",
             "color": 0x9B59B6, "fields": fields,
             "footer": {"text": "Rayburn Bundle Finder • check the listing matches before buying"}}
    png = _graph(r["asin"])
    try:
        if png:
            embed["image"] = {"url": "attachment://keepa.png"}
            requests.post(hook, data={"payload_json": json.dumps({"embeds": [embed]})},
                          files={"files[0]": ("keepa.png", png, "image/png")}, timeout=20)
        else:
            requests.post(hook, json={"embeds": [embed]}, timeout=10)
        time.sleep(1.2)
    except Exception as e:
        log.warning("Discord post failed: %s", e)


# ── snapshot baseline & diff ─────────────────────────────────────────────────────

BASELINE_FILE = os.path.join(DATA_DIR, "bundle_baseline_snapshot.json")


def _raw_items(path):
    """{prod_no: {"name", "price", "in_stock"}} for every product in a snapshot file."""
    raw = _read(path, {})
    out = {}
    for v in (raw.values() if isinstance(raw, dict) else raw):
        pn = str(v.get("prod_no", "")).strip()
        if not pn:
            continue
        out[pn] = {"name": (v.get("name") or "").strip(),
                   "price": float(v.get("promo_price") or v.get("unit_price") or 0),
                   "in_stock": bool(v.get("in_stock"))}
    return out


def save_baseline():
    """Remember the snapshot the current results were built from."""
    if os.path.exists(SNAPSHOT_FILE):
        with open(SNAPSHOT_FILE, "rb") as a, open(BASELINE_FILE + ".tmp", "wb") as b:
            b.write(a.read())
        os.replace(BASELINE_FILE + ".tmp", BASELINE_FILE)


def before_new_upload():
    """Called before a new snapshot overwrites the old one: if no baseline exists yet,
    the old snapshot IS the baseline (it's what the existing results came from)."""
    if not os.path.exists(BASELINE_FILE) and os.path.exists(SNAPSHOT_FILE) and results():
        save_baseline()


def diff():
    """What changed between the baseline snapshot and the current one."""
    if not os.path.exists(BASELINE_FILE):
        return None
    old, new = _raw_items(BASELINE_FILE), _raw_items(SNAPSHOT_FILE)
    added = [pn for pn, v in new.items() if v["in_stock"] and pn not in old]
    back = [pn for pn, v in new.items() if v["in_stock"] and pn in old and not old[pn]["in_stock"]]
    gone = [pn for pn, v in old.items() if v["in_stock"] and (pn not in new or not new[pn]["in_stock"])]
    down = [pn for pn, v in new.items() if pn in old and v["price"] and old[pn]["price"]
            and v["price"] < old[pn]["price"] - 0.004]
    up = [pn for pn, v in new.items() if pn in old and v["price"] and old[pn]["price"]
          and v["price"] > old[pn]["price"] + 0.004]
    items = {i["prod_no"]: i for i in load_snapshot()}
    brands = set()
    for pn in added + back:
        it = items.get(pn)
        if it:
            w = _norm(it["name"]).split()
            if w:
                brands.add(w[0])
    groups = brand_groups(list(items.values()))
    searches = [(k, t) for k, t in plan(list(items.values()))["searches"] if k in brands and k in groups]
    return {"added": added, "back": back, "gone": gone, "down": down, "up": up,
            "brands": sorted(brands), "searches": searches,
            "tokens": len(searches) * SEARCH_TOKENS}


# ── run ──────────────────────────────────────────────────────────────────────────

def is_running():
    return progress().get("status") == "running"


def start(resume=True, mode="full"):
    global _thread
    if is_running():
        return False
    if os.path.exists(STOP_FILE):
        os.remove(STOP_FILE)
    _thread = threading.Thread(target=_run, args=(resume, mode), daemon=True)
    _thread.start()
    return True


def stop():
    open(STOP_FILE, "w").close()


BUNDLE_FILTER_DEFAULTS = {"bundle_min_sellers": 2, "bundle_min_monthly": 20}


def bundle_filters():
    st = db.get_all_settings() or {}
    out = {}
    for k, d in BUNDLE_FILTER_DEFAULTS.items():
        try:
            out[k] = int(float(st.get(k, d)))
        except (TypeError, ValueError):
            out[k] = d
    return out


def est_monthly(row):
    """Amazon's 'bought in past month', else rank drops in 30 days (≈ sales)."""
    return row.get("monthly") or row.get("drops30") or 0


def _filters():
    filt = profit_engine.load_filters(db.get_all_settings() or {})
    return filt["min_profit"], filt["min_roi"] * 100


def _set_lead(row, min_profit, min_roi):
    """Recompute the lead flag; returns True if this row has just become a lead."""
    was = row.get("lead", False)
    if row.get("confidence") != "Check" and row.get("roi", 0) > 400:
        row["confidence"] = "Check"
    bf = bundle_filters()
    row["lead"] = (not row.get("unavailable") and not row.get("no_offer")
                   and row["profit"] >= min_profit and row["roi"] >= min_roi
                   and row["confidence"] in ("High", "Medium")
                   and (row.get("sellers") or 0) >= bf["bundle_min_sellers"]
                   and est_monthly(row) >= bf["bundle_min_monthly"])
    return row["lead"] and not was


def _make_row(amz, m, key):
    pf = profit(amz, m)
    if not pf:
        return None
    row = {**{k: amz[k] for k in ("asin", "title", "price", "price_src", "avg90", "sellers",
                                  "monthly", "drops30", "rank", "category", "size", "brand",
                                  "manufacturer")},
           **pf, "kind": m["kind"], "confidence": m["confidence"], "brand": key,
           "ref_pct": amz["ref_pct"], "fba_fee": amz["fba_fee"],
           "parts": [{"prod_no": it["prod_no"], "name": it["name"], "qty": q,
                      "price": it["unit_price"], "unit": it["unit"], "ean": it["ean"],
                      "url": RAYBURN_URL.format(it["prod_no"])} for it, q in m["parts"]],
           "parts_text": " + ".join(f"{q}× {it['name']} (#{it['prod_no']}, £{it['unit_price']:.2f}, {it['unit']})"
                                    for it, q in m["parts"])}
    if row.pop("suspicious", False):
        row["confidence"] = "Check"      # >400% ROI is nearly always a mismatch
    return row


def _parts_text(row):
    return " + ".join(f"{p['qty']}× {p['name']} (#{p['prod_no']}, £{p['price']:.2f}, {p['unit']})"
                      for p in row["parts"])


def _reprice_from_snapshot(found, st, min_profit, min_roi):
    """Apply new Rayburn prices / stock to existing matches (no Keepa tokens)."""
    new = {i["prod_no"]: i for i in load_snapshot()}       # in-stock items only
    changed = 0
    for row in found.values():
        parts = row.get("parts") or []
        if not parts:
            continue
        old_cost = row["cost"]
        missing = [p for p in parts if p["prod_no"] not in new]
        row["unavailable"] = bool(missing)
        for p in parts:
            it = new.get(p["prod_no"])
            if it and abs(it["unit_price"] - p["price"]) > 0.004:
                p["price"] = it["unit_price"]
        new_cost = round(sum(p["price"] * p["qty"] for p in parts), 2)
        if abs(new_cost - old_cost) > 0.004:
            changed += 1
            row["profit"] = round(row["profit"] + old_cost - new_cost, 2)
            row["cost"] = new_cost
            row["roi"] = round(row["profit"] / new_cost * 100, 1) if new_cost else 0
            row["parts_text"] = _parts_text(row)
        if _set_lead(row, min_profit, min_roi):
            st["new_leads"] += 1
            post_discord(row)
    st["repriced"] = changed


def _search_loop(searches, groups, found, done, st, min_profit, min_roi):
    for key, term in searches:
        if os.path.exists(STOP_FILE):
            st["status"] = "stopped"; break
        tag = f"{key}|{term}"
        if tag in done:
            continue
        st.update(current=term, heartbeat=time.time())
        _write(PROGRESS_FILE, st)
        data = keepa_client._request("search", {"domain": 2, "type": "product", "term": term,
                                                "stats": 90, "page": 0})
        for prod in (data or {}).get("products", []) or []:
            amz = _amazon_info(prod)
            if not amz["asin"] or amz["asin"] in found or not amz["price"] or key not in groups:
                continue
            m = match(amz, key, groups[key]["items"])
            if not m:
                continue
            row = _make_row(amz, m, key)
            if not row:
                continue
            found[amz["asin"]] = row
            if _set_lead(row, min_profit, min_roi):
                st["new_leads"] += 1
                post_discord(row)
        done.add(tag)
        st.update(done=sorted(done), matches=len(found), heartbeat=time.time(),
                  leads=sum(1 for r in found.values() if r.get("lead")))
        _write(RESULTS_FILE, sorted(found.values(), key=lambda r: -r["profit"]))
        _write(PROGRESS_FILE, st)


def _recheck_amazon(found, st, min_profit, min_roi, leads_only):
    """Refresh Amazon price / sellers / sales for existing matches (1 token per ASIN)."""
    rows = [r for r in found.values() if not r.get("unavailable")
            and (r.get("lead") or not leads_only) and r.get("confidence") != "Check"]
    asins = [r["asin"] for r in rows]
    st["searches_total"] = (len(asins) + 99) // 100
    for i in range(0, len(asins), 100):
        if os.path.exists(STOP_FILE):
            st["status"] = "stopped"; break
        batch = asins[i:i + 100]
        st.update(current=f"Amazon prices {i + 1}–{i + len(batch)} of {len(asins)}", heartbeat=time.time())
        _write(PROGRESS_FILE, st)
        data = keepa_client._request("product", {"domain": 2, "asin": ",".join(batch), "stats": 90})
        for prod in (data or {}).get("products", []) or []:
            row = found.get(prod.get("asin"))
            if not row:
                continue
            amz = _amazon_info(prod)
            for k in ("avg90", "sellers", "monthly", "drops30", "rank"):
                row[k] = amz[k]
            if not amz["price"]:
                row["no_offer"] = True
                row["lead"] = False
                continue
            row.pop("no_offer", None)
            row["price"], row["price_src"] = amz["price"], amz["price_src"]
            fba = amz["fba_fee"] if amz["fba_fee"] is not None else (row.get("fba_fee") or 3.00)
            ref = amz["price"] * amz["ref_pct"]
            vat = row.get("vat") or 0
            pft = amz["price"] - amz["price"] * vat / (1 + vat) - ref - fba - row["cost"]
            row.update(fees=round(ref + fba, 2), profit=round(pft, 2),
                       roi=round(pft / row["cost"] * 100, 1) if row["cost"] else 0,
                       ref_pct=amz["ref_pct"], fba_fee=fba,
                       checked=datetime.now(timezone.utc).isoformat())
            if _set_lead(row, min_profit, min_roi):
                st["new_leads"] += 1
                post_discord(row)
        st["done"] = list(range(i // 100 + 1))
        st.update(heartbeat=time.time(), leads=sum(1 for r in found.values() if r.get("lead")))
        _write(RESULTS_FILE, sorted(found.values(), key=lambda r: -r["profit"]))
        _write(PROGRESS_FILE, st)


def refilter():
    """Re-apply lead filters to saved results (no tokens, no Discord posts)."""
    min_profit, min_roi = _filters()
    rows = results()
    for r in rows:
        r["lead"] = False
        _set_lead(r, min_profit, min_roi)
    _write(RESULTS_FILE, rows)
    st = _read(PROGRESS_FILE, {})
    st["leads"] = sum(1 for r in rows if r.get("lead"))
    _write(PROGRESS_FILE, st)
    return st["leads"]


def _rematch(found, st, min_profit, min_roi):
    """Re-run the matcher on saved listings with the current rules (no Keepa tokens)."""
    items = load_snapshot()
    groups = brand_groups(items)
    dropped = changed = 0
    for asin, row in list(found.items()):
        g = groups.get(row.get("brand"))
        amz = {"title": row["title"], "brand": row.get("brand_amz") or row.get("brand") or "",
               "manufacturer": row.get("manufacturer") or "", "size": row.get("size") or ""}
        m = match(amz, row.get("brand"), g["items"]) if g else None
        if not m:
            del found[asin]; dropped += 1
            continue
        old_cost = row["cost"]
        new_cost = round(sum(it["unit_price"] * q for it, q in m["parts"]), 2)
        sig_old = (sorted((p["prod_no"], p["qty"]) for p in row.get("parts") or []), row["confidence"])
        row["parts"] = [{"prod_no": it["prod_no"], "name": it["name"], "qty": q,
                         "price": it["unit_price"], "unit": it["unit"], "ean": it["ean"],
                         "url": RAYBURN_URL.format(it["prod_no"])} for it, q in m["parts"]]
        row["parts_text"] = _parts_text(row)
        row["profit"] = round(row["profit"] + old_cost - new_cost, 2)
        row["cost"] = new_cost
        row["roi"] = round(row["profit"] / new_cost * 100, 1) if new_cost else 0
        row["kind"], row["confidence"] = m["kind"], m["confidence"]
        row["vat"] = max(it["vat"] for it, _ in m["parts"])
        row["unavailable"] = False
        row["lead"] = False
        _set_lead(row, min_profit, min_roi)     # no Discord posts for re-matched rows
        if (sorted((p["prod_no"], p["qty"]) for p in row["parts"]), row["confidence"]) != sig_old:
            changed += 1
    st.update(rematched=changed, dropped=dropped)


def _run(resume, mode="full"):
    try:
        _run_inner(resume, mode)
    except Exception as e:
        log.exception("Bundle finder crashed")
        st = _read(PROGRESS_FILE, {})
        st.update(status="error", error=str(e)[:300], heartbeat=time.time())
        _write(PROGRESS_FILE, st)


def _run_inner(resume, mode):
    items = load_snapshot()
    groups = brand_groups(items)
    min_profit, min_roi = _filters()
    prev = _read(PROGRESS_FILE, {})
    st = {"status": "running", "mode": mode, "started": datetime.now(timezone.utc).isoformat(),
          "snapshot_items": len(items), "done": [], "matches": 0, "leads": 0, "new_leads": 0,
          "current": "", "heartbeat": time.time()}

    if mode == "full":
        p = plan(items)
        done = set(prev.get("done", [])) if resume and prev.get("mode", "full") == "full" \
            and prev.get("status") in ("running", "interrupted", "stopped") \
            and prev.get("snapshot_items") == len(items) else set()
        found = {r["asin"]: r for r in results()} if done else {}
        if done:
            st["started"] = prev.get("started") or st["started"]
        st.update(searches_total=len(p["searches"]), done=sorted(done), matches=len(found),
                  tokens_planned=p["tokens"])
        _write(PROGRESS_FILE, st)
        _search_loop(p["searches"], groups, found, done, st, min_profit, min_roi)

    elif mode == "update":
        d = diff() or {"searches": []}
        found = {r["asin"]: r for r in results()}
        st.update(searches_total=len(d["searches"]), matches=len(found),
                  tokens_planned=len(d["searches"]) * SEARCH_TOKENS, current="Repricing existing matches")
        _write(PROGRESS_FILE, st)
        _reprice_from_snapshot(found, st, min_profit, min_roi)
        _write(RESULTS_FILE, sorted(found.values(), key=lambda r: -r["profit"]))
        _search_loop(d["searches"], groups, found, set(), st, min_profit, min_roi)

    elif mode == "rematch":
        found = {r["asin"]: r for r in results()}
        st.update(current="Re-matching saved results", searches_total=1)
        _write(PROGRESS_FILE, st)
        _rematch(found, st, min_profit, min_roi)
        st["done"] = [1]

    else:  # "recheck_leads" / "recheck_all"
        found = {r["asin"]: r for r in results()}
        st.update(matches=len(found))
        _recheck_amazon(found, st, min_profit, min_roi, leads_only=(mode == "recheck_leads"))

    if st["status"] == "running":
        st["status"] = "done"
        if mode in ("full", "update"):
            save_baseline()          # next Update compares against this snapshot
    st.update(current="", heartbeat=time.time(), finished=datetime.now(timezone.utc).isoformat(),
              matches=len(found), leads=sum(1 for r in found.values() if r.get("lead")))
    _write(RESULTS_FILE, sorted(found.values(), key=lambda r: -r["profit"]))
    _write(PROGRESS_FILE, st)
    log.info("Bundle finder (%s) %s: %d matches, %d leads, %d new",
             mode, st["status"], st["matches"], st["leads"], st["new_leads"])
