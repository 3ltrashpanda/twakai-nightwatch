const $ = (id) => document.getElementById(id);
let labState = null;
let selectedReport = null;
let selectedJobId = null;
let logRefreshTimer = null;
let draggedFlowSkillId = null;
let editingStackId = null;

function toast(message) {
  const node = $("toast");
  if (!node) return;
  node.textContent = message;
  node.classList.add("show");
  setTimeout(() => node.classList.remove("show"), 2600);
}
async function api(path, options = {}) {
  const response = await fetch(path, { headers: {"Content-Type": "application/json"}, ...options });
  const body = await response.json();
  if (!response.ok) throw new Error(body.error || "Request failed");
  return body;
}
function startChainField() {
  const canvas = $("chain-field");
  const context = canvas.getContext("2d");
  const nodes = Array.from({length: Math.min(80, Math.floor(innerWidth / 20))}, () => ({
    x: Math.random() * innerWidth, y: Math.random() * innerHeight,
    vx: (Math.random() - .5) * .2, vy: (Math.random() - .5) * .2,
  }));
  function draw() {
    canvas.width = innerWidth * devicePixelRatio; canvas.height = innerHeight * devicePixelRatio;
    context.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
    nodes.forEach((node, index) => {
      node.x = (node.x + node.vx + innerWidth) % innerWidth;
      node.y = (node.y + node.vy + innerHeight) % innerHeight;
      nodes.slice(index + 1).forEach((other) => {
        const distance = Math.hypot(node.x - other.x, node.y - other.y);
        if (distance < 130) {
          context.strokeStyle = `rgba(80,230,255,${.1 * (1 - distance / 130)})`;
          context.beginPath(); context.moveTo(node.x, node.y); context.lineTo(other.x, other.y); context.stroke();
        }
      });
      context.fillStyle = index % 5 ? "rgba(105,255,173,.65)" : "rgba(80,230,255,.8)";
      context.fillRect(node.x, node.y, 2, 2);
    });
    requestAnimationFrame(draw);
  }
  draw();
}
function pct(value) { return `${(Number(value || 0) * 100).toFixed(2)}%`; }
function num(value, digits = 2) { return Number(value || 0).toFixed(digits); }
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (character) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#039;",
  })[character]);
}
function escapeSelectorValue(value) {
  return String(value ?? "").replace(/["\\]/g, "\\$&");
}
function option(value, label = value) { return `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`; }

function renderSkills() {
  if (!$("skill-grid")) return;
  const skills = labState.skills;
  $("skill-total").textContent = skills.length;
  $("skill-active").textContent = skills.filter((skill) => skill.enabled).length;
  $("strategy-total").textContent = labState.strategies.length;
  $("skill-health").textContent = skills.every((skill) => skill.available) ? "READY" : "DEGRADED";
  const signalMap = Object.fromEntries(
    (labState.cmc_skill_signals?.signals || []).map((signal) => [signal.skill, signal])
  );
  const scanner = labState.cmc_scanner_orchestration || {};
  if (scanner.skill) signalMap[scanner.skill] = scanner;
  $("skill-grid").innerHTML = skills.map((skill, index) => {
    const signal = signalMap[skill.id.replaceAll("-", "_")];
    const signalCopy = signal
      ? signal.setup
        || (signal.eligible_count
          ? `${signal.scanned_count}/${signal.eligible_count} pairs / ${signal.orchestration?.healthy_shards || 0} shards`
          : "")
        || signal.market_regime
        || `${signal.events?.length || 0} upcoming events`
      : "";
    return `
    <article class="skill-card ${skill.enabled ? "enabled" : ""}" data-skill-detail="${escapeHtml(skill.id)}" style="--delay:${index * 35}ms">
      <div class="skill-orbit"><i></i><b>${String(index + 1).padStart(2, "0")}</b></div>
      <span>${escapeHtml(skill.category.toUpperCase())} / ${skill.custom ? "CUSTOM" : "BUILT-IN"}</span>
      <h2>${escapeHtml(skill.name)}</h2>
      <p>${escapeHtml(skill.description)}</p>
      <code>${escapeHtml(skill.strategy)}</code>
      ${signalCopy ? `<div class="skill-signal"><span>LIVE CMC STATE</span><strong>${escapeHtml(signalCopy.replaceAll("_", " "))}</strong></div>` : ""}
      <div class="skill-footer">
        <small>${skill.available ? "STRATEGY LINKED" : "STRATEGY MISSING"}</small>
        <button class="skill-toggle" data-skill="${skill.id}" data-enabled="${skill.enabled}">
          ${skill.enabled ? "ACTIVE" : "DISABLED"}
        </button>
      </div>
    </article>`;
  }).join("");
  document.querySelectorAll(".skill-toggle").forEach((button) => {
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      try {
        await api("/api/skills/toggle", {
          method: "POST",
          body: JSON.stringify({skill_id: button.dataset.skill, enabled: button.dataset.enabled !== "true"}),
        });
        await refresh();
      } catch (error) { toast(error.message); }
    });
  });
  document.querySelectorAll("[data-skill-detail]").forEach((card) => {
    card.addEventListener("click", () => openSkillDetail(card.dataset.skillDetail));
  });
  $("skill-strategy").innerHTML = labState.strategies.map((row) => option(row.name)).join("");
  renderSkillFlow();
}
function renderSkillFlow() {
  if (!$("skill-flow-board")) return;
  const flow = labState.skill_flow || {};
  const stages = flow.effective_stages || {};
  const autoSummary = flow.auto_summary || {};
  const mode = flow.mode || "auto";
  $("skill-flow-pair").innerHTML = labState.pairs.map((row) => option(row)).join("");
  $("skill-flow-pair").value = flow.selected_pair || labState.pairs[0] || "";
  $("skill-flow-auto").classList.toggle("active-flow-mode", mode === "auto");
  $("skill-flow-manual").classList.toggle("active-flow-mode", mode === "manual");
  $("skill-flow-metrics").innerHTML = [
    ["Mode", mode.toUpperCase()],
    ["Pair", flow.selected_pair || "-"],
    ["Profile", autoSummary.profile || "unprofiled"],
    ["Execution", autoSummary.execution_mode || "paper"],
    ["Signer", autoSummary.execution_boundary?.live_order_signer || "twak"],
    ["Venue", autoSummary.execution_boundary?.preferred_live_venue || "pancakeswap"],
    ["Win gate", `${num((autoSummary.promotion_gates?.min_out_of_sample_win_rate || 0) * 100)}%`],
    ["PF gate", num(autoSummary.promotion_gates?.min_profit_factor || 0)],
  ].map(([label, value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  $("skill-flow-board").classList.toggle("manual-flow", mode === "manual");
  $("skill-flow-board").classList.toggle("auto-flow", mode === "auto");
  $("skill-flow-board").innerHTML = (flow.stage_definitions || []).map((stage, index) => {
    const rows = stages[stage.id] || [];
    return `
      <article class="flow-lane" data-flow-stage="${escapeHtml(stage.id)}" style="--flow-index:${index}">
        <div class="flow-lane-head">
          <span>${escapeHtml(stage.short_title || stage.id)}</span>
          <strong>${escapeHtml(stage.title || stage.id)}</strong>
          <small>${escapeHtml(stage.competition_focus || "")}</small>
        </div>
        <p>${escapeHtml(stage.description || "")}</p>
        <div class="flow-dropzone" data-flow-dropzone="${escapeHtml(stage.id)}">
          ${rows.length ? rows.map((row) => flowSkillCard(row, mode)).join("") : `<div class="flow-empty">Drop skill here</div>`}
        </div>
      </article>`;
  }).join("");
  bindSkillFlowDrag();
}
function flowSkillCard(row, mode) {
  const rank = String(row.rank || 0).padStart(2, "0");
  const draggable = mode === "manual";
  return `
    <div class="flow-skill-chip ${row.enabled ? "enabled" : ""} ${row.available ? "" : "missing"}"
      data-flow-skill="${escapeHtml(row.skill_id)}"
      draggable="${draggable ? "true" : "false"}">
      <b>${rank}</b>
      <div>
        <strong>${escapeHtml(row.name)}</strong>
        <span>${escapeHtml(row.strategy)} / ${escapeHtml(row.decision || "observe")} / x${escapeHtml(num(row.score_multiplier || 1))}</span>
        <small>${escapeHtml(row.reason || "")}</small>
      </div>
      <button type="button" data-flow-inspect="${escapeHtml(row.skill_id)}">INSPECT</button>
    </div>`;
}
function bindSkillFlowDrag() {
  document.querySelectorAll("[data-flow-inspect]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      openSkillDetail(button.dataset.flowInspect);
    });
  });
  const manual = (labState.skill_flow?.mode || "auto") === "manual";
  document.querySelectorAll("[data-flow-skill]").forEach((card) => {
    card.addEventListener("dragstart", (event) => {
      if (!manual) return event.preventDefault();
      draggedFlowSkillId = card.dataset.flowSkill;
      card.classList.add("dragging");
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", draggedFlowSkillId);
    });
    card.addEventListener("dragend", () => {
      card.classList.remove("dragging");
      draggedFlowSkillId = null;
    });
  });
  document.querySelectorAll("[data-flow-dropzone]").forEach((zone) => {
    zone.addEventListener("dragover", (event) => {
      if (!manual || !draggedFlowSkillId) return;
      event.preventDefault();
      zone.classList.add("drop-hot");
      const after = flowDragAfterElement(zone, event.clientY);
      const card = document.querySelector(`[data-flow-skill="${escapeSelectorValue(draggedFlowSkillId)}"]`);
      if (!card) return;
      if (after == null) zone.appendChild(card);
      else zone.insertBefore(card, after);
    });
    zone.addEventListener("dragleave", () => zone.classList.remove("drop-hot"));
    zone.addEventListener("drop", async (event) => {
      if (!manual) return;
      event.preventDefault();
      zone.classList.remove("drop-hot");
      await saveSkillFlowFromBoard();
    });
  });
}
function flowDragAfterElement(container, y) {
  const elements = [...container.querySelectorAll("[data-flow-skill]:not(.dragging)")];
  return elements.reduce((closest, child) => {
    const box = child.getBoundingClientRect();
    const offset = y - box.top - box.height / 2;
    if (offset < 0 && offset > closest.offset) return {offset, element: child};
    return closest;
  }, {offset: Number.NEGATIVE_INFINITY, element: null}).element;
}
function currentSkillFlowStagesFromBoard() {
  const stages = {};
  document.querySelectorAll("[data-flow-dropzone]").forEach((zone) => {
    stages[zone.dataset.flowDropzone] = [...zone.querySelectorAll("[data-flow-skill]")]
      .map((node) => node.dataset.flowSkill);
  });
  return stages;
}
async function saveSkillFlowFromBoard(extra = {}) {
  const flow = labState.skill_flow || {};
  const payload = {
    mode: extra.mode || flow.mode || "manual",
    selected_pair: extra.selected_pair || $("skill-flow-pair")?.value || flow.selected_pair,
    stages: currentSkillFlowStagesFromBoard(),
  };
  const updated = await api("/api/skill-flow/update", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  labState.skill_flow = updated;
  renderSkillFlow();
  toast(payload.mode === "auto" ? "Auto skill flow rebuilt" : "Skill flow saved");
}
async function openSkillDetail(skillId) {
  try {
    const skill = await api(`/api/skills/${encodeURIComponent(skillId)}`);
    $("detail-name").textContent = skill.name;
    const policy = Object.keys(skill.policy || {}).length
      ? JSON.stringify(skill.policy, null, 2)
      : "No compiled strategy policy.";
    const signal = skill.signal
      ? JSON.stringify(skill.signal, null, 2)
      : "No current external skill signal.";
    $("skill-detail-content").innerHTML = `
      <div class="detail-metrics">
        <article><span>STATUS</span><strong>${skill.enabled ? "ACTIVE" : "DISABLED"}</strong></article>
        <article><span>STRATEGY</span><strong>${escapeHtml(skill.strategy)}</strong></article>
        <article><span>CATEGORY</span><strong>${escapeHtml(skill.category)}</strong></article>
        <article><span>STOP LOSS</span><strong>${skill.strategy_metadata?.stop_loss_pct == null ? "STRATEGY" : `${escapeHtml(skill.strategy_metadata.stop_loss_pct)}%`}</strong></article>
      </div>
      <p class="detail-description">${escapeHtml(skill.description)}</p>
      <div class="detail-grid">
        <article><span>ROUTER POLICY</span><pre>${escapeHtml(policy)}</pre></article>
        <article><span>LIVE SIGNAL</span><pre>${escapeHtml(signal)}</pre></article>
      </div>
      ${skill.documentation ? `<article class="skill-documentation"><span>SKILL DOCUMENTATION</span><pre>${escapeHtml(skill.documentation)}</pre></article>` : ""}
      <div class="detail-actions"><a class="primary" href="${escapeHtml(skill.manifest_url)}" target="_blank" rel="noreferrer">Open JSON manifest URL</a></div>`;
    $("skill-detail-dialog").showModal();
  } catch (error) {
    toast(error.message);
  }
}
function renderLab() {
  if (!$("backtest-form")) return;
  $("backtest-strategy").innerHTML = labState.strategies.map((row) => option(row.name)).join("");
  $("backtest-timeframe").innerHTML = labState.timeframes.map((row) => option(row, row)).join("");
  $("backtest-timeframe").value = "5m";
  $("pair-selector").innerHTML = labState.pairs.map((pair) => `
    <label><input type="checkbox" value="${pair}" ${["BTC/USDT","ETH/USDT"].includes(pair) ? "checked" : ""}><span>${pair}</span></label>`).join("");
  $("job-list").innerHTML = labState.jobs.length ? labState.jobs.map((job) => `
    <div class="job-row ${job.status}">
      <i></i>
      <div>
        <strong>${escapeHtml(job.strategy)}</strong>
        <small>${escapeHtml(job.pairs.join(" · "))} / ${escapeHtml(job.timeframe)} / ${escapeHtml(job.run_date || new Date(job.started_at * 1000).toISOString().slice(0,10))}</small>
      </div>
      <b>${escapeHtml(job.status.toUpperCase())}</b>
      <div class="job-actions">
        <button class="primary compact-action" data-view-job-log="${escapeHtml(job.job_id)}" type="button">LOG</button>
        ${job.cancellable ? `<button class="danger compact-action" data-cancel-job="${escapeHtml(job.job_id)}" type="button">CANCEL</button>` : ""}
        ${["running","cancelling"].includes(job.status) ? "" : `<button class="danger compact-delete" data-delete-job="${escapeHtml(job.job_id)}" type="button">DELETE</button>`}
      </div>
    </div>`).join("") : `<p class="muted-copy">No web-launched backtests yet.</p>`;
  document.querySelectorAll("[data-view-job-log]").forEach((button) => {
    button.addEventListener("click", () => openBacktestLog(button.dataset.viewJobLog));
  });
  document.querySelectorAll("[data-cancel-job]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!confirm("Cancel this running Freqtrade backtest? Partial result artifacts may be incomplete.")) return;
      try {
        await api("/api/backtests/cancel", {
          method: "POST",
          body: JSON.stringify({job_id: button.dataset.cancelJob}),
        });
        toast("Backtest cancellation requested");
        await refresh();
        if (selectedJobId === button.dataset.cancelJob) await refreshBacktestLog();
      } catch (error) { toast(error.message); }
    });
  });
  document.querySelectorAll("[data-delete-job]").forEach((button) => {
    button.addEventListener("click", async () => {
      if (!confirm("Delete this completed job record and its log? Backtest result artifacts are managed separately.")) return;
      try {
        await api("/api/backtests/delete", {
          method: "POST",
          body: JSON.stringify({kind: "job", record_id: button.dataset.deleteJob}),
        });
        toast("Backtest job deleted");
        await refresh();
      } catch (error) { toast(error.message); }
    });
  });
  const strategies = [...new Set(labState.reports.map((row) => row.strategy))].sort();
  const reportPairs = [...new Set(labState.reports.flatMap((row) => row.pairs))].sort();
  $("report-strategy-filter").innerHTML = option("", "All strategies") + strategies.map((row) => option(row)).join("");
  $("report-pair-filter").innerHTML = option("", "All pairs") + reportPairs.map((row) => option(row)).join("");
  $("ledger-strategy").innerHTML = option("", "All strategies") + strategies.map((row) => option(row)).join("");
  $("ledger-pair").innerHTML = option("", "All pairs") + labState.pairs.map((row) => option(row)).join("");
  renderStrategyControls();
  renderStacks();
  renderStackEvaluation();
  renderReportOptions();
  renderLedger();
  renderLevelOptions();
  renderIngestion();
  renderAssetRegistry();
  renderPaperTrading();
  renderRouterPolicy();
}
function selectedStrategy() {
  return labState.strategies.find((row) => row.name === $("backtest-strategy")?.value) || labState.strategies[0];
}
function renderStrategyControls() {
  if (!$("strategy-control-panel")) return;
  const strategy = selectedStrategy();
  const controls = (strategy?.controls || []).filter((control) => control.editable !== false).slice(0, 28);
  if (!strategy || !controls.length) {
    $("strategy-control-panel").innerHTML = `<p class="muted-copy">No editable controls discovered for this strategy.</p>`;
    return;
  }
  $("strategy-control-panel").innerHTML = `
    <div class="strategy-control-head">
      <span>${escapeHtml(strategy.file)}</span>
      <strong>${escapeHtml(controls.length)} visible controls</strong>
    </div>
    <div class="strategy-control-grid">
      ${controls.map((control) => strategyControlInput(control)).join("")}
    </div>`;
  document.querySelectorAll(".ctrl-step").forEach((btn) => {
    btn.addEventListener("click", () => {
      const target = btn.dataset.ctrlTarget;
      const input = document.querySelector(`[data-strategy-control="${escapeSelectorValue(target)}"]`);
      if (!input) return;
      const step = parseFloat(btn.dataset.ctrlStep);
      const current = parseFloat(input.value) || 0;
      const min = input.min !== "" ? parseFloat(input.min) : -Infinity;
      const max = input.max !== "" ? parseFloat(input.max) : Infinity;
      const next = Math.max(min, Math.min(max, current + step));
      input.value = Number.isInteger(step) ? String(Math.round(next)) : next.toFixed(4).replace(/\.?0+$/, "");
    });
  });
}
function strategyControlInput(control) {
  const name = escapeHtml(control.name);
  const value = control.value ?? control.default ?? "";
  const defaultCopy = typeof control.default === "object"
    ? JSON.stringify(control.default)
    : String(control.default ?? "");
  const label = `<span>${name}</span><small>${escapeHtml(control.space || control.source || "strategy")} / default ${escapeHtml(defaultCopy.slice(0, 42))}</small>`;
  if (control.kind === "boolean") {
    return `<label class="control-tile">${label}<input data-strategy-control="${name}" type="checkbox" ${value ? "checked" : ""}></label>`;
  }
  if (control.kind === "category" && (control.choices || []).length) {
    return `<label class="control-tile">${label}<select data-strategy-control="${name}">${control.choices.map((choice) => `<option value="${escapeHtml(choice)}" ${String(choice) === String(value) ? "selected" : ""}>${escapeHtml(choice)}</option>`).join("")}</select></label>`;
  }
  if (["integer", "decimal"].includes(control.kind)) {
    const step = control.kind === "integer" ? 1 : (control.step ?? 0.0001);
    const hasBounds = control.min != null && control.max != null;
    const range = hasBounds ? (Number(control.max) - Number(control.min)) : Infinity;
    // Slider for values with known bounds and a range wider than 3 steps
    if (hasBounds && range > step * 3) {
      const minA = escapeHtml(String(control.min));
      const maxA = escapeHtml(String(control.max));
      const stepA = escapeHtml(String(step));
      const valA = escapeHtml(String(value));
      const uid = `ctrl-${name}`;
      return `<div class="control-tile control-tile-slider">
        ${label}
        <div class="ctrl-slider-row">
          <span class="ctrl-min">${minA}</span>
          <input id="${uid}" data-strategy-control="${name}" type="range" min="${minA}" max="${maxA}" step="${stepA}" value="${valA}"
            oninput="document.getElementById('${uid}-val').textContent=this.value">
          <span class="ctrl-max">${maxA}</span>
        </div>
        <span class="ctrl-val" id="${uid}-val">${valA}</span>
      </div>`;
    }
    // Knob stepper for small-step or unbounded values
    const stepA = escapeHtml(String(step));
    const valA = escapeHtml(String(value));
    const minAttr = control.min != null ? `min="${escapeHtml(String(control.min))}"` : "";
    const maxAttr = control.max != null ? `max="${escapeHtml(String(control.max))}"` : "";
    return `<div class="control-tile control-tile-knob">
      ${label}
      <div class="ctrl-knob-row">
        <button type="button" class="ctrl-step" data-ctrl-step="-${stepA}" data-ctrl-target="${name}">−</button>
        <input data-strategy-control="${name}" type="number" step="${stepA}" ${minAttr} ${maxAttr} value="${valA}">
        <button type="button" class="ctrl-step" data-ctrl-step="${stepA}" data-ctrl-target="${name}">+</button>
      </div>
    </div>`;
  }
  return `<label class="control-tile">${label}<textarea data-strategy-control="${name}" rows="2">${escapeHtml(typeof value === "object" ? JSON.stringify(value) : value)}</textarea></label>`;
}
function strategyControlPayload() {
  const strategy = selectedStrategy();
  const values = {};
  document.querySelectorAll("[data-strategy-control]").forEach((node) => {
    const name = node.dataset.strategyControl;
    if (node.type === "checkbox") values[name] = node.checked;
    else values[name] = node.value;
  });
  return {strategy: strategy?.name, values};
}
function renderStacks() {
  if (!$("paper-stack-board")) return;
  const stacks = labState.stacks || {};
  $("paper-stack-board").innerHTML = stackCards(stacks.paper || []);
  $("live-stack-board").innerHTML = stackCards(stacks.live || []);
  document.querySelectorAll("[data-edit-stack]").forEach((button) => {
    button.addEventListener("click", () => openStackEditor(button.dataset.editStack));
  });
}
function stackCards(rows) {
  return rows.length ? rows.map((stack) => {
    const evidence = stack.evidence || {};
    return `<article class="stack-card ${stack.enabled ? "enabled" : ""}">
      <div class="stack-card-head">
        <span>${escapeHtml(stack.mode.toUpperCase())}</span>
        <strong>${escapeHtml(stack.name)}</strong>
        <small>${escapeHtml(stack.conflict_policy || "consensus")} conflict policy</small>
      </div>
      <div class="stack-chip-row">${(stack.strategies || []).map((row) => `<b>${escapeHtml(row)}</b>`).join("")}</div>
      <div class="report-metrics mini-metrics">
        <article><span>Reports</span><strong>${evidence.report_count || 0}</strong></article>
        <article><span>Trades</span><strong>${evidence.total_trades || 0}</strong></article>
        <article><span>Win</span><strong>${pct(evidence.winrate || 0)}</strong></article>
        <article><span>PnL</span><strong>$${num(evidence.profit_total_abs || 0)}</strong></article>
      </div>
      <div class="stack-indicator-row">${Object.keys(stack.indicator_overrides || {}).map((row) => `<em>${escapeHtml(row)}</em>`).join("")}</div>
      <div class="stack-card-actions">
        <small class="stack-boundary">${escapeHtml(stack.execution_boundary || "")}</small>
        <button class="primary compact-action" data-edit-stack="${escapeHtml(stack.stack_id)}" type="button">EDIT</button>
      </div>
    </article>`;
  }).join("") : `<p class="muted-copy">No stacks configured yet.</p>`;
}
function stackById(stackId) {
  return (labState.stacks?.stacks || []).find((stack) => stack.stack_id === stackId);
}
function openStackEditor(stackId = "") {
  const stack = stackId ? stackById(stackId) : null;
  editingStackId = stack?.stack_id || "";
  $("stack-editor-title").textContent = stack ? stack.name : "New stack";
  $("stack-id").value = stack?.stack_id || "";
  $("stack-name").value = stack?.name || "";
  $("stack-mode").value = stack?.mode || "paper";
  $("stack-conflict").value = stack?.conflict_policy || "consensus";
  $("stack-enabled").checked = stack ? Boolean(stack.enabled) : true;
  $("delete-stack").style.display = stack ? "" : "none";
  renderStackOptionLists(stack || {});
  renderIndicatorRows(stack?.indicator_overrides || {});
  $("stack-editor-dialog").showModal();
}
function renderStackOptionLists(stack) {
  const selectedStrategies = new Set(stack.strategies || []);
  const selectedSkills = new Set(stack.skills || []);
  $("stack-strategy-options").innerHTML = labState.strategies.map((strategy) => `
    <label><input type="checkbox" value="${escapeHtml(strategy.name)}" ${selectedStrategies.has(strategy.name) ? "checked" : ""}><span>${escapeHtml(strategy.name)}</span><small>${escapeHtml(strategy.file || "")}</small></label>
  `).join("");
  $("stack-skill-options").innerHTML = labState.skills.map((skill) => `
    <label><input type="checkbox" value="${escapeHtml(skill.id)}" ${selectedSkills.has(skill.id) ? "checked" : ""}><span>${escapeHtml(skill.name)}</span><small>${escapeHtml(skill.strategy)} / ${escapeHtml(skill.category || "skill")}</small></label>
  `).join("");
}
function renderIndicatorRows(overrides) {
  const entries = Object.entries(overrides || {});
  $("indicator-override-list").innerHTML = (entries.length ? entries : [["rsi", {enabled: true, level: 50, weight: 1, direction: "above"}]])
    .map(([name, row]) => indicatorRow(name, row)).join("");
  bindIndicatorRows();
}
function indicatorRow(name = "", row = {}) {
  return `<div class="indicator-row">
    <label>Name<input data-indicator-name value="${escapeHtml(name)}" placeholder="rsi"></label>
    <label>Level<input data-indicator-level type="number" step="0.0001" value="${escapeHtml(row.level ?? "")}"></label>
    <label>Weight<input data-indicator-weight type="number" min="0" max="5" step="0.05" value="${escapeHtml(row.weight ?? 1)}"></label>
    <label>Direction<select data-indicator-direction>
      ${["above","below","cross_above","cross_below","confirm"].map((choice) => `<option value="${choice}" ${row.direction === choice ? "selected" : ""}>${choice}</option>`).join("")}
    </select></label>
    <label class="stack-enabled-row"><span>On</span><input data-indicator-enabled type="checkbox" ${row.enabled === false ? "" : "checked"}></label>
    <button class="danger compact-action" data-remove-indicator type="button">REMOVE</button>
  </div>`;
}
function bindIndicatorRows() {
  document.querySelectorAll("[data-remove-indicator]").forEach((button) => {
    button.addEventListener("click", () => button.closest(".indicator-row")?.remove());
  });
}
function stackEditorPayload() {
  const strategies = [...document.querySelectorAll("#stack-strategy-options input:checked")].map((node) => node.value);
  const skills = [...document.querySelectorAll("#stack-skill-options input:checked")].map((node) => node.value);
  const indicator_overrides = {};
  document.querySelectorAll(".indicator-row").forEach((row) => {
    const name = row.querySelector("[data-indicator-name]")?.value.trim();
    if (!name) return;
    indicator_overrides[name] = {
      enabled: row.querySelector("[data-indicator-enabled]")?.checked,
      level: Number(row.querySelector("[data-indicator-level]")?.value || 0),
      weight: Number(row.querySelector("[data-indicator-weight]")?.value || 1),
      direction: row.querySelector("[data-indicator-direction]")?.value || "confirm",
    };
  });
  return {
    stack_id: $("stack-id").value || undefined,
    name: $("stack-name").value,
    mode: $("stack-mode").value,
    enabled: $("stack-enabled").checked,
    conflict_policy: $("stack-conflict").value,
    strategies,
    skills,
    indicator_overrides,
  };
}
function renderStackEvaluation() {
  if (!$("stack-eval-summary")) return;
  const evaluation = labState.stack_evaluation || {};
  const actions = evaluation.action_counts || {};
  $("stack-eval-summary").innerHTML = [
    ["Generated", evaluation.generated_at ? new Date(evaluation.generated_at * 1000).toLocaleTimeString() : "Never"],
    ["Passports", evaluation.passport_count || 0],
    ["Paper candidates", actions.paper_candidate || 0],
    ["Live previews", actions.live_candidate_preview || 0],
    ["Suppressions", actions.suppress || 0],
    ["Route time", evaluation.route_generated_at ? new Date(evaluation.route_generated_at * 1000).toLocaleTimeString() : "-"],
    ["Market time", evaluation.market_data_at ? new Date(evaluation.market_data_at * 1000).toLocaleTimeString() : "-"],
    ["Frame", evaluation.timeframe || "-"],
  ].map(([label, value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  const rows = (evaluation.passports || [])
    .slice()
    .sort((left, right) => {
      const actionRank = {paper_candidate: 0, live_candidate_preview: 1, suppress: 2};
      return (actionRank[left.action] ?? 9) - (actionRank[right.action] ?? 9)
        || Number(right.final_score || 0) - Number(left.final_score || 0);
    })
    .slice(0, 80);
  $("stack-passport-table").innerHTML = rows.length ? table(
    ["Stack","Mode","Pair","Action","Votes","Score","Conflicts","Boundary"],
    rows.map((row) => [
      row.stack_name || row.stack_id,
      row.mode,
      row.pair,
      row.action,
      `${row.eligible_vote_count || 0}/${row.vote_count || 0}`,
      num(row.final_score || 0, 4),
      (row.conflicts || []).join(", ") || "clear",
      row.execution_boundary,
    ])
  ) : `<p class="muted-copy">No stack passports yet. Run the evaluator after router and key-level snapshots refresh.</p>`;
}
function renderPaperTrading() {
  if (!$("paper-summary")) return;
  const paper = labState.paper_trading || {};
  const summary = paper.summary || {};
  const settings = paper.settings || {};
  $("toggle-paper-trading").textContent = settings.enabled ? "Turn paper off" : "Turn paper on";
  $("paper-pair").innerHTML = labState.pairs.map((row) => option(row)).join("");
  $("paper-strategy").innerHTML = labState.strategies.map((row) => option(row.name)).join("");
  $("paper-summary").innerHTML = [
    ["Mode", settings.enabled ? "ON" : "OFF"],
    ["Submits orders", settings.submits_orders ? "YES" : "NO"],
    ["Open", summary.open_positions || 0],
    ["Exposure", `$${num(summary.exposure_usd)}`],
    ["Unrealized", `$${num(summary.unrealized_pnl_usd)}`],
    ["Realized", `$${num(summary.realized_pnl_usd)}`],
    ["Total PnL", `$${num(summary.total_pnl_usd)}`],
    ["Partial target", `${num(settings.take_partial_profit_pct)}%`],
  ].map(([label, value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  const positions = paper.open_positions || [];
  $("paper-positions").innerHTML = positions.length ? table(
    ["Pair","Strategy","Entry","Mark","Qty","PnL","Monitor","WS","Action"],
    positions.map((row) => [
      row.pair,
      row.strategy,
      num(row.entry_price, 8),
      num(row.mark_price, 8),
      num(row.quantity, 6),
      `${num(row.unrealized_pnl_pct)}% / $${num(row.unrealized_pnl_usd)}`,
      `${row.monitor_container?.status || "-"} / ${row.monitor_heartbeat?.updated_at ? new Date(row.monitor_heartbeat.updated_at * 1000).toLocaleTimeString() : "no heartbeat"}`,
      `${row.websocket?.status || "-"} / ${row.websocket?.stream || "-"}`,
      `<button class="primary compact-action" data-start-paper-monitor="${escapeHtml(row.position_id)}" type="button">START WS</button>
       <button class="danger compact-action" data-stop-paper-monitor="${escapeHtml(row.position_id)}" type="button">STOP WS</button>
       <button class="danger compact-action" data-remove-paper="${escapeHtml(row.position_id)}" type="button">REMOVE</button>`,
    ])
  ) : `<p class="muted-copy">No open paper positions.</p>`;
  document.querySelectorAll("[data-remove-paper]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        await api("/api/paper-trading/remove", {
          method: "POST",
          body: JSON.stringify({position_id: button.dataset.removePaper, reason: "manual_lab_remove"}),
        });
        toast("Paper position removed");
        await refresh();
      } catch (error) { toast(error.message); }
    });
  });
  document.querySelectorAll("[data-start-paper-monitor]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        await api("/api/paper-trading/monitor/start", {
          method: "POST",
          body: JSON.stringify({position_id: button.dataset.startPaperMonitor}),
        });
        toast("Paper monitor container started");
        await refresh();
      } catch (error) { toast(error.message); }
    });
  });
  document.querySelectorAll("[data-stop-paper-monitor]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        await api("/api/paper-trading/monitor/stop", {
          method: "POST",
          body: JSON.stringify({position_id: button.dataset.stopPaperMonitor}),
        });
        toast("Paper monitor stopped");
        await refresh();
      } catch (error) { toast(error.message); }
    });
  });
}
function renderRouterPolicy() {
  if (!$("router-policy-table")) return;
  const policy = labState.router_policy || {};
  $("router-policy-pair").innerHTML = option("", "Global") + labState.pairs.map((row) => option(row)).join("");
  const routerStrategies = Object.keys(policy.strategies || {}).length
    ? Object.keys(policy.strategies || {}).sort()
    : labState.strategies.map((row) => row.name).sort();
  $("router-policy-strategy").innerHTML = routerStrategies.map((row) => option(row)).join("");
  const globalRows = Object.entries(policy.strategies || {}).map(([strategy, settings]) => ({
    pair: "GLOBAL", strategy, ...settings,
  }));
  const pairRows = Object.entries(policy.pair_overrides || {}).flatMap(([pair, strategies]) =>
    Object.entries(strategies || {}).map(([strategy, settings]) => ({pair, strategy, ...settings}))
  );
  const rows = globalRows.concat(pairRows).slice(0, 120);
  const proposals = labState.router_policy_proposals?.proposals || [];
  $("router-policy-proposals").innerHTML = proposals.length ? table(
    ["Pair","Strategy","Decision","Multiplier","Promote","Demote","Reason","Evidence"],
    proposals.map((row) => [
      row.pair,
      row.strategy,
      row.decision,
      num(row.score_multiplier),
      (row.promote_fingerprints || []).join(", "),
      (row.demote_fingerprints || []).join(", "),
      row.reason,
      `${row.evidence?.samples || 0} samples / ${num((row.evidence?.win_rate || 0) * 100)}% win / $${num(row.evidence?.pnl || 0)}`,
    ])
  ) : `<p class="muted-copy">No auto-policy proposals yet. Generate proposals after paper positions close.</p>`;
  $("router-policy-table").innerHTML = rows.length ? table(
    ["Scope","Strategy","Decision","Enabled","Multiplier","Promote","Demote","Disable"],
    rows.map((row) => [
      row.pair,
      row.strategy,
      row.decision || "unrated",
      row.skill_enabled === false ? "NO" : "YES",
      row.score_multiplier == null ? "1.00" : num(row.score_multiplier),
      (row.promote_fingerprints || []).join(", "),
      (row.demote_fingerprints || []).join(", "),
      (row.disabled_fingerprints || []).join(", "),
    ])
  ) : `<p class="muted-copy">No router policy has been written yet.</p>`;
}
function renderIngestion() {
  const ingestion = labState.snapshot_ingestion || {};
  const counts = ingestion.historical_row_counts || {};
  const sources = ingestion.sources || [];
  const zones = labState.zones || {};
  $("ingestion-status").textContent = (ingestion.status || "waiting").toUpperCase();
  $("ingestion-metrics").innerHTML = [
    ["Backend", ingestion.database_backend || "-"],
    ["CMC states", counts.cmc_scanner || 0],
    ["Level states", counts.key_levels || 0],
    ["Last cycle", ingestion.ingested_at ? new Date(ingestion.ingested_at * 1000).toLocaleTimeString() : "-"],
    ["CMC inserted", sources.find((row) => row.source === "cmc_scanner")?.inserted_count || 0],
    ["Levels inserted", sources.find((row) => row.source === "key_levels")?.inserted_count || 0],
    ["Failures", (ingestion.failures || []).length],
    ["Mode", "CONTINUOUS"],
  ].map(([label, value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");

  // Zone metrics panel
  const zonesEl = $("zone-metrics");
  if (!zonesEl) return;
  const zonesAge = zones.generated_at
    ? Math.round((Date.now() / 1000 - zones.generated_at) / 60) + "m ago"
    : "never";
  const topZones = zones.top_zones || [];
  const topHtml = topZones.length
    ? topZones.map((z) =>
        `<div class="zone-row"><span>${escapeHtml(z.pair)}</span><span style="color:var(--cyan)">${escapeHtml(z.state)}</span><strong>${(z.conviction * 100).toFixed(0)}%</strong></div>`
      ).join("")
    : `<div style="color:var(--muted);font:8px ui-monospace,monospace;padding:8px 0">No confirmed zones — data may be stale</div>`;
  zonesEl.innerHTML = `
    <div class="report-metrics" style="margin-bottom:12px">
      <article><span>Pairs with levels</span><strong>${zones.pairs_with_levels ?? 0}</strong></article>
      <article><span>Total zones</span><strong>${zones.total_zones ?? 0}</strong></article>
      <article><span>Confirmed pairs</span><strong style="color:${(zones.confirmed_pairs ?? 0) > 0 ? "var(--green)" : "var(--muted)"}">${zones.confirmed_pairs ?? 0}</strong></article>
      <article><span>Last scan</span><strong>${zonesAge}</strong></article>
    </div>
    <p class="eyebrow" style="margin-bottom:6px">TOP CONFIRMED ZONES</p>
    <div id="top-zone-list">${topHtml}</div>`;
}
function renderAssetRegistry() {
  if (!$("registry-metrics")) return;
  const registry = labState.asset_registry || {};
  const counts = registry.counts || {};
  const assets = registry.assets || [];
  const total = Number(counts.total || 0);
  const eligible = Number(counts.execution_eligible || 0);
  const stages = [
    ["cmc", "CMC identities", Number(counts.cmc_verified || 0)],
    ["trust", "Trust Wallet assets", Number(counts.trust_wallet_verified || 0)],
    ["bsc", "BSC contracts", Number(counts.bsc_verified || 0)],
    ["pool", "Pancake pools", Number(counts.pool_verified || 0)],
    ["twak", "TWAK eligible", eligible],
  ];
  $("registry-status").textContent = eligible > 0 ? `${eligible} EXECUTABLE` : "FAIL CLOSED";
  $("registry-status").classList.toggle("unlocked", eligible > 0);
  $("registry-proof-copy").textContent = eligible > 0
    ? `${eligible} ASSETS CLEARED FOR SELF-CUSTODY SIGNING`
    : "EXECUTION LOCKED UNTIL LIQUIDITY POOL PROOF";
  $("registry-metrics").innerHTML = [
    ["Competition assets", total],
    ["CMC verified", counts.cmc_verified || 0],
    ["Trust Wallet verified", counts.trust_wallet_verified || 0],
    ["BSC contracts", counts.bsc_verified || 0],
    ["Pancake pools", counts.pool_verified || 0],
    ["TWAK executable", eligible],
    ["Ambiguous", counts.ambiguous || 0],
    ["Provider failures", (registry.failures || []).length],
  ].map(([label, value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  $("registry-coverage").innerHTML = stages.map(([key, label, value]) => {
    const ratio = total ? Math.round((value / total) * 100) : 0;
    const node = document.querySelector(`[data-registry-stage="${key}"]`);
    if (node) node.classList.toggle("verified", value > 0 && (key !== "twak" || eligible > 0));
    return `<div class="registry-progress">
      <div><span>${escapeHtml(label)}</span><strong>${value} / ${total} · ${ratio}%</strong></div>
      <i><b style="width:${Math.min(100, ratio)}%"></b></i>
    </div>`;
  }).join("");
  renderRegistryTable();
}
function renderRegistryTable() {
  if (!$("registry-table")) return;
  const assets = labState.asset_registry?.assets || [];
  const filter = $("registry-filter").value;
  const rows = assets.filter((asset) => {
    if (filter === "bsc") return asset.bsc_identity_status === "verified";
    if (filter === "trust") return asset.trust_wallet_verified;
    if (filter === "blocked") return !asset.execution_eligible;
    return true;
  }).slice(0, 100);
  $("registry-table").innerHTML = table(
    ["Pair", "CMC", "Trust Wallet", "BSC", "Pool", "Execution"],
    rows.map((asset) => [
      asset.pair,
      asset.cmc_status === "verified" ? `#${asset.cmc_id}` : asset.cmc_status,
      asset.trust_wallet_verified ? "VERIFIED" : "BLOCKED",
      asset.bsc_identity_status === "verified" ? "VERIFIED" : asset.bsc_identity_status,
      asset.pool_status,
      asset.execution_eligible ? "TWAK READY" : "LOCKED",
    ])
  );
}
async function refreshBacktestLog() {
  if (!selectedJobId) return;
  try {
    const payload = await api(`/api/backtests/jobs/${encodeURIComponent(selectedJobId)}/log`);
    $("backtest-log-title").textContent = payload.strategy || selectedJobId;
    $("backtest-log-meta").innerHTML = `
      <span>${escapeHtml(payload.status.toUpperCase())}</span>
      <span>${escapeHtml(payload.size_bytes)} BYTES</span>
      <span>${payload.truncated ? "TAIL 128 KIB" : "COMPLETE LOG"}</span>`;
    $("backtest-log-content").textContent = payload.content || "No process output has been written yet.";
    $("backtest-log-content").scrollTop = $("backtest-log-content").scrollHeight;
    if (!["running", "cancelling"].includes(payload.status)) {
      clearInterval(logRefreshTimer);
      logRefreshTimer = null;
    }
  } catch (error) {
    $("backtest-log-content").textContent = error.message;
  }
}
async function openBacktestLog(jobId) {
  selectedJobId = jobId;
  $("backtest-log-content").textContent = "Loading...";
  $("backtest-log-dialog").showModal();
  clearInterval(logRefreshTimer);
  logRefreshTimer = setInterval(refreshBacktestLog, 3000);
  await refreshBacktestLog();
}
function closeBacktestLog() {
  clearInterval(logRefreshTimer);
  logRefreshTimer = null;
  selectedJobId = null;
  $("backtest-log-dialog").close();
}
function renderLevelOptions() {
  if (!$("level-pair")) return;
  const books = labState.key_levels?.pairs || [];
  const available = books.filter((row) => row.coverage && Object.keys(row.coverage).length);
  $("level-pair").innerHTML = available.map((row) => option(row.pair)).join("");
  renderLevels();
}
function renderLevels() {
  if (!$("level-pair")) return;
  const scanner = labState.key_levels || {};
  const book = (scanner.pairs || []).find((row) => row.pair === $("level-pair").value);
  $("level-summary").innerHTML = [
    ["Competition pairs", scanner.eligible_count || 0],
    ["Eligible evaluated", scanner.eligible_evaluated_count || 0],
    ["Locally tracked", scanner.tracked_count || 0],
    ["Active confirmations", scanner.confirmed_count || 0],
    ["Selected levels", book?.level_count || 0],
  ].map(([label,value]) => `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></article>`).join("");
  if (!book) {
    $("level-confirmation").innerHTML = `<p class="muted-copy">No local candle coverage is available.</p>`;
    $("level-table").innerHTML = "";
    return;
  }
  const confirmation = book.confirmation || {};
  $("level-confirmation").innerHTML = `
    <div class="level-state ${confirmation.confirmed ? "confirmed" : ""}">
      <strong>${escapeHtml((confirmation.state || "none").replaceAll("_", " ").toUpperCase())}</strong>
      <span>${confirmation.confirmed ? `${escapeHtml(confirmation.direction)} / ${(Number(confirmation.conviction || 0) * 100).toFixed(0)}% conviction` : "Waiting for a confirmed reaction"}</span>
    </div>`;
  $("level-table").innerHTML = table(
    ["Zone","Type","Reactions","Frames","Significance"],
    (book.levels || []).map((level) => [
      `${num(level.lower, 6)} - ${num(level.upper, 6)}`,
      level.kind,
      level.reactions,
      level.timeframes.join(" / "),
      num(level.significance),
    ])
  );
  drawLevelChart($("level-chart"), book);
}
function drawLevelChart(canvas, book) {
  const {ctx,width,height} = canvasSetup(canvas); ctx.clearRect(0,0,width,height);
  const levels = book.levels || [];
  if (!levels.length || !book.current_price) return;
  const prices = levels.flatMap((level) => [Number(level.lower), Number(level.upper)]).concat(Number(book.current_price));
  const min = Math.min(...prices), max = Math.max(...prices), range = max - min || 1;
  levels.forEach((level) => {
    const y1 = 12 + (max-Number(level.upper))/range*(height-24);
    const y2 = 12 + (max-Number(level.lower))/range*(height-24);
    const alpha = Math.min(.55, .08 + Number(level.significance || 0)/60);
    ctx.fillStyle = level.kind === "support" ? `rgba(105,255,173,${alpha})` : `rgba(80,230,255,${alpha})`;
    ctx.fillRect(0,y1,width,Math.max(2,y2-y1));
  });
  const currentY = 12 + (max-Number(book.current_price))/range*(height-24);
  ctx.strokeStyle="#ffc35c";ctx.lineWidth=2;ctx.setLineDash([7,5]);ctx.beginPath();ctx.moveTo(0,currentY);ctx.lineTo(width,currentY);ctx.stroke();ctx.setLineDash([]);
  ctx.fillStyle="#ffc35c";ctx.font="9px monospace";ctx.fillText(`NOW ${num(book.current_price,6)}`,8,Math.max(10,currentY-5));
}
function renderReportOptions() {
  const strategy = $("report-strategy-filter").value;
  const pair = $("report-pair-filter").value;
  const sort = $("report-sort").value;
  const previous = selectedReport?.report_id;
  const reports = labState.reports
    .filter((row) => (!strategy || row.strategy === strategy) && (!pair || row.pairs.includes(pair)))
    .sort((left, right) => {
      if (sort === "date-asc") return left.created_at - right.created_at;
      if (sort === "strategy") return left.strategy.localeCompare(right.strategy) || right.created_at - left.created_at;
      if (sort === "pair") return (left.pairs[0] || "").localeCompare(right.pairs[0] || "") || right.created_at - left.created_at;
      return right.created_at - left.created_at;
    });
  $("report-picker").innerHTML = reports.map((row) => option(
    row.report_id,
    `${row.run_date} / ${row.strategy} / ${row.pairs.join(", ") || "no pairs"}`,
  )).join("");
  selectedReport = reports.find((row) => row.report_id === previous) || reports[0] || null;
  if (selectedReport) $("report-picker").value = selectedReport.report_id;
  renderReport();
}
function renderReport() {
  const report = selectedReport;
  $("delete-report").disabled = !report;
  if (!report) {
    $("report-metrics").innerHTML = `<p class="muted-copy">No backtest reports match this scope.</p>`;
    $("pair-report").innerHTML = "";
    $("exit-report").innerHTML = "";
    return;
  }
  $("report-metrics").innerHTML = [
    ["Net profit", pct(report.profit_total)],
    ["Trades", report.total_trades],
    ["Win rate", pct(report.winrate)],
    ["Profit factor", num(report.profit_factor)],
    ["Max drawdown", pct(report.max_drawdown)],
    ["Sharpe", num(report.sharpe)],
    ["Expectancy", num(report.expectancy)],
    ["Scope", `${report.pairs.length} pairs`],
    ["Run date", report.run_date],
    ["Collection", report.collection],
  ].map(([label, value]) => `<article><span>${label}</span><strong>${value}</strong></article>`).join("");
  drawLineChart($("equity-chart"), report.daily_profit);
  const pairs = report.pair_results.filter((row) => row.key !== "TOTAL");
  drawBarChart($("pair-chart"), pairs);
  $("pair-report").innerHTML = table(
    ["Pair","Trades","Win rate","Profit","PF","Drawdown"],
    pairs.map((row) => [row.key,row.trades,pct(row.winrate),`${num(row.profit_total_pct)}%`,num(row.profit_factor),pct(row.max_drawdown_account)])
  );
  $("exit-report").innerHTML = table(
    ["Exit","Trades","Wins","Losses","Profit"],
    report.exit_results.filter((row) => row.key !== "TOTAL").map((row) => [row.key,row.trades,row.wins,row.losses,`${num(row.profit_total_pct)}%`])
  );
}
function renderLedger() {
  const strategy = $("ledger-strategy").value;
  const pair = $("ledger-pair").value;
  const rows = labState.ledger.filter((row) => (!strategy || row.strategy === strategy) && (!pair || row.pair === pair));
  $("trade-ledger").innerHTML = rows.length ? table(
    ["ID","Pair","Strategy","Entry skill","Opened","Closed","Stake","P/L","Exit"],
    rows.map((row) => [row.id,row.pair,row.strategy || "-",row.enter_tag || "-",row.open_date,row.close_date || "OPEN",num(row.stake_amount),row.close_profit_abs == null ? "-" : `$${num(row.close_profit_abs)}`,row.exit_reason || "-"])
  ) : `<p class="muted-copy">No Freqtrade dry-run bot trades match this scope. Strategy Lab paper positions are shown in the separate paper monitor table above.</p>`;
}
function table(headers, rows) {
  return `<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map((row) => `<tr>${row.map((cell) => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}
function canvasSetup(canvas) {
  const rect = canvas.getBoundingClientRect(); const ratio = devicePixelRatio || 1;
  canvas.width = Math.max(300, rect.width) * ratio; canvas.height = 230 * ratio;
  const ctx = canvas.getContext("2d"); ctx.scale(ratio, ratio);
  return {ctx, width: Math.max(300, rect.width), height: 230};
}
function drawLineChart(canvas, rows) {
  const {ctx,width,height} = canvasSetup(canvas); ctx.clearRect(0,0,width,height);
  const values = []; let total = 0;
  rows.forEach((row) => { total += Number(row[1] || 0); values.push(total); });
  if (!values.length) return;
  const min = Math.min(0,...values), max = Math.max(0,...values), range = max - min || 1;
  ctx.strokeStyle = "rgba(105,255,173,.15)"; ctx.beginPath(); ctx.moveTo(0,height-25); ctx.lineTo(width,height-25); ctx.stroke();
  ctx.strokeStyle = "#69ffad"; ctx.lineWidth = 2; ctx.shadowColor = "#69ffad"; ctx.shadowBlur = 10; ctx.beginPath();
  values.forEach((value,index) => { const x = 10 + index / Math.max(1,values.length-1) * (width-20); const y = 10 + (max-value)/range*(height-35); index ? ctx.lineTo(x,y) : ctx.moveTo(x,y); }); ctx.stroke();
}
function drawBarChart(canvas, rows) {
  const {ctx,width,height} = canvasSetup(canvas); ctx.clearRect(0,0,width,height);
  const max = Math.max(.01,...rows.map((row) => Math.abs(Number(row.profit_total_pct || 0))));
  const barWidth = (width-30)/Math.max(1,rows.length);
  rows.forEach((row,index) => { const value=Number(row.profit_total_pct||0); const bar=Math.abs(value)/max*(height-65); const x=15+index*barWidth; const y=value>=0 ? height/2-bar : height/2; ctx.fillStyle=value>=0?"#69ffad":"#ff5263"; ctx.fillRect(x,y,Math.max(5,barWidth-8),bar); ctx.fillStyle="#719483"; ctx.font="8px monospace"; ctx.fillText(row.key.split("/")[0],x,height-12); });
  ctx.strokeStyle="rgba(105,255,173,.2)"; ctx.beginPath(); ctx.moveTo(0,height/2); ctx.lineTo(width,height/2); ctx.stroke();
}
async function refresh() {
  labState = await api("/api/lab");
  renderSkills(); renderLab();
}
if ($("open-add-skill")) {
  $("open-add-skill").addEventListener("click", () => $("skill-dialog").showModal());
  $("skill-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData(event.currentTarget));
    try { await api("/api/skills/add", {method:"POST",body:JSON.stringify(payload)}); $("skill-dialog").close(); event.currentTarget.reset(); toast("Trading skill registered"); await refresh(); }
    catch (error) { toast(error.message); }
  });
  $("open-import-skill").addEventListener("click", () => $("import-skill-dialog").showModal());
  $("import-skill-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const payload = Object.fromEntries(new FormData(event.currentTarget));
    try {
      await api("/api/skills/import", {method:"POST",body:JSON.stringify(payload)});
      $("import-skill-dialog").close();
      event.currentTarget.reset();
      toast("HTTPS skill manifest retrieved");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("close-skill-detail").addEventListener("click", () => $("skill-detail-dialog").close());
  $("skill-flow-pair").addEventListener("change", async () => {
    try {
      await saveSkillFlowFromBoard({selected_pair: $("skill-flow-pair").value});
    } catch (error) { toast(error.message); }
  });
  document.querySelectorAll("[data-flow-mode]").forEach((button) => {
    button.addEventListener("click", async () => {
      try {
        await saveSkillFlowFromBoard({mode: button.dataset.flowMode});
      } catch (error) { toast(error.message); }
    });
  });
}
if ($("backtest-form")) {
  document.querySelectorAll("[data-new-stack]").forEach((button) => {
    button.addEventListener("click", () => {
      openStackEditor("");
      $("stack-mode").value = button.dataset.newStack;
      $("stack-name").value = `${button.dataset.newStack === "paper" ? "Paper" : "Live"} Stack`;
    });
  });
  $("close-stack-editor").addEventListener("click", () => $("stack-editor-dialog").close());
  $("add-indicator-row").addEventListener("click", () => {
    $("indicator-override-list").insertAdjacentHTML("beforeend", indicatorRow("", {enabled: true, weight: 1, direction: "confirm"}));
    bindIndicatorRows();
  });
  $("stack-editor-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/api/stacks/upsert", {
        method: "POST",
        body: JSON.stringify(stackEditorPayload()),
      });
      $("stack-editor-dialog").close();
      toast("Stack saved");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("delete-stack").addEventListener("click", async () => {
    if (!editingStackId) return;
    if (!confirm("Delete this stack? Strategy controls and backtest artifacts are preserved.")) return;
    try {
      await api("/api/stacks/delete", {
        method: "POST",
        body: JSON.stringify({stack_id: editingStackId}),
      });
      $("stack-editor-dialog").close();
      toast("Stack deleted");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("run-stack-evaluator").addEventListener("click", async () => {
    try {
      await api("/api/stacks/evaluate", {method: "POST", body: JSON.stringify({})});
      toast("Stack evaluator completed");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("backtest-strategy").addEventListener("change", renderStrategyControls);
  $("save-strategy-controls").addEventListener("click", async () => {
    try {
      await api("/api/strategy-controls/update", {
        method: "POST",
        body: JSON.stringify(strategyControlPayload()),
      });
      toast("Strategy controls saved");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("reset-strategy-controls").addEventListener("click", async () => {
    const strategy = selectedStrategy();
    if (!strategy) return;
    try {
      await api("/api/strategy-controls/reset", {
        method: "POST",
        body: JSON.stringify({strategy: strategy.name}),
      });
      toast("Strategy controls reverted");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("add-paper-stack").addEventListener("click", async () => {
    const strategy = selectedStrategy();
    if (!strategy) return;
    try {
      await api("/api/stacks/add-strategy", {
        method: "POST",
        body: JSON.stringify({strategy: strategy.name, mode: "paper"}),
      });
      toast("Added to paper stack");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("add-live-stack").addEventListener("click", async () => {
    const strategy = selectedStrategy();
    if (!strategy) return;
    try {
      await api("/api/stacks/add-strategy", {
        method: "POST",
        body: JSON.stringify({strategy: strategy.name, mode: "live"}),
      });
      toast("Added to live candidate stack");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("backtest-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const pairs = [...document.querySelectorAll("#pair-selector input:checked")].map((node) => node.value);
    try {
      await api("/api/backtests", {method:"POST",body:JSON.stringify({strategy:$("backtest-strategy").value,timeframe:$("backtest-timeframe").value,timerange:$("backtest-timerange").value,pairs})});
      toast("Freqtrade backtest launched"); await refresh();
    } catch (error) { toast(error.message); }
  });
  $("report-strategy-filter").addEventListener("change", renderReportOptions);
  $("report-pair-filter").addEventListener("change", renderReportOptions);
  $("report-sort").addEventListener("change", renderReportOptions);
  $("registry-filter").addEventListener("change", renderRegistryTable);
  $("report-picker").addEventListener("change", () => { selectedReport = labState.reports.find((row) => row.report_id === $("report-picker").value); renderReport(); });
  $("delete-report").addEventListener("click", async () => {
    if (!selectedReport) return;
    const message = `Delete ${selectedReport.artifact}? This removes the Freqtrade ZIP, its metadata file, and every strategy report stored in that artifact.`;
    if (!confirm(message)) return;
    try {
      await api("/api/backtests/delete", {
        method: "POST",
        body: JSON.stringify({kind: "report", record_id: selectedReport.report_id}),
      });
      selectedReport = null;
      toast("Backtest result deleted");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("ledger-strategy").addEventListener("change", renderLedger);
  $("ledger-pair").addEventListener("change", renderLedger);
  $("level-pair").addEventListener("change", renderLevels);
  $("close-backtest-log").addEventListener("click", closeBacktestLog);
  $("refresh-backtest-log").addEventListener("click", refreshBacktestLog);
  $("toggle-paper-trading").addEventListener("click", async () => {
    try {
      await api("/api/paper-trading/toggle", {
        method: "POST",
        body: JSON.stringify({enabled: !(labState.paper_trading?.settings?.enabled)}),
      });
      toast("Paper trading mode updated");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("clear-paper-positions").addEventListener("click", async () => {
    if (!confirm("Clear all open paper positions and detach their monitor records?")) return;
    try {
      await api("/api/paper-trading/clear", {method:"POST", body: JSON.stringify({})});
      toast("Open paper positions cleared");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("paper-position-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/api/paper-trading/open", {
        method: "POST",
        body: JSON.stringify({
          pair: $("paper-pair").value,
          strategy: $("paper-strategy").value,
          entry_price: Number($("paper-entry-price").value),
          notional_usd: Number($("paper-notional").value),
          fingerprint: $("paper-fingerprint").value,
        }),
      });
      event.currentTarget.reset();
      toast("Paper position opened");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("router-policy-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      await api("/api/router-policy/update", {
        method: "POST",
        body: JSON.stringify({
          pair: $("router-policy-pair").value,
          strategy: $("router-policy-strategy").value,
          decision: $("router-policy-decision").value,
          score_multiplier: Number($("router-policy-multiplier").value),
          promote_fingerprints: $("router-policy-promote").value,
          demote_fingerprints: $("router-policy-demote").value,
          disabled_fingerprints: $("router-policy-disable").value,
        }),
      });
      toast("Router override applied");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("run-auto-router-policy").addEventListener("click", async () => {
    try {
      await api("/api/router-policy/auto", {
        method: "POST",
        body: JSON.stringify({apply: false}),
      });
      toast("Auto router proposals generated");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("apply-auto-router-policy").addEventListener("click", async () => {
    if (!confirm("Apply auto router proposals to strategy_policy.json?")) return;
    try {
      await api("/api/router-policy/auto", {
        method: "POST",
        body: JSON.stringify({apply: true}),
      });
      toast("Auto router proposals applied");
      await refresh();
    } catch (error) { toast(error.message); }
  });
  $("backtest-log-dialog").addEventListener("close", () => {
    clearInterval(logRefreshTimer);
    logRefreshTimer = null;
    selectedJobId = null;
  });
}
startChainField();
refresh().catch((error) => toast(error.message));
