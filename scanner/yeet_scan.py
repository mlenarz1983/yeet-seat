#!/usr/bin/env python3
"""
Yeet Seat v2 — FlightClaw (fli) + Gemini + Wikipedia Art + Firestore Scanner.

Features:
- Global user filters from Firestore: home hub, max_stops, preferred_airlines (top 10 deal carriers)
- Natural-language "Yeet Goals" (up to 5 per user): Gemini resolves vibe + target months into IATA targets
- Wikipedia REST API destination "album art" photos (cached in Firestore)
- Rolling price history + Yeet Verdict scoring + Gemini 3.5 Flash-Lite editorial pitches
- Logs sent email drops to Firestore `email_logs` for the in-app Drop Log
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
LOCAL_HISTORY_PATH = LOCAL_CACHE_DIR / "history.json"
LOCAL_ALERTS_PATH = LOCAL_CACHE_DIR / "alerts.json"
LOCAL_PHOTO_CACHE_PATH = LOCAL_CACHE_DIR / "photos.json"
SAMPLE_DEALS_PATH = ROOT_DIR / "public" / "sample-deals.json"

# Opinionated 14 deal carriers (Major A-Z + Ultra-Low-Cost "For the Brave")
OPINIONATED_AIRLINES = ["AF", "AS", "AA", "BA", "DL", "B6", "KL", "LH", "WN", "UA", "VS", "G4", "F9", "NK"]

STOPS_MAP = {
    "nonstop": MaxStops.NON_STOP,
    "one_stop": MaxStops.ONE_STOP_OR_FEWER,
    "any": MaxStops.ANY,
}

PHOTO_TITLE_OVERRIDES = {
    "aruba": ["Eagle Beach", "Oranjestad, Aruba"],
    "guanacaste": ["Guanacaste Province", "Tamarindo, Costa Rica"],
    "azores": ["São Miguel Island", "Ponta Delgada"],
    "banff / calgary": ["Banff National Park", "Calgary"],
    "bergen / fjords": ["Bryggen", "Bergen"],
    "zurich / alps": ["Zürich", "Swiss Alps"],
}

BAD_IMAGE_TOKENS = (".svg", ".tif", ".tiff", "flag_of", "coat_of_arms", "emblem_of", "locator_map", "location_map")


def load_baskets() -> dict[str, Any]:
    with BASKETS_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)["baskets"]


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
    req = urllib.request.Request(url, headers={"User-Agent": "YeetSeat/2.2 (travel-deals-pwa)"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        orig = (data.get("originalimage") or {}).get("source") or ""
        thumb = (data.get("thumbnail") or {}).get("source") or ""
        # Prefer high-res originalimage (untouched URL, never rewritten) over 330px thumbnail
        if _is_usable_photo_url(orig):
            return orig
        if _is_usable_photo_url(thumb):
            return thumb
    return ""


def fetch_wikipedia_photo(city: str, country: str, photo_cache: dict[str, str]) -> str:
    """Fetch a crisp editorial city photograph via the free Wikipedia REST API (skipping SVG flags/maps)."""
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

    # Fallback: Wikipedia title search for the city/country
    try:
        q = urllib.parse.quote(f"{clean_city} {country}".strip())
        search_url = f"https://en.wikipedia.org/w/api.php?action=query&list=search&srsearch={q}&srlimit=3&format=json"
        req = urllib.request.Request(search_url, headers={"User-Agent": "YeetSeat/2.2 (travel-deals-pwa)"})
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


def resolve_goal_destinations(goal: dict[str, Any]) -> list[dict[str, Any]]:
    """Use Gemini 3.5 Flash-Lite to turn a natural-language Yeet Goal into 5 candidate IATA destinations."""
    if goal.get("resolved_destinations"):
        return goal["resolved_destinations"]

    prompt_text = (goal.get("prompt") or "").strip()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not prompt_text or not api_key:
        return []

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        sys_prompt = (
            "Return ONLY a JSON array of 5 real international or domestic travel destinations matching this vibe. "
            "Each item must have keys: code (3-letter IATA airport code), city, country, seed_usd (integer typical US round-trip economy fare).\n"
            f"User vibe: {prompt_text}\n"
            "Output valid JSON only, no markdown fences."
        )
        resp = client.models.generate_content(model=model_name, contents=sys_prompt)
        raw = (resp.text or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        items = json.loads(raw)
        cleaned = []
        for it in items[:5]:
            code = str(it.get("code", "")).strip().upper()
            if len(code) == 3 and hasattr(Airport, code):
                cleaned.append(
                    {
                        "code": code,
                        "city": str(it.get("city", code)),
                        "country": str(it.get("country", "")),
                        "seed_usd": int(it.get("seed_usd", 650)),
                    }
                )
        return cleaned
    except Exception as exc:
        print(f"  [warn] Could not resolve goal '{prompt_text}': {exc}", file=sys.stderr)
        return []


def compute_date_window(months: list[int] | None) -> tuple[date, date]:
    """Compute a 45-60 day search window respecting target months if specified."""
    today = date.today()
    if not months:
        start = today + timedelta(days=21)
        return start, start + timedelta(days=60)

    # Pick the soonest upcoming month in the user's selected list
    best_start = None
    for offset in range(1, 13):
        y = today.year + (today.month - 1 + offset) // 12
        m = ((today.month - 1 + offset) % 12) + 1
        if m in months:
            best_start = date(y, m, 1)
            break

    if not best_start:
        start = today + timedelta(days=21)
        return start, start + timedelta(days=60)

    if best_start < today + timedelta(days=14):
        best_start = today + timedelta(days=14)
    return best_start, best_start + timedelta(days=45)


def scan_route_cheapest(
    origin: str,
    dest: str,
    trip_days: int = 6,
    max_stops_key: str = "one_stop",
    airlines: list[str] | None = None,
    months: list[int] | None = None,
) -> dict[str, Any] | None:
    """Query Google Flights calendar via fli for the cheapest round-trip."""
    try:
        orig_enum = Airport[origin.upper()]
        dest_enum = Airport[dest.upper()]
    except KeyError:
        return None

    start, end = compute_date_window(months)
    sample_ret = start + timedelta(days=trip_days)
    stops_enum = STOPS_MAP.get(max_stops_key, MaxStops.ONE_STOP_OR_FEWER)

    airline_enums = None
    if airlines:
        parsed = []
        for a in airlines:
            code = a.strip().upper()
            if hasattr(Airline, code):
                parsed.append(Airline[code])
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
        print(f"  [warn] fli error for {origin}->{dest}: {exc}", file=sys.stderr)
        return None

    valid = [r for r in (results or []) if getattr(r, "price", None) and r.price > 0]
    if not valid:
        return None

    valid_sorted = sorted(valid, key=lambda r: r.date[0])
    best_idx, best = min(enumerate(valid_sorted), key=lambda pair: pair[1].price)
    dep_dt, ret_dt = best.date
    dep_str = dep_dt.strftime("%Y-%m-%d")
    ret_str = ret_dt.strftime("%Y-%m-%d")
    window_prices = [round(float(r.price)) for r in valid_sorted]

    return {
        "price": round(float(best.price)),
        "window_high": max(window_prices),
        "window_median": round(statistics.median(window_prices)),
        "calendar_prices": window_prices,
        "best_calendar_idx": best_idx,
        "currency": getattr(best, "currency", "USD") or "USD",
        "depart_date": dep_str,
        "return_date": ret_str,
        "trip_days": trip_days,
        "stops_label": "Nonstop" if max_stops_key == "nonstop" else ("≤ 1 stop" if max_stops_key == "one_stop" else "Any stops"),
        "google_flights_url": build_google_flights_url(origin, dest, dep_str, ret_str),
    }


def score_deal(price: int, seed_usd: int, history_prices: list[int], window_high: int) -> dict[str, Any]:
    """Compute Yeet Verdict, savings, and orientation range."""
    if len(history_prices) >= 7:
        baseline = round(statistics.median(history_prices))
        baseline_source = "median"
    else:
        baseline = seed_usd
        baseline_source = "seed"

    savings_usd = max(0, baseline - price)
    pct_off = round(((baseline - price) / baseline) * 100) if baseline > 0 else 0
    hist_low = min(history_prices) if history_prices else price
    is_all_time_low = len(history_prices) >= 3 and price <= hist_low
    range_high = max(baseline, window_high, price + 50)

    if pct_off >= 30 or (is_all_time_low and pct_off >= 15):
        verdict = "CERTIFIED YEET"
        tier = "certified"
    elif pct_off >= 15:
        verdict = "SOLID YEET"
        tier = "solid"
    else:
        verdict = "ON THE RADAR"
        tier = "meh"

    return {
        "baseline": baseline,
        "baseline_source": baseline_source,
        "savings_usd": savings_usd,
        "pct_off": pct_off,
        "range_high": range_high,
        "all_time_low": is_all_time_low,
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
) -> str:
    """Use Gemini 3.5 Flash-Lite to write a crisp, theme-aware 2-sentence editorial pitch."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return (
            f"${price} round-trip from {origin} to {city} ({depart_date})—"
            f"{pct_off}% below typical fares. Pack light and go."
        )

    angle = THEME_ANGLES.get(
        basket_label,
        f"Directly connect the pitch to the '{basket_label}' vibe and what makes {city} shine in {depart_date[:7]}.",
    )

    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
        prompt = (
            "You write crisp, magazine-editorial 2-sentence travel notes for 'Yeet Seat' "
            "(think Monocle magazine meets Spotify Discover Weekly). No emojis, no exclamation-mark spam, no clichés.\n"
            f"Route: {origin} to {city}, {country}\n"
            f"Round-trip fare: ${price} ({pct_off}% below typical)\n"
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
        f"{pct_off}% below normal. Hard to argue with math like that."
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


def load_json_file(path: Path) -> dict[str, Any]:
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_json_file(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def run_scan_for_hub(
    hub: str,
    baskets: dict[str, Any],
    max_stops: str,
    airlines: list[str],
    goals: list[dict[str, Any]],
    db: Any | None,
    local_history: dict[str, list[dict[str, Any]]],
    photo_cache: dict[str, str],
    limit: int | None = None,
    use_gemini: bool = True,
) -> dict[str, Any]:
    hub = hub.upper()
    today_str = date.today().isoformat()
    now_iso = datetime.now(timezone.utc).isoformat()

    tasks: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    # 1. Include user's natural-language Yeet Goals first (highest priority!)
    for g in goals[:5]:
        resolved = resolve_goal_destinations(g)
        g["resolved_destinations"] = resolved
        for d in resolved:
            key = (d["code"], g.get("id", "goal"))
            if key not in seen_keys and d["code"] != hub:
                tasks.append(
                    {
                        "basket": "goal",
                        "basket_label": f"Goal · {g.get('title') or g.get('prompt', '')[:26]}",
                        "goal_id": g.get("id"),
                        "trip_days": 6,
                        "months": g.get("months") or [],
                        "code": d["code"],
                        "city": d["city"],
                        "country": d["country"],
                        "seed_usd": d["seed_usd"],
                    }
                )
                seen_keys.add(key)

    # 2. Round-robin across the 6 curated baskets
    basket_keys = list(baskets.keys())
    max_len = max(len(baskets[k]["destinations"]) for k in basket_keys)
    for i in range(max_len):
        for bkey in basket_keys:
            dests = baskets[bkey]["destinations"]
            if i < len(dests):
                d = dests[i]
                if d["code"] != hub:
                    tasks.append(
                        {
                            "basket": bkey,
                            "basket_label": baskets[bkey]["label"],
                            "goal_id": None,
                            "trip_days": baskets[bkey]["trip_days"],
                            "months": [],
                            "code": d["code"],
                            "city": d["city"],
                            "country": d["country"],
                            "seed_usd": d["seed_usd"],
                        }
                    )

    if limit:
        tasks = tasks[:limit]

    deals: list[dict[str, Any]] = []
    certified_alerts: list[dict[str, Any]] = []
    existing_pitches: dict[str, str] = {}
    if db is not None and not os.environ.get("GEMINI_API_KEY", "").strip():
        prev_snap = db.collection("snapshots").document(hub).get()
        if prev_snap.exists:
            for d in (prev_snap.to_dict() or {}).get("deals", []):
                if d.get("id") and d.get("pitch") and "Typical baseline is ~$" not in d["pitch"]:
                    existing_pitches[d["id"]] = d["pitch"]

    print(f"\n[Yeet Seat] Scanning {len(tasks)} routes from {hub} (stops={max_stops}, airlines={airlines or 'any'})...")
    for idx, t in enumerate(tasks, 1):
        dest = t["code"]
        result = scan_route_cheapest(
            hub,
            dest,
            trip_days=t["trip_days"],
            max_stops_key=max_stops,
            airlines=airlines,
            months=t["months"] or None,
        )
        if not result:
            time.sleep(random.uniform(2.0, 3.5))
            continue

        route_id = f"{hub}_{dest}" + (f"_{t['goal_id']}" if t["goal_id"] else "")
        hist_doc_id = f"{hub}_{dest}"
        price = result["price"]

        if db is not None:
            hist_doc = db.collection("history").document(hist_doc_id).get()
            entries = hist_doc.to_dict().get("entries", []) if hist_doc.exists else []
        else:
            entries = local_history.get(hist_doc_id, [])

        if entries and entries[-1].get("date") == today_str:
            entries[-1]["price"] = min(entries[-1]["price"], price)
        else:
            entries.append({"date": today_str, "price": price})
        entries = entries[-60:]

        if db is not None:
            db.collection("history").document(hist_doc_id).set(
                {"origin": hub, "destination": dest, "updated_at": now_iso, "entries": entries}
            )
        else:
            local_history[hist_doc_id] = entries

        history_prices = [e["price"] for e in entries]
        scoring = score_deal(price, t["seed_usd"], history_prices, result["window_high"])
        calendar_prices = result.get("calendar_prices") or []
        if len(history_prices) >= 5:
            sparkline = history_prices[-30:]
            sparkline_highlight_idx = len(sparkline) - 1
            sparkline_label = f"{len(sparkline)}-day price history"
        elif len(calendar_prices) >= 3:
            sparkline = calendar_prices
            sparkline_highlight_idx = result.get("best_calendar_idx", 0)
            sparkline_label = f"{len(calendar_prices)}-day fare window · lowest marked"
        else:
            sparkline = []
            sparkline_highlight_idx = None
            sparkline_label = ""

        photo_url = fetch_wikipedia_photo(t["city"], t["country"], photo_cache)

        if use_gemini and scoring["tier"] in ("certified", "solid") and os.environ.get("GEMINI_API_KEY", "").strip():
            pitch = generate_gemini_pitch(
                hub, t["city"], t["country"], price, scoring["pct_off"], result["depart_date"], t["basket_label"]
            )
        elif route_id in existing_pitches:
            pitch = existing_pitches[route_id]
        else:
            pitch = (
                f"${price} round-trip from {hub} to {t['city']} ({result['depart_date']}). "
                f"Typical baseline is ~${scoring['baseline']}."
            )

        deal_record = {
            "id": route_id,
            "origin": hub,
            "destination": dest,
            "city": t["city"],
            "country": t["country"],
            "basket": t["basket"],
            "basket_label": t["basket_label"],
            "goal_id": t["goal_id"],
            "photo_url": photo_url,
            "price": price,
            "currency": result["currency"],
            "depart_date": result["depart_date"],
            "return_date": result["return_date"],
            "trip_days": result["trip_days"],
            "stops_label": result["stops_label"],
            "google_flights_url": result["google_flights_url"],
            "baseline": scoring["baseline"],
            "baseline_source": scoring["baseline_source"],
            "savings_usd": scoring["savings_usd"],
            "range_high": scoring["range_high"],
            "pct_off": scoring["pct_off"],
            "all_time_low": scoring["all_time_low"],
            "verdict": scoring["verdict"],
            "tier": scoring["tier"],
            "sparkline": sparkline,
            "sparkline_highlight_idx": sparkline_highlight_idx,
            "sparkline_label": sparkline_label,
            "pitch": pitch,
            "scanned_at": now_iso,
        }
        deals.append(deal_record)

        marker = "🔥" if scoring["tier"] == "certified" else ("✨" if scoring["tier"] == "solid" else "·")
        print(
            f"  [{idx}/{len(tasks)}] {marker} {hub}->{dest} ({t['city']}): "
            f"${price} vs ${scoring['baseline']} ({scoring['pct_off']:+d}%) [{scoring['verdict']}]"
        )

        if scoring["tier"] in ("certified", "solid"):
            certified_alerts.append(deal_record)

        if idx < len(tasks):
            time.sleep(random.uniform(1.2, 2.2))

    deals.sort(key=lambda d: (-d["pct_off"], d["price"]))

    # Curated "This Drop": strictly below-baseline deals only (never pad with above-average fares)
    genuine_deals = [d for d in deals if d["pct_off"] >= 10]
    if len(genuine_deals) < 3:
        genuine_deals = [d for d in deals if d["pct_off"] > 0]
    drop_ids = [d["id"] for d in genuine_deals[:6]]

    snapshot = {
        "hub": hub,
        "updated_at": now_iso,
        "deals_count": len(deals),
        "drop_ids": drop_ids,
        "deals": deals,
    }

    if db is not None and deals:
        db.collection("snapshots").document(hub).set(snapshot)
        print(f"[Yeet Seat] Wrote snapshots/{hub} to Firestore ({len(deals)} deals).")
    elif db is not None:
        print(f"[Yeet Seat] Skipping Firestore overwrite for snapshots/{hub} (0 deals returned; preserving previous snapshot).")

    return {"snapshot": snapshot, "alerts": sorted(certified_alerts, key=lambda d: -d["pct_off"])[:6]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Yeet Seat v2 flight deal scanner")
    parser.add_argument("--hub", default="ATL", help="Fallback origin hub IATA code")
    parser.add_argument("--local", action="store_true", help="Run locally without Firestore")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of routes scanned")
    parser.add_argument("--no-gemini", action="store_true", help="Skip Gemini API calls")
    args = parser.parse_args()

    baskets = load_baskets()
    db = None if args.local else init_firestore()
    local_history = load_json_file(LOCAL_HISTORY_PATH) if args.local else {}
    photo_cache = load_json_file(LOCAL_PHOTO_CACHE_PATH)

    hub_configs: dict[str, dict[str, Any]] = {}
    if db is not None:
        for doc in db.collection("users").stream():
            u = doc.to_dict() or {}
            hub_val = (u.get("hub") or args.hub).strip().upper()
            goals = u.get("goals") or []
            cfg = hub_configs.setdefault(
                hub_val,
                {
                    "max_stops": u.get("max_stops") or "one_stop",
                    "airlines": u.get("airlines") or [],
                    "goals": [],
                    "user_refs": [],
                },
            )
            cfg["goals"].extend(goals)
            cfg["user_refs"].append((doc.reference, u))
        if not hub_configs:
            hub_configs[args.hub.upper()] = {"max_stops": "one_stop", "airlines": [], "goals": [], "user_refs": []}
    else:
        hub_configs[args.hub.upper()] = {"max_stops": "one_stop", "airlines": [], "goals": [], "user_refs": []}

    all_alerts: list[dict[str, Any]] = []
    last_snapshot = None

    for hub, cfg in hub_configs.items():
        out = run_scan_for_hub(
            hub=hub,
            baskets=baskets,
            max_stops=cfg["max_stops"],
            airlines=cfg["airlines"],
            goals=cfg["goals"],
            db=db,
            local_history=local_history,
            photo_cache=photo_cache,
            limit=args.limit,
            use_gemini=not args.no_gemini,
        )
        last_snapshot = out["snapshot"]
        all_alerts.extend(out["alerts"])

        # Persist resolved Goal airports back to each user's doc so the UI shows what Gemini picked
        if db is not None and cfg["goals"]:
            for uref, udata in cfg["user_refs"]:
                if udata.get("goals"):
                    uref.update({"goals": udata["goals"]})

    save_json_file(LOCAL_PHOTO_CACHE_PATH, photo_cache)
    if args.local:
        save_json_file(LOCAL_HISTORY_PATH, local_history)
        if last_snapshot:
            save_json_file(SAMPLE_DEALS_PATH, last_snapshot)

    save_json_file(LOCAL_ALERTS_PATH, all_alerts)
    print(f"\n[Yeet Seat] Done. Top alert deals ready: {len(all_alerts)}")


if __name__ == "__main__":
    main()
