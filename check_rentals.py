#!/usr/bin/env python3
"""Watch UK rental sites for new lets in chosen towns and push them to ntfy.

Every run it opens each site's search page for each town, notes every listing
link on it, and compares them with the ones it has already seen (state.json).
For each new listing it opens the listing page to read the rent, the town and
the "available from" date, and if the rent is within budget it sends one
notification to your phone with a link straight to the advert.

Uses only the Python standard library (curl_cffi is used if installed, which
gets past some sites' bot checks). Configure with environment variables:

  NTFY_TOPIC      (required) your private ntfy topic name
  MAX_RENT        highest monthly rent to alert on (default 800)
  TOWNS           comma-separated towns to search (default: Edinburgh and
                  nearby commuter towns, see DEFAULT_TOWNS)
  AREA_POSTCODES  postcode areas/districts that also count as in the area
                  (default "EH,KY11,KY12,KY3")
  EXCLUDE_AREAS   towns or postcode districts to leave out
                  (default "Bo'ness,Boness,EH51,Burntisland")
  WHOLE_ONLY      "1" (default) skips rooms in shared flats and lodgings
  SITES           comma-separated sites to check (default: all of
                  rightmove,onthemarket,citylets,lettingweb,spareroom,gumtree)
  EXTRA_SEARCHES  file of extra search-page URLs, one per line (default
                  "extra_searches.txt"); paste any saved search from any site
  NTFY_SERVER     ntfy server URL (default "https://ntfy.sh")
  NTFY_TOKEN      optional access token if your ntfy topic is protected
  STATE_FILE      where seen listings are remembered (default "state.json")
  SEND_TEST       set to "1" to also send a test notification
  SEND_SUMMARY    set to "1" to send a "still watching" summary this run
                  (the workflow sets it on Mondays)
  DRY_RUN         set to "1" to print notifications instead of sending them
"""

from __future__ import annotations

import datetime as dt
import html as htmllib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

DEFAULT_TOWNS = ("Edinburgh,Inverkeithing,Rosyth,North Queensferry,South Queensferry,Dalgety Bay,"
                 "Dunfermline,Kirkliston,Livingston,Linlithgow,Musselburgh,Dalkeith")
# An advert counts as "in the area" if its title or link names one of the towns
# above or one of these postcode areas/districts (EH = Edinburgh and the Lothians,
# KY11/KY12 = Dunfermline, Rosyth, Inverkeithing, Dalgety Bay; KY3 = Aberdour, Burntisland).
DEFAULT_POSTCODES = "EH,KY11,KY12,KY3"
# Places to leave out even though their postcode is in the area above.
DEFAULT_EXCLUDE = "Bo'ness,Boness,EH51,Burntisland"
ALL_SITES = ["rightmove", "onthemarket", "citylets", "lettingweb", "gumtree"]
# Zoopla and OpenRent block automated checks (tested Dec 2026), so they're off by
# default. OpenRent adverts are also listed on Rightmove. SpareRoom is off too:
# it's almost all rooms in shared flats. Add any of them back with SITES.

# Council area each town sits in, for sites whose URLs need it.
TOWN_REGION = {
    "edinburgh": "edinburgh",
    "inverkeithing": "fife",
    "rosyth": "fife",
    "north queensferry": "fife",
    "south queensferry": "edinburgh",
    "dalgety bay": "fife",
    "dunfermline": "fife",
    "kirkliston": "edinburgh",
    "livingston": "west-lothian",
    "linlithgow": "west-lothian",
    "musselburgh": "east-lothian",
    "dalkeith": "midlothian",
}

# How to recognise a single listing's link on each site's search page.
LINK_PATTERNS = {
    "rightmove": r"/properties/\d+",
    "zoopla": r"/to-rent/details/\d+",
    "primelocation": r"/to-rent/details/\d+",
    "onthemarket": r"/details/\d+",
    "openrent": r"/property-to-rent/[a-z0-9\-]+/[a-z0-9\-]+/\d+",
    "citylets": r"/property-rent/[a-z0-9\-]+-\d+",
    "spareroom": r"/flatshare/[a-z0-9_\-]+/[a-z0-9_\-]+/\d+|flatshare_id=\d+",
    "gumtree": r"/p/property-to-rent/[a-z0-9\-]+/\d+",
    "s1homes": r"/property-to-rent/[^\"'#?\s]*\d{5,}[^\"'#?\s]*",
    "lettingweb": r"/property-view/[a-z0-9\-]+/[a-z0-9\-]+/[a-z0-9]+/[a-z0-9]+",
}
GENERIC_PATTERN = r"/[^\"'#?\s<>]*(?:to-rent|for-rent|to-let|rent|letting|property|details)[^\"'#?\s<>]*\d{5,}"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}
REQUEST_GAP = 1.5          # seconds between requests, to be polite
MAX_ALERTS_PER_RUN = 15    # beyond this, one "and N more" message
FAIL_ALERT_AFTER = 3       # runs in a row a site must fail before you're told
SEEN_KEEP_DAYS = 400       # forget listings after this long

try:  # optional: impersonates a real Chrome, which some sites insist on
    from curl_cffi import requests as cffi_requests  # type: ignore
except Exception:  # pragma: no cover
    cffi_requests = None


# ---------------------------------------------------------------- fetching

def fetch(url: str) -> str:
    if cffi_requests is not None:
        r = cffi_requests.get(url, impersonate="chrome", timeout=30, headers={"Accept-Language": "en-GB,en;q=0.9"})
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}")
        return r.text
    req = urllib.request.Request(url, headers=BROWSER_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


# ---------------------------------------------------------------- searches

def slug(town: str, sep: str = "-") -> str:
    return re.sub(r"[^a-z0-9]+", sep, town.lower()).strip(sep)


def rightmove_location(town: str, fetcher=fetch) -> str | None:
    """Look up Rightmove's location code (e.g. 'REGION^12345') for a town."""
    url = "https://los.rightmove.co.uk/typeahead?" + urllib.parse.urlencode(
        {"query": town, "limit": 10, "exclude": "STREET"}
    )
    body = fetcher(url)
    matches = []
    try:
        matches = [(m.get("id"), m.get("type"), m.get("displayName")) for m in json.loads(body).get("matches", [])]
    except ValueError:  # the endpoint sometimes answers in XML
        for block in re.findall(r"<matches><id>.*?</displayName>", body, flags=re.S):
            g = re.search(r"<id>(.*?)</id><type>(.*?)</type><displayName>(.*?)</displayName>", block, re.S)
            if g:
                matches.append(g.groups())
    for mid, mtype, name in matches:
        if mid and mtype == "REGION" and (name or "").lower().startswith(town.lower()):
            return f"{mtype}^{mid}"
    return None


def build_searches(towns: list[str], sites: list[str], max_rent: int, state: dict,
                   fetcher=fetch) -> list[dict]:
    """Return [{key, site, town, url}] for every site/town search page."""
    out = []
    cache = state.setdefault("rightmove_locations", {})
    for town in towns:
        s = slug(town)
        region = TOWN_REGION.get(town.lower(), "fife")
        q = urllib.parse.quote(town)
        for site in sites:
            urls = []
            if site == "rightmove":
                loc = cache.get(town)
                if not loc:
                    try:
                        loc = rightmove_location(town, fetcher)
                    except Exception as exc:
                        print(f"rightmove: could not look up {town}: {exc}", file=sys.stderr)
                    if loc:
                        cache[town] = loc
                if not loc:
                    out.append({"key": f"rightmove|{town}", "site": site, "town": town, "url": None})
                    continue
                urls.append("https://www.rightmove.co.uk/property-to-rent/find.html?" + urllib.parse.urlencode(
                    {"locationIdentifier": loc, "maxPrice": max_rent, "radius": "0.0",
                     "sortType": "6", "includeLetAgreed": "false"}))
            elif site == "zoopla":
                urls.append(f"https://www.zoopla.co.uk/to-rent/property/{s}/?price_frequency=per_month"
                            f"&price_max={max_rent}&q={q}&results_sort=newest_listings")
            elif site == "onthemarket":
                urls.append(f"https://www.onthemarket.com/to-rent/property/{s}/?max-price={max_rent}&sort-field=update_date")
            elif site == "openrent":
                urls.append(f"https://www.openrent.co.uk/properties-to-rent/{s}?term={q}&prices_max={max_rent}")
            elif site == "citylets":
                area = "" if s == region else s   # the city page itself has no town part
                urls.append(f"https://www.citylets.co.uk/flats-rent-{region}/{area}")
                urls.append(f"https://www.citylets.co.uk/houses-rent-{region}/{area}")
            elif site == "lettingweb":
                urls.append(f"https://www.lettingweb.com/flats-to-rent/{s}?O=-date")
            elif site == "spareroom":
                sr_region = region.replace("-", "_")
                urls.append(f"https://www.spareroom.co.uk/flatshare/{sr_region}" if s == region
                            else f"https://www.spareroom.co.uk/flatshare/{sr_region}/{slug(town, '_')}")
            elif site == "gumtree":
                urls.append(f"https://www.gumtree.com/property-to-rent/{s}?max_price={max_rent}")
            for i, u in enumerate(urls):
                out.append({"key": f"{site}|{town}|{i}", "site": site, "town": town, "url": u})
    return out


def extra_searches(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
    except FileNotFoundError:
        return []
    out = []
    for ln in lines:
        if ln and not ln.startswith("#") and ln.startswith("http"):
            out.append({"key": "extra|" + ln, "site": site_of(ln), "town": None, "url": ln})
    return out


def site_of(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    for name in LINK_PATTERNS:
        if name in host:
            return name
    return host.replace("www.", "")


# ---------------------------------------------------------------- parsing

def extract_listing_links(page: str, url: str, site: str) -> list[str]:
    """Every distinct listing URL on a search page, in page order."""
    pattern = LINK_PATTERNS.get(site, GENERIC_PATTERN)
    text = htmllib.unescape(page).replace("\\/", "/")
    found: list[str] = []
    for m in re.finditer(pattern, text, flags=re.I):
        link = m.group(0)
        if link.startswith("flatshare_id="):
            link = "/flatshare/flatshare_detail.pl?" + link
        found.append(canonical(urllib.parse.urljoin(url, link)))
    if site == "openrent":  # listing ids are also kept in a script array
        m = re.search(r"PROPERTYIDS\s*=\s*\[([\d,\s]*)\]", text)
        if m:
            for pid in re.findall(r"\d+", m.group(1)):
                found.append(f"https://www.openrent.co.uk/{pid}")
    seen, ordered = set(), []
    for link in found:
        lid = listing_id(link)
        if lid not in seen:
            seen.add(lid)
            ordered.append(link)
    return ordered


def canonical(url: str) -> str:
    p = urllib.parse.urlparse(url)
    query = p.query if "flatshare_id" in p.query else ""
    return urllib.parse.urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", query, ""))


def listing_id(url: str) -> str:
    """A stable id: site + the listing number, so the same advert reached by
    two different links (or found under two towns) only alerts once."""
    site = site_of(url)
    if site == "lettingweb":
        return f"lettingweb:{url.rstrip('/').rsplit('/', 1)[-1]}"
    nums = re.findall(r"\d{4,}", url)
    return f"{site}:{nums[-1]}" if nums else f"{site}:{url}"


PRICE_RE = re.compile(
    r"£\s?(\d{1,3}(?:,\d{3})+|\d{2,5})(?:\.\d{2})?\s*(pcm|p\.c\.m\.?|pm\b|p/m|per\s+(?:calendar\s+)?month|a\s+month|/\s*month|pw|p\.w\.?|per\s+week|/\s*week)",
    re.I,
)
AVAIL_RE = re.compile(
    r"(?:let available date|available from|availability date|availability|date available|available)"
    r"\s*[:\-]?\s*(now|immediately|"
    r"\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\s+\d{4})",
    re.I,
)


def visible_text(page: str) -> str:
    page = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page)
    page = re.sub(r"(?s)<[^>]+>", " ", page)
    return re.sub(r"\s+", " ", htmllib.unescape(page)).strip()


def monthly(amount: str, unit: str) -> int:
    value = int(amount.replace(",", ""))
    return round(value * 52 / 12) if re.search(r"w", unit, re.I) else value


def parse_listing(page: str) -> dict:
    """Pull title, monthly rent and availability out of a listing page."""
    title = ""
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', page, re.I) or \
        re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title', page, re.I) or \
        re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
    if m:
        title = re.sub(r"\s+", " ", htmllib.unescape(m.group(1))).strip()
    if not title or title.lower().startswith("check out"):  # Citylets' generic share title
        t = re.search(r"(?is)<title[^>]*>(.*?)</title>", page)
        if t:
            title = re.sub(r"\s+", " ", htmllib.unescape(t.group(1))).strip()
    text = visible_text(page)
    price = None
    pm = PRICE_RE.search(text) or PRICE_RE.search(htmllib.unescape(page).replace("\\u00a3", "£"))
    if pm:
        price = monthly(pm.group(1), pm.group(2))
    am = AVAIL_RE.search(text)
    available = am.group(1).strip() if am else None
    let_agreed = bool(re.search(r"let agreed|now let\b|under offer", title, re.I)
                      or re.search(r"(?:property|advert|listing|ad) (?:is )?no longer (?:available|active)", text, re.I))
    whole = bool(re.search(r"whole property|not available by the room|entire (?:flat|house|property)", text, re.I))
    return {"title": title, "price": price, "available": available, "whole": whole,
            "let_agreed": let_agreed, "head": (title + " " + text[:6000]).lower()}


NOT_A_HOME = re.compile(
    r"\b(parking|garage|car ?port|land|commercial|office|industrial|warehouse|storage|"
    r"retail|shop|workshop|unit \d|lock ?up|yard|plot)\b", re.I)


def is_home(title: str) -> bool:
    return not NOT_A_HOME.search(title or "")


SHARED_RE = re.compile(
    r"\b(rooms?|flat ?share|house ?share|flatmates?|housemates?|lodger|lodging|live[- ]in landlord|"
    r"shared (?:flat|house|accommodation|kitchen|bathroom)|hmo|bedsit|bed[- ]?space|sublet|sub-let|"
    r"to share|spaces? available|private halls?|student halls?|halls of residence|purpose[- ]built student|pbsa|(?:double|single|en-?suite) bedroom (?:available|for rent|to let))\b", re.I)


def is_whole_property(info: dict, url: str) -> bool:
    """False for rooms in shared flats, lodgings and similar."""
    if SHARED_RE.search(info.get("title") or ""):
        return False
    if "spareroom" in url:  # SpareRoom is mostly rooms; keep only whole-property ads
        return bool(info.get("whole"))
    return True


def _norm_place(text: str) -> str:
    return re.sub(r"['`\u2019]", "", text.lower()).replace("-", " ").replace("_", " ")


def excluded(info: dict, url: str, exclude: list[str]) -> bool:
    hay = _norm_place((info.get("title") or "") + " " + url)
    for place in exclude:
        p = _norm_place(place.strip())
        if p and re.search(rf"\b{re.escape(p)}\b", hay):
            return True
    return False


def mentions_town(info: dict, url: str, towns: list[str], postcodes: list[str] | None = None) -> bool:
    title = info.get("title", "")
    hay = (title + " " + url).lower().replace("-", " ").replace("_", " ")
    if any(t.lower() in hay for t in towns):
        return True
    for pc in postcodes or []:
        pc = pc.strip().upper()
        pattern = rf"\b{pc}\d{{1,2}}\b" if pc.isalpha() else rf"\b{pc}\b"
        if re.search(pattern, title.upper()):
            return True
    return False


# ---------------------------------------------------------------- ntfy

def post_ntfy(payload: dict) -> None:
    """POST a JSON message to ntfy (the topic is filled in from NTFY_TOPIC)."""
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    payload = {"topic": os.environ.get("NTFY_TOPIC", ""), **payload}
    if os.environ.get("DRY_RUN") == "1":
        print("DRY RUN, would send:", json.dumps(payload, ensure_ascii=False))
        return
    headers = {"Content-Type": "application/json", "User-Agent": "rental-alerts/1.0"}
    token = os.environ.get("NTFY_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(server + "/", data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        resp.read()


def listing_message(listing: dict) -> dict:
    site = listing["site"].capitalize()
    price = f"£{listing['price']:,} pcm" if listing.get("price") else "rent not shown"
    lines = [listing.get("title") or "New listing"]
    lines.append(price + ("" if listing.get("checked") else " (couldn't open the advert to check)"))
    if listing.get("available"):
        lines.append(f"Available: {listing['available']}")
    lines.append(f"Found on {site}" + (f" ({listing['town']})" if listing.get("town") else ""))
    return {
        "title": f"New rental: {listing.get('town') or site} - {price}",
        "message": "\n".join(lines),
        "tags": ["house"],
        "click": listing["url"],
        "actions": [{"action": "view", "label": f"Open on {site}", "url": listing["url"]}],
    }


NTFY_LIMIT = 3900  # ntfy.sh turns longer messages into attachments


def listing_line(listing: dict) -> str:
    price = f"£{listing['price']:,}" if listing.get("price") else "£?"
    title = re.sub(r"\s*[-/|]\s*(?:£[\d,]+ pcm.*|Gumtree|from Citylets.*)$", "", listing.get("title") or "New listing")
    title = re.sub(r"\s+", " ", title).strip()[:80]
    avail = f" · from {listing['available']}" if listing.get("available") else ""
    return f"{price} pcm · {title}{avail}\n{listing['url']}"


def digest_message(alerts: list[dict], notes: list[str] | None = None, heading: str | None = None) -> dict:
    """One notification holding every new property (cheapest first) and any notes."""
    alerts = sorted(alerts, key=lambda a: a.get("price") or 99999)
    blocks, used, shown = [], 0, 0
    tail_notes = "\n\n".join(notes or [])
    room = NTFY_LIMIT - len(tail_notes) - 80
    for a in alerts:
        line = listing_line(a)
        if used + len(line) + 2 > room:
            break
        blocks.append(line)
        used += len(line) + 2
        shown += 1
    if shown < len(alerts):
        blocks.append(f"…and {len(alerts) - shown} more. Run the Trial run in GitHub to see them all.")
    if tail_notes:
        blocks.append(tail_notes)
    n = len(alerts)
    title = heading or (f"{n} new rental{'s' if n != 1 else ''} found" if n else "Rental alerts")
    msg = {"title": title, "message": "\n\n".join(blocks) or "No new properties.", "tags": ["house"]}
    if n == 1:
        msg["click"] = alerts[0]["url"]
    return msg


# ---------------------------------------------------------------- state

def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")


# ---------------------------------------------------------------- main run

def run(now: dt.datetime | None = None, fetcher=fetch, poster=post_ntfy, sleep=time.sleep) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    state_path = os.environ.get("STATE_FILE", "state.json")
    max_rent = int(os.environ.get("MAX_RENT") or 800)
    towns = [t.strip() for t in (os.environ.get("TOWNS") or DEFAULT_TOWNS).split(",") if t.strip()]
    postcodes = [p.strip() for p in (os.environ.get("AREA_POSTCODES") or DEFAULT_POSTCODES).split(",") if p.strip()]
    whole_only = (os.environ.get("WHOLE_ONLY") or "1") != "0"
    exclude = [x for x in (os.environ.get("EXCLUDE_AREAS") or DEFAULT_EXCLUDE).split(",") if x.strip()]
    sites = [s.strip().lower() for s in (os.environ.get("SITES") or ",".join(ALL_SITES)).split(",") if s.strip()]

    state = load_state(state_path)
    seen: dict = state.setdefault("seen", {})
    health: dict = state.setdefault("health", {})
    seeded: list = state.setdefault("seeded_searches", [])

    if os.environ.get("SEND_TEST") == "1":
        poster({"title": "Rental alerts: test", "tags": ["white_check_mark"],
                "message": f"Notifications are working. Watching {', '.join(towns)} up to £{max_rent} pcm."})

    searches = build_searches(towns, sites, max_rent, state, fetcher)
    searches += extra_searches(os.environ.get("EXTRA_SEARCHES", "extra_searches.txt"))

    new: list[dict] = []
    per_site_ok: dict[str, int] = {}
    per_site_fail: dict[str, int] = {}
    for s in searches:
        site = s["site"]
        try:
            if not s["url"]:
                raise RuntimeError("location lookup failed")
            page = fetcher(s["url"])
            links = extract_listing_links(page, s["url"], site)
            sleep(REQUEST_GAP)
        except Exception as exc:
            print(f"{s['key']}: FAILED {exc}", file=sys.stderr)
            per_site_fail[site] = per_site_fail.get(site, 0) + 1
            continue
        per_site_ok[site] = per_site_ok.get(site, 0) + 1
        print(f"{s['key']}: {len(links)} listings")
        first_time = s["key"] not in seeded
        for link in links:
            lid = listing_id(link)
            if lid in seen:
                seen[lid]["last"] = today
                continue
            seen[lid] = {"first": today, "last": today, "url": link}
            if not first_time:
                new.append({"id": lid, "url": link, "site": site, "town": s["town"]})
        if first_time:
            seeded.append(s["key"])

    # Open each new advert to check the rent and the town before alerting.
    alerts = []
    for item in new:
        try:
            info = parse_listing(fetcher(item["url"]))
            sleep(REQUEST_GAP)
            item.update(title=info["title"], price=info["price"], available=info["available"], checked=True)
            seen[item["id"]].update(price=info["price"], title=info["title"][:120])
            if info["let_agreed"] or not is_home(info["title"]):
                continue
            if whole_only and not is_whole_property(info, item["url"]):
                continue
            if info["price"] and info["price"] > max_rent:
                continue
            if excluded(info, item["url"], exclude):
                continue
            if item["town"] is not None and not mentions_town(info, item["url"], towns, postcodes):
                continue  # the site's search spilled into a neighbouring town
        except Exception as exc:
            print(f"{item['url']}: could not open advert ({exc}); alerting anyway", file=sys.stderr)
            item["checked"] = False
        alerts.append(item)

    # Everything from this run goes into one notification.
    notes: list[str] = []

    # Site health: mention once if a site keeps failing, and when it recovers.
    for site in sorted(set(per_site_ok) | set(per_site_fail)):
        h = health.setdefault(site, {"fails": 0, "warned": False})
        if per_site_ok.get(site):
            if h.get("warned"):
                notes.append(f"✅ {site} is working again.")
            h.update(fails=0, warned=False, last_ok=today)
        else:
            h["fails"] = h.get("fails", 0) + 1
            if h["fails"] >= FAIL_ALERT_AFTER and not h.get("warned"):
                h["warned"] = True
                notes.append(f"⚠️ {site} has failed the last {h['fails']} checks, so new lets there could be "
                             f"missed. Set up {site}'s own email alerts as a backup.")

    if per_site_ok and not state.get("setup_announced"):
        state["setup_announced"] = today
        notes.append(f"Rental alerts are set up. Watching {', '.join(towns)} up to £{max_rent} pcm. "
                     f"{len(seen)} adverts already listed were noted; you'll be told about new ones.\n"
                     f"Sites working: {', '.join(sorted(per_site_ok)) or 'none'}. "
                     f"Failing: {', '.join(sorted(per_site_fail)) or 'none'}.")
    elif os.environ.get("SEND_SUMMARY") == "1":
        week_ago = (now.date() - dt.timedelta(days=7)).isoformat()
        week_new = sum(1 for v in seen.values() if v.get("first", "") > week_ago)
        notes.append(f"Weekly check-in: still watching up to £{max_rent} pcm. {week_new} new adverts seen "
                     f"this week (any price). Sites failing today: {', '.join(sorted(per_site_fail)) or 'none'}.")

    if alerts or notes:
        poster(digest_message(alerts, notes))

    cutoff = (now.date() - dt.timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    for lid in [k for k, v in seen.items() if v.get("last", "") < cutoff]:
        del seen[lid]
    state["last_run"] = now.isoformat(timespec="minutes")
    save_state(state_path, state)
    print(f"done: {len(new)} new adverts, {len(alerts)} alerted, "
          f"ok={per_site_ok} failed={per_site_fail}")
    return 0


def trial(fetcher=fetch, sleep=time.sleep, out_path: str = "trial_report.md", poster=post_ntfy) -> int:
    """Check every site and open every advert, then write a report.

    Sends nothing to ntfy and leaves state.json alone. Used to prove which
    sites can be reached and what the checker would find today.
    """
    max_rent = int(os.environ.get("MAX_RENT") or 800)
    towns = [t.strip() for t in (os.environ.get("TOWNS") or DEFAULT_TOWNS).split(",") if t.strip()]
    postcodes = [p.strip() for p in (os.environ.get("AREA_POSTCODES") or DEFAULT_POSTCODES).split(",") if p.strip()]
    whole_only = (os.environ.get("WHOLE_ONLY") or "1") != "0"
    exclude = [x for x in (os.environ.get("EXCLUDE_AREAS") or DEFAULT_EXCLUDE).split(",") if x.strip()]
    sites = [s.strip().lower() for s in (os.environ.get("SITES") or ",".join(ALL_SITES)).split(",") if s.strip()]
    searches = build_searches(towns, sites, max_rent, {}, fetcher)
    searches += extra_searches(os.environ.get("EXTRA_SEARCHES", "extra_searches.txt"))

    status, found = [], {}
    for s in searches:
        try:
            if not s["url"]:
                raise RuntimeError("location lookup failed")
            links = extract_listing_links(fetcher(s["url"]), s["url"], s["site"])
            status.append((s, f"OK - {len(links)} adverts"))
            for link in links:
                found.setdefault(listing_id(link), {"url": link, "site": s["site"], "town": s["town"]})
        except Exception as exc:
            status.append((s, f"FAILED - {str(exc)[:80]}"))
        sleep(REQUEST_GAP)

    rows, skipped, unopened = [], {"over budget": 0, "other town": 0, "let agreed": 0}, []
    for item in found.values():
        try:
            info = parse_listing(fetcher(item["url"]))
            sleep(REQUEST_GAP)
        except Exception as exc:
            unopened.append((item, str(exc)[:60]))
            continue
        if info["let_agreed"]:
            skipped["let agreed"] += 1
        elif not is_home(info["title"]):
            skipped["not a home"] = skipped.get("not a home", 0) + 1
        elif info["price"] and info["price"] > max_rent:
            skipped["over budget"] += 1
        elif whole_only and not is_whole_property(info, item["url"]):
            skipped["room or shared"] = skipped.get("room or shared", 0) + 1
        elif excluded(info, item["url"], exclude):
            skipped["excluded area"] = skipped.get("excluded area", 0) + 1
        elif item["town"] and not mentions_town(info, item["url"], towns, postcodes):
            skipped["other town"] += 1
        else:
            rows.append({**item, **info})

    rows.sort(key=lambda r: (r["price"] or 99999))
    lines = [f"# Trial run {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC",
             f"Towns: {', '.join(towns)}. Max rent: £{max_rent} pcm.", "", "## Sites", "",
             "| Site | Town | Result |", "|---|---|---|"]
    lines += [f"| {s['site']} | {s['town'] or '-'} | {r} |" for s, r in status]
    lines += ["", f"## Matching adverts ({len(rows)})", "",
              "| Rent | Available | Title | Site | Link |", "|---|---|---|---|---|"]
    for r in rows:
        title = (r["title"] or "").replace("|", "/")[:90]
        price = f"£{r['price']:,}" if r["price"] else "?"
        lines.append(f"| {price} | {r['available'] or '-'} | {title} | {r['site']} | {r['url']} |")
    lines += ["", f"Adverts found: {len(found)}. Skipped: " + ", ".join(f"{v} {k}" for k, v in skipped.items())
              + f", {len(unopened)} couldn't be opened."]
    if unopened:
        lines += ["", "## Adverts that couldn't be opened", ""]
        lines += [f"- {i['site']}: {i['url']} ({e})" for i, e in unopened[:40]]
    if os.environ.get("TRIAL_NOTIFY") == "1":
        poster(digest_message(rows, heading=f"Trial run: {len(rows)} matching rentals"))
        lines += ["", "Notifications sent: 1"]
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


def main() -> int:
    if os.environ.get("TRIAL") == "1":
        return trial()
    if not os.environ.get("NTFY_TOPIC") and os.environ.get("DRY_RUN") != "1":
        sys.exit("NTFY_TOPIC is empty: add a repository secret named NTFY_TOPIC whose value is "
                 "your ntfy topic name (Settings > Secrets and variables > Actions).")
    return run()


if __name__ == "__main__":
    sys.exit(main())
