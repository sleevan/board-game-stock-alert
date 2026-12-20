#!/usr/bin/env python3
"""
Board game stock alert.

Emails you when a board game is IN STOCK at an online store.
Pre-orders and backorders never trigger an email.

You give it game titles (publisher optional). It searches each store's
catalogue by title, so it finds a game as soon as a store lists it - you
don't need product links. Store search works on Shopify stores, which covers
most Canadian hobby-game shops. If the search misses a listing, add its link
to the game with add-url (or "Add a link" on the web page).

Standard library only - no pip installs needed.

Usage:
    python stock_alert.py add "Thirty Years of Misery" --publisher "VUCA Simulations"
    python stock_alert.py remove "Thirty Years of Misery"
    python stock_alert.py add-url "Thirty Years of Misery" https://somestore.ca/products/misery
    python stock_alert.py remove-url "Thirty Years of Misery" https://somestore.ca/products/misery
    python stock_alert.py list
    python stock_alert.py              # check once (what the scheduler runs)
    python stock_alert.py --dry-run    # show what it sees; no email, no state saved
    python stock_alert.py --loop 30    # keep running, checking every 30 minutes
    python stock_alert.py --test-email # send a test email to confirm SMTP works
"""
import argparse
import contextlib
import threading
import calendar
import html as htmllib
import json
import os
import re
import smtplib
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
ENV_PATH = HERE / ".env"
OUTBOX_PATH = HERE / "outbox.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

IN_STOCK = "in_stock"
PREORDER = "preorder"          # never notifies
OUT_OF_STOCK = "out_of_stock"
NOT_LISTED = "not_listed"      # store searched fine, game just isn't there yet
UNKNOWN = "unknown"            # check failed

LABELS = {
    IN_STOCK: "IN STOCK",
    PREORDER: "pre-order (ignored)",
    OUT_OF_STOCK: "out of stock",
    NOT_LISTED: "not listed yet",
    UNKNOWN: "check failed",
}

PREORDER_RE = re.compile(r"\bpre[\s\-]?order|\bpre[\s\-]?sale|\bback[\s\-]?order|\bcoming soon\b", re.I)


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
def fetch(url, timeout=25):
    """GET a page; on 'too many requests' (429) or 'busy' (503), wait briefly and retry once.
    (Longer Shopify slow-downs are handled centrally in check_search.)"""
    for attempt in range(2):
        try:
            return _fetch_once(url, timeout)
        except HTTPError as exc:
            if exc.code not in (429, 503) or attempt == 1:
                raise
            try:
                wait = float(exc.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                wait = 0
            time.sleep(min(max(wait, 3), 10))


def _fetch_once(url, timeout=25):
    req = Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-CA,en;q=0.9",
        # Shopify stores that sell abroad can switch to US dollars by visitor location or language;
        # this cookie (plus currency=CAD on Shopify addresses) keeps prices in Canadian dollars.
        "Cookie": "localization=CA; cart_currency=CAD",
    })
    with urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def fetch_json(url):
    return json.loads(fetch(url))


def normalize(text):
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()  # Trône -> Trone
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# Words stores add to titles that don't change which game it is (compared after normalize()).
_TITLE_NOISE = re.compile(
    r"\b(?:pre ?orders?|pre ?sales?|back ?orders?|"
    r"en|eng|english|anglais|anglaise|version anglaise|fr|french|francais|version francaise|"
    r"multi|multilingual|multilingue|bilingual|bilingue|"
    r"the board ?game|board ?game|jeu de societe)\b")
# Edition wording: still the same title, but worth asking about.
_TITLE_EDITION = re.compile(
    r"\b(?:(?:\d+(?:st|nd|rd|th)|new|revised|second|third|anniversary|deluxe|collector s|"
    r"standard|retail|kickstarter|ks|limited|special|reprint)\s+)?edition\b|\b\d+(?:st|nd|rd|th) ed\b")


_BRACKETED = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")


def title_core(title):
    """(core words, had_edition_words) for comparing a listing title with a watched title.
    Anything in brackets - (New Edition), [French], {EN} - is ignored."""
    unbracketed = _BRACKETED.sub(" ", title or "")
    t = normalize(unbracketed) or normalize(title)
    had_edition = bool(_TITLE_EDITION.search(t))
    t = _TITLE_EDITION.sub(" ", t)
    core = re.sub(r"\s+", " ", _TITLE_NOISE.sub(" ", t)).strip()
    return (core or t), had_edition


def excluded_by(title, term):
    """-word exclusions match whole words and words starting with the term: -coin also drops 'Coins'."""
    words = normalize(term).split()
    if not words:
        return False
    pattern = r"\b" + r"\s+".join(re.escape(w) for w in words[:-1]) + (r"\s+" if len(words) > 1 else "") + re.escape(words[-1]) + r"\w*\b"
    return re.search(pattern, normalize(title)) is not None


def title_has_words(title, query):
    """Whole-word containment: 'ito' is in 'Ito (EN)' but not in 'Splito'."""
    return f" {normalize(query)} " in f" {normalize(title)} "


MAX_INSERTED_WORDS = 2


def title_words_in_order(title, query, max_inserted=MAX_INSERTED_WORDS):
    """All of the query's words appear in order, with at most a couple of extra words between them:
    'Men of Iron Tri-Pack' fits 'Men of Iron Battles Tri-Pack: ...' (one extra word)."""
    q, t = normalize(query).split(), normalize(title).split()
    if not q:
        return False
    for start in (i for i, w in enumerate(t) if w == q[0]):
        j, inserted = start + 1, 0
        for word in q[1:]:
            while j < len(t) and t[j] != word:
                j += 1
                inserted += 1
            if j >= len(t) or inserted > max_inserted:
                break
            j += 1
        else:
            return True
    return False


def title_candidate(title, query):
    """Loose gate used when reading search results: the exact words, or the words in order with small gaps."""
    return title_has_words(title, query) or loose_match(title, query)


def loose_match(title, query):
    """The query's words in order with a few extra words between them. Titles of 3+ words allow 2 extra
    words; two-word titles allow 3, so 'Sorcery Gothic' finds 'Sorcery: Contested Realm - Gothic Booster Box'.
    Such listings are only ever asked about ("Is this the same game?"), never counted by themselves."""
    n = len(normalize(query).split())
    return n >= 2 and title_words_in_order(title, query, MAX_INSERTED_WORDS if n >= 3 else 3)


SHORT_TITLE_CHARS = 4   # titles this short use strict matching; longer ones match on containment


def is_short_title(query):
    return len(normalize(query).replace(" ", "")) <= SHORT_TITLE_CHARS


def match_kind(query, title):
    """'exact', 'possible' (ask the user), or None (not this game).
    Longer titles: any listing containing the whole title counts.
    Short titles (4 characters or fewer): only exact titles count; near matches are asked about."""
    if not is_short_title(query):
        if title_has_words(title, query):
            return "exact"
        if loose_match(title, query):
            return "possible"     # same words in order, with an extra word or two in between: ask
        return None
    q, _ = title_core(query)
    c, had_edition = title_core(title)
    if c == q:
        return "possible" if had_edition else "exact"
    if f" {q} " in f" {c} " and len(q.split()) / max(1, len(c.split())) >= 0.5:
        return "possible"
    return None


# --------------------------------------------------------------------------
# Shopify helpers
# --------------------------------------------------------------------------
def cad(url):
    """Add currency=CAD to a Shopify address."""
    return url + ("&" if "?" in url else "?") + "currency=CAD"


def shopify_product(base, handle):
    """Full product data from /products/<handle>.js (public on every Shopify store)."""
    return fetch_json(cad(f"{base}/products/{handle}.js"))


PREORDER_TAG_RE = re.compile(r"(?i)^(?:pre[\s\-_]?orders?|pre[\s\-_]?sales?|pro[\s\-_]pre|pre|preorder[\s\-_]?item|back[\s\-_]?orders?)$|pre[\s\-_]?order")
PLAN_PREORDER_RE = re.compile(r"(?i)pre[\s\-]?order|pre[\s\-]?sale|back[\s\-]?order|ships? (?:upon|on|after|when|later)|release|deposit|pr[ée]commande")


def shopify_is_preorder(product):
    """Shopify has no single pre-order flag. Stores signal it in the title, type or variant names, in tags
    (e.g. "Pre-Order", "PRO-PRE"), or through a pre-order selling plan ("PREORDER: Ships Upon Release")."""
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    variant_titles = [v.get("title", "") for v in product.get("variants", [])]
    haystack = " | ".join([product.get("title", ""), product.get("type", ""), *variant_titles])
    if PREORDER_RE.search(haystack):
        return True
    if any(PREORDER_TAG_RE.search(t.strip()) for t in tags):
        return True
    for group in product.get("selling_plan_groups") or []:
        texts = [group.get("name", "")] + [f'{sp.get("name", "")} {sp.get("description", "")}' for sp in group.get("selling_plans", [])]
        if any(PLAN_PREORDER_RE.search(t or "") for t in texts):
            return True
    return False


def shopify_status(product, variant_id=None):
    available = bool(product.get("available"))
    price = product.get("price")
    if variant_id:
        for v in product.get("variants", []):
            if str(v.get("id")) == str(variant_id):
                available = bool(v.get("available"))
                price = v.get("price", price)
                break
    price_str = f"${price / 100:.2f}" if isinstance(price, (int, float)) else None
    if shopify_is_preorder(product):
        return PREORDER, price_str
    return (IN_STOCK if available else OUT_OF_STOCK), price_str


def publisher_words(publisher):
    return [w for w in normalize(publisher).split()
            if w not in ("games", "game", "simulations", "publishing", "inc", "ltd", "llc", "the")]


def text_has_publisher(text, publisher):
    """True if the text names the publisher. `publisher` may be a list: any one of them counts."""
    have = normalize(text).split()
    for pub in (publisher if isinstance(publisher, list) else [publisher]):
        words = publisher_words(pub)
        if words and all(w in have for w in words):
            return True
    return False


def publisher_matches(product, publisher):
    """Loose check that a Shopify product is from the given publisher (vendor, tags, type or description)."""
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    return text_has_publisher(" ".join([product.get("vendor", ""), product.get("type", ""), product.get("title", ""),
                                        product.get("description", ""), *tags]), publisher)


# --------------------------------------------------------------------------
# Store search, one function per shop platform.
# Each returns a list of candidates: dict(title, status, price, link, publisher_text)
# publisher_text is None when the platform doesn't expose it in search results.
# --------------------------------------------------------------------------
_fastsimon_ids = {}        # store -> (uuid, store id); from config "fastsimon", or detected on the homepage


class SearchUnavailable(Exception):
    """A store's search service didn't answer; the check keeps the last known result instead of 'not listed'."""


def fastsimon_ids(base):
    if base not in _fastsimon_ids:
        try:
            home = fetch(base + "/")
        except (HTTPError, URLError, TimeoutError, OSError):
            return None              # couldn't tell this time; don't remember a "no"
        m = re.search(r"fastsimon\.com/[^\"']*?UUID=([0-9a-f\-]{36})[^\"']*?store=(\d+)", home)
        _fastsimon_ids[base] = (m.group(1), m.group(2)) if m else None
    return _fastsimon_ids[base]


def fastsimon_search(base, query, ids=None, any_title=False):
    """[(handle, item)] from a store's Fast Simon search, or [] if the store doesn't use it.
    Raises SearchUnavailable if Fast Simon is set up for the store but doesn't answer."""
    ids = ids or fastsimon_ids(base)
    if not ids:
        return []
    uuid, store = ids
    url = (f"https://api.fastsimon.com/full_text_search?UUID={uuid}&store_id={store}"
           f"&q={quote(query)}&products_per_page=24&page_num=1")
    last = None
    for attempt in range(3):
        try:
            d = fetch_json(url)
            break
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            last = exc
            time.sleep(2 * (attempt + 1))
    else:
        raise SearchUnavailable(f"Fast Simon search didn't answer ({type(last).__name__})")
    out = []
    for item in d.get("items") or []:
        title, link = item.get("l", ""), item.get("u", "")
        if "/products/" in link and (any_title or title_candidate(title, query)):
            out.append((link.split("/products/")[-1].split("?")[0], item))
    return out


def fastsimon_product(item):
    """A Fast Simon result as a quick-search style product record. "iso" means out of stock; each variant
    says whether it's "Sellable"; pre-orders are tagged (t_b / s_t) and usually say so in the title."""
    def attr(v, name):
        for k, vals in (v[1] if len(v) > 1 else []):
            if k == name:
                return vals[0] if vals else None
    variants = [{"title": attr(v, "Title") or "", "available": attr(v, "Sellable") is True} for v in item.get("vra") or []]
    sellable = any(v["available"] for v in variants) if variants else True
    return {"title": item.get("l", ""), "available": (not item.get("iso")) and sellable, "price": item.get("p"),
            "vendor": item.get("v", ""), "tags": list(dict.fromkeys((item.get("t_b") or []) + (item.get("s_t") or []))),
            "type": "", "variants": variants, "complete": True}


FASTSIMON_STORES = set()     # stores with Fast Simon set in config ("fastsimon": {"uuid": ..., "store": ...})
SEARCH_PAGE_STORES = set()   # Shopify stores whose quick search is unreliable; filled from config "search_page": true


def search_shopify(base, query, publisher):
    handles, suggested = [], {}
    configured = _fastsimon_ids.get(base) if base in FASTSIMON_STORES else None
    if configured:
        # Store set up with Fast Simon (e.g. 401 Games): it's the store's real search, and it isn't
        # rate-limited like the store's own Shopify search, so use it first.
        # Its results carry stock, price, vendor and pre-order tags, so no request to the store itself is needed
        # (401's own store is quick to say "too many requests").
        for h, item in fastsimon_search(base, query, configured):
            handles.append(h)
            suggested[h] = fastsimon_product(item)
    else:
        data = fetch_json(cad(f"{base}/search/suggest.json?q={quote(query)}&resources[type]=product&resources[limit]=10"))
        for p in data["resources"]["results"]["products"]:
            if title_candidate(p.get("title"), query):
                h = p.get("handle") or p.get("url", "").split("/products/")[-1].split("?")[0]
                handles.append(h)
                suggested[h] = p
        if not handles:
            # Other stores might use the Fast Simon search app too: try it if their homepage says so.
            for h, item in fastsimon_search(base, query):
                if h not in handles:
                    handles.append(h)
    if not handles and base in SEARCH_PAGE_STORES:
        # Some stores' quick search returns unrelated products; fall back to the full search page.
        try:
            html = fetch(cad(f"{base}/search?type=product&q={quote(query)}"))
            for h in re.findall(r'href="(?:https?://[^"/]+)?(?:/[a-z]{2}(?:-[a-z]{2})?)?/products/([a-z0-9\-_%]+)', html, re.I):
                if h not in handles:
                    handles.append(h)
        except (HTTPError, URLError, TimeoutError, OSError):
            pass
        handles = handles[:12]
    def from_suggest(sp):
        """Product record built from quick-search data (same key fields as the full product data)."""
        price = sp.get("price")
        try:
            price = int(round(float(price) * 100)) if isinstance(price, str) else price
        except ValueError:
            price = None
        return {"title": sp.get("title", ""), "available": sp.get("available"), "price": price,
                "vendor": sp.get("vendor", ""), "tags": sp.get("tags") or [], "type": sp.get("type", ""),
                "variants": [{"title": v.get("title", ""), "available": v.get("available")} for v in sp.get("variants") or []]}

    out = []
    for handle in handles:
        sp = suggested.get(handle)
        if sp is not None and (sp.get("available") is False or sp.get("complete")):
            product = from_suggest(sp)   # sold out: quick-search data is enough, skip the extra request
        else:
            try:
                product = shopify_product(base, handle)   # full data, needed to spot pre-orders on "available" items
            except (HTTPError, URLError, ValueError, TimeoutError, OSError) as exc:
                if sp is None:
                    # A listing was found but its details didn't load (e.g. the store said "too many requests"):
                    # report a failed check so the last known result is kept, rather than "not listed".
                    raise SearchUnavailable(f"product details didn't load ({type(exc).__name__})")
                product = from_suggest(sp)
        title = product.get("title", "")
        if not title_candidate(title, query):
            continue
        if publisher and not publisher_matches(product, publisher):
            out.append({"title": title, "status": "wrong_publisher"})
            continue
        status, price = shopify_status(product)
        out.append({"title": title, "status": status, "price": price, "link": f"{base}/products/{handle}"})
    return out


def search_woocommerce(base, query, publisher):
    items = fetch_json(f"{base}/wp-json/wc/store/v1/products?search={quote(query)}&per_page=20")
    out = []
    for it in items:
        title = htmllib.unescape(re.sub(r"<[^>]+>", "", it.get("name", "")))
        if not title_candidate(title, query):
            continue
        meta = " ".join([it.get("description", ""), it.get("short_description", ""),
                         *[c.get("name", "") for c in it.get("categories", [])],
                         *[t.get("name", "") for t in it.get("tags", [])],
                         *[b.get("name", "") for b in it.get("brands", [])],
                         *[" ".join(t.get("name", "") for t in a.get("terms", [])) for a in it.get("attributes", [])]])
        meta_txt = re.sub(r"<[^>]+>", " ", meta)
        if publisher and not text_has_publisher(meta_txt + " " + title, publisher):
            out.append({"title": title, "status": "wrong_publisher"})
            continue
        avail = (it.get("stock_availability") or {})
        if PREORDER_RE.search(title) or "backorder" in str(avail.get("class", "")) or PREORDER_RE.search(str(avail.get("text", ""))):
            status = PREORDER
        elif it.get("is_in_stock") and it.get("is_purchasable", True):
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        prices = it.get("prices") or {}
        price = None
        if prices.get("price"):
            minor = int(prices.get("currency_minor_unit", 2))
            price = f"${int(prices['price']) / 10 ** minor:.2f}"
        out.append({"title": title, "status": status, "price": price, "link": it.get("permalink")})
    return out


def search_lightspeed(base, query, publisher):
    data = fetch_json(f"{base}/search/{quote(query)}/?format=json")
    prods = (data.get("collection") or {}).get("products") or {}
    out = []
    for p in (prods.values() if isinstance(prods, dict) else prods):
        title = p.get("title", "")
        if not title_candidate(title, query):
            continue
        brand = (p.get("brand") or {}).get("title", "") if isinstance(p.get("brand"), dict) else ""
        if publisher and not text_has_publisher(f'{brand} {p.get("fulltitle", "")} {p.get("description", "")}', publisher):
            out.append({"title": title, "status": "wrong_publisher"})
            continue
        if PREORDER_RE.search(title):
            status = PREORDER
        else:
            status = IN_STOCK if p.get("available") else OUT_OF_STOCK
        price = (p.get("price") or {}).get("price")
        out.append({"title": title, "status": status, "price": f"${price:.2f}" if isinstance(price, (int, float)) else None,
                    "link": f'{base}/{p.get("url", "").lstrip("/")}'})
    return out


def _blocks(html, start_marker):
    html = re.sub(r"<!--.*?-->", "", html, flags=re.S)  # comments can mention "preorder" etc.
    parts = html.split(start_marker)
    return parts[1:]


def _clean(t):
    return htmllib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t or "")).strip())


def search_crystalcommerce(base, query, publisher):
    html = fetch(f"{base}/products/search?q={quote(query)}")
    out = []
    for blk in _blocks(html, 'class="product" itemscope'):
        m = re.search(r'itemprop="name"[^>]*title="([^"]+)"', blk) or re.search(r'itemprop="name"[^>]*>(.*?)<', blk, re.S)
        title = _clean(m.group(1)) if m else ""
        if not title or not title_candidate(title, query):
            continue
        link = re.search(r'href="(/catalog/[^"]+)"', blk)
        if PREORDER_RE.search(title) or re.search(r"pre-?order", blk, re.I):
            status = PREORDER
        elif "variant-row in-stock" in blk:
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        pm = (re.search(r'variant-row in-stock.*?itemprop="price"[^>]*>\s*([^<]*\d[^<]*)<', blk, re.S)
              or re.search(r'itemprop="price"[^>]*>\s*([^<]*\d[^<]*)<', blk))
        out.append({"title": title, "status": status, "price": _clean(pm.group(1)).replace("CAD$ ", "$") if pm else None,
                    "link": base + link.group(1) if link else None})
    return out


def search_magento(base, query, publisher):
    html = fetch(f"{base}/en/catalogsearch/result/?q={quote(query)}")
    out = []
    for blk in _blocks(html, '<li class="item product product-item">'):
        m = re.search(r'class="product-item-link"\s+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        title, link = _clean(m.group(2)), m.group(1)
        if not title_candidate(title, query):
            continue
        if PREORDER_RE.search(title) or re.search(r"pr[ée]-?commande|pre-?order", blk, re.I):
            status = PREORDER
        elif "tocart-form" in blk and not re.search(r"rupture|out of stock|unavailable", blk, re.I):
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        pm = re.search(r'data-price-amount="([\d.]+)"', blk)
        out.append({"title": title, "status": status, "price": f"${float(pm.group(1)):.2f}" if pm else None, "link": link})
    return out


def search_greatboardgames(base, query, publisher):
    html = fetch(f"{base}/search?q={quote(query)}")
    out = []
    for blk in _blocks(html, '<div class="product card'):
        blk = blk.split("<!-- /product-->")[0]
        m = re.search(r'<h3[^>]*>\s*<a href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not m:
            continue
        title, link = _clean(m.group(2)), m.group(1)
        if not title_candidate(title, query):
            continue
        if PREORDER_RE.search(title) or re.search(r"pre-?order", blk, re.I):
            status = PREORDER
        elif re.search(r"out of stock|sold out", blk, re.I):
            status = OUT_OF_STOCK
        elif "addToCart" in blk:
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        pm = re.search(r"\$\s?([\d,]+\.\d\d)", blk)
        out.append({"title": title, "status": status, "price": f"${pm.group(1)}" if pm else None, "link": link})
    return out


def search_woocommerce_html(base, query, publisher):
    """WooCommerce stores whose product API is closed: read the normal search page (incl. lazy-load templates)."""
    page = fetch(f"{base}/?s={quote(query)}&post_type=product")
    chunks = [page]
    for tpl in re.findall(r'<script type="text/template">(.*?)</script>', page, re.S):
        try:
            chunks.append(json.loads(tpl))
        except ValueError:
            pass
    out, seen = [], set()
    for chunk in chunks:
        for cls, body in re.findall(r'<li[^>]*class="([^"]*\btype-product\b[^"]*)"[^>]*>(.*?)(?=<li[^>]*class="[^"]*\btype-product\b|</ul>)', chunk, re.S):
            m = re.search(r'woocommerce-loop-product__title[^>]*>(.*?)</', body, re.S)
            title = _clean(m.group(1)) if m else ""
            if not title or not title_candidate(title, query) or title in seen:
                continue
            seen.add(title)
            classes = cls.split()
            if PREORDER_RE.search(title) or "onbackorder" in classes:
                status = PREORDER
            elif "instock" in classes and "purchasable" in classes:
                status = IN_STOCK
            else:
                status = OUT_OF_STOCK
            link = re.search(r'href="(https?://[^"]+/product/[^"]+)"', body)
            pm = re.findall(r'<bdi>(?:<span[^>]*>[^<]*</span>)?\s*([\d.,]+)\s*</bdi>', body)
            out.append({"title": title, "status": status, "price": f"${pm[-1]}" if pm else None,
                        "link": link.group(1) if link else None})
    return out


def search_shift4shop(base, query, publisher):
    page = fetch(f"{base}/search.asp?keyword={quote(query)}")
    out = []
    for blk in _blocks(page, '<div class="product-item"'):
        m = re.search(r'<div class="name">\s*<a href="([^"]+)">(.*?)</a>', blk, re.S)
        if not m:
            continue
        title = _clean(m.group(2))
        if not title_candidate(title, query):
            continue
        avail = re.search(r'class="availability"[^>]*>(.*?)</span>', blk, re.S)
        avail = _clean(avail.group(1)) if avail else ""
        if PREORDER_RE.search(title) or PREORDER_RE.search(avail):
            status = PREORDER
        elif re.search(r"\bin stock", avail, re.I) or ("add-to-cart" in blk and not re.search(r"out of stock", avail, re.I)):
            status = IN_STOCK
        else:
            status = OUT_OF_STOCK
        pm = re.search(r'class="regular-price"[^>]*>\s*([^<]+)<', blk)
        out.append({"title": title, "status": status, "price": _clean(pm.group(1)) if pm else None,
                    "link": f'{base}/{m.group(1).lstrip("/")}'})
    return out


def search_opencart(base, query, publisher):
    page = fetch(f"{base}/index.php?route=product/search&search={quote(query)}")
    out, seen = [], set()
    for blk in re.split(r'<div class="product-layout', re.sub(r"<!--.*?-->", "", page, flags=re.S))[1:]:
        m = re.search(r'<div class="name"><a href="([^"]+)">(.*?)</a>', blk, re.S)
        if not m:
            continue
        title, link = _clean(m.group(2)), m.group(1).split("?")[0]
        if not title_candidate(title, query) or link in seen:
            continue
        seen.add(link)
        layout_class = blk.split('"', 1)[0]
        labels = " ".join(_clean(x) for x in re.findall(r'class="product-label[^"]*"[^>]*>(.*?)</span>', blk, re.S))
        if PREORDER_RE.search(title) or PREORDER_RE.search(labels):
            status = PREORDER
        elif "out-of-stock" in layout_class or re.search(r"out of stock", labels, re.I):
            status = OUT_OF_STOCK
        else:
            status = IN_STOCK
        pm = re.search(r'class="price-(?:new|normal)">([^<]+)<', blk)
        out.append({"title": title, "status": status, "price": _clean(pm.group(1)).replace(" CAD", "") if pm else None, "link": link})
    return out


def search_odoo(base, query, publisher):
    page = fetch(f"{base}/shop?search={quote(query)}")
    out = []
    for blk in _blocks(page, '<div class="oe_product_cart"'):
        m = re.search(r'itemprop="name"[^>]*>(.*?)</span>', blk, re.S)
        title = _clean(m.group(1)) if m else ""
        if not title or not title_candidate(title, query):
            continue
        if publisher:
            by = re.search(r'<span>By <span>(.*?)</span>', blk)
            if by and not text_has_publisher(_clean(by.group(1)), publisher):
                out.append({"title": title, "status": "wrong_publisher"})
                continue
        av = re.search(r'itemprop="availability" href="([^"]+)"', blk)
        pre_date = re.search(r'itemprop="preorder_release_date"[^>]*>([^<]+)<', blk)
        avail = classify([av.group(1)]) if av else None
        if PREORDER_RE.search(title) or avail == PREORDER or pre_date:
            status = PREORDER
        else:
            status = avail or OUT_OF_STOCK
        link = re.search(r'href="(/shop/product/[^"?]+)', blk)
        pm = re.search(r'itemprop="price"[^>]*>([\d.]+)<', blk)
        out.append({"title": title, "status": status, "price": f"${float(pm.group(1)):.2f}" if pm else None,
                    "link": base + link.group(1) if link else None})
    return out


_square_ids = {}


def search_square(base, query, publisher):
    """Square Online: the storefront's own product feed; store IDs are read from the homepage."""
    if base not in _square_ids:
        home = fetch(base + "/")
        u = re.search(r"user_id:\s*'(\d+)'", home)
        st = re.search(r"site_id:\s*'(\d+)'", home)
        if not (u and st):
            raise ValueError("Square store IDs not found on homepage")
        _square_ids[base] = (u.group(1), st.group(1))
    user, site = _square_ids[base]
    data = fetch_json(f"{base}/app/store/api/v28/editor/users/{user}/sites/{site}/products?q={quote(query)}&per_page=30")
    out = []
    for p in data.get("data", []):
        title = htmllib.unescape(p.get("name", ""))
        if not title_candidate(title, query) or p.get("visibility") not in (None, "visible"):
            continue
        if publisher and not text_has_publisher(title + " " + re.sub(r"<[^>]+>", " ", p.get("short_description") or ""), publisher):
            out.append({"title": title, "status": "wrong_publisher"})
            continue
        inv = p.get("inventory") or {}
        if PREORDER_RE.search(title) or any((p.get("preordering") or {}).values()):
            status = PREORDER
        elif (p.get("badges") or {}).get("out_of_stock") or inv.get("all_variations_sold_out"):
            status = OUT_OF_STOCK
        else:
            status = IN_STOCK
        out.append({"title": title, "status": status, "price": (p.get("price") or {}).get("low_formatted"),
                    "link": p.get("absolute_site_link")})
    return out


_sitemap_cache = {}


def _sitemap_urls(base):
    """All page addresses from a store's sitemap (follows sitemap indexes). Cached for the run."""
    if base in _sitemap_cache:
        return _sitemap_cache[base]
    urls, todo, seen = [], [f"{base}/sitemap.xml"], set()
    while todo and len(seen) < 30:
        sm = todo.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            body = fetch(sm, timeout=90)
        except (TimeoutError, URLError):
            time.sleep(5)
            body = fetch(sm, timeout=90)
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", body)
        if "<sitemapindex" in body:
            todo += [htmllib.unescape(u) for u in locs]
        else:
            urls += [htmllib.unescape(u) for u in locs]
    _sitemap_cache[base] = urls
    return urls


def _product_from_jsonld(page):
    for block in LD_JSON_RE.findall(page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        for node in _walk(data):
            if node.get("@type") in ("Product", ["Product"]):
                offers = node.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                return node.get("name", ""), str(offers.get("availability", "")), offers.get("price")
    return None


def search_sitemap(base, query, publisher):
    """Stores without a usable search: find product pages by address in the sitemap, then read their product data."""
    words = normalize(query).split()
    hits = []
    for u in _sitemap_urls(base):
        slug = normalize(u.rstrip("/").rsplit("/", 1)[-1])
        if f" {' '.join(words)} " in f" {slug} ":
            hits.append(u)
    out, failed = [], 0
    for u in hits[:8]:
        try:
            info = _product_from_jsonld(fetch(u, timeout=60))
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            failed += 1
            last_error = exc
            continue
        if not info:
            continue
        title, availability, price = info
        title = htmllib.unescape(title or "")
        if not title_candidate(title, query):
            continue
        status = PREORDER if PREORDER_RE.search(title) else (classify([availability]) or OUT_OF_STOCK)
        out.append({"title": title, "status": status,
                    "price": f"${float(price):.2f}" if isinstance(price, (int, float, str)) and str(price).replace(".", "", 1).isdigit() else None,
                    "link": u})
    if hits and failed == len(hits[:8]):
        raise last_error      # none of the product pages loaded: report a failed check, keep the last result
    return out


SEARCHERS = {
    "shopify": search_shopify,
    "woocommerce": search_woocommerce,
    "lightspeed": search_lightspeed,
    "crystalcommerce": search_crystalcommerce,
    "magento": search_magento,
    "greatboardgames": search_greatboardgames,
    "woocommerce_html": search_woocommerce_html,
    "shift4shop": search_shift4shop,
    "opencart": search_opencart,
    "odoo": search_odoo,
    "square": search_square,
    "sitemap": search_sitemap,
}


def price_value(price):
    """'$1,099.00' -> 1099.0; missing or unreadable prices sort last."""
    m = re.search(r"\d+(?:\.\d+)?", str(price or "").replace(",", ""))
    return float(m.group(0)) if m else float("inf")


# Shopify rate-limits by visitor across all the shops it hosts, so only a few Shopify searches run at once.
PLATFORM_SLOTS = {"shopify": threading.BoundedSemaphore(4)}
_shopify_pause_until = [0.0]
_shopify_paused = [0.0]              # seconds spent pausing for Shopify this run
SHOPIFY_PAUSE_BUDGET = [180]         # after this much pausing, remaining Shopify searches keep their last result
# Scheduled checks are "patient": fewer Shopify searches at once, a short gap between them, longer and more
# retries when Shopify says "too many requests", and a much bigger pause budget, capped by a deadline so the
# check always finishes and saves. "Check now" (manual) checks stay quick.
SHOPIFY_PACE = {"attempts": 3, "gap": 0.0, "pause_step": 20, "pause_max": 40}
PATIENT = {"slots": 2, "budget": 1800, "attempts": 6, "gap": 1.0, "pause_step": 30, "pause_max": 120,
           "deadline_min": 45}
_deadline = [float("inf")]
_pause_lock = threading.Lock()
_unreachable = {}   # store -> reason, for stores that timed out or refused to connect during this run


def check_search(watch):
    """Search one store's catalogue for the title (and publisher, if given)."""
    base = watch["store"].rstrip("/")
    platform = watch.get("platform", "shopify")
    if platform == "shopify" and base in FASTSIMON_STORES:
        platform = "fastsimon"   # searched through Fast Simon only: Shopify's slow-downs and pauses don't apply
    publisher = watch.get("publisher")
    if base in _unreachable:     # don't wait on a store that's already timing out this run
        return UNKNOWN, None, None, _unreachable[base]
    try:
        attempts = SHOPIFY_PACE["attempts"] if platform == "shopify" else 3
        for attempt in range(attempts):
            # If Shopify said "too many requests", every Shopify search waits out the pause together,
            # up to a total budget per check; after that, Shopify searches keep their last result.
            if platform == "shopify":
                if _shopify_paused[0] >= SHOPIFY_PAUSE_BUDGET[0]:
                    return UNKNOWN, None, None, "Shopify asked to slow down; kept the last result"
                wait = _shopify_pause_until[0] - time.time()
                if time.time() + max(wait, 0) > _deadline[0]:
                    return UNKNOWN, None, None, "check ran out of time; kept the last result"
                if wait > 0:
                    time.sleep(wait)
            try:
                with PLATFORM_SLOTS.get(platform, contextlib.nullcontext()):
                    candidates = SEARCHERS["shopify" if platform == "fastsimon" else platform](base, watch["query"], publisher)
                    if platform == "shopify" and SHOPIFY_PACE["gap"]:
                        time.sleep(SHOPIFY_PACE["gap"])   # hold the slot a moment: spaces out requests
                break
            except HTTPError as exc:
                if exc.code != 429 or platform != "shopify" or attempt == attempts - 1:
                    raise
                with _pause_lock:
                    if _shopify_pause_until[0] <= time.time():
                        pause = min(SHOPIFY_PACE["pause_step"] * (attempt + 1), SHOPIFY_PACE["pause_max"])
                        _shopify_pause_until[0] = time.time() + pause
                        _shopify_paused[0] += pause
    except SearchUnavailable as exc:
        return UNKNOWN, None, None, f"store search failed ({exc})"
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        reason = f"store search failed ({type(exc).__name__}: {str(exc)[:80]})"
        if isinstance(exc, (TimeoutError, ConnectionError)) or (isinstance(exc, URLError) and not isinstance(exc, HTTPError)):
            _unreachable[base] = reason + " - skipped for the rest of this check"
        return UNKNOWN, None, None, reason

    # Skip video-game listings (words from config "exclude_title_words") - unless the watched title itself uses the word as often.
    def word_count(text, w):
        return f" {normalize(text)} ".count(f" {normalize(w)} ")
    words = watch.get("exclude_words", [])
    candidates = [c for c in candidates
                  if not any(word_count(c["title"], w) > word_count(watch["query"], w) for w in words)]
    # Listings you removed on the web page (for this store).
    hidden = set(watch.get("hidden", []))
    candidates = [c for c in candidates if title_core(c["title"])[0] not in hidden]
    # Your own -word exclusions for this game.
    candidates = [c for c in candidates if not any(excluded_by(c["title"], t) for t in watch.get("exclude_terms", []))]
    real = [c for c in candidates if c["status"] != "wrong_publisher"]
    if not real:
        if candidates:
            who = publisher[0] if isinstance(publisher, list) else publisher
            return NOT_LISTED, None, None, f"title found, but not by {who}"
        return NOT_LISTED, None, None, "searched store catalogue"

    # Exact title matches count. Listings with extra words in the title count only once
    # the user has confirmed that listing title on the web page; rejected titles are ignored.
    accepted = {title_core(t)[0] for t in watch.get("accept", [])}
    rejected = {title_core(t)[0] for t in watch.get("reject", [])}
    confirmed, possible = [], []
    for c in real:
        if watch.get("exact"):   # quoted title: exact title only, no "is this the same game?" prompts
            if title_core(c["title"])[0] == title_core(watch["query"])[0]:
                confirmed.append(c)
            continue
        kind = match_kind(watch["query"], c["title"])
        key = title_core(c["title"])[0]
        if key in rejected and normalize(c["title"]) != normalize(watch["query"]):
            continue
        if kind == "exact" or (kind and key in accepted):
            confirmed.append(c)
        elif kind == "possible" and key not in rejected:
            possible.append({**c, "key": key})
    watch["_possible"] = [{"title": c["title"], "key": c["key"], "status": c["status"], "price": c.get("price"),
                           "link": c.get("link")} for c in possible[:6]]
    if not confirmed:
        if possible:
            return NOT_LISTED, None, None, f"{len(possible)} possible match(es) to confirm"
        return NOT_LISTED, None, None, "only titles you ruled out"
    # A store can list several matching products (e.g. a booster box and a playmat for the same set).
    # The best one is the store's main result; every other one is kept too, shown and emailed on its own.
    rank = {IN_STOCK: 0, OUT_OF_STOCK: 1, PREORDER: 2, UNKNOWN: 3}
    confirmed.sort(key=lambda c: (rank.get(c["status"], 9), price_value(c.get("price"))))
    best, seen, others = confirmed[0], {listing_id(confirmed[0])}, []
    for c in confirmed[1:]:
        if listing_id(c) not in seen:
            seen.add(listing_id(c))
            others.append({"title": c["title"], "status": c["status"], "price": c.get("price"), "link": c.get("link")})
    watch["_others"] = others
    return best["status"], best.get("price"), best.get("link"), f'found "{best["title"]}"'


def listing_id(c):
    """One product at one store, however its link is written (falls back to the title)."""
    link = c.get("link")
    if not link:
        return "title:" + title_core(c.get("title", ""))[0]
    query = urlsplit(link).query   # some shops tell products apart only by ?product_id=...
    return link_key(link) + (f"?{query}" if query else "")


# --------------------------------------------------------------------------
# Single product page (any store)
# --------------------------------------------------------------------------
def classify(values):
    """Turn schema.org-style availability strings into one status. Pre-order checked first so it can't pass as in stock."""
    vals = [v.lower().replace(" ", "").replace("_", "") for v in values]
    if any(k in v for v in vals for k in ("preorder", "presale", "backorder")):
        return PREORDER
    if any(k in v for v in vals for k in ("instock", "limitedavailability", "onlineonly", "instoreonly")):
        return IN_STOCK
    if any(k in v for v in vals for k in ("outofstock", "soldout", "discontinued")):
        return OUT_OF_STOCK
    return None


LD_JSON_RE = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
META_RE = re.compile(r'<(?:meta|link)[^>]+(?:property|name|itemprop)=["\'][^"\']*availability[^"\']*["\'][^>]*>', re.I)
CONTENT_RE = re.compile(r'(?:content|href)=["\']([^"\']+)["\']', re.I)
# Pre-order wording on an actual button, e.g. <button>Pre-order now</button>. Menu links such as
# <a>Pre-Orders</a> appear on every page of many stores, so they don't count.
PREORDER_BUTTON_RE = re.compile(
    r"<button\b[^>]*>(?:(?!</button>).){0,400}?\b(?:pre[\s\-]?order|back[\s\-]?order)(?!s)"
    r"|<input\b[^>]*\bvalue=[\"'](?:pre[\s\-]?order|back[\s\-]?order)(?!s)", re.I | re.S)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
OG_TITLE_RE = re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]*>', re.I)
H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.S | re.I)


def _walk(obj, skip=()):
    if isinstance(obj, dict):
        yield obj
        for k, v in obj.items():
            if k not in skip:
                yield from _walk(v, skip)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk(item, skip)


def page_titles(html):
    """Names a product page gives itself, most reliable first."""
    h1 = H1_RE.search(html)
    og = OG_TITLE_RE.search(html)
    og = re.search(r'content="([^"]+)"|content=\'([^\']+)\'', og.group(0)) if og else None
    title = TITLE_RE.search(html)
    found = [_clean(h1.group(1)) if h1 else "", _clean(og.group(1) or og.group(2)) if og else "",
             _clean(title.group(1)) if title else ""]
    return [t for t in found if t]


def page_product(html):
    """The page's own product from its structured data: (name, [availability], price) or None.
    Pages often describe related products too; the one named like the page itself wins."""
    products = []
    for block in LD_JSON_RE.findall(html):
        try:
            data = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        for node in _walk(data, skip=("isRelatedTo", "isSimilarTo", "hasVariant")):
            kinds = node.get("@type")
            if {"Product", "ProductGroup"} & set(kinds if isinstance(kinds, list) else [str(kinds)]):
                products.append(node)
    if not products:
        return None
    titles = [normalize(t) for t in page_titles(html)]
    def named_like_page(node):
        name = normalize(htmllib.unescape(str(node.get("name") or "")))
        return bool(name) and any(name == t or f" {name} " in f" {t} " for t in titles)
    product = next((n for n in products if named_like_page(n)), products[0])
    availabilities, price = [], None
    for node in _walk(product, skip=("isRelatedTo", "isSimilarTo")):
        if isinstance(node.get("availability"), str):
            availabilities.append(node["availability"])
            amount = node.get("price", node.get("lowPrice"))
            if price is None and amount not in (None, ""):
                currency = node.get("priceCurrency") or "CAD"
                value = price_value(amount)
                if value != float("inf"):
                    price = f"${value:.2f}" + ("" if currency == "CAD" else f" {currency}")
    return _clean(str(product.get("name") or "")), availabilities, price


def page_looks_like_preorder(html):
    if any(PREORDER_RE.search(t) for t in page_titles(html)):
        return True
    return bool(PREORDER_BUTTON_RE.search(re.sub(r"<!--.*?-->", "", html, flags=re.S)))


def status_from_html(html, watch):
    """(status, price, how) read from a product page."""
    product = page_product(html)
    name = (product and product[0]) or next(iter(page_titles(html)), "")
    found = f'found "{name}"' if name else "product page"
    price = product[2] if product else None
    if PREORDER_RE.search(name) or page_looks_like_preorder(html):
        return PREORDER, price, found

    out_text = (watch.get("out_of_stock_text") or "").lower()
    in_text = (watch.get("in_stock_text") or "").lower()
    page = html.lower()
    if out_text or in_text:
        if out_text and out_text in page:
            return OUT_OF_STOCK, price, f'page contains "{watch["out_of_stock_text"]}"'
        if in_text and in_text in page:
            return IN_STOCK, price, f'page contains "{watch["in_stock_text"]}"'
        if out_text and not in_text:
            return IN_STOCK, price, f'"{watch["out_of_stock_text"]}" no longer on page'

    metas = [m.group(1) for tag in META_RE.findall(html) if (m := CONTENT_RE.search(tag))]
    # WooCommerce's stock line: <p class="stock out-of-stock">Out of stock</p>
    woo = re.search(r'<p class="stock (in-stock|out-of-stock|available-on-backorder)', html)
    woo = {"in-stock": "instock", "out-of-stock": "outofstock"}.get(woo.group(1), "backorder") if woo else None
    for values in (product[1] if product else [], [woo] if woo else [], metas[:1]):
        status = classify(values)
        if status:
            return status, price, found
    return UNKNOWN, None, "couldn't find stock information on that page"


def link_key(url):
    """The same product page however its link is written: ignores www, http/https, query, trailing slash,
    and on /products/ pages (Shopify) any collection or language in front. The web page has the same rule."""
    parts = urlsplit(url or "")
    path = parts.path.rstrip("/").lower()
    if "/products/" in path:
        path = "/products/" + path.split("/products/")[-1]
    return (parts.hostname or "").removeprefix("www.") + path


def store_for_url(url, stores):
    """The configured store a link belongs to, or None."""
    host = (urlsplit(url).hostname or "").removeprefix("www.")
    for st in stores:
        own = (urlsplit(st["url"]).hostname or "").removeprefix("www.")
        if host and own and (host == own or host.endswith("." + own) or own.endswith("." + host)):
            return st
    return None


def shopify_url_product(base, handle):
    """Product data for a Shopify link, waiting out "too many requests" a couple of times."""
    for attempt in range(3):
        wait = _shopify_pause_until[0] - time.time()
        if wait > 0:
            time.sleep(min(wait, 60))
        try:
            with PLATFORM_SLOTS["shopify"]:
                return shopify_product(base, handle)
        except HTTPError as exc:
            if exc.code != 429 or attempt == 2:
                raise
            time.sleep(10 * (attempt + 1))


def check_url(watch):
    """Check one product link. Uses the store's own data where there is some, and reads the page otherwise."""
    url = watch["url"]
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    custom_text = watch.get("in_stock_text") or watch.get("out_of_stock_text")
    try:
        if "/products/" in parts.path and not custom_text:
            handle = parts.path.split("/products/")[-1].strip("/").removesuffix(".js")
            variant = parse_qs(parts.query).get("variant", [None])[0]
            product = None
            home = (watch.get("store_home") or "").rstrip("/")
            if home in FASTSIMON_STORES and not variant:
                # e.g. 401 Games: its search service isn't rate-limited like its product pages are
                try:
                    product = next((fastsimon_product(item) for h, item in
                                    fastsimon_search(home, handle.replace("-", " "), _fastsimon_ids[home], any_title=True)
                                    if h == handle), None)
                except SearchUnavailable:
                    pass
            if product is None:
                try:
                    product = shopify_url_product(base, handle)
                except HTTPError as exc:
                    if exc.code == 429:
                        return UNKNOWN, None, url, "store asked to slow down; will try again"
                except ValueError:
                    pass  # not Shopify - read the page instead
            if isinstance(product, dict) and "available" in product:
                status, price = shopify_status(product, variant)
                return status, price, url, f'found "{product.get("title", "")}"'

        html = fetch(url)
        searcher = SEARCHERS.get(watch.get("platform"))
        if searcher and watch["platform"] not in ("shopify", "sitemap") and not custom_text:
            # A store we know how to search: look this page's title up there and use the result with the same
            # link, since those readers know each store's own in-stock and pre-order markings.
            for title in page_titles(html)[:2]:
                try:
                    hits = searcher(watch["store_home"].rstrip("/"), title, None)
                except Exception:      # search trouble: the page itself is still there to read
                    break
                hit = next((c for c in hits if c.get("link") and link_key(c["link"]) == link_key(url)), None)
                if hit:
                    return hit["status"], hit.get("price"), url, f'found "{hit["title"]}"'
        status, price, method = status_from_html(html, watch)
        return status, price, url, method
    except HTTPError as exc:
        if exc.code in (404, 410):
            return NOT_LISTED, None, url, "the store removed this page"
        return UNKNOWN, None, url, ("the store blocks automated checks" if exc.code in (401, 403)
                                    else f"could not load page (error {exc.code})")
    except Exception as exc:     # links can point anywhere: one odd page must never stop the whole check
        return UNKNOWN, None, url, f"could not load page ({type(exc).__name__})"


# --------------------------------------------------------------------------
# Adding the store behind a link to the store list
# --------------------------------------------------------------------------
# Signs of each shop platform in a page's HTML. A sign only suggests what to try: the platform is
# used only if its reader then works on the store.
PLATFORM_SIGNS = [
    ("shopify", r"cdn\.shopify\.com|/cdn/shop/|Shopify\."),
    ("woocommerce", r"woocommerce"),
    ("woocommerce_html", r"woocommerce"),
    ("lightspeed", r"webshopapp|shoplightspeed"),
    ("square", r"editmysite|square\.online|squareup|squarecdn"),
    ("odoo", r"odoo|oe_website_sale"),
    ("magento", r"magento|mage/cookies|mage-init"),
    ("opencart", r"opencart|catalog/view/(?:theme|javascript)|route=product"),
    ("crystalcommerce", r"crystalcommerce"),
    ("shift4shop", r"3dcart|shift4shop"),
]
BLOCKED_NOTE = "Blocks automated checks"
UNSEARCHABLE_NOTE = "Can't be searched automatically. Links you add are still checked"


def platform_works(platform, base, title):
    """True if this store really can be searched that way. Temporary trouble (busy, timeout) raises."""
    try:
        if platform == "shopify":
            data = fetch_json(cad(f"{base}/search/suggest.json?q={quote(title)}&resources[type]=product&resources[limit]=10"))
            return isinstance(data["resources"]["results"]["products"], list)
        if platform == "woocommerce":
            items = fetch_json(f"{base}/wp-json/wc/store/v1/products?per_page=1")
            return isinstance(items, list) and bool(items) and "is_in_stock" in items[0]
        # The others are read from web pages, so the reader has to find the product we know is there.
        return bool(SEARCHERS[platform](base, title, None))
    except HTTPError as exc:
        if exc.code == 429 or exc.code >= 500:
            raise
        return False
    except (URLError, TimeoutError, OSError):
        raise
    except Exception:       # an answer in some other shape: not this platform
        return False


def detect_store(url):
    """A store-list entry for the store behind a product link. Raises if the store can't be reached just now."""
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    host = (parts.hostname or "").removeprefix("www.")
    try:
        try:
            page = fetch(url)
        except HTTPError as exc:
            if exc.code not in (404, 410):
                raise
            page = fetch(base + "/")
    except HTTPError as exc:
        if exc.code in (401, 403):
            return {"name": host, "url": base, "platform": None, "note": BLOCKED_NOTE}
        raise
    if not page_titles(page):      # not a web page (a picture, say): judge the store by its homepage
        page = fetch(base + "/")
    site = re.search(r'<meta[^>]+property=["\']og:site_name["\'][^>]*>', page, re.I)
    site = re.search(r'content="([^"]+)"|content=\'([^\']+)\'', site.group(0)) if site else None
    name = _clean(site.group(1) or site.group(2)) if site else ""
    entry = {"name": name if 0 < len(name) <= 50 else host, "url": base}
    product = page_product(page)
    title = (product and product[0]) or next(iter(page_titles(page)), "")
    for platform, signs in PLATFORM_SIGNS:
        if title and re.search(signs, page, re.I) and platform_works(platform, base, title):
            return {**entry, "platform": platform}
    return {**entry, "platform": None, "note": UNSEARCHABLE_NOTE}


def add_stores_for_links(config):
    """Add the store behind each link you've added to the store list, if it isn't there yet. Each link does this
    once ("store_ok"), so a store you later remove stays removed. Returns True if config changed."""
    changed = False
    stores = config.setdefault("stores", [])
    for game in config.get("games", []):
        for link in game.get("urls", []):
            if link.get("store_ok"):
                continue
            known = store_for_url(link["url"], stores)
            # A store that couldn't be identified from an earlier link gets another look with each new one.
            if not known or known.get("note") == UNSEARCHABLE_NOTE:
                try:
                    entry = detect_store(link["url"])
                except Exception as exc:
                    print(f'Couldn\'t look at the store for {link["url"]} ({type(exc).__name__}); will try again next check.')
                    continue
                if known:
                    if entry["platform"]:
                        known.pop("note")
                        known["platform"] = entry["platform"]
                        print(f'{known["name"]} can be searched after all: {entry["platform"]}')
                    link["store_ok"] = changed = True
                    continue
                if any(normalize(st["name"]) == normalize(entry["name"]) for st in stores):
                    entry["name"] = (urlsplit(entry["url"]).hostname or entry["name"]).removeprefix("www.")
                at = next((i for i, st in enumerate(stores) if st["name"].casefold() > entry["name"].casefold()), len(stores))
                stores.insert(at, entry)
                print(f'Added store {entry["name"]} ({entry["url"]}): ' + (entry["platform"] or entry["note"]))
            link["store_ok"] = True
            changed = True
    return changed


def check_watch(watch):
    if watch.get("store") and watch.get("query"):
        return check_search(watch)
    return check_url(watch)


def watch_key(watch):
    if watch.get("store"):
        pub = watch.get("publisher")
        pub = pub[0] if isinstance(pub, list) else pub
        key = f'search:{watch["store"].rstrip("/")}|{normalize(watch["query"])}|{normalize(pub)}'
        key += "|exact" if watch.get("exact") else ""
        return key + ("|-" + ",".join(sorted(normalize(t) for t in watch["exclude_terms"])) if watch.get("exclude_terms") else "")
    if watch.get("manual"):
        return f'url:{normalize(watch["game"])}|{watch["url"]}'
    return watch["url"]


DEFAULT_EXCLUDE_WORDS = ["xbox", "switch", "ps4", "ps5", "playstation", "insert", "inserts", "folded space", "expansion", "expansions"]
QUOTES = "\"'\u201c\u201d\u2018\u2019\u00ab\u00bb"


EXCLUDE_TERM_RE = re.compile(r'(?:^|\s)-(?:["\u201c\u201d]([^"\u201c\u201d]+)["\u201c\u201d]|([^\s"\u201c\u201d-][^\s]*))')


def split_excludes(title):
    """'Kingdom Come: Deliverance -Metal -"Gold Coins"' -> ('Kingdom Come: Deliverance', ['Metal', 'Gold Coins']).
    A dash only counts when it follows a space (or starts the text) and is directly followed by the word,
    so 'X-Wing' and 'Blood Rage - Valhalla' are left alone."""
    terms = []
    def grab(m):
        terms.append((m.group(1) or m.group(2)).strip())
        return " "
    rest = EXCLUDE_TERM_RE.sub(grab, title or "")
    return re.sub(r"\s+", " ", rest).strip(), [t for t in terms if t]


def parse_title(title):
    """'"Root" -Riverfolk' -> ('Root', True, ['Riverfolk']). Quotation marks mean exact-title matching;
    -word (or -"two words") excludes listings containing it."""
    t, excludes = split_excludes((title or "").strip())
    if len(t) >= 2 and t[0] in QUOTES and t[-1] in QUOTES:
        return t[1:-1].strip(), True, excludes
    return t, False, excludes


def game_title(game):
    """(clean title, exact?, excluded terms) for a game entry; supports "exact": true / "exclude": [...]
    as well as quotes and -words typed into the title."""
    t, quoted, excludes = parse_title(game.get("title", ""))
    return t, bool(game.get("exact")) or quoted, list(dict.fromkeys(excludes + list(game.get("exclude", []))))


def build_watches(config):
    """Links you added to a game are checked directly, and every game is searched at every store.
    Links come first so they aren't left waiting behind hundreds of searches."""
    watches = []
    for game in config.get("games", []):
        for link in game.get("urls", []):
            store = store_for_url(link["url"], config.get("stores", [])) or {}
            if store.get("enabled") is False:
                continue  # switched-off stores are left out of every check
            name = store.get("name") or (urlsplit(link["url"]).hostname or link["url"]).removeprefix("www.")
            watches.append({"game": game["title"], "manual": True, "url": link["url"], "store_name": name,
                            "store_home": store.get("url"), "platform": store.get("platform"),
                            "shipping": store.get("shipping"), "name": f"{game_title(game)[0]} @ {name}"})
    for game in config.get("games", []):
        for store in config.get("stores", []):
            if not store.get("platform") or store.get("enabled") is False:
                continue  # store can't be searched automatically, or switched off
            title, exact, excludes = game_title(game)
            watches.append({
                "game": game["title"],
                "store_name": store["name"],
                "shipping": store.get("shipping"),
                "name": f'{title} @ {store["name"]}',
                "store": store["url"],
                "platform": store["platform"],
                "query": title,
                "exact": exact,
                "exclude_terms": excludes,
                # A publisher you type in filters listings. One looked up automatically is shown on the
                # web page but doesn't filter, because stores often list a distributor instead.
                "publisher": None if game.get("publisher_source") else (game.get("publishers") or game.get("publisher") or None),
                "exclude_words": config.get("exclude_title_words", DEFAULT_EXCLUDE_WORDS),
                "accept": game.get("accept", []),
                "reject": game.get("reject", []),
                "hidden": [title_core(h.get("title", ""))[0] for h in game.get("hidden", []) if h.get("store") == store["name"]],
            })
    for extra in config.get("product_urls", []):
        watches.append({**extra, "game": extra.get("name", extra["url"])})
    return watches


# --------------------------------------------------------------------------
# Config, state, email
# --------------------------------------------------------------------------
def load_env_file():
    """Read a local .env file (for running on your own computer)."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_json(path, default):
    if path.exists():
        return json.loads(path.read_text())
    return default


def send_email(subject, body):
    host = os.environ.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(os.environ.get("SMTP_PORT") or 465)
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    to = os.environ.get("EMAIL_TO") or user
    if not user or not password:
        raise SystemExit("SMTP_USER and SMTP_PASSWORD must be set (see README).")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content(body)

    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as s:
            s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
    print(f"Email sent to {to}: {subject}")


# --------------------------------------------------------------------------
# Publisher lookup on Board Game Bliss (Shopify "vendor" = publisher)
# --------------------------------------------------------------------------
BLISS = "https://www.boardgamebliss.com"
LOOKUP_RETRY_HOURS = 24   # a title Bliss doesn't list yet is tried again a day later


def bliss_publisher(title):
    """Publisher of the Board Game Bliss listing that best matches the title, or None."""
    data = fetch_json(f"{BLISS}/search/suggest.json?q={quote(title)}&resources[type]=product&resources[limit]=10")
    want = title_core(title)[0]
    best = None
    for p in data["resources"]["results"]["products"]:
        core = title_core(p.get("title", ""))[0]
        vendor = (p.get("vendor") or "").strip()
        if not vendor or not title_has_words(p.get("title", ""), title):
            continue
        score = 0 if core == want else len(core.split()) - len(want.split())   # exact title first, then closest
        if best is None or score < best[0]:
            best = (score, vendor, p.get("title"))
    return (best[1], best[2]) if best else (None, None)


def fill_missing_publishers(config):
    """Fill in publishers for games added without one. Records the outcome on each game.
    Returns True if config changed."""
    changed = False
    now = time.time()
    for g in config.get("games", []):
        if g.get("publisher"):
            continue
        last = g.get("publisher_checked")
        if last and now - calendar.timegm(time.strptime(last, "%Y-%m-%dT%H:%M:%SZ")) < LOOKUP_RETRY_HOURS * 3600:
            continue
        try:
            vendor, listing = bliss_publisher(game_title(g)[0])   # clean title, without quotes or -words
        except Exception as exc:
            print(f'Board Game Bliss lookup failed for "{g["title"]}": {exc}')
            g.update(publisher_lookup="failed", publisher_checked=now_utc(),
                     publisher_lookup_error=f"Couldn't reach Board Game Bliss ({type(exc).__name__}). Will retry.")
            changed = True
            continue
        if vendor:
            g.update(publisher=vendor, publisher_source="Board Game Bliss", publisher_listing=listing)
            for k in ("publisher_lookup", "publisher_lookup_error", "publisher_checked", "publishers", "bgg_id"):
                g.pop(k, None)
            print(f'Publisher for "{g["title"]}" from Board Game Bliss: {vendor} (listing "{listing}")')
        else:
            g.update(publisher_lookup="not_found", publisher_checked=now_utc())
            g.pop("publisher_lookup_error", None)
            print(f'Board Game Bliss doesn\'t list "{g["title"]}" yet; will try again in {LOOKUP_RETRY_HOURS} hours.')
        changed = True
    return changed


WORKERS = 24
NOT_LISTED_SPREAD = 6        # "not listed" pairs: about 1/6 of them are searched per check
NOT_LISTED_MAX_HOURS = 3     # ...and each at least this often
MIN_AUTO_GAP_MIN = 20   # automatic checks (schedule, cron-job.org) skip if the last check was this recent


def now_utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def run_once(dry_run=False):
    config = load_json(CONFIG_PATH, None)
    SEARCH_PAGE_STORES.update(st["url"].rstrip("/") for st in (config or {}).get("stores", []) if st.get("search_page"))
    for st in (config or {}).get("stores", []):
        fs = st.get("fastsimon")
        if fs and fs.get("uuid") and fs.get("store"):
            _fastsimon_ids[st["url"].rstrip("/")] = (fs["uuid"], str(fs["store"]))
            FASTSIMON_STORES.add(st["url"].rstrip("/"))
    if config and not dry_run:
        changed = fill_missing_publishers(config)
        changed = add_stores_for_links(config) or changed
        if changed:
            save_config(config)
    watches = build_watches(config or {})
    if not watches:
        raise SystemExit('Nothing to watch yet. Add a game:  python stock_alert.py add "Game Title" --publisher "Publisher"')
    state = load_json(STATE_PATH, {})
    manual = os.environ.get("CHECK_MANUAL", "").lower() == "true"
    if not manual and not dry_run and state.get("updated"):
        age = time.time() - calendar.timegm(time.strptime(state["updated"], "%Y-%m-%dT%H:%M:%SZ"))
        if age < MIN_AUTO_GAP_MIN * 60:
            print(f"Last check was {age / 60:.0f} min ago; skipping this automatic check (minimum gap {MIN_AUTO_GAP_MIN} min).")
            return 0
    # Pacing for this check: scheduled checks are patient (see PATIENT); "Check now" stays quick.
    _shopify_paused[0] = 0.0
    _shopify_pause_until[0] = 0.0
    _unreachable.clear()
    if manual:
        SHOPIFY_PAUSE_BUDGET[0], _deadline[0] = 180, float("inf")
        SHOPIFY_PACE.update(attempts=3, gap=0.0, pause_step=20, pause_max=40)
        PLATFORM_SLOTS["shopify"] = threading.BoundedSemaphore(4)
    else:
        SHOPIFY_PAUSE_BUDGET[0] = PATIENT["budget"]
        _deadline[0] = time.time() + PATIENT["deadline_min"] * 60
        SHOPIFY_PACE.update(attempts=PATIENT["attempts"], gap=PATIENT["gap"],
                            pause_step=PATIENT["pause_step"], pause_max=PATIENT["pause_max"])
        PLATFORM_SLOTS["shopify"] = threading.BoundedSemaphore(PATIENT["slots"])
        print(f"Patient check: up to {PATIENT['deadline_min']} min, {PATIENT['slots']} Shopify searches at a time")
    if "watches" not in state:  # older flat format
        state = {"watches": {k: v for k, v in state.items() if isinstance(v, dict)}}
    old = state["watches"]
    stores_health = state.get("stores", {})

    # Which pairs to search this time. Pairs a store actually lists (in stock / pre-order / sold out, or with a
    # possible match) and new pairs are searched every check. "Not listed" pairs are spread out: about a
    # sixth of them per check, oldest first, and none goes longer than NOT_LISTED_MAX_HOURS without a search.
    old_w = state.get("watches", {})
    def last_search(w):
        p = old_w.get(watch_key(w), {})
        t = p.get("searched") or p.get("checked")
        return calendar.timegm(time.strptime(t, "%Y-%m-%dT%H:%M:%SZ")) if t else None
    due, quiet = [], []
    for w in watches:
        p = old_w.get(watch_key(w))
        if (not w.get("store") or not p or not (p.get("searched") or p.get("checked"))
                or p.get("status") in (IN_STOCK, PREORDER, OUT_OF_STOCK) or p.get("possible")
                or w["store"].rstrip("/") in FASTSIMON_STORES):
            due.append(w)
        else:
            quiet.append(w)
    # A failed search doesn't make a pair due every check (a pile of retries just brings more "too many
    # requests"); it keeps its old search time, so it's first in line next time. Never-searched pairs go first.
    quiet.sort(key=lambda w: (bool(old_w.get(watch_key(w), {}).get("searched")), last_search(w) or 0))
    share = -(-len(quiet) // NOT_LISTED_SPREAD)
    overdue = [w for w in quiet if time.time() - (last_search(w) or 0) > NOT_LISTED_MAX_HOURS * 3600]
    picked = quiet[:share]
    picked += [w for w in overdue if w not in picked]
    skipped = [w for w in quiet if w not in picked]
    print(f"Searching {len(due)} listed/new pairs and {len(picked)} of {len(quiet)} 'not listed' pairs ({len(skipped)} rest this time)")
    order = {id(w): i for i, w in enumerate(watches)}
    watches = sorted(due + picked, key=lambda w: order[id(w)])   # original order interleaves stores

    # Search the chosen pairs. Up to 24 searches run at once; work is interleaved by store so each store
    # sees only a few requests at a time. Each search's time is recorded per store.
    def timed(w):
        t0 = time.time()
        r = check_watch(w)
        return r, time.time() - t0
    t_start = time.time()
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        timed_results = list(pool.map(timed, watches))
    results = [r for r, _ in timed_results]
    store_secs = {}
    for w, (_, secs) in zip(watches, timed_results):
        if w.get("store"):
            store_secs[w["store"]] = store_secs.get(w["store"], 0) + secs
    print(f"Checked {len(watches)} game/store pairs in {time.time() - t_start:.0f}s")

    alerts, alert_games, new_watches, nudges = [], [], {}, []
    store_ok = {}
    # Email only when an in-stock price differs from the last price emailed for that game at that store.
    # (A listing that drops out of a store's search and comes back at the same price stays quiet.)
    notified = state.get("notified")
    if notified is None:      # first run with this rule: treat everything currently in stock as already emailed
        notified = {}
        for v in old.values():
            if v.get("status") == IN_STOCK and v.get("store"):
                notified[f'{normalize(v["game"])}|{v["store"]}'] = {"price": v.get("price"), "at": now_utc()}
            for pm in v.get("possible", []):
                if pm.get("status") == IN_STOCK and v.get("store"):
                    notified[f'{normalize(v["game"])}|{v["store"]}|{pm.get("key") or normalize(pm["title"])}'] = {"price": pm.get("price"), "at": now_utc()}

    def price_changed(nkey, price):
        rec = notified.get(nkey)
        if rec is None:
            return True, None
        return price_value(rec.get("price")) != price_value(price), rec.get("price")
    # Listings covered by a link you added: the link reports them, so the store search doesn't email them too.
    covered = {(w["game"], link_key(w["url"])) for w, r in zip(watches, results) if w.get("manual") and r[0] != UNKNOWN}
    for watch, (status, price, link, method) in zip(watches, results):
        key = watch_key(watch)
        name = watch.get("name") or watch.get("query") or watch.get("url")
        prev = old.get(key, {})
        price_note = (f" - {price}" if price else "") + (f" | {watch['shipping']}" if watch.get("shipping") else "")
        print(f"[{LABELS[status]:>20}] {name}{price_note}  ({method})")

        base = {"game": watch["game"], "store": watch.get("store_name") or watch.get("url"),
                "store_url": watch.get("store") or watch.get("url"), "checked": now_utc()}
        if watch.get("manual"):
            base["url"] = watch["url"]
        if watch.get("store"):
            store_ok.setdefault(watch["store"], {"name": watch.get("store_name"), "ok": True, "error": None})
        if status == UNKNOWN:
            if watch.get("store"):
                store_ok[watch["store"]].update(ok=False, error=method)
            new_watches[key] = {**prev, **base, "status": prev.get("status", UNKNOWN),
                                "failures": prev.get("failures", 0) + 1, "error": method}
            continue

        store_name = watch.get("store_name") or watch.get("url")
        others = watch.get("_others", [])
        if watch.get("manual"):
            if status == IN_STOCK:
                nkey = f'{normalize(watch["game"])}|{store_name}|{watch["url"]}'
                if nkey not in notified:   # the store's name changed (e.g. it joined the store list)
                    before = next((k for k in notified if k.startswith(normalize(watch["game"]) + "|") and k.endswith("|" + watch["url"])), None)
                    if before:
                        notified[nkey] = notified.pop(before)
                changed, was = price_changed(nkey, price)
                if changed:
                    note = f" (was {was})" if was else ""
                    alerts.append(f"{name} is IN STOCK{price_note}{note}\n{link}")
                    if watch["game"] not in alert_games:
                        alert_games.append(watch["game"])
                notified[nkey] = {"price": price, "at": now_utc()}
        else:
            # Store search: each matching listing at the store is emailed on its own, keyed by its link.
            gs = f'{normalize(watch["game"])}|{store_name}'
            title_main = method[len('found "'):-1] if method.startswith('found "') else ""
            listings = ([{"title": title_main, "status": status, "price": price, "link": link}] if link or title_main else []) + others
            # Older records: one per game and store, for its main listing. Moved to that listing once there is one.
            legacy = notified.pop(gs, None) if listings else None
            for i, l in enumerate(listings):
                nkey = f'{gs}|@{listing_id(l)}'
                if i == 0 and legacy and nkey not in notified:
                    notified[nkey] = legacy
                if l["status"] != IN_STOCK:
                    continue
                changed, was = price_changed(nkey, l.get("price"))
                if changed and (watch["game"], link_key(l.get("link"))) not in covered:
                    note = f" (was {was})" if was else ""
                    lnote = (f" - {l['price']}" if l.get("price") else "") + (f" | {watch['shipping']}" if watch.get("shipping") else "")
                    label = f'{name}: "{l["title"]}"' if len(listings) > 1 and l["title"] else name
                    alerts.append(f"{label} is IN STOCK{lnote}{note}\n{l.get('link') or ''}".rstrip())
                    if watch["game"] not in alert_games:
                        alert_games.append(watch["game"])
                notified[nkey] = {"price": l.get("price"), "at": now_utc()}
        possible = watch.get("_possible", [])
        for pm in possible:
            if pm["status"] != IN_STOCK or (watch["game"], link_key(pm.get("link"))) in covered:
                continue
            nkey = f'{normalize(watch["game"])}|{store_name}|{pm.get("key") or normalize(pm["title"])}'
            changed, was = price_changed(nkey, pm.get("price"))
            if changed:
                nudges.append(f'{name}: "{pm["title"]}"' + (f' - {pm["price"]}' if pm.get("price") else "") + (f" (was {was})" if was else "")
                              + (f' | {watch["shipping"]}' if watch.get("shipping") else "") + (f'\n{pm["link"]}' if pm.get("link") else ""))
            notified[nkey] = {"price": pm.get("price"), "at": now_utc()}
        new_watches[key] = {**base, "status": status, "price": price, "link": link, "searched": now_utc(),
                            "detail": method, "failures": 0, "possible": possible, "others": others,
                            "since": prev.get("since") if prev.get("status") == status else now_utc()}

    for w in skipped:                       # not searched this time: keep what we had
        k = watch_key(w)
        if k in old:
            new_watches[k] = old[k]

    for url, info in store_ok.items():
        h = stores_health.get(url, {})
        stores_health[url] = {"name": info["name"], "ok": info["ok"], "error": info["error"], "secs": round(store_secs.get(url, 0), 1),
                              "last_ok": now_utc() if info["ok"] else h.get("last_ok"), "checked": now_utc()}

    if dry_run:
        print("\n(dry run - no email sent, state not saved)")
        return 0

    page = "https://sleevan.github.io/board-game-stock-alert/"
    if alerts or nudges:
        parts = []
        if alerts:
            parts.append("\n\n".join(alerts) + "\n\nGo get it!")
        if nudges:
            parts.append("Possible matches in stock. These titles aren't an exact match, so they don't count "
                         f"until you confirm them on the web page ({page}):\n\n" + "\n\n".join(nudges))
        subject = ("In stock: " + ", ".join(alert_games)) if alerts else "Possible match to confirm"
        body = "\n\n----------\n\n".join(parts)
        if os.environ.get("DEFER_EMAIL", "").lower() == "true":
            # On GitHub: the email is sent by a later step, only after these results (and the record of
            # what was emailed) have been saved. A failed save means no email, so nothing is sent twice.
            OUTBOX_PATH.write_text(json.dumps({"subject": subject, "body": body}, ensure_ascii=False))
        else:
            send_email(subject, body)

    state = {"updated": now_utc(), "watches": new_watches, "stores": stores_health, "notified": notified}
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    bad = [i["name"] for i in store_ok.values() if not i["ok"]]
    if bad:
        print(f"\n{len(bad)} store(s) couldn't be checked this time: " + ", ".join(sorted(set(bad))))
    return 0


def save_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")


def manage_games(args):
    config = load_json(CONFIG_PATH, {"games": [], "stores": []})
    games = config.setdefault("games", [])
    if args.command == "add":
        title, exact, excludes = parse_title(" ".join(args.title))
        if any(normalize(g["title"]) == normalize(title) for g in games):
            print(f'Already watching "{title}".')
            return 0
        entry = {"title": title, **({"exact": True} if exact else {}), **({"exclude": excludes} if excludes else {})}
        if args.publisher:
            entry["publisher"] = args.publisher
        games.append(entry)
        save_config(config)
        print(f'Now watching "{title}"' + (f" by {args.publisher}" if args.publisher else "")
              + f' at {len(config.get("stores", []))} stores.')
    elif args.command == "remove":
        title = normalize(" ".join(args.title))
        kept = [g for g in games if normalize(g["title"]) != title]
        if len(kept) == len(games):
            print("No game with that title is being watched.")
            return 1
        config["games"] = kept
        save_config(config)
        print("Removed.")
    elif args.command in ("add-url", "remove-url"):
        title, url = normalize(parse_title(args.title)[0]), args.url.split("#")[0]
        game = next((g for g in games if normalize(game_title(g)[0]) == title), None)
        if not game:
            print("No game with that title is being watched.")
            return 1
        urls = game.get("urls", [])
        have = any(u["url"] == url for u in urls)
        if args.command == "add-url":
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or not parts.path.strip("/"):
                print("That isn't a link to a product page.")
                return 1
            if have:
                print("That link is already on this game.")
                return 0
            game["urls"] = urls + [{"url": url, "added": now_utc()}]
        else:
            if not have:
                print("That link isn't on this game.")
                return 1
            game["urls"] = [u for u in urls if u["url"] != url]
            if not game["urls"]:
                del game["urls"]
        save_config(config)
        print("Link added." if args.command == "add-url" else "Link removed.")
    else:  # list
        if not games:
            print("No games yet.")
        for g in games:
            print(f'- {g["title"]}' + (f'  (publisher: {g["publisher"]})' if g.get("publisher") else ""))
            for u in g.get("urls", []):
                print(f'    {u["url"]}')
        print("\nStores:")
        for st in config.get("stores", []):
            print(f'- {st["name"]}: {st["url"]}')
    return 0


def main():
    parser = argparse.ArgumentParser(description="Email me when a board game is in stock (pre-orders ignored).")
    sub = parser.add_subparsers(dest="command")
    p_add = sub.add_parser("add", help="start watching a game")
    p_add.add_argument("title", nargs="+", help="game title (required)")
    p_add.add_argument("--publisher", help="publisher, to avoid matching similarly named games (optional)")
    p_rm = sub.add_parser("remove", help="stop watching a game")
    p_rm.add_argument("title", nargs="+")
    for cmd, text in (("add-url", "add a product link the search missed to a watched game"), ("remove-url", "remove an added link")):
        p_url = sub.add_parser(cmd, help=text)
        p_url.add_argument("title", help="title of a game you're watching (in quotes)")
        p_url.add_argument("url", help="link to the product page")
    sub.add_parser("list", help="show watched games and stores")
    parser.add_argument("--dry-run", action="store_true", help="check and print, but don't email or save state")
    parser.add_argument("--loop", type=float, metavar="MINUTES", help="keep running, checking every N minutes")
    parser.add_argument("--test-email", action="store_true", help="send a test email and exit")
    parser.add_argument("--send-outbox", action="store_true", help="send the alert email a check left in outbox.json")
    args = parser.parse_args()

    if args.command:
        return manage_games(args)

    load_env_file()

    if args.send_outbox:
        if OUTBOX_PATH.exists():
            msg = json.loads(OUTBOX_PATH.read_text())
            send_email(msg["subject"], msg["body"])
            OUTBOX_PATH.unlink()
        else:
            print("No alert to send.")
        return 0

    if args.test_email:
        send_email("Board game alert: test", "If you're reading this, email alerts are working.")
        return 0

    if args.loop:
        while True:
            try:
                run_once(args.dry_run)
            except Exception as exc:  # keep the loop alive
                print(f"Check failed: {exc}", file=sys.stderr)
            time.sleep(max(args.loop, 5) * 60)

    return run_once(args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
