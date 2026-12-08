#!/usr/bin/env python3
"""
Croma -- iPhone 15 / 16 / 17 and PlayStation 5 stock monitor (pincode-serviceable).

Croma (Tata) runs on a SAP-Commerce backend fronted by api.croma.com. Its search
/ product-listing APIs (/product/, /searchservices/) sit behind Akamai Bot Manager
and return 403 to any headless client -- so handsets CANNOT be discovered by search
from GitHub Actions. BUT two per-product endpoints are NOT bot-gated and answer a
plain server request (curl_cffi Chrome impersonation, no auth token, no cookies):

  1. Price  : GET  /pricing-services/v2/price/national?itemIds=<sku>&pincode=<pin>
              (header channel: EC) -> pricelist[].sellingPriceValue / mrpValue.
              NOTE: the older /sku/v1/essentialcombo endpoint is being deprecated --
              it still answers for iPhone 15 but returns [] for 16/17, so it is NOT
              used for price. essentialcombo is kept only as a best-effort NAME
              lookup for SKUs added via CROMA_PRODUCTS that aren't in the seed map.
  2. Stock  : POST /inventory/oms/v2/tms/details-pwa/
              body asks 3 fulfillment types (HDEL home-delivery, STOR store
              pickup, SDEL same-day) for <itemID> at <zipCode>. A fulfilled
              line lands in promise.suggestedOption.option.promiseLines; an
              unfulfilled one in unavailableLines. A promiseLine is treated as
              in-stock only after a SECOND call re-confirms it
              (CROMA_CONFIRM_DELAY_SECONDS later, default 20s) -- this ATP
              "delivery promise" endpoint has been observed to flicker a
              promiseLine in/out every few minutes for a SKU that is actually
              out of stock (real-world case: iPhone 16 White 309692 alternated
              IN STOCK / out of stock every ~5-min poll with no purchase
              activity to explain it), causing false-positive alerts that show
              OOS the moment you click Buy. Requiring two agreeing calls
              filters that single-poll noise.

Because search is gated, watched handsets are SEEDED (_PRODUCTS: SKU -> name + page
path) with the base iPhone 15/16/17 colours Croma lists today -- pricing-services
returns only a price, no name/URL, so those are carried in the seed. Override the
whole set via CROMA_PRODUCTS (comma-separated SKUs); seeded SKUs keep their name,
env-only SKUs fall back to an essentialcombo name lookup. The _is_handset name
filter keeps this to base models only (no Pro / Plus / Air / mini / e).
The explicitly seeded PlayStation 5 is also supported via CROMA_PRODUCTS=326340.

Alert condition: a watched base iPhone is serviceable (in stock) at the pincode via
any fulfillment type. By default no discount is required -- every watched model alerts
on stock alone. Any models listed in CROMA_DISCOUNT_MODELS or SKUs listed in
CROMA_DISCOUNT_SKUS ADDITIONALLY require a real discount (selling price below MRP);
an in-stock but full-MRP unit of a gated model/SKU is logged but not alerted.
The four seeded iPhone 17 new-price SKUs also require a selling price strictly
below Rs.90,000, regardless of discount-gate configuration.
"""

import os
import re
import sys
import json
import time
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from iphone_models import models_summary

try:
    from curl_cffi import requests as cffi_requests
    _SESSION = cffi_requests.Session(impersonate="chrome120")
    def _get(url, **kw): return _SESSION.get(url, **kw)
    def _post(url, **kw): return _SESSION.post(url, **kw)
except ImportError:
    import requests as _requests
    _SESSION = _requests.Session()
    def _get(url, **kw): return _SESSION.get(url, **kw)
    def _post(url, **kw): return _SESSION.post(url, **kw)

try:
    import requests  # for RequestException type only
except ImportError:
    print("Error: pip install -r requirements.txt")
    sys.exit(1)

IST = timezone(timedelta(hours=5, minutes=30))
COOLDOWN_HOURS = float(os.environ.get(
    "CROMA_COOLDOWN_HOURS", os.environ.get("ALERT_COOLDOWN_HOURS", 5 / 60)))
STATE_DIR = Path(".alert_state")
STATE_FILE = STATE_DIR / "last_alert.json"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")

# Pincodes to watch (comma-separated). A phone alerts if it is serviceable at ANY
# of them; each in-stock line names the store and the serviceable pincode.
PINCODES = [p.strip() for p in os.environ.get("CROMA_PINCODE", "560035,560048").split(",") if p.strip()]
# Which iPhone number-series to watch (comma-separated). Sub-variants such as
# "17 Pro", "16 Plus", "17e" are excluded automatically by _is_handset.
MODELS = [m.strip() for m in os.environ.get("CROMA_MODELS", "15,16,17").split(",") if m.strip()]
EXCLUDED_COLORS = {
    c.strip().lower()
    for c in os.environ.get("CROMA_EXCLUDED_COLORS", "").split(",")
    if c.strip()
}
# Seconds to wait before re-verifying a stock hit with a second inventory call; Croma's
# ATP promise endpoint has been observed to flicker in/out for SKUs that are actually
# out of stock (see check_stock docstring). Set to 0 to alert on the first hit alone.
CONFIRM_DELAY_SECONDS = float(os.environ.get("CROMA_CONFIRM_DELAY_SECONDS", "20"))
# Models that require a real discount (selling price < MRP) to alert; a watched model NOT
# in this set alerts on stock alone. Default empty: no discount gate, all models alert on stock.
DISCOUNT_MODELS = {m.strip() for m in os.environ.get("CROMA_DISCOUNT_MODELS", "").split(",") if m.strip()}
# Individual SKUs that require a real discount to alert. Croma sometimes creates new
# product IDs for the same colour/phone at a different list price; keep these
# stock-monitored without stock-only alerts.
DISCOUNT_SKUS = {
    s.strip()
    for s in os.environ.get("CROMA_DISCOUNT_SKUS", "324530,324462,324465,324468").split(",")
    if s.strip()
}
IPHONE17_NEW_PRICE_SKUS = {"324530", "324462", "324465", "324468"}
IPHONE17_NEW_PRICE_LIMIT = 90000
PLAYSTATION_SKU = "326340"

# Watched products: SKU -> {name, path}. Seeded with the base iPhone 15/16/17 colours
# Croma lists today; search is Akamai-gated so SKUs can't be discovered headlessly, and
# pricing-services returns only a price (no name/URL), so both are carried here. Add a
# colour by adding a line; override the whole watch-list via CROMA_PRODUCTS.
_PRODUCTS: Dict[str, Dict[str, str]] = {
    # iPhone 15 (128GB)
    "300652": {"name": "Apple iPhone 15 (128GB, Black)",       "path": "/apple-iphone-15-128gb-black-/p/300652"},
    "300684": {"name": "Apple iPhone 15 (128GB, Blue)",        "path": "/apple-iphone-15-128gb-blue-/p/300684"},
    "300679": {"name": "Apple iPhone 15 (128GB, Pink)",        "path": "/apple-iphone-15-128gb-pink-/p/300679"},
    "300825": {"name": "Apple iPhone 15 (128GB, Yellow)",      "path": "/apple-iphone-15-128gb-yellow-/p/300825"},
    "300665": {"name": "Apple iPhone 15 (128GB, Green)",       "path": "/apple-iphone-15-128gb-green-/p/300665"},
    # iPhone 16 (128GB)
    "309621": {"name": "Apple iPhone 16 (128GB, Black)",       "path": "/apple-iphone-16-128gb-black-/p/309621"},
    "309692": {"name": "Apple iPhone 16 (128GB, White)",       "path": "/apple-iphone-16-128gb-white-/p/309692"},
    "309695": {"name": "Apple iPhone 16 (128GB, Teal)",        "path": "/apple-iphone-16-128gb-teal-/p/309695"},
    "309693": {"name": "Apple iPhone 16 (128GB, Pink)",        "path": "/apple-iphone-16-128gb-pink-/p/309693"},
    "309694": {"name": "Apple iPhone 16 (128GB, Ultramarine)", "path": "/apple-iphone-16-128gb-ultramarine-/p/309694"},
    # iPhone 17 (256GB)
    "317396": {"name": "Apple iPhone 17 (256GB, Black, old price SKU)", "path": "/apple-iphone-17-256gb-black-/p/317396"},
    "317398": {"name": "Apple iPhone 17 (256GB, White)",       "path": "/apple-iphone-17-256gb-white-/p/317398"},
    "317400": {"name": "Apple iPhone 17 (256GB, Mist Blue, old price SKU)", "path": "/apple-iphone-17-256gb-mist-blue-/p/317400"},
    "317401": {"name": "Apple iPhone 17 (256GB, Lavender, old price SKU)", "path": "/apple-iphone-17-256gb-lavender-/p/317401"},
    "317403": {"name": "Apple iPhone 17 (256GB, Sage, old price SKU)", "path": "/apple-iphone-17-256gb-sage-/p/317403"},
    "324530": {"name": "Apple iPhone 17 (256GB, Black, new price SKU)", "path": "/apple-iphone-17-256gb-black-/p/324530"},
    "324462": {"name": "Apple iPhone 17 (256GB, Mist Blue, new price SKU)", "path": "/apple-iphone-17-256gb-mist-blue-/p/324462"},
    "324465": {"name": "Apple iPhone 17 (256GB, Lavender, new price SKU)", "path": "/apple-iphone-17-256gb-lavender-/p/324465"},
    "324468": {"name": "Apple iPhone 17 (256GB, Sage, new price SKU)", "path": "/apple-iphone-17-256gb-sage-/p/324468"},
    PLAYSTATION_SKU: {
        "name": "Sony PlayStation 5 (825GB SSD, Digital Edition Slim, White)",
        "path": "/sony-playstation-5-825gb-ssd-digital-edition-slim-gaming-console-white-/p/326340",
    },
}

BASE = "https://api.croma.com"
ESSENTIAL_URL = f"{BASE}/sku/v1/essentialcombo"
PRICING_URL = f"{BASE}/pricing-services/v2/price/national"
INVENTORY_URL = f"{BASE}/inventory/oms/v2/tms/details-pwa/"
STORE_URL = f"{BASE}/lookup/mobile-app/v1/storelocation"
PRODUCT_BASE_URL = "https://www.croma.com"
SEARCH_URL = "https://www.croma.com/search/?q=apple%20iphone"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.croma.com",
    "Referer": "https://www.croma.com/",
    # pricing-services rejects the request (400 "Invalid value for header 'channel'")
    # without this; EC = the e-commerce channel the website uses.
    "channel": "EC",
}

# Fulfillment types Croma checks, mapped to human labels for the alert.
FULFILLMENT = {"HDEL": "Home delivery", "STOR": "Store pickup", "SDEL": "Same-day delivery"}

# Accessory keywords -- exclude so only real handsets remain.
_ACCESSORY = re.compile(
    r"\b(case|cover|strap|glass|protector|charger|cable|adapter|screen|guard|"
    r"skin|holder|mount|stand|airpod|watch|band|tempered|wallet|magsafe|finewoven|"
    r"battery|power|pouch|sleeve|lens|film|dock|grip)\b", re.I)


def _is_handset(name: str) -> bool:
    """True only for the exact base iPhone models in MODELS.

    Excludes variant suffixes -- Plus, Pro, Pro Max, Air, mini, and the 'e' models
    (e.g. 17e). "iPhone 17" matches; "iPhone 17 Pro" / "17e" / "16 Plus" do not.
    """
    if not re.search(r"\bi[pP]hone\b", name, re.I):
        return False
    if _ACCESSORY.search(name):
        return False
    # storage present (e.g. "128GB", "256 GB", "1 TB")
    if not re.search(r"\d+\s*(GB|TB)\b", name, re.I):
        return False
    # exact base model: number followed by a word boundary (kills "17e") and NOT by a
    # variant word (kills "16 Plus", "17 Pro", "17 Pro Max", "Air", "mini").
    pattern = (r"\bi[pP]hone\s*(" + "|".join(map(re.escape, MODELS)) +
               r")\b(?!\s*(?:plus|pro|max|air|mini))")
    return bool(re.search(pattern, name, re.I))


def _model_num(name: str) -> Optional[str]:
    """The iPhone number-series in a name ("Apple iPhone 16 (128GB, Teal)" -> "16")."""
    m = re.search(r"i[pP]hone\s*(\d{1,2})", name or "")
    return m.group(1) if m else None


def _is_excluded_color(name: str) -> bool:
    name_lower = name.lower()
    return any(re.search(rf"\b{re.escape(color)}\b", name_lower) for color in EXCLUDED_COLORS)


def _discount(product: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """{'amount','pct'} when selling price is below MRP, else None (missing data / full MRP)."""
    try:
        price = float(product.get("price"))
        mrp = float(product.get("mrp"))
    except (TypeError, ValueError):
        return None
    if mrp <= 0 or price <= 0 or price >= mrp:
        return None
    amt = mrp - price
    return {"amount": amt, "pct": amt / mrp * 100}


def _passes_gate(product: Dict[str, Any]) -> bool:
    """Apply the new-SKU price ceiling and any configured discount requirement."""
    if product.get("sku") in IPHONE17_NEW_PRICE_SKUS:
        try:
            price = float(product.get("price"))
        except (TypeError, ValueError):
            return False
        if not 0 < price < IPHONE17_NEW_PRICE_LIMIT:
            return False
    if product.get("sku") in DISCOUNT_SKUS or _model_num(product["name"]) in DISCOUNT_MODELS:
        return _discount(product) is not None
    return True


def get_ist_now():
    return datetime.now(IST)


def should_send_alert(alert_type: str) -> bool:
    STATE_DIR.mkdir(exist_ok=True)
    if not STATE_FILE.exists():
        return True
    try:
        state = json.loads(STATE_FILE.read_text())
        last = state.get(alert_type)
        if not last:
            return True
        last_time = datetime.fromisoformat(last)
        if last_time.tzinfo is None:
            last_time = last_time.replace(tzinfo=IST)
        elapsed_h = (get_ist_now() - last_time).total_seconds() / 3600
        if elapsed_h < COOLDOWN_HOURS:
            print(f"[{get_ist_now()}] Cooldown active for {alert_type}: {elapsed_h:.2f}h / {COOLDOWN_HOURS}h")
            return False
        return True
    except Exception as e:
        print(f"[{get_ist_now()}] Warning reading state: {e}")
        return True


def record_alert(alert_type: str):
    STATE_DIR.mkdir(exist_ok=True)
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    state[alert_type] = get_ist_now().isoformat()
    STATE_FILE.write_text(json.dumps(state, indent=2))


def _skus() -> List[str]:
    raw = os.environ.get("CROMA_PRODUCTS", "").strip()
    if raw:
        return [s.strip() for s in raw.split(",") if s.strip()]
    return [sku for sku in _PRODUCTS if sku != PLAYSTATION_SKU]


# Ship-node -> "Store name, City" resolver. The inventory API returns the fulfilling
# node as a store code (e.g. "A736"); Croma's public store directory keys every store
# by that same code, so we can name the location. Fetched once per run, lazily (only
# when there IS an in-stock match), and cached for the process.
_STORE_DIR: Optional[Dict[str, str]] = None


def _store_dir() -> Dict[str, str]:
    global _STORE_DIR
    if _STORE_DIR is not None:
        return _STORE_DIR
    _STORE_DIR = {}
    try:
        r = _get(STORE_URL, params={"pageSize": "1000", "sort": "asc",
                                    "radius": "25000", "fields": "FULL"},
                 headers=HEADERS, timeout=30)
        r.raise_for_status()
        for st in (r.json() or {}).get("stores") or []:
            code = st.get("name")
            if not code:
                continue
            addr = st.get("address") or {}
            city = (addr.get("city") or {}).get("name") or addr.get("town") or ""
            label = st.get("displayName") or f"Store {code}"
            _STORE_DIR[code] = f"{label}, {city}".rstrip(", ") if city else label
    except (requests.RequestException, ValueError) as e:
        print(f"[{get_ist_now()}] store directory fetch failed: {e}")
    return _STORE_DIR


def _resolve_node(node: Optional[str]) -> str:
    if not node:
        return ""
    return _store_dir().get(node) or f"node {node}"


def _price(sku: str, pincode: str) -> Optional[Dict[str, float]]:
    """{'price','mrp'} from pricing-services (needs channel: EC header), or None if the
    SKU has no live price entry (delisted) or the call fails."""
    try:
        r = _get(PRICING_URL, params={"itemIds": sku, "pincode": pincode},
                 headers=HEADERS, timeout=30)
        r.raise_for_status()
        pl = (r.json() or {}).get("pricelist") or []
    except (requests.RequestException, ValueError) as e:
        print(f"[{get_ist_now()}] pricing failed for {sku}: {e}")
        return None
    if not pl:
        return None
    row = pl[0]
    try:
        return {"price": float(row.get("sellingPriceValue")),
                "mrp": float(row.get("mrpValue"))}
    except (TypeError, ValueError):
        return None


def _essential_name(sku: str) -> Optional[str]:
    """Best-effort product name from the legacy essentialcombo endpoint. Works for
    iPhone 15; returns None for 16/17 (deprecated there). Used only for SKUs added via
    CROMA_PRODUCTS that aren't in the seed map."""
    try:
        r = _get(ESSENTIAL_URL, params={"pinCode": PINCODES[0], "ProductSkus": sku},
                 headers=HEADERS, timeout=30)
        r.raise_for_status()
        data = r.json() or []
    except (requests.RequestException, ValueError):
        return None
    if not data:
        return None
    return ((data[0].get("images") or {}).get("altText") or "").strip() or None


def fetch_product(sku: str) -> Optional[Dict[str, Any]]:
    """Live price via pricing-services; name/URL from the seed map (essentialcombo name
    fallback for env-only SKUs). Returns None if the SKU has no live price or isn't a
    watched base handset or the explicitly seeded PlayStation."""
    price = _price(sku, PINCODES[0])
    if price is None:
        print(f"[{get_ist_now()}] {sku}: no live price (delisted?) -- skipping")
        return None
    meta = _PRODUCTS.get(sku)
    name = meta["name"] if meta else _essential_name(sku)
    # Apply the base-handset / model filter only when we have a real name (seed or
    # essentialcombo). An env-only SKU with no resolvable name is trusted as seeded.
    if name:
        if sku != PLAYSTATION_SKU and not _is_handset(name):
            print(f"[{get_ist_now()}] {name!r} is not a watched base handset -- skipping")
            return None
    else:
        name = f"Apple iPhone (Croma SKU {sku})"
    path = meta["path"] if meta else f"/p/{sku}"
    return {
        "sku": sku,
        "name": name,
        "price": price["price"],
        "mrp": price["mrp"],
        "url": PRODUCT_BASE_URL + path,
    }


def _inventory_body(sku: str, pincode: str) -> Dict[str, Any]:
    def line(ft: str, lid: str) -> Dict[str, Any]:
        return {
            "fulfillmentType": ft, "mch": "", "itemID": sku, "lineId": lid,
            "categoryType": "mobile", "reqEndDate": "2500-01-01", "reqStartDate": "",
            "requiredQty": "1",
            "shipToAddress": {"company": "", "country": "", "city": "", "mobilePhone": "",
                              "state": "", "zipCode": pincode,
                              "extn": {"irlAddressLine1": "", "irlAddressLine2": ""}},
            "extn": {"widerStoreFlag": "N"},
        }
    return {"promise": {"allocationRuleID": "SYSTEM", "checkInventory": "Y",
                        "organizationCode": "CROMA", "sourcingClassification": "EC",
                        "promiseLines": {"promiseLine": [
                            line("HDEL", "1"), line("STOR", "2"), line("SDEL", "3")]}}}


def _stock_at(sku: str, pincode: str) -> List[Dict[str, Any]]:
    """Available fulfillments for a SKU at one pincode (empty if out of stock)."""
    try:
        r = _post(INVENTORY_URL, data=json.dumps(_inventory_body(sku, pincode)),
                  headers={**HEADERS, "Content-Type": "application/json"}, timeout=30)
        r.raise_for_status()
        promise = (r.json() or {}).get("promise") or {}
    except (requests.RequestException, ValueError) as e:
        print(f"[{get_ist_now()}] inventory failed for {sku} @ {pincode}: {e}")
        return []

    lines = (((promise.get("suggestedOption") or {}).get("option") or {})
             .get("promiseLines") or {}).get("promiseLine") or []
    out = []
    for ln in lines:
        method = FULFILLMENT.get(ln.get("fulfillmentType"), ln.get("fulfillmentType"))
        for a in ((ln.get("assignments") or {}).get("assignment") or [{}]):
            out.append({"method": method, "node": a.get("shipNode"),
                        "delivery": a.get("deliveryDate"), "pincode": pincode})
    return out


def check_stock(product: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return stock info if the SKU is serviceable at ANY watched pincode, else None.

    Croma's inventory endpoint is an ATP "delivery promise" check, not the real-time
    sellable-stock check used by Add to Bag / checkout -- it has been observed to
    flicker a promiseLine in and out every few minutes for a SKU that is actually
    out of stock (no real purchase activity could explain oscillating every ~5 min),
    causing false-positive "in stock" alerts that show OOS when you actually try to
    buy. To filter that noise, a first hit is re-verified with a second call after a
    short delay (CROMA_CONFIRM_DELAY_SECONDS, default 20s) before being trusted; only
    fulfillment lines present in BOTH checks are reported. Set
    CROMA_CONFIRM_DELAY_SECONDS=0 to disable and alert on the first hit alone.
    """
    fulfillments: List[Dict[str, Any]] = []
    for pincode in PINCODES:
        fulfillments.extend(_stock_at(product["sku"], pincode))
    if not fulfillments:
        return None

    delay = CONFIRM_DELAY_SECONDS
    if delay > 0:
        time.sleep(delay)
        confirm: List[Dict[str, Any]] = []
        for pincode in PINCODES:
            confirm.extend(_stock_at(product["sku"], pincode))
        confirm_keys = {(f.get("method"), f.get("node"), f.get("pincode")) for f in confirm}
        fulfillments = [f for f in fulfillments
                        if (f.get("method"), f.get("node"), f.get("pincode")) in confirm_keys]
        if not fulfillments:
            print(f"[{get_ist_now()}] {product['name']:45.45}  flickered out on re-check "
                  f"({delay:.0f}s later) -- not alerting (likely a false-positive promise)")
            return None

    return {**product, "fulfillments": fulfillments}


def _fmt_date(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso).strftime("%d %b, %I:%M %p")
    except Exception:
        return iso.split("T")[0]


def _where_lines(fulfillments: List[Dict[str, Any]]) -> List[str]:
    """One readable line per available fulfillment: method, store/city, pincode, ETA."""
    seen, out = set(), []
    for f in fulfillments:
        store = _resolve_node(f.get("node"))
        key = (f.get("method"), store, f.get("pincode"))
        if key in seen:
            continue
        seen.add(key)
        parts = [f.get("method") or "Available"]
        if store:
            parts.append(f"from {store}")
        if f.get("pincode"):
            parts.append(f"to {f['pincode']}")
        eta = _fmt_date(f.get("delivery"))
        if eta:
            parts.append(f"by {eta}")
        out.append("    * " + " ".join(parts))
    return out


def _stock_lines(matches: List[Dict[str, Any]]) -> List[str]:
    lines = []
    for m in matches:
        price = ""
        if m.get("price"):
            price = f" -- Rs.{float(m['price']):.0f}"
            d = _discount(m)
            if d:
                price += (f" (MRP Rs.{float(m['mrp']):.0f}, "
                          f"save Rs.{d['amount']:.0f} / {d['pct']:.0f}%)")
        lines.append(f"- {m['name']}{price}")
        lines.extend(_where_lines(m.get("fulfillments") or []))
        lines.append(f"    * {m['url']}")
    return lines


def send_alert(matches: List[Dict[str, Any]]) -> bool:
    pins = "/".join(PINCODES)
    phones = [m for m in matches if m["sku"] != PLAYSTATION_SKU]
    labels = [models_summary(m["name"] for m in phones)] if phones else []
    if any(m["sku"] == PLAYSTATION_SKU for m in matches):
        labels.append("PlayStation 5")
    models = " + ".join(labels)
    subject = f"Croma: {models} in stock @ {pins} -- {len(matches)} variant(s)"
    title = f"{models} in stock at Croma ({len(matches)})"
    click_url = matches[0]["url"] if matches else SEARCH_URL
    shop_url = SEARCH_URL if phones else click_url
    body = "\n".join(
        [f"{models} in stock / serviceable at {pins} on Croma:", ""]
        + _stock_lines(matches)
        + ["", f"Shop: {shop_url}"]
    )
    ntfy_ok = email_ok = False

    if NTFY_TOPIC:
        try:
            _post(
                f"https://ntfy.sh/{NTFY_TOPIC}",
                data=body.encode("utf-8"),
                headers={"Title": title, "Priority": "high",
                         "Tags": "iphone,croma" if phones else "video_game,croma",
                         "Click": click_url},
                timeout=15,
            ).raise_for_status()
            print(f"[{get_ist_now()}] ntfy sent")
            ntfy_ok = True
        except Exception as e:
            print(f"[{get_ist_now()}] ntfy failed: {e}")
    else:
        print(f"[{get_ist_now()}] ntfy not configured (NTFY_TOPIC empty)")

    sender = os.environ.get("SENDER_EMAIL")
    receiver = os.environ.get("RECEIVER_EMAIL")
    password = os.environ.get("EMAIL_PASSWORD")
    if all([sender, receiver, password]):
        try:
            ist_time = get_ist_now().strftime("%Y-%m-%d %H:%M:%S IST")
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = sender
            msg["To"] = receiver
            msg.attach(MIMEText(body + f"\n\nTime: {ist_time}", "plain"))
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                server.login(sender, password)
                server.send_message(msg)
            print(f"[{get_ist_now()}] email sent to {receiver}")
            email_ok = True
        except Exception as e:
            print(f"[{get_ist_now()}] email failed: {e}")
    else:
        print(f"[{get_ist_now()}] email not configured")

    return ntfy_ok or email_ok


def check_croma_iphone():
    print("=" * 60)
    print(f"Croma stock monitor -- {get_ist_now()}")
    print(f"Pincodes: {', '.join(PINCODES)}   Models: {', '.join(MODELS)}   SKUs: {len(_skus())}")
    print("=" * 60)

    matches: List[Dict[str, Any]] = []
    for sku in _skus():
        product = fetch_product(sku)
        if not product:
            continue
        if _is_excluded_color(product["name"]):
            print(f"[{get_ist_now()}] {product['name']:45.45}  skipping (excluded color)")
            continue
        info = check_stock(product)
        if not info:
            print(f"[{get_ist_now()}] {product['name']:45.45}  out of stock")
            continue
        methods = sorted({f["method"] for f in info["fulfillments"] if f.get("method")})
        if not _passes_gate(info):
            reason = "discount required"
            if info.get("sku") in IPHONE17_NEW_PRICE_SKUS:
                reason = f"selling price must be below Rs.{IPHONE17_NEW_PRICE_LIMIT}; discount required if configured"
            print(f"[{get_ist_now()}] {info['name']:45.45}  IN STOCK "
                  f"(selling price: {info.get('price')}, MRP: {info.get('mrp')}) "
                  f"-- skipping ({reason})")
            continue
        d = _discount(info)
        tag = f"save Rs.{d['amount']:.0f} / {d['pct']:.0f}%" if d else "stock-only"
        print(f"[{get_ist_now()}] {info['name']:45.45}  IN STOCK ({', '.join(methods)}) [{tag}]")
        matches.append(info)

    if not matches:
        print(f"[{get_ist_now()}] No watched product in stock meeting alert criteria "
              f"at {', '.join(PINCODES)} on Croma.")
        return False

    print(f"[{get_ist_now()}] IN STOCK: {[m['name'] for m in matches]}")
    alert_type = "croma_playstation" if all(m["sku"] == PLAYSTATION_SKU for m in matches) else "croma_iphone"
    if not should_send_alert(alert_type):
        return False

    ok = send_alert(matches)
    if ok:
        record_alert(alert_type)
    return ok


if __name__ == "__main__":
    try:
        check_croma_iphone()
    except Exception as e:
        print(f"[{datetime.now()}] Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
