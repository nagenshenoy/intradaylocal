# Intraday Breakout Scanner (Flask)

A browser-based version of the original Tkinter `IntradayBreakout.py`. It scans a list of
symbols on 5-minute and/or 60-minute candles and flags Bollinger Band breakouts, with RSI,
volume and previous-day-high context. The scan logic is unchanged; only the interface moved to the web.

## Quick start

```bash
pip install -r requirements.txt
python app.py
```

Then open <http://127.0.0.1:5000>.

Shortcuts that create a virtualenv and start the app for you: `run.bat` (Windows) or `./run.sh` (macOS/Linux).

1. **Load a stock list**, either way:
   - **Quick load watchlist**: pick one of the four sheets of the bundled `data/ScannerData.xlsx`
     (Nifty50, Nifty500, Smallcap500, NiftyTotalMarket) and click **Load**. No upload needed.
   - **Upload CSV / XLSX**: your own list, symbols in the first column. If a workbook has several sheets,
     a **Select sheet** dropdown appears; choose one and click **Load sheet**. The parsed workbook is kept on
     the server under a token, so switching sheets never needs a re-upload.
   - A header row is **optional and auto-detected** (`Symbol`, `Ticker`, ...). Headerless sheets, like the
     bundled ones, are read from the first row. Use Yahoo Finance tickers, e.g. `RELIANCE.NS`.
2. Pick 5 min and/or 60 min, set the options, click **Start scan** (top bar).
3. Watch the progress bar (**Scanning INFY.NS... 17/50**). Signals appear in the table the moment they are
   found, not at the end of the scan.
4. Filter, sort (click a column header), click a row for details, click a symbol to open TradingView,
   or use the **Export** panel to download a CSV for the active tab.

**Scan setup**, **Filters** and **Export** are collapsible (click the panel title). When collapsed they show
a one-line summary, and the open/closed state is remembered. Start/Stop stay in the sticky top bar either way.

### Export panel

- **Scope**:
  - **Filtered results (as shown in the table)** — exactly what the Filters panel and the active tab are
    currently showing.
  - **All data (this tab, ignoring filters)** — every signal recorded in the active tab, regardless of the
    Filters panel.
  - **Only one Scan#…** — a dropdown of every Scan# that has signals, newest first, each labelled with its
    time and signal count; ignores the Filters panel too.
- **Symbol format**: **With `.NS` suffix** (`ITC.NS`, as stored internally), **Plain symbol** (`ITC`), or
  **With `NSE:` prefix** (`NSE:ITC`) — handy for pasting straight into a TradingView or broker watchlist.

To replace the bundled lists, overwrite `data/ScannerData.xlsx` (it is re-read automatically when the file
changes) or point the `SCANNER_DATA` environment variable at another workbook.

The app listens on `127.0.0.1` only (this machine). Set the `PORT` environment variable to use a port other than 5000.

## What was ported

| Tkinter app | Flask app |
|---|---|
| Import CSV/XLSX dialog | Quick-load bundled sheets, upload with sheet picker |
| Fixed scan setup (stop to change it) | **Live setup updates**: change timeframes/lookback/interval/workers while running (see below) |
| 5m / 60m notebook tabs | Pill tabs (now 1m / 5m / 60m) |
| Lookback days, RSI lookback, scan interval | Same controls |
| Filters + "Apply Filters" | Same filters, evaluated server-side; Apply, Enter, or changing a dropdown re-applies them |
| Colour-coded text widget | Sortable table (green = Above Band, red = Below Band) |
| Clear / Export active tab | Same; export honours the active filters |
| Start / Stop | Same (background thread on the server), plus an automatic stop at 3:25 PM IST (see below) |
| High-volume flag | Removed |
| RSI-extreme "RSI>XD" column | Removed, along with the RSI-lookback config option it depended on |
| Flat, ever-growing results list | **Collapsible rows grouped by Scan#** (see below) |

Signal rules, RSI thresholds (80 for 5m, 75 for 60m, below 25 vs daily RSI), and the "New Signal / Continue N" tracking are the same as before.

### 1-minute timeframe

Tick **1 min scan** under Timeframes to add a 1 Minute tab alongside 5m and 60m. It uses the same rules,
Rel Vol, Prev Day High, Filters, Scan# grouping and CSV export as the other tabs, and the lookback setting
(0 = bands only, 1-10 days) works identically. Passes run in the order 1m, 5m, 60m. It is off by default.

Yahoo Finance only provides about 7 calendar days (roughly 5 trading days) of 1-minute data, so a
lookback of 6-10 days on the 1m tab is effectively capped at the history available. A 1-minute pass also
downloads far more candles per symbol, so expect it to be slower on large lists (consider more workers).

### Scan numbers

A Scan# is only used once a scan pass finds at least one signal. A pass with no signals does not consume
a number, so the sequence has no gaps (after scan 66, an empty pass is followed by another pass that is
also called 67, until one produces output). Each timeframe numbers its scans independently, and Clear
restarts a tab at 1. The "Last scan #" tile shows the most recent number that has signals.

### Lookback days (0 = Bollinger bands only)

`Lookback days` accepts **0 to 10** (default 2).

- **1-10**: a breakout needs the close beyond the band *and* beyond the highest high / lowest low of the
  previous N trading days of candles (N x 375 for 1-minute, N x 75 for 5-minute, N x 7 for 60-minute).
- **0 (bands only)**: no lookback comparison at all. **Above Band** = close above the upper Bollinger Band;
  **Below Band** = close below the lower band. Works for the 1-, 5- and 60-minute scans, and any
  candle of the session (including the first) can signal.

Because there is no high/low filter, lookback 0 produces noticeably more signals than 1 or more. Signals are
ordinary results: Filters, Scan# grouping, Continue-N tracking and CSV export treat them like any other.
Lookback can be changed live and applies from the next scan pass. Rows don't record which lookback produced
them, so if you change it mid-run, earlier and later Scan# groups use different rules.

### Rel Vol (replaces the old High Volume flag)

`Rel Vol = average volume of today's <interval> candles (9:15 AM through the current candle)
÷ average volume of the previous full trading day's <interval> candles`

The previous-day average is capped at one day's worth of candles for the interval - 375 minutes of
NSE trading (9:15 AM - 3:30 PM) ÷ the candle length, e.g. 75 candles for 5-minute, 7 for 60-minute.
Rel Vol shows as e.g. `2.20×` (green, above the previous day's average) or `0.45×` (red, below it); a
dash means there isn't a previous trading day in the fetched history to compare against yet. Filter on
it with `>`, `>=`, `<`, `<=` or `=` in the **Rel Vol** filter, in place of the old High Volume dropdown.

### Live Scan Setup updates

Scan Setup no longer needs Stop-then-Start to change. Edit any field (timeframes, lookback days,
scan interval, parallel fetches) while a scan is running and it's pushed to the server immediately.
The engine re-checks its settings **after every scan interval**, right before the next scan pass, and
scans in the usual order (5-minute first, then 60-minute) - so a change never interrupts a pass that's
already in progress; it always takes effect starting with the next one.

### Collapsible rows by Scan#

Results are grouped into a collapsible block per Scan#, newest first, each with a header showing the
scan time and an above/below signal count. Click a group's header to collapse or expand it, or use
**Expand all / Collapse all** above the table. Column sorting still works - it reorders rows within
each group, while the groups themselves always stay ordered by Scan# so recent results stay on top.

### Auto-stop at 3:25 PM IST

The scanner automatically stops itself 5 minutes before the NSE close (3:30 PM IST), so it isn't left
running against a closed market. The cutoff is checked **before every symbol and every second of the wait
between passes**, so a scan that is still running at 3:25 PM IST is cut off within moments - in the middle
of a pass if need be, and during the wait if it was between passes (a symbol whose download is already in
flight still completes). Passes that hadn't started never start. The status pill and a toast both say when
this happened ("Stopped: market close (3:25 PM IST) reached").

**Starting a scan is allowed at any time of day** (evening testing, catching up on a Sunday, ...). A scan
started after 3:25 PM simply runs; it only becomes subject to the cutoff once the clock has been seen before
3:25 PM - so if it is left running overnight, it is stopped at the next 3:25 PM if it is still running.

The **Time** column (and the Fetch errors timestamps) are also always IST, regardless of which timezone
your computer is set to.

In the **Action** column, **NEW** (a signal seen for the first time) blinks and fades so fresh signals stand out;
"Continue n" rows stay still. Operating systems with "reduce motion" switched on show it without animation.

### Change % and RSI period (Scan setup)

- **Change %: vs previous day's close** (checked by default). Checked: `(latest price - previous day's close)
  / previous day's close`. Unchecked: `(latest price - today's open) / today's open`, which is how earlier
  versions calculated it. If the downloaded data has no earlier session to take a previous close from, that
  one signal falls back to today's open.
- **RSI period** (default 14, allowed 2-100) sets the number of candles the RSI uses. The column and the CSV
  header are simply called **RSI**.
- Like the other Scan setup fields, both can be changed while a scan is running and apply from the next scan
  pass. Signals already shown keep the values they were calculated with.
- Every saved signal records the choices used (`Change_Basis` = `prev_close` or `open`, `RSI_Period`), so
  history stays unambiguous if you change them mid-day.
- The **-2 Week H/L** column was removed earlier, and the **Wk H/L** (previous week) column has now been
  replaced by **Prev Day High** - see below.

### Prev Day High

The **Prev Day High** column shows the highest price of the previous trading day (the latest session in the
data is "today" and the session before it is "previous" - so on a weekend, "today" is Friday and
"previous" is Thursday). It is
worked out from the candles already downloaded for the scan, so the old per-signal weekly download is gone
and scans do less network work. It **blinks and fades while it is above LTP** (price hasn't cleared
yesterday's high yet) and is steady once LTP is at or above it. It shows `-` if the downloaded data has no
earlier session (rare). The **Wk H/L** column, its Week H/L filter and
its CSV/database fields are removed; the CSV has a `PrevDayHigh` column instead.

### PDH / PWH levels

Two reference levels sit next to each signal: **Prev Day High (PDH)** and **Prev Week High (PWH)**, the highest
price of the **last completed Monday-Friday week** before the week of the latest session (so on a Monday it is
still last week's high). PWH comes from daily candles, downloaded **once per symbol per day and cached**, and
only for symbols that actually produce a signal - not one download per signal. A failed download is reported
under "Fetch errors" and retried on the next scan.

- **Level** column (Breakouts view): **PDH+PWH** (LTP above both - the strongest), **PDH** (only the day's high),
  **PWH** (only the week's high), or `-`. "Above" means strictly above the level.
- **Blinking:** the **PDH+PWH** tag blinks and fades **only the first time** a symbol is shown clearing both
  (the crossing moment) and is steady afterwards; PDH / PWH-only tags never blink. The **Prev Day High** and
  **Prev Week High** values blink while they are still above LTP. A toast also names the symbols that just
  cleared both (e.g. "TCS, INFY cleared both the previous day's and previous week's high"); it isn't shown for
  what was already on screen when the page loaded.
- **KPI card** "Above PDH+PWH" = distinct symbols that have cleared both in this tab; a **Level filter** (All /
  Any level / Both / PDH only / PWH only) is in the Filters card, on BackData too.
- This is an **annotation** of the Bollinger breakouts: it adds no rows and never changes which symbols are listed.
- Two optional refinements in **Scan setup > PDH / PWH levels**, both off by default:
  **Level buffer (%)** - LTP must be that % above the level to count (0 = just above); and **confirm over 2
  scans** - a cleared level is shown only once it has held on two scans in a row (a pass where the symbol is
  not a signal, or a pass that was stopped half-way, is handled so the count is never wrongly reset or kept).
- Level, PWH, EMA5 High, Headroom and OpenLow are saved to the database and are CSV columns (`PrevWeekHigh`, `Level`,
  `EMA5High`, `Headroom%`). Older database files are upgraded automatically; a `PrevWeekHigh` column left by an
  earlier version (it meant the same thing) is kept.

### Setups (EMA5 High)

A separate signal, off by default (**Scan setup > Setups (EMA5 High) > flag PDH/PWH setups**). A symbol is a
**setup** when all of these hold, on each scanned timeframe's own candles:

1. PDH **and** PWH are both above **EMA(5) High** (the 5-period EMA of the candle highs, latest candle);
2. the **nearer** of the two is within **Within (%)** above EMA(5) High (default **1%**);
3. LTP is still **below that nearer level** - price pressing up under resistance. Once LTP is through it, it is a
   breakout (the Level column), not a setup.

Setups are **listed apart** from the Bollinger breakouts, so a market-wide scan never floods the breakout
table: use the **Breakouts | Setups** switch above the table (BackData has it too). The Setups view shows
**Prev Day High, Prev Week High, EMA5 High and Headroom %** (how far above EMA5 High the nearer level is), an
amber **Setup** badge and the usual **Action** column; **NEW** (first time the setup forms) is the only thing that
blinks there. A symbol can have a setup row, then later a breakout row, in the same tab. They share Scan# numbers
and are saved to the database like other signals (`Band_Status` = `Setup`). The **Setups** KPI card counts distinct
symbols. Cost: setups need PWH for every symbol that passes the cheap tests (below PDH, PDH above EMA5 High) -
still one cached daily download per symbol per day, but for most of the list rather than only breakout symbols,
which is why it is a checkbox. Export "Filtered results" exports the list on screen; "All data" exports both.

### OpenLow

The **OpenLow** column (last column, in both Breakouts and Setups, on the Scanner and BackData pages) shows an
**OpenLow** tag on every row where **today's open equals today's low**: the stock opened at its low and nothing has
traded below the opening price since (judged on the latest session's candles, to the paisa; yesterday doesn't count).
Other rows show `-`. It is worked out on each scan, so a row saved earlier in the day keeps what was true then.

- **Open = Low** filter (Filters card, both pages): **All**, **OpenLow only**, **Not OpenLow**. It is remembered with
  the other filters. Rows saved by older versions have no OpenLow value and count as "Not OpenLow".
- It is in the CSV as the last column (`OpenLow` or blank), in the row detail popup, and in the database (`Open_Low`,
  1/0; added to older files automatically).

### Speed with long scans (why the page used to freeze)

After a scan has run for a while the table holds up to 1,000 rows, and the page used to put all of them in the browser
at once on every refresh, filter change and Breakouts/Setups switch, with every NEW pill and every blinking Prev Day /
Prev Week High cell animating forever (over a thousand animations at once). Measured in a real browser with a 4x
slower CPU: the page was **100% busy even when idle**, a view switch took 2-3 s and a filter change up to 12 s.
Now (same data, same conditions): **idle 2-3%**, view switches and filter changes about **0.3 s**, longest freeze
under 0.35 s. Nothing about scanning, signals, filters, exports or the database changed. What did:

- **The newest rows first, the rest as you scroll.** The table shows the newest ~100 table lines (rows plus scan
  headers) and a "N more rows" line; scrolling near the bottom (or clicking that line) loads the next batch. All 1,000
  rows are still there: sorting, grouping, Collapse/Expand all, the detail popup and the filters work on all of them.
  A refresh keeps as many rows as you had scrolled to. BackData works the same way, which matters with a large
  "Matching row number".
- **Only the newest ~60 rows blink.** Older NEW pills / levels keep their colours but stand still (it is the *number*
  of endless animations that hurts). The animations now change opacity only, with no animated glow, and run on their
  own compositor layer.
- **Gentler refreshing while a scan runs.** New signals refresh the table at most every 2 s, the Export Scan# list
  every 5 s, and the filter dropdowns apply 150 ms after your last click, so a burst of clicks is one request. Only
  one results request is ever in flight; anything asked meanwhile becomes a single follow-up with your latest choices,
  so requests can't pile up and an older answer can never overwrite a newer one.
- **The server no longer redoes all the work each time.** Each filter keeps a running result that only looks at rows
  that arrived since the last request (and starts over if the tab is cleared). A refresh costs about 6-13 ms whether
  the tab holds 20,000 or 300,000 rows (it was ~100 ms and growing); a brand-new filter costs one pass (~100 ms at
  300,000 rows). The Scan# list and the KPI counts are kept up to date as rows arrive, and BackData remembers what it
  read from the database until something is written. The answers are identical to filtering the whole list; the tests
  check that on random data, across clears, and with threads adding rows.

### Remembered settings

What you choose in the **Scan setup**, **Filters** and **Export** cards is remembered between sessions and
restarts, and restored when the page opens: Scan setup (timeframes, lookback, interval, parallel fetches,
Change % basis, RSI period) is applied when you change it; Filters are saved when you **Apply** (or change a
dropdown / reset); Export (scope and symbol format) is saved as you change it. The BackData page keeps its
own Filters and Export choices. They are stored in `data/settings.json` (created on the first change; set the
`SCANNER_SETTINGS` environment variable to put it elsewhere; delete the file to go back to the defaults).
Not remembered on purpose: the stock list, the BackData date/scan, and the single Scan# chosen for an export
(scan numbers start over on every run).

### Saved to SQLite

Every signal is written to a SQLite database as soon as it is found (in addition to showing in the table),
so you keep a history that survives restarts and **Clear tab**. The file is `data/scanner.db`, created on the
first signal; set the `SCANNER_DB` environment variable to put it somewhere else.

Table `signals`, one row per signal: `Date` (IST, `YYYY-MM-DD`), `Time` (IST), `Timeframe` (`1m`/`5m`/`60m`),
`Scan_No`, `Symbol` (as stored, e.g. `ITC.NS`), `LTP`, `Change_Pct`, `Change_Basis`, `RSI`, `RSI_Period`, `Band_Status`, `ActionType`,
`RelVol`, `PrevDayHigh`, `PrevWeekHigh`, `Level`, `LevelNew`, `EMA5High`, `Setup_Headroom`, `Open_Low`, plus an auto `id`.

```
sqlite3 data/scanner.db "SELECT Date, Time, Symbol, Band_Status FROM signals WHERE Date = '2026-01-05'"
```

- **Date** is also a new column in the results table, the signal detail popup and the CSV export (right
  before Time).
- Scan# restarts at 1 whenever the app restarts or a tab is cleared, so identify a scan in the database by
  `Date` + `Timeframe` + `Scan_No` (+ `Time`).
- A `scanner.db` created by an earlier version is upgraded automatically on first use: `RSI_14` is renamed to
  `RSI`, old rows get `RSI_Period` = 14 and `Change_Basis` = `open` (which is what they really were), and the
  retired weekly-level columns (`Week1_*`, `PrevWeek*`, `Week2_*`, `Prev2Week*`) are left in place, unused;
  `PrevDayHigh` is added (empty for old rows).
- A database problem (disk full, read-only folder...) never stops a scan: it is reported once under
  "Fetch errors" and the signals still appear in the table.

### BackData page

The **BackData** link in the header (or `http://127.0.0.1:5000/backdata`) opens a page for browsing the signals
saved in the database, with the same look as the scanner page:

- **Search parameters**
  - **Date** - a calendar; days that have saved signals are marked (hover a day to see its counts per
    timeframe). You can only fetch what exists, so unmarked days simply return nothing.
  - **Scan no** - filled in from the chosen date and timeframe tab, with an **ALL** option (each entry shows
    the scan's time and signal count).
  - **Matching rows** (dropdown, default **Oldest**) and **Matching row number** (default 1000, 1-20000) -
    when more rows match than the row number, Fetch loads the oldest or the newest ones. The table then says
    e.g. "Showing the oldest 1000 of 6688 matching rows". The limit applies after the filters, so filtering
    (or picking a single scan) is the way to reach the rest.
  - **Fetch** loads the saved signals; **Clear** resets the view (date, scan, table). Clear never deletes
    anything from the database.
- **Filters** - exactly the scanner page's filters (symbol, band, Change %, RSI, action type, Rel Vol,
  Scan # range), applied to the fetched data.
- **Export** - the same card as on the scanner page, for the saved data: **Scope** = *Filtered results*
  (every row the filters give for the date and scan you fetched - not limited by the row number), *All data*
  (the chosen date and timeframe, ignoring filters and scan) or *Only one Scan#* (a dropdown of that date's
  scans); **Symbol format** = `.NS` suffix / plain / `NSE:` prefix. *Filtered results* needs a Fetch first.
- **Output** - the same table as the scanner page with every column (Scan#, Date, Time, Symbol, LTP, Change%,
  RSI, Band, Action, Rel Vol, Prev Day High), the same Scan# groups, sorting and detail popup. The 1 / 5 /
  60 Minute tabs show how many signals the chosen date has in each timeframe; if the current tab has none on
  that date but another does, the page jumps to it.
- If the app was restarted during a day, Scan# starts over at 1, so choosing a Scan no for that date shows
  every scan that carries that number. Use ALL (or the Time column) to tell them apart.

## Small differences from the original

- **Change%** is measured against the *latest session in the data*, not `datetime.date.today()` (which the
  original used, raising an error and silently dropping every signal on weekends and holidays). What it is
  measured *from* is a Scan setup choice - see "Change % and RSI period" above.
- **Errors don't kill the scan.** A failed fetch for one symbol is counted in the "Fetch errors" KPI and the
  scan carries on. The original would crash its scan thread.
- **CSV export** has clean numeric columns (`PrevDayHigh`, `RelVol`, ...). The original
  wrote a duplicated `LTP` column relabelled `WeekHigh/Low`.
- **Duplicate symbols** are removed, and the header row is auto-detected instead of always being skipped, so a headerless list no longer loses its first symbol.
- **Rel Vol** replaces the old High Volume flag with a real number, the **RSI>XD** column and its
  RSI-lookback setting were removed as unnecessary, and the scanner **auto-stops at 3:25 PM IST** and
  supports **live Scan Setup updates** while running (all above) - the original Tk app had none of these.
- New **Parallel fetches** setting (default 1 = sequential, like the original). Raising it speeds up large
  lists, but too many parallel requests can trigger Yahoo rate limiting.
- The table shows the newest 1000 matching rows; the export always contains all of them.

## Project layout

```
app.py              Flask app + JSON API
sources.py          Bundled workbook, uploads, header detection
data/ScannerData.xlsx   Bundled watchlists (4 sheets)
scanner.py          Scan engine (indicators, breakout rules, filters, background loop) - no Flask dependency
storage.py          SQLite store (data/scanner.db, read back for BackData) + the remembered-settings file (data/settings.json)
templates/index.html     Scanner page
templates/backdata.html  BackData page (saved signals)
static/css/         design-tokens.css (dashboard design system) + app.css
static/js/app.js         Scanner page script
static/js/backdata.js    BackData page script
tests/              pytest suite using a fake data fetcher (no network needed)
sample_symbols.csv
```

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/state` | Status, live scan progress, counters, config, recent errors |
| GET | `/api/sources` | Bundled sheets (with symbol counts) and the latest multi-sheet upload |
| POST | `/api/load` | JSON: `{"source": "bundled" or <upload token>, "sheet": "Nifty50"}` |
| POST | `/api/import` | Upload symbol list (multipart `file`). Multi-sheet workbooks return `needs_sheet` + a token |
| POST | `/api/scan/start` | JSON: `scan_1m, scan_5m, scan_60m, lookback_days, scan_interval, workers` |
| POST | `/api/scan/config` | Same JSON as `/api/scan/start`; updates settings for a scan already running, applied from the next scan pass |
| POST | `/api/scan/stop` | Stop after the current symbol |
| POST | `/api/clear` | JSON: `{"tab": "5m"}` |
| GET | `/api/results` | Filtered rows, query: `tab, symbol, band, change_op, change_val, rsi_op, rsi_val, action_types, high_vol, level, openlow, kind, scan_from, scan_to` (`level`: `All`\|`Any`\|`Both`\|`PDH`\|`PWH`; `openlow`: `All`\|`Yes`\|`No`; `kind`: `all`\|`breakout`\|`setup`); also returns `both` and `setups` KPI counts |
| GET | `/api/settings` | Remembered Scan setup / Filters / Export values |
| PUT | `/api/settings/<section>` | Save one section (`scan_setup`, `filters`, `export`, `backdata_filters`, `backdata_export`) as a JSON object |
| GET | `/api/backdata/export` | CSV of saved signals: `tab`, `date`, `scan_no` (number or `all`), `symbol_format`, plus the filter query for the filtered scope |
| GET | `/api/scans` | Distinct Scan# values for a tab (`tab`), newest first, each with its time and signal count — powers the Export panel's Scan# dropdown |
| GET | `/backdata` | The BackData page |
| GET | `/api/backdata/dates` | Every date with saved signals, with counts per timeframe (marks the calendar) |
| GET | `/api/backdata/scans` | `tab`, `date` (`YYYY-MM-DD`): scan numbers saved for that day (newest first, with time and count) and per-timeframe counts |
| GET | `/api/backdata/results` | `tab`, `date`, `scan_no` (number or `all`) plus the same filter query as `/api/results` plus `row_order` (`oldest` default \| `newest`) and `row_limit` (default 1000, max 20000); same response shape |
| GET | `/api/export` | Same query as `/api/results`, plus `symbol_format` (`ns` \| `plain` \| `nse`); returns CSV |

## Notes

- Scan state lives **in memory in one process** - run it with `python app.py` (or `run.sh` / `run.bat`).
  It is a local, single-user tool with no authentication and only listens on `127.0.0.1`.
- Data comes from Yahoo Finance through `yfinance` and may be delayed. This is not investment advice.
- Run the tests with `pip install pytest && pytest`.
