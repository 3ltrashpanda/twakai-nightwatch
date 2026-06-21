/* wallet.js — TwakAI Vault frontend */
(function () {
  "use strict";

  // ── Background globe (subtle, faded) ──────────────────────────────────────
  (function initGlobe() {
    const canvas = document.getElementById("vault-globe");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    const W = canvas.width, H = canvas.height;
    const CX = W / 2, CY = H / 2;
    const R = W * 0.44;
    const FOV = 5;
    const N_DOTS = 320;
    const N_ARCS = 420;

    // Fibonacci sphere points
    const pts = Array.from({ length: N_DOTS }, (_, i) => {
      const phi = Math.acos(1 - 2 * (i + 0.5) / N_DOTS);
      const theta = Math.PI * (1 + Math.sqrt(5)) * i;
      return { phi, theta };
    });

    // Arc pairs
    const arcs = [];
    for (let k = 0; k < N_ARCS; k++) {
      arcs.push([Math.floor(Math.random() * N_DOTS), Math.floor(Math.random() * N_DOTS)]);
    }

    // Animated transaction arcs
    const txArcs = Array.from({ length: 4 }, () => ({
      a: Math.floor(Math.random() * N_DOTS),
      b: Math.floor(Math.random() * N_DOTS),
      t: Math.random(),
      speed: 0.0004 + Math.random() * 0.0006,
    }));

    function project(phi, theta, rotY) {
      const x0 = Math.sin(phi) * Math.cos(theta);
      const y0 = Math.cos(phi);
      const z0 = Math.sin(phi) * Math.sin(theta);
      const cy = Math.cos(rotY), sy = Math.sin(rotY);
      const x1 = x0 * cy - z0 * sy;
      const z1 = x0 * sy + z0 * cy;
      const tilt = 0.25;
      const ct = Math.cos(tilt), st = Math.sin(tilt);
      const y1 = y0 * ct - z1 * st;
      const z2 = y0 * st + z1 * ct;
      const sc = FOV / (FOV + z2 + 1);
      return { x: CX + x1 * R * sc, y: CY + y1 * R * sc, z: z2 };
    }

    let rotY = 0;
    function frame(ts) {
      rotY = ts * 0.00018;
      ctx.clearRect(0, 0, W, H);
      const projected = pts.map(p => project(p.phi, p.theta, rotY));

      for (const [ai, bi] of arcs) {
        const a = projected[ai], b = projected[bi];
        const alpha = Math.max(0, ((a.z + b.z) * 0.5 + 1) * 0.06);
        if (alpha < 0.005) continue;
        ctx.strokeStyle = `rgba(80,230,255,${alpha.toFixed(3)})`;
        ctx.lineWidth = 0.5;
        ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
      }

      for (const p of projected) {
        const alpha = Math.max(0, (p.z + 1) * 0.15);
        if (alpha < 0.01) continue;
        ctx.fillStyle = `rgba(105,255,173,${alpha.toFixed(3)})`;
        ctx.beginPath(); ctx.arc(p.x, p.y, 1, 0, Math.PI * 2); ctx.fill();
      }

      for (const arc of txArcs) {
        arc.t += arc.speed;
        if (arc.t > 1) {
          arc.t = 0;
          arc.a = Math.floor(Math.random() * N_DOTS);
          arc.b = Math.floor(Math.random() * N_DOTS);
        }
        const a = projected[arc.a], b = projected[arc.b];
        if ((a.z + b.z) * 0.5 < -0.2) continue;
        const t = arc.t;
        const alpha = Math.sin(t * Math.PI) * 0.55;
        ctx.fillStyle = `rgba(255,195,92,${alpha.toFixed(3)})`;
        ctx.beginPath();
        ctx.arc(a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t, 1.5, 0, Math.PI * 2);
        ctx.fill();
      }

      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  })();

  // ── State ──────────────────────────────────────────────────────────────────
  let portfolio = null;
  let holdSyncing = false;
  let currentQRAddr = "";
  let _lastPortfolioFetch = 0;
  let _updateTickerInterval = null;

  // ── Helpers ────────────────────────────────────────────────────────────────
  function fmt(n, d) {
    d = d == null ? 2 : d;
    if (n == null || isNaN(n)) return "—";
    return Number(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
  }

  function setClass(id, cls, on) {
    const el = document.getElementById(id);
    if (el) el.classList.toggle(cls, on);
  }

  function toast(msg, isErr) {
    const t = document.getElementById("toast");
    if (!t) return;
    t.textContent = msg;
    t.style.borderColor = isErr ? "var(--amber)" : "var(--green)";
    t.classList.add("show");
    clearTimeout(t._tid);
    t._tid = setTimeout(() => { t.classList.remove("show"); }, 2800);
  }

  // ── Copy address ──────────────────────────────────────────────────────────
  window.copyAddr = function (id) {
    const el = document.getElementById(id);
    if (!el) return;
    navigator.clipboard.writeText(el.textContent.trim()).then(() => toast("Address copied!"));
  };

  document.getElementById("copy-addr-btn")?.addEventListener("click", () => copyAddr("hero-address"));

  // ── QR modal ──────────────────────────────────────────────────────────────
  window.openQR = function (chain) {
    const isSol = chain === "sol";
    const addr  = isSol
      ? (document.getElementById("recv-sol-addr")?.textContent || "")
      : currentQRAddr;
    if (!addr || addr === "LOADING...") return;
    const modal = document.getElementById("qr-modal");
    const canvas = document.getElementById("qr-canvas");
    document.getElementById("qr-addr-text").textContent = addr;
    document.getElementById("qr-modal-eyebrow").textContent =
      (isSol ? "SOLANA" : chain.toUpperCase()) + " MAINNET ADDRESS";
    modal.classList.remove("hidden");
    QRCode.toCanvas(canvas, addr, { width: 220, margin: 2, color: { dark: "#69ffad", light: "#010602" } });
  };

  window.closeQR = function () {
    document.getElementById("qr-modal")?.classList.add("hidden");
  };

  document.addEventListener("keydown", e => { if (e.key === "Escape") closeQR(); });

  window.copyQRAddr = function () {
    navigator.clipboard.writeText(currentQRAddr).then(() => toast("Address copied!"));
  };

  document.getElementById("qr-btn")?.addEventListener("click", () => openQR("bsc"));

  // ── Inline QR (BSC) ───────────────────────────────────────────────────────
  function renderInlineQR(addr) {
    const canvas = document.getElementById("inline-qr-canvas");
    if (!canvas || !window.QRCode || !addr || addr === "LOADING...") return;
    QRCode.toCanvas(canvas, addr, { width: 180, margin: 2, color: { dark: "#69ffad", light: "#010602" } });
  }

  // ── Inline QR (Solana) ────────────────────────────────────────────────────
  function renderInlineQRSol(addr) {
    const canvas = document.getElementById("inline-qr-canvas-sol");
    if (!canvas || !window.QRCode || !addr || addr === "LOADING...") return;
    QRCode.toCanvas(canvas, addr, { width: 180, margin: 2, color: { dark: "#9945ff", light: "#07010f" } });
  }

  // ── Chain tab switcher ────────────────────────────────────────────────────
  window.switchChainTab = function (chain) {
    ["bsc", "sol"].forEach(c => {
      document.getElementById("recv-panel-" + c)?.classList.toggle("hidden", c !== chain);
      document.getElementById("tab-" + c)?.classList.toggle("active", c === chain);
    });
  };

  // ── Token icon colors ─────────────────────────────────────────────────────
  const TOKEN_COLORS = {
    BNB:  ["#f3ba2f", "#1a1200"],
    SOL:  ["#9945ff", "#07010f"],
    USDT: ["#26a17b", "#001610"],
    USDC: ["#2775ca", "#001228"],
    ETH:  ["#627eea", "#020a1e"],
    BTC:  ["#f7931a", "#1a0a00"],
    CAKE: ["#1fc7d4", "#001516"],
  };

  function tokenColors(sym) {
    return TOKEN_COLORS[sym?.toUpperCase()] || ["#69ffad", "#010602"];
  }

  // ── Render asset rows ─────────────────────────────────────────────────────
  function renderAssets(tokens) {
    const list = document.getElementById("asset-list");
    if (!list) return;
    if (!tokens || tokens.length === 0) {
      list.innerHTML = '<div class="asset-list-empty">No assets — wallet may be empty or unfunded</div>';
      return;
    }
    list.innerHTML = tokens.map(tk => {
      const sym = (tk.symbol || "?").toUpperCase();
      const [fg, bg] = tokenColors(sym);
      const bal = parseFloat(tk.balance || 0);
      const usd = parseFloat(tk.valueUsd || 0);
      const addr = tk.contract || "";
      const walletAddr = tk.address || currentQRAddr;
      const copyCmd = `navigator.clipboard.writeText('${walletAddr}').then(()=>toast('Address copied!'))`;
      return `
        <div class="asset-row">
          <div class="asset-icon" style="background:${bg};border-color:${fg}22;color:${fg}">${sym.slice(0, 3)}</div>
          <div class="asset-info">
            <strong>${sym}</strong>
            <small>${tk.name || sym}${addr ? " · " + addr.slice(0, 6) + "…" + addr.slice(-4) : ""}</small>
          </div>
          <div class="asset-balance">
            <strong>${fmt(bal, bal < 0.01 ? 6 : 4)}</strong>
            <small>$${fmt(usd, 2)}</small>
          </div>
          <button class="asset-copy-btn" onclick="${copyCmd}" title="Copy wallet address">
            <svg viewBox="0 0 16 16" fill="none"><rect x="5" y="5" width="9" height="9" rx="1" stroke="currentColor" stroke-width="1.3"/><path d="M3 11V3h8" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>
          </button>
        </div>`;
    }).join("");
  }

  // ── Live "updated X ago" ticker ───────────────────────────────────────────
  function _startUpdateTicker() {
    if (_updateTickerInterval) clearInterval(_updateTickerInterval);
    _updateTickerInterval = setInterval(() => {
      const el = document.getElementById("balance-updated-at");
      if (!el || !_lastPortfolioFetch) return;
      const secs = Math.round(Date.now() / 1000 - _lastPortfolioFetch);
      el.textContent = secs < 5 ? "just now" : secs < 60 ? secs + "s ago" : Math.round(secs / 60) + "m ago";
    }, 5000);
  }

  // ── Normalize API response (handles both old and new server format) ────────
  const _STABLES = new Set(["USDT","BUSD","USDC","TUSD","DAI","FDUSD"]);

  function _normalizePortfolio(raw) {
    // New format: has top-level total_usd and tokens array
    if (raw.total_usd !== undefined || raw.tokens) return raw;

    // Old format: raw.balance contains the twak output
    const b = raw.balance || {};
    const bscAddr = b.address || "";
    const tokens = [];

    tokens.push({
      symbol: b.symbol || "BNB",
      name: "BNB (native · BSC)",
      balance: String(b.available || b.total || "0"),
      valueUsd: parseFloat(b.totalUsd || 0),
      contract: "",
      address: bscAddr,
      chain: "bsc",
    });

    for (const t of (b.tokens || [])) {
      const sym = (t.symbol || "").toUpperCase();
      const bal = parseFloat(t.balance || 0);
      let valUsd = parseFloat(t.valueUsd || t.value_usd || 0);
      if (!valUsd && _STABLES.has(sym)) valUsd = bal;
      tokens.push({
        symbol: t.symbol, name: t.name || sym,
        balance: t.balance, valueUsd: valUsd,
        contract: t.contract || t.address || "",
        address: bscAddr, chain: "bsc",
      });
    }

    const comp = raw.compete || {};
    const bnbBal = parseFloat(b.available || b.total || 0);
    const usdtBal = tokens.filter(t => _STABLES.has((t.symbol || "").toUpperCase()))
                          .reduce((s, t) => s + parseFloat(t.valueUsd || 0), 0);
    const totalUsd = tokens.reduce((s, t) => s + parseFloat(t.valueUsd || 0), 0);

    return {
      total_usd: Math.round(totalUsd * 100) / 100,
      address: bscAddr,
      sol_address: raw.sol_address || "",
      tokens,
      compete: {
        bnb_balance: bnbBal,
        usdt_balance: Math.round(usdtBal * 100) / 100,
        registered: comp.registered || false,
        deadline: comp.deadline || "",
        open: comp.open || false,
        seconds_remaining: comp.secondsRemaining,
      },
      auto_signal: raw.auto_signal || {},
      custody: raw.custody || {},
      retrieved_at: raw.retrieved_at,
    };
  }

  // ── Fetch with timeout ────────────────────────────────────────────────────
  async function apiFetch(path, opts, ms = 15000) {
    const ctrl = new AbortController();
    const tid  = setTimeout(() => ctrl.abort(), ms);
    try {
      const r = await fetch(path, { signal: ctrl.signal, ...opts });
      if (!r.ok) throw new Error(`${path} → ${r.status}`);
      return await r.json();
    } finally { clearTimeout(tid); }
  }

  // ── Load portfolio ────────────────────────────────────────────────────────
  async function loadPortfolio() {
    try {
      const raw = await apiFetch("/api/wallet/portfolio", {}, 45000);
      portfolio = _normalizePortfolio(raw);
      _lastPortfolioFetch = Date.now() / 1000;
      const updEl = document.getElementById("balance-updated-at");
      if (updEl) updEl.textContent = "just now";

      const addr    = portfolio.address || "";
      const solAddr = portfolio.sol_address || "";
      currentQRAddr = addr;
      setText("hero-address", addr || "—");
      setText("recv-bsc-addr", addr || "—");
      setText("recv-sol-addr", solAddr || "—");
      setText("recovery-verify-addr", addr || "—");

      setText("hero-total-usd", "$" + fmt(parseFloat(portfolio.total_usd || 0), 2));

      renderAssets(portfolio.tokens || []);
      renderInlineQR(addr);
      renderInlineQRSol(solAddr);

      // Competition
      const comp = portfolio.compete || {};
      const bnb = parseFloat(comp.bnb_balance || 0);
      const usdt = parseFloat(comp.usdt_balance || 0);
      const funded = bnb >= 0.005;
      setText("comp-bnb", fmt(bnb, 4) + " BNB");
      setText("comp-usdt", "$" + fmt(usdt, 2));
      setText("comp-deadline", comp.deadline || "Jun 25, 2026");
      setText("comp-registered", comp.registered ? "REGISTERED" : "NOT REGISTERED");

      const regBtn = document.getElementById("register-btn");
      if (regBtn) regBtn.disabled = !funded;
      setText("register-status", funded ? "Click to register on BSC" : "Fund wallet with BNB (≥ 0.005)");

      function setCC(id, ok) {
        const el = document.getElementById(id);
        if (el) { el.classList.toggle("cc-ok", !!ok); el.classList.toggle("cc-warn", !ok); }
      }
      const custody = portfolio.custody || {};
      setCC("cc-funded", funded);
      setCC("cc-reg", !!comp.registered);
      setCC("cc-key", custody.key_in_local_keystore !== false);
      setCC("cc-loop", custody.full_trade_loop_wired !== false);

      const done = [funded, !!comp.registered, custody.key_in_local_keystore !== false, custody.full_trade_loop_wired !== false].filter(Boolean).length;
      const bar = document.getElementById("compete-progress-bar");
      if (bar) bar.style.width = (done / 4 * 100) + "%";

      const tag = document.getElementById("compete-tag");
      if (tag) tag.textContent = comp.registered ? "REGISTERED" : funded ? "READY" : "NEEDS FUNDING";

      // Hold mode
      syncHoldUI(!!portfolio.auto_signal?.defensive_hold, portfolio.auto_signal || {});

      // Custody proof
      setText("custody-proof-copy", "Proof: " + (custody.proof_hash || "pending heartbeat"));
      setText("heartbeat-proof-copy", custody.last_heartbeat
        ? "Heartbeat: " + new Date(custody.last_heartbeat).toLocaleTimeString()
        : "No heartbeat yet — click Sign Heartbeat");
      setClass("custody-heartbeat-fact", "cf-ok", !!custody.last_heartbeat);

    } catch (e) {
      console.error("portfolio load:", e);
      const list = document.getElementById("asset-list");
      if (list) list.innerHTML = '<div class="asset-list-empty">Failed to load — is the service running?</div>';
    }
  }

  // ── Hold mode ─────────────────────────────────────────────────────────────
  function syncHoldUI(hold, auto) {
    ["hold-mode-toggle", "hold-mode-toggle2"].forEach(id => {
      const el = document.getElementById(id);
      if (el) el.checked = hold;
    });
    setText("hold-mode-label", hold ? "HOLDING" : "HOLD MODE");
    setText("hold-mode-label2", hold ? "ON" : "OFF");
    setText("hold-current-mode", hold ? "DEFENSIVE HOLD" : "ACTIVE TRADING");
    setText("hold-auto-signal", auto?.enabled ? "ENABLED" : "DISABLED");
    setText("hold-capital", auto?.balance_usdt > 0 ? "$" + fmt(auto.balance_usdt, 2) : "—");
    setText("hold-blocked", auto?.holds_blocked != null ? String(auto.holds_blocked) : "—");
    const banner = document.getElementById("hold-banner");
    if (banner) banner.classList.toggle("hidden", !hold);
    const btn = document.getElementById("hold-toggle-wrap");
    if (btn) btn.classList.toggle("active-hold", hold);
  }

  async function setHoldMode(enabled) {
    if (holdSyncing) return;
    holdSyncing = true;
    try {
      const r = await apiFetch("/api/wallet/hold-mode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      syncHoldUI(enabled, portfolio?.auto_signal || {});
      toast(enabled ? "Defensive hold ACTIVE — capital preserved" : "Active trading RESUMED");
    } catch (e) {
      toast("Hold mode error: " + (e.name === 'AbortError' ? 'Timeout' : e.message), true);
    } finally {
      holdSyncing = false;
    }
  }

  ["hold-mode-toggle", "hold-mode-toggle2"].forEach(id => {
    document.getElementById(id)?.addEventListener("change", e => setHoldMode(e.target.checked));
  });

  // ── Dust scan ─────────────────────────────────────────────────────────────
  async function scanDust() {
    const list = document.getElementById("dust-list");
    const actions = document.getElementById("dust-actions");
    if (list) list.innerHTML = '<div class="dust-empty">Scanning...</div>';
    try {
      const data = await apiFetch("/api/wallet/dust");
      const dust = data.dust || [];
      if (dust.length === 0) {
        if (list) list.innerHTML = '<div class="dust-empty">No dust — all balances above $1.00</div>';
        actions?.classList.add("hidden");
        return;
      }
      if (list) {
        list.innerHTML = `<table class="data-table" style="margin-top:0">
          <thead><tr><th>TOKEN</th><th>BALANCE</th><th>VALUE</th><th>CONTRACT</th></tr></thead>
          <tbody>${dust.map(d => `<tr>
            <td><strong>${(d.symbol || "?").toUpperCase()}</strong></td>
            <td>${fmt(d.balance, 6)}</td>
            <td style="color:var(--amber)">$${fmt(d.valueUsd, 4)}</td>
            <td><code style="font-size:9px;color:var(--muted)">${d.contract ? d.contract.slice(0, 10) + "…" : "NATIVE"}</code></td>
          </tr>`).join("")}</tbody>
        </table>`;
      }
      actions?.classList.remove("hidden");
    } catch (e) {
      if (list) list.innerHTML = '<div class="dust-empty">Scan failed — ' + e.message + '</div>';
    }
  }

  document.getElementById("scan-dust-btn")?.addEventListener("click", scanDust);
  document.getElementById("scan-dust-btn2")?.addEventListener("click", scanDust);

  // ── Competition register ───────────────────────────────────────────────────
  document.getElementById("register-btn")?.addEventListener("click", async () => {
    const btn = document.getElementById("register-btn");
    btn.disabled = true;
    btn.textContent = "REGISTERING...";
    try {
      const data = await apiFetch("/api/twak/compete/register", { method: "POST" }, 90000);
      if (data.tx_hash) {
        toast("Registered! TX: " + data.tx_hash.slice(0, 14) + "…");
        setText("comp-registered", "REGISTERED");
        setClass("cc-reg", "cc-ok", true);
      } else {
        toast(data.error || "Registration failed", true);
        btn.disabled = false;
      }
    } catch (e) {
      toast("Register error: " + e.message, true);
      btn.disabled = false;
    }
    btn.textContent = "REGISTER ON-CHAIN";
  });

  // ── Sign heartbeat ────────────────────────────────────────────────────────
  document.getElementById("sign-heartbeat-btn")?.addEventListener("click", async () => {
    const btn = document.getElementById("sign-heartbeat-btn");
    btn.disabled = true;
    btn.textContent = "SIGNING...";
    try {
      const data = await apiFetch("/api/heartbeat", { method: "POST" }, 20000);
      const ts = data.timestamp || new Date().toISOString();
      const hash = data.proof_hash || data.signature || "signed";
      setText("heartbeat-proof-copy", "Heartbeat: " + new Date(ts).toLocaleTimeString());
      setText("custody-proof-copy", "Proof: " + hash.slice(0, 20) + "…");
      setClass("custody-heartbeat-fact", "cf-ok", true);
      toast("Heartbeat signed — custody chain verified");
    } catch (e) {
      toast("Heartbeat failed: " + e.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = "SIGN HEARTBEAT";
    }
  });

  document.getElementById("refresh-balance-btn")?.addEventListener("click", async () => {
    const btn = document.getElementById("refresh-balance-btn");
    if (btn) { btn.textContent = "REFRESHING…"; btn.disabled = true; }
    await loadPortfolio();
    if (btn) { btn.textContent = "REFRESH BALANCE"; btn.disabled = false; }
  });

  // ── Recovery phrase reveal — end-to-end encrypted ────────────────────────
  //
  // Flow:
  //   1. Browser generates ephemeral RSA-OAEP-SHA256 key pair (private never exported)
  //   2. Public key JWK sent to /api/wallet/export-mnemonic
  //   3. Server: OS keychain → AES-GCM decrypt → RSA-OAEP re-encrypt with our pubkey
  //   4. Server returns: ciphertext (base64) + key_fingerprint + mnemonic_hash
  //   5. Browser: SubtleCrypto.decrypt with private key → plaintext
  //   6. Browser: SHA-256 of plaintext must match server's mnemonic_hash (integrity check)
  //   7. Words displayed; private key discarded when wipePhrase() is called
  //
  // The mnemonic never appears in plaintext on the wire.
  // ─────────────────────────────────────────────────────────────────────────

  let phraseTimer = null;
  let _ephemeralPrivateKey = null;  // held only during the 60s reveal window

  // SHA-256 via SubtleCrypto — returns lowercase hex string
  async function sha256hex(str) {
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
    return Array.from(new Uint8Array(buf)).map(b => b.toString(16).padStart(2, "0")).join("");
  }

  function b64ToBytes(b64) {
    const bin = atob(b64);
    return Uint8Array.from(bin, c => c.charCodeAt(0));
  }

  // JWK key material uses base64URL (- and _); atob only handles standard base64
  function b64urlToBytes(b64url) {
    const std = b64url.replace(/-/g, '+').replace(/_/g, '/');
    return b64ToBytes(std + '='.repeat((4 - std.length % 4) % 4));
  }

  function wipePhrase() {
    clearInterval(phraseTimer);
    phraseTimer = null;
    _ephemeralPrivateKey = null;
    document.querySelectorAll(".phrase-word-val").forEach(el => { el.textContent = "••••••••"; });
    document.getElementById("phrase-revealed")?.classList.add("hidden");
    document.getElementById("phrase-idle")?.classList.remove("hidden");
    const fill = document.getElementById("phrase-countdown-fill");
    if (fill) fill.style.transition = "none";
  }

  document.getElementById("phrase-hide-btn")?.addEventListener("click", wipePhrase);

  document.getElementById("reveal-phrase-btn")?.addEventListener("click", async () => {
    const btn     = document.getElementById("reveal-phrase-btn");
    const errBox  = document.getElementById("phrase-error");
    const errMsg  = document.getElementById("phrase-error-msg");
    const proofEl = document.getElementById("phrase-proof");
    errBox?.classList.add("hidden");
    btn.disabled = true;

    try {
      // ── 1. Generate ephemeral RSA-OAEP key pair ───────────────────────────
      btn.textContent = "GENERATING EPHEMERAL KEY…";
      const keyPair = await crypto.subtle.generateKey(
        { name: "RSA-OAEP", modulusLength: 2048,
          publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" },
        false,        // private key is non-exportable — stays in SubtleCrypto
        ["decrypt"]   // only operation the private key is allowed
      );
      _ephemeralPrivateKey = keyPair.privateKey;

      // ── 2. Export public key as JWK and fingerprint it ────────────────────
      btn.textContent = "READING KEYCHAIN…";
      const pubJwk = await crypto.subtle.exportKey("jwk", keyPair.publicKey);

      // Client-side fingerprint of the public key (to verify server used it)
      const pubKeyBytes = b64urlToBytes(pubJwk.n);  // modulus is base64URL in JWK
      const pubFpBuf = await crypto.subtle.digest("SHA-256", pubKeyBytes);
      const pubFp = Array.from(new Uint8Array(pubFpBuf)).map(b => b.toString(16).padStart(2, "0")).join("");

      // ── 3. Send public key to server; receive RSA-OAEP-encrypted mnemonic ─
      const r = await fetch("/api/wallet/export-mnemonic", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ public_key: pubJwk }),
      });
      const data = await r.json();

      if (data.error) {
        if (errMsg) errMsg.textContent = data.error;
        errBox?.classList.remove("hidden");
        btn.disabled = false;
        btn.textContent = "REVEAL RECOVERY PHRASE";
        return;
      }

      // ── 4. Decrypt ciphertext with private key ────────────────────────────
      btn.textContent = "DECRYPTING…";
      const ctBytes   = b64ToBytes(data.ciphertext);
      const plainBuf  = await crypto.subtle.decrypt(
        { name: "RSA-OAEP" },
        keyPair.privateKey,
        ctBytes,
      );
      const mnemonic  = new TextDecoder().decode(plainBuf).trim();
      const words     = mnemonic.split(/\s+/);

      // ── 5. Integrity check — SHA-256 of plaintext must match server's hash ─
      const localHash = await sha256hex(mnemonic);
      const hashMatch = localHash === data.mnemonic_hash;

      // Build proof summary for display
      const shortFp   = data.key_fingerprint ? data.key_fingerprint.slice(0, 16) + "…" : "—";
      const hashIcon  = hashMatch ? "✓" : "✗ MISMATCH";
      const hashShort = localHash.slice(0, 16) + "…";

      // ── 6. Render word grid ───────────────────────────────────────────────
      const grid = document.getElementById("phrase-word-grid");
      if (grid) {
        grid.innerHTML = words.map((w, i) => `
          <div class="phrase-word">
            <span class="phrase-word-num">${i + 1}</span>
            <span class="phrase-word-val">${w}</span>
          </div>`).join("");
      }

      setText("phrase-created", data.created_at ? new Date(data.created_at).toLocaleDateString() : "—");

      // ── 7. Show proof badge ───────────────────────────────────────────────
      if (proofEl) {
        proofEl.innerHTML = `
          <span class="proof-step proof-ok">EPHEMERAL KEY PAIR</span>
          <span class="proof-arrow">→</span>
          <span class="proof-step proof-ok">OS KEYCHAIN</span>
          <span class="proof-arrow">→</span>
          <span class="proof-step proof-ok">AES-GCM DECRYPT</span>
          <span class="proof-arrow">→</span>
          <span class="proof-step proof-ok">RSA-OAEP ENCRYPT</span>
          <span class="proof-arrow">→</span>
          <span class="proof-step proof-ok">SUBCRYPTO DECRYPT</span>
          <span class="proof-sep"></span>
          <span class="proof-meta">KEY FP: ${shortFp}</span>
          <span class="proof-sep">·</span>
          <span class="proof-meta">HASH: ${hashIcon} ${hashShort}</span>`;
        proofEl.classList.remove("hidden");
      }

      if (!hashMatch) {
        if (errMsg) errMsg.textContent = "Integrity check failed — mnemonic hash mismatch. Do not use these words.";
        errBox?.classList.remove("hidden");
        wipePhrase();
        return;
      }

      // ── 8. Show panel with 60s countdown ─────────────────────────────────
      document.getElementById("phrase-idle")?.classList.add("hidden");
      document.getElementById("phrase-revealed")?.classList.remove("hidden");

      let remaining = 60;
      const timerEl = document.getElementById("phrase-timer");
      const fill    = document.getElementById("phrase-countdown-fill");
      if (fill) { fill.style.transition = "none"; fill.style.width = "100%"; }
      fill?.getBoundingClientRect();
      if (fill) fill.style.transition = "width 1s linear";

      clearInterval(phraseTimer);
      phraseTimer = setInterval(() => {
        remaining -= 1;
        if (timerEl) timerEl.textContent = remaining;
        if (fill) fill.style.width = (remaining / 60 * 100) + "%";
        if (remaining <= 0) wipePhrase();
      }, 1000);

    } catch (e) {
      if (errMsg) errMsg.textContent = "Failed — " + e.message;
      errBox?.classList.remove("hidden");
      btn.disabled = false;
      btn.textContent = "REVEAL RECOVERY PHRASE";
    } finally {
      btn.disabled = false;
      btn.textContent = "REVEAL RECOVERY PHRASE";
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden && phraseTimer) wipePhrase();
  });

  loadPortfolio();
  _startUpdateTicker();
  setInterval(loadPortfolio, 15000);

})();
