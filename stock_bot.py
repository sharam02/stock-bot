#!/usr/bin/env python3
"""Watch a product page and send a Discord notification when it comes back in stock.

Detection, tried in order:
  1. Shopify product JSON (<url>.js), if the site is a Shopify store
  2. schema.org JSON-LD "availability" (used by most e-commerce sites)
  3. Text matching: IN_STOCK_TEXT / OUT_OF_STOCK_TEXT phrases in the page HTML
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

URL = os.environ["PRODUCT_URL"]
WEBHOOK = os.environ["DISCORD_WEBHOOK_URL"]
INTERVAL = int(os.getenv("CHECK_INTERVAL_SECONDS", "300"))
OUT_TEXT = [s.strip().lower() for s in os.getenv(
    "OUT_OF_STOCK_TEXT", "out of stock,sold out,currently unavailable,notify me when available").split(",") if s.strip()]
IN_TEXT = [s.strip().lower() for s in os.getenv("IN_STOCK_TEXT", "").split(",") if s.strip()]
STATE_FILE = Path(os.getenv("STATE_FILE", "stock_state.json"))
MODE = os.getenv("DETECTION", "auto")  # auto | shopify | button | jsonld | text

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}


def check_shopify():
    r = requests.get(URL.split("?")[0].rstrip("/") + ".js", headers=HEADERS, timeout=20)
    if r.status_code != 200 or "application/json" not in r.headers.get("content-type", "") and "javascript" not in r.headers.get("content-type", ""):
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if "available" in data:
        return bool(data["available"]), data.get("title", "Item")
    return None


def _walk(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v)


def check_jsonld(html):
    statuses, name = [], None
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for node in _walk(data):
            if node.get("@type") == "Product" and not name:
                name = node.get("name")
            if "availability" in node:
                statuses.append(str(node["availability"]).lower())
    if not statuses:
        return None
    in_stock = any(s.endswith(("instock", "limitedavailability", "onlineonly", "preorder")) for s in statuses)
    return in_stock, name or "Item"


def check_variant_button(html):
    """FIGS-style sites: the buy button carries data-color/data-size for the selected variant.
    In stock = button is enabled (no aria-disabled="true") and doesn't say "sold out"."""
    from urllib.parse import urlparse, parse_qs
    q = {k.lower(): v[0] for k, v in parse_qs(urlparse(URL).query).items()}
    color, size, fit = q.get("color"), q.get("size"), q.get("fit", "regular")
    if not (color and size):
        return None
    name = re.search(r'<meta property="og:title" content="([^"]+)"', html)
    import html as _h
    name = f"{_h.unescape(name.group(1)) if name else 'Item'} (size {size}{', ' + fit.title() if fit != 'regular' else ''})"
    for m in re.finditer(r'<button\b([^>]*\bdata-size="[^"]*"[^>]*)>(.*?)</button>', html, re.S | re.I):
        attrs, inner = m.group(1), m.group(2)
        get = lambda a: (re.search(rf'\bdata-{a}="([^"]*)"', attrs) or [None, None])[1]
        if (get("color") or "").lower() == color.lower() and (get("size") or "").lower() == size.lower() \
                and (get("fit") or "regular").lower() == fit.lower():
            disabled = 'aria-disabled="true"' in attrs or re.search(r'\bdisabled\b(?!=")', attrs)
            sold_out = "sold out" in re.sub(r"<[^>]+>", " ", inner).lower()
            return (not disabled and not sold_out), name
    return None


def check_text(html):
    low = html.lower()
    if IN_TEXT:
        return any(t in low for t in IN_TEXT), "Item"
    return not any(t in low for t in OUT_TEXT), "Item"


def is_in_stock():
    if MODE in ("auto", "shopify"):
        res = check_shopify()
        if res or MODE == "shopify":
            return res
    r = requests.get(URL, headers=HEADERS, timeout=20)
    r.raise_for_status()
    if MODE in ("auto", "button"):
        res = check_variant_button(r.text)
        if res or MODE == "button":
            return res
    if MODE in ("auto", "jsonld"):
        res = check_jsonld(r.text)
        if res or MODE == "jsonld":
            return res
    return check_text(r.text)


def notify(name):
    msg = {
        "content": os.getenv("DISCORD_MENTION", ""),
        "embeds": [{
            "title": f"✅ Back in stock: {name}",
            "url": URL,
            "description": f"[Buy it now]({URL})",
            "color": 0x2ECC71,
        }],
    }
    requests.post(WEBHOOK, json=msg, timeout=20).raise_for_status()


def load_state():
    try:
        return json.loads(STATE_FILE.read_text()).get("in_stock")
    except (OSError, ValueError):
        return None


def save_state(in_stock):
    STATE_FILE.write_text(json.dumps({"in_stock": in_stock, "checked": time.time()}))


def check_once():
    res = is_in_stock()
    if res is None:
        print("Could not determine stock status; try DETECTION=text with IN_STOCK_TEXT.", file=sys.stderr)
        return
    in_stock, name = res
    prev = load_state()
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {name}: {'IN STOCK' if in_stock else 'out of stock'}")
    # Notify only on the out-of-stock -> in-stock transition (or first run if NOTIFY_ON_FIRST_RUN=1)
    if in_stock and (prev is False or (prev is None and os.getenv("NOTIFY_ON_FIRST_RUN") == "1")):
        notify(name)
        print("Discord notification sent.")
    save_state(in_stock)


if __name__ == "__main__":
    if "--test-notify" in sys.argv:
        notify("Test item (this is a test)")
        sys.exit(0)
    if "--once" in sys.argv:
        check_once()
        sys.exit(0)
    while True:
        try:
            check_once()
        except Exception as e:  # keep running through transient errors
            print(f"Error: {e}", file=sys.stderr)
        time.sleep(INTERVAL)
