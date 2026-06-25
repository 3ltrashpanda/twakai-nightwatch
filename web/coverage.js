/* Mapping Coverage dashboard — verify the full approved-token mapping universe.
 * Reads GET /api/coverage (server-side aggregation). Additive page; reuses the
 * house api()/helper conventions from live_stacks.js. Light polling only. */
'use strict';

const $ = id => document.getElementById(id);
const fmtN = v => v == null ? '—' : Number(v).toLocaleString('en-US');
const ageStr = s => s == null ? '—'
  : s < 60 ? s + 's'
  : s < 3600 ? Math.round(s / 60) + 'm'
  : s < 86400 ? Math.round(s / 3600) + 'h'
  : Math.round(s / 86400) + 'd';

async function api(path, opts, timeoutMs = 12000) {
  const ctrl = new AbortController();
  const tid = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const r = await fetch(path, { signal: ctrl.signal, ...opts });
    if (!r.ok) throw new Error(`${path} → ${r.status}`);
    return await r.json();
  } finally {
    clearTimeout(tid);
  }
}

// ── State ──────────────────────────────────────────────────────────────────
let LAST = null;                 // last /api/coverage payload
let SORT = { key: 'signals_total', dir: -1 };   // default: busiest first
let TIMER = null;

// Sortable columns: [key, label, render?]
const COLS = [
  ['pair',           'PAIR'],
  ['_elig',          'ELIG'],
  ['_tfs',           'TIMEFRAMES (CANDLE COVERAGE)'],
  ['comp_tfs_mapped','COMP TF'],
  ['zones_total',    'ZONES'],
  ['trendlines',     'TRENDLINES'],
  ['channels',       'CHANNELS'],
  ['key_level_count','KEY LVLS'],
  ['signals_total',  'EVENTS'],
  ['signals_24h',    'EVENTS 24H'],
  ['freshest_age_s', 'FRESHEST'],
];

const TF_ORDER = ['1m', '5m', '15m', '1h', '4h', '1d', '1w'];
const COMP_TFS = new Set(['1h', '4h', '1d', '1w']);

// ── Render: top-line summary ────────────────────────────────────────────────
function renderSummary(s, payload) {
  const elMapPct = s.pairs_eligible ? Math.round(100 * s.pairs_eligible_mapped / s.pairs_eligible) : 0;
  const cards = [
    { lbl: 'PAIRS MAPPED', val: `${s.pairs_eligible_mapped} / ${s.pairs_eligible}`,
      sub: `eligible · ${elMapPct}% · ${s.pairs_mapped} mapped total`,
      cls: elMapPct >= 80 ? '' : elMapPct >= 50 ? 'warn' : 'bad' },
    { lbl: 'LIQUIDITY ZONES', val: fmtN(s.zones_total), sub: 'active clustered key levels' },
    { lbl: 'TRENDLINES', val: fmtN(s.trendlines_total), sub: 'regression-channel fingerprints' },
    { lbl: 'CHANNELS', val: fmtN(s.channels_total), sub: 'pivot / equal-h·l structures' },
    { lbl: 'EVENTS MAPPED', val: fmtN(s.signals_total), sub: `${fmtN(s.signals_24h_total)} in last 24h` },
    { lbl: 'LAST SCAN', val: ageStr(s.last_scan_age_s), sub: 'key-levels generation age',
      cls: (s.last_scan_age_s != null && s.last_scan_age_s > 1800) ? 'warn' : '' },
  ];
  $('cov-summary').innerHTML = cards.map(c =>
    `<div class="cov-stat ${c.cls || ''}"><span>${c.lbl}</span><strong>${c.val}</strong><small>${c.sub}</small></div>`
  ).join('');

  const chk = payload.checked_at ? new Date(payload.checked_at * 1000).toLocaleTimeString() : '—';
  $('cov-scan-age').textContent = `checked ${chk}`;
}

// ── Render: per-pair timeframe chips ────────────────────────────────────────
function tfChips(row) {
  const tfs = row.timeframes || {};
  return `<div class="tf-grid">` + TF_ORDER.map(tf => {
    const d = tfs[tf];
    const comp = COMP_TFS.has(tf) ? ' comp' : '';
    if (!d) return `<span class="tf-chip missing${comp}" title="${tf}: not mapped"><b>${tf}</b><i>—</i></span>`;
    const cls = d.stale ? 'stale' : 'live';
    const title = `${tf}: ${fmtN(d.candles)} candles · ${ageStr(d.age_s)} old${d.stale ? ' (STALE)' : ' (live)'}`;
    return `<span class="tf-chip ${cls}${comp}" title="${title}"><b>${tf}</b><i>${ageStr(d.age_s)}</i></span>`;
  }).join('') + `</div>`;
}

function numCell(v, greenWhenPositive = true) {
  if (!v) return `<td class="num-zero">0</td>`;
  return `<td class="${greenWhenPositive ? 'num-green' : ''}">${fmtN(v)}</td>`;
}

function ageCell(s) {
  if (s == null) return `<td class="age-dead">—</td>`;
  const cls = s < 900 ? 'age-live' : s < 7200 ? 'age-stale' : 'age-dead';
  return `<td class="${cls}">${ageStr(s)}</td>`;
}

// ── Render: table ───────────────────────────────────────────────────────────
function renderTable() {
  if (!LAST) return;
  const q = ($('cov-search').value || '').trim().toUpperCase();
  const filter = $('cov-filter').value;

  let rows = LAST.pairs.slice();
  rows = rows.filter(r => {
    if (q && !r.pair.toUpperCase().includes(q)) return false;
    const mapped = (r.mapped_tfs || []).length > 0;
    const fullComp = r.comp_tfs_mapped >= 3; // 1h/1d/1w present (4h not ingested)
    switch (filter) {
      case 'eligible':        return r.competition_eligible;
      case 'mapped':          return mapped;
      case 'eligible_mapped': return r.competition_eligible && mapped;
      case 'gaps':            return r.competition_eligible && !fullComp;
      default:                return true;
    }
  });

  // sort
  const k = SORT.key, dir = SORT.dir;
  rows.sort((a, b) => {
    let av, bv;
    if (k === '_tfs')      { av = (a.mapped_tfs || []).length; bv = (b.mapped_tfs || []).length; }
    else if (k === '_elig'){ av = a.competition_eligible ? 1 : 0; bv = b.competition_eligible ? 1 : 0; }
    else if (k === 'pair') { return dir * a.pair.localeCompare(b.pair); }
    else if (k === 'freshest_age_s') { av = a[k] == null ? Infinity : a[k]; bv = b[k] == null ? Infinity : b[k]; }
    else                   { av = a[k] || 0; bv = b[k] || 0; }
    return dir * (av - bv);
  });

  // header
  $('cov-head').innerHTML = COLS.map(([key, lbl]) => {
    const sorted = key === SORT.key ? `sorted ${SORT.dir === 1 ? 'asc' : ''}` : '';
    return `<th class="${sorted}" data-key="${key}">${lbl}</th>`;
  }).join('');

  // body
  $('cov-body').innerHTML = rows.map(r => {
    const mapped = (r.mapped_tfs || []).length > 0;
    const eligCls = r.competition_eligible ? '' : 'ineligible';
    const pairCls = 'pair-cell' + (mapped ? '' : ' notmapped');
    const eligBadge = r.competition_eligible
      ? `<span class="badge-elig">ELIG</span>`
      : `<span class="badge-noelig">—</span>`;
    return `<tr class="${eligCls}">`
      + `<td class="${pairCls}">${r.pair}</td>`
      + `<td>${eligBadge}</td>`
      + `<td style="text-align:left">${tfChips(r)}</td>`
      + `<td class="${r.comp_tfs_mapped >= 3 ? 'num-green' : r.comp_tfs_mapped ? 'age-stale' : 'num-zero'}">${r.comp_tfs_mapped}/4</td>`
      + numCell(r.zones_total)
      + numCell(r.trendlines)
      + numCell(r.channels)
      + numCell(r.key_level_count)
      + numCell(r.signals_total)
      + numCell(r.signals_24h)
      + ageCell(r.freshest_age_s)
      + `</tr>`;
  }).join('') || `<tr><td colspan="${COLS.length}" style="text-align:center;color:var(--muted);padding:24px">no pairs match this filter</td></tr>`;

  $('cov-rowcount').textContent = `${rows.length} pair${rows.length === 1 ? '' : 's'} shown`;

  // wire header clicks
  $('cov-head').querySelectorAll('th').forEach(th => {
    th.onclick = () => {
      const key = th.dataset.key;
      if (SORT.key === key) SORT.dir *= -1;
      else SORT = { key, dir: key === 'pair' ? 1 : -1 };
      renderTable();
    };
  });
}

// ── Load ────────────────────────────────────────────────────────────────────
async function load() {
  const pill = $('cov-status-pill');
  try {
    const data = await api('/api/coverage');
    LAST = data;
    renderSummary(data.summary || {}, data);
    renderTable();
    pill.className = 'status-pill online';
    pill.innerHTML = `<span></span> LIVE`;
    const s = data.summary || {};
    $('cov-foot').textContent =
      `Universe: ${s.pairs_total} tracked · ${s.pairs_eligible} competition-eligible · `
      + `${s.pairs_mapped} with mapped candles. This is the full picture — the "5–8 coins" `
      + `seen elsewhere is a display limit, not a backend gap.`;
  } catch (e) {
    pill.className = 'status-pill offline';
    pill.innerHTML = `<span></span> OFFLINE`;
    if (!LAST) {
      $('cov-summary').innerHTML =
        `<div class="cov-stat bad"><span>ENDPOINT</span><strong>/api/coverage</strong>`
        + `<small>${String(e.message || e)} — needs a night-watch restart if just added</small></div>`;
    }
    console.warn('coverage load failed:', e);
  }
}

// ── Wire controls + auto-refresh ────────────────────────────────────────────
function setAutoRefresh(on) {
  if (TIMER) { clearInterval(TIMER); TIMER = null; }
  if (on) TIMER = setInterval(load, 20000);
}

function init() {
  $('cov-search').addEventListener('input', renderTable);
  $('cov-filter').addEventListener('change', renderTable);
  $('cov-refresh').addEventListener('click', load);
  $('cov-autorefresh').addEventListener('change', e => setAutoRefresh(e.target.checked));
  load();
  setAutoRefresh(true);
}

if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
else init();
