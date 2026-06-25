/* Paper Stacks — unified dashboard with neural net visualization */
'use strict';

const $ = id => document.getElementById(id);
const fmt = (v, dec=2) => v == null ? '—' : Number(v).toFixed(dec);
const fmtUsd = v => v == null ? '—' : (Number(v) >= 0 ? '+$' : '-$') + Math.abs(Number(v)).toFixed(2);
const fmtUsdPlain = v => v == null ? '—' : '$' + Number(v).toFixed(2);
const ts = v => v ? new Date(v * 1000).toLocaleString() : '—';
const tsTime = v => v ? new Date(v * 1000).toLocaleTimeString() : '—';
const ageStr = s => s == null ? '—' : s < 60 ? s + 's' : s < 3600 ? Math.round(s/60) + 'm' : Math.round(s/3600) + 'h';
const pct = v => v == null ? '—' : Number(v).toFixed(1) + '%';
const pctOf100 = v => v == null ? '—' : (Number(v) * 100).toFixed(1) + '%';

// ── State ─────────────────────────────────────────────────────────────────────
let _dash = null;
let _workerMap = {};
let _fpPairs = new Set();
let _fpCache = [];
let _allSignals = [];
const _pageCache = {};   // path → {data, ts} stale-while-revalidate

// ── Fetch with timeout + stale cache ─────────────────────────────────────────
async function api(path, timeoutMs = 14000) {
  const ctrl = new AbortController();
  const tid  = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(path, { signal: ctrl.signal });
    if (!r.ok) throw new Error(`${r.status} ${path}`);
    const data = await r.json();
    _pageCache[path] = { data, ts: Date.now() };
    return data;
  } finally {
    clearTimeout(tid);
  }
}

// Return cached data immediately (or null), then refresh in background
async function apiCached(path, renderFn, maxAgeMs = 30000) {
  const cached = _pageCache[path];
  if (cached) {
    renderFn(cached.data);              // paint instantly from cache
    if (Date.now() - cached.ts < maxAgeMs) return cached.data;  // fresh enough
  }
  const fresh = await api(path);
  renderFn(fresh);
  return fresh;
}

// Fire-and-forget section loader — fills a container with a spinner first
async function loadSection(path, renderFn, spinnerId) {
  try {
    if (spinnerId && !_pageCache[path]) {
      const el = $(spinnerId);
      if (el && el.childElementCount === 0) el.innerHTML = '<div class="sec-loading">Loading…</div>';
    }
    await apiCached(path, renderFn);
  } catch(e) {
    console.warn('section load failed', path, e.message);
  }
}

// ── Competition countdown ─────────────────────────────────────────────────────
function updateCountdown() {
  const competitionStart = new Date('2026-06-22T00:00:00Z');
  const deadline = new Date('2026-06-25T23:59:59Z');
  const now = new Date();
  const msToStart = competitionStart - now;
  const msToDeadline = deadline - now;
  const daysToStart = Math.ceil(msToStart / 86400000);
  const daysToDeadline = Math.ceil(msToDeadline / 86400000);

  const dEl = $('comp-days');
  if (dEl) {
    if (msToStart > 0) {
      dEl.textContent = daysToStart;
      dEl.style.color = daysToStart <= 3 ? '#ff9' : 'var(--cyan)';
    } else if (msToDeadline > 0) {
      dEl.textContent = 'LIVE';
      dEl.style.color = '#69ffad';
      const stripEl = $('compete-strip');
      if (stripEl) stripEl.style.borderColor = 'rgba(105,255,173,.3)';
    } else {
      dEl.textContent = 'ENDED';
      dEl.style.color = 'var(--muted)';
    }
  }
}

// ── Neural Network ────────────────────────────────────────────────────────────

class NeuralNet {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.nodes = [];
    this.particles = [];
    this.center = { x: 0, y: 0 };
    this.W = 0; this.H = 380;
    this.hoveredPair = null;
    this._raf = null;
    this._lastSignalSeed = null;
    this._pulseT = 0;

    this._resize();
    window.addEventListener('resize', () => this._resize());
    canvas.addEventListener('mousemove', e => this._onHover(e));
    canvas.addEventListener('mouseleave', () => { this.hoveredPair = null; this.canvas.style.cursor = 'default'; });
    canvas.addEventListener('click', e => this._onClick(e));
  }

  _resize() {
    const dpr = window.devicePixelRatio || 1;
    const w = this.canvas.offsetWidth || 800;
    const h = this.H;
    this.canvas.width = w * dpr;
    this.canvas.height = h * dpr;
    this.canvas.style.height = h + 'px';
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this.W = w;
    this.center = { x: w / 2, y: h / 2 };
    this._layoutNodes();
  }

  _layoutNodes() {
    if (!this.nodes.length) return;
    const { x: cx, y: cy } = this.center;
    const n = this.nodes.length;
    const inner = Math.min(10, n);
    const outer = n - inner;
    const r1 = Math.min(cx, cy) * 0.38;
    const r2 = Math.min(cx, cy) * 0.72;
    for (let i = 0; i < n; i++) {
      let angle, radius;
      if (i < inner) {
        angle = (i / inner) * Math.PI * 2 - Math.PI / 2;
        radius = r1;
      } else {
        const j = i - inner;
        angle = (j / Math.max(1, outer)) * Math.PI * 2 - Math.PI / 2;
        radius = r2;
      }
      this.nodes[i].x = cx + Math.cos(angle) * radius;
      this.nodes[i].y = cy + Math.sin(angle) * radius;
    }
  }

  setData(workers, signals) {
    const wm = {};
    for (const w of (workers.scores || [])) wm[w.pair] = w;

    const pairs = Object.keys(wm).sort();
    const oldMap = {};
    for (const n of this.nodes) oldMap[n.pair] = n;

    this.nodes = pairs.map(pair => {
      const w = wm[pair];
      const old = oldMap[pair] || {};
      return {
        pair,
        x: old.x || 0, y: old.y || 0,
        score: w?.score ?? 0.5,
        direction: w?.direction || 'neutral',
        regime: w?.regime || 'unknown',
        edgeCount: old.edgeCount || 0,
        topEdge: w?.top_edge || 0,
        updatedAt: w?.updated_at || 0,
      };
    });
    this._layoutNodes();
    this._spawnSignalParticles(signals);
  }

  setEdgeCounts(fps) {
    const ec = {};
    for (const f of (fps || [])) ec[f.pair] = (ec[f.pair] || 0) + 1;
    for (const n of this.nodes) n.edgeCount = ec[n.pair] || 0;
  }

  _spawnSignalParticles(signals) {
    const now = Date.now() / 1000;
    for (const sig of (signals || [])) {
      if (!sig.dispatched_at || now - sig.dispatched_at > 900) continue;
      const node = this.nodes.find(n => n.pair === sig.pair);
      if (!node) continue;
      const age = now - sig.dispatched_at;
      const t0 = Math.min(0.92, age / 90);
      if (t0 >= 0.95) continue;
      const isEnter = sig.dispatch_mode === 'paper';
      const isBull = (sig.direction || '').includes('long') || (sig.direction || '').includes('bull');
      const color = isEnter
        ? (isBull ? '#69ffad' : '#ff5263')
        : 'rgba(80,230,255,.55)';
      // dedupe: skip if very similar particle exists
      const dup = this.particles.find(p => p.pair === sig.pair && Math.abs(p.t - t0) < 0.05);
      if (!dup) {
        this.particles.push({
          x0: node.x, y0: node.y,
          x1: this.center.x, y1: this.center.y,
          t: t0, speed: 0.007, color,
          pair: sig.pair, mode: sig.dispatch_mode,
        });
      }
    }
  }

  _nodeAt(mx, my) {
    for (const n of this.nodes) {
      if (Math.hypot(mx - n.x, my - n.y) < 20) return n;
    }
    return null;
  }

  _onHover(e) {
    const rect = this.canvas.getBoundingClientRect();
    const node = this._nodeAt(e.clientX - rect.left, e.clientY - rect.top);
    this.hoveredPair = node ? node.pair : null;
    this.canvas.style.cursor = this.hoveredPair ? 'pointer' : 'default';
  }

  _onClick(e) {
    const rect = this.canvas.getBoundingClientRect();
    const node = this._nodeAt(e.clientX - rect.left, e.clientY - rect.top);
    if (node) openFingerprintModal(node.pair);
  }

  draw() {
    const ctx = this.ctx;
    const W = this.W, H = this.H;
    const { x: cx, y: cy } = this.center;
    ctx.clearRect(0, 0, W, H);

    if (!this.nodes.length) {
      ctx.fillStyle = 'rgba(80,230,255,.2)';
      ctx.font = '11px ui-monospace,monospace';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('Loading intelligence engine…', W / 2, H / 2);
      return;
    }

    this._pulseT += 0.018;

    // Background glow
    const bg = ctx.createRadialGradient(cx, cy, 0, cx, cy, Math.min(W, H) * 0.52);
    bg.addColorStop(0, 'rgba(0,55,32,.38)');
    bg.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = bg;
    ctx.fillRect(0, 0, W, H);

    // Orbit rings
    const r1 = Math.min(cx, cy) * 0.38;
    const r2 = Math.min(cx, cy) * 0.72;
    for (const r of [r1, r2]) {
      ctx.strokeStyle = 'rgba(80,230,255,.04)';
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 8]);
      ctx.beginPath(); ctx.arc(cx, cy, r, 0, Math.PI * 2); ctx.stroke();
      ctx.setLineDash([]);
    }

    // Connections
    for (const n of this.nodes) {
      const rgb = _scoreRgb(n.score);
      const isHov = this.hoveredPair === n.pair;
      ctx.strokeStyle = `rgba(${rgb},${isHov ? 0.45 : 0.09})`;
      ctx.lineWidth = n.edgeCount > 0 ? 1.4 : 0.7;
      ctx.beginPath(); ctx.moveTo(cx, cy); ctx.lineTo(n.x, n.y); ctx.stroke();
    }

    // Particles
    this.particles = this.particles.filter(p => p.t < 1.0);
    for (const p of this.particles) {
      p.t = Math.min(1.0, p.t + p.speed);
      const x = p.x0 + (p.x1 - p.x0) * p.t;
      const y = p.y0 + (p.y1 - p.y0) * p.t;
      const tx = p.x0 + (p.x1 - p.x0) * Math.max(0, p.t - 0.18);
      const ty = p.y0 + (p.y1 - p.y0) * Math.max(0, p.t - 0.18);
      const tg = ctx.createLinearGradient(tx, ty, x, y);
      tg.addColorStop(0, 'transparent');
      tg.addColorStop(1, p.color);
      ctx.strokeStyle = tg;
      ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.moveTo(tx, ty); ctx.lineTo(x, y); ctx.stroke();
      ctx.shadowBlur = 10; ctx.shadowColor = p.color;
      ctx.fillStyle = p.color;
      ctx.beginPath(); ctx.arc(x, y, 2.8, 0, Math.PI * 2); ctx.fill();
      ctx.shadowBlur = 0;
    }

    // Pair nodes
    for (const n of this.nodes) {
      const isHov = this.hoveredPair === n.pair;
      const rgb = _scoreRgb(n.score);
      const r = isHov ? 19 : 14;

      if (isHov || n.score > 0.55) {
        ctx.shadowBlur = isHov ? 22 : 11;
        ctx.shadowColor = `rgba(${rgb},.75)`;
      }

      const ng = ctx.createRadialGradient(n.x, n.y, 0, n.x, n.y, r);
      ng.addColorStop(0, `rgba(${rgb},.28)`);
      ng.addColorStop(1, `rgba(${rgb},.04)`);
      ctx.fillStyle = ng;
      ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, Math.PI * 2); ctx.fill();

      ctx.strokeStyle = `rgba(${rgb},${isHov ? .92 : .38})`;
      ctx.lineWidth = isHov ? 1.6 : 0.9;
      ctx.beginPath(); ctx.arc(n.x, n.y, r, 0, Math.PI * 2); ctx.stroke();
      ctx.shadowBlur = 0;

      // Edge indicator (top-right)
      if (n.edgeCount > 0) {
        ctx.fillStyle = '#50e6ff';
        ctx.shadowBlur = 5; ctx.shadowColor = '#50e6ff';
        ctx.beginPath(); ctx.arc(n.x + r * 0.63, n.y - r * 0.63, 2.5, 0, Math.PI * 2); ctx.fill();
        ctx.shadowBlur = 0;
      }

      const label = n.pair.replace('/USDT', '');
      ctx.fillStyle = isHov ? '#fff' : `rgba(${rgb},.9)`;
      ctx.font = `${isHov ? '750 ' : '600 '}9px ui-monospace,monospace`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(label, n.x, n.y);

      if (isHov) {
        ctx.fillStyle = 'rgba(255,255,255,.55)';
        ctx.font = '7px ui-monospace,monospace';
        ctx.fillText(Math.round(n.score * 100), n.x, n.y + r + 9);
        const dirIcon = n.direction === 'bullish' ? '↑' : n.direction === 'bearish' ? '↓' : '→';
        const dirCol  = n.direction === 'bullish' ? '#69ffad' : n.direction === 'bearish' ? '#ff5263' : '#50e6ff';
        ctx.fillStyle = dirCol;
        ctx.fillText(dirIcon, n.x, n.y + r + 19);
        if (n.edgeCount > 0) {
          ctx.fillStyle = '#50e6ff';
          ctx.fillText(n.edgeCount + ' edge FPs', n.x, n.y - r - 9);
        }
      }
    }

    // Center brain node
    const pulse = 0.5 + 0.5 * Math.sin(this._pulseT);
    ctx.shadowBlur = 18 + pulse * 14; ctx.shadowColor = 'rgba(80,230,255,.85)';
    const cg = ctx.createRadialGradient(cx, cy, 0, cx, cy, 30);
    cg.addColorStop(0, `rgba(80,230,255,${.38 + pulse*.12})`);
    cg.addColorStop(0.55, 'rgba(0,180,130,.18)');
    cg.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = cg;
    ctx.beginPath(); ctx.arc(cx, cy, 30, 0, Math.PI * 2); ctx.fill();
    ctx.strokeStyle = `rgba(80,230,255,${.55 + pulse*.28})`;
    ctx.lineWidth = 1.5;
    ctx.beginPath(); ctx.arc(cx, cy, 22, 0, Math.PI * 2); ctx.stroke();
    ctx.shadowBlur = 0;
    ctx.fillStyle = '#fff';
    ctx.font = '700 10px ui-monospace,monospace';
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText('AI', cx, cy - 4);
    ctx.fillStyle = 'rgba(80,230,255,.7)';
    ctx.font = '6px ui-monospace,monospace';
    ctx.fillText('TWAK', cx, cy + 6);
  }

  start() {
    const loop = () => { this.draw(); this._raf = requestAnimationFrame(loop); };
    this._raf = requestAnimationFrame(loop);
  }
}

function _scoreRgb(score) {
  if (score >= 0.60) return '105,255,173';
  if (score >= 0.42) return '255,195,80';
  return '255,82,99';
}

// Init canvas
const _neuralCanvas = $('neural-net');
const _neural = _neuralCanvas ? new NeuralNet(_neuralCanvas) : null;
if (_neural) _neural.start();

// ── Dashboard fetch ───────────────────────────────────────────────────────────

async function fetchDashboard() {
  _dash = await api('/api/stacks/dashboard');
  return _dash;
}

// Paint from cache immediately, then fire background refresh
async function fetchDashboardCached() {
  const cached = _pageCache['/api/stacks/dashboard'];
  if (cached) {
    _dash = cached.data;
    renderAll(_dash);
  }
  const fresh = await api('/api/stacks/dashboard');
  _dash = fresh;
  renderAll(fresh);
  return fresh;
}

function renderAll(dash) {
  renderPortfolioSummary(dash);
  renderNeuralNet(dash);
  renderPairGrid(dash);
  renderPositionsTicker(dash);
  renderSignalFeed(dash);
  renderRouterDecisions(dash);
  renderStackCards(dash);
  renderAttribution(dash);
  renderFingerprintBrowser(dash);
  renderZoneStatus(dash);
  renderPositionsTable(dash);
  renderRecentReactions(dash.recent_touches || {});
  _wirePaperPosTabs();
}

// ── Portfolio summary ─────────────────────────────────────────────────────────

function renderPortfolioSummary(dash) {
  const sm     = dash.stack_metrics || {};
  const m      = sm.unassigned || Object.values(sm)[0] || {};
  const ingest = dash.ingest || {};
  const pos    = dash.positions || [];
  const fp     = ingest.fingerprints || {};
  const sig    = ingest.signals || {};

  const open    = pos.filter(p => p.status === 'open');
  const closed  = pos.filter(p => p.status !== 'open');
  const realPnl = closed.reduce((s, p) => s + (p.realized_pnl_usd || 0), 0);

  const workers = dash.workers || {};
  _workerMap = {};
  for (const w of (workers.scores || [])) _workerMap[w.pair] = w;

  const unreal = open.reduce((s, p) => {
    const entry = p.fill_price || p.entry_price || 0;
    const mark  = _workerMap[p.pair]?.close_price || p.mark_price || entry;
    const qty   = p.quantity || 0;
    return s + (p.side === 'long' ? (mark - entry) * qty : (entry - mark) * qty);
  }, 0);

  const winRate = m.win_rate;
  const pnlColor = realPnl >= 0 ? 'var(--green)' : '#f66';
  const unrealColor = unreal >= 0 ? 'var(--green)' : '#f66';

  // Defensive setter: no-op when the target element is missing so one absent
  // id can never abort the whole render.
  const setM = (id, text, color) => {
    const el = $(id);
    if (!el) return;
    if (text !== undefined) el.textContent = text;
    if (color !== undefined) el.style.color = color;
  };

  setM('m-pnl', fmtUsd(realPnl), pnlColor);
  setM('m-unrealized', fmtUsd(unreal), unrealColor);
  setM('m-open', open.length, open.length > 0 ? 'var(--cyan)' : 'var(--muted)');
  setM('m-winrate',
    winRate != null ? (winRate * 100).toFixed(1) + '%' : '—',
    winRate >= 0.55 ? 'var(--green)' : winRate >= 0.45 ? '#ff9' : '#f66');
  setM('m-pf', m.profit_factor != null ? m.profit_factor.toFixed(2) : '—');
  setM('m-trades', m.trade_count ?? '0');
  setM('m-edge', fp.with_edge != null ? fp.with_edge + ' / ' + (fp.total || '?') : '—');
  setM('m-sigs', (sig.dispatched ?? 0) + ' disp · ' + (sig.pending ?? 0) + ' pend');

  const ws = ingest.worker_status || 'unknown';
  const ingestPill = $('ingest-pill');
  if (ingestPill) {
    ingestPill.textContent = ws.toUpperCase();
    ingestPill.style.color = ws === 'online' ? 'var(--green)' : ws === 'stale' ? '#ff9' : '#f66';
    ingestPill.style.borderColor = ws === 'online' ? 'rgba(105,255,173,.3)' : ws === 'stale' ? 'rgba(255,195,80,.3)' : 'rgba(255,82,99,.3)';
  }

  const updEl = $('dash-updated');
  if (updEl && dash.generated_at) updEl.textContent = new Date(dash.generated_at * 1000).toLocaleTimeString();
}

// ── Neural net update ─────────────────────────────────────────────────────────

function renderNeuralNet(dash) {
  if (!_neural) return;
  _neural.setData(dash.workers || {}, dash.signals || []);
  _neural.setEdgeCounts(dash.fingerprints || []);
}

// ── Pair grid ─────────────────────────────────────────────────────────────────

function renderPairGrid(dash) {
  const ingest = dash.ingest || {};
  const touches = dash.recent_touches || {};
  const fps = dash.fingerprints || [];

  // Best age per pair across timeframes
  const pairAge = {};
  for (const p of (ingest.pairs || [])) {
    if (!pairAge[p.pair] || (p.age_s != null && p.age_s < pairAge[p.pair])) {
      pairAge[p.pair] = p.age_s;
    }
  }

  // Edge count per pair
  const fpEdge = {};
  for (const f of fps) fpEdge[f.pair] = (fpEdge[f.pair] || 0) + 1;

  const pairs = Object.keys(pairAge).sort();
  const statusTag = $('ingest-status-tag');
  const countTag  = $('pair-count-tag');

  if (statusTag) {
    const ws = ingest.worker_status || 'unknown';
    statusTag.textContent = ws.toUpperCase();
    statusTag.style.color = ws === 'online' ? 'var(--green)' : ws === 'stale' ? '#ff9' : '#f66';
  }
  if (countTag) countTag.textContent = pairs.length + ' pairs';

  // Populate signal filter dropdown
  const sigPairSel = $('sig-filter-pair');
  if (sigPairSel && sigPairSel.options.length === 1) {
    for (const p of pairs) {
      const opt = document.createElement('option');
      opt.value = p; opt.textContent = p;
      sigPairSel.appendChild(opt);
    }
  }

  // Populate FP pair dropdown
  const fpSel = $('fp-pair-filter');
  if (fpSel && fpSel.options.length === 1) {
    for (const p of pairs) {
      const opt = document.createElement('option');
      opt.value = p; opt.textContent = p;
      fpSel.appendChild(opt);
    }
  }

  if (!pairs.length) {
    $('pair-grid').innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;grid-column:1/-1">No pair data — market data worker may be offline</div>';
    return;
  }

  $('pair-grid').innerHTML = pairs.map(pair => {
    const ageS = pairAge[pair];
    const ageColor = ageS == null ? 'var(--muted)' : ageS < 300 ? 'var(--green)' : ageS < 1200 ? '#ff9' : '#f66';
    const w = _workerMap[pair];
    const score = w?.score ?? 0;
    const dir   = w?.direction || 'neutral';
    const dirClass = dir === 'bullish' ? 'dir-bullish' : dir === 'bearish' ? 'dir-bearish' : 'dir-neutral';
    const dirIcon  = dir === 'bullish' ? '↑' : dir === 'bearish' ? '↓' : '→';
    const dirColor = dir === 'bullish' ? '#69ffad' : dir === 'bearish' ? '#ff5263' : 'rgba(80,230,255,.5)';
    const scoreColor = score >= 0.60 ? '#69ffad' : score >= 0.42 ? '#ffc350' : '#ff5263';
    const bar = Math.round(score * 100);
    const edgeN = fpEdge[pair] || 0;
    const pairTouches = touches[pair] || [];

    const touchHtml = pairTouches.length
      ? pairTouches.map(t => {
          const ago = t.touch_ts ? Math.round(Date.now() / 1000 - t.touch_ts) : null;
          const zss = t.zone_strength_score ?? null;
          const zssColor = zss == null ? 'var(--muted)' : zss >= 0.6 ? '#69ffad' : zss >= 0.4 ? '#ffc350' : '#ff5263';
          const zssTxt  = zss != null ? `<span style="color:${zssColor};font-size:8px;font-weight:700;margin-left:3px">${Math.round(zss*100)}</span>` : '';
          return `<li><span class="t-time">${ago != null ? ageStr(ago) : '?'}</span> ${(t.level_type || '').replace(/_/g,' ')} <em style="color:${t.candle_pattern !== 'none' ? 'var(--cyan)' : 'var(--muted)'};">${t.candle_pattern !== 'none' ? t.candle_pattern.replace(/_/g,' ') : ''}</em>${zssTxt}</li>`;
        }).join('')
      : '<li style="color:rgba(113,148,131,.4)">no recent touches</li>';

    return `<div class="pair-tile ${dirClass}" onclick="openFingerprintModal('${pair}')" title="Click for full fingerprint report">
      <h4>
        <span>${pair.replace('/USDT','')}<span style="font-size:8px;color:var(--muted)">/USDT</span></span>
        <span style="color:${dirColor};font-size:13px">${dirIcon}</span>
      </h4>
      <div class="score-bar-wrap">
        <div class="score-bar-fill" style="width:${bar}%;background:${scoreColor}"></div>
      </div>
      <div class="meta-row">
        <span style="color:${ageColor}">${ageStr(ageS)} old</span>
        <span style="color:${scoreColor};font-weight:700">${bar}</span>
        ${edgeN > 0 ? `<span class="fp-badge">${edgeN} edge</span>` : '<span style="color:var(--muted)">—</span>'}
      </div>
      <ul class="touch-list">${touchHtml}</ul>
    </div>`;
  }).join('');
}

// ── Open positions PnL ticker ─────────────────────────────────────────────────

function renderPositionsTicker(dash) {
  const all  = dash.positions || [];
  const open = all.filter(p => p.status === 'open');
  const ticker = $('positions-ticker');
  const updEl  = $('ticker-updated');

  if (!open.length) {
    if (ticker) ticker.innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;grid-column:1/-1;padding:8px 0">No open positions</div>';
    if (updEl)  updEl.textContent = 'No open positions';
    return;
  }
  if (updEl) updEl.textContent = 'Updated ' + new Date().toLocaleTimeString();
  if (!ticker) return;

  ticker.innerHTML = open.map(p => {
    const entry   = parseFloat(p.fill_price || p.entry_price || 0);
    const wScore  = _workerMap[p.pair];
    const mark    = wScore?.close_price || parseFloat(p.mark_price || entry);
    const qty     = parseFloat(p.quantity || 0);
    const notional = parseFloat(p.notional_usd || 0);
    const pnl     = p.side === 'long' ? (mark - entry) * qty : (entry - mark) * qty;
    const pnlPct  = entry > 0 ? ((mark - entry) / entry * 100) : 0;
    const pnlColor = pnl >= 0 ? 'var(--green)' : '#f66';
    const border   = pnl >= 0 ? '105,255,173' : '255,82,99';

    const stop = p.stop_price ? parseFloat(p.stop_price) : null;
    const tp   = p.take_profit_price ? parseFloat(p.take_profit_price) : null;

    // R:R bar (0–1 where 0.5 = entry, 0 = stop, 1 = TP)
    let rrPct = 50; // default at entry
    if (stop && tp && entry > 0) {
      const range = tp - stop;
      rrPct = Math.max(0, Math.min(100, ((mark - stop) / range) * 100));
    }
    const rrBar = (stop && tp) ? `
      <div class="rr-bar-wrap">
        <div class="rr-bar-stop" style="width:${Math.max(0, (entry - stop)/(tp - stop) * 100).toFixed(1)}%"></div>
        <div class="rr-bar-tp" style="width:${Math.max(0, (tp - entry)/(tp - stop) * 100).toFixed(1)}%"></div>
        <div class="rr-bar-mark" style="left:${rrPct.toFixed(1)}%"></div>
      </div>` : '';

    const stopDist = stop && entry ? ((entry - stop) / entry * 100).toFixed(1) : null;
    const tpDist   = tp && entry   ? ((tp - entry)  / entry * 100).toFixed(1) : null;

    const stackLabel = (p.mode || 'paper').toUpperCase();
    const stackColor = stackLabel === 'LIVE' ? 'var(--cyan)' : 'var(--green)';
    return `<div class="pos-card" style="border:1px solid rgba(${border},.22)">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:7px">
        <div style="display:flex;align-items:center;gap:7px">
          <strong style="font:750 13px ui-monospace,monospace">${p.pair}</strong>
          <span style="font:700 7px ui-monospace,monospace;color:${stackColor};border:1px solid ${stackColor};border-radius:3px;padding:1px 5px;letter-spacing:.05em">#${stackLabel}</span>
        </div>
        <span style="font:700 12px ui-monospace,monospace;color:${pnlColor}">${pnl >= 0 ? '+' : ''}${pnl.toFixed(2)}</span>
      </div>
      ${rrBar}
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:3px 10px;font:8px ui-monospace,monospace;margin-top:8px">
        <span style="color:var(--muted)">Entry</span><span>${entry.toPrecision(6)}</span>
        <span style="color:var(--muted)">Mark</span><span style="color:${pnlColor}">${mark.toPrecision(6)}</span>
        <span style="color:var(--muted)">PnL%</span><span style="color:${pnlColor}">${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%</span>
        <span style="color:var(--muted)">Notional</span><span>${fmtUsdPlain(notional)}</span>
        ${stop ? `<span style="color:var(--muted)">Stop</span><span style="color:#f66">${stop.toPrecision(5)} (-${stopDist}%)</span>` : ''}
        ${tp   ? `<span style="color:var(--muted)">TP</span><span style="color:#69ffad">${tp.toPrecision(5)} (+${tpDist}%)</span>` : ''}
      </div>
      <div style="font:7px ui-monospace,monospace;color:var(--muted);margin-top:7px;border-top:1px solid rgba(255,255,255,.04);padding-top:5px">
        ${p.level_type || '—'} · ${p.strategy || '—'}
      </div>
    </div>`;
  }).join('');
}

// ── Signal feed ───────────────────────────────────────────────────────────────

function renderSignalFeed(dash) {
  _allSignals = dash.signals || [];
  _applySignalFilters();
}

function _applySignalFilters() {
  // The standalone signal-feed table was superseded by the grouped router-decision
  // trace table. Bail out cleanly if its render target is absent.
  if (!$('signal-rows')) return;
  const pairFilter = $('sig-filter-pair')?.value || '';
  const modeFilter = $('sig-filter-mode')?.value || '';
  const filtered = _allSignals.filter(s =>
    (!pairFilter || s.pair === pairFilter) &&
    (!modeFilter || s.dispatch_mode === modeFilter)
  );

  const rows = filtered.map(s => {
    const result      = s.dispatch_result || '';
    const shortResult = result.length > 80 ? result.slice(0, 80) + '…' : result;
    const _evtL = (s.level_type || s.event_type || '').toLowerCase();
    const _isBear = ['cross_below','fvg_bearish','_bearish','cross_under','death_cross',
        'macd_cross_down','exit_overbought','accel_flip_down','obv_distribution',
        'sma_cross_below','ema_cross_below','regression_upper','rsi_overbought',
        'bb_upper_touch'].some(t => _evtL.includes(t))
      || result.includes('bearish_signal') || result.includes('toxic_event');
    const dirLabel    = _isBear ? 'BEAR' : ((s.direction||'').includes('long') ? 'LONG' : 'BULL');
    const dirColor    = _isBear ? '#f66' : 'var(--green)';
    const conf        = typeof s.confidence === 'number' ? (s.confidence * 100).toFixed(0) + '%' : '—';
    const _stackBadge = (val, stack) => {
      if (!val) return '<span style="color:var(--muted);font-size:8px">—</span>';
      const opened = val.startsWith('opened:');
      const color  = opened ? (stack === 'live' ? 'var(--cyan)' : 'var(--green)') : 'rgba(255,255,255,.25)';
      const label  = opened ? `#${stack.toUpperCase()} ✓` : `#${stack.toUpperCase()} skip`;
      const reason = opened ? val.slice(7,23) : val.slice(5,40);
      return `<span style="font:700 7px ui-monospace,monospace;color:${color};border:1px solid ${color};border-radius:3px;padding:1px 5px" title="${val.replace(/"/g,'&quot;')}">${label}</span>`;
    };
    return `<tr>
      <td style="font:9px ui-monospace,monospace;color:var(--muted)">${tsTime(s.dispatched_at)}</td>
      <td><strong style="cursor:pointer;color:var(--cyan)" onclick="openFingerprintModal('${s.pair}')">${s.pair}</strong></td>
      <td style="font-size:9px;color:var(--cyan)">${(s.level_type || '').replace(/_/g,' ')}</td>
      <td style="color:${dirColor};font-size:9px;font-weight:700">${dirLabel}</td>
      <td style="font-size:9px">${conf}</td>
      <td style="display:flex;gap:4px;align-items:center;padding:6px 8px">${_stackBadge(s.paper_result,'paper')}</td>
      <td style="font-size:9px;color:var(--muted);max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="${result.replace(/"/g,'&quot;')}">${shortResult}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">No signals with current filters</td></tr>';

  $('signal-rows').innerHTML = rows;
}

// ── Router decisions (AI context detail) ──────────────────────────────────────

function renderRouterDecisions(dash) {
  const tbody = $('router-decision-rows');
  const sumEl  = $('router-stats');
  if (!tbody) return;

  const signals = dash.signals || [];

  // Aggregate stats
  const entered  = signals.filter(s => s.dispatch_mode === 'paper' || s.dispatch_mode === 'live').length;
  const skipped  = signals.filter(s => s.dispatch_mode === 'skipped').length;
  const zssVals  = signals.map(s => {
    const m = (s.dispatch_result || '').match(/zss=(\d+\.\d+)/);
    return m ? parseFloat(m[1]) : null;
  }).filter(v => v != null);
  const avgZss = zssVals.length ? zssVals.reduce((a,b)=>a+b,0)/zssVals.length : null;

  if (sumEl) {
    const zssColor = avgZss == null ? 'var(--muted)' : avgZss >= 0.6 ? 'var(--green)' : avgZss >= 0.4 ? '#ff9' : '#f66';
    sumEl.innerHTML = `
      <article><span>Total signals</span><strong>${signals.length}</strong></article>
      <article><span>Entered</span><strong style="color:var(--green)">${entered}</strong></article>
      <article><span>Skipped</span><strong style="color:var(--muted)">${skipped}</strong></article>
      <article><span>Avg ZSS</span><strong style="color:${zssColor}">${avgZss != null ? Math.round(avgZss*100) : '—'}</strong></article>`;
  }

  const minComp = (dash.auto_signal || {}).min_composite_score;

  const rows = signals.map((s, idx) => {
    const result = s.dispatch_result || '';
    const rt     = Twak.parseRouter(result);
    const isRule = rt.isRule;
    const source = rt.source;
    const _evtLow2  = (s.event_type || s.level_type || '').toLowerCase();
    const _isBear2  = ['cross_below','fvg_bearish','_bearish','cross_under','death_cross',
                        'macd_cross_down','exit_overbought','accel_flip_down','obv_distribution',
                        'sma_cross_below','ema_cross_below','regression_upper','rsi_overbought',
                        'bb_upper_touch'].some(t => _evtLow2.includes(t))
                   || result.includes('bearish_signal') || result.includes('toxic_event');
    const dirColor  = _isBear2 ? '#f66' : 'var(--green)';
    const conf = typeof s.confidence === 'number' ? s.confidence : null;
    const zss  = rt.zss;
    const zssColor  = zss == null ? 'var(--muted)' : zss >= 0.6 ? '#69ffad' : zss >= 0.4 ? '#ffc350' : '#f66';
    const zssBar = zss != null
      ? `<span class="minibar"><i style="width:${Math.round(zss*100)}%;background:${zssColor}"></i></span><span style="font-size:9px;color:${zssColor};font-weight:700">${Math.round(zss*100)}</span>`
      : '<span style="color:var(--muted)">—</span>';
    const routeAction = rt.action || (s.dispatch_mode || '?').toUpperCase();
    const dCls = isRule ? 'rule' : source === 'AI' ? 'ai' : 'skip';

    // decoded per-stack outcome cells
    const _outCell = (raw, isLive) => {
      const d = Twak.decodeReason(raw);
      const opened = d.verdict === 'OPENED';
      const cls = opened ? (isLive ? 'live' : 'paper') : d.kind === 'block' ? 'rule' : 'skip';
      const txt = opened ? '✓ OPEN' : d.verdict.slice(0, 16);
      return `<span class="dpill ${cls}" title="${d.plain.replace(/"/g,'&quot;')}">${txt}</span>`;
    };
    const hasOut = s.paper_result || s.live_result;
    // Paper page shows the PAPER outcome only (live execution result lives on the live page).
    const paperCell = hasOut ? _outCell(s.paper_result, false) : '<span style="color:var(--muted);font-size:8px">—</span>';

    const evt = (s.event_type || s.level_type || '').replace(/_/g,' ');
    const srcRaw = s.source || '';
    const srcColor = srcRaw === 'fingerprint' ? 'var(--cyan)' : srcRaw === 'cointopography' ? 'var(--green)' : srcRaw === 'token_worker' ? 'var(--amber)' : 'var(--muted)';
    const srcLabel = srcRaw ? srcRaw.replace('cointopography','topo').replace('token_worker','worker').slice(0,6) : '—';
    const health = s.health_state || '';
    const healthColor = health === 'healthy' ? 'var(--green)' : health === 'degraded' ? '#ffc350' : health === 'quarantined' ? '#f66' : 'var(--muted)';

    return `<tr class="trace-row" data-sig-idx="${idx}">
      <td class="seg-sig" style="width:14px;text-align:center"><span class="expand-caret">▸</span></td>
      <td class="seg-sig">
        <div style="font:9px ui-monospace,monospace;color:var(--muted)">${tsTime(s.dispatched_at)}</div>
        <strong style="font-size:11px">${s.pair}</strong>
      </td>
      <td style="font-size:9px;color:var(--cyan)">${evt || '—'}</td>
      <td style="white-space:nowrap">
        <span style="font:700 7px ui-monospace,monospace;color:${srcColor};border:1px solid ${srcColor};border-radius:3px;padding:1px 4px">${srcLabel}</span>
        ${health ? `<span style="font:700 7px ui-monospace,monospace;color:${healthColor};margin-left:4px">${health.slice(0,4).toUpperCase()}</span>` : ''}
      </td>
      <td class="seg-router">
        <span style="color:${dirColor};font:700 9px ui-monospace,monospace">${_isBear2 ? 'BEAR' : (s.direction||'LONG').toUpperCase().slice(0,4)}</span>
        <span style="font-size:8px;color:var(--muted)"> · ${conf != null ? (conf*100).toFixed(0)+'%' : '—'}</span>
      </td>
      <td style="white-space:nowrap">${zssBar}</td>
      <td style="font:9px ui-monospace,monospace">${Twak.fmtPrice(s.event_price)}</td>
      <td style="text-align:center">${Twak.volCell(s.event_volume_ratio)}</td>
      <td>${Twak.zoneCell(s.zone_context)}</td>
      <td><span class="dpill ${dCls}" title="${isRule ? (result.toLowerCase().includes('claude unavailable') ? '⚠ Rule fallback — Claude was unavailable' : 'Pre-flight filter ran — no qualifying setup') : source ? 'Claude AI decision' : 'Pre-filter / gate skip'}">${source ? source+': ' : ''}${routeAction}</span></td>
      <td class="seg-out">${paperCell}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="11" style="text-align:center;color:var(--muted)">No router decisions yet</td></tr>';

  tbody.innerHTML = rows;
  Twak.attachTraceExpand(tbody, signals, { minComposite: minComp });
  _renderPaperPipelineStrip(dash, signals);
}

// ── Backend-visibility pipeline strip (paper) ─────────────────────────────────
function _renderPaperPipelineStrip(dash, signals) {
  const ingest = dash.ingest || {};
  const pairs  = ingest.pairs || [];
  let minAge = null;
  for (const p of pairs) if (p.age_s != null && (minAge == null || p.age_s < minAge)) minAge = p.age_s;
  const fps = dash.fingerprints || [];
  const edgeCount = fps.filter(f => f.has_edge).length;
  const ws = ingest.worker_status || 'unknown';
  const set = (id, html) => { const e = $(id); if (e) e.innerHTML = html; };
  set('ppl-ingest', `${ws} · ${pairs.length} pairs`);
  set('ppl-fp', `${fps.length} FPs · ${edgeCount} w/ edge`);
  const reached = signals.filter(s => (s.dispatch_result||'').includes('ai_router:'));
  const ruleN = reached.filter(s => (s.dispatch_result||'').toLowerCase().includes('claude unavailable')).length;
  const filtN = reached.filter(s => (s.dispatch_result||'').includes('rule_fallback') && !(s.dispatch_result||'').toLowerCase().includes('claude unavailable')).length;
  const aiN2 = reached.length - ruleN - filtN;
  set('ppl-router', `${aiN2} AI · ${filtN} filt · ${ruleN} rule`);
  const entered = signals.filter(s => (s.paper_result||'').startsWith('opened:')).length;
  set('ppl-gate', `${signals.length} eval`);
  set('ppl-outcome', `${entered} opened · ${signals.length - entered} held`);
  const last = signals[0];
  if (last && last.dispatched_at) {
    const a = Math.round(Date.now()/1000 - last.dispatched_at);
    const at = a < 60 ? a+'s ago' : a < 3600 ? Math.round(a/60)+'m ago' : Math.round(a/3600)+'h ago';
    set('ppl-dispatched', `<i></i>dispatched <b>${at}</b>`);
  }
  if (minAge != null) {
    const at = minAge < 60 ? minAge+'s' : minAge < 3600 ? Math.round(minAge/60)+'m' : Math.round(minAge/3600)+'h';
    const chip = $('ppl-dataage');
    if (chip) { chip.innerHTML = `<i></i>data age <b>${at}</b>`; chip.className = 'pl-chip' + (minAge < 300 ? ' live' : ''); }
  }
  if (last) {
    const rt = Twak.parseRouter(last.dispatch_result);
    const chip = $('ppl-mode');
    if (chip) {
      const lbl = rt.isRule ? 'RULE' : rt.source === 'AI' ? 'AI' : 'PRE-FILTER';
      chip.className = 'pl-chip ' + (rt.isRule ? 'rule' : rt.source === 'AI' ? 'ai' : '');
      chip.innerHTML = `<i></i>last route <b>${lbl}</b>`;
    }
  }
}

// ── Recent level reactions ────────────────────────────────────────────────────

function renderRecentReactions(data) {
  const tbody = $('reactions-body');
  if (!tbody) return;
  // Accept either the flat /api/level-activity shape ({touches:[…]}) or the
  // dashboard's recent_touches (keyed by pair) so we can render from the
  // already-fetched dashboard payload without a second network round-trip.
  let touches;
  if (Array.isArray(data?.touches)) {
    touches = data.touches;
  } else if (data && typeof data === 'object') {
    touches = [].concat(...Object.values(data))
      .filter(t => t && t.touch_ts != null)
      .sort((a, b) => (b.touch_ts || 0) - (a.touch_ts || 0))
      .slice(0, 30);
  } else {
    touches = [];
  }
  if (!touches.length) {
    tbody.innerHTML = '<tr><td colspan="8" style="text-align:center;color:var(--muted)">No recent reactions</td></tr>';
    return;
  }
  tbody.innerHTML = touches.map(t => {
    const ago       = t.touch_ts ? Math.round(Date.now()/1000 - t.touch_ts) : null;
    const outcome   = t.outcome || 'pending';
    const outColor  = outcome === 'bounce_bullish' || outcome === 'breakout_bullish' ? 'var(--green)'
                    : outcome === 'bounce_bearish' || outcome === 'breakout_bearish' ? '#f66'
                    : outcome === 'choppy' ? '#ff9' : 'var(--muted)';
    const outIcon   = outcome.includes('bullish') ? '↑' : outcome.includes('bearish') ? '↓' : outcome === 'choppy' ? '~' : '?';
    const zss       = t.zone_strength_score ?? null;
    const zssColor  = zss == null ? 'var(--muted)' : zss >= 0.6 ? '#69ffad' : zss >= 0.4 ? '#ffc350' : '#f66';
    const zssBar    = zss != null
      ? `<div style="display:flex;gap:3px;align-items:center">
           <div style="background:rgba(0,0,0,.4);height:3px;width:36px;border-radius:2px;flex-shrink:0">
             <div style="width:${Math.round(zss*100)}%;height:100%;background:${zssColor};border-radius:2px"></div>
           </div>
           <span style="font-size:9px;color:${zssColor}">${Math.round(zss*100)}</span>
         </div>`
      : '—';
    const volColor  = (t.volume_ratio||1) > 2 ? 'var(--green)' : (t.volume_ratio||1) > 1.3 ? '#ff9' : 'var(--muted)';
    const atrColor  = (t.atr_intensity||0) > 1 ? 'var(--green)' : (t.atr_intensity||0) > 0.5 ? '#ff9' : 'var(--muted)';

    return `<tr>
      <td style="font:9px ui-monospace,monospace;color:var(--muted)">${ago != null ? ageStr(ago) + ' ago' : '—'}</td>
      <td><strong style="cursor:pointer;color:var(--cyan)" onclick="openFingerprintModal('${t.pair}')">${t.pair}</strong></td>
      <td style="font-size:9px;color:var(--cyan)">${(t.level_type||'').replace(/_/g,' ')}</td>
      <td style="font-size:9px;color:var(--muted)">${t.timeframe||'—'}</td>
      <td style="font-size:9px">${(t.candle_pattern||'none') !== 'none' ? (t.candle_pattern||'').replace(/_/g,' ') : '<span style="color:var(--muted)">—</span>'}</td>
      <td>${zssBar}</td>
      <td style="color:${volColor};font-size:9px">${(t.volume_ratio||1).toFixed(2)}×</td>
      <td><span style="color:${outColor};font:700 9px ui-monospace,monospace">${outIcon} ${outcome.replace(/_/g,' ')}</span>${t.atr_intensity != null ? `<span style="font-size:8px;color:${atrColor};margin-left:5px">${t.atr_intensity.toFixed(2)} ATR</span>` : ''}</td>
    </tr>`;
  }).join('');
}

// ── Stack cards ───────────────────────────────────────────────────────────────

function renderStackCards(dash) {
  const sm = dash.stack_metrics || {};
  const pos = dash.positions || [];
  const openPos = pos.filter(p => p.status === 'open');
  const unreal = openPos.reduce((s, p) => {
    const entry = p.fill_price || p.entry_price || 0;
    const mark  = _workerMap[p.pair]?.close_price || p.mark_price || entry;
    const qty   = p.quantity || 0;
    return s + (p.side === 'long' ? (mark - entry) * qty : (entry - mark) * qty);
  }, 0);

  const buckets = Object.entries(sm);
  if (!buckets.length) {
    $('stack-cards').innerHTML = '<p style="color:var(--muted);font:9px ui-monospace,monospace;grid-column:1/-1">No closed trades yet — cards appear after first position closes.</p>';
    return;
  }

  $('stack-cards').innerHTML = buckets.map(([key, m]) => {
    const winPct   = m.win_rate != null ? pctOf100(m.win_rate) : '—';
    const pnlColor = (m.total_pnl_usd || 0) >= 0 ? 'var(--green)' : '#f66';
    const unrealC  = unreal >= 0 ? 'var(--green)' : '#f66';
    const wr = m.win_rate ?? 0;
    const wrColor  = wr >= 0.55 ? 'var(--green)' : wr >= 0.45 ? '#ff9' : '#f66';
    return `<article class="panel" style="padding:18px">
      <p class="eyebrow">PAPER PORTFOLIO</p>
      <h3 style="margin:6px 0 4px;font:750 13px ui-monospace,monospace">${key.toUpperCase()}</h3>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:14px">
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">REALIZED PnL</span>
             <strong style="display:block;color:${pnlColor};font:750 15px ui-monospace,monospace">${fmtUsdPlain(m.total_pnl_usd)}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">UNREALIZED</span>
             <strong style="display:block;color:${unrealC};font:750 15px ui-monospace,monospace">${fmtUsdPlain(unreal)}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">WIN RATE</span>
             <strong style="display:block;color:${wrColor};font:750 14px ui-monospace,monospace">${winPct}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">PROFIT FACTOR</span>
             <strong style="display:block;font:750 14px ui-monospace,monospace">${fmt(m.profit_factor)}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">CLOSED</span>
             <strong style="display:block;font:750 14px ui-monospace,monospace">${m.trade_count ?? 0}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">OPEN NOW</span>
             <strong style="display:block;color:var(--cyan);font:750 14px ui-monospace,monospace">${openPos.length}</strong></div>
      </div>
      <div style="margin-top:10px;display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px">
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">AVG WIN</span>
             <strong style="display:block;color:var(--green);font:750 11px ui-monospace,monospace">${fmtUsdPlain(m.avg_win_usd)}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">AVG LOSS</span>
             <strong style="display:block;color:#f66;font:750 11px ui-monospace,monospace">${fmtUsdPlain(m.avg_loss_usd)}</strong></div>
        <div><span style="color:var(--muted);font:7px ui-monospace,monospace">EXPECTANCY</span>
             <strong style="display:block;font:750 11px ui-monospace,monospace">${fmtUsdPlain(m.expectancy_usd)}</strong></div>
      </div>
    </article>`;
  }).join('');
}

// ── Attribution ───────────────────────────────────────────────────────────────

function renderAttribution(dash) {
  const data = dash.attribution || {};
  const totals = data.totals || {};
  const wr = totals.win_rate;

  $('at-count').textContent = totals.count ?? '0';
  $('at-wr').textContent    = wr != null ? (wr * 100).toFixed(1) + '%' : '—';
  $('at-wr').style.color    = wr >= 0.55 ? 'var(--green)' : wr >= 0.45 ? '#ff9' : '#f66';
  $('at-pf').textContent    = totals.profit_factor != null ? totals.profit_factor.toFixed(2) : '—';
  $('at-r').textContent     = totals.avg_r != null ? totals.avg_r.toFixed(2) + 'R' : '—';
  $('at-pnl').textContent   = totals.total_pnl != null ? fmtUsdPlain(totals.total_pnl) : '—';
  $('at-pnl').style.color   = (totals.total_pnl || 0) >= 0 ? 'var(--green)' : '#f66';

  const tag = $('attr-totals-tag');
  if (tag) tag.textContent = totals.count ? totals.count + ' CLOSED TRADES' : 'NO DATA YET';

  const mkRows = (obj) => {
    const entries = Object.entries(obj || {}).sort((a, b) => (b[1].count || 0) - (a[1].count || 0));
    if (!entries.length) return '<tr><td colspan="4" style="text-align:center;color:var(--muted)">No data yet</td></tr>';
    return entries.map(([key, m]) => {
      const w = m.win_rate != null ? (m.win_rate * 100).toFixed(0) + '%' : '—';
      const wc = m.win_rate >= 0.55 ? 'var(--green)' : m.win_rate >= 0.45 ? '#ff9' : '#f66';
      return `<tr>
        <td style="font-size:9px">${key.replace(/_/g,' ')}</td>
        <td>${m.count}</td>
        <td style="color:${wc};font-weight:700">${w}</td>
        <td>${m.profit_factor?.toFixed(1) ?? '—'}</td>
      </tr>`;
    }).join('');
  };

  $('attr-level-rows').innerHTML  = mkRows(data.by_level_type);
  $('attr-edge-rows').innerHTML   = mkRows(data.by_edge_tier);
  $('attr-regime-rows').innerHTML = mkRows(data.by_regime);
}

// ── Fingerprint browser ───────────────────────────────────────────────────────

function renderFingerprintBrowser(dash) {
  _fpCache = dash.fingerprints || [];
  _applyFpFilters();
}

function _applyFpFilters() {
  const edgeOnly  = $('fp-edge-only')?.checked ?? true;
  const pairF     = $('fp-pair-filter')?.value || '';
  const tfF       = $('fp-tf-filter')?.value || '';

  let fps = _fpCache;
  if (edgeOnly) fps = fps.filter(f => f.has_edge);
  if (pairF)    fps = fps.filter(f => f.pair === pairF);
  if (tfF)      fps = fps.filter(f => f.timeframe === tfF);

  fps = [...fps].sort((a, b) => Math.abs(b.directional_edge || 0) - Math.abs(a.directional_edge || 0));

  if (!fps.length) {
    $('fp-browser-rows').innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted)">No fingerprints with current filters</td></tr>';
    return;
  }

  $('fp-browser-rows').innerHTML = fps.map(f => {
    const edge     = f.directional_edge || 0;
    const edgePct  = (edge * 100).toFixed(1);
    const edgeColor = f.has_edge ? (Math.abs(edge) >= 0.15 ? 'var(--green)' : '#ff9') : 'var(--muted)';
    const bullR    = (((f.bounce_bullish_rate || 0) + (f.breakout_bullish_rate || 0)) * 100).toFixed(0);
    const dir      = edge > 0.02 ? 'BULL' : edge < -0.02 ? 'BEAR' : 'CHOP';
    const dirColor = dir === 'BULL' ? 'var(--green)' : dir === 'BEAR' ? '#f66' : 'var(--muted)';
    const patterns = (() => { try { const p = JSON.parse(f.top_patterns || '[]'); return (Array.isArray(p) ? p[0] : p) || '—'; } catch { return '—'; } })();
    return `<tr style="cursor:pointer" onclick="openFingerprintModal('${f.pair}')">
      <td><strong style="color:var(--cyan)">${f.pair}</strong></td>
      <td style="font-size:9px;color:var(--muted)">${f.timeframe}</td>
      <td style="font-size:9px">${(f.level_type || '').replace(/_/g,' ')}</td>
      <td style="color:${edgeColor};font-weight:700">${edge >= 0 ? '+' : ''}${edgePct}%</td>
      <td style="color:var(--muted)">${(f.sample_count || 0).toLocaleString()}</td>
      <td>${bullR}%</td>
      <td style="font-size:8px;color:var(--muted)">${(patterns + '').replace(/_/g,' ')}</td>
      <td style="color:${dirColor};font-weight:700">${dir}</td>
      <td>${f.has_edge
        ? '<span style="color:var(--green);font-weight:700">✓ EDGE</span>'
        : '<span style="color:var(--muted)">—</span>'}</td>
    </tr>`;
  }).join('');
}

// ── Zone scanner ──────────────────────────────────────────────────────────────

function renderZoneStatus(dash) {
  const zones   = (dash.ingest || {}).zones || {};
  const autoSig = dash.auto_signal || {};

  const scanAge = zones.generated_at
    ? Math.round((Date.now() / 1000 - zones.generated_at) / 60) + 'm ago'
    : 'never';

  $('z-pairs').textContent     = zones.pairs_with_levels ?? '—';
  $('z-total').textContent     = zones.total_zones ?? '—';
  $('z-confirmed').textContent = zones.confirmed_pairs ?? '0';
  $('z-scan-age').textContent  = scanAge;
  $('z-auto').textContent      = autoSig.enabled ? 'ACTIVE' : 'OFF';
  $('z-auto').style.color      = autoSig.enabled ? 'var(--green)' : 'var(--muted)';
  $('z-conf').textContent      = autoSig.min_confidence != null ? (autoSig.min_confidence * 100).toFixed(0) + '%' : '—';
  $('z-max').textContent       = autoSig.max_open_auto ?? '—';
  $('z-notional').textContent  = autoSig.notional_usd != null ? fmtUsdPlain(autoSig.notional_usd) : '—';

  // Capacity display
  const paperOpen  = (dash.positions || []).filter(p => p.status === 'open').length;
  const paperMax   = autoSig.max_open_auto ?? '?';
  const capColor   = paperOpen >= paperMax ? '#f66' : paperOpen >= paperMax * 0.8 ? '#ff9' : 'var(--green)';
  if ($('z-open-now'))  $('z-open-now').textContent  = paperOpen;
  if ($('z-capacity'))  { $('z-capacity').textContent = `${paperOpen}/${paperMax}`; $('z-capacity').style.color = capColor; }

  // Pre-fill controls (only once to avoid overwriting user input)
  if (window.Twak && !$('ctrl-paper-max')?._knobbed) {
    Twak.makeKnob($('ctrl-paper-max'),      { min:1, max:10,  step:1, label:'Max auto open', unit:'#PAPER' });
    Twak.makeKnob($('ctrl-paper-notional'), { min:1, max:500, step:1, label:'Notional',      unit:'USD' });
  }
  const maxIn = $('ctrl-paper-max');
  const notIn = $('ctrl-paper-notional');
  const setKnob = (el, v) => { if (el && !el._filled) { el.value = v; el._filled = true; el._knobRender && el._knobRender(); } };
  setKnob(maxIn, autoSig.max_open_auto ?? 5);
  setKnob(notIn, autoSig.notional_usd ?? 50);

  const confirmed = (zones.confirmed_pairs ?? 0) > 0;
  $('zone-scanner-status').textContent = confirmed ? 'ZONE ACTIVE' : 'SCANNING';
  $('zone-scanner-status').style.color = confirmed ? 'var(--green)' : 'var(--cyan)';

  const topZones = zones.top_zones || [];
  $('zone-top-list').innerHTML = topZones.length
    ? topZones.map(z => `<div class="zone-row">
        <span>${z.pair}</span>
        <span style="color:var(--cyan)">${z.state}</span>
        <strong>${(z.conviction * 100).toFixed(0)}%</strong>
      </div>`).join('')
    : '<div style="color:var(--muted);font:8px ui-monospace,monospace;padding:8px 0">No confirmed zones — scanner running every 5 min</div>';
}

// ── Full positions table ──────────────────────────────────────────────────────

async function closePosition(positionId) {
  if (!confirm('Close this position at current mark price?\n\n' + positionId)) return;
  try {
    const r = await fetch('/api/paper-trading/remove', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({position_id: positionId, reason: 'manual_close_ui'}),
    });
    const data = await r.json();
    if (r.ok) refresh();
    else alert('Close failed: ' + (data.error || JSON.stringify(data)));
  } catch (e) { alert('Error: ' + e.message); }
}

// ── Position ledger with open/closed/errored/all tabs ──────────────────────────
let _posTab = 'open';            // active tab
let _posOpen = [];               // open positions (from dashboard)
let _posClosedFetched = false;   // lazy-fetch guard for attribution
let _posClosed = [];             // closed (non-errored) trades from attribution
let _posErrored = [];            // errored/cancelled/expired trades

// An exit_reason / status that indicates an error, cancel or expire.
function _isErroredTrade(p) {
  const s = String(p.exit_reason || p.status || '').toLowerCase();
  return /error|cancel|expire/.test(s);
}

function _renderPosRow(p) {
  const isOpen  = p.status === 'open';
  const entry   = p.fill_price || p.entry_price || 0;
  const mark    = _workerMap[p.pair]?.close_price || p.mark_price || entry;
  const qty     = p.quantity || 0;
  const pnl     = isOpen
    ? (p.side === 'long' ? (mark - entry) * qty : (entry - mark) * qty)
    : (p.realized_pnl_usd || 0);
  const pnlColor = pnl >= 0 ? 'var(--green)' : '#f66';
  const errored  = !isOpen && _isErroredTrade(p);
  const pnlLabel = isOpen ? `${fmtUsd(pnl)} unreal.`
                 : (p.realized_pnl_usd != null ? `${fmtUsd(pnl)} real.` : '—');
  const rTxt     = p.r_multiple != null ? `  <span style="color:var(--muted);font-size:8px">${Number(p.r_multiple).toFixed(2)}R</span>` : '';
  const statusBadge = isOpen
    ? `<span style="color:var(--green);font-weight:700">OPEN</span>`
    : `<span style="color:${errored ? '#ffc350' : 'var(--muted)'}">${(p.exit_reason || p.status || '').toUpperCase().replace(/_/g,' ')}</span>`;
  const side = p.side || (p.strategy ? '' : '');

  return `<tr>
    <td>${statusBadge}</td>
    <td><strong style="cursor:pointer;color:var(--cyan)" onclick="openFingerprintModal('${p.pair}')">${p.pair}</strong></td>
    <td style="color:${side==='long'?'var(--green)':side==='short'?'#f66':'var(--muted)'};font-size:9px;font-weight:700">${side ? side.toUpperCase() : (p.strategy ? String(p.strategy).replace('RoutedEventStrategy','routed').slice(0,8) : '—')}</td>
    <td><strong>${fmt(entry, 4)}</strong></td>
    <td style="color:#f66;font-size:9px">${p.stop_price ? fmt(p.stop_price, 4) : '—'}</td>
    <td style="color:var(--green);font-size:9px">${p.take_profit_price ? fmt(p.take_profit_price, 4) : '—'}</td>
    <td>${isOpen ? fmt(mark, 4) : (p.exit_price ? fmt(p.exit_price, 4) : '—')}</td>
    <td>${fmtUsdPlain(p.notional_usd)}</td>
    <td style="color:${pnlColor}">${pnlLabel}${rTxt}</td>
    <td style="font-size:9px;color:var(--cyan)">${(p.level_type || '—').replace(/_/g,' ')}</td>
    <td style="font-size:9px;color:var(--muted)">${tsTime(p.opened_at)}</td>
    <td>${isOpen
      ? `<button onclick="closePosition('${p.position_id}')" style="background:transparent;border:1px solid #f66;color:#f66;font:700 8px ui-monospace,monospace;padding:3px 7px;cursor:pointer;border-radius:3px">✕</button>`
      : `<span style="font-size:8px;color:var(--muted)">${tsTime(p.closed_at)}</span>`}</td>
  </tr>`;
}

function renderPositionsTable(dash) {
  _posOpen = (dash.positions || []).filter(p => p.status === 'open');
  // seed closed/errored from in-memory dashboard until attribution is fetched
  if (!_posClosedFetched) {
    const dashClosed = (dash.positions || []).filter(p => p.status !== 'open');
    _posClosed  = dashClosed.filter(p => !_isErroredTrade(p));
    _posErrored = dashClosed.filter(_isErroredTrade);
  }
  _paintPositions();
}

function _paintPositions() {
  const open    = [..._posOpen].sort((a,b)=>(b.opened_at||0)-(a.opened_at||0));
  const closed  = [..._posClosed].sort((a,b)=>((b.closed_at||b.opened_at)||0)-((a.closed_at||a.opened_at)||0));
  const errored = [..._posErrored].sort((a,b)=>((b.closed_at||b.opened_at)||0)-((a.closed_at||a.opened_at)||0));

  // tab counts
  const setCount = (id, n) => { const e = $(id); if (e) e.textContent = n; };
  setCount('paper-tab-open', open.length);
  setCount('paper-tab-closed', closed.length);
  setCount('paper-tab-errored', errored.length);
  setCount('paper-tab-all', open.length + closed.length + errored.length);

  let list, empty;
  if (_posTab === 'open')         { list = open;    empty = 'No open positions'; }
  else if (_posTab === 'closed')  { list = closed;  empty = 'No closed positions'; }
  else if (_posTab === 'errored') { list = errored; empty = 'No errored positions'; }
  else                            { list = [...open, ...closed, ...errored]; empty = 'No positions'; }

  const rows = list.map(_renderPosRow).join('')
    || `<tr><td colspan="12" style="text-align:center;color:var(--muted)">${empty}</td></tr>`;
  const el = $('positions-rows');
  if (el) el.innerHTML = rows;
}

async function _fetchPaperClosed() {
  if (_posClosedFetched) return;
  try {
    const data = await api('/api/paper-trading/attribution');
    const trades = (data.trades || []).map(t => ({ ...t, status: t.status || 'closed' }));
    _posClosed  = trades.filter(t => !_isErroredTrade(t));
    _posErrored = trades.filter(_isErroredTrade);
    _posClosedFetched = true;
  } catch (e) {
    console.warn('attribution fetch failed:', e);
  }
}

function _wirePaperPosTabs() {
  const tabs = $('paper-pos-tabs');
  if (!tabs || tabs._wired) return;
  tabs._wired = true;
  tabs.addEventListener('click', async e => {
    const btn = e.target.closest('.pos-tab');
    if (!btn) return;
    _posTab = btn.dataset.postab;
    tabs.querySelectorAll('.pos-tab').forEach(b => b.classList.toggle('active', b === btn));
    if ((_posTab === 'closed' || _posTab === 'errored' || _posTab === 'all') && !_posClosedFetched) {
      await _fetchPaperClosed();
    }
    _paintPositions();
  });
}

// ── Restraints ────────────────────────────────────────────────────────────────

async function loadRestraints() {
  try {
    const data = await api('/api/restraints?limit=80');
    const s = data.summary || {};
    $('r-total').textContent     = s.total_restraints ?? '0';
    $('r-protected').textContent = fmtUsdPlain(s.total_protected_usd);
    const byGate = (s.by_gate || []);
    $('r-top-gate').textContent  = byGate[0]?.gate || '—';
    const countFor = g => (byGate.find(x => x.gate === g)?.n ?? 0);
    $('r-kill').textContent   = countFor('kill_switch');
    $('r-dd').textContent     = countFor('drawdown');
    $('r-stale').textContent  = countFor('stale_data');
    $('r-allow').textContent  = countFor('allowlist');
    $('r-conf').textContent   = countFor('confidence');
    $('restraint-rows').innerHTML = (data.restraints || []).map(r => `
      <tr>
        <td style="color:var(--green)">${r.gate}</td>
        <td>${r.pair || '—'}</td>
        <td style="max-width:280px;overflow:hidden;text-overflow:ellipsis;font-size:9px">${r.reason}</td>
        <td>${fmtUsdPlain(r.would_have_traded_notional)}</td>
        <td>${fmtUsdPlain(r.money_protected_estimate)}</td>
        <td style="font-size:9px">${tsTime(r.created_at)}</td>
      </tr>`).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">No restraint records</td></tr>';
  } catch (e) {
    $('restraint-rows').innerHTML = `<tr><td colspan="6" style="color:#f66">${e.message}</td></tr>`;
  }
}

// ── x402 ─────────────────────────────────────────────────────────────────────

async function loadX402() {
  try {
    const data = await api('/api/x402/journal');
    const s = data.summary || {};
    $('x402-attempts').textContent = s.total_attempts ?? '0';
    $('x402-approved').textContent = s.total_approved ?? '0';
    $('x402-rejected').textContent = s.total_rejected ?? '0';
    $('x402-changed').textContent  = s.changed_decisions ?? '0';
    $('x402-spent').textContent    = fmtUsdPlain(s.total_spent_usd);
    $('x402-rows').innerHTML = (data.records || []).map(r => `
      <tr>
        <td style="font:9px ui-monospace,monospace;max-width:160px;overflow:hidden;text-overflow:ellipsis">${r.decision_id}</td>
        <td>${r.provider || '—'}</td>
        <td>${fmtUsdPlain(r.quoted_cost_usd)}</td>
        <td style="color:${r.approved?'var(--green)':'#f66'}">${r.approved ? 'YES' : 'NO'}</td>
        <td style="color:${r.changed_decision?'var(--green)':'var(--muted)'}">${r.changed_decision ? 'YES' : '—'}</td>
        <td style="font-size:9px">${tsTime(r.created_at)}</td>
      </tr>`).join('') || '<tr><td colspan="6" style="text-align:center;color:var(--muted)">No x402 activity</td></tr>';
  } catch (e) {
    $('x402-rows').innerHTML = `<tr><td colspan="6" style="color:#f66">${e.message}</td></tr>`;
  }
}

// ── Fingerprint modal ─────────────────────────────────────────────────────────

async function openFingerprintModal(pair) {
  const modal = $('fp-modal');
  if (!modal) return;
  $('fp-modal-title').textContent = pair;
  $('fp-modal-subtitle').textContent = 'Loading fingerprint data…';
  $('fp-modal-content').innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;padding:20px 0 10px">Fetching…</div>';
  modal.classList.add('open');

  try {
    const data = await api('/api/fingerprints/detail?pair=' + encodeURIComponent(pair));
    const fps  = data.fingerprints || [];
    const touches = data.recent_touches || [];

    $('fp-modal-subtitle').textContent = `${fps.length} fingerprints · ${data.with_edge ?? 0} with edge · ${touches.length} recent touches`;

    // Top fingerprints table
    const fpRows = [...fps]
      .sort((a, b) => Math.abs(b.directional_edge || 0) - Math.abs(a.directional_edge || 0))
      .map(f => {
        const edge = f.directional_edge || 0;
        const ec = f.has_edge ? (Math.abs(edge) >= 0.15 ? 'var(--green)' : '#ff9') : 'var(--muted)';
        const patterns = (() => { try { const p = JSON.parse(f.top_patterns || '[]'); return Array.isArray(p) ? p.slice(0,3).join(', ') : '—'; } catch { return '—'; } })();
        return `<tr>
          <td style="color:var(--cyan);font-size:9px">${f.timeframe}</td>
          <td style="font-size:9px">${(f.level_type||'').replace(/_/g,' ')}</td>
          <td style="color:${ec};font-weight:700">${edge>=0?'+':''}${(edge*100).toFixed(1)}%</td>
          <td style="color:var(--muted)">${(f.sample_count||0).toLocaleString()}</td>
          <td>${(((f.bounce_bullish_rate||0)+(f.breakout_bullish_rate||0))*100).toFixed(0)}%</td>
          <td>${(((f.bounce_bearish_rate||0)+(f.breakout_bearish_rate||0))*100).toFixed(0)}%</td>
          <td style="font-size:8px;color:var(--muted)">${patterns.replace(/_/g,' ')}</td>
          <td>${f.has_edge?'<span style="color:var(--green);font-weight:700">✓</span>':'—'}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="8" style="text-align:center;color:var(--muted)">No fingerprints</td></tr>';

    // Recent touches
    const touchRows = touches.slice(0, 20).map(t => {
      const ago = t.touch_ts ? Math.round(Date.now()/1000 - t.touch_ts) : null;
      const outColor = t.outcome === 'bounce_bullish' ? 'var(--green)' : t.outcome === 'bounce_bearish' ? '#f66' : 'var(--muted)';
      const zss = t.zone_strength_score ?? null;
      const zssColor = zss == null ? 'var(--muted)' : zss >= 0.6 ? '#69ffad' : zss >= 0.4 ? '#ffc350' : '#f66';
      const zssTxt  = zss != null ? `<span style="color:${zssColor};font-weight:700">${Math.round(zss*100)}</span>` : '—';
      return `<tr>
        <td style="color:var(--muted);font-size:9px">${ago != null ? ageStr(ago) + ' ago' : '—'}</td>
        <td style="font-size:9px;color:var(--cyan)">${(t.level_type||'').replace(/_/g,' ')}</td>
        <td style="font-size:9px">${t.timeframe||'—'}</td>
        <td style="font-size:9px">${t.candle_pattern !== 'none' ? (t.candle_pattern||'—').replace(/_/g,' ') : '—'}</td>
        <td style="font-size:9px;color:var(--muted)">${t.regime||'—'}</td>
        <td style="font-size:9px;text-align:center">${zssTxt}</td>
        <td style="color:${outColor};font-size:9px">${t.outcome ? t.outcome.replace(/_/g,' ') : 'pending'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">No recent touches</td></tr>';

    $('fp-modal-content').innerHTML = `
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
          <thead><tr><th>Age</th><th>Level Type</th><th>TF</th><th>Pattern</th><th>Regime</th><th>ZSS</th><th>Outcome</th></tr></thead>
          <tbody>${touchRows}</tbody>
        </table>
      </div>`;
  } catch (e) {
    $('fp-modal-subtitle').textContent = 'Error loading data';
    $('fp-modal-content').innerHTML = `<p style="color:#f66;font:9px ui-monospace,monospace">${e.message}</p>`;
  }
}

function closeFingerprintModal() {
  const modal = $('fp-modal');
  if (modal) modal.classList.remove('open');
}

// Modal close handlers
$('fp-modal-close')?.addEventListener('click', closeFingerprintModal);
$('fp-modal')?.addEventListener('click', e => { if (e.target === $('fp-modal')) closeFingerprintModal(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeFingerprintModal(); });

// ── Main refresh ──────────────────────────────────────────────────────────────

async function refresh() {
  try {
    await fetchDashboardCached();
  } catch (e) {
    console.error('Dashboard fetch failed:', e);
  }

  // Secondary sections — fire in parallel, each fault-tolerant.
  // Recent reactions are derived from the dashboard's recent_touches inside
  // renderAll(), so we no longer round-trip to /api/level-activity here.
  Promise.all([
    loadRestraints(),
    loadX402(),
  ]);
}

// ── Stack control save handlers ───────────────────────────────────────────────

$('ctrl-paper-save')?.addEventListener('click', async () => {
  const maxVal = parseInt($('ctrl-paper-max')?.value);
  const notVal = parseFloat($('ctrl-paper-notional')?.value);
  const res    = $('ctrl-paper-result');
  if (!maxVal || maxVal < 1 || maxVal > 10) { if (res) res.textContent = 'max_open must be 1–10'; return; }
  if (!notVal || notVal <= 0) { if (res) res.textContent = 'notional must be > 0'; return; }
  try {
    await api('/api/paper-trading/auto-signal', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({ max_open_auto: maxVal, notional_usd: notVal }),
    });
    if (res) { res.textContent = 'Saved ✓'; res.style.color = 'var(--green)'; }
    await fetchDashboardCached();
  } catch(e) {
    if (res) { res.textContent = e.message; res.style.color = '#f66'; }
  }
});

// ── Event listeners ───────────────────────────────────────────────────────────
$('refresh-btn')?.addEventListener('click', refresh);
$('sig-filter-mode')?.addEventListener('change', _applySignalFilters);
$('sig-filter-pair')?.addEventListener('change', _applySignalFilters);
['fp-pair-filter','fp-tf-filter','fp-edge-only'].forEach(id =>
  document.getElementById(id)?.addEventListener('change', _applyFpFilters)
);

// ── Boot ──────────────────────────────────────────────────────────────────────
updateCountdown();
refresh();
setInterval(refresh, 30_000);
setInterval(updateCountdown, 60_000);
