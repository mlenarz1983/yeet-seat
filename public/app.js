import { initializeApp } from "https://www.gstatic.com/firebasejs/10.12.2/firebase-app.js";
import {
  getAuth,
  GoogleAuthProvider,
  signInWithPopup,
  signOut,
  onAuthStateChanged,
} from "https://www.gstatic.com/firebasejs/10.12.2/firebase-auth.js";
import {
  getFirestore,
  collection,
  doc,
  getDoc,
  getDocs,
  orderBy,
  query,
  limit,
  setDoc,
} from "https://www.gstatic.com/firebasejs/10.12.2/firebase-firestore.js";

const BASKETS = [
  { key: "pure_yeet", label: "Pure Yeet" },
  { key: "eat_yeet", label: "Eat & Yeet" },
  { key: "quick_yeet", label: "Quick Yeet" },
  { key: "beach_yeet", label: "Beach Yeet" },
  { key: "peak_yeet", label: "Peak Yeet" },
  { key: "cheap_seat", label: "Cheap Seat" },
  { key: "goal", label: "My Goals" },
];

// Sorted A-Z within Full-Service and Budget ("For the Brave") with brand colors for miniature icons
const DEAL_AIRLINES = {
  major: [
    { code: "AF", name: "Air France", bg: "#002157", fg: "#ffffff" },
    { code: "AS", name: "Alaska Airlines", bg: "#01426a", fg: "#6dd5b0" },
    { code: "AA", name: "American Airlines", bg: "#0078d2", fg: "#ffffff" },
    { code: "BA", name: "British Airways", bg: "#075aaa", fg: "#ffffff" },
    { code: "DL", name: "Delta Air Lines", bg: "#c8102e", fg: "#ffffff" },
    { code: "B6", name: "JetBlue", bg: "#003876", fg: "#ffffff" },
    { code: "KL", name: "KLM", bg: "#00a1de", fg: "#ffffff" },
    { code: "LH", name: "Lufthansa", bg: "#05164d", fg: "#ffb81c" },
    { code: "WN", name: "Southwest", bg: "#304cb2", fg: "#ffbf27" },
    { code: "UA", name: "United Airlines", bg: "#005daa", fg: "#ffffff" },
    { code: "VS", name: "Virgin Atlantic", bg: "#e10a0a", fg: "#ffffff" },
  ],
  brave: [
    { code: "G4", name: "Allegiant", bg: "#f47920", fg: "#ffffff" },
    { code: "F9", name: "Frontier", bg: "#006643", fg: "#ffffff" },
    { code: "NK", name: "Spirit", bg: "#ffec00", fg: "#141413" },
  ],
};

const STOPS_OPTIONS = [
  { key: "nonstop", label: "Nonstop (0 stops)" },
  { key: "one_stop", label: "Up to 1 stop" },
  { key: "any", label: "Any stops" },
];

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const DETECTED_TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "America/New_York";

const DEFAULT_PREFS = {
  hub: "ATL",
  max_stops: "one_stop",
  airlines: [],
  timezone: DETECTED_TZ,
  goals: [],
  saved_ids: [],
  revealed_ids: [],
};

const state = {
  firebaseEnabled: false,
  user: null,
  db: null,
  auth: null,
  prefs: { ...DEFAULT_PREFS },
  deals: [],
  dropIds: [],
  emailLogs: [],
  activeTab: "drop",
  crateFilter: "all",
  selectedGoalMonths: [],
  mobileCardIndex: 0,
};

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {});
}

const isMobileViewport = () => window.matchMedia("(max-width: 720px)").matches;

// DOM refs
const authGate = document.getElementById("authGate");
const appShell = document.getElementById("appShell");
const hubStamp = document.getElementById("hubStamp");
const signOutBtn = document.getElementById("signOutBtn");
const revealAllBtn = document.getElementById("revealAllBtn");
const settingsModal = document.getElementById("settingsModal");

function formatDateRange(dep, ret) {
  const fmt = (s) => {
    const dt = new Date(s + "T00:00:00");
    return dt.toLocaleDateString("en-US", { month: "short", day: "numeric" });
  };
  return `${fmt(dep)} – ${fmt(ret)}`;
}

function renderSparkline(points, highlightIdx = null, label = "") {
  if (!points || points.length < 3) return "";
  const w = 220;
  const h = 36;
  const padX = 4;
  const padY = 5;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const range = max - min || 1;
  const coords = points.map((p, i) => {
    const x = padX + (i / (points.length - 1)) * (w - padX * 2);
    const y = h - padY - ((p - min) / range) * (h - padY * 2);
    return [x, y];
  });
  const linePts = coords.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
  const areaPts = `${coords[0][0].toFixed(1)},${h - padY} ${linePts} ${coords[coords.length - 1][0].toFixed(1)},${h - padY}`;
  const idx =
    highlightIdx !== null && highlightIdx !== undefined && highlightIdx >= 0 && highlightIdx < coords.length
      ? highlightIdx
      : coords.length - 1;
  const [hx, hy] = coords[idx];
  const caption = label ? `<div class="spark-caption mono">${label}</div>` : "";
  return `
    ${caption}
    <svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="none" style="display:block; margin-top:4px;">
      <polygon fill="rgba(28, 107, 78, 0.11)" points="${areaPts}" />
      <polyline fill="none" stroke="#1c6b4e" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${linePts}" />
      <circle cx="${hx.toFixed(1)}" cy="${hy.toFixed(1)}" r="3.4" fill="#e04f26" stroke="#f6f4ef" stroke-width="1.4" />
    </svg>
  `;
}

function verdictPill(deal) {
  if (deal.tier === "certified") return `<span class="verdict-pill verdict-certified">CERTIFIED YEET</span>`;
  if (deal.tier === "solid") return `<span class="verdict-pill verdict-solid">SOLID YEET</span>`;
  if (deal.tier === "early") return `<span class="verdict-pill verdict-early">EARLY SIGNAL</span>`;
  return `<span class="verdict-pill verdict-meh">ON THE RADAR</span>`;
}

function renderDealCard(deal, index, allowSealed) {
  const isRevealed = !allowSealed || state.prefs.revealed_ids.includes(deal.id);
  const isSaved = state.prefs.saved_ids.includes(deal.id);
  const trackLabel = `NO. ${String(index + 1).padStart(2, "0")}`;
  const high = Math.max(deal.range_high || deal.baseline || deal.price + 100, deal.price + 20);
  const low = Math.min(deal.price, Math.round((deal.baseline || deal.price) * 0.5));
  const posPct = Math.max(6, Math.min(94, ((deal.price - low) / (high - low || 1)) * 100));
  const savings = deal.savings_usd ?? Math.max(0, (deal.baseline || 0) - deal.price);
  const confHtml = deal.confidence_label
    ? `<div class="conf-badge mono">${deal.confidence_label}</div>`
    : "";
  const daysSuffix = deal.trip_days ? ` · ${deal.trip_days}d` : "";

  const imgHtml = deal.photo_url
    ? `<img src="${deal.photo_url}" alt="${deal.city}" referrerpolicy="no-referrer" loading="lazy" onerror="this.style.display='none'" />`
    : "";

  const swipeStamps = allowSealed
    ? `<span class="swipe-stamp save">SAVE ★</span><span class="swipe-stamp pass">NEXT →</span>`
    : "";

  if (!isRevealed) {
    return `
      <article class="track-card is-sealed" data-card-id="${deal.id}" data-reveal="${deal.id}">
        ${swipeStamps}
        <div class="album-cover sealed">
          <span class="track-num mono">${trackLabel}</span>
          ${imgHtml}
          <div class="seal-overlay">
            <div class="mono" style="font-size:0.72rem; letter-spacing:0.12em; opacity:0.9;">${deal.basket_label.toUpperCase()}</div>
            <div class="seal-price">$${deal.price}</div>
            <div class="seal-pct">${deal.pct_off > 0 ? `${deal.pct_off}% BELOW TYPICAL` : "LIVE FARE"}</div>
            <div class="seal-cta mono">Tap to unseal</div>
          </div>
        </div>
        <div class="tag-row">
          ${verdictPill(deal)}
          <span class="mono" style="color:var(--muted);">${formatDateRange(deal.depart_date, deal.return_date)}</span>
        </div>
      </article>
    `;
  }

  const depMonthIdx = deal.depart_date ? Number(deal.depart_date.split("-")[1]) : 0;
  const depMonthName = depMonthIdx >= 1 && depMonthIdx <= 12 ? MONTHS[depMonthIdx - 1] : "";
  const typicalLabel = depMonthName ? `${depMonthName} Typical $${deal.baseline}` : `Typical $${deal.baseline}`;
  const airlinePrefix = deal.airline_name ? `${deal.airline_name} · ` : "";

  return `
    <article class="track-card" data-card-id="${deal.id}">
      ${swipeStamps}
      <div class="album-cover">
        <span class="track-num mono">${trackLabel} · ${deal.origin}→${deal.destination}</span>
        ${imgHtml}
      </div>

      <div class="tag-row">
        ${verdictPill(deal)}
        <span class="mono" style="color:var(--muted);">${deal.basket_label}</span>
      </div>

      <div class="dest-head">
        <div>
          <div class="dest-city">${deal.city}</div>
          <div class="dest-sub">${deal.country} · ${formatDateRange(deal.depart_date, deal.return_date)}${daysSuffix} · ${airlinePrefix}${deal.stops_label || "≤ 1 stop"}</div>
        </div>
        <div class="fare-col">
          <div class="fare-amt">$${deal.price}</div>
          <div class="fare-save">${savings > 0 ? `Saves ~$${savings}` : typicalLabel}</div>
        </div>
      </div>

      <div class="range-box">
        ${confHtml}
        <div class="range-labels mono">
          <span>Today $${deal.price}</span>
          <span>${typicalLabel}</span>
          <span>High $${high}</span>
        </div>
        <div class="range-track">
          <div class="range-fill" style="width:${posPct.toFixed(0)}%;"></div>
          <div class="range-marker" style="left:${posPct.toFixed(0)}%;"></div>
        </div>
        ${renderSparkline(deal.sparkline, deal.sparkline_highlight_idx, deal.sparkline_label)}
      </div>

      <p class="pitch-text">${deal.pitch}</p>

      <div class="card-actions">
        <button class="btn-outline" data-save="${deal.id}">${isSaved ? "★ Saved" : "☆ Save"}</button>
        <a class="btn-ink" href="${deal.google_flights_url}" target="_blank" rel="noopener">Claim Seat →</a>
      </div>
    </article>
  `;
}

function attachMobileSwipe(cardEl, deal, totalCount) {
  let startX = 0;
  let startY = 0;
  let dx = 0;
  let tracking = false;
  let moved = false;

  const saveStamp = cardEl.querySelector(".swipe-stamp.save");
  const passStamp = cardEl.querySelector(".swipe-stamp.pass");

  cardEl.addEventListener(
    "touchstart",
    (e) => {
      if (e.touches.length !== 1) return;
      startX = e.touches[0].clientX;
      startY = e.touches[0].clientY;
      dx = 0;
      moved = false;
      tracking = true;
      cardEl.style.transition = "none";
    },
    { passive: true }
  );

  cardEl.addEventListener(
    "touchmove",
    (e) => {
      if (!tracking) return;
      const curX = e.touches[0].clientX;
      const curY = e.touches[0].clientY;
      dx = curX - startX;
      const dy = curY - startY;
      if (Math.abs(dy) > Math.abs(dx) && !moved) {
        tracking = false;
        return;
      }
      if (Math.abs(dx) > 10) moved = true;
      const rot = dx * 0.04;
      cardEl.style.transform = `translateX(${dx}px) rotate(${rot}deg)`;
      const ratio = Math.min(1, Math.abs(dx) / 90);
      if (dx > 0) {
        if (saveStamp) saveStamp.style.opacity = String(ratio);
        if (passStamp) passStamp.style.opacity = "0";
      } else {
        if (passStamp) passStamp.style.opacity = String(ratio);
        if (saveStamp) saveStamp.style.opacity = "0";
      }
    },
    { passive: true }
  );

  cardEl.addEventListener("touchend", async () => {
    if (!tracking) return;
    tracking = false;
    cardEl.style.transition = "transform 0.22s ease";

    if (Math.abs(dx) > 85) {
      const swipedRight = dx > 0;
      cardEl.style.transform = `translateX(${swipedRight ? 420 : -420}px) rotate(${swipedRight ? 14 : -14}deg)`;
      if (swipedRight && !state.prefs.saved_ids.includes(deal.id)) {
        state.prefs.saved_ids.push(deal.id);
        savePrefs();
      }
      setTimeout(() => {
        state.mobileCardIndex = (state.mobileCardIndex + 1) % totalCount;
        renderDropTab();
      }, 200);
    } else {
      cardEl.style.transform = "translateX(0) rotate(0deg)";
      if (saveStamp) saveStamp.style.opacity = "0";
      if (passStamp) passStamp.style.opacity = "0";
    }
  });
}

function bindCardEvents(root) {
  root.querySelectorAll("[data-reveal]").forEach((el) => {
    el.addEventListener("click", async () => {
      const id = el.dataset.reveal;
      if (!state.prefs.revealed_ids.includes(id)) {
        state.prefs.revealed_ids.push(id);
        await savePrefs();
        renderCurrentTab();
      }
    });
  });

  root.querySelectorAll("[data-save]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const id = btn.dataset.save;
      const idx = state.prefs.saved_ids.indexOf(id);
      if (idx >= 0) state.prefs.saved_ids.splice(idx, 1);
      else state.prefs.saved_ids.push(id);
      await savePrefs();
      renderCurrentTab();
    });
  });
}

function renderDropTab() {
  const grid = document.getElementById("dropGrid");
  const dotsEl = document.getElementById("deckDots");
  const dropDeals = state.dropIds.length
    ? state.dropIds
        .map((id) => state.deals.find((d) => d.id === id))
        .filter((d) => d && d.pct_off > 0)
    : state.deals.filter((d) => d.pct_off > 0).slice(0, 6);

  if (!dropDeals.length) {
    const trackedMsg = state.routesTracked
      ? `Tracking ${state.routesTracked} routes from ${state.prefs.hub} (building 5-day month-specific baselines — zero filler or guessed deals). Statistically verified deals will appear automatically.`
      : `No deals scanned for ${state.prefs.hub} yet. Your next scheduled drop lands Mon &amp; Thu.`;
    grid.innerHTML = `<div class="empty-box">${trackedMsg}</div>`;
    dotsEl.innerHTML = "";
    return;
  }

  if (isMobileViewport()) {
    const idx = state.mobileCardIndex % dropDeals.length;
    const activeDeal = dropDeals[idx];
    grid.innerHTML = renderDealCard(activeDeal, idx, true);
    bindCardEvents(grid);
    const cardEl = grid.querySelector(".track-card");
    if (cardEl) attachMobileSwipe(cardEl, activeDeal, dropDeals.length);
    dotsEl.innerHTML = dropDeals
      .map((_, i) => `<span class="deck-dot ${i === idx ? "active" : ""}"></span>`)
      .join("");
  } else {
    grid.innerHTML = dropDeals.map((d, i) => renderDealCard(d, i, true)).join("");
    bindCardEvents(grid);
  }
}

window.addEventListener("resize", () => {
  if (state.activeTab === "drop") renderDropTab();
});

function renderGoalsTab() {
  const monthWrap = document.getElementById("goalMonthChips");
  monthWrap.innerHTML = MONTHS.map((m, idx) => {
    const mNum = idx + 1;
    const sel = state.selectedGoalMonths.includes(mNum);
    return `<button type="button" class="chip ${sel ? "selected" : ""}" data-m="${mNum}">${m}</button>`;
  }).join("");

  monthWrap.querySelectorAll("[data-m]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const m = Number(btn.dataset.m);
      const i = state.selectedGoalMonths.indexOf(m);
      if (i >= 0) state.selectedGoalMonths.splice(i, 1);
      else state.selectedGoalMonths.push(m);
      renderGoalsTab();
    });
  });

  const goals = state.prefs.goals || [];
  document.getElementById("goalsBadge").textContent = `(${goals.length}/5)`;
  const list = document.getElementById("goalsList");

  if (!goals.length) {
    list.innerHTML = `<div class="empty-box">No custom Yeet Goals yet. Add one above and Gemini will pick matching airports and track them automatically.</div>`;
    return;
  }

  list.innerHTML = goals
    .map((g) => {
      const monthsStr = g.months?.length ? g.months.map((m) => MONTHS[m - 1]).join(", ") : "Anytime";
      const durStr = g.trip_days ? ` · DURATION: ${g.trip_days} days` : "";
      const airports = g.resolved_destinations?.length
        ? g.resolved_destinations.map((d) => `${d.city} (${d.code})`).join(" · ")
        : "Pending next collector cycle (Gemini will match 5 airports & duration automatically)";
      return `
        <div class="goal-item">
          <div>
            <div class="goal-prompt">“${g.prompt}”</div>
            <div class="goal-meta mono">MONTHS: ${monthsStr}${durStr}</div>
            <div class="goal-meta">Tracking: ${airports}</div>
          </div>
          <button class="btn-outline" data-del-goal="${g.id}">Remove</button>
        </div>
      `;
    })
    .join("");

  list.querySelectorAll("[data-del-goal]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      state.prefs.goals = (state.prefs.goals || []).filter((g) => g.id !== btn.dataset.delGoal);
      await savePrefs();
      renderGoalsTab();
    });
  });
}

function renderCrateTab() {
  const goodDeals = state.deals.filter((d) => d.pct_off > 0 && d.tier !== "meh");
  const pillsEl = document.getElementById("cratePills");
  const pills = [
    { key: "all", label: `All (${goodDeals.length})` },
    ...BASKETS,
    { key: "saved", label: `Saved (${goodDeals.filter((d) => state.prefs.saved_ids.includes(d.id)).length})` },
  ];
  pillsEl.innerHTML = pills
    .map((p) => `<button class="pill ${state.crateFilter === p.key ? "active" : ""}" data-cf="${p.key}">${p.label}</button>`)
    .join("");
  pillsEl.querySelectorAll("[data-cf]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.crateFilter = btn.dataset.cf;
      renderCrateTab();
    });
  });

  const filtered = goodDeals.filter((d) => {
    if (state.crateFilter === "all") return true;
    if (state.crateFilter === "saved") return state.prefs.saved_ids.includes(d.id);
    return d.basket === state.crateFilter;
  });

  const grid = document.getElementById("crateGrid");
  if (!filtered.length) {
    grid.innerHTML = `<div class="empty-box">No verified deals in this crate right now. The collector scans every 30 min across 1–10 months out.</div>`;
    return;
  }
  grid.innerHTML = filtered.map((d, i) => renderDealCard(d, i, false)).join("");
  bindCardEvents(grid);
}

function renderLogTab() {
  const list = document.getElementById("logList");
  if (!state.emailLogs.length) {
    list.innerHTML = `<div class="empty-box">No email drops sent yet. Scheduled drops go out Mondays &amp; Thursdays (${state.prefs.timezone}).</div>`;
    return;
  }

  list.innerHTML = state.emailLogs
    .map((log) => {
      const dt = new Date(log.sent_at).toLocaleString("en-US", {
        weekday: "short",
        month: "short",
        day: "numeric",
        hour: "numeric",
        minute: "2-digit",
      });
      const dealLines = (log.deals || [])
        .map((d) => `${d.origin}→${d.destination} ${d.city} ($${d.price}, -${d.pct_off}%)`)
        .join(" · ");
      return `
        <div class="log-item">
          <div class="mono" style="font-size:0.74rem; color:var(--orange);">${dt}</div>
          <div class="serif" style="font-size:1.45rem; margin:4px 0;">${log.subject}</div>
          <div style="font-size:0.82rem; color:var(--muted);">${dealLines || "Scheduled drop digest"}</div>
        </div>
      `;
    })
    .join("");
}

function renderCurrentTab() {
  const tzShort = (state.prefs.timezone || DETECTED_TZ).split("/").pop().replace("_", " ");
  hubStamp.textContent = `${state.prefs.hub} · MON & THU (${tzShort})`;
  document.getElementById("goalsBadge").textContent = `(${(state.prefs.goals || []).length}/5)`;

  ["drop", "goals", "crate", "log"].forEach((t) => {
    document.getElementById(`tab-${t}`).classList.toggle("hidden", state.activeTab !== t);
  });
  revealAllBtn.classList.toggle("hidden", state.activeTab !== "drop");

  if (state.activeTab === "drop") renderDropTab();
  if (state.activeTab === "goals") renderGoalsTab();
  if (state.activeTab === "crate") renderCrateTab();
  if (state.activeTab === "log") renderLogTab();
}

// Tab switching
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    state.activeTab = btn.dataset.tab;
    renderCurrentTab();
  });
});

// Reveal All button
revealAllBtn.addEventListener("click", async () => {
  const dropIds = state.dropIds.length ? state.dropIds : state.deals.slice(0, 6).map((d) => d.id);
  const set = new Set([...state.prefs.revealed_ids, ...dropIds]);
  state.prefs.revealed_ids = Array.from(set);
  await savePrefs();
  renderDropTab();
});

// Add Goal
document.getElementById("addGoalBtn").addEventListener("click", async () => {
  const input = document.getElementById("goalPromptInput");
  const text = input.value.trim();
  if (!text) return;
  if ((state.prefs.goals || []).length >= 5) {
    alert("You can have up to 5 active Yeet Goals at a time. Remove one to add another.");
    return;
  }
  const goal = {
    id: "g_" + Date.now().toString(36),
    prompt: text,
    months: [...state.selectedGoalMonths].sort((a, b) => a - b),
    resolved_destinations: [],
    created_at: new Date().toISOString(),
  };
  state.prefs.goals = [...(state.prefs.goals || []), goal];
  input.value = "";
  state.selectedGoalMonths = [];
  await savePrefs();
  renderGoalsTab();
});

function renderAirlineChip(a) {
  const sel = (state.prefs.airlines || []).includes(a.code);
  return `
    <button type="button" class="chip ${sel ? "selected" : ""}" data-air="${a.code}">
      <span class="airline-icon" style="background:${a.bg}; color:${a.fg};">${a.code}</span>
      <span>${a.name}</span>
    </button>
  `;
}

// Global Settings Modal
function openSettings() {
  document.getElementById("hubInput").value = state.prefs.hub || "ATL";
  document.getElementById("tzDisplay").textContent = `${state.prefs.timezone || DETECTED_TZ} — Mondays & Thursdays`;

  const stopsEl = document.getElementById("stopsChips");
  stopsEl.innerHTML = STOPS_OPTIONS.map(
    (o) => `<button type="button" class="chip ${state.prefs.max_stops === o.key ? "selected" : ""}" data-stop="${o.key}">${o.label}</button>`
  ).join("");
  stopsEl.querySelectorAll("[data-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      stopsEl.querySelectorAll("[data-stop]").forEach((b) => b.classList.remove("selected"));
      btn.classList.add("selected");
    });
  });

  const airEl = document.getElementById("airlineChips");
  airEl.innerHTML = `
    <div class="airline-subhead mono">Major &amp; International (A–Z)</div>
    ${DEAL_AIRLINES.major.map(renderAirlineChip).join("")}
    <div class="airline-subhead mono">Budget — For the Brave (A–Z)</div>
    ${DEAL_AIRLINES.brave.map(renderAirlineChip).join("")}
  `;
  airEl.querySelectorAll("[data-air]").forEach((btn) => {
    btn.addEventListener("click", () => btn.classList.toggle("selected"));
  });

  settingsModal.classList.add("open");
}

document.getElementById("settingsBtn").addEventListener("click", openSettings);
document.getElementById("cancelSettingsBtn").addEventListener("click", () => settingsModal.classList.remove("open"));
document.getElementById("saveSettingsBtn").addEventListener("click", async () => {
  const hub = (document.getElementById("hubInput").value || "ATL").trim().toUpperCase().slice(0, 3);
  const stopBtn = document.querySelector("#stopsChips .chip.selected");
  const max_stops = stopBtn ? stopBtn.dataset.stop : "one_stop";
  const airlines = Array.from(document.querySelectorAll("#airlineChips .chip.selected")).map((b) => b.dataset.air);

  state.prefs = {
    ...state.prefs,
    hub: hub || "ATL",
    max_stops,
    airlines,
    timezone: DETECTED_TZ,
  };
  await savePrefs();
  settingsModal.classList.remove("open");
  await loadData();
  renderCurrentTab();
});

async function savePrefs() {
  if (state.firebaseEnabled && state.user) {
    await setDoc(doc(state.db, "users", state.user.uid), {
      ...state.prefs,
      email: state.user.email,
      updated_at: new Date().toISOString(),
    });
  } else {
    localStorage.setItem("yeet_seat_v2_prefs", JSON.stringify(state.prefs));
  }
}

async function loadData() {
  if (state.firebaseEnabled && state.user) {
    const snap = await getDoc(doc(state.db, "snapshots", state.prefs.hub));
    if (snap.exists()) {
      const data = snap.data();
      state.deals = data.deals || [];
      state.dropIds = data.drop_ids || [];
      state.routesTracked = data.routes_tracked || 0;
    } else {
      state.deals = [];
      state.dropIds = [];
      state.routesTracked = 0;
    }
    try {
      const q = query(collection(state.db, "email_logs"), orderBy("sent_at", "desc"), limit(20));
      const logSnap = await getDocs(q);
      state.emailLogs = logSnap.docs.map((d) => d.data());
    } catch {
      state.emailLogs = [];
    }
    return;
  }

  try {
    const res = await fetch("/sample-deals.json", { cache: "no-store" });
    if (res.ok) {
      const data = await res.json();
      state.deals = data.deals || [];
      state.dropIds = data.drop_ids || [];
    }
  } catch {
    state.deals = [];
  }
}

async function boot() {
  const cfg = window.YEET_FIREBASE_CONFIG || {};
  state.firebaseEnabled = Boolean(cfg.apiKey && cfg.projectId);

  if (!state.firebaseEnabled) {
    const saved = localStorage.getItem("yeet_seat_v2_prefs");
    if (saved) state.prefs = { ...DEFAULT_PREFS, ...JSON.parse(saved) };
    await loadData();
    renderCurrentTab();
    return;
  }

  const app = initializeApp(cfg);
  state.auth = getAuth(app);
  state.db = getFirestore(app);
  const provider = new GoogleAuthProvider();

  document.getElementById("googleSignInBtn").addEventListener("click", async () => {
    document.getElementById("authError").textContent = "";
    try {
      await signInWithPopup(state.auth, provider);
    } catch (err) {
      document.getElementById("authError").textContent = err.message;
    }
  });

  signOutBtn.addEventListener("click", () => signOut(state.auth));

  onAuthStateChanged(state.auth, async (user) => {
    state.user = user;
    if (!user) {
      appShell.classList.add("hidden");
      authGate.classList.remove("hidden");
      return;
    }
    authGate.classList.add("hidden");
    appShell.classList.remove("hidden");
    signOutBtn.classList.remove("hidden");

    try {
      const userSnap = await getDoc(doc(state.db, "users", user.uid));
      if (userSnap.exists()) {
        state.prefs = { ...DEFAULT_PREFS, ...userSnap.data() };
      }
      await loadData();
      renderCurrentTab();
    } catch (err) {
      document.getElementById("authError").textContent =
        "Access denied. This Yeet Seat instance is currently private to its owner.";
      await signOut(state.auth);
    }
  });
}

boot();
