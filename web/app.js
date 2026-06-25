const $ = (id) => document.getElementById(id);
// Null-guarded DOM writers — a missing element (e.g. a panel dropped from the
// page) must never abort the whole refresh with "Cannot set properties of null".
const setText = (id, val) => { const e = $(id); if (e) e.textContent = val; };
const setHtml = (id, val) => { const e = $(id); if (e) e.innerHTML = val; };
const setStyle = (id, prop, val) => { const e = $(id); if (e) e.style[prop] = val; };
const toggleClass = (id, cls, on) => { const e = $(id); if (e) e.classList.toggle(cls, on); };
const levels = ["observe", "pay", "arm", "execute"];
const modeUI = {
  observe: {
    angle: -135,
    profile: "Read-only intelligence",
    description: "The agent watches markets, builds fingerprints and records abstentions.",
    permissions: ["monitor"],
    action: "Refresh intelligence",
  },
  pay: {
    angle: -45,
    profile: "Salary-bounded research",
    description: "The agent may purchase premium x402 evidence within its daily and per-call budget.",
    permissions: ["monitor", "x402"],
    action: "Preview data price",
  },
  arm: {
    angle: 45,
    profile: "One-shot automation",
    description: "Approved intents may become expiring TWAK automations, but cannot execute while stopped.",
    permissions: ["monitor", "x402", "arm"],
    action: "Inspect latest intent",
  },
  execute: {
    angle: 135,
    profile: "TWAK autonomous execution",
    description: "TWAK may sign and process an approved automation. Live authorization is still required.",
    permissions: ["monitor", "x402", "arm", "sign"],
    action: "View execution lock",
  },
};
let state = null;
let riskDirty = false;
let neuralNet = null;
let lastNetworkTitle = "";

function formatRisk(name, value) {
  if (name === "minimum_confidence") return `${Math.round(value * 100)}%`;
  if (name === "max_slippage_bps") return `${value} bps`;
  if (name === "loss_cooldown_minutes") return `${value} min`;
  if (name === "max_open_positions") return `${value}`;
  return `${Number(value).toFixed(name === "max_total_exposure_pct" ? 0 : 2)}%`;
}

function startChainField() {
  const canvas = $("chain-field");
  const context = canvas.getContext("2d");
  const nodes = [];
  function resize() {
    canvas.width = window.innerWidth * devicePixelRatio;
    canvas.height = window.innerHeight * devicePixelRatio;
    context.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
    nodes.length = 0;
    const count = Math.min(85, Math.floor(window.innerWidth / 18));
    for (let i = 0; i < count; i += 1) {
      nodes.push({
        x: Math.random() * window.innerWidth,
        y: Math.random() * window.innerHeight,
        vx: (Math.random() - .5) * .18,
        vy: (Math.random() - .5) * .18,
        pulse: Math.random() * Math.PI * 2,
      });
    }
  }
  function draw(time) {
    context.clearRect(0, 0, window.innerWidth, window.innerHeight);
    nodes.forEach((node, index) => {
      node.x = (node.x + node.vx + window.innerWidth) % window.innerWidth;
      node.y = (node.y + node.vy + window.innerHeight) % window.innerHeight;
      node.pulse += .018;
      for (let next = index + 1; next < nodes.length; next += 1) {
        const other = nodes[next];
        const distance = Math.hypot(node.x - other.x, node.y - other.y);
        if (distance < 135) {
          context.strokeStyle = `rgba(80,230,255,${.11 * (1 - distance / 135)})`;
          context.beginPath();
          context.moveTo(node.x, node.y);
          context.lineTo(other.x, other.y);
          context.stroke();
        }
      }
      const radius = 1.2 + Math.sin(node.pulse) * .55;
      context.fillStyle = index % 5 === 0 ? "rgba(80,230,255,.85)" : "rgba(105,255,173,.65)";
      context.beginPath();
      context.arc(node.x, node.y, radius, 0, Math.PI * 2);
      context.fill();
    });
    requestAnimationFrame(draw);
  }
  window.addEventListener("resize", resize);
  resize();
  requestAnimationFrame(draw);
}

function money(value) { return `$${Number(value || 0).toFixed(2)}`; }
function age(ts) {
  if (!ts) return "No proof yet";
  const seconds = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  return `${Math.floor(seconds / 3600)}h ago`;
}
function toast(message) {
  $("toast").textContent = message;
  $("toast").classList.add("show");
  setTimeout(() => $("toast").classList.remove("show"), 2600);
}
async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "Request failed");
  return body;
}
function statusClass(status) {
  if (status === "block" || status === "offline") return "block";
  if (status === "wait" || status === "stale") return "wait";
  return "pass";
}
function latestTimestamp(items, keys) {
  return items.reduce((best, item) => Math.max(best, ...keys.map(k => Number(item[k] || 0))), 0);
}
function renderNetworkActivity(dash) {
  if (!dash) return;
  const workers = dash.workers || {};
  const scores = workers.scores || [];
  const signals = dash.signals || [];
  const touchesByPair = dash.recent_touches || {};
  const touches = Object.values(touchesByPair).flat();
  const ingest = dash.ingest || {};
  const fp = ingest.fingerprints || {};
  const sig = ingest.signals || {};
  const positions = dash.positions || [];

  if (neuralNet) {
    neuralNet.setData(workers, signals);
    neuralNet.setEdgeCounts(dash.fingerprints || []);
    neuralNet.setContracts(dash.token_contracts || {});
  }
  const neuralTitle = $("neural-title");
  if (neuralTitle) neuralTitle.textContent = `Decision graph · ${scores.length || 0} active coins`;
  const neuralSummary = $("neural-summary");
  if (neuralSummary) {
    const alive = workers.alive_count ?? scores.length ?? 0;
    const total = workers.worker_count ?? workers.registry_count ?? alive;
    neuralSummary.innerHTML = `<span style="color:#69ffad">●</span> ${alive}/${total} workers &nbsp; <span style="color:#50e6ff">→</span> ${sig.dispatched ?? signals.length ?? 0} signals &nbsp; <span style="color:#69ffad">◉</span> ${fp.with_edge ?? 0} edge FPs`;
  }

  const newestSignal = [...signals].sort((a, b) => Number(b.dispatched_at || b.generated_at || 0) - Number(a.dispatched_at || a.generated_at || 0))[0];
  const newestTouch = [...touches].sort((a, b) => Number(b.touch_ts || 0) - Number(a.touch_ts || 0))[0];
  const newestScore = [...scores].sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0))[0];
  const newestPosition = [...positions].sort((a, b) => Number(b.updated_at || b.opened_at || 0) - Number(a.updated_at || a.opened_at || 0))[0];

  const candidates = [
    newestSignal && {type: "Signal", pair: newestSignal.pair, ts: Number(newestSignal.dispatched_at || newestSignal.generated_at || 0), item: newestSignal},
    newestTouch && {type: "Zone touch", pair: newestTouch.pair, ts: Number(newestTouch.touch_ts || 0), item: newestTouch},
    newestScore && {type: "Worker score", pair: newestScore.pair, ts: Number(newestScore.updated_at || 0), item: newestScore},
    newestPosition && {type: "Position", pair: newestPosition.pair, ts: Number(newestPosition.updated_at || newestPosition.opened_at || 0), item: newestPosition},
  ].filter(Boolean).sort((a, b) => b.ts - a.ts);
  const newest = candidates[0];
  const headline = newest
    ? `${newest.type}: ${newest.pair || "network"} · ${ageLabel(Date.now() / 1000 - newest.ts)} ago`
    : "Waiting for network activity";
  if (headline !== lastNetworkTitle) {
    $("loop-headline").textContent = headline;
    lastNetworkTitle = headline;
  }

  const workerStatus = ingest.worker_status || workers.status || "unknown";
  $("loop-status").textContent = `${String(workerStatus).toUpperCase()} / ${scores.length || 0} COINS`;
  $("loop-status").className = `tag loop-tag status-${workerStatus === "online" || workerStatus === "ok" ? "ready" : workerStatus === "stale" || workerStatus === "degraded" ? "waiting" : "blocked"}`;
  $("loop-decision-id").textContent = newest?.pair || "--";
  $("loop-mode").textContent = newest ? `${newest.type} · ${new Date(newest.ts * 1000).toLocaleTimeString()}` : "Ingestion -> fingerprint -> router -> risk -> execution gate";
  $("loop-decision").textContent = newest ? JSON.stringify(newest.item, null, 2) : "No network activity yet.";

  const bullish = scores.filter(s => s.direction === "bullish").length;
  const bearish = scores.filter(s => s.direction === "bearish").length;
  const activeSignals = signals.filter(s => s.dispatch_mode === "paper" || s.dispatch_mode === "live").length;
  const skippedSignals = signals.filter(s => s.dispatch_mode === "skipped").length;
  const recentTouchCount = touches.length;
  const openPositions = positions.filter(p => p.status === "open").length;
  const cards = [
    {label: "Ingestion", status: workerStatus === "online" || workerStatus === "ok" ? "pass" : "wait", value: `${scores.length} coins`, summary: `${fp.total ?? 0} fingerprints · ${fp.with_edge ?? 0} with edge`},
    {label: "Momentum map", status: scores.length ? "pass" : "wait", value: `${bullish} bull / ${bearish} bear`, summary: "Live worker scores from active token threads"},
    {label: "Zone reactions", status: recentTouchCount ? "pass" : "wait", value: `${recentTouchCount} recent`, summary: "Key zone, indicator, candle and price-action touches"},
    {label: "Router dispatch", status: activeSignals ? "pass" : skippedSignals ? "wait" : "wait", value: `${activeSignals} active`, summary: `${skippedSignals} skipped or held after router/risk checks`},
    {label: "Paper positions", status: openPositions ? "pass" : "wait", value: `${openPositions} open`, summary: "Paper stack execution ledger and mark-to-market state"},
    {label: "Execution gate", status: state?.state?.live_execution_authorized ? "pass" : "block", value: state?.state?.live_execution_authorized ? "authorized" : "preview", summary: "TWAK remains the only signer and broadcaster"},
  ];
  $("loop-stages").innerHTML = cards.map((card, index) => `
    <article class="loop-stage status-${statusClass(card.status)}" style="--stage-index:${index}">
      <span>${String(index + 1).padStart(2, "0")} / ${String(card.status).toUpperCase()}</span>
      <strong>${card.label}: ${card.value}</strong>
      <small>${card.summary}</small>
    </article>
  `).join("");
  $("loop-highlights").innerHTML = candidates.slice(0, 8).map(item =>
    `<span>${item.type.toUpperCase()} · ${item.pair || "network"} · ${ageLabel(Date.now() / 1000 - item.ts)} AGO</span>`
  ).join("") || "<span>WAITING FOR ACTIVITY</span>";
}
function render(data) {
  state = data;
  const control = data.state;
  const level = control.autonomy_level;
  const index = levels.indexOf(level);
  const ui = modeUI[level];
  const autonomyPanel = document.querySelector(".autonomy-panel");
  $("autonomy-title").textContent = level[0].toUpperCase() + level.slice(1);
  $("dial-core").textContent = index;
  $("dial-pointer").style.transform = `rotate(${ui.angle}deg)`;
  $("mode-profile").textContent = ui.profile;
  $("mode-description").textContent = ui.description;
  $("mode-action-button").textContent = ui.action;
  autonomyPanel.className = `panel autonomy-panel mode-${level}`;
  document.querySelectorAll(".dial-zone").forEach((button) => {
    button.classList.toggle("active", button.dataset.level === level);
  });
  document.querySelectorAll("#permission-grid [data-permission]").forEach((permission) => {
    const enabled = ui.permissions.includes(permission.dataset.permission);
    const blocked = permission.dataset.permission === "sign" && !control.live_execution_authorized;
    permission.classList.toggle("enabled", enabled && !blocked);
    permission.classList.toggle("blocked", blocked);
    permission.querySelector("b").textContent = blocked ? "LOCKED" : enabled ? "ON" : "OFF";
  });
  $("guardrail-copy").textContent = control.emergency_stop
    ? "Emergency stop active. Arm and execute are blocked."
    : control.live_execution_authorized
      ? "Live authorization present. TWAK remains the sole signer."
      : "Execution boundary active. Execute requires explicit live authorization.";
  $("system-status").classList.add("online");
  $("system-status").innerHTML = `<span></span> ${control.emergency_stop ? "SAFE / STOPPED" : "CONTROL PLANE ONLINE"}`;
  $("daily-salary").textContent = Number(data.salary.daily_salary_usd).toFixed(2);
  $("x402-budget").textContent = `${money(data.salary.x402_remaining_usd)} left`;
  $("execution-budget").textContent = `${money(data.salary.execution_remaining_usd)} left`;
  $("x402-meter").style.width = `${100 * data.salary.x402_remaining_usd / data.salary.x402_daily_cap_usd}%`;
  $("execution-meter").style.width = `${100 * data.salary.execution_remaining_usd / data.salary.execution_daily_cap_usd}%`;
  const competition = data.competition || {};
  // The competition / reserve panel was dropped from index.html (it lives on the
  // wallet/vault page now), so guard every write — these ids may not exist here.
  setText("reserve-floor", money(competition.minimum_reserve_usd));
  setText("reserve-status", competition.reserve_status === "unverified"
    ? "PORTFOLIO VALUE UNVERIFIED"
    : String(competition.reserve_status || "").toUpperCase());
  toggleClass("reserve-card", "unverified", competition.reserve_status === "unverified");
  setText("daily-trades", competition.daily_trade_count);
  setText("daily-trade-target", competition.minimum_daily_trades);
  setText("daily-trade-status", competition.daily_trade_requirement_met
    ? "DAILY REQUIREMENT COMPLETE"
    : `${competition.trades_remaining} TRADE REQUIRED TODAY`);
  setStyle("daily-trade-progress", "width", `${Math.min(
    100,
    100 * competition.daily_trade_count / competition.minimum_daily_trades,
  )}%`);
  toggleClass("daily-trade-card", "satisfied", competition.daily_trade_requirement_met);
  if (!riskDirty) {
    document.querySelectorAll("[data-risk]").forEach((input) => {
      const name = input.dataset.risk;
      input.value = data.risk[name];
      document.querySelector(`[data-output="${name}"]`).textContent = formatRisk(
        name,
        data.risk[name],
      );
    });
  }
  $("wallet").textContent = `${control.wallet_address.slice(0, 6)}…${control.wallet_address.slice(-4)}`;
  const actions = data.route.action_counts || {};
  $("route-count").textContent = Object.values(actions).reduce((a, b) => a + b, 0);
  const reasons = data.route.reason_counts || {};
  const filtered = actions.suppress || 0;
  const reasonLabels = {
    strategy_policy_quarantine: "quarantined",
    trading_skill_disabled: "skill disabled",
    nonpositive_context_score: "weak context",
    no_context_fingerprint: "no fingerprint",
  };
  const reasonText = Object.entries(reasons)
    .filter(([reason]) => reason !== "eligible")
    .sort((a, b) => b[1] - a[1])
    .map(([reason, count]) => `${count} ${reasonLabels[reason] || reason.replaceAll("_", " ")}`)
    .join(" · ");
  $("route-detail").textContent = filtered
    ? `${filtered} filtered: ${reasonText}`
    : Object.entries(actions).map(([action, count]) => `${count} ${action}`).join(" · ") || "No snapshot";
  $("intent-count").textContent = data.route.trade_intent_count;
  const heartbeat = data.heartbeats[0];
  $("heartbeat-status").textContent = heartbeat?.signed ? "SIGNED" : "UNSIGNED";
  $("heartbeat-age").textContent = age(heartbeat?.created_at);
  $("proof-signer").textContent = heartbeat?.address || control.wallet_address;
  $("proof-id").textContent = heartbeat?.heartbeat_id || "--";
  $("proof-signature").textContent = heartbeat?.signature || "No signature";
  if (data.intents.length) {
    $("passport-empty").classList.add("hidden");
    $("passport-data").classList.remove("hidden");
    $("passport-data").textContent = JSON.stringify(data.intents[0], null, 2);
  }
  $("emergency-stop").textContent = control.emergency_stop ? "Release stop" : "Emergency stop";
  $("ledger").innerHTML = data.ledger.length
    ? data.ledger.map((entry) => `<div class="ledger-row"><time>${new Date(entry.timestamp * 1000).toISOString().slice(0,19)}Z</time><strong>${entry.type}</strong><span>${JSON.stringify(entry.metadata)}</span></div>`).join("")
    : `<div class="empty-state"><p>No control-plane events yet.</p></div>`;
}
async function refresh() {
  try { render(await api("/api/state")); }
  catch (error) { toast(error.message); }
}
document.querySelectorAll(".dial-zone").forEach((button) => {
  button.addEventListener("click", async () => {
    const dial = $("rotary-dial");
    const target = button.dataset.level;
    // The dial level also drives the on-chain broadcast switch
    // (live_broadcast_armed): arm/execute → ARMED, observe/pay → disarmed.
    const wantArm = target === "arm" || target === "execute";
    // Confirm BEFORE moving the pointer so a cancel leaves the dial untouched.
    if (wantArm &&
        !confirm("ARM live broadcast? This lets the agent send REAL on-chain BSC trades with real money.")) {
      return;  // user cancelled — no autonomy/arming change, pointer stays put
    }
    dial.classList.add("turning");
    setStyle("dial-pointer", "transform", `rotate(${modeUI[target].angle}deg)`);
    try {
      // For execute, authorize live execution first, then arm broadcast.
      if (target === "execute") {
        await api("/api/live-authorization", {
          method: "POST",
          body: JSON.stringify({ authorized: true }),
        });
      }
      await api("/api/live-trading/auto-signal", {
        method: "POST",
        body: JSON.stringify({ live_broadcast_armed: wantArm }),
      });
      await api("/api/autonomy", { method: "POST", body: JSON.stringify({ level: target }) });
      toast(`Autonomy set to ${target}${wantArm ? " · broadcast ARMED" : " · broadcast disarmed"}`);
      refresh();
    } catch (error) {
      toast(error.message);
      if (state) setStyle("dial-pointer", "transform", `rotate(${modeUI[state.state.autonomy_level].angle}deg)`);
    } finally {
      setTimeout(() => dial.classList.remove("turning"), 780);
    }
  });
});
$("mode-action-button").addEventListener("click", () => {
  const level = state?.state?.autonomy_level || "observe";
  if (level === "observe") return refresh();
  if (level === "pay") {
    $("x402-url").focus();
    document.querySelector(".intel-market").scrollIntoView({ behavior: "smooth" });
    return;
  }
  if (level === "arm") {
    document.querySelector(".passport").scrollIntoView({ behavior: "smooth" });
    return;
  }
  toast("Execution is locked until explicit live authorization");
});
$("sign-heartbeat").addEventListener("click", async () => {
  $("sign-heartbeat").textContent = "Signing…";
  try {
    await api("/api/heartbeat", { method: "POST", body: JSON.stringify({ sign: true }) });
    toast("TWAK heartbeat signed");
    refresh();
  } catch (error) { toast(error.message); }
  finally { $("sign-heartbeat").textContent = "Sign now"; }
});
$("emergency-stop").addEventListener("click", async () => {
  try {
    await api("/api/emergency-stop", { method: "POST", body: JSON.stringify({ active: !state.state.emergency_stop }) });
    toast(state.state.emergency_stop ? "Emergency stop released" : "Emergency stop activated");
    refresh();
  } catch (error) { toast(error.message); }
});
$("quote-x402").addEventListener("click", async () => {
  const url = $("x402-url").value.trim();
  if (!url) return toast("Enter an HTTPS x402 endpoint");
  $("quote-x402").textContent = "Quoting…";
  try {
    const quote = await api("/api/x402/quote", {
      method: "POST",
      body: JSON.stringify({ url }),
    });
    $("x402-result").textContent = JSON.stringify(quote, null, 2);
    toast(`TWAK found ${(quote.accepts || []).length} payment route(s)`);
    refresh();
  } catch (error) {
    $("x402-result").textContent = error.message;
    toast(error.message);
  } finally {
    $("quote-x402").textContent = "Preview data price";
  }
});
document.querySelectorAll("[data-risk]").forEach((input) => {
  input.addEventListener("input", () => {
    riskDirty = true;
    input.closest(".risk-control").classList.add("dirty");
    document.querySelector(`[data-output="${input.dataset.risk}"]`).textContent =
      formatRisk(input.dataset.risk, Number(input.value));
    $("risk-save-status").textContent = "UNSAVED RISK CHANGES";
    $("risk-save-status").classList.add("dirty");
  });
});
$("save-risk")?.addEventListener("click", async () => {
  const updates = {};
  document.querySelectorAll("[data-risk]").forEach((input) => {
    updates[input.dataset.risk] = Number(input.value);
  });
  $("save-risk").textContent = "Committing…";
  try {
    await api("/api/risk", { method: "POST", body: JSON.stringify(updates) });
    riskDirty = false;
    document.querySelectorAll(".risk-control").forEach((control) => control.classList.remove("dirty"));
    $("risk-save-status").textContent = "SAVED POLICY ACTIVE";
    $("risk-save-status").classList.remove("dirty");
    toast("Risk policy committed to the control plane");
    refresh();
  } catch (error) {
    toast(error.message);
  } finally {
    $("save-risk").textContent = "Commit risk policy";
  }
});
function ageLabel(s) {
  if (s === null || s === undefined) return "?";
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  if (s < 86400) return `${Math.floor(s / 3600)}h`;
  return `${Math.floor(s / 86400)}d`;
}
function ingestClass(ageS) {
  if (ageS === null || ageS === undefined || ageS >= 3600) return "offline";
  if (ageS >= 600) return "stale";
  return "fresh";
}
async function refreshIngest() {
  try {
    const data = await api("/api/ingest/status");
    const worker = $("ingest-worker");
    if (worker) {
      worker.className = `ingest-worker ${data.worker_status}`;
      worker.querySelector("span").textContent = `INGEST · ${data.worker_status.toUpperCase()}`;
    }
    const fpStat = $("ingest-fp-stat");
    if (fpStat) {
      fpStat.textContent = `${data.fingerprints.total} fp · ${data.fingerprints.with_edge} edge`;
    }
    const sigStat = $("ingest-sig-stat");
    if (sigStat) {
      sigStat.textContent = data.signals.pending > 0
        ? `${data.signals.pending} pending`
        : `${data.signals.dispatched} dispatched`;
    }
    const pairs = $("ingest-pairs");
    if (pairs && data.pairs.length) {
      pairs.innerHTML = data.pairs.map((p) => {
        const cls = ingestClass(p.age_s);
        return `<div class="ingest-pair-badge ${cls}">` +
          `<i class="pair-dot"></i>` +
          `<span class="pair-name">${p.pair}</span>` +
          `<span class="pair-tf">${p.timeframe}</span>` +
          `<span class="pair-age">${ageLabel(p.age_s)}</span>` +
          `</div>`;
      }).join("");
    }
  } catch (_) { /* ingest bar is non-critical */ }
}
async function refreshNetworkActivity() {
  try {
    renderNetworkActivity(await api("/api/stacks/dashboard"));
  } catch (_) { /* activity panel is non-critical */ }
}
function startNeuralTradeIntelligence() {
  const canvas = $("neural-net");
  if (!canvas || !window.TwakNeuralNet) return;
  neuralNet = new window.TwakNeuralNet(canvas, {
    height: 460,
    onPairClick(pair) {
      openCoinModal(pair);
    },
  });
  neuralNet.start();
}

// ── In-page coin / token detail modal (decision graph) ──────────────────────
function _coinAge(s) {
  if (s == null) return "—";
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  return `${Math.round(s / 3600)}h`;
}
async function openCoinModal(pair) {
  const modal = $("coin-modal");
  if (!modal) return;
  $("coin-modal-title").textContent = pair;
  $("coin-modal-subtitle").textContent = "Loading fingerprint data…";
  $("coin-modal-content").innerHTML =
    '<div style="color:var(--muted);font:9px ui-monospace,monospace;padding:20px 0 10px">Fetching…</div>';
  modal.classList.add("open");
  try {
    const data = await api(`/api/fingerprints/detail?pair=${encodeURIComponent(pair)}`);
    const fps = data.fingerprints || [];
    const touches = data.recent_touches || [];
    const health = data.health || null;
    const zones = data.liquidity_zones || [];

    let healthBadge = "";
    if (health && health.state && health.state !== "unknown") {
      const hc = health.state === "healthy" ? "var(--green)" : health.state === "degraded" ? "var(--amber)" : "var(--red)";
      const reasons = (health.reasons || []).map(r => r.replace(/_/g, " ")).join(" · ");
      healthBadge = `<span style="font:700 8px ui-monospace,monospace;color:${hc};border:1px solid ${hc};border-radius:3px;padding:2px 7px" title="${reasons}">HEALTH: ${health.state.toUpperCase()}</span>`;
    }
    $("coin-modal-subtitle").innerHTML =
      `${fps.length} fingerprints · ${data.with_edge ?? 0} with edge · ${touches.length} recent touches${zones.length ? ` · ${zones.length} liquidity zones` : ""} &nbsp; ${healthBadge}`;

    const fpRows = [...fps]
      .sort((a, b) => Math.abs(b.directional_edge || 0) - Math.abs(a.directional_edge || 0))
      .slice(0, 40)
      .map(f => {
        const edge = f.directional_edge || 0;
        const ec = f.has_edge ? (Math.abs(edge) >= 0.15 ? "var(--green)" : "var(--amber)") : "var(--muted)";
        let patterns = "—";
        try {
          const p = JSON.parse(f.top_patterns || "[]");
          if (Array.isArray(p)) patterns = p.slice(0, 3).join(", ");
        } catch (_) { /* keep dash */ }
        return `<tr>
          <td style="color:var(--cyan);font-size:9px">${f.timeframe}</td>
          <td style="font-size:9px">${(f.level_type || "").replace(/_/g, " ")}</td>
          <td style="color:${ec};font-weight:700">${edge >= 0 ? "+" : ""}${(edge * 100).toFixed(1)}%</td>
          <td style="color:var(--muted)">${(f.sample_count || 0).toLocaleString()}</td>
          <td>${(((f.bounce_bullish_rate || 0) + (f.breakout_bullish_rate || 0)) * 100).toFixed(0)}%</td>
          <td>${(((f.bounce_bearish_rate || 0) + (f.breakout_bearish_rate || 0)) * 100).toFixed(0)}%</td>
          <td style="font-size:8px;color:var(--muted)">${patterns.replace(/_/g, " ")}</td>
          <td>${f.has_edge ? '<span style="color:var(--green);font-weight:700">✓</span>' : "—"}</td>
        </tr>`;
      }).join("") || '<tr><td colspan="8" style="text-align:center;color:var(--muted)">No fingerprints</td></tr>';

    const touchRows = touches.slice(0, 20).map(t => {
      const ago = t.touch_ts ? Math.round(Date.now() / 1000 - t.touch_ts) : null;
      const outColor = t.outcome === "bounce_bullish" ? "var(--green)" : t.outcome === "bounce_bearish" ? "var(--red)" : "var(--muted)";
      return `<tr>
        <td style="color:var(--muted);font-size:9px">${ago != null ? _coinAge(ago) + " ago" : "—"}</td>
        <td style="font-size:9px;color:var(--cyan)">${(t.level_type || "").replace(/_/g, " ")}</td>
        <td style="font-size:9px">${t.timeframe || "—"}</td>
        <td style="font-size:9px">${t.candle_pattern && t.candle_pattern !== "none" ? t.candle_pattern.replace(/_/g, " ") : "—"}</td>
        <td style="font-size:9px;color:var(--muted)">${t.regime || "—"}</td>
        <td style="color:${outColor};font-size:9px">${t.outcome ? t.outcome.replace(/_/g, " ") : "pending"}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">No recent touches</td></tr>';

    let zonesHtml = "";
    if (zones.length) {
      const zRows = zones.slice(0, 12).map(z => {
        const kc = z.kind === "pivot" ? "var(--cyan)" : "var(--green)";
        const tfs = Array.isArray(z.timeframes) ? z.timeframes.join(" ") : "—";
        return `<tr>
          <td style="color:${kc};font-size:9px">${(z.kind || "—").toUpperCase()}</td>
          <td style="font-size:9px">${Number(z.center_price || 0).toPrecision(6)}</td>
          <td style="font-size:8px;color:var(--muted)">${Number(z.lower || 0).toPrecision(5)} – ${Number(z.upper || 0).toPrecision(5)}</td>
          <td style="font-size:8px;color:var(--cyan)">${tfs}</td>
          <td style="font-size:9px">${z.confluence_count ?? "—"}</td>
          <td style="font-size:9px">${(z.touch_count ?? 0).toLocaleString()}</td>
          <td style="font-size:9px">${z.reaction_rate != null ? (z.reaction_rate * 100).toFixed(0) + "%" : "—"}</td>
        </tr>`;
      }).join("");
      zonesHtml = `
        <p class="eyebrow" style="margin:24px 0 8px">COINTOPOGRAPHY · ACTIVE LIQUIDITY ZONES (${zones.length})</p>
        <div class="data-table wide-table" style="margin-bottom:24px">
          <table>
            <thead><tr><th>Kind</th><th>Center</th><th>Range</th><th>TFs</th><th>Confluence</th><th>Touches</th><th>React%</th></tr></thead>
            <tbody>${zRows}</tbody>
          </table>
        </div>`;
    }

    $("coin-modal-content").innerHTML = `
      ${zonesHtml}
      <p class="eyebrow" style="margin-bottom:8px">FINGERPRINT DATABASE (${fps.length} total)</p>
      <div class="data-table wide-table" style="margin-bottom:24px">
        <table>
          <thead><tr><th>TF</th><th>Level Type</th><th>Edge%</th><th>Samples</th><th>Bull%</th><th>Bear%</th><th>Top Patterns</th><th>Has Edge</th></tr></thead>
          <tbody>${fpRows}</tbody>
        </table>
      </div>
      <p class="eyebrow" style="margin-bottom:8px">RECENT LEVEL TOUCHES (last 20)</p>
      <div class="data-table wide-table">
        <table>
          <thead><tr><th>Age</th><th>Level Type</th><th>TF</th><th>Pattern</th><th>Regime</th><th>Outcome</th></tr></thead>
          <tbody>${touchRows}</tbody>
        </table>
      </div>`;
  } catch (e) {
    $("coin-modal-subtitle").textContent = "Error loading data";
    $("coin-modal-content").innerHTML = `<p style="color:var(--red);font:9px ui-monospace,monospace">${e.message}</p>`;
  }
}
function closeCoinModal() {
  const modal = $("coin-modal");
  if (modal) modal.classList.remove("open");
}
$("coin-modal-close")?.addEventListener("click", closeCoinModal);
$("coin-modal")?.addEventListener("click", e => { if (e.target === $("coin-modal")) closeCoinModal(); });
document.addEventListener("keydown", e => { if (e.key === "Escape") closeCoinModal(); });

// ---------------------------------------------------------------------------
// Competition registration + service-health status strip and foreground alert.
// ---------------------------------------------------------------------------
let _alertSignature = "";          // last shown alert, to avoid re-popping identical alerts
let _alertDismissed = "";          // signature the user dismissed
let _regToastShown = false;        // one-time "registered" confirmation

function showForegroundAlert(signature, severity, title, text) {
  if (signature === _alertDismissed) return;          // user dismissed this exact alert
  const el = $("foreground-alert");
  if (!el) return;
  $("fg-alert-title").textContent = title;
  $("fg-alert-text").textContent = text;
  $("fg-alert-icon").textContent = severity === "critical" ? "!" : "▲";
  el.dataset.severity = severity;
  el.hidden = false;
  if (signature !== _alertSignature) {
    el.classList.remove("pulse"); void el.offsetWidth; el.classList.add("pulse");
    _alertSignature = signature;
  }
}
function clearForegroundAlert() {
  const el = $("foreground-alert");
  if (el) el.hidden = true;
  _alertSignature = "";
  _alertDismissed = "";
}
$("fg-alert-dismiss")?.addEventListener("click", () => {
  _alertDismissed = _alertSignature;
  $("foreground-alert").hidden = true;
});

async function refreshRegistration() {
  try {
    const reg = await api("/api/competition/registration");
    const chip = $("registration-chip");
    const value = $("registration-value");
    const link = $("registration-link");
    if (!reg.found) {
      chip.dataset.state = "bad";
      value.textContent = "NOT REGISTERED — action required";
      link.hidden = true;
      showForegroundAlert("reg-missing", "critical", "Competition registration missing",
        "No registration receipt found (.env.registration). Register before the deadline.");
      return;
    }
    if (reg.registered) {
      chip.dataset.state = "ok";
      const left = reg.days_left != null ? ` · ${reg.days_left}d to deadline` : "";
      const who = reg.participant ? `${reg.participant.slice(0, 6)}…${reg.participant.slice(-4)}` : "";
      value.textContent = `REGISTERED ${who}${left}`;
      if (reg.explorer) { link.href = reg.explorer; link.hidden = false; }
      if (!_regToastShown) { toast(`Competition registered ✓ ${who}`); _regToastShown = true; }
      // Deadline warning if under 1 day out.
      if (reg.days_left != null && reg.days_left <= 1) {
        showForegroundAlert("reg-deadline", "critical", "Competition deadline imminent",
          `Registration deadline is in ${reg.days_left} day(s).`);
      }
    } else {
      chip.dataset.state = "bad";
      value.textContent = "REGISTRATION INCOMPLETE";
      showForegroundAlert("reg-incomplete", "critical", "Registration incomplete",
        "The registration receipt does not confirm a successful registration.");
    }
  } catch (e) {
    const chip = $("registration-chip");
    if (chip) { chip.dataset.state = "warn"; }
    const v = $("registration-value"); if (v) v.textContent = "registration status unavailable";
  }
}

async function refreshServiceHealth() {
  try {
    const h = await api("/api/service-health");
    const chip = $("health-chip");
    const value = $("health-value");
    if (!h.available) {
      chip.dataset.state = "warn";
      value.textContent = "watchdog has not reported yet";
      return;
    }
    const services = h.services || [];
    const down = services.filter(s => !s.healthy);
    const restarts = (h.actions || []).filter(a => a.action === "restart" && a.rc === 0);
    const escalations = h.escalations || [];
    const ca = h.claude_auth || {};
    const df = h.data_freshness || {};

    // Live candle feed: alert when enabled pairs stop updating in sqlite.
    if (df.available && !df.all_fresh) {
      const pairs = df.stale_pairs || [];
      showForegroundAlert("feed-stale-" + pairs.slice(0, 6).join(","),
        pairs.length >= 3 ? "critical" : "warning",
        `${df.stale_count} live feed(s) stale`,
        `${pairs.slice(0, 8).join(", ")}${pairs.length > 8 ? " …" : ""} stopped updating. Ingestion may need attention.`);
    } else if (_alertSignature.startsWith("feed-stale-")) {
      clearForegroundAlert();
    }

    // Claude OAuth: alert on a real re-login requirement or unavailability.
    if (ca.status === "login_required") {
      showForegroundAlert("claude-login", "critical", "Claude AI re-login required",
        (ca.detail || "OAuth session expired.") + " Run `claude login` on the host.");
    } else if (ca.status === "unavailable") {
      showForegroundAlert("claude-unavail", "warning", "Claude AI unavailable",
        ca.detail || "The AI router is falling back to rule-based decisions.");
    } else if (_alertSignature === "claude-login" || _alertSignature === "claude-unavail") {
      clearForegroundAlert();   // Claude recovered
    }

    // Gemini (agy) backup brain — warn if it needs re-login (Claude is primary,
    // so this is a warning, not critical). Surfaces full AI-redundancy issues.
    const ag = h.agy_auth || {};
    if (ag.status === "login_required") {
      showForegroundAlert("gemini-login", "warning", "Gemini backup AI re-login needed",
        (ag.detail || "Run `agy -p \"hi\"` on the host to restore AI redundancy."));
    } else if (ag.status === "unavailable") {
      showForegroundAlert("gemini-unavail", "warning", "Gemini backup AI unavailable",
        ag.detail || "Only Claude is covering the router right now.");
    } else if (_alertSignature === "gemini-login" || _alertSignature === "gemini-unavail") {
      clearForegroundAlert();   // Gemini recovered
    }

    if (h.stale) {
      chip.dataset.state = "warn";
      value.textContent = `watchdog stale (${Math.round((h.age_seconds || 0) / 60)}m) — may be down`;
      showForegroundAlert("wd-stale", "warning", "Watchdog not reporting",
        "The service watchdog hasn't reported in over 5 minutes; it may be down.");
      return;
    }
    const claudeBad = ca.status === "login_required" || ca.status === "unavailable";
    const feedBad = df.available && !df.all_fresh;
    if (h.all_healthy) {
      chip.dataset.state = "ok";
      const extra = restarts.length ? ` · ${restarts.length} auto-recovered` : "";
      const cnote = ca.status === "refreshed" ? " · Claude token refreshed" : "";
      const fnote = df.available ? ` · ${df.checked} feeds fresh` : "";
      value.textContent = `ALL ${services.length} HEALTHY${extra}${cnote}${fnote}`;
      // Only clear an alert that belonged to service health.
      if (_alertSignature.startsWith("svc-") || _alertSignature === "wd-stale") clearForegroundAlert();
      return;
    }
    chip.dataset.state = "bad";
    const names = down.map(s => s.unit.replace("twakai-", "").replace(".service", "").replace(".timer", ""));
    if (!down.length && feedBad) {
      // Services up; the live data feed is the problem (alert already shown above).
      value.textContent = `${df.stale_count} FEED(S) STALE: ${(df.stale_pairs || []).slice(0, 4).join(", ")}`;
      return;
    }
    if (!down.length && claudeBad) {
      // Services are fine; Claude auth is the problem (alert already shown above).
      value.textContent = `Claude AI ${ca.status === "login_required" ? "RE-LOGIN NEEDED" : "UNAVAILABLE"}`;
      return;
    }
    const claudeSuffix = claudeBad ? ", Claude AI" : "";
    value.textContent = `${down.length} DOWN: ${names.join(", ")}${claudeSuffix}`;
    const escNote = escalations.length ? " Agent escalation in progress." : " Auto-restart attempted.";
    const sig = "svc-" + names.sort().join(",");
    showForegroundAlert(sig, down.some(s => s.critical) ? "critical" : "warning",
      `${down.length} service(s) down`,
      `${names.join(", ")} not healthy.${escNote}`);
  } catch (e) {
    const chip = $("health-chip");
    if (chip) chip.dataset.state = "warn";
    const v = $("health-value"); if (v) v.textContent = "service health unavailable";
  }
}

function refreshStatusStrip() { refreshRegistration(); refreshServiceHealth(); }

startChainField();
startNeuralTradeIntelligence();
refresh();
refreshIngest();
refreshNetworkActivity();
refreshStatusStrip();
setInterval(refresh, 15000);
setInterval(refreshIngest, 30000);
setInterval(refreshNetworkActivity, 2000);
setInterval(refreshStatusStrip, 30000);
