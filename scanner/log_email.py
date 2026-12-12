#!/usr/bin/env python3
"""Log a sent Yeet Seat email drop into Firestore `email_logs` so it appears in the Drop Log tab."""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
import firebase_admin
from firebase_admin import credentials, firestore

ALERTS_PATH = Path(__file__).resolve().parent / "local_cache" / "alerts.json"


def main() -> None:
    subject = sys.argv[1] if len(sys.argv) > 1 else "Yeet Seat Drop"
    deals = json.loads(ALERTS_PATH.read_text()) if ALERTS_PATH.exists() else []

    cred = credentials.Certificate(json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT_JSON"]))
    firebase_admin.initialize_app(cred)
    db = firestore.client()

    now = datetime.now(timezone.utc)
    doc_id = now.strftime("%Y%m%d_%H%M%S")
    db.collection("email_logs").document(doc_id).set(
        {
            "sent_at": now.isoformat(),
            "subject": subject,
            "deals": [
                {
                    "origin": d["origin"],
                    "destination": d["destination"],
                    "city": d["city"],
                    "price": d["price"],
                    "pct_off": d["pct_off"],
                }
                for d in deals[:6]
            ],
        }
    )
    print(f"Logged email drop {doc_id} to Firestore email_logs.")


if __name__ == "__main__":
    main()
