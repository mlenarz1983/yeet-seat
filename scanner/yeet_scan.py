#!/usr/bin/env python3
"""
Yeet Seat v4 — Hybrid Travelpayouts Discovery Collector + GitHub Actions Goals Collector.

Architecture:
- Discovery (all 500 curated themed cities active daily):
    Travelpayouts / Aviasales Data API (`v3/prices_for_dates`) inside Firebase Cloud Function
    `yeet_seat_collector` (runs every 6h, max_instances=1, zero scraping, 12-month horizon).
- Pinned My Goals (e.g. 21-day Finland/Estonia sauna tour):
    Dedicated daily GitHub Actions workflow using `fli` (~10 requests/day strictly for Goals),
    writing directly to the same Firestore `routes/` + `history/` collections.
- Global Settings:
    Excludes Ultra-Low-Cost carriers (G4 Allegiant, F9 Frontier, NK Spirit) by default when
    no specific airlines are selected; filters strictly when airlines are selected.
- Seasonality-Free Dual-Baseline Scoring (zero seed_usd, zero padding):
    - Established month (>= 5 daily scans): beats month history median (>= 15% off) AND <= live month median.
    - Early signal (< 5 daily scans): >= 5 distinct dates in that month AND >= 20% below that month's live median.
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

ROOT_DIR = Path(__file__).resolve().parent.parent
BASKETS_PATH = ROOT_DIR / "scanner" / "baskets.json"
SAMPLE_DEALS_PATH = ROOT_DIR / "public" / "sample-deals.json"

BUDGET_AIRLINES = {"G4", "F9", "NK"}

AIRLINE_NAMES = {
    "AF": "Air France",
    "AS": "Alaska",
    "AA": "American",
    "BA": "British Airways",
    "DL": "Delta",
    "B6": "JetBlue",
    "KL": "KLM",
    "LH": "Lufthansa",
    "WN": "Southwest",
    "UA": "United",
    "VS": "Virgin Atlantic",
    "G4": "Allegiant",
    "F9": "Frontier",
    "NK": "Spirit",
    "IB": "Iberia",
    "TP": "TAP Portugal",
    "SK": "SAS",
    "AY": "Finnair",
    "LX": "SWISS",
    "OS": "Austrian",
    "AZ": "ITA Airways",
    "TK": "Turkish",
    "QR": "Qatar",
    "EK": "Emirates",
    "EY": "Etihad",
    "SQ": "Singapore",
    "NH": "ANA",
    "JL": "Japan Airlines",
    "KE": "Korean Air",
    "AC": "Air Canada",
    "AM": "Aeromexico",
    "AV": "Avianca",
    "CM": "Copa",
    "LA": "LATAM",
    "FI": "Icelandair",
    "EI": "Aer Lingus",
    "WS": "WestJet",
    "PD": "Porter",
}

# Travelpayouts often returns metro city codes for multi-airport cities
CITY_TO_AIRPORT = {
    "TYO": "NRT",
    "LON": "LHR",
    "PAR": "CDG",
    "ROM": "FCO",
    "NYC": "JFK",
    "CHI": "ORD",
    "MIL": "MXP",
    "STO": "ARN",
    "BJS": "PEK",
    "SEL": "ICN",
    "SAO": "GRU",
    "RIO": "GIG",
    "BUE": "EZE",
    "WAS": "DCA",
    "YTO": "YYZ",
    "YMQ": "YUL",
    "OSA": "KIX",
    "SPK": "CTS",
    "BUH": "OTP",
    "CAS": "CMN",
    "DTT": "DTW",
    "BHZ": "CNF",
    "TCI": "TFS",
}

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


def build_catalog_index(baskets: dict[str, Any]) -> dict[str, dict[str, Any]]:
    idx: dict[str, dict[str, Any]] = {}
    for bkey, bmeta in baskets.items():
        for d in bmeta.get("destinations") or []:
            code = d["code"].upper()
            idx[code] = {
                "code": code,
                "city": d["city"],
                "country": d["country"],
                "basket": bkey,
                "basket_label": bmeta["label"],
                "trip_days": int(bmeta.get("trip_days") or 6),
            }
    return idx


def build_filter_sig(max_stops: str = "one_stop", airlines: list[str] | None = None) -> str:
    stops = (max_stops or "one_stop").strip().lower()
    clean_air = sorted({a.strip().upper() for a in (airlines or []) if a and a.strip()})
    air_part = "-".join(clean_air) if clean_air else "NOBUDGET"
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


def format_airline_name(code: str) -> str:
    c = (code or "").strip().upper()
    if not c:
        return ""
    return AIRLINE_NAMES.get(c, c)


def _is_usable_photo_url(url: str) -> bool:
    if not url:
        return False
    low = url.lower()
    return not any(tok in low for tok in BAD_IMAGE_TOKENS)


def _fetch_wiki_summary_image(title: str) -> str:
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title.replace(' ', '_'))}"
    req = urllib.request.Request(url, headers={"User-Agent": "YeetSeat/4.0 (travel-deals-pwa)"})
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
        req = urllib.request.Request(search_url, headers={"User-Agent": "YeetSeat/4.0 (travel-deals-pwa)"})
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
        from fli.models import Airport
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
                cleaned.append({"code": code, "city": str(it.get("city", code)), "country": str(it.get("country", ""))})
            if len(cleaned) == 5:
                break
        return (cleaned or existing), trip_days
    except Exception as exc:
        print(f"  [warn] Could not resolve goal '{prompt_text}': {exc}", file=sys.stderr)
        return existing, existing_days or 6


def _passes_filters(transfers: int, ret_transfers: int, airline: str, max_stops: str, selected_airlines: list[str]) -> bool:
    if max_stops == "nonstop" and (transfers > 0 or ret_transfers > 0):
        return False
    if max_stops == "one_stop" and (transfers > 1 or ret_transfers > 1):
        return False
    air = (airline or "").strip().upper()
    if selected_airlines:
        allowed = {a.strip().upper() for a in selected_airlines}
        if air and air not in allowed:
            return False
    else:
        # Exclude Ultra-Low-Cost ("For the Brave") by default unless explicitly checked
        if air in BUDGET_AIRLINES:
            return False
    return True


def run_travelpayouts_collector(db: Any, baskets: dict[str, Any]) -> dict[str, Any]:
    """
    Fast, zero-scraping Travelpayouts Data API collector (runs inside Firebase Cloud Functions every 6h):
    - Sweeps all 11 upcoming months (1 to ~12 months out) for each unique (hub, filter_sig)
    - Matches against all 500 curated themed cities (mapping metro city codes like TYO/LON/PAR/ROM)
    - Respects max_stops and airline preferences (excluding G4/F9/NK by default)
    - Appends month-bucketed daily observations to history/{ROUTE_KEY} and updates routes/{ROUTE_KEY}
    """
    token = os.environ.get("TRAVELPAYOUTS_API_TOKEN", "").strip()
    if not token:
        print("[Travelpayouts] TRAVELPAYOUTS_API_TOKEN not set; aborting.")
        return {"status": "missing_token", "routes_updated": 0}

    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    today = date.today()
    today_str = today.isoformat()
    min_dep_str = (today + timedelta(days=MIN_LEAD_DAYS)).isoformat()
    catalog = build_catalog_index(baskets)

    user_docs = list(db.collection("users").stream())
    if not user_docs:
        users_list = [(None, {"hub": "ATL", "max_stops": "one_stop", "airlines": [], "goals": []})]
    else:
        users_list = [(u.reference, u.to_dict() or {}) for u in user_docs]

    # Resolve any unresolved Goals via Gemini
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

    hub_filters: dict[tuple[str, str], tuple[str, list[str]]] = {}
    for _, udata in users_list:
        hub = (udata.get("hub") or "ATL").strip().upper()
        max_stops = udata.get("max_stops") or "one_stop"
        airlines = udata.get("airlines") or []
        fsig = build_filter_sig(max_stops, airlines)
        hub_filters[(hub, fsig)] = (max_stops, airlines)

    # Preload cached photos from routes/ so we only hit Wikipedia once per city
    photo_cache: dict[str, str] = {}
    for rdoc in db.collection("routes").stream():
        rd = rdoc.to_dict() or {}
        if rd.get("photo_url") and rd.get("city"):
            photo_cache[f"{rd['city']}|{rd.get('country', '')}"] = rd["photo_url"]

    total_routes_updated = 0
    total_month_obs = 0
    api_calls = 0

    for (hub, fsig), (max_stops, airlines) in hub_filters.items():
        # Sweep months +1..+11 from today (1 month to ~11.5 months out)
        # bucketed[(dest_code, ym)][dep_date] = best_fare_dict
        bucketed: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

        for m_off in range(1, 12):
            y = today.year + (today.month - 1 + m_off) // 12
            m = ((today.month - 1 + m_off) % 12) + 1
            ym_query = f"{y}-{m:02d}"
            q = urllib.parse.urlencode(
                {
                    "origin": hub,
                    "departure_at": ym_query,
                    "currency": "usd",
                    "market": "us",
                    "one_way": "false",
                    "sorting": "price",
                    "limit": 1000,
                    "token": token,
                }
            )
            url = f"https://api.travelpayouts.com/aviasales/v3/prices_for_dates?{q}"
            req = urllib.request.Request(url, headers={"X-Access-Token": token, "User-Agent": "YeetSeat/4.0"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                api_calls += 1
            except Exception as exc:
                print(f"  [warn] Travelpayouts error ({hub} {ym_query}): {exc}", file=sys.stderr)
                continue

            for row in payload.get("data") or []:
                price = row.get("price")
                dep_raw = (row.get("departure_at") or "")[:10]
                ret_raw = (row.get("return_at") or "")[:10]
                if not price or price <= 0 or not dep_raw or not ret_raw or dep_raw < min_dep_str:
                    continue

                raw_airport = (row.get("destination_airport") or "").upper()
                raw_city = (row.get("destination") or "").upper()
                dest_code = (
                    raw_airport
                    if raw_airport in catalog
                    else (
                        raw_city
                        if raw_city in catalog
                        else CITY_TO_AIRPORT.get(raw_city, "")
                    )
                )
                if not dest_code or dest_code == hub or dest_code not in catalog:
                    continue

                transfers = int(row.get("transfers") or 0)
                ret_transfers = int(row.get("return_transfers") or 0)
                airline = (row.get("airline") or "").upper()
                if not _passes_filters(transfers, ret_transfers, airline, max_stops, airlines):
                    continue

                try:
                    t_days = (date.fromisoformat(ret_raw) - date.fromisoformat(dep_raw)).days
                except ValueError:
                    continue
                if t_days < 2 or t_days > 30:
                    continue

                ym = dep_raw[:7]
                day_map = bucketed.setdefault((dest_code, ym), {})
                existing_day = day_map.get(dep_raw)
                if existing_day is None or int(price) < existing_day["price"]:
                    day_map[dep_raw] = {
                        "price": int(round(float(price))),
                        "depart_date": dep_raw,
                        "return_date": ret_raw,
                        "trip_days": t_days,
                        "airline": airline,
                        "transfers": max(transfers, ret_transfers),
                    }
            time.sleep(0.25)

        # Group by dest_code and persist to Firestore routes/ + append-only history/
        by_dest: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
        for (dest_code, ym), day_map in bucketed.items():
            by_dest.setdefault(dest_code, {})[ym] = day_map

        print(f"[Travelpayouts] {hub} ({fsig}): {api_calls} calls -> matched {len(by_dest)} catalog cities.")

        cutoff_ym = (today + timedelta(days=20)).strftime("%Y-%m")
        for dest_code, ym_dict in by_dest.items():
            meta = catalog[dest_code]
            rkey = build_route_key(hub, dest_code, fsig)
            route_ref = db.collection("routes").document(rkey)
            route_snap = route_ref.get()
            route_doc = route_snap.to_dict() if route_snap.exists else {}
            months_cache = route_doc.get("months") or {}

            hist_ref = db.collection("history").document(rkey)
            hist_snap = hist_ref.get()
            hist_doc = hist_snap.to_dict() if hist_snap.exists else {}
            hist_months = hist_doc.get("months") or {}

            for ym, day_map in ym_dict.items():
                sorted_days = sorted(day_map.values(), key=lambda x: x["depart_date"])
                prices = [x["price"] for x in sorted_days]
                best_idx, best = min(enumerate(sorted_days), key=lambda p: p[1]["price"])
                sorted_p = sorted(prices)
                p25 = sorted_p[max(0, int(len(sorted_p) * 0.25) - 1)]
                stops_lbl = "Nonstop" if best["transfers"] == 0 else ("≤ 1 stop" if best["transfers"] == 1 else f"{best['transfers']} stops")

                mobs = {
                    "depart_month": ym,
                    "min_price": best["price"],
                    "month_median": round(statistics.median(prices)),
                    "month_p25": p25,
                    "month_high": max(prices),
                    "distinct_dates": len(prices),
                    "depart_date": best["depart_date"],
                    "return_date": best["return_date"],
                    "trip_days": best["trip_days"],
                    "airline": best["airline"],
                    "airline_name": format_airline_name(best["airline"]),
                    "stops_label": stops_lbl,
                    "calendar_prices": prices,
                    "best_calendar_idx": best_idx,
                    "google_flights_url": build_google_flights_url(hub, dest_code, best["depart_date"], best["return_date"]),
                    "currency": "USD",
                    "source": "travelpayouts",
                    "scanned_at": now_iso,
                }
                months_cache[ym] = mobs

                # Append-only rolling 90-day history per departure month YYYY-MM
                m_entries = hist_months.get(ym) or []
                new_obs = {
                    "date": today_str,
                    "min_price": best["price"],
                    "month_median": mobs["month_median"],
                    "month_p25": p25,
                    "month_high": mobs["month_high"],
                    "distinct_dates": len(prices),
                }
                if m_entries and m_entries[-1].get("date") == today_str:
                    if best["price"] < m_entries[-1]["min_price"]:
                        m_entries[-1] = new_obs
                else:
                    m_entries.append(new_obs)
                hist_months[ym] = m_entries[-90:]
                total_month_obs += 1

            months_cache = {k: v for k, v in months_cache.items() if k >= cutoff_ym}
            photo_url = route_doc.get("photo_url") or fetch_wikipedia_photo(meta["city"], meta["country"], photo_cache)

            route_ref.set(
                {
                    "origin": hub,
                    "destination": dest_code,
                    "city": meta["city"],
                    "country": meta["country"],
                    "filter_sig": fsig,
                    "trip_days": meta["trip_days"],
                    "basket": meta["basket"],
                    "basket_label": meta["basket_label"],
                    "goal_id": None,
                    "goal_prompt": "",
                    "photo_url": photo_url,
                    "months": months_cache,
                    "source": "travelpayouts",
                    "last_scanned_at": now_iso,
                }
            )
            hist_ref.set(
                {
                    "origin": hub,
                    "destination": dest_code,
                    "filter_sig": fsig,
                    "updated_at": now_iso,
                    "months": hist_months,
                }
            )
            total_routes_updated += 1

    state_ref = db.collection("meta").document("collector_state")
    prev_state = state_ref.get().to_dict() if state_ref.get().exists else {}
    state_ref.set(
        {
            "source": "travelpayouts",
            "last_run_at": now_iso,
            "last_routes_updated": total_routes_updated,
            "last_month_obs": total_month_obs,
            "total_ok": int(prev_state.get("total_ok") or 0) + total_routes_updated,
            "total_429": 0,
            "consecutive_429s": 0,
            "cooldown_until": None,
        }
    )
    return {"status": "ok", "api_calls": api_calls, "routes_updated": total_routes_updated, "month_obs": total_month_obs}


def get_goal_month_windows(months: list[int] | None, trip_days: int, today: date | None = None) -> list[tuple[str, date, date]]:
    """Group all upcoming target months within Google Flights' 305-day horizon into <=61d single-request windows."""
    today = today or date.today()
    min_dep = today + timedelta(days=MIN_LEAD_DAYS)
    max_dep = today + timedelta(days=MAX_FUTURE_DAYS - max(trip_days, 1))
    target_set = {int(m) for m in (months or []) if 1 <= int(m) <= 12}

    if not target_set:
        s = min_dep
        e = min(s + timedelta(days=MAX_WINDOW_DAYS), max_dep)
        return [("G_NEXT", s, e)]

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

    windows: list[tuple[str, date, date]] = []
    i = 0
    while i < len(matching_months):
        y1, m1 = matching_months[i]
        s = max(date(y1, m1, 1), min_dep)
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
    return windows


def run_goals_collector(db: Any) -> dict[str, Any]:
    """
    Lightweight GitHub Actions collector (runs once daily strictly for pinned My Goals via fli):
    - Only ~5–15 requests/day total with polite 6–10s jitter
    - Respects trip_days, multi-month windows, max_stops, and airline filters (excluding G4/F9/NK by default)
    """
    from fli.models import Airline, Airport, DateSearchFilters, FlightSegment, MaxStops, PassengerInfo, SeatType, TripType
    from fli.search import SearchDates

    stops_map = {
        "nonstop": MaxStops.NON_STOP,
        "one_stop": MaxStops.ONE_STOP_OR_FEWER,
        "any": MaxStops.ANY,
    }
    now_iso = datetime.now(timezone.utc).isoformat()
    today_str = date.today().isoformat()
    cutoff_ym = (date.today() + timedelta(days=20)).strftime("%Y-%m")

    photo_cache: dict[str, str] = {}
    scanned_ok = 0
    attempted = 0

    for udoc in db.collection("users").stream():
        u = udoc.to_dict() or {}
        hub = (u.get("hub") or "ATL").strip().upper()
        max_stops = u.get("max_stops") or "one_stop"
        airlines = u.get("airlines") or []
        fsig = build_filter_sig(max_stops, airlines)
        goals = u.get("goals") or []

        airline_enums = None
        exclude_enums = None
        if airlines:
            parsed = [Airline[a.strip().upper()] for a in airlines if hasattr(Airline, a.strip().upper())]
            if parsed:
                airline_enums = parsed
        else:
            exclude_enums = [Airline[c] for c in BUDGET_AIRLINES if hasattr(Airline, c)]

        for g in goals[:5]:
            t_days = int(g.get("trip_days") or 6)
            g_windows = get_goal_month_windows(g.get("months") or [], t_days)
            for d in g.get("resolved_destinations") or []:
                dest = d["code"].upper()
                if dest == hub or not hasattr(Airport, hub) or not hasattr(Airport, dest):
                    continue
                rkey = build_route_key(hub, dest, fsig, trip_days=t_days, is_goal=True)
                route_ref = db.collection("routes").document(rkey)
                route_doc = route_ref.get().to_dict() or {}
                months_cache = route_doc.get("months") or {}

                hist_ref = db.collection("history").document(rkey)
                hist_doc = hist_ref.get().to_dict() or {}
                hist_months = hist_doc.get("months") or {}

                for wid, s_dt, e_dt in g_windows:
                    attempted += 1
                    sample_ret = s_dt + timedelta(days=t_days)
                    filters = DateSearchFilters(
                        trip_type=TripType.ROUND_TRIP,
                        passenger_info=PassengerInfo(adults=1),
                        flight_segments=[
                            FlightSegment(departure_airport=[[Airport[hub], 0]], arrival_airport=[[Airport[dest], 0]], travel_date=s_dt.isoformat()),
                            FlightSegment(departure_airport=[[Airport[dest], 0]], arrival_airport=[[Airport[hub], 0]], travel_date=sample_ret.isoformat()),
                        ],
                        stops=stops_map.get(max_stops, MaxStops.ONE_STOP_OR_FEWER),
                        seat_type=SeatType.ECONOMY,
                        airlines=airline_enums,
                        airlines_exclude=exclude_enums,
                        from_date=s_dt.isoformat(),
                        to_date=e_dt.isoformat(),
                        duration=t_days,
                    )
                    try:
                        results = SearchDates().search(filters)
                    except Exception as exc:
                        print(f"  [warn] Goal fli error {hub}->{dest} ({wid}): {exc}", file=sys.stderr)
                        if "429" in str(exc):
                            return {"attempted": attempted, "scanned_ok": scanned_ok, "rate_limited": True}
                        time.sleep(random.uniform(6.0, 10.0))
                        continue

                    valid = [r for r in (results or []) if getattr(r, "price", None) and r.price > 0]
                    if valid:
                        valid.sort(key=lambda r: r.date[0])
                        by_month: dict[str, list[Any]] = {}
                        for r in valid:
                            by_month.setdefault(r.date[0].strftime("%Y-%m"), []).append(r)

                        stops_lbl = "Nonstop" if max_stops == "nonstop" else ("≤ 1 stop" if max_stops == "one_stop" else "Any stops")
                        for ym, rows in by_month.items():
                            if len(rows) < 5:
                                continue
                            prices = [round(float(r.price)) for r in rows]
                            best_idx, best_row = min(enumerate(rows), key=lambda p: p[1].price)
                            dep_str = best_row.date[0].strftime("%Y-%m-%d")
                            ret_str = best_row.date[1].strftime("%Y-%m-%d")
                            sorted_p = sorted(prices)
                            p25 = sorted_p[max(0, int(len(sorted_p) * 0.25) - 1)]
                            mobs = {
                                "depart_month": ym,
                                "min_price": round(float(best_row.price)),
                                "month_median": round(statistics.median(prices)),
                                "month_p25": p25,
                                "month_high": max(prices),
                                "distinct_dates": len(prices),
                                "depart_date": dep_str,
                                "return_date": ret_str,
                                "trip_days": t_days,
                                "airline": "",
                                "airline_name": "",
                                "stops_label": stops_lbl,
                                "calendar_prices": prices,
                                "best_calendar_idx": best_idx,
                                "google_flights_url": build_google_flights_url(hub, dest, dep_str, ret_str),
                                "currency": "USD",
                                "source": "fli_goals",
                                "scanned_at": now_iso,
                            }
                            months_cache[ym] = mobs

                            m_entries = hist_months.get(ym) or []
                            new_obs = {
                                "date": today_str,
                                "min_price": mobs["min_price"],
                                "month_median": mobs["month_median"],
                                "month_p25": p25,
                                "month_high": mobs["month_high"],
                                "distinct_dates": len(prices),
                            }
                            if m_entries and m_entries[-1].get("date") == today_str:
                                if mobs["min_price"] < m_entries[-1]["min_price"]:
                                    m_entries[-1] = new_obs
                            else:
                                m_entries.append(new_obs)
                            hist_months[ym] = m_entries[-90:]

                        scanned_ok += 1
                        print(f"  [Goal OK] {hub}->{dest} ({d['city']}) [{wid}] {t_days}d: {len(by_month)} months")
                    else:
                        print(f"  [Goal empty] {hub}->{dest} ({d['city']}) [{wid}] {t_days}d")

                    time.sleep(random.uniform(6.0, 10.0))

                if months_cache:
                    months_cache = {k: v for k, v in months_cache.items() if k >= cutoff_ym}
                    photo_url = route_doc.get("photo_url") or fetch_wikipedia_photo(d["city"], d["country"], photo_cache)
                    route_ref.set(
                        {
                            "origin": hub,
                            "destination": dest,
                            "city": d["city"],
                            "country": d["country"],
                            "filter_sig": fsig,
                            "trip_days": t_days,
                            "basket": "goal",
                            "basket_label": f"Goal · {(g.get('prompt') or '')[:28]}",
                            "goal_id": g.get("id"),
                            "goal_prompt": g.get("prompt") or "",
                            "photo_url": photo_url,
                            "months": months_cache,
                            "source": "fli_goals",
                            "last_scanned_at": now_iso,
                        }
                    )
                    hist_ref.set(
                        {
                            "origin": hub,
                            "destination": dest,
                            "filter_sig": fsig,
                            "trip_days": t_days,
                            "updated_at": now_iso,
                            "months": hist_months,
                        }
                    )

    db.collection("meta").document("goals_collector_state").set(
        {"last_run_at": now_iso, "attempted": attempted, "scanned_ok": scanned_ok}
    )
    return {"attempted": attempted, "scanned_ok": scanned_ok, "rate_limited": False}


def score_month_deal(month_obs: dict[str, Any], month_history: list[dict[str, Any]]) -> dict[str, Any]:
    """Seasonality-free dual-baseline scoring using ONLY real collected data (zero seed_usd, zero padding)."""
    price = int(month_obs["min_price"])
    window_median = int(month_obs["month_median"])
    window_high = max(int(month_obs.get("month_high") or window_median), price + 50)
    distinct_dates = int(month_obs.get("distinct_dates") or len(month_obs.get("calendar_prices") or []))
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
        # Strict Day-1 bar: requires >= 5 distinct dates in that same month AND >= 20% below that month's live median
        is_all_time_low = False
        if distinct_dates >= 5 and window_pct_off >= 20:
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


def curate_drop_from_firestore(
    db: Any,
    hub: str,
    max_stops: str = "one_stop",
    airlines: list[str] | None = None,
    use_gemini: bool = True,
) -> dict[str, Any]:
    """
    Mon & Thu Curator (ZERO external flight API calls — reads Firestore only):
    - Evaluates all collected routes/{ROUTE_KEY} + month-bucketed history/{ROUTE_KEY}
    - Strict zero-padding: ONLY qualifying deals appear in This Drop AND The Crate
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

    route_docs = list(
        db.collection("routes")
        .where("origin", "==", hub)
        .where("filter_sig", "==", fsig)
        .stream()
    )

    if not route_docs:
        print(f"[Drop Curator] No collected routes in Firestore for {hub} ({fsig}); preserving previous snapshot.")
        return {"snapshot": prev_data, "drop_deals": [], "goal_deals": []}

    evaluated: list[dict[str, Any]] = []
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

        evaluated.append(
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
                "trip_days": int(mobs.get("trip_days") or r.get("trip_days") or 6),
                "airline": mobs.get("airline", ""),
                "airline_name": mobs.get("airline_name") or format_airline_name(mobs.get("airline", "")),
                "stops_label": mobs.get("stops_label") or r.get("stops_label") or "≤ 1 stop",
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

    tier_rank = {"certified": 3, "solid": 2, "early": 1, "meh": 0}
    qualifying = [d for d in evaluated if d["tier"] in ("certified", "solid", "early")]
    qualifying.sort(key=lambda d: (-tier_rank.get(d["tier"], 0), -d["pct_off"], d["price"]))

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
        "routes_tracked": len(evaluated),
        "deals_count": len(qualifying),
        "drop_ids": drop_ids,
        "deals": qualifying[:100],
    }

    db.collection("snapshots").document(hub).set(snapshot)
    print(f"[Drop Curator] Wrote snapshots/{hub} ({len(evaluated)} routes tracked, {len(qualifying)} verified deals, {len(drop_ids)} in Drop).")
    return {"snapshot": snapshot, "drop_deals": selected_drop, "goal_deals": goal_qualifying}


def main() -> None:
    parser = argparse.ArgumentParser(description="Yeet Seat v4 Hybrid CLI")
    parser.add_argument("--mode", choices=["collect", "goals", "drop"], default="collect")
    parser.add_argument("--hub", default="ATL")
    parser.add_argument("--no-gemini", action="store_true")
    args = parser.parse_args()

    baskets = load_baskets()
    db = init_firestore()

    if args.mode == "collect":
        out = run_travelpayouts_collector(db, baskets)
        print(f"[Travelpayouts Collector] Done: {out}")
    elif args.mode == "goals":
        out = run_goals_collector(db)
        print(f"[Goals Collector] Done: {out}")
    else:
        out = curate_drop_from_firestore(db, args.hub, use_gemini=not args.no_gemini)
        print(f"[Drop Curator] Done: {len(out['drop_deals'])} drop deals, {len(out['goal_deals'])} goal deals.")


if __name__ == "__main__":
    main()
