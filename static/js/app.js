(() => {
  'use strict';

  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const TAB_DEFS = window.TAB_DEFS;
  const ACTIONS = window.ACTION_TYPES;

  const S = {
    tab: '5m',
    fetchedVersion: {},        // tab -> last version rendered
    filtersDirty: true,
    dirtyGen: 0,               // moves on every user-driven change (filters, tab, view)
    rows: [],
    seenIds: new Set(),
    sortKey: null,             // null = server order (newest first)
    sortDir: 'desc',
    limit: 1000,
    scanning: false,
    collapsed: { '1m': new Set(), '5m': new Set(), '60m': new Set() },   // per-tab collapsed Scan# groups
    scanList: {},              // tab -> [{scan_no, time, count}], for the Export panel
    totalFiltered: 0,          // rows matching the current Filters panel query, this tab
    renderTarget: 0,           // how many table rows the user has scrolled to (a refresh keeps that many in the page)
    kind: 'breakout',          // which list the table shows: 'breakout' (Bollinger) or 'setup' (PDH/PWH setups)
  };

  // ------------------------------------------------------------ helpers
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const f2 = (v) => (v === null || v === undefined || Number.isNaN(v)) ? '' : Number(v).toFixed(2);
  const relVolClass = (v) => (!v || v <= 0) ? '' : (v >= 1 ? 'positive' : 'negative');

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
    try { data = await res.json(); } catch (_) { /* csv or empty */ }
    if (!res.ok || data.ok === false) throw new Error(data.error || `Request failed (${res.status})`);
    return data;
  }
  const postJSON = (url, body = {}) => api(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });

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

  // ------------------------------------------------------------ filters
  function selectedActions() { return $$('.act-check').filter(c => c.checked).map(c => c.value); }

  function updateChangeNote() {
    $('#cfg-change-note').textContent = $('#cfg-prevclose').checked
      ? "Change % = latest price vs previous day's close"
      : "Change % = latest price vs today's open";
  }

  function updateActionSummary() {
    const n = selectedActions().length;
    $('#action-summary').textContent = n === ACTIONS.length ? 'All selected' : `${n} of ${ACTIONS.length} selected`;
  }

  function filterQuery() {
    const p = new URLSearchParams();
    p.set('tab', S.tab);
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

  let appliedQuery = null;   // snapshot of filters at last "Apply", used by polling + export

  function applyFilters() {
    appliedQuery = filterQuery();
    S.filtersDirty = true; S.dirtyGen++;
    S.renderTarget = 0;
    saveSection('filters', readFilters);          // remember what was applied
    return loadResults();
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
    const isNew = !S.seenIds.has(r.id) && S.seenIds.size > 0;
    const cls = band === 'Above Band' ? 'row-positive' : band === 'Setup' ? 'row-setup' : 'row-negative';
    return `<tr data-id="${r.id}" class="${cls}${isNew ? ' row-new' : ''}">${VIEW_COLS[S.kind].map(k => CELLS[k](r, { url, anim })).join('')}</tr>`;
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
    rows.forEach(r => S.seenIds.add(r.id));
    $('#empty').style.display = rows.length ? 'none' : 'block';
    $('#results-table').style.display = rows.length ? '' : 'none';
    renderHead();
  }

  const EMPTY_TEXT = {
    breakout: 'No signals yet. Load a stock list and start a scan; signals appear here as they are found.',
    setup: 'No setups yet. Tick "flag PDH/PWH setups" in Scan setup and run a scan; setups appear here, apart from the breakouts.',
  };

  // Toast the first time symbols are seen clearing BOTH the previous day's and previous week's high.
  function toastNewBothLevels(rows) {
    if (S.seenIds.size === 0) return;                         // first load of a view: don't announce what was already there
    const fresh = rows.filter(r => r.LevelNew && r.Level === 'PDH+PWH' && !S.seenIds.has(r.id));
    if (!fresh.length) return;
    const names = [...new Set(fresh.map(r => String(r.Symbol).replace('.NS', '')))];
    toast(`${names.slice(0, 3).join(', ')}${names.length > 3 ? ` +${names.length - 3} more` : ''} cleared both the previous day's and previous week's high`, 'ok');
  }

  // ----------------------------------------------------------- results
  // Only one /api/results request is ever in flight. If more are asked for meanwhile (poll tick, a filter change,
  // a view switch...) they collapse into ONE follow-up that uses the latest filters - so requests can't pile up
  // behind a slow one, and an older answer can never overwrite a newer one.
  let loading = null, loadAgain = false;
  async function loadResults(opts) {
    if (loading) { if (!(opts && opts.fromPoll)) loadAgain = true; return loading; }   // a poll tick just waits: the running load is as new as it gets
    loading = (async () => {
      try {
        let ok;
        do { loadAgain = false; ok = await fetchAndRender(); } while (loadAgain);
        return ok;
      } finally { loading = null; }          // cleared in the same breath as the last check: no gap where a request could be lost
    })();
    return loading;
  }

  let lastResultsAt = 0;
  async function fetchAndRender() {
    lastResultsAt = Date.now();
    const gen = S.dirtyGen;
    if (appliedQuery === null) appliedQuery = filterQuery();
    // the tab is part of the query; rebuild with the current tab but the applied filters
    const p = new URLSearchParams(appliedQuery);
    p.set('tab', S.tab);
    p.set('kind', S.kind);
    try {
      const d = await api(`/api/results?${p}`);
      toastNewBothLevels(d.rows);
      S.rows = d.rows;
      S.limit = d.limit;
      $('#kpi-above').textContent = d.above;
      $('#kpi-below').textContent = d.below;
      $('#kpi-both').textContent = d.both;
      $('#kpi-setups').textContent = d.setups;
      $('#empty').textContent = EMPTY_TEXT[S.kind];
      $('#table-title').textContent = `${TAB_DEFS[S.tab].name} ${S.kind === 'setup' ? 'setups' : 'results'}`;
      const shown = d.rows.length;
      $('#table-count').textContent = `${d.total_filtered} of ${d.total_all} signals`;
      S.totalFiltered = d.total_filtered;
      renderRows();
      document.getElementById('trunc')?.remove();
      if (d.total_filtered > shown) {
        const n = document.createElement('div');
        n.id = 'trunc'; n.className = 'trunc-note';
        n.textContent = `Showing the newest ${shown} of ${d.total_filtered} matching rows. Narrow the filters or export the tab for the full set.`;
        $('.data-table-scroll').appendChild(n);
      }
      if (S.dirtyGen === gen) S.filtersDirty = false;     // a newer change is already waiting: keep the flag
      S.fetchedVersion[S.tab] = S.lastVersions ? S.lastVersions[S.tab] : undefined;
      return true;
    } catch (e) {
      toast(e.message, 'error');
      if (S.dirtyGen === gen) S.filtersDirty = false;   // don't hammer the server with a bad filter every poll
      return false;
    }
  }

  // -------------------------------------------------------------- state
  function renderProgress(s) {
    const row = $('#progress-row'), p = s.progress || {};
    const track = $('#progress-track'), fill = $('#progress-fill');
    const show = s.scanning && (p.phase === 'scanning' || p.phase === 'waiting' || /^(Starting|Stopping)/.test(s.status));
    row.hidden = !show;
    if (!show) return;
    row.classList.toggle('waiting', p.phase === 'waiting');
    let pct = 0;
    if (p.phase === 'scanning') {
      pct = p.total ? (p.started / p.total) * 100 : 0;
      const sym = p.symbol ? esc(p.symbol) : '…';
      $('#progress-main').innerHTML = `Scanning <span class="tick">${sym}</span>… ${p.started}/${p.total}`;
      $('#progress-meta').textContent = `${p.tab_name} · scan #${p.scan_no} · ${p.found} signal${p.found === 1 ? '' : 's'} so far`;
    } else if (p.phase === 'waiting') {
      pct = p.wait_total ? ((p.wait_total - p.wait_left) / p.wait_total) * 100 : 0;
      $('#progress-main').textContent = `Next scan in ${p.wait_left}s`;
      $('#progress-meta').textContent = 'Waiting for the next cycle';
    } else {
      $('#progress-main').textContent = /^Stopping/.test(s.status) ? 'Stopping after the current symbol…' : 'Starting…';
      $('#progress-meta').textContent = '';
    }
    fill.style.width = `${Math.max(0, Math.min(100, pct)).toFixed(1)}%`;
    track.setAttribute('aria-valuenow', Math.round(pct));
    track.setAttribute('aria-label', $('#progress-main').textContent);
  }

  function syncConfigOnce(cfg) {
    if (S.cfgSynced) return;
    S.cfgSynced = true;               // reflect a scan that is already running (e.g. after a page reload)
    $('#cfg-1m').checked = cfg.scan_1m;
    $('#cfg-5m').checked = cfg.scan_5m;
    $('#cfg-60m').checked = cfg.scan_60m;
    $('#cfg-lookback').value = cfg.lookback_days;
    $('#cfg-interval').value = cfg.scan_interval;
    $('#cfg-workers').value = cfg.workers;
    $('#cfg-prevclose').checked = cfg.change_vs_prev_close;
    $('#cfg-rsi').value = cfg.rsi_period;
    $('#cfg-lvlbuf').value = cfg.level_buffer;
    $('#cfg-lvlconfirm').checked = cfg.level_confirm;
    $('#cfg-setups').checked = cfg.flag_setups;
    $('#cfg-setupprox').value = cfg.setup_proximity;
    updateChangeNote();
  }

  function renderState(s) {
    S.lastState = s;
    syncConfigOnce(s.config);
    if (S.scanning && !s.scanning && s.auto_stopped) {
      toast('Scan auto-stopped: market close (3:25 PM IST) reached', 'ok');
    }
    S.scanning = s.scanning;
    S.lastVersions = Object.fromEntries(Object.entries(s.tabs).map(([k, t]) => [k, t.version]));

    const pill = $('#live-pill');
    pill.classList.toggle('running', s.scanning);
    pill.classList.remove('offline');
    const stopping = s.scanning && /^Stopping/.test(s.status);
    const stoppedLabel = s.auto_stopped ? 'Stopped (3:25 PM cutoff)' : 'Stopped';
    $('#status-text').textContent = stopping ? 'Stopping…' : s.scanning ? 'Running' : (s.status === 'Ready' ? 'Idle' : stoppedLabel);
    $('#start-btn').disabled = s.scanning;
    $('#stop-btn').disabled = !s.scanning || stopping;
    renderProgress(s);

    $('#kpi-symbols').textContent = s.symbols;
    $('#kpi-file').textContent = s.file_name || 'No list loaded';
    $('#kpi-file').title = s.file_name || '';
    const note = $('#import-label');
    note.textContent = s.symbols ? `Loaded ${s.symbols} symbols from ${s.file_name}` : 'No list loaded';
    note.title = s.file_name || '';
    note.classList.toggle('loaded', !!s.symbols);
    updateSummaries();

    const t = s.tabs[S.tab];
    $('#kpi-scans').textContent = t.scan_count;
    $('#kpi-tabname').textContent = `${t.name} tab`;
    $('#kpi-total').textContent = t.total_results;
    for (const [k, tb] of Object.entries(s.tabs)) $(`#cnt-${k}`).textContent = tb.total_results;

    $('#kpi-errors').textContent = s.error_count;
    const last = s.errors[s.errors.length - 1];
    $('#kpi-lasterr').textContent = last ? `${last.symbol}: ${last.error}`.slice(0, 40) : 'none';
    $('#kpi-lasterr').title = last ? `${last.time} ${last.symbol} (${last.tab}): ${last.error}` : '';
  }

  async function poll() {
    try {
      const s = await api('/api/state');
      renderState(s);
      const v = s.tabs[S.tab].version;
      // New signals refresh the table at most every 2 s (nobody reads faster, and each refresh costs a re-render);
      // anything the user does (filters, tabs, views) sets filtersDirty and refreshes at once.
      if (S.filtersDirty || (S.fetchedVersion[S.tab] !== v && Date.now() - lastResultsAt > 2000)) { await loadResults({ fromPoll: true }); loadScanList(); }
    } catch (_) {
      const pill = $('#live-pill');
      pill.classList.remove('running'); pill.classList.add('offline');
      $('#status-text').textContent = 'Server unreachable';
    } finally {
      setTimeout(poll, S.scanning ? 700 : 2000);   // poll faster while a scan is running
    }
  }

  // ----------------------------------------------------------- actions
  function readScanSetup() {
    return {
      scan_1m: $('#cfg-1m').checked,
      scan_5m: $('#cfg-5m').checked,
      scan_60m: $('#cfg-60m').checked,
      lookback_days: $('#cfg-lookback').value,
      scan_interval: $('#cfg-interval').value,
      workers: $('#cfg-workers').value,
      change_vs_prev_close: $('#cfg-prevclose').checked,
      rsi_period: $('#cfg-rsi').value,
      level_buffer: $('#cfg-lvlbuf').value,
      level_confirm: $('#cfg-lvlconfirm').checked,
      flag_setups: $('#cfg-setups').checked,
      setup_proximity: $('#cfg-setupprox').value,
    };
  }

  async function startScan() {
    const cfg = readScanSetup();
    try {
      await postJSON('/api/scan/start', cfg);
      toast('Scan started', 'ok');
      // Show a tab that is actually being scanned.
      const scanned = ['1m', '5m', '60m'].filter(k => cfg['scan_' + k]);
      if (scanned.length && !scanned.includes(S.tab)) switchTab(scanned[0]);
    } catch (e) { toast(e.message, 'error'); }
  }

  // Push a Scan Setup change to the server while a scan is running, so it takes
  // effect from the next scan pass without needing Stop then Start.
  async function pushScanConfigIfRunning() {
    if (!S.scanning) return;
    try {
      const d = await postJSON('/api/scan/config', readScanSetup());
      toast(d.message, 'ok');
    } catch (e) { toast(e.message, 'error'); }
  }

  async function stopScan() {
    try { await postJSON('/api/scan/stop'); } catch (e) { toast(e.message, 'error'); }
  }

  async function clearTab() {
    try {
      await postJSON('/api/clear', { tab: S.tab });
      S.seenIds.clear();
      S.filtersDirty = true; S.dirtyGen++;
      toast(`${TAB_DEFS[S.tab].name} results cleared`, 'ok');
    } catch (e) { toast(e.message, 'error'); }
  }

  // ------------------------------------------------------------- export
  // Independent of the Filters panel: exports either the whole tab or one
  // Scan#, with the symbol written in the chosen format.
  function renderScanSelect(scans) {
    const sel = $('#exp-scanno');
    const keep = sel.value;
    if (!scans.length) {
      sel.innerHTML = '<option value="">No scans yet</option>';
      sel.disabled = true;
    } else {
      sel.disabled = false;
      sel.innerHTML = scans.map(s =>
        `<option value="${s.scan_no}">Scan #${s.scan_no} · ${esc(s.time)} · ${s.count} signal${s.count === 1 ? '' : 's'}</option>`
      ).join('');
      if (scans.some(s => String(s.scan_no) === keep)) sel.value = keep;
    }
    updateSummaries();
  }

  let scanListAt = 0;
  async function loadScanList(force = false) {
    if (!force && Date.now() - scanListAt < 5000) return;     // the poll asks on every change; the list needn't be that fresh
    scanListAt = Date.now();
    try {
      const d = await api(`/api/scans?tab=${S.tab}`);
      S.scanList = S.scanList || {};
      S.scanList[S.tab] = d.scans;
      renderScanSelect(d.scans);
    } catch (_) { /* non-critical; leave the dropdown as-is */ }
  }

  function exportTab() {
    const scope = $('#exp-scope').value;
    const fmt = $('#exp-format').value;
    let p;
    if (scope === 'filtered') {
      if (!S.totalFiltered) { toast('No filtered results in the active tab to export.', 'error'); return; }
      p = new URLSearchParams(appliedQuery || filterQuery());   // the Filters panel's current query
      p.set('tab', S.tab);
      p.set('kind', S.kind);                                     // ... for the list on screen (Breakouts or Setups)
      p.set('symbol_format', fmt);
    } else {
      p = new URLSearchParams({ tab: S.tab, symbol_format: fmt });
      if (scope === 'scan') {
        const scanNo = $('#exp-scanno').value;
        if (!scanNo) { toast('No scans available to export yet.', 'error'); return; }
        p.set('scan_from', scanNo);
        p.set('scan_to', scanNo);
      } else {
        const list = (S.scanList && S.scanList[S.tab]) || [];
        if (!list.reduce((a, e) => a + e.count, 0)) {
          toast('No signals in this tab to export yet.', 'error');
          return;
        }
      }
    }
    window.location.href = `/api/export?${p}`;
  }

  // ---- stock list sources -------------------------------------------
  const sheetLabel = (sh) => `${sh.name} (${sh.count} symbols)`;

  function fillSelect(sel, sheets, keep) {
    sel.innerHTML = sheets.map(sh => `<option value="${esc(sh.name)}">${esc(sheetLabel(sh))}</option>`).join('');
    if (keep && sheets.some(sh => sh.name === keep)) sel.value = keep;
  }

  function renderSources(d) {
    const b = d.bundled, qs = $('#qs-select');
    if (b.available) {
      fillSelect(qs, b.sheets, qs.value);
      qs.disabled = false; $('#qs-load').disabled = false;
    } else {
      qs.innerHTML = '<option>ScannerData.xlsx not found</option>';
      qs.disabled = true; $('#qs-load').disabled = true;
    }
    const u = d.upload, chooser = $('#sheet-chooser');
    if (u && u.sheets.length > 1) {
      S.uploadToken = u.token;
      $('#sheet-label').textContent = `Select sheet · ${u.file_name}`;
      fillSelect($('#sheet-select'), u.sheets, $('#sheet-select').value);
      chooser.hidden = false;
    } else {
      S.uploadToken = null; chooser.hidden = true;
    }
  }

  async function loadSources() {
    try { renderSources(await api('/api/sources')); } catch (e) { toast(e.message, 'error'); }
  }

  async function loadSheet(source, sheet) {
    try {
      const d = await postJSON('/api/load', { source, sheet });
      toast(`Loaded ${d.count} symbols from ${d.file_name}.${d.note || ''}`, 'ok');
      api('/api/state').then(renderState).catch(() => {});   // refresh counts right away
    } catch (e) { toast(e.message, 'error'); }
  }

  async function importFile(file) {
    const fd = new FormData();
    fd.append('file', file);
    try {
      const d = await api('/api/import', { method: 'POST', body: fd });
      if (d.needs_sheet) {
        await loadSources();                       // reveals the Select Sheet dropdown
        toast(`${d.file_name} has ${d.sheets.length} sheets. Pick one and click Load sheet.`, 'ok');
        $('#sheet-select').focus();
      } else {
        toast(`Loaded ${d.count} symbols from ${d.file_name}.${d.note || ''}`, 'ok');
        $('#sheet-chooser').hidden = true;
        api('/api/state').then(renderState).catch(() => {});
      }
    } catch (e) { toast(e.message, 'error'); }
    $('#file-input').value = '';
  }

  function switchKind(kind) {
    if (kind === S.kind) return;
    S.kind = kind;
    S.seenIds.clear();                                       // no flash / toast for rows that were simply not on screen
    S.sortKey = null;
    $$('.view-tab').forEach(b => b.classList.toggle('active', b.dataset.kind === kind));
    S.filtersDirty = true; S.dirtyGen++;
    S.renderTarget = 0;
    renderHead();
    loadResults();
  }

  function switchTab(key) {
    S.tab = key;
    S.seenIds.clear();
    S.sortKey = null;
    S.renderTarget = 0;
    $$('.pill-tab').forEach(b => b.classList.toggle('active', b.dataset.tab === key));
    S.filtersDirty = true; S.dirtyGen++;
    if (S.lastState) renderState(S.lastState);   // refresh KPIs for the new tab right away
    loadResults();
    loadScanList(true);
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
  $('#qs-load').addEventListener('click', () => loadSheet('bundled', $('#qs-select').value));
  $('#sheet-load').addEventListener('click', () => S.uploadToken && loadSheet(S.uploadToken, $('#sheet-select').value));
  $('#import-btn').addEventListener('click', () => $('#file-input').click());
  $('#file-input').addEventListener('change', e => { if (e.target.files[0]) importFile(e.target.files[0]); });
  $('#start-btn').addEventListener('click', startScan);
  $('#stop-btn').addEventListener('click', stopScan);
  $('#clear-btn').addEventListener('click', clearTab);
  $('#export-btn').addEventListener('click', exportTab);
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
  document.addEventListener('click', e => {           // close dropdown on outside click, then apply
    const dd = $('#action-dd');
    if (dd.open && !dd.contains(e.target)) { dd.open = false; applyFilters(); }
  });

  $$('.pill-tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));
  $$('.view-tab').forEach(b => b.addEventListener('click', () => switchKind(b.dataset.kind)));

  $('#exp-scope').addEventListener('change', () => {
    $('#exp-scanno-field').hidden = $('#exp-scope').value !== 'scan';
    if ($('#exp-scope').value === 'scan') loadScanList(true);      // the Scan# list must be current when it is needed
    updateSummaries();
  });
  $$('#export-body select').forEach(el => el.addEventListener('change', updateSummaries));
  $$('#exp-scope, #exp-format').forEach(el => el.addEventListener('change', () => saveSection('export', readExport)));
  $$('#cfg-1m, #cfg-5m, #cfg-60m, #cfg-lookback, #cfg-interval, #cfg-workers, #cfg-prevclose, #cfg-rsi, #cfg-lvlbuf, #cfg-lvlconfirm, #cfg-setups, #cfg-setupprox').forEach(el =>
    el.addEventListener('change', () => saveSection('scan_setup', readScanSetup)));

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

  // What you see while a panel is collapsed, so hidden settings are never a mystery.
  function updateSummaries() {
    const types = [$('#cfg-1m').checked && '1m', $('#cfg-5m').checked && '5m', $('#cfg-60m').checked && '60m'].filter(Boolean).join(' + ') || 'no timeframe';
    const n = S.lastState ? S.lastState.symbols : 0;
    $('#setup-summary').textContent =
      `${types} · lookback ${$('#cfg-lookback').value === '0' ? 'bands only' : $('#cfg-lookback').value + 'd'} · RSI ${$('#cfg-rsi').value}${$('#cfg-setups').checked ? ' · setups on' : ''} · every ${$('#cfg-interval').value}s · ${n} symbols`;

    const active = [
      $('#f-symbol').value.trim() !== '', $('#f-band').value !== 'All', $('#f-change-op').value !== 'none',
      $('#f-rsi-op').value !== 'none', $('#f-relvol-op').value !== 'none',
      $('#f-from').value !== '' || $('#f-to').value !== '', $('#f-level').value !== 'All', $('#f-openlow').value !== 'All',
      selectedActions().length !== ACTIONS.length && selectedActions().length !== 0,
    ].filter(Boolean).length;
    $('#filters-summary').textContent = active ? `${active} filter${active === 1 ? '' : 's'} active` : 'no filters active';

    const scope = $('#exp-scope').value;
    const scanNo = $('#exp-scanno').value;
    const scopeLabel = scope === 'filtered' ? 'filtered results'
      : scope === 'all' ? 'all data'
      : (scanNo ? `Scan #${scanNo}` : 'no scan selected');
    const fmtLabel = { ns: '.NS suffix', plain: 'plain symbol', nse: 'NSE: prefix' }[$('#exp-format').value];
    $('#export-summary').textContent = `${scopeLabel} · ${fmtLabel}`;
  }
  $$('#setup-body input, #setup-body select, .filters input, .filters select').forEach(el => {
    el.addEventListener('input', updateSummaries);
    el.addEventListener('change', updateSummaries);
  });
  $$('.act-check, #act-all, #act-none').forEach(el => el.addEventListener('click', updateSummaries));
  // Scan Setup fields (not the stock-list controls) push live to the server when
  // a scan is already running, so changes apply from the next scan pass.
  $$('#cfg-1m, #cfg-5m, #cfg-60m, #cfg-lookback, #cfg-interval, #cfg-workers, #cfg-prevclose, #cfg-rsi, #cfg-lvlbuf, #cfg-lvlconfirm, #cfg-setups, #cfg-setupprox').forEach(el =>
    el.addEventListener('change', pushScanConfigIfRunning));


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
      if (settings.filters) writeFilters(settings.filters);
      if (settings.export) writeExport(settings.export);
    } catch (_) { /* no saved settings, or the server is older - carry on with the defaults */ }
    updateSummaries();
  }

  // ------------------------------------------------------------- boot
  $('#cfg-prevclose').addEventListener('change', updateChangeNote);
  updateChangeNote();
  renderHead();
  updateActionSummary();
  updateSummaries();
  loadSources();
  loadScanList(true);
  loadSavedSettings().then(() => { updateActionSummary(); poll(); });   // restore Filters + Export first
})();
