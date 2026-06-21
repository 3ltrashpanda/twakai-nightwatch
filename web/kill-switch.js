(function () {
  // ── Canvas wireframe sphere ─────────────────────────────────────────────────
  function startSphere(canvas) {
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    const CX = W / 2, CY = H / 2;
    const R = W * 0.38;
    const FOV = 4.5;
    const SEG = 64;
    const LATS = [-65, -38, -18, 0, 18, 38, 65].map((d) => (d * Math.PI) / 180);
    const LNG_N = 11;
    let rotY = 0, glitch = 0;

    function project(lat, lng, ry, rx) {
      const x0 = Math.cos(lat) * Math.cos(lng);
      const y0 = Math.sin(lat);
      const z0 = Math.cos(lat) * Math.sin(lng);
      const cy = Math.cos(ry), sy = Math.sin(ry);
      const x1 = x0 * cy - z0 * sy, z1 = x0 * sy + z0 * cy;
      const cx = Math.cos(rx), sx = Math.sin(rx);
      const y1 = y0 * cx - z1 * sx, z2 = y0 * sx + z1 * cx;
      const sc = FOV / (FOV + z2 + 1);
      return { x: CX + x1 * R * sc, y: CY + y1 * R * sc, z: z2 };
    }

    function arc(pts, color, lw) {
      ctx.lineWidth = lw;
      for (let i = 0; i < pts.length - 1; i++) {
        const a = pts[i], b = pts[i + 1];
        const alpha = 0.04 + Math.max(0, ((a.z + b.z) * 0.5 + 1) * 0.26);
        ctx.strokeStyle = color.replace("_A_", alpha.toFixed(2));
        ctx.beginPath();
        ctx.moveTo(a.x, a.y);
        ctx.lineTo(b.x, b.y);
        ctx.stroke();
      }
    }

    function frame(ts) {
      if (!document.body.contains(canvas)) return;
      rotY = ts * 0.00046;
      const rx = 0.34 + Math.sin(ts * 0.00027) * 0.075;
      ctx.clearRect(0, 0, W, H);

      // Ambient glow behind sphere
      const grd = ctx.createRadialGradient(CX, CY, 0, CX, CY, R * 0.7);
      grd.addColorStop(0, "rgba(105,255,173,0.055)");
      grd.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = grd;
      ctx.fillRect(0, 0, W, H);

      // Latitude rings
      for (const lat of LATS) {
        const pts = Array.from({ length: SEG + 1 }, (_, i) =>
          project(lat, (i / SEG) * Math.PI * 2, rotY, rx));
        const isEq = Math.abs(lat) < 0.01;
        arc(pts, isEq ? "rgba(105,255,173,_A_)" : "rgba(80,230,255,_A_)", isEq ? 1.5 : 0.75);
      }

      // Longitude lines
      for (let l = 0; l < LNG_N; l++) {
        const lng = (l / LNG_N) * Math.PI * 2;
        const pts = Array.from({ length: SEG + 1 }, (_, i) =>
          project((i / SEG - 0.5) * Math.PI, lng, rotY, rx));
        arc(pts, l % 2 === 0 ? "rgba(105,255,173,_A_)" : "rgba(80,230,255,_A_)", 0.65);
      }

      // Satellite A — green, equatorial-ish
      const sa = project(Math.sin(ts * 0.00078) * 0.6, ts * 0.00185, rotY, rx);
      const aa = Math.max(0.12, (sa.z + 1) * 0.5);
      ctx.shadowColor = "rgba(105,255,173,0.9)";
      ctx.shadowBlur = 10 * aa;
      ctx.fillStyle = `rgba(105,255,173,${(0.5 + aa * 0.5).toFixed(2)})`;
      ctx.beginPath(); ctx.arc(sa.x, sa.y, 2.6, 0, Math.PI * 2); ctx.fill();

      // Satellite B — cyan, polar orbit
      const sb = project(-Math.sin(ts * 0.00062) * 0.55, ts * 0.00128 + 2.27, rotY, rx);
      const ab = Math.max(0.08, (sb.z + 1) * 0.5);
      ctx.shadowColor = "rgba(80,230,255,0.8)";
      ctx.shadowBlur = 8 * ab;
      ctx.fillStyle = `rgba(80,230,255,${(0.35 + ab * 0.45).toFixed(2)})`;
      ctx.beginPath(); ctx.arc(sb.x, sb.y, 1.9, 0, Math.PI * 2); ctx.fill();

      // Core pulse
      ctx.shadowColor = "rgba(105,255,173,0.9)";
      ctx.shadowBlur = 18;
      ctx.fillStyle = "rgba(105,255,173,0.95)";
      ctx.beginPath(); ctx.arc(CX, CY, 3, 0, Math.PI * 2); ctx.fill();
      ctx.shadowBlur = 0;

      // Periodic glitch flash
      glitch++;
      if (glitch > 310 && glitch < 315) {
        ctx.fillStyle = `rgba(255,82,99,${(0.055 - (glitch - 310) * 0.01).toFixed(3)})`;
        ctx.fillRect(0, 0, W, H);
      }
      if (glitch > 490) glitch = 0;

      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  // ── Header DOM assembly ─────────────────────────────────────────────────────
  function createSphere() {
    const node = document.createElement("div");
    node.className = "world-stage";
    node.setAttribute("aria-label", "TwakAI execution field globe");
    node.innerHTML = `
      <canvas id="sphere-canvas" width="260" height="260" aria-hidden="true"></canvas>
      <div class="world-label">TWAK EXECUTION FIELD</div>`;
    return node;
  }

  function headerDeck() {
    const header = document.querySelector("header");
    if (!header) return document.body;

    let deck = header.querySelector(".header-ops");
    if (!deck) {
      deck = document.createElement("div");
      deck.className = "header-ops";
      header.appendChild(deck);
    }

    let sphere = header.querySelector(".world-stage");
    if (!sphere) sphere = createSphere();
    if (!deck.contains(sphere)) deck.appendChild(sphere);

    const canvas = sphere.querySelector("#sphere-canvas");
    if (canvas && !canvas._sphereStarted) {
      canvas._sphereStarted = true;
      startSphere(canvas);
    }

    const status = header.querySelector(".status-pill");
    if (status && !deck.contains(status)) deck.appendChild(status);

    return deck;
  }

  // ── Kill switch widget ──────────────────────────────────────────────────────
  function createWidget() {
    if (document.getElementById("global-kill-switch")) return;
    const node = document.createElement("aside");
    node.id = "global-kill-switch";
    node.className = "global-kill-switch loading";
    node.innerHTML = `
      <div class="kill-shell">
        <div class="kill-core">
          <span class="kill-eyebrow">GLOBAL KILL SWITCH</span>
          <strong id="global-kill-title">SYNCING</strong>
          <small id="global-kill-copy">Reading live and paper stops...</small>
        </div>
        <div class="kill-buttons">
          <button id="global-live-kill" class="live-kill" type="button">LIVE STOP</button>
          <button id="global-paper-kill" class="paper-kill" type="button">PAPER STOP</button>
        </div>
      </div>`;
    headerDeck().appendChild(node);
    document.getElementById("global-live-kill").addEventListener("click", toggleLive);
    document.getElementById("global-paper-kill").addEventListener("click", togglePaper);
  }

  async function api(path, options) {
    const response = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "Request failed");
    return body;
  }

  async function refresh() {
    createWidget();
    try {
      const [control, lab] = await Promise.all([api("/api/state"), api("/api/lab")]);
      const liveStopped = Boolean(control.state?.emergency_stop);
      const paperStopped = Boolean(lab.paper_trading?.settings?.paper_kill_switch);
      const widget = document.getElementById("global-kill-switch");
      widget.classList.toggle("live-stopped", liveStopped);
      widget.classList.toggle("paper-stopped", paperStopped);
      widget.classList.toggle("all-clear", !liveStopped && !paperStopped);
      widget.classList.remove("loading");
      document.getElementById("global-live-kill").textContent = liveStopped ? "RELEASE LIVE" : "LIVE STOP";
      document.getElementById("global-paper-kill").textContent = paperStopped ? "RELEASE PAPER" : "PAPER STOP";
      document.getElementById("global-kill-title").textContent = liveStopped
        ? "LIVE LOCKED" : paperStopped ? "PAPER LOCKED" : "SYSTEM ARMED";
      document.getElementById("global-kill-copy").textContent = liveStopped
        ? "Live execution is blocked by emergency stop."
        : paperStopped
          ? "Paper opens and monitor starts are blocked."
          : "Live and paper stops are released.";
      window.dispatchEvent(new CustomEvent("nightwatch-kill-state", {
        detail: { liveStopped, paperStopped, control, lab },
      }));
    } catch (error) {
      const widget = document.getElementById("global-kill-switch");
      if (widget) {
        widget.classList.add("loading");
        document.getElementById("global-kill-title").textContent = "KILL STATE UNKNOWN";
        document.getElementById("global-kill-copy").textContent = error.message;
      }
    }
  }

  async function toggleLive() {
    const stopped = document.getElementById("global-kill-switch").classList.contains("live-stopped");
    await api("/api/emergency-stop", { method: "POST", body: JSON.stringify({ active: !stopped }) });
    refresh();
  }

  async function togglePaper() {
    const stopped = document.getElementById("global-kill-switch").classList.contains("paper-stopped");
    await api("/api/paper-trading/kill-switch", { method: "POST", body: JSON.stringify({ active: !stopped }) });
    refresh();
  }

  document.addEventListener("DOMContentLoaded", () => {
    createWidget();
    refresh();
    setInterval(refresh, 15000);
  });
})();
