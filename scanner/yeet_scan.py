#!/usr/bin/env python3
"""
Yeet Seat v3 — Decoupled Trickle Collector + Seasonality-Free Dual-Baseline Curator.

Architecture:
- 500-city master catalog (baskets.json) with 150 active rotating cities (25/basket, rotating monthly)
  + 100% of user "My Goals" pinned daily in the priority lane.
- 1 to ~10 month horizon (days 30..305, respecting fli's 305-day cap and 61-day max per single HTTP call).
- Multi-user-ready Firestore schema keyed by (origin, dest, filter_sig):
    - routes/{ROUTE_KEY}: latest per-month curves & best dates (cache)
    - history/{ROUTE_KEY}: append-only month-bucketed daily history (months["YYYY-MM"])
    - meta/collector_state: adaptive HTTP 429 circuit breaker & telemetry
- Zero seed_usd guesses, zero padding:
    - Established month (>= 5 scans): dual baseline (month history median + live month median)
    - Early signal (< 5 scans): extreme within-month dip (>= 25% below that month's live median)
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fli.models import (
    Airline,
    Airport,
    DateSearchFilters,
    FlightSegment,
    MaxStops,
    PassengerInfo,
    SeatType,
    TripType,
)
from fli.search import SearchDates

ROOT_DIR = Path(__file__).resolve().parent.parent
BASKETS_PATH = ROOT_DIR / "scanner" / "baskets.json"
LOCAL_CACHE_DIR = ROOT_DIR / "scanner" / "local_cache"
LOCAL_PHOTO_CACHE_PATH = LOCAL_CACHE_DIR / "photos.json"
SAMPLE_DEALS_PATH = ROOT_DIR / "public" / "sample-deals.json"

OPINIONATED_AIRLINES = ["AF", "AS", "AA", "BA", "DL", "B6", "KL", "LH", "WN", "UA", "VS", "G4", "F9", "NK"]

STOPS_MAP = {
    "nonstop": MaxStops.NON_STOP,
    "one_stop": MaxStops.ONE_STOP_OR_FEWER,
    "any": MaxStops.ANY,
}

# Option 2: 150 active cities at a time (25 per basket x 6 baskets), rotating ~36 fresh cities/month
ACTIVE_PER_BASKET = 25
ROTATE_PER_BASKET_MONTHLY = 6

# fli SearchDates hard limits: 61 days per single HTTP request, 305 days max future horizon
MAX_WINDOW_DAYS = 60
MIN_LEAD_DAYS = 30
MAX_FUTURE_DAYS = 304

PHOTO_TITLE_OVERRIDES = {
    "aruba": ["Eagle Beach", "Oranjestad, Aruba"],
    "guanacaste": ["Guanacaste Province", "Tamarindo, Costa Rica"],
    "azores": ["São Miguel Island", "Ponta Delgada"],
    "banff / calgary": ["Banff National Park", "Calgary"],
    "bergen / fjords": ["Bryggen", "Bergen"],
    "zurich / alps": ["Zürich", "Swiss Alps"],
    "tallinn": ["Tallinn", "Toompea"],
    "helsinki": ["Helsinki", "Helsinki Cathedral"],
    "rovaniemi": ["Rovaniemi"],
    "tampere": ["Tampere"],
    "turku": ["Turku"],
}

BAD_IMAGE_TOKENS = (".svg", ".tif", ".tiff", "flag_of", "coat_of_arms", "emblem_of", "locator_map", "location_map")

MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def load_baskets() -> dict[str, Any]:
    with BASKETS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)["baskets"]


def build_filter_sig(max_stops: str = "one_stop", airlines: list[str] | None = None) -> str:
    stops = (max_stops or "one_stop").strip().lower()
    clean_air = sorted({a.strip().upper() for a in (airlines or []) if a and a.strip()})
    air_part = "-".join(clean_air) if clean_air else "ANY"
    return f"{stops}_{air_part}"


def build_route_key(origin: str, dest: str, filter_sig: str, trip_days: int | None = None, is_goal: bool = False) -> str:
    base = f"{origin.upper()}_{dest.upper()}_{filter_sig}"
    if is_goal and trip_days:
        return f"{base}_{int(trip_days)}d"
    return base


def build_google_flights_url(origin: str, dest: str, dep_date: str, ret_date: str) -> str:
    return (
        f"https://www.google.com/travel/flights?"
        f"q=Flights+from+{origin}+to+{dest}+on+{dep_date}+through+{ret_date}"
    )


def _is_usable_photo_url(url: str) -> bool:
    if not url:
        return False
    low = url.lower()
    return not any(tok in low for tok in BAD_IMAGE_TOKENS)


def _fetch_wiki_summary_image(title: str) -> str:
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
    req = urllib.request.Request(url, headers={"User-Agent": "YeetSeat/3.0 (travel-deals-pwa)"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        orig = (data.get("originalimage") or {}).get("source") or ""
        thumb = (data.get("thumbnail") or {}).get("source") or ""
        if _is_usable_photo_url(orig):
            return orig
        if _is_usable_photo_url(thumb):
            return thumb
    return ""


def fetch_wikipedia_photo(city: str, country: str, photo_cache: dict[str, str]) -> str:
    """Fetch a crisp editorial city photograph via Wikipedia REST API (untouched originalimage URLs)."""
    cache_key = f"{city}|{country}"
    cached = photo_cache.get(cache_key)
    if cached and _is_usable_photo_url(cached) and "/330px-" not in cached:
        return cached

    clean_city = city.split("/")[0].strip()
    overrides = PHOTO_TITLE_OVERRIDES.get(city.lower(), []) or PHOTO_TITLE_OVERRIDES.get(clean_city.lower(), [])
    candidates = [
        *overrides,
        f"{clean_city}, {country}" if country and country.lower() != clean_city.lower() else "",
        clean_city,
        f"{clean_city} skyline",
    ]

    for title in [c for c in candidates if c]:
        try:
            img = _fetch_wiki_summary_image(title)
            if img:
                photo_cache[cache_key] = img
                return img
        except Exception:
            continue

    try:
        q = urllib.parse.quote(f"{clean_city} {country}".strip())
        search_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}&srlimit=3&format=json"
        req = urllib.request.Request(search_url, headers={"User-Agent": "YeetSeat/3.0 (travel-deals-pwa)"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            sdata = json.loads(resp.read().decode("utf-8"))
            for hit in (sdata.get("query") or {}).get("search", []):
                try:
                    img = _fetch_wiki_summary_image(hit["title"])
                    if img:
                        photo_cache[cache_key] = img
                        return img
                except Exception:
                    continue
    except Exception:
        pass

    return ""


def resolve_goal_destinations(goal: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Use Gemini 3.5 Flash-Lite to extract trip_days and 5 validated IATA airports from a Yeet Goal."""
    existing = goal.get("resolved_destinations") or []
    existing_days = int(goal.get("trip_days") or 0)
    if existing and existing_days > 0:
        return existing, existing_days

    prompt_text = (goal.get("prompt") or "").strip()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not prompt_text or not api_key:
        return existing, existing_days or 6

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        sys_prompt = (
            "Return ONLY a JSON object with keys:\n"
            '- "trip_days": integer trip length extracted from the prompt (e.g. "3 weeks" -> 21, "10 days" -> 10, "long weekend" -> 4; default 6 if not mentioned).\n'
            '- "destinations": array of 5 real international or domestic travel destinations matching the vibe, each with keys: code (3-letter IATA airport code), city, country.\n'
            f"User goal: {prompt_text}\n"
            "Output valid JSON only, no markdown fences."
        )
        resp = client.models.generate_content(model=model_name, contents=sys_prompt)
        raw = (resp.text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            items = parsed
            trip_days = existing_days or 6
        else:
            items = parsed.get("destinations") or []
            trip_days = max(2, min(45, int(parsed.get("trip_days") or existing_days or 6)))

        cleaned = []
        seen = set()
        for it in items:
            code = str(it.get("code", "")).strip().upper()
            if len(code) == 3 and code not in seen and hasattr(Airport, code):
                seen.add(code)
                cleaned.append(
                    {
                        "code": code,
                        "city": str(it.get("city", code)),
                        "country": str(it.get("country", "")),
                    }
                )
            if len(cleaned) == 5:
                break
        return (cleaned or existing), trip_days
    except Exception as exc:
        print(f"  [warn] Could not resolve goal '{prompt_text}': {exc}", file=sys.stderr)
        return existing, existing_days or 6


def get_horizon_windows(trip_days: int, today: date | None = None) -> list[tuple[str, date, date]]:
    """Return 5 single-request (<=61d) windows covering 1 month to ~10 months out (days 30..304)."""
    today = today or date.today()
    max_dep = today + timedelta(days=MAX_FUTURE_DAYS - max(trip_days, 1))
    specs = [
        ("W0", 30, 90),
        ("W1", 91, 151),
        ("W2", 152, 212),
        ("W3", 213, 273),
        ("W4", 245, 304),
    ]
    windows: list[tuple[str, date, date]] = []
    for wid, s_off, e_off in specs:
        s = today + timedelta(days=s_off)
        e = min(today + timedelta(days=e_off), max_dep)
        if e - s >= timedelta(days=10):
            if (e - s).days > MAX_WINDOW_DAYS:
                e = s + timedelta(days=MAX_WINDOW_DAYS)
            windows.append((wid, s, e))
    return windows


def get_goal_month_windows(months: list[int] | None, trip_days: int, today: date | None = None) -> list[tuple[str, date, date]]:
    """Group all upcoming target months within Google Flights' 305-day horizon into <=61d single-request windows."""
    today = today or date.today()
    if not months:
        return get_horizon_windows(trip_days, today)

    min_dep = today + timedelta(days=MIN_LEAD_DAYS)
    max_dep = today + timedelta(days=MAX_FUTURE_DAYS - max(trip_days, 1))
    target_set = {int(m) for m in months if 1 <= int(m) <= 12}

    # Find all upcoming (year, month) spans overlapping [min_dep, max_dep]
    matching_months: list[tuple[int, int]] = []
    for offset in range(0, 12):
        y = today.year + (today.month - 1 + offset) // 12
        m = ((today.month - 1 + offset) % 12) + 1
        if m not in target_set:
            continue
        m_start = date(y, m, 1)
        next_y = y + (1 if m == 12 else 0)
        next_m = 1 if m == 12 else m + 1
        m_end = date(next_y, next_m, 1) - timedelta(days=1)
        if m_end >= min_dep and m_start <= max_dep:
            matching_months.append((y, m))

    if not matching_months:
        return get_horizon_windows(trip_days, today)

    # Group pairs of consecutive months into <=61-day windows
    windows: list[tuple[str, date, date]] = []
    i = 0
    while i < len(matching_months):
        y1, m1 = matching_months[i]
        s = max(date(y1, m1, 1), min_dep)
        # Check if next month is consecutive and fits inside 61 days
        y2, m2 = y1, m1
        if i + 1 < len(matching_months):
            ny, nm = matching_months[i + 1]
            if (ny * 12 + nm) == (y1 * 12 + m1 + 1):
                y2, m2 = ny, nm
                i += 1
        end_y = y2 + (1 if m2 == 12 else 0)
        end_m = 1 if m2 == 12 else m2 + 1
        e = min(date(end_y, end_m, 1) - timedelta(days=1), max_dep)
        if (e - s).days > MAX_WINDOW_DAYS:
            e = s + timedelta(days=MAX_WINDOW_DAYS)
        if e >= s + timedelta(days=5):
            wid = f"G_{y1}{m1:02d}" if (y1, m1) == (y2, m2) else f"G_{y1}{m1:02d}_{m2:02d}"
            windows.append((wid, s, e))
        i += 1

    return windows or get_horizon_windows(trip_days, today)


def get_active_basket_destinations(baskets: dict[str, Any], today: date | None = None) -> list[dict[str, Any]]:
    """Select 150 active destinations (25 per basket) rotating ~6 fresh cities/basket each month."""
    today = today or date.today()
    month_idx = today.year * 12 + today.month
    active: list[dict[str, Any]] = []
    for bkey, bmeta in baskets.items():
        dests = bmeta.get("destinations") or []
        if not dests:
            continue
        n = len(dests)
        cap = min(ACTIVE_PER_BASKET, n)
        offset = (month_idx * ROTATE_PER_BASKET_MONTHLY) % n
        picked = [dests[(offset + i) % n] for i in range(cap)]
        for d in picked:
            active.append(
                {
                    "basket": bkey,
                    "basket_label": bmeta["label"],
                    "trip_days": bmeta["trip_days"],
                    "code": d["code"],
                    "city": d["city"],
                    "country": d["country"],
                }
            )
    return active


def scan_single_window(
    origin: str,
    dest: str,
    start: date,
    end: date,
    trip_days: int = 6,
    max_stops_key: str = "one_stop",
    airlines: list[str] | None = None,
) -> dict[str, Any]:
    """Query a single <=61-day Google Flights window and bucket daily prices by departure month (YYYY-MM)."""
    try:
        orig_enum = Airport[origin.upper()]
        dest_enum = Airport[dest.upper()]
    except KeyError:
        return {"status": "invalid"}

    if (end - start).days > MAX_WINDOW_DAYS:
        end = start + timedelta(days=MAX_WINDOW_DAYS)

    sample_ret = start + timedelta(days=trip_days)
    stops_enum = STOPS_MAP.get(max_stops_key, MaxStops.ONE_STOP_OR_FEWER)

    airline_enums = None
    if airlines:
        parsed = [Airline[a.strip().upper()] for a in airlines if hasattr(Airline, a.strip().upper())]
        if parsed:
            airline_enums = parsed

    filters = DateSearchFilters(
        trip_type=TripType.ROUND_TRIP,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[orig_enum, 0]],
                arrival_airport=[[dest_enum, 0]],
                travel_date=start.isoformat(),
            ),
            FlightSegment(
                departure_airport=[[dest_enum, 0]],
                arrival_airport=[[orig_enum, 0]],
                travel_date=sample_ret.isoformat(),
            ),
        ],
        stops=stops_enum,
        seat_type=SeatType.ECONOMY,
        airlines=airline_enums,
        from_date=start.isoformat(),
        to_date=end.isoformat(),
        duration=trip_days,
    )

    try:
        results = SearchDates().search(filters)
    except Exception as exc:
        msg = str(exc)
        print(f"  [warn] fli error for {origin}->{dest} ({start}..{end}): {msg}", file=sys.stderr)
        if "429" in msg or "rate" in msg.lower():
            return {"status": "rate_limited", "error": msg}
        return {"status": "error", "error": msg}

    valid = [r for r in (results or []) if getattr(r, "price", None) and r.price > 0]
    if not valid:
        return {"status": "empty"}

    valid_sorted = sorted(valid, key=lambda r: r.date[0])

    # Group daily prices by departure month YYYY-MM so seasonality is never conflated
    by_month: dict[str, list[Any]] = {}
    for r in valid_sorted:
        ym = r.date[0].strftime("%Y-%m")
        by_month.setdefault(ym, []).append(r)

    months_data: dict[str, dict[str, Any]] = {}
    for ym, rows in by_month.items():
        if len(rows) < 5:
            continue
        prices = [round(float(r.price)) for r in rows]
        best_idx, best_row = min(enumerate(rows), key=lambda pair: pair[1].price)
        dep_str = best_row.date[0].strftime("%Y-%m-%d")
        ret_str = best_row.date[1].strftime("%Y-%m-%d")
        sorted_p = sorted(prices)
        p25 = sorted_p[max(0, int(len(sorted_p) * 0.25) - 1)]
        months_data[ym] = {
            "depart_month": ym,
            "min_price": round(float(best_row.price)),
            "month_median": round(statistics.median(prices)),
            "month_p25": p25,
            "month_high": max(prices),
            "depart_date": dep_str,
            "return_date": ret_str,
            "calendar_prices": prices,
            "best_calendar_idx": best_idx,
            "google_flights_url": build_google_flights_url(origin, dest, dep_str, ret_str),
            "currency": getattr(best_row, "currency", "USD") or "USD",
        }

    if not months_data:
        return {"status": "empty"}

    return {
        "status": "ok",
        "stops_label": "Nonstop" if max_stops_key == "nonstop" else ("≤ 1 stop" if max_stops_key == "one_stop" else "Any stops"),
        "months": months_data,
    }


def score_month_deal(month_obs: dict[str, Any], month_history: list[dict[str, Any]]) -> dict[str, Any]:
    """Seasonality-free dual-baseline scoring using ONLY real collected data (zero seed_usd)."""
    price = int(month_obs["min_price"])
    window_median = int(month_obs["month_median"])
    window_high = max(int(month_obs.get("month_high") or window_median), price + 50)
    ym = month_obs.get("depart_month", "")
    m_num = int(ym.split("-")[1]) if "-" in ym else 0
    m_name = MONTH_ABBR[m_num] if 1 <= m_num <= 12 else ym

    history_prices = [int(e["min_price"]) for e in (month_history or []) if e.get("min_price")]
    scan_count = len(history_prices)
    window_pct_off = round(((window_median - price) / window_median) * 100) if window_median > 0 else 0

    if scan_count >= 5:
        history_median = round(statistics.median(history_prices))
        history_pct_off = round(((history_median - price) / history_median) * 100) if history_median > 0 else 0
        hist_low = min(history_prices)
        is_all_time_low = price <= hist_low
        # Dual-baseline check: must beat month history AND not be above live month median
        if price <= window_median and (history_pct_off >= 25 or (is_all_time_low and history_pct_off >= 15)):
            verdict = "CERTIFIED YEET"
            tier = "certified"
        elif price <= window_median and history_pct_off >= 15:
            verdict = "SOLID YEET"
            tier = "solid"
        else:
            verdict = "ON THE RADAR"
            tier = "meh"

        baseline = history_median
        pct_off = history_pct_off
        savings_usd = max(0, baseline - price)
        confidence_label = f"{scan_count} SCANS · {m_name.upper()}"
        baseline_source = "month_history"
    else:
        # Early signal: NO seed_usd — only qualifies on an extreme within-month dip (>=25% below that month's live median)
        is_all_time_low = False
        if window_pct_off >= 25:
            verdict = "EARLY SIGNAL"
            tier = "early"
        else:
            verdict = "ON THE RADAR"
            tier = "meh"

        baseline = window_median
        pct_off = window_pct_off
        savings_usd = max(0, baseline - price)
        confidence_label = f"EARLY SIGNAL · {scan_count}/5 {m_name.upper()}"
        baseline_source = "within_month_median"

    range_high = max(baseline, window_high, price + 50)
    return {
        "baseline": baseline,
        "baseline_source": baseline_source,
        "window_median": window_median,
        "window_pct_off": window_pct_off,
        "savings_usd": savings_usd,
        "pct_off": pct_off,
        "range_high": range_high,
        "all_time_low": is_all_time_low,
        "scan_count": scan_count,
        "confidence_label": confidence_label,
        "verdict": verdict,
        "tier": tier,
    }


THEME_ANGLES = {
    "Eat & Yeet": "Spotlight 1-2 specific iconic local dishes, street food markets, or dining neighborhoods in this city.",
    "Pure Yeet": "Spotlight what makes this unexpected wildcard destination feel like a thrilling off-the-beaten-path discovery.",
    "Quick Yeet": "Spotlight how effortlessly this city fits a punchy 3-4 day long weekend without burning PTO.",
    "Beach Yeet": "Spotlight the coastline, water, warm weather, and shoulder-season beach vibe around these dates.",
    "Peak Yeet": "Spotlight the dramatic landscapes, mountains, fjords, or outdoor adventures right outside this gateway.",
    "Cheap Seat": "Spotlight how absurdly cheap this international round-trip fare is and what you can do with the money you saved.",
}


def generate_gemini_pitch(
    origin: str,
    city: str,
    country: str,
    price: int,
    pct_off: int,
    depart_date: str,
    basket_label: str,
    goal_prompt: str = "",
) -> str:
    """Use Gemini 3.5 Flash-Lite to write a crisp, theme-aware 2-sentence editorial pitch."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return (
            f"${price} round-trip from {origin} to {city} ({depart_date})—"
            f"{pct_off}% below typical for that month. Pack light and go."
        )

    angle = (
        f"Directly connect the pitch to the traveler's personal goal: '{goal_prompt}'."
        if goal_prompt
        else THEME_ANGLES.get(
            basket_label,
            f"Directly connect the pitch to the '{basket_label}' vibe and what makes {city} shine in {depart_date[:7]}.",
        )
    )

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        prompt = (
            "You write crisp, magazine-editorial 2-sentence travel notes for 'Yeet Seat' "
            "(think Monocle magazine meets Spotify Discover Weekly). No emojis, no exclamation-mark spam, no clichés.\n"
            f"Route: {origin} to {city}, {country}\n"
            f"Round-trip fare: ${price} ({pct_off}% below typical for this departure month)\n"
            f"Departure: {depart_date}\n"
            f"Theme tag: {basket_label}\n"
            f"Theme requirement: {angle}\n"
            "Write exactly 2 grounded, evocative sentences that do justice to the Theme tag and make the fare feel unmissable."
        )
        resp = client.models.generate_content(model=model_name, contents=prompt)
        text = (resp.text or "").strip()
        if text:
            return text
    except Exception as exc:
        print(f"  [warn] Gemini pitch fallback for {city}: {exc}", file=sys.stderr)

    return (
        f"${price} round-trip from {origin} to {city} in {depart_date[:7]}—"
        f"{pct_off}% below typical for that month. Hard to argue with math like that."
    )


def init_firestore():
    import firebase_admin
    from firebase_admin import credentials, firestore

    if not firebase_admin._apps:
        sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
        if sa_json:
            cred = credentials.Certificate(json.loads(sa_json))
            firebase_admin.initialize_app(cred)
        else:
            firebase_admin.initialize_app()
    return firestore.client()


def run_collector_batch(db: Any, baskets: dict[str, Any], batch_size: int = 6) -> dict[str, Any]:
    """
    Hourly / 30-min trickle collector:
    - Respects adaptive HTTP 429 cooldown in meta/collector_state
    - Resolves any unresolved user Goals (with trip_days + 5 IATA airports)
    - Scans `batch_size` least-recently-scanned (route, window) tasks (Goals pinned in priority lane)
    - Appends month-bucketed observations to history/{ROUTE_KEY} and updates routes/{ROUTE_KEY}
    """
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    today_str = date.today().isoformat()

    state_ref = db.collection("meta").document("collector_state")
    state_snap = state_ref.get()
    cstate = state_snap.to_dict() if state_snap.exists else {}
    cooldown_until = cstate.get("cooldown_until")
    if cooldown_until:
        try:
            cd_dt = datetime.fromisoformat(cooldown_until)
            if now < cd_dt:
                print(f"[Collector] In 429 cooldown until {cooldown_until}; skipping batch.")
                return {"scanned": 0, "rate_limited": False, "skipped_cooldown": True}
        except Exception:
            pass

    # Load users (multi-user ready) and deduplicate hub + filter_sig combinations
    user_docs = list(db.collection("users").stream())
    if not user_docs:
        users_list = [(None, {"hub": "ATL", "max_stops": "one_stop", "airlines": [], "goals": []})]
    else:
        users_list = [(u.reference, u.to_dict() or {}) for u in user_docs]

    # 1. Resolve any unresolved Goals via Gemini and persist back to user doc
    for uref, udata in users_list:
        goals = udata.get("goals") or []
        changed = False
        for g in goals[:5]:
            if not g.get("resolved_destinations") or not g.get("trip_days"):
                resolved, t_days = resolve_goal_destinations(g)
                if resolved:
                    g["resolved_destinations"] = resolved
                    g["trip_days"] = t_days
                    changed = True
        if changed and uref is not None:
            uref.update({"goals": goals})

    # 2. Build deduplicated task list: Priority 1 = Pinned Goals, Priority 2 = 150 Active Basket Cities
    goal_tasks: list[dict[str, Any]] = []
    basket_tasks: list[dict[str, Any]] = []
    seen_task_ids: set[str] = set()
    hub_filters: dict[tuple[str, str], tuple[str, list[str]]] = {}

    for _, udata in users_list:
        hub = (udata.get("hub") or "ATL").strip().upper()
        max_stops = udata.get("max_stops") or "one_stop"
        airlines = udata.get("airlines") or []
        fsig = build_filter_sig(max_stops, airlines)
        hub_filters[(hub, fsig)] = (max_stops, airlines)

        for g in (udata.get("goals") or [])[:5]:
            t_days = int(g.get("trip_days") or 6)
            g_windows = get_goal_month_windows(g.get("months") or [], t_days)
            for d in g.get("resolved_destinations") or []:
                if d["code"] == hub:
                    continue
                rkey = build_route_key(hub, d["code"], fsig, trip_days=t_days, is_goal=True)
                for wid, s_dt, e_dt in g_windows:
                    tid = f"{rkey}__{wid}"
                    if tid in seen_task_ids:
                        continue
                    seen_task_ids.add(tid)
                    goal_tasks.append(
                        {
                            "task_id": tid,
                            "route_key": rkey,
                            "window_id": wid,
                            "start": s_dt,
                            "end": e_dt,
                            "origin": hub,
                            "dest": d["code"],
                            "city": d["city"],
                            "country": d["country"],
                            "trip_days": t_days,
                            "max_stops": max_stops,
                            "airlines": airlines,
                            "filter_sig": fsig,
                            "basket": "goal",
                            "basket_label": f"Goal · {(g.get('prompt') or '')[:28]}",
                            "goal_id": g.get("id"),
                            "goal_prompt": g.get("prompt") or "",
                            "priority": 0,
                        }
                    )

    active_dests = get_active_basket_destinations(baskets)
    for (hub, fsig), (max_stops, airlines) in hub_filters.items():
        for d in active_dests:
            if d["code"] == hub:
                continue
            rkey = build_route_key(hub, d["code"], fsig)
            for wid, s_dt, e_dt in get_horizon_windows(d["trip_days"]):
                tid = f"{rkey}__{wid}"
                if tid in seen_task_ids:
                    continue
                seen_task_ids.add(tid)
                basket_tasks.append(
                    {
                        "task_id": tid,
                        "route_key": rkey,
                        "window_id": wid,
                        "start": s_dt,
                        "end": e_dt,
                        "origin": hub,
                        "dest": d["code"],
                        "city": d["city"],
                        "country": d["country"],
                        "trip_days": d["trip_days"],
                        "max_stops": max_stops,
                        "airlines": airlines,
                        "filter_sig": fsig,
                        "basket": d["basket"],
                        "basket_label": d["basket_label"],
                        "goal_id": None,
                        "goal_prompt": "",
                        "priority": 1,
                    }
                )

    # 3. Read existing window scan timestamps from routes/ to pick least-recently-scanned
    window_ts: dict[str, str] = {}
    existing_photos: dict[str, str] = {}
    for rdoc in db.collection("routes").stream():
        rd = rdoc.to_dict() or {}
        if rd.get("photo_url"):
            existing_photos[f"{rd.get('city')}|{rd.get('country')}"] = rd["photo_url"]
        for wid, ts in (rd.get("window_scanned_at") or {}).items():
            window_ts[f"{rdoc.id}__{wid}"] = ts

    # Goals stale > 20h jump straight to front of queue
    stale_goal_cutoff = (now - timedelta(hours=20)).isoformat()
    due_goals = [t for t in goal_tasks if window_ts.get(t["task_id"], "") < stale_goal_cutoff]
    due_goals.sort(key=lambda t: window_ts.get(t["task_id"], ""))
    basket_tasks.sort(key=lambda t: window_ts.get(t["task_id"], ""))

    selected = (due_goals + basket_tasks)[:batch_size]
    if not selected:
        return {"scanned": 0, "rate_limited": False}

    print(f"[Collector] Scanning {len(selected)} route-windows (due goals: {len(due_goals)}, active basket tasks: {len(basket_tasks)})...")

    scanned_ok = 0
    rate_limited = False

    for idx, t in enumerate(selected, 1):
        res = scan_single_window(
            origin=t["origin"],
            dest=t["dest"],
            start=t["start"],
            end=t["end"],
            trip_days=t["trip_days"],
            max_stops_key=t["max_stops"],
            airlines=t["airlines"],
        )

        if res["status"] == "rate_limited":
            rate_limited = True
            consec = int(cstate.get("consecutive_429s") or 0) + 1
            backoff_mins = min(240, 30 * (2 ** (consec - 1)))
            cd_until = (now + timedelta(minutes=backoff_mins)).isoformat()
            state_ref.set(
                {
                    "consecutive_429s": consec,
                    "cooldown_until": cd_until,
                    "total_ok": int(cstate.get("total_ok") or 0) + scanned_ok,
                    "total_429": int(cstate.get("total_429") or 0) + 1,
                    "last_run_at": now_iso,
                }
            )
            print(f"  [Circuit Breaker] HTTP 429 on {t['origin']}->{t['dest']}; cooling down {backoff_mins}m until {cd_until}.")
            break

        route_ref = db.collection("routes").document(t["route_key"])
        route_snap = route_ref.get()
        route_doc = route_snap.to_dict() if route_snap.exists else {}
        win_scanned = route_doc.get("window_scanned_at") or {}
        win_scanned[t["window_id"]] = now_iso

        if res["status"] == "ok":
            photo_url = route_doc.get("photo_url") or fetch_wikipedia_photo(t["city"], t["country"], existing_photos)
            months_cache = route_doc.get("months") or {}
            hist_ref = db.collection("history").document(t["route_key"])
            hist_snap = hist_ref.get()
            hist_doc = hist_snap.to_dict() if hist_snap.exists else {}
            hist_months = hist_doc.get("months") or {}

            for ym, mobs in res["months"].items():
                mobs["scanned_at"] = now_iso
                months_cache[ym] = mobs

                # Append-only daily observation per departure month YYYY-MM (rolling 90 scans/month)
                m_entries = hist_months.get(ym) or []
                new_obs = {
                    "date": today_str,
                    "min_price": mobs["min_price"],
                    "month_median": mobs["month_median"],
                    "month_p25": mobs["month_p25"],
                    "month_high": mobs["month_high"],
                }
                if m_entries and m_entries[-1].get("date") == today_str:
                    if mobs["min_price"] < m_entries[-1]["min_price"]:
                        m_entries[-1] = new_obs
                else:
                    m_entries.append(new_obs)
                hist_months[ym] = m_entries[-90:]

            # Prune departed months older than today + 20 days from latest cache
            cutoff_ym = (date.today() + timedelta(days=20)).strftime("%Y-%m")
            months_cache = {k: v for k, v in months_cache.items() if k >= cutoff_ym}

            route_ref.set(
                {
                    "origin": t["origin"],
                    "destination": t["dest"],
                    "city": t["city"],
                    "country": t["country"],
                    "filter_sig": t["filter_sig"],
                    "trip_days": t["trip_days"],
                    "stops_label": res["stops_label"],
                    "basket": t["basket"],
                    "basket_label": t["basket_label"],
                    "goal_id": t["goal_id"],
                    "goal_prompt": t["goal_prompt"],
                    "photo_url": photo_url,
                    "months": months_cache,
                    "window_scanned_at": win_scanned,
                    "last_scanned_at": now_iso,
                }
            )
            hist_ref.set(
                {
                    "origin": t["origin"],
                    "destination": t["dest"],
                    "filter_sig": t["filter_sig"],
                    "trip_days": t["trip_days"],
                    "updated_at": now_iso,
                    "months": hist_months,
                }
            )
            scanned_ok += 1
            best_m = min(res["months"].values(), key=lambda x: x["min_price"])
            print(
                f"  [{idx}/{len(selected)}] OK {t['origin']}->{t['dest']} ({t['city']}) [{t['window_id']}]: "
                f"${best_m['min_price']} vs {best_m['depart_month']} median ${best_m['month_median']}"
            )
        else:
            # Mark window timestamp so empty/invalid windows don't block the queue forever
            route_ref.set({"window_scanned_at": win_scanned, "last_scanned_at": now_iso}, merge=True)

        if idx < len(selected):
            time.sleep(random.uniform(6.0, 10.0))

    if not rate_limited:
        state_ref.set(
            {
                "consecutive_429s": 0,
                "cooldown_until": None,
                "total_ok": int(cstate.get("total_ok") or 0) + scanned_ok,
                "total_429": int(cstate.get("total_429") or 0),
                "last_run_at": now_iso,
            }
        )

    return {"scanned": scanned_ok, "rate_limited": rate_limited}


def curate_drop_from_firestore(
    db: Any,
    hub: str,
    max_stops: str = "one_stop",
    airlines: list[str] | None = None,
    use_gemini: bool = True,
) -> dict[str, Any]:
    """
    Mon & Thu Curator (ZERO Google Flights scraping — reads Firestore only):
    - Evaluates all collected routes/{ROUTE_KEY} + month-bucketed history/{ROUTE_KEY}
    - Applies strict seasonality-free dual-baseline scoring (zero seed_usd, zero padding)
    - Enforces basket diversity & anti-repeat cooldown across the 500-city catalog
    """
    hub = hub.upper()
    fsig = build_filter_sig(max_stops, airlines)
    now_iso = datetime.now(timezone.utc).isoformat()
    min_dep_str = (date.today() + timedelta(days=MIN_LEAD_DAYS)).isoformat()

    prev_snap = db.collection("snapshots").document(hub).get()
    prev_data = prev_snap.to_dict() if prev_snap.exists else {}
    recently_dropped = set(prev_data.get("drop_ids") or [])
    existing_pitches = {
        d["id"]: d.get("pitch")
        for d in (prev_data.get("deals") or [])
        if d.get("id") and d.get("pitch") and "Typical baseline is ~$" not in d["pitch"]
    }

    # Fetch all collected routes for this (hub, filter_sig)
    route_docs = list(
        db.collection("routes")
        .where("origin", "==", hub)
        .where("filter_sig", "==", fsig)
        .stream()
    )

    if not route_docs:
        print(f"[Drop Curator] No collected routes in Firestore for {hub} ({fsig}); preserving previous snapshot.")
        return {"snapshot": prev_data, "drop_deals": [], "goal_deals": []}

    crate_deals: list[dict[str, Any]] = []

    for rdoc in route_docs:
        r = rdoc.to_dict() or {}
        months_map = r.get("months") or {}
        if not months_map:
            continue

        hist_snap = db.collection("history").document(rdoc.id).get()
        hist_months = (hist_snap.to_dict() or {}).get("months", {}) if hist_snap.exists else {}

        best_candidate = None
        for ym, mobs in months_map.items():
            if (mobs.get("depart_date") or "") < min_dep_str:
                continue
            m_hist = hist_months.get(ym) or []
            scoring = score_month_deal(mobs, m_hist)
            rank_key = (
                2 if scoring["tier"] == "certified" else (1 if scoring["tier"] in ("solid", "early") else 0),
                scoring["pct_off"],
                -int(mobs["min_price"]),
            )
            if best_candidate is None or rank_key > best_candidate[0]:
                best_candidate = (rank_key, ym, mobs, m_hist, scoring)

        if not best_candidate:
            continue

        _, ym, mobs, m_hist, scoring = best_candidate
        hist_prices = [int(e["min_price"]) for e in m_hist if e.get("min_price")]
        cal_prices = mobs.get("calendar_prices") or []
        m_num = int(ym.split("-")[1]) if "-" in ym else 0
        m_name = MONTH_ABBR[m_num] if 1 <= m_num <= 12 else ym

        if len(hist_prices) >= 5:
            sparkline = hist_prices[-30:]
            sparkline_highlight_idx = len(sparkline) - 1
            sparkline_label = f"{len(sparkline)} scans for {m_name} · latest marked"
        elif len(cal_prices) >= 3:
            sparkline = cal_prices
            sparkline_highlight_idx = mobs.get("best_calendar_idx", 0)
            sparkline_label = f"{m_name} daily fares · lowest marked"
        else:
            sparkline = []
            sparkline_highlight_idx = None
            sparkline_label = ""

        deal_id = rdoc.id
        pitch = existing_pitches.get(deal_id) or (
            f"${mobs['min_price']} round-trip from {hub} to {r['city']} ({mobs['depart_date']}). "
            f"{m_name} typical is ~${scoring['baseline']}."
        )

        crate_deals.append(
            {
                "id": deal_id,
                "origin": hub,
                "destination": r["destination"],
                "city": r["city"],
                "country": r["country"],
                "basket": r.get("basket", "pure_yeet"),
                "basket_label": r.get("basket_label", "Pure Yeet"),
                "goal_id": r.get("goal_id"),
                "goal_prompt": r.get("goal_prompt", ""),
                "photo_url": r.get("photo_url", ""),
                "price": int(mobs["min_price"]),
                "currency": mobs.get("currency", "USD"),
                "depart_date": mobs["depart_date"],
                "return_date": mobs["return_date"],
                "depart_month": ym,
                "trip_days": int(r.get("trip_days") or 6),
                "stops_label": r.get("stops_label", "≤ 1 stop"),
                "google_flights_url": mobs["google_flights_url"],
                "baseline": scoring["baseline"],
                "baseline_source": scoring["baseline_source"],
                "savings_usd": scoring["savings_usd"],
                "range_high": scoring["range_high"],
                "pct_off": scoring["pct_off"],
                "all_time_low": scoring["all_time_low"],
                "scan_count": scoring["scan_count"],
                "confidence_label": scoring["confidence_label"],
                "verdict": scoring["verdict"],
                "tier": scoring["tier"],
                "sparkline": sparkline,
                "sparkline_highlight_idx": sparkline_highlight_idx,
                "sparkline_label": sparkline_label,
                "pitch": pitch,
                "scanned_at": mobs.get("scanned_at", now_iso),
            }
        )

    # Sort all Crate deals by statistical strength
    tier_rank = {"certified": 3, "solid": 2, "early": 1, "meh": 0}
    crate_deals.sort(key=lambda d: (-tier_rank.get(d["tier"], 0), -d["pct_off"], d["price"]))

    # Strict zero-padding filter for This Drop: only statistically qualifying deals
    qualifying = [d for d in crate_deals if d["tier"] in ("certified", "solid", "early")]

    # Apply anti-repeat cooldown (unless all-time low) + basket diversity (max 2 per basket, Goals first)
    def sort_for_drop(d: dict[str, Any]) -> tuple:
        repeat_penalty = 1 if (d["id"] in recently_dropped and not d["all_time_low"]) else 0
        return (repeat_penalty, -tier_rank.get(d["tier"], 0), -d["pct_off"], d["price"])

    goal_qualifying = sorted([d for d in qualifying if d["basket"] == "goal"], key=sort_for_drop)
    basket_qualifying = sorted([d for d in qualifying if d["basket"] != "goal"], key=sort_for_drop)

    selected_drop: list[dict[str, Any]] = []
    basket_counts: dict[str, int] = {}

    for d in goal_qualifying[:2]:
        selected_drop.append(d)

    for d in basket_qualifying:
        if len(selected_drop) >= 6:
            break
        b = d["basket"]
        if basket_counts.get(b, 0) >= 2:
            continue
        basket_counts[b] = basket_counts.get(b, 0) + 1
        selected_drop.append(d)

    # Generate fresh Gemini editorial pitches for selected Drop deals
    if use_gemini and os.environ.get("GEMINI_API_KEY", "").strip():
        for d in selected_drop:
            d["pitch"] = generate_gemini_pitch(
                hub,
                d["city"],
                d["country"],
                d["price"],
                d["pct_off"],
                d["depart_date"],
                d["basket_label"],
                goal_prompt=d.get("goal_prompt", ""),
            )

    drop_ids = [d["id"] for d in selected_drop]
    snapshot = {
        "hub": hub,
        "filter_sig": fsig,
        "updated_at": now_iso,
        "routes_tracked": len(crate_deals),
        "deals_count": len(qualifying),
        "drop_ids": drop_ids,
        "deals": qualifying[:100],
    }

    if crate_deals:
        db.collection("snapshots").document(hub).set(snapshot)
        print(f"[Drop Curator] Wrote snapshots/{hub} ({len(crate_deals)} tracked, {len(qualifying)} qualifying deals, {len(drop_ids)} in Drop).")

    return {
        "snapshot": snapshot,
        "drop_deals": selected_drop,
        "goal_deals": goal_qualifying,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Yeet Seat v3 CLI (collector or drop curator)")
    parser.add_argument("--mode", choices=["collect", "drop"], default="collect")
    parser.add_argument("--hub", default="ATL")
    parser.add_argument("--batch-size", type=int, default=6)
    parser.add_argument("--no-gemini", action="store_true")
    args = parser.parse_args()

    baskets = load_baskets()
    db = init_firestore()

    if args.mode == "collect":
        out = run_collector_batch(db, baskets, batch_size=args.batch_size)
        print(f"[Collector] Done: {out}")
    else:
        out = curate_drop_from_firestore(db, args.hub, use_gemini=not args.no_gemini)
        print(f"[Drop Curator] Done: {len(out['drop_deals'])} drop deals, {len(out['goal_deals'])} goal deals.")


if __name__ == "__main__":
    main()
