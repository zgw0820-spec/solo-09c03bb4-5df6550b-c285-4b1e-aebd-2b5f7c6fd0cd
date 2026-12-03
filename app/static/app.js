'use strict';

/* ============================================================
 * PoE 换电源演练台 —— 前端交互（原生 JS，无外部依赖）
 * 所有业务判定以服务端 /api 为准；前端只做即时预估与状态渲染。
 * ============================================================ */

const $ = (sel) => document.querySelector(sel);

const STATUS_META = {
  powered:   { label: '供电中',           cls: 'st-powered' },
  shutting:  { label: '断电延迟中',        cls: 'st-shutting' },
  off:       { label: '已确认断电',        cls: 'st-off' },
  error:     { label: '断电失败·仍供电',   cls: 'st-error' },
  restoring: { label: '恢复供电中',        cls: 'st-restoring' },
};

const PHASE_META = {
  idle:          { badge: ['空闲 · 待方案', 'badge-idle'],  icon: '🧭', title: '待命' },
  executing:     { badge: ['断电执行中',     'badge-run'],   icon: '⚡', title: '正在按协商功率逐口断电…' },
  ready_remove:  { badge: ['可以拆卸电源',   'badge-ok'],    icon: '✅', title: '所选端口全部确认断电 —— 可以拆卸 PSU1' },
  rolling_back:  { badge: ['失败回滚中',     'badge-err'],   icon: '⚠️', title: '断电失败，正在整体回滚恢复…' },
  restored:      { badge: ['已恢复 · 可重试', 'badge-warn'], icon: '↩️', title: '回滚完成，全部端口已恢复供电' },
};

const SCENARIOS = {
  success:   { budget: 75, ids: ['Gi1/0/3'],                                    fault: '',        mode: 'timeout',  dmin: 0.3, dmax: 1.0, rd: 0.5, run: true },
  overbudget:{ budget: 40, ids: ['Gi1/0/6', 'Gi1/0/7', 'Gi1/0/8', 'Gi1/0/9', 'Gi1/0/10'], fault: '', mode: 'timeout', run: false },
  critical:  { budget: 90, ids: ['Gi1/0/1'],                                     fault: '',        mode: 'timeout', run: false },
  fault:     { budget: 75, ids: ['Gi1/0/3', 'Gi1/0/4', 'Gi1/0/5'],             fault: 'Gi1/0/5', mode: 'timeout', dmin: 0.25, dmax: 0.9, rd: 0.4, run: true },
};

/* 掉线复盘三类区间的展示元信息。 */
const REVIEW_META = {
  power_off:   { label: '断电或启动等待', cls: 'rv-cut',  dot: '●', hint: '供电侧原因可解释：继续观察复电与设备启动' },
  powered_on:  { label: '稳定供电仍离线', cls: 'rv-on',   dot: '●', hint: '供电稳定仍离线：可转查网络链路或设备本身' },
  no_evidence: { label: '缺证',           cls: 'rv-noev', dot: '？', hint: '缺少供电依据：先补台账/历史再下结论' },
};
const REVIEW_KIND_TEXT = {
  power_cut: '实际断电',
  boot_wait: '复电后启动宽限内',
  stable_powered: '越过宽限·稳定供电',
  baseline_powered: '启动基线稳定供电',
  before_start: '早于服务启动',
  evicted: '历史变化已淘汰',
};
const POWER_SOURCE_TEXT = {
  shutdown: '演练断电',
  rollback_restore: '回滚复电',
  reset_restore: '重置复电',
};

let snap = null;
let built = false;
const selected = new Set(['Gi1/0/3']); // 默认勾选建议方案：大厅球机（18W）
let lastReport = null;
let approvedSig = null;
let logClearMark = 0;

/* ---------------- 工具 ---------------- */

function fmtW(v) {
  const n = Number(v) || 0;
  return n.toFixed(2);
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body || {}),
  });
  let data = null;
  try { data = await res.json(); } catch (_) { /* 非 JSON 响应 */ }
  if (!res.ok) {
    const err = new Error(`HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

function currentForm() {
  const budget = parseFloat($('#budgetInput').value);
  return {
    budget_w: Number.isFinite(budget) ? budget : 0,
    port_ids: [...selected],
    delay_min: parseFloat($('#delayMin').value) || 0,
    delay_max: parseFloat($('#delayMax').value) || 0,
    restore_delay: parseFloat($('#restoreDelay').value) || 0,
    fault_port_id: $('#faultPort').value || null,
    fault_mode: $('#faultMode').value,
  };
}

function signature() {
  const f = currentForm();
  return JSON.stringify([
    f.budget_w, [...f.port_ids].sort(),
    f.delay_min, f.delay_max, f.restore_delay,
    f.fault_port_id, f.fault_mode,
  ]);
}

function invalidateApproval() {
  approvedSig = null;
  updateExecuteButton();
}

/* ---------------- 首次构建端口 UI ---------------- */

function buildPortUI(ports) {
  const list = $('#portList');
  const grid = $('#statusGrid');
  const faultSelect = $('#faultPort');

  for (const p of ports) {
    // 左：勾选行
    const row = document.createElement('label');
    row.className = 'port-row' + (p.critical ? ' is-critical' : '');
    row.dataset.id = p.id;
    row.innerHTML = `
      <input type="checkbox" data-id="${escapeHtml(p.id)}" ${selected.has(p.id) ? 'checked' : ''}
             aria-label="选择端口 ${escapeHtml(p.id)}">
      <span class="p-id">${escapeHtml(p.id)}</span>
      <span class="p-name">${escapeHtml(p.name)}<small>${escapeHtml(p.location)} · ${escapeHtml(p.device_type)} · 协商 ${fmtW(p.negotiated_w)}W / ${escapeHtml(p.poe_class)}</small></span>
      <span class="p-w">${fmtW(p.negotiated_w)}W</span>
      ${p.critical ? '<span class="tag tag-critical" title="' + escapeHtml(p.critical_note) + '">关键·禁断</span>' : '<span class="tag" style="visibility:hidden">·</span>'}
      <span class="p-status st-powered" data-role="status">供电中</span>`;
    const checkbox = row.querySelector('input');
    checkbox.addEventListener('change', () => {
      if (checkbox.checked) selected.add(p.id); else selected.delete(p.id);
      row.classList.toggle('is-checked', checkbox.checked);
      lastReport = null;
      $('#verdict').innerHTML = '';
      invalidateApproval();
      localCalc();
    });
    list.appendChild(row);

    // 右：实际状态卡片
    const card = document.createElement('div');
    card.className = 'status-card st-powered' + (p.critical ? ' is-critical' : '');
    card.dataset.id = p.id;
    card.title = p.critical ? p.critical_note : p.device_type;
    card.innerHTML = `
      <div class="sc-top">
        <span class="sc-id">${escapeHtml(p.id)}</span>
        ${p.critical ? '<span class="tag tag-critical">关键</span>' : ''}
      </div>
      <div class="sc-name">${escapeHtml(p.name)}</div>
      <div class="sc-w">协商功率 ${fmtW(p.negotiated_w)} W</div>
      <div class="sc-state">供电中</div>
      <div class="sc-msg">${escapeHtml(p.message)}</div>`;
    grid.appendChild(card);

    // 故障注入下拉
    const opt = document.createElement('option');
    opt.value = p.id;
    opt.textContent = `${p.id} · ${p.name}`;
    faultSelect.appendChild(opt);

    // 掉线复盘端口下拉（默认选 Gi1/0/3 大厅球机）
    const rvOpt = document.createElement('option');
    rvOpt.value = p.id;
    rvOpt.textContent = `${p.id} · ${p.name}（${p.location}）`;
    if (p.id === 'Gi1/0/3') rvOpt.selected = true;
    $('#reviewPort').appendChild(rvOpt);
  }
  built = true;
}

function syncRowCheckedClasses() {
  document.querySelectorAll('.port-row').forEach((row) => {
    row.classList.toggle('is-checked', selected.has(row.dataset.id));
    const cb = row.querySelector('input[type=checkbox]');
    if (cb) cb.checked = selected.has(row.dataset.id);
  });
}

/* ---------------- 本地即时核算（以后端为准） ---------------- */

function localCalc() {
  if (!snap) return;
  const map = new Map(snap.ports.map((p) => [p.id, p]));
  const total = snap.totals.total_negotiated_w;
  let sel = 0;
  for (const id of selected) {
    const p = map.get(id);
    if (p) sel += p.negotiated_w;
  }
  const after = Math.round((total - sel) * 100) / 100;
  const budget = currentForm().budget_w;

  $('#totalLoad').textContent = `${fmtW(total)} W`;
  $('#selectedLoad').textContent = `${fmtW(sel)} W`;
  $('#afterLoad').textContent = `${fmtW(after)} W`;

  const afterMetric = $('#afterLoad').closest('.metric');
  afterMetric.classList.toggle('is-over', budget > 0 && after > budget + 1e-9);
  afterMetric.classList.toggle('is-ok', budget > 0 && after <= budget);

  const pct = budget > 0 ? Math.max(0, Math.min(100, (after / budget) * 100)) : 0;
  const fill = $('#budgetBarFill');
  fill.style.width = `${pct}%`;
  fill.classList.toggle('is-over', after > budget + 1e-9);
  $('#budgetBarLabel').textContent = budget > 0
    ? `断电后剩余 ${fmtW(after)}W / 预算 ${fmtW(budget)}W · 余量 ${fmtW(budget - after)}W`
    : '请填写剩余电源预算';

  document.querySelectorAll('#budgetChips .chip').forEach((c) => {
    c.classList.toggle('is-active', parseFloat(c.dataset.budget) === budget);
  });
}

/* ---------------- 判定结果 ---------------- */

function renderVerdict(report) {
  const box = $('#verdict');
  lastReport = report;
  if (!report) { box.innerHTML = ''; return; }
  if (report.ok) {
    box.innerHTML = `
      <div class="verdict-box verdict-ok">
        <h4>✅ 方案校验通过</h4>
        <p class="v-summary">${escapeHtml(report.summary)}</p>
        ${report.warnings.length ? `<ul>${report.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : ''}
      </div>`;
  } else {
    box.innerHTML = `
      <div class="verdict-box verdict-err">
        <h4>⛔ 方案被退回 —— 未改动任何供电状态</h4>
        <ul>${report.reasons.map((r) => `<li>${escapeHtml(r)}</li>`).join('')}</ul>
        ${report.warnings.length ? `<ul>${report.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : ''}
      </div>`;
  }
  updateExecuteButton();
}

function renderErrorVerdict(err) {
  const box = $('#verdict');
  let html;
  if (err.status === 400 && err.data?.detail?.report) {
    renderVerdict(err.data.detail.report);
    return;
  }
  if (err.status === 409) {
    html = `<div class="verdict-box verdict-warn"><h4>⏳ 操作被服务端拒绝</h4>
      <p>${escapeHtml(err.data?.detail?.message || '当前演练尚未结束')}</p></div>`;
  } else if (err.status) {
    html = `<div class="verdict-box verdict-err"><h4>❌ 请求失败（HTTP ${err.status}）</h4>
      <p>${escapeHtml(String(err.data?.detail?.message || err.message || '未知错误'))}</p></div>`;
  } else {
    html = `<div class="verdict-box verdict-err"><h4>❌ 无法连接后端服务</h4><p>请确认 FastAPI 已启动（Docker Compose 或 uvicorn）。</p></div>`;
  }
  box.innerHTML = html;
}

/* ---------------- 阶段横幅 ---------------- */

function renderBanner(s) {
  const meta = PHASE_META[s.phase] || PHASE_META.idle;
  $('#bannerIcon').textContent = meta.icon;
  $('#bannerTitle').textContent = meta.title;
  const banner = $('#phaseBanner');
  banner.className = `banner banner-${s.phase === 'idle' ? 'idle' : s.phase}`;

  const run = s.run;
  let text = '';
  let actions = '';

  if (s.phase === 'idle') {
    text = '填写预算、勾选端口后点击“校验方案”。校验通过才可执行断电；页面每 0.5 秒刷新交换机实际供电状态。';
  } else if (s.phase === 'executing' && run) {
    const done = run.off_confirmed.length;
    text = `<span class="spinner"></span>已确认断电 <b>${done}/${run.port_ids.length}</b> 个端口；
      各端口按模拟延迟陆续生效。实际在供负载 <b>${fmtW(s.totals.active_load_w)}W</b>。`;
    actions = '<button type="button" class="btn btn-mini btn-danger banner-btn" data-action="reset">中止并重置</button>';
  } else if (s.phase === 'ready_remove' && run) {
    text = `所选 ${run.port_ids.length} 个端口（${escapeHtml(run.port_ids.join('、'))}）均已确认断电，
      断电负载 ${fmtW(s.totals.off_load_w)}W，当前实际在供 ${fmtW(s.totals.active_load_w)}W ≤ 预算 ${fmtW(run.budget_w)}W。
      <b style="color:#0f6b3a">现在可以拆卸故障电源 PSU1</b>；更换完成后重置演练即可开始下一轮。`;
    actions = '<button type="button" class="btn btn-success banner-btn" data-action="reset">已完成换电 · 重置演练</button>';
  } else if (s.phase === 'rolling_back' && run) {
    const fail = run.failures.map((f) => `${f.port_id}（${f.detail}）`).join('；');
    text = `<b>失败端口：</b>${escapeHtml(fail || '未知')}<br>
      正在恢复全部已断电/晚断端口（已恢复 ${run.restored_ports.length} 个）……回滚完成前重试已锁定。`;
    actions = '<button type="button" class="btn btn-mini btn-danger banner-btn" data-action="reset">强制重置</button>';
  } else if (s.phase === 'restored' && run) {
    text = `回滚已完成：${run.restored_ports.length} 个断电端口全部恢复供电，当前实际在供负载
      <b>${fmtW(s.totals.active_load_w)}W</b>（回到演练前水平）。${run.failure_summary ? `上次失败：${escapeHtml(run.failure_summary)}。` : ''}
      现在可以重试——建议把“故障注入端口”改为“无故障”后再执行。`;
    actions = `
      <button type="button" class="btn btn-primary banner-btn" data-action="retry">以当前参数重新校验并执行</button>
      <button type="button" class="btn btn-ghost banner-btn" data-action="reset">重置演练</button>`;
  }
  $('#bannerText').innerHTML = text;
  $('#bannerActions').innerHTML = actions;
}

/* ---------------- 日志 ---------------- */

const LEVEL_TEXT = { info: 'INFO', success: 'OK', warn: 'WARN', error: 'FAIL' };

function renderLog(logs) {
  const box = $('#logBox');
  const visible = logs.filter((l) => l.id > logClearMark);
  const wasNearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
  box.innerHTML = visible
    .map((e) => `<div class="log-line lv-${e.level}">
      <span class="log-time">${escapeHtml(e.time)}</span>
      <span class="log-level">${LEVEL_TEXT[e.level] || 'LOG'}</span>
      <span class="log-msg">${escapeHtml(e.msg)}</span></div>`)
    .join('');
  if (wasNearBottom) box.scrollTop = box.scrollHeight;
}

/* ---------------- 按钮状态 ---------------- */

function updateExecuteButton() {
  const busy = snap && (snap.phase === 'executing' || snap.phase === 'rolling_back');
  const phaseAllows = !snap || snap.phase === 'idle' || snap.phase === 'restored';
  const match = lastReport && lastReport.ok && approvedSig === signature();
  $('#executeBtn').disabled = !!(busy || !phaseAllows || !match || selected.size === 0);
}

function updateControlsBusy(busy) {
  const selector = '#budgetInput,#delayMin,#delayMax,#restoreDelay,#faultPort,#faultMode,' +
    '.port-row input[type=checkbox],#selectSafeBtn,#clearSelBtn,#budgetChips .chip,.scenario';
  document.querySelectorAll(selector).forEach((el) => { el.disabled = busy; });
  $('#validateBtn').disabled = busy;
}

function renderState(s) {
  snap = s;
  if (!built) buildPortUI(s.ports);

  $('#healthDot').className = 'dot dot-ok';
  $('#healthText').textContent = '服务正常 · 实时刷新';

  const meta = PHASE_META[s.phase] || PHASE_META.idle;
  const badge = $('#phaseBadge');
  badge.textContent = meta.badge[0];
  badge.className = `badge ${meta.badge[1]}`;

  for (const p of s.ports) {
    const row = document.querySelector(`.port-row[data-id="${p.id}"]`);
    if (row) {
      const st = row.querySelector('[data-role="status"]');
      st.textContent = STATUS_META[p.status].label;
      st.className = `p-status ${STATUS_META[p.status].cls}`;
      row.classList.toggle('is-checked', selected.has(p.id));
      row.classList.toggle('is-off', p.status === 'off');
      row.classList.toggle('is-error', p.status === 'error');
    }
    const card = document.querySelector(`.status-card[data-id="${p.id}"]`);
    if (card) {
      card.className = `status-card ${STATUS_META[p.status].cls}${p.critical ? ' is-critical' : ''}`;
      card.querySelector('.sc-state').textContent = STATUS_META[p.status].label;
      card.querySelector('.sc-msg').textContent = p.message;
    }
  }

  const t = s.totals;
  $('#summaryStrip').innerHTML = `
    <span class="summary-pill">交换机 <b>${escapeHtml(s.switch.name)}</b></span>
    <span class="summary-pill">协商总负载 <b>${fmtW(t.total_negotiated_w)}W</b></span>
    <span class="summary-pill">实际在供 <b>${fmtW(t.active_load_w)}W</b></span>
    <span class="summary-pill pill-off">已断电 <b>${t.off_count}</b> 口 / ${fmtW(t.off_load_w)}W</span>
    ${t.busy_count ? `<span class="summary-pill pill-busy">过渡中 <b>${t.busy_count}</b> 口</span>` : ''}
    ${t.error_count ? `<span class="summary-pill pill-err">失败 <b>${t.error_count}</b> 口</span>` : ''}`;

  renderBanner(s);
  renderLog(s.logs);
  renderPowerLedger(s);
  localCalc();

  const busy = s.phase === 'executing' || s.phase === 'rolling_back';
  updateControlsBusy(busy);
  updateExecuteButton();
}

async function refresh() {
  try {
    const s = await fetch('/api/state').then((r) => {
      if (!r.ok) throw new Error(`state HTTP ${r.status}`);
      return r.json();
    });
    renderState(s);
  } catch (_) {
    $('#healthDot').className = 'dot dot-bad';
    $('#healthText').textContent = '连接中断 · 重试中';
  }
}

/* ---------------- 掉线复盘与供电台账 ---------------- */

function fmtDateTime(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  const p2 = (n) => String(n).padStart(2, '0');
  const p3 = (n) => String(n).padStart(3, '0');
  return `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ` +
    `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}.${p3(d.getMilliseconds())}`;
}

function parseTimeInput(raw) {
  const text = String(raw || '').trim();
  if (!text) return NaN;
  if (/^-?\d+(\.\d+)?$/.test(text)) return Number(text); // Unix 秒
  const t = Date.parse(text.replace(' ', 'T'));
  return Number.isFinite(t) ? t / 1000 : NaN;
}

function renderPowerLedger(s) {
  const p = s.power;
  if (!p) return;
  if ($('#powerCapInput').value === '' || document.activeElement !== $('#powerCapInput')) {
    $('#powerCapInput').value = p.cap;
  }
  $('#powerCapMax').textContent = p.cap_max;
  const evicted = p.evicted_port_ids.length ? p.evicted_port_ids.join('、') : '无';
  $('#powerCapMeta').innerHTML = `
    <span>留存 <b>${p.retained}</b> / 额度 ${p.cap} 条</span>
    <span>进程启动后累计记录 <b>${p.total_recorded}</b> 条</span>
    <span>已淘汰 <b class="${p.dropped_total ? 'cap-warn' : ''}">${p.dropped_total}</b> 条</span>
    <span>受淘汰影响端口：${escapeHtml(evicted)}</span>
    <span>服务启动基线：${escapeHtml(fmtDateTime(p.started_at))}</span>`;

  const box = $('#powerEventBox');
  if (!p.events.length) {
    box.innerHTML = '<p class="pe-empty">暂无供电变化（样例设备自服务启动起稳定供电）。执行断电/回滚/重置后这里会按时间顺序列出实际翻转。</p>';
    return;
  }
  box.innerHTML = p.events.map((ev) => `
    <div class="pe-line pe-${ev.state}">
      <span class="pe-seq">#${ev.seq}</span>
      <span class="pe-state">${ev.state === 'off' ? '断电 off' : '复电 on '}</span>
      <span class="pe-port">${escapeHtml(ev.port_id)}</span>
      <span class="pe-time">${escapeHtml(ev.time_full)}</span>
      <span class="pe-src">${escapeHtml(POWER_SOURCE_TEXT[ev.source] || ev.source)}</span>
      <span class="pe-run">轮次 ${escapeHtml(ev.run_id || '—')}</span>
    </div>`).join('');
}

function renderReviewResult(r) {
  const box = $('#reviewResult');
  if (!r) { box.innerHTML = ''; return; }
  const t = r.totals;
  const rows = r.segments.map((seg) => {
    const meta = REVIEW_META[seg.category] || REVIEW_META.no_evidence;
    return `
      <tr class="rv-row ${meta.cls}">
        <td><span class="rv-dot">${meta.dot}</span> ${meta.label}</td>
        <td class="rv-kind">${escapeHtml(REVIEW_KIND_TEXT[seg.kind] || seg.kind)}</td>
        <td class="mono">${escapeHtml(seg.start)}<br>~ ${escapeHtml(seg.end)}</td>
        <td class="mono rv-dur">${fmtW(seg.duration_s)}s</td>
        <td class="rv-reason">${escapeHtml(seg.reason)}</td>
      </tr>`;
  }).join('');
  const warnHtml = r.warnings.length
    ? `<ul class="rv-warnings">${r.warnings.map((w) => `<li>${escapeHtml(w)}</li>`).join('')}</ul>` : '';
  box.innerHTML = `
    <div class="rv-head">
      <h4>复盘结果 · ${escapeHtml(r.port_id)}（${escapeHtml(r.port_name)}）</h4>
      <div class="rv-totals">
        <span class="rv-pill rv-cut">断电/启动等待 <b>${fmtW(t.power_off_s)}s</b></span>
        <span class="rv-pill rv-on">稳定供电仍离线 <b>${fmtW(t.powered_on_s)}s</b></span>
        <span class="rv-pill rv-noev">缺证 <b>${fmtW(t.no_evidence_s)}s</b></span>
        <span class="rv-pill">窗口合计 <b>${fmtW(t.window_s)}s</b></span>
      </div>
    </div>
    <table class="rv-table">
      <thead><tr><th>分类</th><th>子类</th><th>区间</th><th>时长</th><th>判定依据</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    ${warnHtml}
    <p class="rv-suggestion"><b>值班建议：</b>${escapeHtml(r.suggestion)}</p>
    <details class="rv-detail">
      <summary>查看判定所用的该端口留存变化与启动宽限区间</summary>
      <div class="rv-raw">
        <p><b>留存变化（${r.power.retained_port_events.length} 条）：</b></p>
        ${r.power.retained_port_events.length ? r.power.retained_port_events.map((ev) =>
          `<div class="pe-line pe-${ev.state}"><span class="pe-seq">#${ev.seq}</span>` +
          `<span class="pe-state">${ev.state === 'off' ? '断电' : '复电'}</span>` +
          `<span class="pe-time">${escapeHtml(ev.time_full)}</span>` +
          `<span class="pe-src">${escapeHtml(POWER_SOURCE_TEXT[ev.source] || ev.source)}</span></div>`).join('')
          : '<p class="pe-empty">无留存变化。</p>'}
        <p><b>启动宽限区间（${r.power.boot_waits.length} 段，宽限 ${fmtW(r.grace_s)}s）：</b></p>
        ${r.power.boot_waits.length ? r.power.boot_waits.map((w) =>
          `<div class="pe-line rv-wait"><span class="pe-time mono">${escapeHtml(w.start)} ~ ${escapeHtml(w.end)}</span></div>`).join('')
          : '<p class="pe-empty">无（窗口依据内没有确认复电）。</p>'}
      </div>
    </details>`;
}

function renderReviewError(err) {
  const box = $('#reviewResult');
  const msg = err.data?.detail?.message || err.message || '复盘请求失败';
  box.innerHTML = `<div class="verdict-box verdict-err"><h4>❌ 复盘参数有误</h4><p>${escapeHtml(msg)}</p></div>`;
}

async function runReview() {
  const startTs = parseTimeInput($('#reviewStart').value);
  const endTs = parseTimeInput($('#reviewEnd').value);
  const grace = parseFloat($('#reviewGrace').value);
  const btn = $('#reviewRunBtn');
  if (!Number.isFinite(startTs) || !Number.isFinite(endTs)) {
    $('#reviewResult').innerHTML = '<div class="verdict-box verdict-err"><h4>❌ 时刻无法解析</h4><p>请填写 “YYYY-MM-DD HH:MM:SS” 或 Unix 秒时间戳。</p></div>';
    return;
  }
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '复盘中…';
  try {
    const r = await postJSON('/api/offline-review', {
      port_id: $('#reviewPort').value,
      alarm_start: startTs,
      alarm_end: endTs,
      grace_s: Number.isFinite(grace) ? grace : 0,
    });
    // 回填为标准时间字符串，便于值班员核对
    $('#reviewStart').value = r.alarm_start;
    $('#reviewEnd').value = r.alarm_end;
    renderReviewResult(r);
  } catch (err) {
    renderReviewError(err);
  } finally {
    btn.textContent = old;
    btn.disabled = false;
  }
}

async function applyPowerCap() {
  const cap = parseInt($('#powerCapInput').value, 10);
  if (!Number.isFinite(cap)) return;
  try {
    await postJSON('/api/power/cap', { cap });
    await refresh();
  } catch (err) {
    renderReviewError(err);
  }
}

function fillQuickReview(kind) {
  if (!snap) return;
  const pid = $('#reviewPort').value;
  const portEvents = (snap.power?.events || []).filter((ev) => ev.port_id === pid);
  const now = snap.server_time;
  if (kind === 'now5' || kind === 'now30') {
    const mins = kind === 'now5' ? 5 : 30;
    $('#reviewStart').value = fmtDateTime(now - mins * 60);
    $('#reviewEnd').value = fmtDateTime(now);
    return;
  }
  // recent：取该端口最近一次 off 到其后首个 on（没有 on 就到当前时间）
  const lastOff = [...portEvents].reverse().find((ev) => ev.state === 'off');
  if (!lastOff) {
    $('#reviewResult').innerHTML = '<div class="verdict-box verdict-warn"><h4>⏳ 该端口暂无断电记录</h4><p>可先执行一次断电演练，或改用“结束=现在”的时间窗口。</p></div>';
    return;
  }
  const restore = portEvents.find((ev) => ev.state === 'on' && ev.ts > lastOff.ts);
  $('#reviewStart').value = fmtDateTime(lastOff.ts);
  $('#reviewEnd').value = fmtDateTime(restore ? restore.ts : now);
}

/* ---------------- 动作 ---------------- */

async function doValidate({ autoExecute = false } = {}) {
  const f = currentForm();
  if (!f.budget_w || f.budget_w <= 0) {
    $('#verdict').innerHTML = '<div class="verdict-box verdict-err"><h4>❌ 请先填写有效的功率预算</h4></div>';
    return false;
  }
  const btn = $('#validateBtn');
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '校验中…';
  try {
    const report = await postJSON('/api/plan/validate', {
      budget_w: f.budget_w,
      port_ids: f.port_ids,
    });
    renderVerdict(report);
    approvedSig = report.ok ? signature() : null;
    updateExecuteButton();
    if (autoExecute && report.ok) return await doExecute();
    return report.ok;
  } catch (err) {
    renderErrorVerdict(err);
    return false;
  } finally {
    btn.textContent = oldText;
    btn.disabled = false;
    updateExecuteButton();
  }
}

async function doExecute() {
  const f = currentForm();
  const btn = $('#executeBtn');
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = '已下发…';
  try {
    await postJSON('/api/execute', f);
    approvedSig = signature();
    await refresh();
    return true;
  } catch (err) {
    renderErrorVerdict(err);
    await refresh();
    return false;
  } finally {
    btn.textContent = oldText;
    updateExecuteButton();
  }
}

async function doReset() {
  const btn = $('#resetBtn');
  btn.disabled = true;
  try {
    await postJSON('/api/reset', {});
    lastReport = null;
    approvedSig = null;
    $('#verdict').innerHTML = '';
    logClearMark = 0;
    await refresh();
  } catch (err) {
    renderErrorVerdict(err);
  } finally {
    btn.disabled = false;
    updateExecuteButton();
  }
}

function applyScenario(name) {
  const sc = SCENARIOS[name];
  if (!sc) return;
  $('#budgetInput').value = sc.budget;
  selected.clear();
  sc.ids.forEach((id) => selected.add(id));
  if (sc.dmin != null) $('#delayMin').value = sc.dmin;
  if (sc.dmax != null) $('#delayMax').value = sc.dmax;
  if (sc.rd != null) $('#restoreDelay').value = sc.rd;
  $('#faultPort').value = sc.fault || '';
  $('#faultMode').value = sc.mode || 'timeout';
  syncRowCheckedClasses();
  localCalc();
  lastReport = null;
  approvedSig = null;
  $('#verdict').innerHTML = '';
  doValidate({ autoExecute: !!sc.run });
}

/* ---------------- 事件绑定 ---------------- */

$('#validateBtn').addEventListener('click', () => doValidate());
$('#executeBtn').addEventListener('click', () => doExecute());
$('#resetBtn').addEventListener('click', doReset);

$('#budgetInput').addEventListener('input', () => {
  invalidateApproval();
  localCalc();
});
['delayMin', 'delayMax', 'restoreDelay', 'faultPort', 'faultMode'].forEach((id) => {
  $('#' + id).addEventListener('change', () => {
    invalidateApproval();
  });
});

$('#budgetChips').addEventListener('click', (e) => {
  const chip = e.target.closest('.chip');
  if (!chip) return;
  $('#budgetInput').value = chip.dataset.budget;
  invalidateApproval();
  localCalc();
});

$('#selectSafeBtn').addEventListener('click', () => {
  selected.clear();
  selected.add('Gi1/0/3');
  selected.add('Gi1/0/5');
  syncRowCheckedClasses();
  lastReport = null;
  $('#verdict').innerHTML = '';
  invalidateApproval();
  localCalc();
});

$('#clearSelBtn').addEventListener('click', () => {
  selected.clear();
  syncRowCheckedClasses();
  lastReport = null;
  $('#verdict').innerHTML = '';
  invalidateApproval();
  localCalc();
});

document.querySelectorAll('.scenario').forEach((btn) => {
  btn.addEventListener('click', () => applyScenario(btn.dataset.scenario));
});

$('#phaseBanner').addEventListener('click', (e) => {
  const btn = e.target.closest('[data-action]');
  if (!btn) return;
  if (btn.dataset.action === 'reset') doReset();
  if (btn.dataset.action === 'retry') doValidate({ autoExecute: true });
});

$('#logClearBtn').addEventListener('click', () => {
  logClearMark = snap ? Math.max(...snap.logs.map((l) => l.id)) : 0;
  $('#logBox').innerHTML = '';
});

/* 掉线复盘控件 */
$('#reviewRunBtn').addEventListener('click', runReview);
$('#powerCapBtn').addEventListener('click', applyPowerCap);
$('#powerCapInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') applyPowerCap();
});
$('#reviewChips').addEventListener('click', (e) => {
  const chip = e.target.closest('.chip');
  if (chip) fillQuickReview(chip.dataset.rq);
});
$('#reviewPort').addEventListener('change', () => { $('#reviewResult').innerHTML = ''; });

/* ---------------- 启动轮询 ---------------- */
refresh();
setInterval(refresh, 500);
