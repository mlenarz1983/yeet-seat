"""
Yeet Seat v4 — Native Firebase Scheduled Cloud Functions (Python 3.12).

Two decoupled, cost-hardened (max_instances=1) functions:
1. `yeet_seat_collector`: Runs every 6 hours using Travelpayouts Data API (zero scraping!).
   Sweeps 11 upcoming months across all 500 curated themed cities for each user hub/filter,
   excluding Allegiant/Frontier/Spirit by default unless selected in Global Settings.
2. `yeet_seat_drop`: Runs Mon & Thu at 4:20 PM America/New_York with ZERO external flight calls.
   Reads Firestore only (Travelpayouts discovery routes + GitHub Actions My Goals routes),
   applies seasonality-free dual-baseline scoring, updates snapshots/{HUB}, and sends a unified email.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from firebase_admin import firestore, initialize_app
from firebase_functions import options, scheduler_fn

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yeet_scan import curate_drop_from_firestore, load_baskets, run_travelpayouts_collector  # noqa: E402

initialize_app()


def send_resend_email(
    to_email: str,
    subject: str,
    deals: list[dict],
    kicker: str = "YEET SEAT · TWICE-WEEKLY DROP",
    headline: str = "Seats worth dropping everything for.",
) -> bool:
    """Send a crisp editorial HTML drop email via Resend's HTTPS API."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        print("[Yeet Seat] RESEND_API_KEY not set — skipping email send.")
        return False

    from_addr = os.environ.get("YEET_FROM_EMAIL", "Yeet Seat <onboarding@resend.dev>")

    rows_html = ""
    for d in deals[:6]:
        conf = d.get("confidence_label") or ""
        conf_suffix = f" · {conf}" if conf else ""
        goal_tag = f" · {d.get('basket_label', '')}" if d.get("basket") == "goal" else ""
        airline_part = f"{d['airline_name']} · " if d.get("airline_name") else ""
        rows_html += f"""
        <div style="background:#ffffff;border:1px solid #e5e1d8;border-radius:12px;padding:18px;margin-bottom:14px;">
          <div style="font-family:monospace;font-size:11px;letter-spacing:0.08em;color:#e04f26;font-weight:700;">
            {d['verdict']} · {d['origin']} → {d['destination']} · {d['pct_off']}% BELOW TYPICAL{conf_suffix}{goal_tag}
          </div>
          <div style="font-family:Georgia,serif;font-size:24px;color:#141413;margin:6px 0 4px;">
            {d['city']}, {d['country']} — <strong>${d['price']} RT</strong>
          </div>
          <div style="font-size:13px;color:#6b665e;margin-bottom:10px;">
            {d['depart_date']} to {d['return_date']} ({d.get('trip_days', 6)}d) · {airline_part}{d.get('stops_label', '≤ 1 stop')} · Saves ~${d.get('savings_usd', 0)}
          </div>
          <p style="font-size:14px;color:#363430;line-height:1.5;margin:0 0 12px;">{d['pitch']}</p>
          <a href="{d['google_flights_url']}" style="display:inline-block;background:#141413;color:#f6f4ef;text-decoration:none;padding:8px 16px;border-radius:999px;font-size:13px;font-weight:600;">
            Claim Seat →
          </a>
        </div>
        """

    html = f"""
    <div style="background:#f6f4ef;padding:28px 18px;font-family:-apple-system,BlinkMacSystemFont,sans-serif;">
      <div style="max-width:560px;margin:0 auto;">
        <div style="font-family:monospace;font-size:11px;letter-spacing:0.12em;color:#e04f26;margin-bottom:6px;">
          {kicker}
        </div>
        <h1 style="font-family:Georgia,serif;font-weight:400;font-size:32px;color:#141413;margin:0 0 18px;">
          {headline}
        </h1>
        {rows_html}
        <div style="margin-top:22px;text-align:center;">
          <a href="https://yeet-seat.web.app" style="color:#e04f26;font-weight:600;font-size:14px;">
            Open the full Discover Weekly Drop on Yeet Seat →
          </a>
        </div>
      </div>
    </div>
    """

    payload = json.dumps(
        {
            "from": from_addr,
            "to": [to_email],
            "subject": subject,
            "html": html,
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "YeetSeat/4.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return 200 <= resp.status < 300


@scheduler_fn.on_schedule(
    schedule="0 */6 * * *",
    timezone=scheduler_fn.Timezone("America/New_York"),
    memory=options.MemoryOption.MB_512,
    timeout_sec=300,
    max_instances=1,
    secrets=["GEMINI_API_KEY", "TRAVELPAYOUTS_API_TOKEN"],
)
def yeet_seat_collector(event: scheduler_fn.ScheduledEvent) -> None:
    """Every 6 hours: sweeps Travelpayouts across 11 upcoming months for all 500 curated cities."""
    db = firestore.client()
    baskets = load_baskets()
    out = run_travelpayouts_collector(db=db, baskets=baskets)
    print(f"[yeet_seat_collector] Completed: {out}")


@scheduler_fn.on_schedule(
    schedule="20 16 * * 1,4",
    timezone=scheduler_fn.Timezone("America/New_York"),
    memory=options.MemoryOption.MB_512,
    timeout_sec=300,
    max_instances=1,
    secrets=["GEMINI_API_KEY", "RESEND_API_KEY"],
)
def yeet_seat_drop(event: scheduler_fn.ScheduledEvent) -> None:
    """Mon & Thu Drop curator: reads Firestore only (zero scraping), sends unified Drop + Goals email."""
    db = firestore.client()

    users = list(db.collection("users").stream())
    if not users:
        users_data = [{"email": "mlenarz@gmail.com", "hub": "ATL", "max_stops": "one_stop", "airlines": []}]
    else:
        users_data = [u.to_dict() or {} for u in users]

    for u in users_data:
        hub = (u.get("hub") or "ATL").strip().upper()
        out = curate_drop_from_firestore(
            db=db,
            hub=hub,
            max_stops=u.get("max_stops") or "one_stop",
            airlines=u.get("airlines") or [],
            use_gemini=True,
        )

        drop_deals = out["drop_deals"]
        to_email = u.get("email") or "mlenarz@gmail.com"
        if drop_deals:
            top = drop_deals[0]
            has_goal = any(d.get("basket") == "goal" for d in drop_deals)
            subject = (
                f"Yeet Seat Drop (+ Goal Hit!): {top['city']} ${top['price']} RT (-{top['pct_off']}%)"
                if has_goal
                else f"Yeet Seat Drop: {top['city']} ${top['price']} RT (-{top['pct_off']}%)"
            )
            sent = send_resend_email(to_email, subject, drop_deals)
            if sent:
                now = datetime.now(timezone.utc)
                db.collection("email_logs").document(now.strftime("%Y%m%d_%H%M%S")).set(
                    {
                        "sent_at": now.isoformat(),
                        "to": to_email,
                        "subject": subject,
                        "deals": [
                            {
                                "origin": d["origin"],
                                "destination": d["destination"],
                                "city": d["city"],
                                "price": d["price"],
                                "pct_off": d["pct_off"],
                            }
                            for d in drop_deals[:6]
                        ],
                    }
                )
