"""
BMS Ticket Checker — CI/Headless mode for GitHub Actions.
Runs once, checks all configured watches, emails on changes.
State is persisted via a JSON artifact.

Configure via environment variables or edit the CONFIG below.
"""

import argparse
import os
import re
import random
import sys
import time
import json
from html import escape
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field, replace
from urllib.parse import urlparse
import requests
from dotenv import load_dotenv

# Load a local .env (if present) before CONFIG reads the environment.
# Real environment variables (e.g. from GitHub Actions) take precedence.
load_dotenv()

# ──────────────────────────────────────────────────────────────────────
# CONFIGURATION — edit these or set via env vars
# ──────────────────────────────────────────────────────────────────────
CONFIG = {
    "url": os.getenv(
        "BMS_URL",
        "https://in.bookmyshow.com/movies/chennai/dhurandhar-the-revenge/buytickets/ET00478890"
    ),
    "dates": os.getenv("BMS_DATES", ""),          # comma-separated YYYYMMDD, empty = from URL
    "theatre": os.getenv("BMS_THEATRE", ""),       # substring filter, empty = all
    "time_period": os.getenv("BMS_TIME", ""),      # e.g. "evening,night", empty = all
    "format": os.getenv("BMS_FORMAT", ""),         # substring filter, e.g. "IMAX,3D", empty = all
    "language": os.getenv("BMS_LANGUAGE", ""),     # substring filter, e.g. "Telugu,English", empty = all
    "movie": os.getenv("BMS_MOVIE", ""),           # substring filter (cinema URLs), empty = all
    "min_price": os.getenv("BMS_MIN_PRICE", ""),   # rupees, inclusive, empty = no minimum
    "max_price": os.getenv("BMS_MAX_PRICE", ""),   # rupees, inclusive, empty = no maximum
}

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_TO_EMAIL = os.getenv("RESEND_TO_EMAIL", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "onboarding@resend.dev")

STATE_FILE = "bms_state.json"

# Random pause (seconds) between consecutive BMS requests in one run.
REQUEST_DELAY_RANGE = (2.0, 5.0)

# BMS is an India-only service; show timestamps in IST regardless of host TZ.
TZ = ZoneInfo("Asia/Kolkata")

# ──────────────────────────────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────────────────────────────
AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT",    "🔴"),
    "1": ("ALMOST FULL", "🟡"),
    "2": ("FILLING FAST","🟠"),
    "3": ("AVAILABLE",   "🟢"),
}

DATE_STYLE_MAP = {
    "date-selected": "BOOKABLE",
    "date-disabled": "NOT_OPEN",
    "date-default":  "AVAILABLE",
}

TIME_PERIODS = {
    "morning":   (600, 1200),
    "afternoon": (1200, 1600),
    "evening":   (1600, 1900),
    "night":     (1900, 2400),
}

REGION_MAP = {
    "chennai":    ("CHEN",   "chennai",    "13.056", "80.206", "tf3"),
    "mumbai":     ("MUMBAI", "mumbai",     "19.076", "72.878", "te7"),
    "delhi-ncr":  ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "delhi":      ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "bengaluru":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "bangalore":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "hyderabad":  ("HYD",    "hyderabad",  "17.385", "78.487", "tep"),
    "kolkata":    ("KOLK",   "kolkata",    "22.573", "88.364", "tun"),
    "pune":       ("PUNE",   "pune",       "18.520", "73.856", "te2"),
    "kochi":      ("KOCH",   "kochi",      "9.932",  "76.267", "t9z"),
}


# ─────────────────────────────────────���────────────────────────────────
# DATA
# ──────────────────────────────────────────────────────────────────────
@dataclass
class CatInfo:
    name: str
    price: str
    status: str

@dataclass
class ShowInfo:
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    categories: list[CatInfo] = field(default_factory=list)
    movie: str = ""      # only set for cinema (venue) pages
    format: str = ""     # e.g. "DOLBY CINEMA 3D", "MS INFVSN 2D"
    language: str = ""   # e.g. "Telugu"
    event_code: str = "" # ET code of this movie/format variant
    url: str = ""        # seat-layout link, filled in main()

@dataclass
class DateInfo:
    date_code: str
    status: str


# ──────────────────────────────────────────────────────────────────────
# URL PARSER + REGION RESOLVER
# ──────────────────────────────────────────────────────────────────────
def parse_bms_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    result = {"event_code": None, "date_code": None, "region_slug": None,
              "venue_code": None}
    for p in parts:
        if re.match(r"^ET\d{8,}$", p):
            result["event_code"] = p
        elif re.match(r"^\d{8}$", p):
            result["date_code"] = p
    if "movies" in parts:
        idx = parts.index("movies")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
    elif "cinemas" in parts:
        # /cinemas/<region>/<name>/buytickets/<VENUE>/<date>
        idx = parts.index("cinemas")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
        if "buytickets" in parts:
            b = parts.index("buytickets")
            if b + 1 < len(parts) and re.match(r"^[A-Za-z0-9]{2,8}$",
                                               parts[b + 1]) \
                    and not parts[b + 1].isdigit():
                result["venue_code"] = parts[b + 1].upper()
    return result


NEXT_DAYS_RE = re.compile(r"^next[\s:_-]*(\d{1,3})(?:\s*d(?:ays?)?)?$", re.I)


def expand_dates(raw, today=None):
    """Turn a BMS_DATES string into a list of YYYYMMDD codes.

    Entries are comma-separated and can be explicit dates ("20260318") or a
    rolling window "nextN" (also "next 7", "next-7", "next:7d"), meaning
    today plus the following N-1 days, in IST. Order is kept, duplicates
    are dropped.
    """
    today = today or datetime.now(TZ).date()
    out = []
    for tok in (t.strip() for t in raw.split(",")):
        if not tok:
            continue
        m = NEXT_DAYS_RE.match(tok)
        if m:
            n = int(m.group(1))
            codes = [(today + timedelta(days=i)).strftime("%Y%m%d")
                     for i in range(n)]
        elif re.fullmatch(r"\d{8}", tok):
            codes = [tok]
        else:
            raise ValueError(
                f"Invalid BMS_DATES entry {tok!r}: use YYYYMMDD or nextN")
        out.extend(c for c in codes if c not in out)
    return out


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key in REGION_MAP:
        return REGION_MAP[key]
    return (key.upper()[:6], key, "0", "0", "")


# ──────────────────────────────────────────────────────────────────────
# BMS API
# ──────────────────────────────────────────────────────────────────────
API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v4/"
    "showtimes-by-event/primary-dynamic"
)


def fetch_bms(event_code, date_code, region_code, region_slug,
              lat, lon, geohash):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/"
            f"{region_slug}/buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    params = {
        "eventCode": event_code,
        "dateCode": date_code or "",
        "isDesktop": "true",
        "regionCode": region_code,
        "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": lat, "lon": lon,
    }
    try:
        resp = requests.get(API_URL, headers=headers,
                            params=params, timeout=15)
        if resp.status_code == 200:
            return resp.json()
        print(f"  HTTP {resp.status_code}")
    except requests.RequestException as e:
        print(f"  Request failed: {e}")
    return None


# ──────────────────────────────────────────────────────────────────────
# PARSERS
# ──────────────────────────────────────────────────────────────────────
def parse_movie_info(data):
    info = {"name": "Unknown Movie", "language": ""}
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") == "horizontal-text-list":
            for item in w.get("data", []):
                for row in item.get("leftText", {}).get("data", []):
                    for c in row.get("components", []):
                        if "•" in c.get("text", ""):
                            info["language"] = c["text"].strip()
    bs = data.get("data", {}).get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") == "vertical-text-list":
            for d in w.get("data", []):
                if d.get("styleId") == "bottomsheet-subtitle":
                    info["name"] = d.get("text", info["name"])
    return info


def parse_dates(data):
    dates = []
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") != "horizontal-block-list":
            continue
        for item in w.get("data", []):
            texts = item.get("data", [])
            if len(texts) >= 3:
                style = item.get("styleId", "")
                dates.append(DateInfo(
                    date_code=item.get("id", ""),
                    status=DATE_STYLE_MAP.get(style, "UNKNOWN"),
                ))
    return dates


def parse_shows(data):
    shows = []
    for w in data.get("data", {}).get("showtimeWidgets", []):
        if w.get("type") != "groupList":
            continue
        for g in w.get("data", []):
            if g.get("type") != "venueGroup":
                continue
            for card in g.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData", {})
                vname = addl.get("venueName", "Unknown")
                vcode = addl.get("venueCode", "")

                for st in card.get("showtimes", []):
                    sa = st.get("additionalData", {})
                    date_code = str(
                        sa.get("showDateCode", "")
                        or sa.get("dateCode", "")
                    ).strip()
                    if not date_code and re.match(
                            r"^\d{8}", sa.get("cutOffDateTime", "")):
                        date_code = sa["cutOffDateTime"][:8]

                    show = ShowInfo(
                        venue_code=vcode,
                        venue_name=vname,
                        session_id=sa.get("sessionId", ""),
                        date_code=date_code,
                        time=st.get("title", ""),
                        time_code=sa.get("showTimeCode", ""),
                        screen_attr=(st.get("screenAttr", "")
                                     or sa.get("attributes", "")),
                    )
                    for cat in sa.get("categories", []):
                        ca = str(cat.get("availStatus", ""))
                        lbl, _ = AVAIL_STATUS_MAP.get(ca, ("UNKNOWN", ""))
                        show.categories.append(CatInfo(
                            name=cat.get("priceDesc", ""),
                            price=cat.get("curPrice", "0"),
                            status=ca,
                        ))
                    shows.append(show)
    return shows


# Cinema (venue) pages: one call lists every movie/format at a cinema.
VENUE_API_URL = "https://in.bookmyshow.com/api/v3/mobile/showtimes/byvenue"
# Public token the BMS web app itself sends with this request.
VENUE_API_TOKEN = "26x3aab5x746514b3b7b"


def fetch_venue(venue_code, date_code, region_code, region_slug, venue_slug_url):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": venue_slug_url,
        "x-app-code": "WEBV2",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
    }
    params = {
        "dateCode": date_code or "",
        "venueCode": venue_code,
        "regionCode": region_code,
        "memberId": "", "bmsId": "", "lsId": "",
        "appCode": "WEBV2",
        "token": VENUE_API_TOKEN,
    }
    try:
        resp = requests.get(VENUE_API_URL, headers=headers,
                            params=params, timeout=15)
        if resp.status_code == 200:
            return resp.json()
        print(f"  HTTP {resp.status_code}")
    except (requests.RequestException, ValueError) as e:
        print(f"  Request failed: {e}")
    return None


def parse_venue_dates(data):
    return [
        DateInfo(
            date_code=str(d.get("DateCode", "")),
            status="NOT_OPEN" if d.get("isDisabled") else "AVAILABLE",
        )
        for d in data.get("ShowDatesArray", []) or []
        if d.get("DateCode")
    ]


def parse_venue_shows(data, venue_code):
    shows = []
    for day in data.get("ShowDetails", []) or []:
        venues = day.get("Venues") or {}
        vname = (venues.get("VenueName") or venue_code) \
            if isinstance(venues, dict) else venue_code
        for ev in day.get("Event", []) or []:
            for child in ev.get("ChildEvents", []) or []:
                movie = (ev.get("EventTitle")
                         or child.get("EventName", "")).strip()
                fmt = (child.get("EventDimension") or "").strip()
                lang = (child.get("EventLanguage") or "").strip()
                ecode = (child.get("EventCode") or "").strip()
                for st in child.get("ShowTimes", []) or []:
                    show = ShowInfo(
                        venue_code=venue_code,
                        venue_name=vname,
                        session_id=str(st.get("SessionId", "")),
                        date_code=str(st.get("ShowDateCode", "")
                                      or str(st.get("ShowDateTime", ""))[:8]),
                        time=st.get("ShowTime", ""),
                        time_code=st.get("ShowTimeCode", ""),
                        screen_attr=st.get("Attributes", "") or "",
                        movie=movie, format=fmt, language=lang,
                        event_code=ecode,
                    )
                    for cat in st.get("Categories", []) or []:
                        show.categories.append(CatInfo(
                            name=cat.get("PriceDesc", ""),
                            price=cat.get("CurPrice", "0"),
                            status=str(cat.get("AvailStatus", "")),
                        ))
                    shows.append(show)
    return shows


def show_label(s):
    """Human label: 'Movie (format, language) 07:45 PM [attr]'."""
    bits = [b for b in (s.format, s.language) if b]
    head = s.movie + (f" ({', '.join(bits)})" if bits else "")
    head = (head + " ") if head else ""
    attr = f" [{s.screen_attr}]" if s.screen_attr else ""
    return f"{head}{s.time}{attr}"


# ──────────────────────────────────────────────────────────────────────
# FILTERING
# ──────────────────────────────────────────────────────────────────────
def _csv_lower(raw):
    return [k.strip().lower() for k in raw.split(",") if k.strip()] \
        if raw else []


def _parse_price(raw):
    raw = (raw or "").strip()
    return float(raw) if raw else None


def filter_shows(shows, theatre_filter, time_periods, date_codes,
                 format_filter="", language_filter="", movie_filter="",
                 min_price="", max_price=""):
    result = []
    lo_price = _parse_price(min_price)
    hi_price = _parse_price(max_price)
    fmt_kws = _csv_lower(format_filter)
    lang_kws = _csv_lower(language_filter)
    movie_kws = _csv_lower(movie_filter)
    kws = [k.strip().lower() for k in theatre_filter.split(",")
           if k.strip()] if theatre_filter else []
    periods = [p.strip().lower() for p in time_periods.split(",")
               if p.strip()] if time_periods else []
    dates_set = set(d.strip() for d in date_codes.split(",")
                    if d.strip()) if date_codes else set()

    for s in shows:
        # Theatre filter
        if kws:
            name_lower = s.venue_name.lower()
            if not any(k in name_lower for k in kws):
                continue

        # Movie / format / language filters (case-insensitive substring)
        if movie_kws and not any(k in s.movie.lower() for k in movie_kws):
            continue
        if fmt_kws:
            hay = f"{s.format} {s.screen_attr}".lower()
            if not any(k in hay for k in fmt_kws):
                continue
        if lang_kws and not any(k in s.language.lower() for k in lang_kws):
            continue

        # Date filter
        if dates_set and s.date_code and s.date_code not in dates_set:
            continue

        # Time period filter
        if periods:
            try:
                tc = int(s.time_code)
            except ValueError:
                tc = 0
            matched = False
            for p in periods:
                if p in TIME_PERIODS:
                    lo, hi = TIME_PERIODS[p]
                    if lo <= tc < hi:
                        matched = True
                        break
            if not matched:
                continue

        # Price filter: keep only categories inside the range; a show with
        # none left is dropped, so alerts only cover the tiers you want.
        if lo_price is not None or hi_price is not None:
            cats = []
            for c in s.categories:
                try:
                    price = float(c.price)
                except (TypeError, ValueError):
                    continue
                if lo_price is not None and price < lo_price:
                    continue
                if hi_price is not None and price > hi_price:
                    continue
                cats.append(c)
            if not cats:
                continue
            s = replace(s, categories=cats)

        result.append(s)
    return result


# ──────────────────────────────────────────────────────────────────────
# STATE (for change detection between runs)
# ──────────────────────────────────────────────────────────────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def config_fingerprint(event_code, venue_code=None):
    """Identifies what is being watched. If this changes between runs,
    the old state is not comparable and must not be diffed."""
    return {
        "event": event_code,
        "venue": venue_code,
        "format": CONFIG["format"].strip().lower(),
        "language": CONFIG["language"].strip().lower(),
        "movie": CONFIG["movie"].strip().lower(),
        "min_price": CONFIG["min_price"].strip(),
        "max_price": CONFIG["max_price"].strip(),
        "dates": CONFIG["dates"].strip(),
        "theatre": CONFIG["theatre"].strip().lower(),
        "time": CONFIG["time_period"].strip().lower(),
    }


def carry_over_failed(old_state, new_state, failed_dates):
    """Keep previous entries for dates whose fetch failed this run, so a
    transient error doesn't drop them and re-report them as NEW next run."""
    if not failed_dates:
        return
    for key, s in old_state.get("shows", {}).items():
        if s.get("date") in failed_dates:
            new_state["shows"].setdefault(key, s)
    for dc, status in old_state.get("dates", {}).items():
        new_state["dates"].setdefault(dc, status)


def build_state(shows, dates):
    """Build a comparable state dict."""
    show_state = {}
    for s in shows:
        for c in s.categories:
            key = f"{s.venue_code}|{s.session_id}|{s.date_code}|{c.name}"
            show_state[key] = {
                "venue": s.venue_name,
                "time": show_label(s),
                "date": s.date_code,
                "cat": c.name,
                "price": c.price,
                "status": c.status,
            }

    date_state = {
        d.date_code: d.status for d in dates
    }

    return {"shows": show_state, "dates": date_state}


def detect_changes(old_state, new_state):
    changes = []

    # New dates opening
    old_dates = old_state.get("dates", {})
    new_dates = new_state.get("dates", {})
    for dc, status in new_dates.items():
        old_status = old_dates.get(dc)
        if (old_status == "NOT_OPEN"
                and status in ("BOOKABLE", "AVAILABLE")):
            changes.append(f"📅 NEW DATE OPENED: {dc}")

    old_shows = old_state.get("shows", {})
    new_shows = new_state.get("shows", {})

    # New showtimes
    # New categories that are already sold out are recorded in state but not
    # announced; if one later reopens it is reported as BACK below.
    for key in set(new_shows) - set(old_shows):
        s = new_shows[key]
        if s["status"] == "0":
            continue
        changes.append(
            f"🆕 NEW: {s['venue']} {s['time']} [{s['date']}] "
            f"— {s['cat']} ₹{s['price']}"
        )

    # Sold out → available
    for key, new_s in new_shows.items():
        old_s = old_shows.get(key)
        if old_s and old_s["status"] == "0" and new_s["status"] != "0":
            lbl, ico = AVAIL_STATUS_MAP.get(
                new_s["status"], ("UNKNOWN", "⚪")
            )
            changes.append(
                f"{ico} BACK: {new_s['venue']} {new_s['time']} "
                f"[{new_s['date']}] — {new_s['cat']} → {lbl}"
            )

    return changes


# ──────────────────────────────────────────────────────────────────────
# EMAIL NOTIFICATION (Resend)
# ──────────────────────────────────────────────────────────────────────
def _cat_status_label(status):
    return AVAIL_STATUS_MAP.get(status, ("UNKNOWN", ""))[0]


# Status colours: (label, text colour, background, border)
STATUS_STYLE = {
    "0": ("SOLD OUT",     "#6b7280", "#f3f4f6", "#d1d5db"),
    "1": ("ALMOST FULL",  "#991b1b", "#fee2e2", "#fca5a5"),
    "2": ("FILLING FAST", "#9a3412", "#ffedd5", "#fdba74"),
    "3": ("AVAILABLE",    "#166534", "#dcfce7", "#86efac"),
}
_UNKNOWN_STYLE = ("UNKNOWN", "#374151", "#f3f4f6", "#d1d5db")


def _fmt_date(code):
    try:
        return datetime.strptime(code, "%Y%m%d").strftime("%a %d %b")
    except (ValueError, TypeError):
        return code or "—"


def _chip(c):
    label, fg, bg, border = STATUS_STYLE.get(c.status, _UNKNOWN_STYLE)
    sold = c.status == "0"
    deco = "text-decoration:line-through;" if sold else ""
    return (
        f'<span style="display:inline-block;margin:2px 6px 2px 0;'
        f'padding:3px 9px;border-radius:12px;font-size:12px;line-height:1.3;'
        f'background:{bg};color:{fg};border:1px solid {border};">'
        f'<span style="{deco}font-weight:600;">{escape(c.name)} '
        f'₹{escape(str(c.price)).replace(".00", "")}</span> '
        f'<span style="font-size:10px;letter-spacing:.04em;">{label}</span>'
        f'</span>'
    )


def _changes_html(changes):
    if not changes:
        return ""
    rows = ""
    for ch in changes:
        if ch.startswith("🆕"):
            tag, bar, bg = "NEW SHOW", "#2563eb", "#eff6ff"
        elif ch.startswith("📅"):
            tag, bar, bg = "DATE OPEN", "#7c3aed", "#f5f3ff"
        else:  # back in stock
            tag, bar, bg = "BACK IN STOCK", "#16a34a", "#f0fdf4"
        # Drop "<emoji> LABEL:" prefix; show dates as "Fri 18 Dec".
        body = re.sub(r"^\S+\s+(?:NEW DATE OPENED|NEW|BACK):?\s*", "", ch)
        lead = "" if re.fullmatch(r"\d{8}", body.strip()) else "on "
        body = re.sub(r"\[?(\d{8})\]?",
                      lambda m: f"{lead}{_fmt_date(m.group(1))}", body)
        rows += (
            f'<tr><td style="padding:3px 0;">'
            f'<div style="border-left:4px solid {bar};background:{bg};'
            f'padding:9px 12px;border-radius:6px;font-size:13px;'
            f'line-height:1.5;">'
            f'<span style="display:inline-block;margin-right:8px;'
            f'padding:1px 7px;border-radius:4px;background:{bar};'
            f'color:#ffffff;font-size:10px;font-weight:700;'
            f'letter-spacing:.06em;">{tag}</span>'
            f'{escape(body)}</div></td></tr>'
        )
    return (
        '<div style="font-size:15px;font-weight:700;color:#111827;'
        'margin:0 0 6px 0;">Changes detected</div>'
        f'<table role="presentation" width="100%" cellpadding="0" '
        f'cellspacing="0" style="margin-bottom:18px;">{rows}</table>'
    )


def _summary_html(shows):
    counts = {"3": 0, "2": 0, "1": 0}
    for s in shows:
        for c in s.categories:
            if c.status in counts:
                counts[c.status] += 1
    if not any(counts.values()):
        return ""
    chips = ""
    for st in ("3", "2", "1"):
        if counts[st]:
            label, fg, bg, border = STATUS_STYLE[st]
            chips += (
                f'<span style="display:inline-block;margin:0 8px 8px 0;'
                f'padding:6px 12px;border-radius:8px;background:{bg};'
                f'color:{fg};border:1px solid {border};font-size:12px;">'
                f'<span style="font-size:18px;font-weight:700;">'
                f'{counts[st]}</span> {label.lower()}</span>'
            )
    return (f'<div style="margin:0 0 12px 0;">{chips}'
            f'<div style="font-size:11px;color:#6b7280;">'
            f'seat categories across {len(shows)} show(s)</div></div>')


def _shows_html(venue_groups):
    if not venue_groups:
        return ('<p style="margin:14px 0;font-size:13px;color:#6b7280;">'
                'No shows with seats available right now.</p>')
    out = ""
    for vname, vshows in venue_groups.items():
        show_movie = any(s.movie for s in vshows)
        out += (f'<div style="margin:16px 0 4px 0;font-size:14px;'
                f'font-weight:700;color:#111827;">📍 {escape(vname)}</div>')
        by_date = {}
        for s in vshows:
            by_date.setdefault(s.date_code, []).append(s)
        for dc in sorted(by_date):
            rows = ""
            for s in by_date[dc]:
                detail = ""
                if show_movie:
                    bits = [b for b in (s.format, s.language) if b]
                    detail = (
                        f'<div style="font-weight:600;font-size:13px;">'
                        f'{escape(s.movie)}</div>'
                        f'<div style="font-size:11px;color:#6b7280;">'
                        f'{escape(" · ".join(bits))}</div>'
                    )
                attr = (f'<div style="font-size:10px;color:#9ca3af;">'
                        f'{escape(s.screen_attr)}</div>'
                        if s.screen_attr else "")
                chips = "".join(_chip(c) for c in s.categories)
                time_html = escape(s.time)
                if s.url:
                    time_html = (f'<a href="{escape(s.url, quote=True)}" '
                                 f'style="color:#e11d48;text-decoration:none;">'
                                 f'{time_html} ↗</a>')
                rows += (
                    '<tr>'
                    '<td style="padding:8px 8px 8px 0;border-bottom:'
                    '1px solid #f3f4f6;vertical-align:top;white-space:nowrap;'
                    f'width:96px;font-size:13px;font-weight:700;">{time_html}{attr}</td>'
                    + (f'<td style="padding:8px;border-bottom:1px solid #f3f4f6;'
                       f'vertical-align:top;width:150px;">{detail}</td>' if show_movie else "")
                    + f'<td style="padding:6px 0;border-bottom:1px solid '
                      f'#f3f4f6;vertical-align:top;">{chips}</td></tr>'
                )
            out += (
                f'<div style="margin:10px 0 2px 0;font-size:12px;'
                f'font-weight:700;color:#e11d48;text-transform:uppercase;'
                f'letter-spacing:.05em;">{escape(_fmt_date(dc))}</div>'
                f'<table role="presentation" width="100%" cellpadding="0" '
                f'cellspacing="0" style="table-layout:fixed;">{rows}</table>'
            )
    return out


def send_email(subject, changes, shows, movie_info):
    api_key = RESEND_API_KEY.strip()
    to = RESEND_TO_EMAIL.strip()
    frm = RESEND_FROM_EMAIL.strip() or "onboarding@resend.dev"

    if not api_key or not to:
        print("  ⚠️  Skipping email — RESEND_API_KEY or RESEND_TO_EMAIL not set.")
        return

    now_str = datetime.now(TZ).strftime("%d %b %Y, %I:%M %p IST")
    movie_name = movie_info.get("name", "Movie")

    # Only list shows that still have something bookable.
    shows = [s for s in shows
             if any(c.status != "0" for c in s.categories)]

    # Group: venue -> date -> shows (insertion order = BMS order)
    venue_groups = {}
    for s in shows:
        venue_groups.setdefault(s.venue_name, []).append(s)

    changes_html = _changes_html(changes)
    summary_html = _summary_html(shows)
    shows_html = _shows_html(venue_groups)

    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light only"></head>
<body style="margin:0;padding:0;background:#f3f4f6;
             font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;
             color:#1f2937;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background:#f3f4f6;padding:24px 12px;">
<tr><td align="center">
<table role="presentation" width="640" cellpadding="0" cellspacing="0"
       style="max-width:640px;width:100%;background:#ffffff;border-radius:12px;
              overflow:hidden;border:1px solid #e5e7eb;">
  <tr><td style="background:#e11d48;padding:18px 24px;">
    <div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;
                color:#fecdd3;">BMS Ticket Alert</div>
    <div style="font-size:20px;font-weight:700;color:#ffffff;margin-top:2px;">
      {escape(movie_name)}</div>
    <div style="font-size:12px;color:#fecdd3;margin-top:4px;">
      {escape(now_str)}</div>
  </td></tr>
  <tr><td style="padding:20px 24px 8px 24px;">
    {summary_html}
    {changes_html}
    <div style="font-size:15px;font-weight:700;color:#111827;
                margin:4px 0 4px 0;">Current Showtimes</div>
    {shows_html}
  </td></tr>
  <tr><td style="padding:16px 24px 20px 24px;font-size:11px;color:#9ca3af;
                 border-top:1px solid #f3f4f6;">
    Automated alert from BMS Ticket Notifier.
  </td></tr>
</table>
</td></tr></table>
</body>
</html>"""

    # Build plain-text version with full show details
    plain_lines = [subject, "", f"Checked at: {now_str}", ""]
    if changes:
        plain_lines.append("Changes Detected:")
        plain_lines.extend(f"  - {c}" for c in changes)
        plain_lines.append("")
    plain_lines.append("Current Showtimes:")
    if not venue_groups:
        plain_lines.append("  No shows with seats available right now.")
    for vname, vshows in venue_groups.items():
        plain_lines.append(f"\n{vname}")
        for s in vshows:
            cats = " | ".join(
                f"{c.name} Rs.{c.price} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            plain_lines.append(
                f"  {_fmt_date(s.date_code)} {show_label(s)} - {cats}")
    plain_lines.extend(["", "This is an automated alert from BMS Ticket Notifier."])
    plain = "\n".join(plain_lines)

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": frm, "to": [to],
                "subject": subject,
                "text": plain, "html": html,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            print(f"  ✅ Email sent to {to}")
        else:
            print(f"  ❌ Resend {resp.status_code}: {resp.text}")
            sys.exit(1)
    except requests.RequestException as e:
        print(f"  ❌ Email failed: {e}")
        sys.exit(1)


# ──────────────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────────────
def main(dry_run=False):
    now_str = datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{now_str}] BMS Ticket Checker"
          f"{' — DRY RUN (no email, state not saved)' if dry_run else ''}")

    # Parse config
    try:
        _parse_price(CONFIG["min_price"])
        _parse_price(CONFIG["max_price"])
    except ValueError:
        print("  ❌ BMS_MIN_PRICE / BMS_MAX_PRICE must be numbers (rupees).")
        sys.exit(1)

    parsed = parse_bms_url(CONFIG["url"])
    event_code = parsed["event_code"]
    region_slug = parsed["region_slug"]
    url_date = parsed.get("date_code", "")
    venue_code = parsed.get("venue_code")

    if not (event_code or venue_code) or not region_slug:
        print("  ❌ Invalid BMS_URL. Could not extract event/venue/region.")
        sys.exit(1)

    region_code, region_slug_r, lat, lon, geohash = resolve_region(
        region_slug
    )

    # Determine dates to check
    raw_dates = CONFIG["dates"].strip()
    if raw_dates:
        try:
            date_list = expand_dates(raw_dates)
        except ValueError as e:
            print(f"  ❌ {e}")
            sys.exit(1)
    elif url_date:
        date_list = [url_date]
    else:
        date_list = [""]

    target = (f"Venue: {venue_code}" if venue_code
              else f"Event: {event_code}")
    print(f"  {target}  Region: {region_code}  Dates: {date_list}")

    # Fetch data for each date
    all_shows = []
    all_dates = []
    failed_dates = set()
    movie_info = {"name": "Unknown", "language": ""}

    # Every response lists which dates are open, so after the first fetch we
    # skip dates BMS says are closed; if one opens, the list shows it next run.
    is_closed = None
    skipped = []
    fetched = 0

    for dc in date_list:
        if is_closed and dc and is_closed(dc):
            skipped.append(dc)
            continue
        if fetched:
            time.sleep(random.uniform(*REQUEST_DELAY_RANGE))
        fetched += 1
        if venue_code:
            data = fetch_venue(venue_code, dc, region_code, region_slug_r,
                               CONFIG["url"])
        else:
            data = fetch_bms(event_code, dc, region_code,
                             region_slug_r, lat, lon, geohash)
        if not data:
            print(f"  ⚠️  No data for date {dc or '(default)'}")
            failed_dates.add(dc)
            continue

        if venue_code:
            dates_here = parse_venue_dates(data)
            all_dates.extend(dates_here)
            all_shows.extend(parse_venue_shows(data, venue_code))
            if is_closed is None and dates_here:
                # Cinema lists only dates with shows; absent = nothing there.
                open_set = {d.date_code for d in dates_here
                            if d.status != "NOT_OPEN"}
                is_closed = lambda c, o=open_set: c not in o
            continue

        if movie_info["name"] == "Unknown":
            movie_info = parse_movie_info(data)

        dates_here = parse_dates(data)
        all_dates.extend(dates_here)
        all_shows.extend(parse_shows(data))
        if is_closed is None and dates_here:
            closed_set = {d.date_code for d in dates_here
                          if d.status == "NOT_OPEN"}
            is_closed = lambda c, x=closed_set: c in x

    if skipped:
        print(f"  ⏭️  Skipped {len(skipped)} closed date(s): {skipped}")

    # Each date's response can repeat shows from neighbouring dates.
    seen, unique = set(), []
    for sh in all_shows:
        k = (sh.venue_code, sh.session_id, sh.date_code, sh.movie,
             sh.format, sh.language)
        if k not in seen:
            seen.add(k)
            unique.append(sh)
    all_shows = unique

    # Deep link to each show's seat layout.
    for sh in all_shows:
        ec = sh.event_code or event_code
        if ec and sh.session_id:
            sh.url = (f"https://in.bookmyshow.com/movies/"
                      f"{region_code.lower()}/seat-layout/{ec}/"
                      f"{sh.venue_code}/{sh.session_id}/{sh.date_code}")

    if not all_shows:
        print("  ❌ No showtimes found.")
        sys.exit(0)

    if venue_code:
        if all_shows:
            movie_info["name"] = all_shows[0].venue_name
    else:
        # Cinema pages carry per-show language; movie pages only have it
        # at movie level, so use that for the language filter.
        for sh in all_shows:
            sh.language = sh.language or movie_info["language"]
    print(f"  🎬 {movie_info['name']}  {movie_info['language']}")

    # Apply filters
    filtered = filter_shows(
        all_shows,
        CONFIG["theatre"],
        CONFIG["time_period"],
        ",".join(date_list) if raw_dates else "",
        CONFIG["format"],
        CONFIG["language"],
        CONFIG["movie"],
        CONFIG["min_price"],
        CONFIG["max_price"],
    )
    print(f"  📊 {len(filtered)} showtime(s) after filters")

    # Build state & detect changes
    new_state = build_state(filtered, all_dates)
    new_state["config"] = config_fingerprint(event_code, venue_code)
    old_state = load_state()

    # State saved before fingerprinting existed has no "config"; we can't
    # tell what it was for, so it is treated as a mismatch (one-time reset).
    if old_state and old_state.get("config") != new_state["config"]:
        print("  ℹ️  Watch config changed since last run — "
              "resetting baseline, no alert this run.")
        old_state = {}

    carry_over_failed(old_state, new_state, failed_dates)

    changes = []
    if old_state:
        changes = detect_changes(old_state, new_state)

    if changes:
        print(f"\n  ⚡ {len(changes)} change(s) detected:")
        for c in changes:
            print(f"     {c}")
        if dry_run:
            print("  🧪 Dry run — would send email, skipping.")
        else:
            # send_email exits non-zero on failure, so state is only saved
            # once the alert has gone out; the next run will retry it.
            send_email(
                f"BMS Alert: {movie_info['name']} - {len(changes)} change(s)",
                changes, filtered, movie_info,
            )
    else:
        print("  ✅ No changes since last check.")

    if not dry_run:
        save_state(new_state)

    # Print current status
    print(f"\n  Current status ({len(filtered)} shows):")
    for s in filtered:
        cats = ", ".join(
            f"{c.name}=₹{c.price}({AVAIL_STATUS_MAP.get(c.status, ('?',''))[0]})"
            for c in s.categories
        )
        print(f"    {s.venue_name} — {show_label(s)} [{s.date_code}] — {cats}")

    print("\n  Done.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="BMS ticket checker")
    ap.add_argument("--dry-run", action="store_true",
                    help="fetch and diff, but send no email and save no state")
    main(dry_run=ap.parse_args().dry_run)