# Yeet Seat

**Discover Weekly for absurdly cheap flights**—powered by FlightClaw (`fli` / Google Flights), historical price tracking, Gemini 3.5 Flash-Lite pitches, and a \$0 Firebase Spark PWA.

## Structure

```text
yeet-seat/
├── public/                  # Firebase Hosting (Installable PWA, zero build step)
│   ├── index.html           # Discover Weekly UI, split-flap header, Launchpad modal
│   ├── app.js               # Firebase Auth (Google) + Firestore sync + SVG sparklines
│   ├── firebase-config.js   # Paste your Firebase Web App config here
│   ├── manifest.json        # PWA manifest
│   ├── sw.js                # Service worker
│   └── icon.svg             # App icon
├── scanner/
│   ├── yeet_scan.py         # FlightClaw (fli) scanner + Gemini blurbs + Firestore writer
│   ├── baskets.json         # 6 themed Yeet Baskets + seed baselines
│   └── requirements.txt
├── firestore.rules          # Private to owner by default (1-line flip to open publicly)
└── firebase.json            # Firebase Hosting + Firestore config
```

## 1. Local Test Scan (No Firebase Required)

```bash
python3 -m venv .venv
.venv/bin/pip install -r scanner/requirements.txt
GEMINI_API_KEY="your-key" .venv/bin/python3 scanner/yeet_scan.py --hub ATL --local --limit 12
python3 -m http.server 8080 --directory public
```

Open `http://localhost:8080` to preview the Discover Weekly PWA with your live scan.

## 2. Deploy to Firebase (\$0 Spark Plan — No Credit Card Needed)

1. Go to [console.firebase.google.com](https://console.firebase.google.com/) and create a project (e.g. `yeet-seat`).
2. Enable **Authentication → Google**, **Firestore Database**, and **Hosting**.
3. Copy your Web App config into `public/firebase-config.js`.
4. Deploy Hosting & Firestore Rules:
   ```bash
   npm i -g firebase-tools
   firebase login
   firebase use --add
   firebase deploy
   ```
5. Download a **Service Account JSON** (`Project Settings → Service accounts → Generate new private key`) and run the scanner against Firestore:
   ```bash
   GOOGLE_APPLICATION_CREDENTIALS=serviceAccountKey.json \
   GEMINI_API_KEY="your-key" \
   .venv/bin/python3 scanner/yeet_scan.py
   ```

## 3. Opening to Friends / Public Later

In `firestore.rules`, change `isOwner()` from checking your email to `return request.auth != null;` and redeploy (`firebase deploy --only firestore:rules`). Every signed-in Google user automatically gets their own Launchpad in `users/{uid}` and the scanner picks up their home hub + custom destinations automatically.
