(() => {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const TAB_DEFS = window.TAB_DEFS;
  const ACTIONS = window.ACTION_TYPES;
  const TAB_KEYS = ['1m', '5m', '60m'];

  const S = {
    tab: '5m',
    date: null,                // 'YYYY-MM-DD' chosen in the calendar
    search: null,              // {date, scanNo} of the last Fetch; null = nothing fetched
    rows: [],
    sortKey: null,             // null = newest first
    sortDir: 'desc',
    collapsed: { '1m': new Set(), '5m': new Set(), '60m': new Set() },   // per-tab collapsed Scan# groups
    dates: new Map(),          // 'YYYY-MM-DD' -> {counts: {1m,5m,60m}, total}
    cal: null,                 // {year, month} currently shown in the calendar (month is 0-11)
    counts: {},                // signals saved on the chosen date, per timeframe
    totalFiltered: 0,          // rows matching the filters in the last Fetch
    renderTarget: 0,           // how many table rows the user has scrolled to (a refresh keeps that many in the page)
    kind: 'breakout',          // which list the table shows: 'breakout' (Bollinger) or 'setup' (PDH/PWH setups)
  };

  // ------------------------------------------------------------ helpers
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const f2 = (v) => (v === null || v === undefined || Number.isNaN(v)) ? '' : Number(v).toFixed(2);
  const relVolClass = (v) => (!v || v <= 0) ? '' : (v >= 1 ? 'positive' : 'negative');
  const pad2 = (n) => String(n).padStart(2, '0');
  const ymd = (y, m, d) => `${y}-${pad2(m + 1)}-${pad2(d)}`;     // m is 0-11; no timezone maths involved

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
    try { data = await res.json(); } catch (_) { /* empty */ }
    if (!res.ok || data.ok === false) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }

  // -------------------------------------------------------------- theme
  function applyTheme(light) {
    document.body.classList.toggle('light', light);
    $('#theme-icon').textContent = light ? '☀️' : '🌙';
    $('#theme-label').textContent = light ? 'Light' : 'Dark';
  }
  try { applyTheme(localStorage.getItem('theme') === 'light'); } catch (_) { applyTheme(false); }
  $('#theme-btn').addEventListener('click', () => {
    const light = !document.body.classList.contains('light');
    applyTheme(light);
    try { localStorage.setItem('theme', light ? 'light' : 'dark'); } catch (_) { /* ignore */ }
  });

  // ------------------------------------------------------------ filters (same as the scanner page)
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

  let appliedQuery = null;   // snapshot of the filters at the last "Apply"

  function applyFilters() {
    appliedQuery = filterQuery();
    S.renderTarget = 0;
    saveSection('backdata_filters', readFilters);   // remember what was applied
    return S.search ? loadResults() : Promise.resolve();   // filters are used by the next Fetch otherwise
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

  // ------------------------------------------------------------- table
  // Every column; each view (Breakouts / Setups) shows its own subset, in this order.
  const COL_DEFS = {
    'Scan#': { label: 'Scan#', num: true },
    'Date': { label: 'Date' },
    'Time': { label: 'Time' },
    'Symbol': { label: 'Symbol' },
    'LTP': { label: 'LTP', num: true },
    'Change%': { label: 'Change%', num: true, tip: "Move vs the previous day's close (or vs today's open if unchecked in Scan setup)" },
    'RSI(14)': { label: 'RSI', num: true, tip: 'RSI at the period set in Scan setup (default 14)' },
    'Band Status': { label: 'Band' },
    'ActionType': { label: 'Action' },
    'RelVol': { label: 'Rel Vol', num: true, tip: "Today's average volume so far vs. the previous full trading day's average" },
    'PrevDayHigh': { label: 'Prev Day High', num: true, tip: "Previous trading day's high (PDH). In Breakouts it blinks while it is above LTP" },
    'PrevWeekHigh': { label: 'Prev Week High', num: true, tip: "Last completed week's high (PWH). In Breakouts it blinks while it is above LTP" },
    'Level': { label: 'Level', tip: "Which of PDH / PWH LTP has cleared. PDH+PWH = both. The tag blinks the first time a symbol clears both" },
    'OpenLow': { label: 'OpenLow', tip: "Open = Low: today's open is also the lowest price of the session so far (nothing has traded below the opening price)" },
    'EMA5High': { label: 'EMA5 High', num: true, tip: '5-period EMA of the candle highs on this timeframe' },
    'SetupHeadroom': { label: 'Headroom %', num: true, tip: 'How far above EMA5 High the nearer of PDH / PWH sits' },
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
      return `<th data-key="${esc(c.key)}" class="${c.num ? 'num ' : ''}${sorted ? 'sorted' : ''}"${c.tip ? ` title="${esc(c.tip)}"` : ''}>${esc(c.label)}<span class="sort-arrow">${arrow}</span></th>`;
    }).join('');
  }

  // A previous day / week high. In Breakouts it blinks and fades while it is still above LTP (price hasn't
  // cleared it yet); in Setups both levels are above LTP by definition, so nothing blinks there.
  function highCell(h, ltp, what, anim) {
    if (h === null || h === undefined) return '<td class="num dim">–</td>';
    if (!(S.kind === 'breakout' && h > ltp)) return `<td class="num">${f2(h)}</td>`;
    return `<td class="num"><span class="pdh-blink${anim ? '' : ' still'}" title="The ${what} is above LTP">${f2(h)}</span></td>`;
  }

  const LEVEL_TIPS = {
    'PDH+PWH': "LTP is above both the previous day's high and the previous week's high",
    'PDH': "LTP is above the previous day's high (not the previous week's)",
    'PWH': "LTP is above the previous week's high (not the previous day's)",
  };
  function levelCell(r, anim) {
    const lv = r.Level;
    if (!lv) return '<td class="dim">–</td>';
    const fresh = lv === 'PDH+PWH' && r.LevelNew;
    return `<td><span class="lvl-tag${lv === 'PDH+PWH' ? ' lvl-both' : ''}${fresh ? ' lvl-new' : ''}${fresh && !anim ? ' still' : ''}" title="${esc(LEVEL_TIPS[lv] || lv)}${fresh ? ' - just crossed' : ''}">${esc(lv)}</span></td>`;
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
    'OpenLow': r => r.OpenLow ? '<td><span class="ol-tag" title="Open = Low: today\'s open is also the lowest price of the session so far">OpenLow</span></td>' : '<td class="dim">–</td>',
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

  // Group by Scan# (newest scan first, regardless of any column sort), collapsible per group.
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

  // Rendering is the expensive part (every row is ~13 table cells, and the browser lays out the whole table on
  // every refresh), so the page puts only the newest CHUNK rows in the DOM and loads more as you scroll or click.
  // All the rows are still there (sorting, grouping, the detail popup and the filters work on all of them).
  const CHUNK = 100;          // rows (and scan headers) put in the page at a time
  const ANIM_ROWS = 60;       // only the newest rows blink/fade: hundreds of endless animations keep the CPU at 100%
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
    S.renderTarget = shownItems;                              // a refresh keeps as many rows as the user has scrolled to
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

  // -------------------------------------------------------- search + results
  const scanLabel = () => (S.search ? (S.search.scanNo === 'all' ? 'ALL' : `#${S.search.scanNo}`) : '–');

  function renderKpis(d) {
    $('#kpi-date').textContent = S.search ? S.search.date : (S.date || '–');
    $('#kpi-tabname').textContent = `${TAB_DEFS[S.tab].name} tab`;
    $('#kpi-scan').textContent = scanLabel();
    $('#kpi-total').textContent = d ? d.total_all : 0;
    $('#kpi-above').textContent = d ? d.above : 0;
    $('#kpi-below').textContent = d ? d.below : 0;
    $('#kpi-both').textContent = d ? d.both : 0;
    $('#kpi-setups').textContent = d ? d.setups : 0;
  }

  const titleText = () => `${TAB_DEFS[S.tab].name} ${S.kind === 'setup' ? 'setups' : 'results'}`;

  // One /api/backdata/results request at a time; anything asked meanwhile becomes ONE follow-up with the latest settings.
  let loading = null, loadAgain = false;
  async function loadResults() {
    if (!S.search) return false;
    if (loading) { loadAgain = true; return loading; }
    loading = (async () => {
      try {
        let ok;
        do { loadAgain = false; ok = await fetchAndRender(); } while (loadAgain && S.search);
        return ok;
      } finally { loading = null; }          // cleared in the same breath as the last check: no gap where a request could be lost
    })();
    return loading;
  }

  async function fetchAndRender() {
    if (!S.search) return false;
    if (appliedQuery === null) appliedQuery = filterQuery();
    const p = new URLSearchParams(appliedQuery);
    p.set('tab', S.tab);
    p.set('date', S.search.date);
    p.set('scan_no', S.search.scanNo);
    p.set('kind', S.kind);
    p.set('row_order', S.search.order);
    p.set('row_limit', S.search.limit);
    try {
      const d = await api(`/api/backdata/results?${p}`);
      S.rows = d.rows;
      S.totalFiltered = d.total_filtered;
      renderKpis(d);
      $('#table-title').textContent = titleText();
      $('#table-count').textContent = `${d.total_filtered} of ${d.total_all} signals`;
      if (!d.total_all) {
        setEmptyMessage(`No saved ${TAB_DEFS[S.tab].name} ${S.kind === 'setup' ? 'setups' : 'signals'} for ${S.search.date}${S.search.scanNo === 'all' ? '' : ` in scan #${S.search.scanNo}`}.`);
      } else if (!d.total_filtered) {
        setEmptyMessage('No signals match the current filters.');
      }
      renderRows();
      document.getElementById('trunc')?.remove();
      if (d.total_filtered > d.rows.length) {
        const n = document.createElement('div');
        n.id = 'trunc'; n.className = 'trunc-note';
        n.textContent = `Showing the ${d.row_order} ${d.rows.length} of ${d.total_filtered} matching rows. Change "Matching rows" or "Matching row number" in Search parameters, narrow the filters, or pick a single scan to see the rest.`;
        $('.data-table-scroll').appendChild(n);
      }
      return true;
    } catch (e) {
      toast(e.message, 'error');
      return false;
    }
  }

  function renderTabCounts(counts) {
    for (const k of TAB_KEYS) $(`#cnt-${k}`).textContent = (counts && counts[k]) || 0;
  }

  function renderScanSelect(scans) {
    const sel = $('#scan-select');
    const keep = sel.value;
    sel.innerHTML = '<option value="all">ALL</option>' + scans.map(s =>
      `<option value="${s.scan_no}">Scan #${s.scan_no} · ${esc(s.time)} · ${s.count} signal${s.count === 1 ? '' : 's'}</option>`).join('');
    sel.value = scans.some(s => String(s.scan_no) === keep) ? keep : 'all';
    sel.disabled = !S.date;
    const ex = $('#exp-scanno');
    const keepEx = ex.value;
    ex.innerHTML = scans.length ? scans.map(s =>
      `<option value="${s.scan_no}">Scan #${s.scan_no} · ${esc(s.time)} · ${s.count} signal${s.count === 1 ? '' : 's'}</option>`).join('')
      : '<option value="">No scans yet</option>';
    ex.disabled = !scans.length;
    if (scans.some(s => String(s.scan_no) === keepEx)) ex.value = keepEx;
    updateSummaries();
  }

  // Scan numbers (and per-timeframe counts) for the chosen date, in the active timeframe tab.
  async function loadScans() {
    if (!S.date) { S.counts = {}; renderScanSelect([]); renderTabCounts(null); return null; }
    try {
      const d = await api(`/api/backdata/scans?tab=${S.tab}&date=${S.date}`);
      S.counts = d.counts;
      renderScanSelect(d.scans);
      renderTabCounts(d.counts);
      return d;
    } catch (e) { toast(e.message, 'error'); return null; }
  }

  async function selectDate(date) {
    S.date = date;
    $('#date-summary').textContent = date;
    $('#date-dd').open = false;
    renderCalendar();
    let d = await loadScans();
    // If this timeframe has nothing on that day but another one does, jump to it.
    if (d && !d.counts[S.tab]) {
      const other = TAB_KEYS.find(k => d.counts[k]);
      if (other) { setTab(other); d = await loadScans(); }
    }
    if (d && !Object.keys(d.counts).length) toast(`No saved signals on ${date}.`, 'error');
    updateSummaries();
  }

  async function fetchData() {
    if (!S.date) { toast('Please select a date first.', 'error'); return; }
    const limit = Number($('#row-limit').value);
    if (!Number.isInteger(limit) || limit < 1) { toast('Matching row number must be a whole number of 1 or more.', 'error'); return; }
    S.search = { date: S.date, scanNo: $('#scan-select').value || 'all',
                 order: $('#row-order').value, limit: Math.min(limit, 20000) };
    $('#row-limit').value = S.search.limit;
    S.collapsed[S.tab].clear();
    S.renderTarget = 0;
    appliedQuery = filterQuery();      // Fetch uses whatever is currently set in the Filters panel
    await loadResults();
    updateSummaries();
  }

  function clearSearch() {
    S.search = null;
    S.date = null;
    S.rows = [];
    S.counts = {};
    S.totalFiltered = 0;
    $('#date-summary').textContent = 'Select date…';
    $('#row-order').value = 'oldest';
    $('#row-limit').value = '1000';
    renderScanSelect([]);
    renderTabCounts(null);
    renderKpis(null);
    $('#table-title').textContent = titleText();
    $('#table-count').textContent = '0 rows';
    setEmptyMessage('Choose a date (days with saved signals are marked in the calendar), pick a scan or ALL, then click Fetch.');
    document.getElementById('trunc')?.remove();
    renderRows();
    renderCalendar();
    updateSummaries();
    toast('Search cleared (saved data is not deleted)', 'ok');
  }

  function setTab(key) {
    S.tab = key;
    $$('.pill-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === key));
  }

  async function switchTab(key) {
    if (key === S.tab) return;
    setTab(key);
    S.sortKey = null;
    S.renderTarget = 0;
    await loadScans();
    if (S.search) {
      S.search.scanNo = $('#scan-select').value || 'all';    // falls back to ALL if that scan isn't in this timeframe
      await loadResults();
    } else {
      renderKpis(null);
      $('#table-title').textContent = titleText();
    }
    updateSummaries();
  }

  async function switchKind(kind) {
    if (kind === S.kind) return;
    S.kind = kind;
    S.sortKey = null;
    S.renderTarget = 0;
    $$('.view-tab').forEach(b => b.classList.toggle('active', b.dataset.kind === kind));
    renderHead();
    if (S.search) await loadResults();
    else $('#table-title').textContent = titleText();
  }

  // ------------------------------------------------------------- calendar
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August',
                  'September', 'October', 'November', 'December'];
  const DOW = ['Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa', 'Su'];
  $('#cal-dow').innerHTML = DOW.map(d => `<div class="cal-dow">${d}</div>`).join('');

  function renderCalendar() {
    if (!S.cal) {
      const latest = [...S.dates.keys()].sort().pop();      // open on the most recent day with data
      const base = S.date || latest;
      if (base) { const [y, m] = base.split('-').map(Number); S.cal = { year: y, month: m - 1 }; }
      else { const now = new Date(); S.cal = { year: now.getFullYear(), month: now.getMonth() }; }
    }
    const { year, month } = S.cal;
    $('#cal-title').textContent = `${MONTHS[month]} ${year}`;
    const lead = (new Date(year, month, 1).getDay() + 6) % 7;      // Monday-first
    const days = new Date(year, month + 1, 0).getDate();
    const now = new Date();
    const today = ymd(now.getFullYear(), now.getMonth(), now.getDate());
    let html = '';
    for (let i = 0; i < lead; i++) html += '<button type="button" class="cal-day blank" tabindex="-1" aria-hidden="true"></button>';
    for (let d = 1; d <= days; d++) {
      const key = ymd(year, month, d);
      const info = S.dates.get(key);
      const cls = ['cal-day', info && 'has-data', key === S.date && 'selected', key === today && 'today'].filter(Boolean).join(' ');
      const tip = info ? TAB_KEYS.filter(k => info.counts[k]).map(k => `${k}: ${info.counts[k]}`).join(' · ') : 'no saved data';
      html += `<button type="button" class="${cls}" data-date="${key}" title="${esc(tip)}">${d}</button>`;
    }
    $('#cal-days').innerHTML = html;
  }

  async function loadDates() {
    try {
      const d = await api('/api/backdata/dates');
      S.dates = new Map(d.dates.map(x => [x.date, x]));
    } catch (e) { toast(e.message, 'error'); }
    renderCalendar();
  }

  function shiftMonth(delta) {
    const m = S.cal.month + delta;
    S.cal = { year: S.cal.year + Math.floor(m / 12), month: ((m % 12) + 12) % 12 };
    renderCalendar();
  }

  // ------------------------------------------------------------ summaries
  function updateSummaries() {
    const scanSel = $('#scan-select');
    const scanTxt = scanSel.value === 'all' ? 'ALL scans' : `scan #${scanSel.value}`;
    $('#search-summary').textContent = S.date
      ? `${S.date} · ${scanTxt} · ${$('#row-order').value} ${$('#row-limit').value || '?'} rows · ${TAB_DEFS[S.tab].name}`
      : 'no date selected';

    const active = [
      $('#f-symbol').value.trim() !== '', $('#f-band').value !== 'All', $('#f-change-op').value !== 'none',
      $('#f-rsi-op').value !== 'none', $('#f-relvol-op').value !== 'none',
      $('#f-from').value !== '' || $('#f-to').value !== '', $('#f-level').value !== 'All', $('#f-openlow').value !== 'All',
      selectedActions().length !== ACTIONS.length && selectedActions().length !== 0,
    ].filter(Boolean).length;
    const scopeTxt = { filtered: 'filtered results', all: 'all data', scan: $('#exp-scanno').value ? `scan #${$('#exp-scanno').value}` : 'no scan selected' }[$('#exp-scope').value];
    const fmtTxt = { ns: '.NS suffix', plain: 'plain symbol', nse: 'NSE: prefix' }[$('#exp-format').value];
    $('#export-summary').textContent = `${scopeTxt} · ${fmtTxt}`;
    $('#filters-summary').textContent = active ? `${active} filter${active === 1 ? '' : 's'} active` : 'no filters active';
  }

  // ------------------------------------------------------------- modal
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

  // ------------------------------------------------------------ wiring
  $('#fetch-btn').addEventListener('click', fetchData);
  $$('.view-tab').forEach(b => b.addEventListener('click', () => switchKind(b.dataset.kind)));
  $('#export-btn').addEventListener('click', exportCsv);
  $('#exp-scope').addEventListener('change', () => {
    $('#exp-scanno-field').hidden = $('#exp-scope').value !== 'scan';
    updateSummaries();
  });
  $$('#export-body select').forEach(el => el.addEventListener('change', updateSummaries));
  $$('#exp-scope, #exp-format').forEach(el => el.addEventListener('change', () => saveSection('backdata_export', readExport)));
  $('#clear-btn').addEventListener('click', clearSearch);
  $('#scan-select').addEventListener('change', updateSummaries);
  $('#row-order').addEventListener('change', updateSummaries);
  $('#row-limit').addEventListener('input', updateSummaries);

  $('#cal-prev').addEventListener('click', () => shiftMonth(-1));
  $('#cal-next').addEventListener('click', () => shiftMonth(1));
  $('#cal-days').addEventListener('click', e => {
    const b = e.target.closest('.cal-day[data-date]');
    if (b) selectDate(b.dataset.date);
  });
  $('#date-dd').addEventListener('toggle', () => { if ($('#date-dd').open) loadDates(); });   // pick up newly saved days
  document.addEventListener('click', e => {
    const dd = $('#date-dd');
    if (dd.open && !dd.contains(e.target)) dd.open = false;
  });

  $('#apply-btn').addEventListener('click', applyFilters);
  $('#reset-btn').addEventListener('click', resetFilters);
  $$('.filters input[type="text"], .filters input[type="number"]').forEach(el =>
    el.addEventListener('keydown', e => { if (e.key === 'Enter') applyFilters(); }));
  // Dropdown changes apply on their own; a burst of changes (or a quick run through the options) becomes ONE request
  // with the final choice, 150 ms after the last click. The Apply button and the Enter key still apply at once.
  let applyTimer = null;
  const applySoon = () => { clearTimeout(applyTimer); applyTimer = setTimeout(applyFilters, 150); };
  $$('.filters select').forEach(el => el.addEventListener('change', applySoon));

  $$('.act-check').forEach(c => c.addEventListener('change', updateActionSummary));
  $('#act-all').addEventListener('click', () => { $$('.act-check').forEach(c => { c.checked = true; }); updateActionSummary(); });
  $('#act-none').addEventListener('click', () => { $$('.act-check').forEach(c => { c.checked = false; }); updateActionSummary(); });
  document.addEventListener('click', e => {           // close the action dropdown on outside click, then apply
    const dd = $('#action-dd');
    if (dd.open && !dd.contains(e.target)) { dd.open = false; applyFilters(); }
  });

  $$('.pill-tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

  $('#thead-row').addEventListener('click', e => {
    const th = e.target.closest('th');
    if (!th) return;
    const key = th.dataset.key;
    if (S.sortKey === key) S.sortDir = S.sortDir === 'asc' ? 'desc' : 'asc';
    else { S.sortKey = key; S.sortDir = 'desc'; }
    renderRows();
  });

  $('#tbody').addEventListener('click', e => {
    if (e.target.closest('.more-row')) { appendChunk(); return; }
    const groupHeader = e.target.closest('.scan-group-row');
    if (groupHeader) {
      const scanNo = Number(groupHeader.dataset.scan);
      const set = S.collapsed[S.tab];
      if (set.has(scanNo)) set.delete(scanNo); else set.add(scanNo);
      renderRows();
      return;
    }
    if (e.target.closest('a')) return;                 // symbol link opens TradingView
    const tr = e.target.closest('tr');
    if (!tr) return;
    const row = S.rows.find(r => String(r.id) === tr.dataset.id);
    if (row) openModal(row);
  });

  $('#expand-all-btn').addEventListener('click', () => { S.collapsed[S.tab].clear(); renderRows(); });
  $('#collapse-all-btn').addEventListener('click', () => {
    groupByScan(S.rows).forEach(([scanNo]) => S.collapsed[S.tab].add(scanNo));
    renderRows();
  });

  $('#m-close').addEventListener('click', closeModal);
  $('#modal-overlay').addEventListener('click', e => { if (e.target.id === 'modal-overlay') closeModal(); });
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });

  // ------------------------------------------------ collapsible panels
  function setCollapsed(panel, collapsed, persist = true) {
    panel.classList.toggle('is-collapsed', collapsed);
    $('.panel-toggle', panel).setAttribute('aria-expanded', String(!collapsed));
    if (persist) { try { localStorage.setItem(`panel:${panel.dataset.key}`, collapsed ? '1' : '0'); } catch (_) { /* ignore */ } }
    updateSummaries();
  }
  $$('.panel.collapsible').forEach(panel => {
    let saved = null;
    try { saved = localStorage.getItem(`panel:${panel.dataset.key}`); } catch (_) { /* ignore */ }
    setCollapsed(panel, saved === '1', false);
    $('.panel-toggle', panel).addEventListener('click', () => setCollapsed(panel, !panel.classList.contains('is-collapsed')));
  });

  $$('.filters input, .filters select').forEach(el => {
    el.addEventListener('input', updateSummaries);
    el.addEventListener('change', updateSummaries);
  });
  $$('.act-check, #act-all, #act-none').forEach(el => el.addEventListener('click', updateSummaries));


  // ------------------------------------------------ export card (same options as the scanner page)
  function exportCsv() {
    const scope = $('#exp-scope').value;
    const p = new URLSearchParams({ tab: S.tab, symbol_format: $('#exp-format').value });
    if (scope === 'filtered') {
      if (!S.search) { toast('Fetch data first: "Filtered results" exports what the filters give for the fetched date and scan.', 'error'); return; }
      if (!S.totalFiltered) { toast('No filtered results to export.', 'error'); return; }
      new URLSearchParams(appliedQuery || filterQuery()).forEach((v, k) => p.set(k, v));
      p.set('kind', S.kind);                          // the list on screen: Breakouts or Setups
      p.set('date', S.search.date);
      p.set('scan_no', S.search.scanNo);
    } else {
      if (!S.date) { toast('Please select a date first.', 'error'); return; }
      p.set('date', S.date);
      if (scope === 'scan') {
        const n = $('#exp-scanno').value;
        if (!n) { toast(`No ${TAB_DEFS[S.tab].name} scans saved on ${S.date}.`, 'error'); return; }
        p.set('scan_no', n);
      } else {
        if (!(S.counts && S.counts[S.tab])) { toast(`No ${TAB_DEFS[S.tab].name} signals saved on ${S.date}.`, 'error'); return; }
        p.set('scan_no', 'all');
      }
    }
    window.location.href = `/api/backdata/export?${p}`;
  }

  // ------------------------------------------------ remembered settings (data/settings.json on the server)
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
  function saveSection(name, read) {            // debounced; the latest values are read when it fires
    clearTimeout(saveTimers[name]);
    saveTimers[name] = setTimeout(() => {
      fetch(`/api/settings/${name}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' },
                                       body: JSON.stringify(read()) }).catch(() => { /* not critical */ });
    }, 300);
  }

  async function loadSavedSettings() {
    try {
      const { settings } = await api('/api/settings');
      if (settings.backdata_filters) writeFilters(settings.backdata_filters);
      if (settings.backdata_export) writeExport(settings.backdata_export);
    } catch (_) { /* no saved settings - carry on with the defaults */ }
    updateSummaries();
  }

  // ------------------------------------------------------------- boot
  renderHead();
  updateActionSummary();
  renderScanSelect([]);
  renderKpis(null);
  renderRows();
  loadDates();
  loadSavedSettings();
})();
