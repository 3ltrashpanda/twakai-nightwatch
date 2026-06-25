/* TwakAI shared UI kit — decision-trace decoder, twist-knobs, pipeline strip.
   Loaded by both paper_stacks.html and live_stacks.html before their page JS.
   Exposes a global `Twak` namespace. Pure read-only / presentational. */
'use strict';

(function (global) {
  const Twak = {};

  // ── reason decoder ──────────────────────────────────────────────────────
  // Decode a raw dispatch/paper/live result token into plain language.
  // Returns { verdict, plain, kind } where kind ∈ pass|block|warn|skip|info.
  Twak.decodeReason = function decodeReason(raw) {
    const r = String(raw || '').trim();
    if (!r) return { verdict: '—', plain: 'no record', kind: 'info' };

    // opened
    let m = r.match(/^opened:(.+)$/);
    if (m) return { verdict: 'OPENED', plain: 'position opened (' + m[1].slice(0, 18) + ')', kind: 'pass' };
    if (r === 'disabled' || r === 'skip:disabled')
      return { verdict: 'DISABLED', plain: 'this stack is turned off', kind: 'skip' };

    // strip leading skip: / ai_router: wrappers for matching
    const body = r.replace(/^skip:/, '');
    const lower = body.toLowerCase();

    // ── ROUTER: AI routing results ──
    if (lower.includes('rule_fallback')) {
      const isUnavailable = lower.includes('claude unavailable') || lower.includes('unavailable');
      const cond = (body.match(/rule_fallback:([a-z_0-9]+)/i) || [])[1] || 'no_signal';
      const condTxt = {
        no_signal: 'no qualifying setup at this level',
        htf_block: 'higher-timeframe trend is bearish',
        stale_data: 'market data too old to act on',
        low_score: 'signal score below minimum threshold',
      }[cond] || cond.replace(/_/g, ' ');
      if (isUnavailable) {
        return {
          verdict: 'RULE FALLBACK',
          plain: 'Claude was unreachable — rule-based filter ran and declined: ' + condTxt + '.',
          kind: 'warn',
        };
      }
      return {
        verdict: 'AI: FILTERED',
        plain: 'Pre-flight filter declined: ' + condTxt + '. (Claude reviewed higher-quality signals this cycle.)',
        kind: 'skip',
      };
    }
    if (lower.includes('ai_router:no_trade') || lower.includes('ai_router:hold'))
      return { verdict: 'AI: NO_TRADE', plain: 'Claude reviewed the setup and chose not to trade.', kind: 'skip' };
    if (lower.match(/ai_router:(enter|trade)/))
      return { verdict: 'AI: ENTER', plain: 'Claude approved entry.', kind: 'pass' };

    // ── pre-filters / gates ──
    if (lower.startsWith('low_composite') || lower.includes('low_composite')) {
      const sm = body.match(/score=([0-9.]+)<([0-9.]+)/);
      const sx = sm ? ' (composite ' + sm[1] + ' below gate ' + sm[2] + ')' : '';
      return { verdict: 'BELOW QUALITY GATE', plain: 'statistically neutral setup, below the composite quality gate' + sx + '.', kind: 'block' };
    }
    if (lower.startsWith('pair_not_in_whitelist') || lower.includes('not_in_whitelist')) {
      const p = (body.match(/whitelist:?([A-Z0-9/]+)/) || [])[1] || '';
      return { verdict: 'PAIR NOT ALLOWLISTED', plain: 'pair ' + p + ' is not on this stack’s trading allowlist.', kind: 'skip' };
    }
    if (lower.startsWith('regime_block') || lower.includes('regime')) {
      const rg = (body.match(/regime_block:([a-z_]+)/) || [])[1] || '';
      return { verdict: 'REGIME BLOCK', plain: 'market regime' + (rg ? ' (' + rg.replace(/_/g, ' ') + ')' : '') + ' is wrong for this setup’s direction.', kind: 'block' };
    }
    if (lower.startsWith('no_edge') || lower.includes('no_edge')) {
      const em = body.match(/edge=([0-9.]+)/);
      const sm = body.match(/samples=([0-9]+)/);
      const ex = em ? ' (edge ' + (parseFloat(em[1]) * 100).toFixed(1) + '% / ' + (sm ? sm[1] + ' samples' : '') + ')' : '';
      return { verdict: 'NO EDGE', plain: 'fingerprint shows no statistical edge here' + ex + '.', kind: 'block' };
    }
    if (lower.includes('too_few_touches') || lower.includes('few_touches'))
      return { verdict: 'TOO FEW TOUCHES', plain: 'not enough historical level touches to trust the edge.', kind: 'block' };
    if (lower.includes('spot_long_only') || lower.includes('long_only'))
      return { verdict: 'SPOT LONG-ONLY', plain: 'short signal rejected — spot stack can only go long.', kind: 'skip' };
    if (lower.startsWith('bearish_signal') || lower.includes('toxic_event') || lower.includes('toxic_bearish')) {
      const evt = (body.match(/bearish_signal:([a-z_0-9]+)/i) || body.match(/toxic(?:_event|_bearish_long)?:([a-z_0-9]+)/i) || [])[1] || '';
      return {
        verdict: 'BEAR SIGNAL',
        plain: 'bearish event (' + (evt || body).replace(/_/g,' ') + ') — skipping long entry. If holding this pair, consider exit.',
        kind: 'skip',
      };
    }
    if (lower.startsWith('exited:') || lower.startsWith('exit_paper') || lower.startsWith('exit_live')) {
      const p = (body.match(/exit[_a-z]*:([A-Z0-9/]+)/) || [])[1] || '';
      return { verdict: 'EXIT TRIGGERED', plain: 'bearish signal triggered close of open ' + p + ' position.', kind: 'warn' };
    }

    // ── execution gates ──
    if (lower.includes('unverified_contract') || lower.includes('live_unverified'))
      return { verdict: 'UNVERIFIED CONTRACT', plain: 'token’s BSC contract not verified yet — blocked for safety.', kind: 'block' };
    if (lower.includes('max_open'))
      return { verdict: 'AT CAPACITY', plain: 'stack already holds the maximum number of open trades.', kind: 'skip' };
    if (lower.startsWith('already_holding') || lower.includes('duplicate')) {
      const ep  = (body.match(/entry@([0-9.]+)/) || [])[1];
      const age = (body.match(/age(\d+)s/) || [])[1];
      const ageStr = age ? (parseInt(age) < 3600 ? Math.round(age/60) + 'm ago' : Math.round(age/3600) + 'h ago') : '';
      return {
        verdict: 'ALREADY HOLDING',
        plain: 'already holding an open position on this pair' + (ep ? ' — entered @ ' + ep : '') + (ageStr ? ' (' + ageStr + ')' : '') + '. Use scale-in (conv ≥ 0.60) or wait for close.',
        kind: 'skip',
      };
    }
    if (lower.includes('low_confidence') || lower.includes('confidence'))
      return { verdict: 'LOW CONFIDENCE', plain: 'signal confidence under this stack’s minimum threshold.', kind: 'skip' };
    if (lower.includes('daily_loss') || lower.includes('max_daily'))
      return { verdict: 'DAILY LOSS CAP', plain: 'daily loss limit hit — trading paused for the day.', kind: 'block' };
    if (lower.includes('broadcast') || lower.includes('not_armed') || lower.includes('not_authorized'))
      return { verdict: 'NOT ARMED', plain: 'live execution not authorized / broadcast disarmed.', kind: 'block' };
    if (lower.includes('kill_switch') || lower.includes('emergency'))
      return { verdict: 'KILL SWITCH', plain: 'emergency stop is active — no execution allowed.', kind: 'block' };
    if (lower.includes('stale'))
      return { verdict: 'STALE DATA', plain: 'market data too old to act on safely.', kind: 'block' };
    if (lower.includes('reserve'))
      return { verdict: 'RESERVE FLOOR', plain: 'wallet below reserve floor — trade refused to protect capital.', kind: 'block' };

    // generic skip
    if (r.startsWith('skip:'))
      return { verdict: body.split(':')[0].replace(/_/g, ' ').toUpperCase().slice(0, 22) || 'SKIPPED', plain: body.replace(/_/g, ' ').replace(/:/g, ' · '), kind: 'skip' };

    return { verdict: r.slice(0, 22).replace(/_/g, ' ').toUpperCase(), plain: r.replace(/_/g, ' '), kind: 'info' };
  };

  // ── feed-cell formatters (shared by paper + live trace tables) ──────────────
  // Format a price sensibly: small values keep precision, large values fixed.
  Twak.fmtPrice = function fmtPrice(v) {
    if (v == null || v === '' || isNaN(v)) return '—';
    const n = Number(v);
    if (n === 0) return '0';
    const a = Math.abs(n);
    if (a >= 1000) return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
    if (a >= 1)    return n.toFixed(4);
    return n.toPrecision(4);   // sub-1 values: keep significant figures
  };

  // Relative-volume cell. >1.5 = elevated (green), null/0 = muted "—".
  Twak.volCell = function volCell(ratio) {
    if (ratio == null || isNaN(ratio) || Number(ratio) === 0)
      return '<span style="color:var(--muted);font-size:9px">—</span>';
    const r = Number(ratio);
    const color = r >= 1.5 ? '#69ffad' : r >= 1.0 ? 'var(--muted)' : 'rgba(113,148,131,.55)';
    return `<span style="color:${color};font:700 9px ui-monospace,monospace" title="relative volume vs average (1.0 = average)">${r.toFixed(1)}×</span>`;
  };

  // Compact zone-context cell with a detailed support/resistance tooltip.
  Twak.zoneCell = function zoneCell(zc) {
    if (!zc || typeof zc !== 'object')
      return '<span style="color:var(--muted);font-size:9px">—</span>';
    const near = zc.nearest;
    const pos  = zc.position || '—';
    if (!near)
      return `<span style="color:var(--muted);font-size:9px" title="price ${pos} mapped zones; no nearest zone">${pos}</span>`;

    const kind = String(near.kind || '').toLowerCase();
    const kindShort = kind === 'resistance' ? 'res' : kind === 'support' ? 'sup' : (kind.slice(0, 4) || 'zone');
    const arrow = pos === 'above' ? '▲' : pos === 'below' ? '▼' : '◆';
    const d = near.distance_pct;
    const dTxt = (d == null || isNaN(d)) ? '' : ` (${d >= 0 ? '+' : ''}${Number(d).toFixed(1)}%)`;
    const center = Twak.fmtPrice(near.center);
    const arrowColor = kind === 'resistance' ? '#f66' : kind === 'support' ? '#69ffad' : 'var(--cyan)';

    const zline = (lbl, z) => {
      if (!z) return lbl + ': —';
      const dp = (z.distance_pct == null || isNaN(z.distance_pct)) ? '' : ` ${z.distance_pct >= 0 ? '+' : ''}${Number(z.distance_pct).toFixed(2)}%`;
      const sig = z.significance != null ? ` · sig ${Math.round(z.significance)}` : '';
      const cls = z.classification ? ` [${z.classification}]` : '';
      const tfs = z.timeframes ? ` {${z.timeframes.join(',')}}` : '';
      return `${lbl}: ${Twak.fmtPrice(z.center)} (${z.kind || '—'})${dp}${sig}${cls}${tfs}`;
    };
    const tip = [
      `position: ${pos}`,
      zline('support', zc.support),
      zline('resistance', zc.resistance),
    ].join('\n');

    return `<span style="font:9px ui-monospace,monospace;white-space:nowrap" title="${tip.replace(/"/g, '&quot;')}">`
      + `<span style="color:${arrowColor}">${arrow}</span> ${pos} `
      + `<b style="color:var(--cyan)">${center}</b> ${kindShort}`
      + `<span style="color:var(--muted)">${dTxt}</span></span>`;
  };

  // Parse the router layer out of a dispatch_result string.
  Twak.parseRouter = function parseRouter(dispatchResult) {
    const r = String(dispatchResult || '');
    const routeMatch = r.match(/ai_router:(\w+)/);
    const isRule = r.includes('rule_fallback');
    const reached = !!routeMatch;
    const strat = (r.match(/strat=([a-z_0-9]+)/i) || [])[1] || null;
    const zss = (() => { const m = r.match(/zss=([0-9.]+)/); return m ? parseFloat(m[1]) : null; })();
    let source = null;           // 'AI' | 'RULE' | null (never reached router)
    if (reached) source = isRule ? 'RULE' : 'AI';
    const action = routeMatch ? routeMatch[1].toUpperCase() : null;
    return { reached, isRule, source, action, strat, zss };
  };

  // Build the full decision trace (array of stage objects) for a signal.
  Twak.buildTrace = function buildTrace(sig, opts) {
    opts = opts || {};
    const result = sig.dispatch_result || '';
    const router = Twak.parseRouter(result);
    const lower = result.toLowerCase();
    const steps = [];

    // 1 — signal generated
    steps.push({
      n: 1, label: 'Signal', kind: 'pass',
      verdict: (sig.event_type || sig.level_type || 'signal').replace(/_/g, ' '),
      detail: [
        'src: ' + (sig.source || '—'),
        (sig.confidence_kind || '—').replace(/_/g, ' '),
        sig.zone_id ? 'zone ' + String(sig.zone_id).slice(0, 8) : null,
        'health: ' + (sig.health_state || '—'),
        sig.confidence != null ? (sig.confidence * 100).toFixed(0) + '% conf' : null,
      ].filter(Boolean).join(' · '),
    });

    // 2 — pre-filters (allowlist / regime / edge / touches / long-only)
    const preFilterHit = /not_in_whitelist|regime_block|no_edge|few_touches|long_only/.test(lower) && !router.reached;
    if (preFilterHit) {
      const d = Twak.decodeReason(result);
      steps.push({ n: 2, label: 'Pre-filters', kind: 'block', verdict: d.verdict, detail: d.plain });
      steps.push({ n: 3, label: 'Quality gate', kind: 'skip', verdict: 'NOT REACHED', detail: 'pre-filter stopped the signal before scoring.' });
      steps.push({ n: 4, label: 'Router', kind: 'skip', verdict: 'NOT REACHED', detail: 'Claude was never consulted.' });
      return { steps, router };
    }
    steps.push({ n: 2, label: 'Pre-filters', kind: 'pass', verdict: 'PASSED', detail: 'allowlist · regime · edge · touches — all clear.' });

    // 3 — composite quality gate
    if (lower.includes('low_composite')) {
      const d = Twak.decodeReason(result);
      steps.push({ n: 3, label: 'Quality gate', kind: 'block', verdict: d.verdict, detail: d.plain });
      steps.push({ n: 4, label: 'Router', kind: 'skip', verdict: 'NOT REACHED', detail: 'below composite gate — router skipped.' });
      return { steps, router };
    }
    const minComp = opts.minComposite;
    steps.push({
      n: 3, label: 'Quality gate', kind: 'pass', verdict: 'PASSED',
      detail: 'composite ≥ min_composite_score' + (minComp != null ? ' (' + minComp + ')' : '') + '.',
    });

    // 4 — router decision (AI vs RULE)
    if (router.reached) {
      const d = Twak.decodeReason(result);
      const enter = router.action && /ENTER|TRADE/.test(router.action);
      const isRuleUnavail = result.toLowerCase().includes('claude unavailable');
      steps.push({
        n: 4, label: 'Router · ' + (router.source || '?'),
        kind: router.isRule ? (isRuleUnavail ? 'warn' : 'skip') : (enter ? 'pass' : 'skip'),
        verdict: (router.isRule ? (isRuleUnavail ? 'RULE' : 'AI: FILTERED') : 'AI') + ': ' + (router.action || '?'),
        detail: (router.isRule
          ? (isRuleUnavail ? '⚠ Claude UNAVAILABLE — rule fallback ran. ' : 'Pre-flight filter ran. ')
          : 'Claude decided. ') + d.plain
          + (router.zss != null ? '  ZSS ' + Math.round(router.zss * 100) : '')
          + (router.strat ? '  [' + router.strat.replace(/_/g, ' ') + ']' : ''),
      });
    } else {
      const d = Twak.decodeReason(result);
      steps.push({ n: 4, label: 'Router', kind: d.kind === 'pass' ? 'pass' : 'skip', verdict: d.verdict, detail: d.plain });
    }
    return { steps, router };
  };

  // Render the inline-expand trace HTML for a signal.
  Twak.renderTraceHTML = function renderTraceHTML(sig, opts) {
    opts = opts || {};
    const { steps, router } = Twak.buildTrace(sig, opts);

    const stepHTML = steps.map(s => `
      <div class="trace-step st-${s.kind}">
        <span class="ts-num">${s.n}</span>
        <span class="ts-label">${s.label}</span>
        <span class="ts-verdict">${s.verdict}</span>
        <span class="ts-detail">${s.detail}</span>
      </div>`).join('<div class="pl-arrow" style="align-self:center;padding:0 4px">→</div>');

    const stackBox = (raw, label, isLive) => {
      const d = Twak.decodeReason(raw);
      const opened = d.kind === 'pass' && d.verdict === 'OPENED';
      const vColor = opened ? (isLive ? 'var(--cyan)' : 'var(--green)')
        : d.kind === 'block' ? 'var(--red)' : d.kind === 'warn' ? 'var(--amber)' : 'var(--muted)';
      return `<div class="trace-stack${opened ? ' opened' : ''}${isLive ? ' live' : ''}">
        <div class="tk-head"><b style="color:${isLive ? 'var(--cyan)' : 'var(--green)'}">#${label}</b>
          <span class="tk-verdict" style="color:${vColor}">${d.verdict}</span></div>
        <span class="tk-reason">${d.plain}</span>
      </div>`;
    };

    const stacksHTML = (sig.paper_result || sig.live_result)
      ? `<div class="trace-stacks">
           ${stackBox(sig.paper_result, 'PAPER', false)}
           ${stackBox(sig.live_result, 'LIVE', true)}
         </div>`
      : `<div class="trace-meta-row"><span>Pre-schema signal — per-stack outcome not recorded.</span></div>`;

    const ageS = sig.dispatched_at ? Math.round(Date.now() / 1000 - sig.dispatched_at) : null;
    const ageTxt = ageS == null ? '—' : ageS < 60 ? ageS + 's ago' : ageS < 3600 ? Math.round(ageS / 60) + 'm ago' : Math.round(ageS / 3600) + 'h ago';
    const dispatchLag = (sig.dispatched_at && sig.generated_at) ? (sig.dispatched_at - sig.generated_at) : null;

    // Surface engine / consensus tags carried in reason_codes (engine:claude /
    // engine:gemini / consensus:*). reason_codes may arrive as an array or a
    // JSON-encoded string; tolerate both.
    let _codes = sig.reason_codes || [];
    if (typeof _codes === 'string') { try { _codes = JSON.parse(_codes); } catch { _codes = [_codes]; } }
    if (!Array.isArray(_codes)) _codes = [];
    const engineTags = _codes
      .map(c => String(c))
      .filter(c => /^(engine:|consensus:)/.test(c));
    const engineHTML = engineTags.length
      ? `<span>engine ${engineTags.map(t => {
          const isConsensus = t.startsWith('consensus:');
          const col = isConsensus ? 'var(--amber)' : t.includes('gemini') ? '#8ab4f8' : 'var(--cyan)';
          return `<b style="color:${col}">${t.replace(/</g,'&lt;')}</b>`;
        }).join(' ')}</span>`
      : '';

    return `<div class="trace-wrap">
      <div class="trace-meta-row">
        <span>signal_id <b>${(sig.signal_id || '—').slice(0, 14)}</b></span>
        <span>dispatched <b>${ageTxt}</b></span>
        ${dispatchLag != null ? `<span>gen→dispatch <b>${dispatchLag}s</b></span>` : ''}
        <span>router <b style="color:${router.isRule ? (result.toLowerCase().includes('claude unavailable') ? 'var(--amber)' : 'var(--muted)') : router.reached ? 'var(--green)' : 'var(--muted)'}">${router.reached ? (router.isRule ? (result.toLowerCase().includes('claude unavailable') ? 'RULE (Claude unavailable)' : 'FILTERED (pre-flight)') : 'AI (Claude)') : 'not reached'}</b></span>
        ${engineHTML}
      </div>
      <p class="ts-label" style="margin:0;color:rgba(113,148,131,.65)">DECISION JOURNEY</p>
      <div class="trace-journey">${stepHTML}</div>
      <p class="ts-label" style="margin:0;color:rgba(113,148,131,.65)">PER-STACK OUTCOME</p>
      ${stacksHTML}
      <p class="ts-label" style="margin:0;color:rgba(113,148,131,.65)">RAW RECORD</p>
      <pre class="trace-raw">dispatch_result: ${(sig.dispatch_result || '—')}\npaper_result   : ${(sig.paper_result || '—')}\nlive_result    : ${(sig.live_result || '—')}</pre>
    </div>`;
  };

  // Wire a grouped table body for click-to-expand decision traces.
  // tbody rows carry data-sig-idx; signals[] supplies the data.
  Twak.attachTraceExpand = function attachTraceExpand(tbody, signals, opts) {
    if (!tbody || tbody._traceWired) { if (tbody) tbody._traceSignals = signals; }
    tbody._traceSignals = signals;
    tbody._traceOpts = opts || {};
    if (tbody._traceWired) return;
    tbody._traceWired = true;
    tbody.addEventListener('click', e => {
      const row = e.target.closest('tr.trace-row');
      if (!row || !tbody.contains(row)) return;
      const idx = parseInt(row.dataset.sigIdx, 10);
      const sig = (tbody._traceSignals || [])[idx];
      if (!sig) return;
      const next = row.nextElementSibling;
      if (next && next.classList.contains('trace-detail')) {
        next.remove(); row.classList.remove('is-open'); return;
      }
      // close any other open trace
      tbody.querySelectorAll('tr.trace-detail').forEach(n => n.remove());
      tbody.querySelectorAll('tr.trace-row.is-open').forEach(n => n.classList.remove('is-open'));
      const colspan = row.children.length;
      const tr = document.createElement('tr');
      tr.className = 'trace-detail';
      tr.innerHTML = `<td colspan="${colspan}">${Twak.renderTraceHTML(sig, tbody._traceOpts)}</td>`;
      row.after(tr);
      row.classList.add('is-open');
    });
  };

  // ── twist-knob widget ───────────────────────────────────────────────────
  // Upgrade a number <input> into a rotary knob. Keeps the input (hidden) so
  // existing save handlers reading .value keep working.
  Twak.makeKnob = function makeKnob(input, cfg) {
    if (!input || input._knobbed) return;
    cfg = cfg || {};
    const min = cfg.min != null ? cfg.min : (parseFloat(input.min) || 0);
    const max = cfg.max != null ? cfg.max : (parseFloat(input.max) || 100);
    const step = cfg.step != null ? cfg.step : (parseFloat(input.step) || 1);
    const unit = cfg.unit || '';
    input._knobbed = true;

    const field = document.createElement('div');
    field.className = 'knob-field';
    const label = document.createElement('label');
    label.textContent = cfg.label || '';
    const knob = document.createElement('div');
    knob.className = 'knob';
    knob.tabIndex = 0;
    knob.setAttribute('role', 'slider');
    knob.setAttribute('aria-valuemin', min);
    knob.setAttribute('aria-valuemax', max);
    knob.innerHTML = `<div class="knob-ticks"></div>
      <div class="knob-pointer"></div>
      <div class="knob-hub"><span class="knob-val">—</span><small class="knob-unit">${unit}</small></div>`;
    field.appendChild(label);
    field.appendChild(knob);

    // hide the original input but keep it in the DOM for value reads
    input.style.position = 'absolute';
    input.style.width = '1px';
    input.style.height = '1px';
    input.style.opacity = '0';
    input.style.pointerEvents = 'none';
    input.setAttribute('aria-hidden', 'true');
    input.parentNode.insertBefore(field, input);
    field.appendChild(input);

    const valEl = knob.querySelector('.knob-val');
    const ptr = knob.querySelector('.knob-pointer');
    const SWEEP = 270; // degrees of travel
    const START = -135; // pointing down-left

    function clamp(v) { return Math.min(max, Math.max(min, v)); }
    function snap(v) { return Math.round(v / step) * step; }
    function render() {
      let v = parseFloat(input.value);
      if (isNaN(v)) v = min;
      v = clamp(v);
      const frac = max > min ? (v - min) / (max - min) : 0;
      ptr.style.transform = `rotate(${START + frac * SWEEP}deg)`;
      valEl.textContent = Number.isInteger(step) ? Math.round(v) : v;
      knob.setAttribute('aria-valuenow', v);
    }
    function setVal(v, fire) {
      v = clamp(snap(v));
      input.value = Number.isInteger(step) ? Math.round(v) : +v.toFixed(4);
      render();
      if (fire) input.dispatchEvent(new Event('change', { bubbles: true }));
    }
    input._knobRender = render;

    // wheel
    knob.addEventListener('wheel', e => {
      e.preventDefault();
      setVal((parseFloat(input.value) || min) + (e.deltaY < 0 ? step : -step), true);
    }, { passive: false });

    // drag (vertical)
    let dragging = false, startY = 0, startV = 0;
    const range = max - min;
    const onMove = e => {
      if (!dragging) return;
      const y = (e.touches ? e.touches[0].clientY : e.clientY);
      const dy = startY - y;                       // up = increase
      const delta = (dy / 140) * range;            // 140px = full sweep
      setVal(startV + delta, true);
    };
    const onUp = () => { dragging = false; knob.classList.remove('turning'); document.removeEventListener('mousemove', onMove); document.removeEventListener('mouseup', onUp); document.removeEventListener('touchmove', onMove); document.removeEventListener('touchend', onUp); };
    const onDown = e => {
      dragging = true; knob.classList.add('turning');
      startY = (e.touches ? e.touches[0].clientY : e.clientY);
      startV = parseFloat(input.value) || min;
      document.addEventListener('mousemove', onMove);
      document.addEventListener('mouseup', onUp);
      document.addEventListener('touchmove', onMove, { passive: false });
      document.addEventListener('touchend', onUp);
      e.preventDefault();
    };
    knob.addEventListener('mousedown', onDown);
    knob.addEventListener('touchstart', onDown, { passive: false });

    // click on a knob nudges up; click while holding shift nudges down
    knob.addEventListener('click', e => { if (!dragging) { /* drag handled */ } });

    // keyboard
    knob.addEventListener('keydown', e => {
      if (e.key === 'ArrowUp' || e.key === 'ArrowRight') { setVal((parseFloat(input.value) || min) + step, true); e.preventDefault(); }
      else if (e.key === 'ArrowDown' || e.key === 'ArrowLeft') { setVal((parseFloat(input.value) || min) - step, true); e.preventDefault(); }
    });

    // re-render when the input value is set programmatically
    const obs = new MutationObserver(render);
    obs.observe(input, { attributes: true, attributeFilter: ['value'] });

    render();
    return { render };
  };

  global.Twak = Twak;
})(window);
