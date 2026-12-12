"""
Yeet Seat — Native Firebase Scheduled Cloud Function (Python 3.12).

Runs completely inside Firebase (no Antigravity/Jetski automation needed):
- Schedule: Mondays & Thursdays at 4:20 PM America/New_York
- Scans Google Flights via FlightClaw (fli) using users' Firestore preferences & Yeet Goals
- Writes updated snapshots, price history, and Wikipedia album art to Firestore
- Sends editorial Yeet Seat Drop emails via Resend (free tier: 100 emails/day)
- Logs every sent email to Firestore `email_logs` so it appears in the Drop Log tab

Prerequisites to deploy:
  1. Upgrade project `yeet-seat` to Blaze plan ($0.00/mo at this volume; free tier = 2M invocations/mo)
  2. Set secrets:
       firebase functions:secrets:set GEMINI_API_KEY
       firebase functions:secrets:set RESEND_API_KEY
  3. Deploy:
       firebase deploy --only functions
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from firebase_admin import firestore, initialize_app
from firebase_functions import options, scheduler_fn

# Self-contained scanner module bundled inside functions/
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from yeet_scan import load_baskets, run_scan_for_hub  # noqa: E402

initialize_app()


def send_resend_email(to_email: str, subject: str, deals: list[dict]) -> bool:
    """Send a crisp editorial HTML drop email via Resend's free HTTPS API."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        print("[Yeet Seat] RESEND_API_KEY not set — skipping email send.")
        return False

    from_addr = os.environ.get("YEET_FROM_EMAIL", "Yeet Seat <onboarding@resend.dev>")

    rows_html = ""
    for d in deals[:5]:
        rows_html += f"""
        <div style="background:#ffffff;border:1px solid #e5e1d8;border-radius:12px;padding:18px;margin-bottom:14px;">
          <div style="font-family:monospace;font-size:11px;letter-spacing:0.08em;color:#e04f26;font-weight:700;">
            {d['verdict']} · {d['origin']} → {d['destination']} · {d['pct_off']}% BELOW TYPICAL
          </div>
          <div style="font-family:Georgia,serif;font-size:24px;color:#141413;margin:6px 0 4px;">
            {d['city']}, {d['country']} — <strong>${d['price']} RT</strong>
          </div>
          <div style="font-size:13px;color:#6b665e;margin-bottom:10px;">
            {d['depart_date']} to {d['return_date']} · {d.get('stops_label', '≤ 1 stop')} · Saves ~${d.get('savings_usd', 0)}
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
          YEET SEAT · TWICE-WEEKLY DROP
        </div>
        <h1 style="font-family:Georgia,serif;font-weight:400;font-size:32px;color:#141413;margin:0 0 18px;">
          Seats worth dropping everything for.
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
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return 200 <= resp.status < 300


@scheduler_fn.on_schedule(
    schedule="20 16 * * 1,4",
    timezone=scheduler_fn.Timezone("America/New_York"),
    memory=options.MemoryOption.MB_512,
    timeout_sec=300,
    secrets=["GEMINI_API_KEY", "RESEND_API_KEY"],
)
def yeet_seat_drop(event: scheduler_fn.ScheduledEvent) -> None:
    """Runs Mon & Thu at 4:20 PM ET inside Firebase: scans fares, updates Firestore, sends Drop email."""
    db = firestore.client()
    baskets = load_baskets()
    photo_cache: dict[str, str] = {}

    users = list(db.collection("users").stream())
    if not users:
        users_data = [{"email": "mlenarz@gmail.com", "hub": "ATL", "max_stops": "one_stop", "airlines": [], "goals": []}]
        user_refs = []
    else:
        users_data = [u.to_dict() or {} for u in users]
        user_refs = [(u.reference, u.to_dict() or {}) for u in users]

    for u in users_data:
        hub = (u.get("hub") or "ATL").strip().upper()
        out = run_scan_for_hub(
            hub=hub,
            baskets=baskets,
            max_stops=u.get("max_stops") or "one_stop",
            airlines=u.get("airlines") or [],
            goals=u.get("goals") or [],
            db=db,
            local_history={},
            photo_cache=photo_cache,
            use_gemini=True,
        )

        alerts = out["alerts"]
        to_email = u.get("email") or "mlenarz@gmail.com"
        if alerts:
            top = alerts[0]
            subject = f"Yeet Seat Drop: {top['city']} ${top['price']} RT (-{top['pct_off']}%)"
            sent = send_resend_email(to_email, subject, alerts)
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
                            for d in alerts[:5]
                        ],
                    }
                )

    for uref, udata in user_refs:
        if udata.get("goals"):
            uref.update({"goals": udata["goals"]})
