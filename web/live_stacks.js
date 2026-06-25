/* Live Stacks dashboard — TWAK preview, BSC verification, portfolio tracking */
'use strict';

const $ = id => document.getElementById(id);
const fmt = (v, dec=2) => v == null ? '—' : Number(v).toFixed(dec);
const fmtUsd = v => v == null ? '—' : '$' + Number(v).toFixed(2);
const ts = v => v ? new Date(v * 1000).toLocaleString() : '—';
const tsTime = v => v ? new Date(v * 1000).toLocaleTimeString() : '—';
const pct = v => v == null ? '—' : Number(v).toFixed(2) + '%';
const trunc = (s, n=20) => !s ? '—' : s.length > n ? s.slice(0, n) + '…' : s;
const ageStr = s => s == null ? '—' : s < 60 ? s + 's' : s < 3600 ? Math.round(s/60) + 'm' : Math.round(s/3600) + 'h';

// ── Stale-while-revalidate cache ──────────────────────────────────────────────
const _livePageCache = {};

async function api(path, opts, timeoutMs = 12000) {
  const ctrl = new AbortController();
  const tid  = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(path, { signal: ctrl.signal, ...opts });
    if (!r.ok) throw new Error(`${path} → ${r.status}`);
    const data = await r.json();
    if (!opts || opts.method === undefined || opts.method === 'GET') {
      _livePageCache[path] = { data, ts: Date.now() };
    }
    return data;
  } finally {
    clearTimeout(tid);
  }
}

async function apiCachedLive(path, renderFn, maxAgeMs = 30000) {
  const cached = _livePageCache[path];
  if (cached) {
    try { renderFn(cached.data); } catch(e) { console.warn('render from cache:', e); }
    if (Date.now() - cached.ts < maxAgeMs) return cached.data;
  }
  const fresh = await api(path);
  renderFn(fresh);
  return fresh;
}

async function post(path, body) {
  return api(path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body),
  });
}

// NOTE: The competition registration panel + its loadCompeteStatus()/register
// handlers were removed — live_stacks.html has no #compete-* / #c-* elements, so
// that code never had a render target (it silently threw on every refresh).
// Competition registration lives on the wallet/vault page.

// ── Gate status ───────────────────────────────────────────────────────────────

async function loadGateStatus() {
  try {
    // Two independent gates: control/status carries authorization + estop;
    // auto-signal carries the FINAL on-chain switch (live_broadcast_armed).
    const [s, autoSig] = await Promise.all([
      api('/api/control/status'),
      api('/api/live-trading/auto-signal').catch(() => ({})),
    ]);

    const estop = s.emergency_stop;
    const auth  = s.live_execution_authorized;
    const level = (s.autonomy_level || '').toUpperCase();
    const broadcastArmed = !!autoSig.live_broadcast_armed;

    $('g-estop').textContent  = estop ? 'ACTIVE' : 'CLEAR';
    $('g-estop').style.color  = estop ? '#f66' : 'var(--green)';
    $('g-auth').textContent   = auth ? 'YES' : 'NO';
    $('g-auth').style.color   = auth ? 'var(--green)' : '#f66';
    $('g-level').textContent  = level;
    $('g-addr').textContent   = s.wallet_address || '—';
    $('g-chain').textContent  = (s.chain || 'bsc').toUpperCase();
    $('g-exec').textContent   = s.execution_provider || '—';
    $('live-auth-btn').disabled = !!estop || !!auth;
    $('live-revoke-btn').disabled = !auth;
    $('live-auth-result').textContent = estop
      ? 'EMERGENCY STOP BLOCKS AUTHORIZATION'
      : auth ? 'LIVE AUTHORIZATION PRESENT' : 'LIVE AUTHORIZATION REQUIRED';
    $('live-auth-result').style.color = estop ? '#f66' : auth ? 'var(--green)' : 'var(--muted)';

    const pill = $('live-status-pill');
    const badge = $('gate-badge');
    if (estop || !auth) {
      // No authorization (or estop) → nothing can fire: preview only.
      pill.className = 'status-pill';
      pill.innerHTML = '<span></span> PREVIEW ONLY';
      badge.textContent = 'BLOCKED / PREVIEW ONLY — execution not authorized';
      badge.style.color = '#f66';
    } else if (!broadcastArmed) {
      // Authorized but the final on-chain switch is OFF → real quotes, no broadcast.
      pill.className = 'status-pill';
      pill.innerHTML = '<span></span> PREVIEW · DISARMED';
      badge.textContent = 'AUTHORIZED · PREVIEW (broadcast disarmed)';
      badge.style.color = '#ffc350';
    } else {
      // Authorized AND broadcast armed → real on-chain trades.
      pill.className = 'status-pill online';
      pill.innerHTML = '<span></span> LIVE BROADCASTING';
      badge.textContent = 'LIVE BROADCASTING — real trades';
      badge.style.color = '#f66';
    }
  } catch (e) {
    console.warn('gate status error', e);
  }
}

async function setLiveAuthorization(authorized) {
  const result = $('live-auth-result');
  result.textContent = authorized ? 'AUTHORIZING…' : 'REVOKING…';
  result.style.color = 'var(--cyan)';
  try {
    await api('/api/live-authorization', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({authorized}),
    });
    result.textContent = authorized ? 'LIVE AUTHORIZATION PRESENT' : 'LIVE AUTHORIZATION REVOKED';
    result.style.color = authorized ? 'var(--green)' : 'var(--muted)';
    await loadGateStatus();
  } catch (e) {
    result.textContent = 'ERROR: ' + e.message;
    result.style.color = '#f66';
  }
}

$('live-auth-btn')?.addEventListener('click', () => setLiveAuthorization(true));
$('live-revoke-btn')?.addEventListener('click', () => setLiveAuthorization(false));

// ── Portfolio status ──────────────────────────────────────────────────────────

async function loadPortfolioStatus() {
  try {
    const data = await api('/api/portfolio/status');
    $('p-value').textContent   = fmtUsd(data.wallet_value_usd);
    $('p-reserve').textContent = data.reserve_ok ? 'OK' : 'BELOW FLOOR';
    $('p-reserve').style.color = data.reserve_ok ? 'var(--green)' : '#f66';
    $('p-trades').textContent  = data.daily_trade_count ?? '—';
    $('p-target').textContent  = data.daily_trade_target ?? '—';
    $('p-pnl').textContent     = fmtUsd(data.realized_pnl_today_usd);
    $('p-dd').textContent      = pct(data.drawdown_from_peak_pct);
    $('p-peak').textContent    = fmtUsd(data.peak_value_usd);

    // daily trades: update gate row
    const met = data.daily_target_met;
    $('g-daily').textContent = `${data.daily_trade_count ?? 0} / ${data.daily_trade_target ?? 1}`;
    $('g-daily').style.color = met ? 'var(--green)' : 'var(--muted)';
    const resOk = data.reserve_ok;
    $('g-reserve').textContent = resOk ? 'OK' : 'BELOW $1.00';
    $('g-reserve').style.color = resOk ? 'var(--green)' : '#f66';
  } catch (e) {
    console.warn('portfolio status error', e);
  }
}

// ── TWAK wallet ───────────────────────────────────────────────────────────────

async function loadTwakWallet() {
  try {
    const data = await api('/api/twak/wallet');
    $('twak-wallet-raw').textContent = JSON.stringify(data, null, 2);
  } catch (e) {
    $('twak-wallet-raw').textContent = 'Error: ' + e.message;
  }
}

// ── Quote / Preview ───────────────────────────────────────────────────────────

$('quote-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('quote-result').textContent = 'Requesting quote…';
  try {
    const result = await post('/api/twak/quote', {
      pair: $('q-pair').value,
      side: $('q-side').value,
      notional_usd: Number($('q-notional').value),
      from_token_address: $('q-from').value,
      to_token_address: $('q-to').value,
      chain: 'bsc',
    });
    $('quote-result').textContent = JSON.stringify(result, null, 2);
  } catch (e) {
    $('quote-result').textContent = 'Error: ' + e.message;
  }
});

$('preview-btn').addEventListener('click', async () => {
  const decisionId = $('q-decision').value.trim();
  if (!decisionId) {
    $('quote-result').textContent = 'Error: Decision ID is required for preview.';
    return;
  }
  $('quote-result').textContent = 'Requesting preview…';
  try {
    const result = await post('/api/twak/preview', {
      pair: $('q-pair').value,
      side: $('q-side').value,
      notional_usd: Number($('q-notional').value),
      decision_id: decisionId,
      from_token_address: $('q-from').value,
      to_token_address: $('q-to').value,
      chain: 'bsc',
    });
    $('quote-result').textContent = JSON.stringify(result, null, 2);
  } catch (e) {
    $('quote-result').textContent = 'Error: ' + e.message;
  }
});

// ── BSC Verifier ──────────────────────────────────────────────────────────────

$('verify-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('verify-result').textContent = 'Verifying…';
  try {
    const result = await post('/api/bsc/verify', {
      tx_hash: $('v-hash').value.trim(),
      expected_sender: $('v-sender').value.trim(),
      expected_token_contract: $('v-token').value.trim(),
    });
    const color = result.verified ? 'var(--green)' : '#f66';
    $('verify-result').style.color = color;
    $('verify-result').textContent = JSON.stringify(result, null, 2);
  } catch (e) {
    $('verify-result').textContent = 'Error: ' + e.message;
  }
});

const age = s => s == null ? '—' : s < 60 ? s + 's' : Math.round(s/60) + 'm';

// Live positions (postgres live_positions) expose `direction`/`close_reason`,
// not the `side`/`exit_reason`/`exit_price` names the paper renderers use.
// Normalize once at ingestion so every downstream reader sees consistent fields
// (without this, open-position PnL takes the wrong sign and the Side column is
// blank).
function _normLivePos(p) {
  return {
    ...p,
    side:        p.side || p.direction,
    exit_reason: p.exit_reason || p.close_reason || (p.status !== 'open' ? p.status : ''),
    exit_price:  p.exit_price != null ? p.exit_price : p.mark_price,
  };
}

// ── Live positions ticker ─────────────────────────────────────────────────────

function renderLivePositions(dash) {
  const open   = (dash.live_positions || []).map(_normLivePos).filter(p => p.status === 'open' || p.status === 'pending');
  const ticker = $('live-positions-ticker');
  const updEl  = $('live-ticker-updated');
  if (!ticker) return;

  if (!open.length) {
    ticker.innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;grid-column:1/-1;padding:8px 0">No open positions</div>';
    if (updEl) updEl.textContent = 'No open positions';
    return;
  }
  if (updEl) updEl.textContent = 'Updated ' + new Date().toLocaleTimeString();

  ticker.innerHTML = open.map(p => {
    const entry    = parseFloat(p.fill_price || p.entry_price || 0);
    const wScore   = _liveWorkerCache[p.pair];
    const mark     = wScore?.close_price || parseFloat(p.mark_price || entry);
    const qty      = parseFloat(p.quantity || 0);
    const notional = parseFloat(p.notional_usd || 0);
    // Live positions carry `direction` (not `side`); default long (spot-long only)
    // so the sign is never flipped — this was showing losses as gains.
    const side     = String(p.side || p.direction || 'long').toLowerCase();
    const pnl      = side === 'short' ? (entry - mark) * qty : (mark - entry) * qty;
    const pnlPct   = entry > 0 ? (side === 'short' ? (entry - mark) : (mark - entry)) / entry * 100 : 0;
    const pnlColor = pnl >= 0 ? 'var(--green)' : '#f66';
    const border   = pnl >= 0 ? '105,255,173' : '255,82,99';

    const stop = p.stop_price  ? parseFloat(p.stop_price) : null;
    const tp   = p.take_profit_price ? parseFloat(p.take_profit_price) : null;

    let rrPct = 50;
    if (stop && tp && entry > 0) rrPct = Math.max(0, Math.min(100, ((mark - stop) / (tp - stop)) * 100));
    const rrBar = (stop && tp) ? `
      <div class="rr-bar-wrap">
        <div class="rr-bar-stop" style="width:${Math.max(0,(entry-stop)/(tp-stop)*100).toFixed(1)}%"></div>
        <div class="rr-bar-tp"   style="width:${Math.max(0,(tp-entry)/(tp-stop)*100).toFixed(1)}%"></div>
        <div class="rr-bar-mark" style="left:${rrPct.toFixed(1)}%"></div>
      </div>` : '';

    const stopDist = stop && entry ? ((entry-stop)/entry*100).toFixed(1) : null;
    const tpDist   = tp   && entry ? ((tp-entry)/entry*100).toFixed(1)   : null;

    const stackLabel = (p.mode || 'live').toUpperCase();
    const stackColor = stackLabel === 'LIVE' ? 'var(--cyan)' : 'var(--green)';
    return `<div class="pos-card" onclick="openFingerprintModal('${p.pair}')" title="Click for cointopography map + fingerprint report" style="cursor:pointer;border:1px solid rgba(${border},.22)">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:7px">
        <div style="display:flex;align-items:center;gap:7px">
          <strong style="font:750 13px ui-monospace,monospace">${p.pair}</strong>
          <span style="font:700 7px ui-monospace,monospace;color:${stackColor};border:1px solid ${stackColor};border-radius:3px;padding:1px 5px;letter-spacing:.05em">#${stackLabel}</span>
        </div>
        ${p.status === 'pending'
          ? `<span style="font:700 9px ui-monospace,monospace;color:var(--amber);border:1px solid var(--amber);border-radius:3px;padding:1px 6px;letter-spacing:.05em">PENDING</span>`
          : `<span style="font:700 12px ui-monospace,monospace;color:${pnlColor}">${pnl >= 0 ? '+' : ''}${pnl.toFixed(2)}</span>`}
      </div>
      ${rrBar}
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:3px 10px;font:8px ui-monospace,monospace;margin-top:8px">
        <span style="color:var(--muted)">Entry</span><span>${entry.toPrecision(6)}</span>
        <span style="color:var(--muted)">Mark</span><span style="color:${pnlColor}">${mark.toPrecision(6)}</span>
        <span style="color:var(--muted)">PnL%</span><span style="color:${pnlColor}">${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%</span>
        <span style="color:var(--muted)">Notional</span><span>${fmtUsd(notional)}</span>
        ${stop ? `<span style="color:var(--muted)">Stop</span><span style="color:#f66">${stop.toPrecision(5)} (-${stopDist}%)</span>` : ''}
        ${tp   ? `<span style="color:var(--muted)">TP</span><span style="color:#69ffad">${tp.toPrecision(5)} (+${tpDist}%)</span>`   : ''}
      </div>
      <div style="font:7px ui-monospace,monospace;color:var(--muted);margin-top:7px;border-top:1px solid rgba(255,255,255,.04);padding-top:5px">
        ${p.level_type || '—'} · ${p.strategy || '—'}
      </div>
    </div>`;
  }).join('');
}

// ── Live position history tabs (open · closed · errored · all) ────────────────
let _livePosTab = 'open';
let _livePosOpen = [];
let _livePosClosedFetched = false;
let _livePosClosed = [];
let _livePosErrored = [];

function _liveIsErrored(p) {
  const s = String(p.exit_reason || p.status || '').toLowerCase();
  return /error|cancel|expire/.test(s);
}

function _liveRenderPosRow(p) {
  const isOpen  = p.status === 'open';
  const entry   = parseFloat(p.fill_price || p.entry_price || 0);
  const mark    = isOpen ? (_liveWorkerCache[p.pair]?.close_price || parseFloat(p.mark_price || entry)) : parseFloat(p.exit_price || 0);
  const pnl     = (p.realized_pnl_usd != null) ? Number(p.realized_pnl_usd)
                : (p.side === 'long' ? (mark - entry) * (p.quantity||0) : (entry - mark) * (p.quantity||0));
  const pnlColor = pnl >= 0 ? 'var(--green)' : '#f66';
  const errored  = !isOpen && _liveIsErrored(p);
  const side     = p.side || '';
  const exitReason = p.exit_reason || (isOpen ? '' : (p.status || ''));
  const statusBadge = isOpen
    ? `<span style="color:var(--cyan);font-weight:700">OPEN</span>`
    : `<span style="color:${errored ? '#ffc350' : 'var(--muted)'}">${String(exitReason).toUpperCase().replace(/_/g,' ') || 'CLOSED'}</span>`;

  return `<tr>
    <td>${statusBadge}</td>
    <td><strong style="cursor:pointer;color:var(--cyan)" onclick="openFingerprintModal('${p.pair}')">${p.pair}</strong></td>
    <td style="color:${side==='long'?'var(--green)':side==='short'?'#f66':'var(--muted)'};font-size:9px;font-weight:700">${side ? side.toUpperCase() : (p.strategy ? String(p.strategy).replace('RoutedEventStrategy','routed').slice(0,8) : '—')}</td>
    <td>${entry ? fmt(entry, 4) : '—'}</td>
    <td style="color:${pnlColor}">${mark ? fmt(mark, 4) : '—'}</td>
    <td style="color:var(--muted);font-size:9px">${p.r_multiple != null ? Number(p.r_multiple).toFixed(2)+'R' : '—'}</td>
    <td style="color:${pnlColor}">${p.realized_pnl_usd != null || !isOpen ? fmtUsd(pnl) : fmtUsd(pnl)+' u'}</td>
    <td style="font-size:9px;color:${errored?'#ffc350':'var(--muted)'}">${String(exitReason).replace(/_/g,' ') || '—'}</td>
    <td style="font-size:8px;color:var(--muted)">${p.closed_at || p.settled_at ? tsTime(p.closed_at || p.settled_at) : '—'}</td>
  </tr>`;
}

function _livePaintPositions() {
  const open    = [..._livePosOpen].sort((a,b)=>(b.opened_at||0)-(a.opened_at||0));
  const closed  = [..._livePosClosed].sort((a,b)=>((b.closed_at||b.settled_at)||0)-((a.closed_at||a.settled_at)||0));
  const errored = [..._livePosErrored].sort((a,b)=>((b.closed_at||b.settled_at)||0)-((a.closed_at||a.settled_at)||0));

  const setCount = (id, n) => { const e = $(id); if (e) e.textContent = n; };
  setCount('live-tab-open', open.length);
  setCount('live-tab-closed', closed.length);
  setCount('live-tab-errored', errored.length);
  setCount('live-tab-all', open.length + closed.length + errored.length);

  let list, empty;
  if (_livePosTab === 'open')         { list = open;    empty = 'No open positions'; }
  else if (_livePosTab === 'closed')  { list = closed;  empty = 'No closed positions'; }
  else if (_livePosTab === 'errored') { list = errored; empty = 'No errored positions'; }
  else                                { list = [...open, ...closed, ...errored]; empty = 'No positions'; }

  const rows = list.map(_liveRenderPosRow).join('')
    || `<tr><td colspan="9" style="text-align:center;color:var(--muted)">${empty}</td></tr>`;
  const el = $('live-pos-rows');
  if (el) el.innerHTML = rows;
}

function renderLivePositionHistory(dash) {
  const allPos = (dash.live_positions || []).map(_normLivePos);
  _livePosOpen = allPos.filter(p => p.status === 'open' || p.status === 'pending');
  if (!_livePosClosedFetched) {
    const dashClosed = allPos.filter(p => p.status !== 'open' && p.status !== 'pending');
    _livePosClosed  = dashClosed.filter(p => !_liveIsErrored(p));
    _livePosErrored = dashClosed.filter(_liveIsErrored);
  }
  _livePaintPositions();
}

async function _fetchLiveClosed() {
  if (_livePosClosedFetched) return;
  try {
    // Authoritative live position history (postgres live_positions), not the
    // portfolio settled-trades ledger (which only tracks realized swaps).
    const data = await api('/api/live-trading/state');
    const closed  = data.closed_positions || [];
    const pending = data.pending_positions || [];
    // Normalize the live_positions field names (direction→side, close_reason→
    // exit_reason, mark_price→exit_price) onto what _liveRenderPosRow reads.
    const all = [...closed, ...pending].map(_normLivePos);
    _livePosClosed  = all.filter(p => !_liveIsErrored(p));
    _livePosErrored = all.filter(_liveIsErrored);
    _livePosClosedFetched = true;
  } catch (e) {
    console.warn('live-trading/state fetch failed:', e);
  }
}

function _wireLivePosTabs() {
  const tabs = $('live-pos-tabs');
  if (!tabs || tabs._wired) return;
  tabs._wired = true;
  tabs.addEventListener('click', async e => {
    const btn = e.target.closest('.pos-tab');
    if (!btn) return;
    _livePosTab = btn.dataset.postab;
    tabs.querySelectorAll('.pos-tab').forEach(b => b.classList.toggle('active', b === btn));
    if ((_livePosTab === 'closed' || _livePosTab === 'errored' || _livePosTab === 'all') && !_livePosClosedFetched) {
      await _fetchLiveClosed();
    }
    _livePaintPositions();
  });
}

// ── Token Intelligence Grid ───────────────────────────────────────────────────

let _liveWorkerCache = {};
let _liveDash = null;

function _renderDashboardPanels(dash) {
  _liveDash = dash;
  _liveWorkerCache = {};
  for (const w of (dash.workers?.scores || [])) _liveWorkerCache[w.pair] = w;
  renderLiveGateKnobs(dash);
  renderLivePositions(dash);
  renderLivePositionHistory(dash);
  _wireLivePosTabs();
  renderLivePairGrid(dash);
  renderLiveRouterDecisions(dash);
  renderLiveAttribution(dash);
  loadIngestionHealth();
}

async function loadDashboardData() {
  try {
    const cached = _livePageCache['/api/stacks/dashboard'];
    if (cached) _renderDashboardPanels(cached.data);  // paint stale instantly
    const fresh = await api('/api/stacks/dashboard');
    _renderDashboardPanels(fresh);
  } catch (e) {
    console.warn('dashboard data error:', e);
  }
}

function renderLivePairGrid(dash) {
  const grid = $('worker-score-grid');
  if (!grid) return;
  const scores = dash.workers?.scores || [];
  const touches = dash.recent_touches || {};
  const fps = dash.fingerprints || [];
  const fpEdge = {};
  for (const f of fps) fpEdge[f.pair] = (fpEdge[f.pair] || 0) + 1;

  // Best age per pair
  const pairAge = {};
  for (const p of (dash.ingest?.pairs || [])) {
    if (!pairAge[p.pair] || (p.age_s != null && p.age_s < pairAge[p.pair])) {
      pairAge[p.pair] = p.age_s;
    }
  }

  const sorted = [...scores].sort((a, b) => (b.score || 0) - (a.score || 0));
  if (!sorted.length) {
    grid.innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;padding:8px 0">No worker data — restart dashboard service</div>';
    return;
  }

  const tag = $('workers-status-tag');
  if (tag) {
    const ws = dash.ingest?.worker_status || 'unknown';
    tag.textContent = ws.toUpperCase();
    tag.style.color = ws === 'online' ? 'var(--green)' : ws === 'stale' ? '#ff9' : '#f66';
  }

  grid.innerHTML = sorted.map(w => {
    const score = w.score ?? 0;
    const dir   = w.direction || 'neutral';
    const regime = (w.regime || '').toUpperCase().slice(0,8);
    const edge  = w.top_edge || 0;
    const age_s = w.updated_at ? Math.round(Date.now() / 1000 - w.updated_at) : null;
    const scoreColor = score >= 0.60 ? 'var(--green)' : score >= 0.42 ? '#ff9' : '#f66';
    const dirIcon  = dir === 'bullish' ? '↑' : dir === 'bearish' ? '↓' : '→';
    const dirColor = dir === 'bullish' ? 'var(--green)' : dir === 'bearish' ? '#f66' : 'var(--muted)';
    const bar = Math.round(score * 100);
    const ageLabel = age_s != null ? (age_s < 60 ? age_s + 's' : Math.round(age_s/60) + 'm') : '—';
    const dataAge = pairAge[w.pair];
    const dataAgeColor = dataAge == null ? 'var(--muted)' : dataAge < 300 ? 'var(--green)' : dataAge < 1200 ? '#ff9' : '#f66';
    const edgeN = fpEdge[w.pair] || 0;
    const pairTouches = (touches[w.pair] || []).slice(0, 3);
    const dirClass = `dir-${dir}`;
    const touchHtml = pairTouches.length
      ? pairTouches.map(t => {
          const ago = t.touch_ts ? Math.round(Date.now()/1000 - t.touch_ts) : null;
          const cp = t.candle_pattern && t.candle_pattern !== 'none' ? t.candle_pattern.replace(/_/g,' ') : '';
          return `<li><span class="t-time">${ago != null ? age(ago) : '?'}</span> ${(t.level_type||'').replace(/_/g,' ')} <em style="color:${cp ? 'var(--cyan)' : 'var(--muted)'}">${cp}</em></li>`;
        }).join('')
      : '<li style="color:rgba(113,148,131,.4)">no recent touches</li>';
    return `<div class="pair-tile ${dirClass}" onclick="openFingerprintModal('${w.pair}')" title="Click for cointopography map + fingerprint report">
      <h4>
        <span>${w.pair.replace('/USDT','')}<span style="font-size:8px;color:var(--muted)">/USDT</span></span>
        <span style="color:${dirColor};font-size:13px">${dirIcon}</span>
      </h4>
      <div class="score-bar-wrap"><div class="score-bar-fill" style="width:${bar}%;background:${scoreColor}"></div></div>
      <div class="meta-row">
        <span style="color:${dataAgeColor}">${dataAge != null ? age(dataAge) + ' old' : (age_s != null ? ageLabel + ' old' : '—')}</span>
        <span style="color:${scoreColor};font-weight:700">${bar}</span>
        ${edgeN > 0 ? `<span class="fp-badge">${edgeN} edge</span>` : '<span style="color:var(--muted)">—</span>'}
      </div>
      <div class="meta-row" style="margin-bottom:0">
        <span style="color:${dirColor}">${regime || '—'}</span>
        ${edge ? `<span style="color:var(--cyan)">edge +${(edge*100).toFixed(0)}%</span>` : '<span></span>'}
      </div>
      <ul class="touch-list">${touchHtml}</ul>
    </div>`;
  }).join('');
}

// ── Router intelligence (live context) ───────────────────────────────────────

function renderLiveRouterDecisions(dash) {
  const tbody  = $('live-router-rows');
  const sumEl  = $('live-router-stats');
  if (!tbody) return;

  const signals  = dash.signals || [];
  const entered  = signals.filter(s => (s.live_result || '').startsWith('opened:')).length;
  const skipped  = signals.filter(s => s.dispatch_mode === 'skipped').length;
  const zssVals  = signals.map(s => {
    const m = (s.dispatch_result || '').match(/zss=(\d+\.\d+)/);
    return m ? parseFloat(m[1]) : null;
  }).filter(v => v != null);
  const avgZss = zssVals.length ? zssVals.reduce((a,b)=>a+b,0)/zssVals.length : null;

  if (sumEl) {
    const zc = avgZss == null ? 'var(--muted)' : avgZss >= 0.6 ? 'var(--green)' : avgZss >= 0.4 ? '#ff9' : '#f66';
    sumEl.innerHTML = `
      <article><span>Total</span><strong>${signals.length}</strong></article>
      <article><span>Live entered</span><strong style="color:var(--cyan)">${entered}</strong></article>
      <article><span>Skipped</span><strong style="color:var(--muted)">${skipped}</strong></article>
      <article><span>Avg ZSS</span><strong style="color:${zc}">${avgZss != null ? Math.round(avgZss*100) : '—'}</strong></article>`;
  }

  const minComp = (dash.live_auto_signal || {}).min_composite_score;

  tbody.innerHTML = signals.map((s, idx) => {
    const result    = s.dispatch_result || '';
    const _evtLow   = (s.event_type || s.level_type || '').toLowerCase();
    const _isBear   = ['cross_below','fvg_bearish','_bearish','cross_under','death_cross',
                        'macd_cross_down','exit_overbought','accel_flip_down','obv_distribution',
                        'sma_cross_below','ema_cross_below','regression_upper','rsi_overbought',
                        'bb_upper_touch','bearish_signal','toxic_event'].some(t => _evtLow.includes(t))
                   || result.includes('bearish_signal') || result.includes('toxic_event');
    const dirColor  = _isBear ? '#f66' : 'var(--green)';
    const conf      = typeof s.confidence === 'number' ? s.confidence : null;
    const rt        = Twak.parseRouter(result);
    // ZSS (Zone Strength Score) comes from the signal's zone touch when present;
    // it is a zone metric, so non-zone (indicator) signals legitimately have none.
    const zss       = (typeof s.zss === 'number') ? s.zss : rt.zss;
    const zssColor  = zss == null ? 'var(--muted)' : zss >= 0.6 ? '#69ffad' : zss >= 0.4 ? '#ffc350' : '#f66';
    const reasonPlain = s.reason_plain || '';
    const isRule    = rt.isRule;
    const source    = rt.source;
    const routeAction = rt.action || (s.dispatch_mode || '?').toUpperCase();
    // decision pill class: rule (warning) / ai / skip
    const dCls = isRule ? 'rule' : source === 'AI' ? 'ai' : 'skip';

    // ── Per-stack outcome cells (decoded) ──
    const _outCell = (raw, isLive) => {
      const d = Twak.decodeReason(raw);
      const opened = d.verdict === 'OPENED';
      const cls = opened ? 'live' : d.kind === 'block' ? 'rule' : 'skip';
      const txt = opened ? '✓ OPEN' : d.verdict.slice(0, 16);
      return `<span class="dpill ${cls}" title="${d.plain.replace(/"/g,'&quot;')}">${txt}</span>`;
    };
    // Live page shows the LIVE outcome only.
    const liveCell  = s.live_result ? _outCell(s.live_result, true) : '<span style="color:var(--muted);font-size:8px">—</span>';

    // ── Signal record envelope ──
    const evt = (s.event_type || s.level_type || '').replace(/_/g, ' ');
    const srcRaw = s.source || '';
    const srcColor = srcRaw === 'fingerprint' ? 'var(--cyan)'
                   : srcRaw === 'cointopography' ? 'var(--green)'
                   : srcRaw === 'token_worker' ? 'var(--amber)' : 'var(--muted)';
    const srcLabel = srcRaw ? srcRaw.replace('cointopography', 'topo').replace('token_worker', 'worker').slice(0,6) : '—';
    const confKind = (s.confidence_kind || '').replace(/_/g, ' ');
    const health = s.health_state || '';
    const healthColor = health === 'healthy' ? 'var(--green)' : health === 'degraded' ? '#ffc350' : health === 'quarantined' ? '#f66' : 'var(--muted)';
    const zssBar = zss != null
      ? `<span class="minibar"><i style="width:${Math.round(zss*100)}%;background:${zssColor}"></i></span><span style="color:${zssColor};font-weight:700;font-size:9px">${Math.round(zss*100)}</span>`
      : '<span style="color:var(--muted)" title="Zone Strength Score — only applies to zone-based signals; this is a non-zone (indicator) signal">—</span>';

    return `<tr class="trace-row" data-sig-idx="${idx}">
      <td class="seg-sig" style="width:14px;text-align:center"><span class="expand-caret">▸</span></td>
      <td class="seg-sig">
        <div style="font:9px ui-monospace,monospace;color:var(--muted)">${tsTime(s.dispatched_at)}</div>
        <strong style="font-size:11px">${s.pair}</strong>
      </td>
      <td>
        <div style="font-size:9px;color:var(--cyan)">${evt || '—'}</div>
        <div style="font-size:7px;color:var(--muted)">${confKind || '—'}</div>
      </td>
      <td><span style="font:700 7px ui-monospace,monospace;color:${srcColor};border:1px solid ${srcColor};border-radius:3px;padding:1px 5px;white-space:nowrap">${srcLabel}</span></td>
      <td style="text-align:center">${health ? `<span style="font:700 7px ui-monospace,monospace;color:${healthColor}" title="coin health">${health.slice(0,4).toUpperCase()}</span>` : '<span style="color:var(--muted);font-size:8px">—</span>'}</td>
      <td class="seg-router">
        <span style="color:${dirColor};font:700 9px ui-monospace,monospace">${_isBear ? 'BEAR' : (s.direction||'LONG').toUpperCase().slice(0,4)}</span>
        <span style="font-size:8px;color:var(--muted)"> · ${conf != null ? (conf*100).toFixed(0)+'%' : '—'}</span>
      </td>
      <td style="white-space:nowrap">${zssBar}</td>
      <td style="font:9px ui-monospace,monospace">${Twak.fmtPrice(s.event_price)}</td>
      <td style="text-align:center">${Twak.volCell(s.event_volume_ratio)}</td>
      <td>${Twak.zoneCell(s.zone_context)}</td>
      <td><span class="dpill ${dCls}" title="${isRule ? (result.toLowerCase().includes('claude unavailable') ? '⚠ Rule fallback — Claude was unavailable' : 'Pre-flight filter ran — no qualifying setup') : source ? 'Claude AI decision' : 'Pre-filter / gate skip'}">${source ? source+': ' : ''}${routeAction}</span>
        ${reasonPlain ? `<div class="route-reason" style="font:8px/1.3 ui-monospace,monospace;color:var(--muted);margin-top:3px;max-width:240px">${reasonPlain.replace(/</g,'&lt;')}</div>` : ''}</td>
      <td class="seg-out">${liveCell}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="12" style="text-align:center;color:var(--muted)">No router decisions yet</td></tr>';

  Twak.attachTraceExpand(tbody, signals, { minComposite: minComp });
  _renderLivePipelineStrip(dash, signals);
}

// ── Backend-visibility pipeline strip ─────────────────────────────────────────
function _renderLivePipelineStrip(dash, signals) {
  const ingest = dash.ingest || {};
  const pairs  = ingest.pairs || [];
  // freshest data age across pairs
  let minAge = null;
  for (const p of pairs) if (p.age_s != null && (minAge == null || p.age_s < minAge)) minAge = p.age_s;
  const fps = dash.fingerprints || [];
  const edgeCount = fps.filter(f => f.has_edge).length;
  const ws = (ingest.worker_status || 'unknown');

  const set = (id, html) => { const e = $(id); if (e) e.innerHTML = html; };
  set('pl-ingest', `${ws} · ${pairs.length} pairs`);
  set('pl-fp', `${fps.length} FPs · ${edgeCount} w/ edge`);

  // router stats from recent signals
  const reached = signals.filter(s => (s.dispatch_result||'').includes('ai_router:'));
  const ruleN = reached.filter(s => (s.dispatch_result||'').toLowerCase().includes('claude unavailable')).length;
  const filtN = reached.filter(s => (s.dispatch_result||'').includes('rule_fallback') && !(s.dispatch_result||'').toLowerCase().includes('claude unavailable')).length;
  const aiN = reached.length - ruleN - filtN;
  const last = signals[0];
  const lastRt = last ? Twak.parseRouter(last.dispatch_result) : {};
  set('pl-router', `${aiN} AI · ${filtN} filt · ${ruleN} rule`);

  const entered = signals.filter(s => (s.live_result||'').startsWith('opened:')).length;
  const skipped = signals.length - entered;
  set('pl-gate', `${signals.length} eval`);
  set('pl-outcome', `${entered} opened · ${skipped} held`);

  // meta chips
  if (last && last.dispatched_at) {
    const a = Math.round(Date.now()/1000 - last.dispatched_at);
    const at = a < 60 ? a+'s ago' : a < 3600 ? Math.round(a/60)+'m ago' : Math.round(a/3600)+'h ago';
    $('pl-dispatched').innerHTML = `<i></i>dispatched <b>${at}</b>`;
  }
  if (minAge != null) {
    const at = minAge < 60 ? minAge+'s' : minAge < 3600 ? Math.round(minAge/60)+'m' : Math.round(minAge/3600)+'h';
    const chip = $('pl-dataage');
    chip.innerHTML = `<i></i>data age <b>${at}</b>`;
    chip.className = 'pl-chip' + (minAge < 300 ? ' live' : '');
  }
  if (last) {
    const chip = $('pl-mode');
    const lbl = lastRt.isRule ? 'RULE' : lastRt.source === 'AI' ? 'AI' : 'PRE-FILTER';
    chip.className = 'pl-chip ' + (lastRt.isRule ? 'rule' : lastRt.source === 'AI' ? 'ai' : '');
    chip.innerHTML = `<i></i>last route <b>${lbl}</b>`;
  }
}

// ── Ingestion health ──────────────────────────────────────────────────────────

async function loadIngestionHealth() {
  const dash = _liveDash;
  const el = $('ingest-rows');
  if (!el) return;
  if (!dash) { el.innerHTML = '<tr><td colspan="10" style="text-align:center;color:var(--muted)">Loading…</td></tr>'; return; }

  const ingest = dash.ingest || {};
  const fp     = dash.fingerprints || [];

  // freshest data per pair
  const pairAge = {};
  for (const p of (ingest.pairs || [])) {
    if (!pairAge[p.pair] || (p.age_s != null && p.age_s < pairAge[p.pair].age_s)) pairAge[p.pair] = p;
  }
  // edge count + strongest edge per pair
  const fpEdge = {}, fpTop = {};
  for (const f of fp) {
    fpEdge[f.pair] = (fpEdge[f.pair] || 0) + 1;
    const e = Math.abs(f.directional_edge || 0);
    if (!fpTop[f.pair] || e > Math.abs(fpTop[f.pair].directional_edge || 0)) fpTop[f.pair] = f;
  }
  const zoneState = {};
  for (const z of (ingest.zones?.top_zones || [])) zoneState[z.pair] = z;

  const pairs = Object.keys(pairAge).sort();
  el.innerHTML = pairs.map(pair => {
    const p = pairAge[pair];
    const s = p.age_s;
    const ws = _liveWorkerCache[pair];
    const ageColor = s == null ? 'var(--muted)' : s < 300 ? 'var(--green)' : s < 900 ? '#ff9' : '#f66';
    const edgeCnt = fpEdge[pair] || 0;
    const zone = zoneState[pair];
    const zoneText = zone ? `<span style="color:var(--cyan)">${zone.state}</span> <span style="color:var(--green)">${(zone.conviction*100).toFixed(0)}%</span>` : '<span style="color:var(--muted)">—</span>';
    const score = ws?.score ?? null;
    const dir   = ws?.direction || '';
    const scoreColor = score == null ? 'var(--muted)' : score >= 0.60 ? 'var(--green)' : score >= 0.42 ? '#ff9' : '#f66';
    const dirIcon = dir==='bullish'?'<span style="color:var(--green)">↑</span>':dir==='bearish'?'<span style="color:#f66">↓</span>':'<span style="color:var(--muted)">→</span>';
    const scoreBar = score != null
      ? `<span class="minibar"><i style="width:${Math.round(score*100)}%;background:${scoreColor}"></i></span><span style="color:${scoreColor};font-weight:700;font-size:9px">${Math.round(score*100)}</span>`
      : '<span style="color:var(--muted)">—</span>';
    // top edge
    const tf = fpTop[pair];
    let edgeLvl = '<span style="color:var(--muted)">—</span>', edgePctCell = '<span style="color:var(--muted)">—</span>', samplesCell = '—';
    if (tf) {
      const edge = tf.directional_edge || 0;
      const ec = Math.abs(edge)>=0.15?'var(--green)':Math.abs(edge)>=0.08?'#ff9':'var(--muted)';
      edgeLvl = `<span style="font-size:9px;color:var(--cyan)">${(tf.level_type||'').replace(/_/g,' ')}</span> <span style="font-size:8px;color:var(--muted)">${tf.timeframe||''}</span>`;
      edgePctCell = `<span style="color:${ec};font-weight:700">${edge>=0?'+':''}${(edge*100).toFixed(1)}%</span>`;
      samplesCell = (tf.sample_count||0).toLocaleString();
    }
    return `<tr>
      <td class="seg-sig"><strong>${pair}</strong></td>
      <td style="color:${ageColor}">${age(s)}</td>
      <td style="font-size:9px">${(p.candle_count||0).toLocaleString()}</td>
      <td style="color:${edgeCnt>0?'var(--green)':'var(--muted)'}">${edgeCnt>0?edgeCnt+' ✓':'—'}</td>
      <td class="seg-router" style="white-space:nowrap">${scoreBar}</td>
      <td>${dirIcon}</td>
      <td class="seg-gate">${edgeLvl}</td>
      <td>${edgePctCell}</td>
      <td style="color:var(--muted)">${samplesCell}</td>
      <td class="seg-out">${zoneText}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="10" style="text-align:center;color:var(--muted)">No pair data</td></tr>';
}

// ── Live passports ────────────────────────────────────────────────────────────

async function loadLivePassports() {
  try {
    const data = await api('/api/passports?limit=50&mode=live');
    const rows = (data.passports || []).map(p => `
      <tr>
        <td style="font-size:9px;font-family:monospace">${p.decision_id}</td>
        <td>${p.pair}</td>
        <td style="color:${p.route_action==='enter'?'var(--green)':p.route_action==='reject'?'#f66':'var(--muted)'}">${p.route_action}</td>
        <td>${p.risk_status}</td>
        <td>${p.twak_status}</td>
        <td style="color:${p.bsc_status==='verified'?'var(--green)':'var(--muted)'}">${p.bsc_status}</td>
        <td>${p.pnl_status}</td>
        <td>${ts(p.created_at)}</td>
      </tr>`).join('') || '<tr><td colspan="8" style="text-align:center;color:var(--muted)">No live passports yet</td></tr>';
    $('live-passport-rows').innerHTML = rows;
  } catch (e) {
    $('live-passport-rows').innerHTML = `<tr><td colspan="8" style="color:#f66">${e.message}</td></tr>`;
  }
}

// ── Settled trades ────────────────────────────────────────────────────────────

async function loadSettledTrades() {
  try {
    const data = await api('/api/portfolio/settled-trades');
    const rows = (data.trades || []).map(t => `
      <tr>
        <td style="font-size:9px;font-family:monospace">${trunc(t.tx_hash, 24)}</td>
        <td>${t.pair}</td>
        <td>${t.side}</td>
        <td>${fmtUsd(t.notional_usd)}</td>
        <td style="color:${(t.realized_pnl_usd||0)>=0?'var(--green)':'#f66'}">${fmtUsd(t.realized_pnl_usd)}</td>
        <td style="font-size:9px;font-family:monospace">${t.decision_id || '—'}</td>
        <td>${ts(t.settled_at)}</td>
      </tr>`).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">No settled trades</td></tr>';
    $('settled-rows').innerHTML = rows;
  } catch (e) {
    $('settled-rows').innerHTML = `<tr><td colspan="7" style="color:#f66">${e.message}</td></tr>`;
  }
}

// ── Snapshot button ───────────────────────────────────────────────────────────

$('snap-btn').addEventListener('click', async () => {
  try {
    await post('/api/portfolio/snapshot', {});
    await loadPortfolioStatus();
  } catch (e) {
    console.warn('snapshot error', e);
  }
});

$('refresh-wallet-btn')?.addEventListener('click', loadTwakWallet);

// ── Attribution from dashboard ────────────────────────────────────────────────

function renderLiveAttribution(dash) {
  const totals = (dash.attribution || {}).totals || {};
  const el = $('live-attr-totals');
  if (!el) return;
  const wr = totals.win_rate != null ? (totals.win_rate * 100).toFixed(1) + '%' : '—';
  const wrColor = totals.win_rate >= 0.55 ? 'var(--green)' : totals.win_rate >= 0.45 ? '#ff9' : '#f66';
  el.innerHTML = `
    <article><span>Closed trades</span><strong>${totals.count ?? 0}</strong></article>
    <article><span>Win rate</span><strong style="color:${wrColor}">${wr}</strong></article>
    <article><span>Profit factor</span><strong>${totals.profit_factor?.toFixed(2) ?? '—'}</strong></article>
    <article><span>Avg R</span><strong>${totals.avg_r != null ? totals.avg_r.toFixed(2)+'R' : '—'}</strong></article>
    <article><span>Total PnL</span><strong style="color:${(totals.total_pnl||0)>=0?'var(--green)':'#f66'}">${totals.total_pnl!=null?'$'+totals.total_pnl.toFixed(2):'—'}</strong></article>`;
}

// ── Live stack controls ────────────────────────────────────────────────────────

// Execution-facing knobs now live INSIDE the unified #risk-knobs panel (data-exec="1").
// They are sourced from live_auto_signal (the config the router actually reads) on every
// dashboard refresh, and saved through /api/risk, which mirrors them back to
// live_auto_signal.json server-side. The standalone "live execution limits" block was
// removed — one panel is the single source of truth.
function renderLiveGateKnobs(dash) {
  if (_riskDirty) return;                       // don't clobber unsaved edits
  const cfg = dash.live_auto_signal || {};
  const map = {
    max_open_positions:     cfg.max_open_auto,
    notional_usd:           cfg.notional_usd,
    minimum_confidence:     cfg.min_confidence,
    min_composite_score:    cfg.min_composite_score,
    trail_after_profit_pct: cfg.trail_after_profit_pct,
  };
  document.querySelectorAll('#risk-knobs [data-exec]').forEach(input => {
    const v = map[input.dataset.risk];
    if (v == null) return;
    input.value = v;
    if (input._knobRender) input._knobRender();
  });
}

// ── Adjustable capital defense (risk policy knobs — moved from control deck) ─────

let _riskDirty = false;

function _initRiskKnobs() {
  if (!window.Twak || !Twak.makeKnob) return;
  document.querySelectorAll('#risk-knobs [data-risk]').forEach(input => {
    if (input._knobbed) return;
    Twak.makeKnob(input, { label: input.dataset.klabel || input.dataset.risk, unit: input.dataset.unit || '' });
    input.addEventListener('change', () => {
      _riskDirty = true;
      const st = $('risk-save-status');
      if (st) { st.textContent = 'UNSAVED RISK CHANGES'; st.classList.add('dirty'); }
    });
  });
}

async function loadRiskPolicy() {
  if (_riskDirty) return;                       // don't clobber unsaved edits
  try {
    const data = await api('/api/state');
    const risk = data.risk || {};
    document.querySelectorAll('#risk-knobs [data-risk]').forEach(input => {
      // Execution-facing knobs (max open, $/trade, min conf, composite, trail) are
      // owned by renderLiveGateKnobs from live_auto_signal — the value the router reads.
      if (input.dataset.exec) return;
      const v = risk[input.dataset.risk];
      if (v == null) return;
      input.value = v;
      if (input._knobRender) input._knobRender();
    });
  } catch (e) { /* fault-tolerant */ }
}

$('save-risk')?.addEventListener('click', async () => {
  const updates = {};
  document.querySelectorAll('#risk-knobs [data-risk]').forEach(i => { updates[i.dataset.risk] = Number(i.value); });
  const btn = $('save-risk'); const st = $('risk-save-status');
  if (btn) btn.textContent = 'Committing…';
  try {
    await api('/api/risk', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(updates) });
    _riskDirty = false;
    if (st) { st.textContent = 'SAVED POLICY ACTIVE'; st.classList.remove('dirty'); }
  } catch (e) {
    if (st) { st.textContent = 'ERROR: ' + e.message; st.classList.add('dirty'); }
  } finally {
    if (btn) btn.textContent = 'Commit risk policy';
  }
});

// ── Cointopography map + fingerprint detail modal (same as paper stacks) ────────

function renderConfluence(c, pair) {
  if (!c) {
    return `<p class="eyebrow" style="margin-bottom:8px">CONFLUENCE &amp; MULTI-FINGERPRINT MATCHING</p>
      <div style="color:var(--muted);font:9px ui-monospace,monospace;padding:6px 0 18px">Confluence engine unavailable for ${pair}.</div>`;
  }
  const pct = (x) => `${Math.round((x || 0) * 100)}%`;
  const conv = c.conviction || 0;
  const convColor = conv >= 0.5 ? 'var(--green)' : conv >= 0.3 ? '#ff9' : 'var(--muted)';
  const dirColor = c.direction === 'long' ? 'var(--green)' : 'var(--muted)';
  const htf = c.htf || {};
  const htfBadge = (t) => {
    const col = t === 'bull' ? 'var(--green)' : t === 'bear' ? '#f66' : 'var(--muted)';
    return `<span style="color:${col};font-weight:700">${(t || '—').toUpperCase()}</span>`;
  };
  const learn = c.learning || {};
  const ex = c.exits || {};
  const candle = c.candlestick || {};

  // Stacked component bars
  const compRows = (c.components || []).map(comp => `
    <div style="display:flex;align-items:center;gap:8px;margin:3px 0">
      <span style="width:88px;font-size:8px;color:var(--muted);text-transform:uppercase">${comp.name}</span>
      <div style="flex:1;height:8px;background:rgba(255,255,255,.06);border-radius:4px;overflow:hidden">
        <div style="height:100%;width:${pct(comp.score)};background:linear-gradient(90deg,var(--cyan),var(--green))"></div>
      </div>
      <span style="width:34px;text-align:right;font-size:8px;color:var(--ink)">${pct(comp.score)}</span>
      <span style="width:30px;text-align:right;font-size:7px;color:var(--muted)">×${comp.weight}</span>
    </div>`).join('') || '<div style="color:var(--muted);font-size:9px">No components present yet.</div>';

  const matched = (c.matched_fingerprints || []).map(m =>
    `<span style="display:inline-block;margin:2px 4px 2px 0;padding:2px 6px;border:1px solid var(--line);border-radius:4px;font-size:8px;color:var(--cyan)">${(m.level_type||'').replace(/_/g,' ')} ${m.timeframe||''} · edge ${m.edge>=0?'+':''}${(m.edge*100).toFixed(0)}% · n${m.samples}</span>`
  ).join('') || '<span style="color:var(--muted);font-size:8px">none currently co-occurring</span>';

  const reasons = (c.reason_codes || []).map(r => `<li style="font-size:8px;color:var(--muted);margin:1px 0">${r}</li>`).join('');

  return `
    <p class="eyebrow" style="margin-bottom:8px">CONFLUENCE &amp; MULTI-FINGERPRINT MATCHING
      <span style="color:var(--green);font-size:7px">· LIVE</span></p>
    <div style="display:grid;grid-template-columns:1.1fr 1fr;gap:16px;margin-bottom:14px">
      <div>
        <div style="display:flex;align-items:baseline;gap:10px;margin-bottom:8px">
          <span style="font-size:28px;font-weight:800;color:${convColor};font-family:ui-monospace,monospace">${pct(conv)}</span>
          <span style="font-size:8px;color:var(--muted)">stacked conviction · <b style="color:${dirColor}">${(c.direction||'neutral').toUpperCase()}</b><br>base ${pct(c.base_conviction)} → gated/learned</span>
        </div>
        ${compRows}
        <div style="margin-top:8px;font-size:8px;color:var(--muted)">CO-OCCURRING FINGERPRINTS (${c.agreement_count||0})</div>
        <div style="margin-top:3px">${matched}</div>
      </div>
      <div style="font-size:9px">
        <div style="margin-bottom:6px"><b style="color:var(--ink)">HTF confluence</b><br>
          1h ${htfBadge(htf.tf_1h)} · 4h ${htfBadge(htf.tf_4h)} · gate ×${htf.gate ?? 1}${htf.block ? ' <span style="color:#f66">BLOCKED</span>' : ''}</div>
        <div style="margin-bottom:6px"><b style="color:var(--ink)">Candlestick</b><br>
          ${candle.pattern && candle.pattern !== 'none' ? `${candle.pattern.replace(/_/g,' ')} (${pct(candle.score)})` : '<span style="color:var(--muted)">none at level</span>'}</div>
        <div style="margin-bottom:6px"><b style="color:var(--ink)">Data-driven exits</b><br>
          <span style="color:var(--muted)">stop</span> ${ex.stop_price ?? '—'} (−${ex.stop_dist_pct ?? '—'}%) ·
          <span style="color:var(--muted)">TP</span> ${ex.take_profit_price ?? '—'} (+${ex.tp_dist_pct ?? '—'}%)<br>
          R ${ex.expected_r ?? '—'} · time-stop ${ex.time_stop_bars ?? '—'} bars · <i style="color:var(--muted)">${ex.source||''} (${ex.samples||0})</i></div>
        <div><b style="color:var(--ink)">Learning multiplier</b><br>
          ×${learn.multiplier ?? 1} ${learn.samples ? `· ${pct(learn.win_rate)} win over ${learn.samples} (${learn.matched_on||''})` : '<span style="color:var(--muted)">· accumulating samples (fluke-guarded)</span>'}</div>
      </div>
    </div>
    ${reasons ? `<ul style="margin:0 0 18px 14px;padding:0">${reasons}</ul>` : '<div style="margin-bottom:18px"></div>'}`;
}

async function openFingerprintModal(pair) {
  const modal = $('fp-modal');
  if (!modal) return;
  $('fp-modal-title').textContent = pair;
  $('fp-modal-subtitle').textContent = 'Loading cointopography + fingerprint data…';
  $('fp-modal-content').innerHTML = '<div style="color:var(--muted);font:9px ui-monospace,monospace;padding:20px 0 10px">Fetching…</div>';
  modal.classList.add('open');

  try {
    const [data, confl] = await Promise.all([
      api('/api/fingerprints/detail?pair=' + encodeURIComponent(pair)),
      api('/api/confluence?pair=' + encodeURIComponent(pair)).catch(() => null),
    ]);
    const fps     = data.fingerprints || [];
    const touches = data.recent_touches || [];
    const zones   = data.liquidity_zones || [];
    const health  = data.health || {};

    const hColor = health.state === 'healthy' ? 'var(--green)' : health.state === 'degraded' ? '#ff9' : '#f66';
    $('fp-modal-subtitle').innerHTML =
      `<span style="color:${hColor};font-weight:700">${(health.state||'—').toUpperCase()}</span> · `
      + `${zones.length} liquidity zones · ${fps.length} fingerprints · ${data.with_edge ?? 0} with edge · ${touches.length} recent touches`;

    // ── Cointopography map (liquidity zones) ──
    const zoneRows = [...zones]
      .sort((a,b) => (b.significance||0) - (a.significance||0))
      .slice(0, 24)
      .map(z => {
        const kindColor = z.kind === 'support' ? 'var(--green)' : z.kind === 'resistance' ? '#f66' : 'var(--cyan)';
        const dwell = z.dwell_ratio != null ? (z.dwell_ratio*100).toFixed(0)+'%' : '—';
        const tfs = (() => { try { const t = JSON.parse(z.timeframes||'[]'); return Array.isArray(t) ? t.join(' ') : '—'; } catch { return '—'; } })();
        return `<tr>
          <td style="color:${kindColor};font-weight:700;font-size:9px">${(z.kind||'pivot').toUpperCase()}</td>
          <td style="font-size:9px">${Number(z.center_price).toPrecision(6)}</td>
          <td style="font-size:8px;color:var(--muted)">${Number(z.lower).toPrecision(5)} – ${Number(z.upper).toPrecision(5)}</td>
          <td style="color:var(--cyan);font-weight:700">${Math.round(z.significance||0)}</td>
          <td>${dwell}</td>
          <td style="color:var(--muted)">${z.touch_count||0}</td>
          <td style="font-size:8px;color:var(--muted)">${tfs}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">No mapped zones yet</td></tr>';

    // ── Fingerprint database ──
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
          <td style="font-size:8px;color:var(--muted)">${patterns.replace(/_/g,' ')}</td>
          <td>${f.has_edge?'<span style="color:var(--green);font-weight:700">✓</span>':'—'}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="7" style="text-align:center;color:var(--muted)">No fingerprints</td></tr>';

    // ── Recent touches ──
    const touchRows = touches.slice(0, 20).map(t => {
      const ago = t.touch_ts ? Math.round(Date.now()/1000 - t.touch_ts) : null;
      const outColor = String(t.outcome||'').includes('bullish') ? 'var(--green)' : String(t.outcome||'').includes('bearish') ? '#f66' : 'var(--muted)';
      return `<tr>
        <td style="color:var(--muted);font-size:9px">${ago != null ? ageStr(ago) + ' ago' : '—'}</td>
        <td style="font-size:9px;color:var(--cyan)">${(t.level_type||'').replace(/_/g,' ')}</td>
        <td style="font-size:9px">${t.timeframe||'—'}</td>
        <td style="font-size:9px;color:var(--muted)">${t.regime||'—'}</td>
        <td style="color:${outColor};font-size:9px">${t.outcome ? t.outcome.replace(/_/g,' ') : 'pending'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="5" style="text-align:center;color:var(--muted)">No recent touches</td></tr>';

    $('fp-modal-content').innerHTML = `
      <p class="eyebrow" style="margin-bottom:8px">COINTOPOGRAPHY MAP · liquidity zones (${zones.length})</p>
      <div class="data-table wide-table" style="margin-bottom:24px">
        <table>
          <thead><tr><th>Kind</th><th>Center</th><th>Band</th><th>Significance</th><th>Dwell</th><th>Touches</th><th>TFs</th></tr></thead>
          <tbody>${zoneRows}</tbody>
        </table>
      </div>
      <p class="eyebrow" style="margin-bottom:8px">FINGERPRINT DATABASE (${fps.length} total)</p>
      <div class="data-table wide-table" style="margin-bottom:24px">
        <table>
          <thead><tr><th>TF</th><th>Level Type</th><th>Edge%</th><th>Samples</th><th>Bull%</th><th>Top Patterns</th><th>Edge</th></tr></thead>
          <tbody>${fpRows}</tbody>
        </table>
      </div>
      ${renderConfluence(confl, pair)}
      <p class="eyebrow" style="margin-bottom:8px">RECENT LEVEL TOUCHES (last 20)</p>
      <div class="data-table wide-table">
        <table>
          <thead><tr><th>Age</th><th>Level Type</th><th>TF</th><th>Regime</th><th>Outcome</th></tr></thead>
          <tbody>${touchRows}</tbody>
        </table>
      </div>`;
  } catch (e) {
    $('fp-modal-subtitle').textContent = 'Error loading data';
    $('fp-modal-content').innerHTML = `<p style="color:#f66;font:9px ui-monospace,monospace">${e.message}</p>`;
  }
}
window.openFingerprintModal = openFingerprintModal;

function closeFingerprintModal() {
  const modal = $('fp-modal');
  if (modal) modal.classList.remove('open');
}
$('fp-modal-close')?.addEventListener('click', closeFingerprintModal);
$('fp-modal')?.addEventListener('click', e => { if (e.target === $('fp-modal')) closeFingerprintModal(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') closeFingerprintModal(); });

// ── Bootstrap ─────────────────────────────────────────────────────────────────

// ── CMC volume scanner panel ──────────────────────────────────────────────────
function _scannerFmt(v, dec = 2, suffix = '') {
  return (v == null || isNaN(v)) ? '—' : Number(v).toFixed(dec) + suffix;
}

async function loadVolumeScanner() {
  const tbody = $('cmc-scanner-rows');
  const tag   = $('cmc-scanner-tag');
  const stats = $('cmc-scanner-stats');
  if (!tbody) return;
  try {
    const d = await api('/api/scanner/volume');
    const top = d.top || [];
    const queued = top.filter(r => r.queued).length;
    if (tag) {
      const age = d.generated_at ? Math.round(Date.now()/1000 - d.generated_at) : null;
      tag.textContent = `${d.scanned ?? 0} scanned · ${age != null ? ageStr(age) : '—'} ago`;
      tag.style.color = (age != null && age < 240) ? 'var(--green)' : '#ff9';
    }
    if (stats) {
      stats.innerHTML = `
        <article><span>Scanned</span><strong>${d.scanned ?? 0}</strong></article>
        <article><span>Queued</span><strong style="color:${queued?'var(--cyan)':'var(--muted)'}">${queued}</strong></article>
        <article><span>Onboarded</span><strong>${(d.onboarded||[]).length}</strong></article>
        <article><span>Re-fingerprinted</span><strong>${(d.refingerprinted||[]).length}</strong></article>`;
    }
    if (!top.length) {
      tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;color:var(--muted)">No scanner data yet</td></tr>';
      return;
    }
    tbody.innerHTML = top.slice(0, 25).map(r => {
      const sc = r.score || 0;
      const scColor = sc >= 0.6 ? 'var(--green)' : sc >= 0.45 ? '#ff9' : 'var(--muted)';
      const chg1h = r.chg_1h, chg24h = r.chg_24h;
      const c1 = chg1h >= 0 ? 'var(--green)' : '#f66';
      const c24 = chg24h >= 0 ? 'var(--green)' : '#f66';
      const velPct = Math.round((r.vel_norm || 0) * 100);
      const fp = r.fingerprint_bullish
        ? `<span style="color:var(--green)">bullish e=${_scannerFmt(r.fp_edge,2)} (${r.fp_samples})</span>`
        : `<span style="color:var(--muted)">${r.fp_samples ? 'edge '+_scannerFmt(r.fp_edge,2)+' ('+r.fp_samples+')' : 'no fingerprint'}</span>`;
      return `<tr style="${r.queued?'background:rgba(0,224,255,.06)':''}">
        <td><strong style="cursor:pointer;color:var(--cyan)" onclick="openFingerprintModal('${r.pair}')">${r.pair}</strong></td>
        <td><strong style="color:${scColor}">${_scannerFmt(sc,3)}</strong></td>
        <td>${_scannerFmt(r.vol_change_24h,0,'%')}</td>
        <td style="font-size:9px;color:var(--muted)">${r.vol_velocity_per_min!=null?'$'+Number(r.vol_velocity_per_min).toLocaleString(undefined,{maximumFractionDigits:0}):'—'}</td>
        <td><div style="background:rgba(255,255,255,.06);border-radius:3px;height:7px;width:46px;overflow:hidden"><div style="height:100%;width:${velPct}%;background:${velPct>60?'var(--green)':'var(--amber,#ff9)'}"></div></div></td>
        <td style="color:${c1}">${_scannerFmt(chg1h,2,'%')}</td>
        <td style="color:${c24}">${_scannerFmt(chg24h,2,'%')}</td>
        <td style="font-size:8px">${fp}</td>
        <td>${r.queued?'<span class="tag" style="color:var(--cyan);border-color:var(--cyan)">QUEUED</span>':''}</td>
      </tr>`;
    }).join('');
  } catch (e) {
    if (tag) { tag.textContent = 'scanner offline'; tag.style.color = '#f66'; }
  }
}

async function refresh() {
  // Primary: dashboard (painted from cache instantly if available)
  await loadDashboardData();

  // Secondary: all fire in parallel, fault-tolerant
  Promise.all([
    loadGateStatus(),
    loadPortfolioStatus(),
    loadLivePassports(),
    loadSettledTrades(),
    loadRiskPolicy(),
    loadVolumeScanner(),
  ]).catch(e => console.warn('secondary refresh error:', e));
}

_initRiskKnobs();
refresh();
setInterval(refresh, 30_000);
