"""Discord webhook poster — formats leads as embeds."""
import os, time, urllib.parse, logging, requests
from datetime import datetime, timezone

log = logging.getLogger(__name__)

WEBHOOK   = os.environ.get("DISCORD_WEBHOOK", "")
COLOUR    = 0xE91E63   # pink


def configure(webhook_url: str):
    """Override the webhook URL at runtime (e.g. from DB settings)."""
    global WEBHOOK
    if webhook_url:
        WEBHOOK = webhook_url

SAS_BASE  = "https://sas.selleramp.com/sas/lookup/"


def _sas(ean: str, cost_inc: float) -> str:
    return f"{SAS_BASE}?search_term={urllib.parse.quote(str(ean))}&sas_cost_price={round(cost_inc, 2)}"


def _fp(v) -> str:
    return f"£{float(v or 0):.2f}"


def post_lead(lead: dict, product: dict) -> bool:
    """
    lead    — row from leads table
    product — row from products table (title, url, ean, site_name)
    Returns True on success.
    """
    if not WEBHOOK:
        log.warning("DISCORD_WEBHOOK not set — skipping Discord post")
        return False

    roi   = float(lead.get("roi", 0))
    pft   = float(lead.get("profit", 0))
    flag  = "U0001f525" if roi >= 0.30 else "✅"
    name  = (product.get("title") or "Unknown Product")[:90]
    ean   = product.get("ean", "")
    site  = product.get("site_name", "")
    asin  = lead.get("asin", "")
    sell  = lead.get("amazon_price", 0)
    cost_inc = lead.get("cost_inc", 0)
    bsr   = lead.get("bsr") or 0
    monthly  = lead.get("monthly_sales") or 0
    sellers  = lead.get("sellers") or 0
    fba_fee  = lead.get("fba_fee", 0)
    ref_pct  = int((lead.get("ref_pct", 0.08)) * 100)

    now = datetime.now(timezone.utc).strftime("%d %b %Y %H:%M UTC")

    fields = [
        {"name": "U0001f4b7 Cost (ex VAT)", "value": _fp(lead.get("cost_ex")),  "inline": True},
        {"name": "U0001f4b0 New Price",      "value": _fp(lead.get("cost_ex")),  "inline": True},
        {"name": "U0001f4b7 Cost (inc VAT)", "value": _fp(cost_inc),             "inline": True},
        {"name": "U0001f6f7️ Amazon Price",  "value": _fp(sell),                "inline": True},
        {"name": "U0001f4c8 ROI",            "value": f"{roi*100:.1f}%",          "inline": True},
        {"name": "U0001f4b0 Profit",         "value": _fp(pft),                  "inline": True},
        {"name": "U0001f4a6 BSR",            "value": f"{bsr:,}" if bsr else "—", "inline": True},
        {"name": "U0001f514 Est. Sales/mo",  "value": f"{monthly:,}" if monthly else "—", "inline": True},
        {"name": "U0001f465 Sellers",        "value": str(sellers),              "inline": True},
        {"name": "U0001f4b8 FBA + Ref Fee",  "value": f"{_fp(fba_fee)} + {ref_pct}%", "inline": True},
        {"name": "U0001f4ca Stock",          "value": "✅ In Stock",          "inline": True},
        {"name": "U0001f4a2 EAN (copy)",     "value": f"`{ean}`" if ean else "—", "inline": True},
    ]

    if ean:
        fields.append({"name": "U0001f4cd SAS",     "value": f"[Search EAN]({_sas(ean, cost_inc)})", "inline": True})
    if asin:
        fields.append({"name": "U0001f4fb Amazon",  "value": f"[View product](https://www.amazon.co.uk/dp/{asin})", "inline": True})

    embed = {
        "title":  f"{flag} {name}",
        "url":    product.get("url", ""),
        "color":  COLOUR,
        "fields": fields,
        "footer": {"text": f"{site} Monitor • {site.lower().replace(' ', '')}.co.uk | {now}"},
    }

    try:
        r = requests.post(WEBHOOK, json={"embeds": [embed]}, timeout=10)
        if r.status_code == 204:
            return True
        log.error("Discord %d: %s", r.status_code, r.text[:200])
        return False
    except Exception as exc:
        log.error("Discord post error: %s", exc)
        return False
