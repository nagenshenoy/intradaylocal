(() => {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const TAB_DEFS = window.TAB_DEFS;
  const ACTIONS = window.ACTION_TYPES;
  const TAB_KEYS = ['1m', '5m', '60m'];

  const S = {
    tab: '5m',
    dateA: null,
    dateB: null,
    query: null,
    rows: [],
    sortKey: null,
    sortDir: 'desc',
    collapsed: { '1m': new Set(), '5m': new Set(), '60m': new Set() },
    dates: new Map(),
    calA: null,
    calB: null,
    counts: {},
    totalFiltered: 0,
    renderTarget: 0,
    kind: 'breakout',
  };

  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const f2 = (v) => (v === null || v === undefined || Number.isNaN(v)) ? '' : Number(v).toFixed(2);
  const relVolClass = (v) => (!v || v <= 0) ? '' : (v >= 1 ? 'positive' : 'negative');
  const pad2 = (n) => String(n).padStart(2, '0');
  const ymd = (y, m, d) => `${y}-${pad2(m + 1)}-${pad2(d)}`;

  let toastTimer;
  function toast(msg, kind = '') {
    const t = $('#toast');
    t.textContent = msg;
    t.className = `show ${kind}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = ''; }, 4000);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, opts);
    let data = {};
    try { data = await res.json(); } catch (_) {}
    if (!res.ok || data.ok === false) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  function applyTheme(light) {
    document.body.classList.toggle('light', light);
    $('#theme-icon').textContent = light ? '☀️' : '🌙';
    $('#theme-label').textContent = light ? 'Light' : 'Dark';
  }
  try { applyTheme(localStorage.getItem('theme') === 'light'); } catch (_) { applyTheme(false); }
  $('#theme-btn').addEventListener('click', () => {
    const light = !document.body.classList.contains('light');
    applyTheme(light);
    try { localStorage.setItem('theme', light ? 'light' : 'dark'); } catch (_) {}
  });

  function selectedActions() { return $$('.act-check').filter(c => c.checked).map(c => c.value); }
  function updateActionSummary() {
    const n = selectedActions().length;
    $('#action-summary').textContent = n === ACTIONS.length ? 'All selected' : `${n} of ${ACTIONS.length} selected`;
  }

  function filterQuery() {
    const p = new URLSearchParams();
    p.set('symbol', $('#f-symbol').value);
    p.set('band', $('#f-band').value);
    p.set('change_op', $('#f-change-op').value);
    p.set('change_val', $('#f-change-val').value);
    p.set('rsi_op', $('#f-rsi-op').value);
    p.set('rsi_val', $('#f-rsi-val').value);
    p.set('relvol_op', $('#f-relvol-op').value);
    p.set('relvol_val', $('#f-relvol-val').value);
    p.set('scan_from', $('#f-from').value);
    p.set('scan_to', $('#f-to').value);
    p.set('level', $('#f-level').value);
    p.set('openlow', $('#f-openlow').value);
    p.set('action_types', selectedActions().join(','));
    return p.toString();
  }

  let appliedQuery = null;
  function applyFilters() {
    appliedQuery = filterQuery();
    S.renderTarget = 0;
    saveSection('queries_filters', readFilters);
    return S.query ? loadResults() : Promise.resolve();
  }

  function resetFilters() {
    $('#f-symbol').value = '';
    $('#f-band').value = 'All';
    $('#f-change-op').value = 'none';
    $('#f-change-val').value = '0';
    $('#f-rsi-op').value = 'none';
    $('#f-rsi-val').value = '50';
    $('#f-relvol-op').value = 'none';
    $('#f-relvol-val').value = '1';
    $('#f-from').value = '';
    $('#f-to').value = '';
    $('#f-level').value = 'All';
    $('#f-openlow').value = 'All';
    $$('.act-check').forEach(c => { c.checked = true; });
    updateActionSummary();
    updateSummaries();
    applyFilters();
  }

  const COL_DEFS = {
    'Scan#': { label: 'Scan#', num: true },
    'Date': { label: 'Date' },
    'Time': { label: 'Time' },
    'Symbol': { label: 'Symbol' },
    'LTP': { label: 'LTP', num: true },
    'Change%': { label: 'Change%', num: true },
    'RSI(14)': { label: 'RSI', num: true },
    'Band Status': { label: 'Band' },
    'ActionType': { label: 'Action' },
    'RelVol': { label: 'Rel Vol', num: true },
    'PrevDayHigh': { label: 'Prev Day High', num: true },
    'PrevWeekHigh': { label: 'Prev Week High', num: true },
    'Level': { label: 'Level' },
    'OpenLow': { label: 'OpenLow' },
    'EMA5High': { label: 'EMA5 High', num: true },
    'SetupHeadroom': { label: 'Headroom %', num: true },
  };
  const VIEW_COLS = {
    breakout: ['Scan#', 'Date', 'Time', 'Symbol', 'LTP', 'Change%', 'RSI(14)', 'Band Status', 'ActionType', 'RelVol', 'PrevDayHigh', 'PrevWeekHigh', 'Level', 'OpenLow'],
    setup: ['Scan#', 'Date', 'Time', 'Symbol', 'LTP', 'Change%', 'RSI(14)', 'Band Status', 'ActionType', 'RelVol', 'PrevDayHigh', 'PrevWeekHigh', 'EMA5High', 'SetupHeadroom', 'OpenLow'],
  };
  const currentCols = () => VIEW_COLS[S.kind].map(k => ({ key: k, ...COL_DEFS[k] }));

  function sortValue(row, key) {
    if (key === 'ActionType') {
      const a = row.ActionType || '';
      return a === 'New Signal' ? 0 : parseInt(a.replace(/\D/g, ''), 10) || 0;
    }
    const v = row[key];
    if (key === 'OpenLow') return row.OpenLow ? 1 : 0;
    if (key === 'Level') return { 'PDH+PWH': 3, 'PDH': 2, 'PWH': 1 }[v] || 0;
    return v === null || v === undefined ? -Infinity : v;
  }

  function renderHead() {
    $('#thead-row').innerHTML = currentCols().map(c => {
      const sorted = S.sortKey === c.key;
      const arrow = sorted ? (S.sortDir === 'asc' ? '↑' : '↓') : '↕';
      return `<th data-key="${esc(c.key)}" class="${c.num ? 'num ' : ''}${sorted ? 'sorted' : ''}">${esc(c.label)}<span class="sort-arrow">${arrow}</span></th>`;
    }).join('');
  }

  function highCell(h, ltp, what, anim) {
    if (h === null || h === undefined) return '<td class="num dim">–</td>';
    if (!(S.kind === 'breakout' && h > ltp)) return `<td class="num">${f2(h)}</td>`;
    return `<td class="num"><span class="pdh-blink${anim ? '' : ' still'}" title="The ${what} is above LTP">${f2(h)}</span></td>`;
  }

  function levelCell(r, anim) {
    const lv = r.Level;
    if (!lv) return '<td class="dim">–</td>';
    const fresh = lv === 'PDH+PWH' && r.LevelNew;
    return `<td><span class="lvl-tag${lv === 'PDH+PWH' ? ' lvl-both' : ''}${fresh ? ' lvl-new' : ''}${fresh && !anim ? ' still' : ''}">${esc(lv)}</span></td>`;
  }

  function actionPill(a, anim) {
    if (a === 'New Signal') return `<span class="tag-pill fresh${anim ? '' : ' still'}">NEW</span>`;
    return `<span class="tag-pill cont">${esc(a)}</span>`;
  }

  const CELLS = {
    'Scan#': r => `<td class="num muted">${r['Scan#']}</td>`,
    'Date': r => `<td class="muted">${esc(r.Date)}</td>`,
    'Time': r => `<td class="muted">${esc(r.Time)}</td>`,
    'Symbol': (r, x) => `<td><a class="sym-link" href="${esc(x.url)}" target="_blank" rel="noopener">${esc(r.Symbol)}</a></td>`,
    'LTP': r => `<td class="num">${f2(r.LTP)}</td>`,
    'Change%': r => { const c = r['Change%']; return `<td class="num ${c >= 0 ? 'positive' : 'negative'}">${c >= 0 ? '+' : ''}${f2(c)}%</td>`; },
    'RSI(14)': r => `<td class="num">${f2(r['RSI(14)'])}</td>`,
    'Band Status': r => {
      const b = r['Band Status'];
      return `<td><span class="badge ${b === 'Above Band' ? 'above' : b === 'Setup' ? 'setup' : 'below'}">${esc(b)}</span></td>`;
    },
    'ActionType': (r, x) => `<td>${actionPill(r.ActionType, x.anim)}</td>`,
    'RelVol': r => `<td class="num ${relVolClass(r.RelVol)}">${r.RelVol > 0 ? f2(r.RelVol) + '×' : '<span class="dim">–</span>'}</td>`,
    'PrevDayHigh': (r, x) => highCell(r.PrevDayHigh, r.LTP, "previous day's high", x.anim),
    'PrevWeekHigh': (r, x) => highCell(r.PrevWeekHigh, r.LTP, "previous week's high", x.anim),
    'Level': (r, x) => levelCell(r, x.anim),
    'OpenLow': r => r.OpenLow ? '<td><span class="ol-tag">OpenLow</span></td>' : '<td class="dim">–</td>',
    'EMA5High': r => `<td class="num">${r.EMA5High == null ? '<span class="dim">–</span>' : f2(r.EMA5High)}</td>`,
    'SetupHeadroom': r => `<td class="num warn-text">${r.SetupHeadroom == null ? '–' : '+' + f2(r.SetupHeadroom) + '%'}</td>`,
  };

  function rowHtml(r, anim) {
    const band = r['Band Status'];
    const tv = TAB_DEFS[S.tab].tv_interval;
    const url = `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(String(r.Symbol).replace('.NS', ''))}&interval=${tv}`;
    const cls = band === 'Above Band' ? 'row-positive' : band === 'Setup' ? 'row-setup' : 'row-negative';
    return `<tr data-id="${r.id}" class="${cls}">${VIEW_COLS[S.kind].map(k => CELLS[k](r, { url, anim })).join('')}</tr>`;
  }

  function groupByScan(rows) {
    const map = new Map();
    rows.forEach(r => {
      const k = r['Scan#'];
      if (!map.has(k)) map.set(k, []);
      map.get(k).push(r);
    });
    return [...map.entries()].sort((a, b) => b[0] - a[0]);
  }

  function groupHeaderHtml(scanNo, groupRows) {
    const above = groupRows.filter(r => r['Band Status'] === 'Above Band').length;
    const below = groupRows.filter(r => r['Band Status'] === 'Below Band').length;
    const collapsed = S.collapsed[S.tab].has(scanNo);
    const time = groupRows[0] ? `${esc(groupRows[0].Date)} ${esc(groupRows[0].Time)}` : '';
    const counts = S.kind === 'setup'
      ? `<span class="warn-text">${groupRows.length} setup${groupRows.length === 1 ? '' : 's'}</span>`
      : `<span class="positive">${above} above</span> · <span class="negative">${below} below</span>`;
    return `<tr class="scan-group-row${collapsed ? ' collapsed' : ''}" data-scan="${scanNo}">
      <td colspan="${VIEW_COLS[S.kind].length}">
        <span class="chev">▾</span> Scan #${scanNo}<span class="grp-time">${time} · ${groupRows.length} signal${groupRows.length === 1 ? '' : 's'}</span>
        <span class="grp-counts">${counts}</span>
      </td>
    </tr>`;
  }

  const CHUNK = 100, ANIM_ROWS = 60;
  let items = [], shownItems = 0, animLeft = 0, moreObserver = null;

  function buildItems() {
    let rows = S.rows.slice();
    if (S.sortKey) {
      const dir = S.sortDir === 'asc' ? 1 : -1;
      rows.sort((a, b) => {
        const va = sortValue(a, S.sortKey), vb = sortValue(b, S.sortKey);
        if (va < vb) return -1 * dir;
        if (va > vb) return 1 * dir;
        return b.id - a.id;
      });
    }
    const collapsedSet = S.collapsed[S.tab];
    const out = [];
    for (const [scanNo, groupRows] of groupByScan(rows)) {
      out.push({ scanNo, groupRows });
      if (!collapsedSet.has(scanNo)) for (const r of groupRows) out.push({ r });
    }
    return { rows, out };
  }

  const itemHtml = (it) => it.r ? rowHtml(it.r, animLeft-- > 0) : groupHeaderHtml(it.scanNo, it.groupRows);

  function moreRowHtml() {
    let left = 0;
    for (let i = shownItems; i < items.length; i++) if (items[i].r) left++;
    return `<tr class="more-row"><td colspan="${VIEW_COLS[S.kind].length}">${left} more row${left === 1 ? '' : 's'} · scroll down or click to load more</td></tr>`;
  }

  function observeMore() {
    if (moreObserver) { moreObserver.disconnect(); moreObserver = null; }
    const m = $('#tbody .more-row');
    if (m && 'IntersectionObserver' in window) {
      moreObserver = new IntersectionObserver(es => { if (es.some(e => e.isIntersecting)) appendChunk(); }, { rootMargin: '800px' });
      moreObserver.observe(m);
    }
  }

  function appendChunk() {
    const tb = $('#tbody');
    tb.querySelector('.more-row')?.remove();
    const next = items.slice(shownItems, shownItems + CHUNK);
    shownItems += next.length;
    S.renderTarget = shownItems;
    tb.insertAdjacentHTML('beforeend', next.map(itemHtml).join('') + (shownItems < items.length ? moreRowHtml() : ''));
    observeMore();
  }

  function renderRows() {
    const { rows, out } = buildItems();
    items = out;
    animLeft = ANIM_ROWS;
    const first = items.slice(0, Math.max(CHUNK, S.renderTarget || 0));
    shownItems = first.length;
    $('#tbody').innerHTML = first.map(itemHtml).join('') + (shownItems < items.length ? moreRowHtml() : '');
    observeMore();
    $('#empty').style.display = rows.length ? 'none' : 'block';
    $('#results-table').style.display = rows.length ? '' : 'none';
    renderHead();
  }

  function setEmptyMessage(msg) { $('#empty').textContent = msg; }

  function renderKpis(d) {
    $('#kpi-date').textContent = S.query ? S.query.dateB : (S.dateB || '–');
    $('#kpi-tabname').textContent = `${TAB_DEFS[S.tab].name} tab`;
    $('#kpi-symbols').textContent = d ? d.matching_symbols : 0;
    $('#kpi-wina').textContent = d ? `${d.window_a_symbols} in Window A` : '0 in Window A';
    $('#kpi-total').textContent = d ? d.total_all : 0;
    $('#kpi-above').textContent = d ? d.above : 0;
    $('#kpi-below').textContent = d ? d.below : 0;
    $('#kpi-both').textContent = d ? d.both : 0;
    $('#kpi-setups').textContent = d ? d.setups : 0;
  }

  const titleText = () => `${TAB_DEFS[S.tab].name} ${S.kind === 'setup' ? 'setups' : 'results'}`;
  function renderTabCounts(counts) {
    for (const k of TAB_KEYS) $(`#cnt-${k}`).textContent = (counts && counts[k]) || 0;
  }

  function renderScanSelect(scans) {
    const ex = $('#exp-scanno');
    const keepEx = ex.value;
    ex.innerHTML = scans.length ? scans.map(s =>
      `<option value="${s.scan_no}">Scan #${s.scan_no} · ${esc(s.time)} · ${s.count} signal${s.count === 1 ? '' : 's'}</option>`).join('')
      : '<option value="">No scans yet</option>';
    ex.disabled = !scans.length;
    if (scans.some(s => String(s.scan_no) === keepEx)) ex.value = keepEx;
    updateSummaries();
  }

  function buildQueryParams(q) {
    const p = new URLSearchParams();
    p.set('query_type', q.queryType);
    p.set('op_a', q.opA);
    p.set('val_a', q.valA);
    p.set('date_a', q.dateA);
    p.set('time_a_from', q.timeAFrom);
    p.set('time_a_to', q.timeATo);
    p.set('op_b', q.opB);
    p.set('val_b', q.valB);
    p.set('date_b', q.dateB);
    p.set('time_b_from', q.timeBFrom);
    p.set('time_b_to', q.timeBTo);
    return p;
  }

  let loading = null, loadAgain = false;
  async function loadResults() {
    if (!S.query) return false;
    if (loading) { loadAgain = true; return loading; }
    loading = (async () => {
      try {
        let ok;
        do { loadAgain = false; ok = await fetchAndRender(); } while (loadAgain && S.query);
        return ok;
      } finally { loading = null; }
    })();
    return loading;
  }

  async function fetchAndRender() {
    if (!S.query) return false;
    if (appliedQuery === null) appliedQuery = filterQuery();
    const p = buildQueryParams(S.query);
    new URLSearchParams(appliedQuery).forEach((v, k) => p.set(k, v));
    p.set('tab', S.tab);
    p.set('kind', S.kind);
    p.set('row_order', S.query.order);
    p.set('row_limit', S.query.limit);
    try {
      const d = await api(`/api/queries/results?${p}`);
      S.rows = d.rows;
      S.counts = d.counts || {};
      S.totalFiltered = d.total_filtered;
      renderKpis(d);
      renderTabCounts(d.counts);
      renderScanSelect(d.scans || []);
      $('#table-title').textContent = titleText();
      $('#table-count').textContent = `${d.total_filtered} of ${d.total_all} signals`;
      if (!d.total_all) {
        setEmptyMessage(`No ${TAB_DEFS[S.tab].name} ${S.kind === 'setup' ? 'setups' : 'signals'} matched Window A (${S.query.dateA}) and Window B (${S.query.dateB}).`);
      } else if (!d.total_filtered) {
        setEmptyMessage('No query results match the current filters.');
      }
      renderRows();
      document.getElementById('trunc')?.remove();
      if (d.total_filtered > d.rows.length) {
        const n = document.createElement('div');
        n.id = 'trunc'; n.className = 'trunc-note';
        n.textContent = `Showing the ${d.row_order} ${d.rows.length} of ${d.total_filtered} matching rows. Change "Matching rows" or "Matching row number" in Query builder, or narrow the filters.`;
        $('.data-table-scroll').appendChild(n);
      }
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  async function runQuery() {
    if (!S.dateA || !S.dateB) { toast('Please select both Window A Date and Window B Date.', 'error'); return; }
    const valA = $('#qa-val').value.trim(), valB = $('#qb-val').value.trim();
    if (valA === '' || !Number.isFinite(Number(valA)) || valB === '' || !Number.isFinite(Number(valB))) {
      toast('Please enter valid Change % numbers for both windows.', 'error');
      return;
    }
    const timeAFrom = $('#qa-from').value, timeATo = $('#qa-to').value;
    const timeBFrom = $('#qb-from').value, timeBTo = $('#qb-to').value;
    if (!timeAFrom || !timeATo || !timeBFrom || !timeBTo) { toast('Please enter valid From and To times.', 'error'); return; }
    if (timeAFrom > timeATo || timeBFrom > timeBTo) { toast('From time cannot be later than To time.', 'error'); return; }
    const limit = Number($('#row-limit').value);
    if (!Number.isInteger(limit) || limit < 1) { toast('Matching row number must be a whole number of 1 or more.', 'error'); return; }

    S.query = {
      queryType: $('#q-type').value,
      opA: $('#qa-op').value, valA, dateA: S.dateA, timeAFrom, timeATo,
      opB: $('#qb-op').value, valB, dateB: S.dateB, timeBFrom, timeBTo,
      order: $('#row-order').value, limit: Math.min(limit, 20000),
    };
    $('#row-limit').value = S.query.limit;
    S.collapsed[S.tab].clear();
    S.renderTarget = 0;
    appliedQuery = filterQuery();
    await loadResults();
    updateSummaries();
  }

  function clearQuery() {
    S.query = null; S.dateA = null; S.dateB = null; S.rows = []; S.counts = {}; S.totalFiltered = 0;
    $('#date-a-summary').textContent = 'Select date…';
    $('#date-b-summary').textContent = 'Select date…';
    $('#qa-op').value = '>'; $('#qa-val').value = '3'; $('#qa-from').value = '09:16'; $('#qa-to').value = '09:30';
    $('#qb-op').value = '>'; $('#qb-val').value = '3'; $('#qb-from').value = '09:16'; $('#qb-to').value = '09:30';
    $('#row-order').value = 'oldest'; $('#row-limit').value = '1000';
    renderScanSelect([]); renderTabCounts(null); renderKpis(null);
    $('#table-title').textContent = titleText();
    $('#table-count').textContent = '0 rows';
    setEmptyMessage('Set Window A and Window B parameters above (days with saved signals are marked in the calendars), then click Run query.');
    document.getElementById('trunc')?.remove();
    renderRows(); renderCalendar('a'); renderCalendar('b'); updateSummaries();
    toast('Query cleared (saved data is not deleted)', 'ok');
  }

  function setTab(key) {
    S.tab = key;
    $$('.pill-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === key));
  }

  async function switchTab(key) {
    if (key === S.tab) return;
    setTab(key); S.sortKey = null; S.renderTarget = 0;
    if (S.query) await loadResults();
    else { renderKpis(null); $('#table-title').textContent = titleText(); }
    updateSummaries();
  }

  async function switchKind(kind) {
    if (kind === S.kind) return;
    S.kind = kind; S.sortKey = null; S.renderTarget = 0;
    $$('.view-tab').forEach(b => b.classList.toggle('active', b.dataset.kind === kind));
    renderHead();
    if (S.query) await loadResults();
    else $('#table-title').textContent = titleText();
  }

  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
  const DOW = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'];
  $('#cal-a-dow').innerHTML = DOW.map(d => `<div class="cal-dow">${d}</div>`).join('');
  $('#cal-b-dow').innerHTML = DOW.map(d => `<div class="cal-dow">${d}</div>`).join('');

  function renderCalendar(which) {
    const calKey = which === 'a' ? 'calA' : 'calB';
    const selDate = which === 'a' ? S.dateA : S.dateB;
    if (!S[calKey]) {
      const latest = [...S.dates.keys()].sort().pop();
      const base = selDate || latest;
      if (base) { const [y, m] = base.split('-').map(Number); S[calKey] = { year: y, month: m - 1 }; }
      else { const now = new Date(); S[calKey] = { year: now.getFullYear(), month: now.getMonth() }; }
    }
    const { year, month } = S[calKey];
    $(`#cal-${which}-title`).textContent = `${MONTHS[month]} ${year}`;
    const lead = (new Date(year, month, 1).getDay() + 6) % 7;
    const days = new Date(year, month + 1, 0).getDate();
    const now = new Date();
    const today = ymd(now.getFullYear(), now.getMonth(), now.getDate());
    let html = '';
    for (let i = 0; i < lead; i++) html += '<button type="button" class="cal-day blank" tabindex="-1" aria-hidden="true"></button>';
    for (let d = 1; d <= days; d++) {
      const key = ymd(year, month, d);
      const info = S.dates.get(key);
      const cls = ['cal-day', info && 'has-data', key === selDate && 'selected', key === today && 'today'].filter(Boolean).join(' ');
      const tip = info ? TAB_KEYS.filter(k => info.counts[k]).map(k => `${k}: ${info.counts[k]}`).join(' · ') : 'no saved data';
      html += `<button type="button" class="${cls}" data-date="${key}" title="${esc(tip)}">${d}</button>`;
    }
    $(`#cal-${which}-days`).innerHTML = html;
  }

  async function loadDates() {
    try {
      const d = await api('/api/queries/dates');
      S.dates = new Map(d.dates.map(x => [x.date, x]));
    } catch (e) { toast(e.message, 'error'); }
    renderCalendar('a'); renderCalendar('b');
  }

  function shiftMonth(which, delta) {
    const calKey = which === 'a' ? 'calA' : 'calB';
    const cur = S[calKey] || { year: new Date().getFullYear(), month: new Date().getMonth() };
    const m = cur.month + delta;
    S[calKey] = { year: cur.year + Math.floor(m / 12), month: ((m % 12) + 12) % 12 };
    renderCalendar(which);
  }

  function selectDate(which, date) {
    if (which === 'a') { S.dateA = date; $('#date-a-summary').textContent = date; $('#date-a-dd').open = false; }
    else { S.dateB = date; $('#date-b-summary').textContent = date; $('#date-b-dd').open = false; }
    renderCalendar(which); updateSummaries();
  }

  function updateSummaries() {
    const aTxt = S.dateA ? `${$('#qa-op').value}${$('#qa-val').value}% on ${S.dateA} (${$('#qa-from').value}-${$('#qa-to').value})` : 'Window A unset';
    const bTxt = S.dateB ? `${$('#qb-op').value}${$('#qb-val').value}% on ${S.dateB} (${$('#qb-from').value}-${$('#qb-to').value})` : 'Window B unset';
    $('#query-summary').textContent = `${aTxt} → ${bTxt} · ${TAB_DEFS[S.tab].name}`;

    const active = [
      $('#f-symbol').value.trim() !== '', $('#f-band').value !== 'All', $('#f-change-op').value !== 'none',
      $('#f-rsi-op').value !== 'none', $('#f-relvol-op').value !== 'none',
      $('#f-from').value !== '' || $('#f-to').value !== '', $('#f-level').value !== 'All', $('#f-openlow').value !== 'All',
      selectedActions().length !== ACTIONS.length && selectedActions().length !== 0,
    ].filter(Boolean).length;
    const scopeTxt = { filtered: 'filtered results', all: 'all query results', scan: $('#exp-scanno').value ? `scan #${$('#exp-scanno').value}` : 'no scan selected' }[$('#exp-scope').value];
    const fmtTxt = { ns: '.NS suffix', plain: 'plain symbol', nse: 'NSE: prefix' }[$('#exp-format').value];
    $('#export-summary').textContent = `${scopeTxt} · ${fmtTxt}`;
    $('#filters-summary').textContent = active ? `${active} filter${active === 1 ? '' : 's'} active` : 'no filters active';
  }

  function openModal(row) {
    const above = row['Band Status'] === 'Above Band';
    const tv = TAB_DEFS[S.tab].tv_interval;
    $('#m-symbol').textContent = row.Symbol;
    $('#m-sub').textContent = `${TAB_DEFS[S.tab].name} · scan #${row['Scan#']} at ${row.Date} ${row.Time} · ${row.ActionType}`;
    $('#m-price').textContent = f2(row.LTP);
    const chg = row['Change%'];
    $('#m-change').innerHTML = `<span class="badge ${above ? 'above' : row['Band Status'] === 'Setup' ? 'setup' : 'below'}">${esc(row['Band Status'])}</span> <span class="${chg >= 0 ? 'positive' : 'negative'}">${chg >= 0 ? '+' : ''}${f2(chg)}%</span>`;
    const m = (k, v, cls = '') => `<div class="metric"><div class="k">${esc(k)}</div><div class="v ${cls}">${v}</div></div>`;
    const lvl = (v) => (v > 0 ? f2(v) : '–');
    $('#m-grid').innerHTML = [
      m(`RSI (${row.RSIPeriod || 14})`, f2(row['RSI(14)'])),
      m('Rel Vol', row.RelVol > 0 ? `${f2(row.RelVol)}×` : '–', relVolClass(row.RelVol)),
      m('Scan #', row['Scan#']),
      m('Prev day high', lvl(row.PrevDayHigh), row.PrevDayHigh > row.LTP && row['Band Status'] !== 'Setup' ? 'pdh-blink' : ''),
      m('Prev week high', lvl(row.PrevWeekHigh), row.PrevWeekHigh > row.LTP && row['Band Status'] !== 'Setup' ? 'pdh-blink' : ''),
      row['Band Status'] === 'Setup'
        ? m('EMA5 High', lvl(row.EMA5High)) + m('Headroom to nearer level', row.SetupHeadroom == null ? '–' : `+${f2(row.SetupHeadroom)}%`)
        : m('Level cleared', row.Level ? esc(row.Level) : '–'),
      m('Open = Low', row.OpenLow ? 'Yes' : 'No'),
    ].join('');
    $('#m-link').href = `https://www.tradingview.com/chart/?symbol=${encodeURIComponent(String(row.Symbol).replace('.NS', ''))}&interval=${tv}`;
    $('#modal-overlay').classList.add('open');
    $('#m-close').focus();
  }
  const closeModal = () => $('#modal-overlay').classList.remove('open');

  $('#run-btn').addEventListener('click', runQuery);
  $('#clear-btn').addEventListener('click', clearQuery);
  $$('.view-tab').forEach(b => b.addEventListener('click', () => switchKind(b.dataset.kind)));
  $('#export-btn').addEventListener('click', exportCsv);
  $('#exp-scope').addEventListener('change', () => { $('#exp-scanno-field').hidden = $('#exp-scope').value !== 'scan'; updateSummaries(); });
  $$('#export-body select').forEach(el => el.addEventListener('change', updateSummaries));
  $$('#exp-scope, #exp-format').forEach(el => el.addEventListener('change', () => saveSection('queries_export', readExport)));

  $('#cal-a-prev').addEventListener('click', () => shiftMonth('a', -1));
  $('#cal-a-next').addEventListener('click', () => shiftMonth('a', 1));
  $('#cal-a-days').addEventListener('click', e => { const b = e.target.closest('.cal-day[data-date]'); if (b) selectDate('a', b.dataset.date); });
  $('#date-a-dd').addEventListener('toggle', () => { if ($('#date-a-dd').open) loadDates(); });

  $('#cal-b-prev').addEventListener('click', () => shiftMonth('b', -1));
  $('#cal-b-next').addEventListener('click', () => shiftMonth('b', 1));
  $('#cal-b-days').addEventListener('click', e => { const b = e.target.closest('.cal-day[data-date]'); if (b) selectDate('b', b.dataset.date); });
  $('#date-b-dd').addEventListener('toggle', () => { if ($('#date-b-dd').open) loadDates(); });

  document.addEventListener('click', e => {
    for (const id of ['#date-a-dd', '#date-b-dd']) { const dd = $(id); if (dd.open && !dd.contains(e.target)) dd.open = false; }
  });
  $$('#query-body input, #query-body select').forEach(el => { el.addEventListener('input', updateSummaries); el.addEventListener('change', updateSummaries); });

  $('#apply-btn').addEventListener('click', applyFilters);
  $('#reset-btn').addEventListener('click', resetFilters);
  $$('.filters input[type="text"], .filters input[type="number"]').forEach(el => el.addEventListener('keydown', e => { if (e.key === 'Enter') applyFilters(); }));
  let applyTimer = null;
  const applySoon = () => { clearTimeout(applyTimer); applyTimer = setTimeout(applyFilters, 150); };
  $$('.filters select').forEach(el => el.addEventListener('change', applySoon));
  $$('.act-check').forEach(c => c.addEventListener('change', updateActionSummary));
  $('#act-all').addEventListener('click', () => { $$('.act-check').forEach(c => { c.checked = true; }); updateActionSummary(); });
  $('#act-none').addEventListener('click', () => { $$('.act-check').forEach(c => { c.checked = false; }); updateActionSummary(); });
  document.addEventListener('click', e => { const dd = $('#action-dd'); if (dd.open && !dd.contains(e.target)) { dd.open = false; applyFilters(); } });

  $$('.pill-tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  $('#thead-row').addEventListener('click', e => {
    const th = e.target.closest('th'); if (!th) return;
    const key = th.dataset.key;
    if (S.sortKey === key) S.sortDir = S.sortDir === 'asc' ? 'desc' : 'asc';
    else { S.sortKey = key; S.sortDir = 'desc'; }
    renderRows();
  });
  $('#tbody').addEventListener('click', e => {
    if (e.target.closest('.more-row')) { appendChunk(); return; }
    const groupHeader = e.target.closest('.scan-group-row');
    if (groupHeader) {
      const scanNo = Number(groupHeader.dataset.scan), set = S.collapsed[S.tab];
      if (set.has(scanNo)) set.delete(scanNo); else set.add(scanNo);
      renderRows(); return;
    }
    if (e.target.closest('a')) return;
    const tr = e.target.closest('tr'); if (!tr) return;
    const row = S.rows.find(r => String(r.id) === tr.dataset.id);
    if (row) openModal(row);
  });
  $('#expand-all-btn').addEventListener('click', () => { S.collapsed[S.tab].clear(); renderRows(); });
  $('#collapse-all-btn').addEventListener('click', () => { groupByScan(S.rows).forEach(([scanNo]) => S.collapsed[S.tab].add(scanNo)); renderRows(); });
  $('#m-close').addEventListener('click', closeModal);
  $('#modal-overlay').addEventListener('click', e => { if (e.target.id === 'modal-overlay') closeModal(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

  function setCollapsed(panel, collapsed, persist = true) {
    panel.classList.toggle('is-collapsed', collapsed);
    $('.panel-toggle', panel).setAttribute('aria-expanded', String(!collapsed));
    if (persist) { try { localStorage.setItem(`panel:${panel.dataset.key}`, collapsed ? '1' : '0'); } catch (_) {} }
    updateSummaries();
  }
  $$('.panel.collapsible').forEach(panel => {
    let saved = null; try { saved = localStorage.getItem(`panel:${panel.dataset.key}`); } catch (_) {}
    setCollapsed(panel, saved === '1', false);
    $('.panel-toggle', panel).addEventListener('click', () => setCollapsed(panel, !panel.classList.contains('is-collapsed')));
  });
  $$('.filters input, .filters select').forEach(el => { el.addEventListener('input', updateSummaries); el.addEventListener('change', updateSummaries); });
  $$('.act-check, #act-all, #act-none').forEach(el => el.addEventListener('click', updateSummaries));

  function exportCsv() {
    if (!S.query) { toast('Run a query first before exporting.', 'error'); return; }
    const scope = $('#exp-scope').value;
    const p = buildQueryParams(S.query);
    p.set('tab', S.tab);
    p.set('symbol_format', $('#exp-format').value);
    if (scope === 'filtered') {
      if (!S.totalFiltered) { toast('No filtered results to export.', 'error'); return; }
      new URLSearchParams(appliedQuery || filterQuery()).forEach((v, k) => p.set(k, v));
      p.set('kind', S.kind);
    } else if (scope === 'scan') {
      const n = $('#exp-scanno').value;
      if (!n) { toast('No scans available in the current query output.', 'error'); return; }
      p.set('scan_from', n); p.set('scan_to', n);
    }
    window.location.href = `/api/queries/export?${p}`;
  }

  const FILTER_FIELDS = {
    symbol: '#f-symbol', band: '#f-band', change_op: '#f-change-op', change_val: '#f-change-val',
    rsi_op: '#f-rsi-op', rsi_val: '#f-rsi-val', relvol_op: '#f-relvol-op', relvol_val: '#f-relvol-val',
    scan_from: '#f-from', scan_to: '#f-to', level: '#f-level', openlow: '#f-openlow',
  };
  const readFilters = () => {
    const o = {};
    for (const [k, sel] of Object.entries(FILTER_FIELDS)) o[k] = $(sel).value;
    o.action_types = selectedActions();
    return o;
  };
  function writeFilters(o) {
    for (const [k, sel] of Object.entries(FILTER_FIELDS)) {
      if (o[k] === undefined) continue;
      const el = $(sel);
      if (el.tagName === 'SELECT' && ![...el.options].some(op => op.value === String(o[k]))) continue;
      el.value = o[k];
    }
    if (Array.isArray(o.action_types)) $$('.act-check').forEach(c => { c.checked = o.action_types.includes(c.value); });
    updateActionSummary();
  }
  const readExport = () => ({ scope: $('#exp-scope').value, symbol_format: $('#exp-format').value });
  function writeExport(o) {
    for (const [k, sel] of [['scope', '#exp-scope'], ['symbol_format', '#exp-format']]) {
      const el = $(sel);
      if (o[k] !== undefined && [...el.options].some(op => op.value === o[k])) el.value = o[k];
    }
    $('#exp-scanno-field').hidden = $('#exp-scope').value !== 'scan';
  }

  const saveTimers = {};
  function saveSection(name, read) {
    clearTimeout(saveTimers[name]);
    saveTimers[name] = setTimeout(() => {
      fetch(`/api/settings/${name}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(read()),
      }).catch(() => {});
    }, 300);
  }
  async function loadSavedSettings() {
    try {
      const { settings } = await api('/api/settings');
      if (settings.queries_filters) writeFilters(settings.queries_filters);
      if (settings.queries_export) writeExport(settings.queries_export);
    } catch (_) {}
    updateSummaries();
  }

  renderHead();
  updateActionSummary();
  renderScanSelect([]);
  renderKpis(null);
  renderRows();
  loadDates();
  loadSavedSettings();
})();
