### This is all AI slop done as an experiment

# Bazaar Tracker

Collects Hypixel SkyBlock Bazaar data from the public API
(`https://api.hypixel.net/v2/skyblock/bazaar`, no API key needed) into a
SQLite timeseries, and serves a local web page that graphs it live.

Pure Python standard library. Needs Python 3.9 or newer, nothing to install.

## Quick start

```bash
# take one snapshot to check it works
python -m bazaar_tracker collect --once

# keep collecting every snapshot (about every 20 s). Ctrl+C to stop.
# Prunes data older than 7 days every hour.
python -m bazaar_tracker collect

# in a second terminal: the live web page at http://127.0.0.1:8000/
python -m bazaar_tracker serve
```

All commands take `--db PATH` (default `bazaar.db` in the current folder).
Run `collect` and `serve` against the same file.

## The web page

* **Product list**: every Bazaar product with its current buy order, sell offer,
  margin, margin %, weekly insta-buys and insta-sells, estimated profit/day, and
  time at top before being undercut (sell offers) or overbid (buy orders) over the
  last 24 hours. Hover those cells for the counts behind them.
* **Current / 24h average switch** above the list: flips the columns tagged
  `now` (buy order, sell offer, margin, margin %, insta-buys/wk, insta-sells/wk,
  profit/day) between their latest value and their mean over every snapshot in the
  last 24 hours. Sorting follows what's shown. Margin, margin % and profit/day are
  averaged per snapshot, so they match the graphs. Columns tagged `24h` are always
  24-hour figures.
* **Expected profit/day** (tagged `24h`): an estimate of what you'd actually make
  flipping the item, set by two inputs above the list:
  * **Relist every** (default 300 seconds): how often you check and relist at the top.
  * **Risk caution** (default 1 std dev): how far below the average margin to plan for.
  * **Skip items whose buy order is below __% of the sell offer** (default 5%): books
    whose 24h weighted buy order is below this share of the weighted sell offer show
    n/a in both estimate columns (hover for the actual ratio). This catches token bids,
    like a 1.6-coin buy order against an 80k sell offer.
* **Return per coin/day** (tagged `24h`): how hard each coin works when capital is
  the limit, using the same two inputs.
  Click a column header to sort by it (click again to reverse). Type in the box
  to filter by product name. Products missing a value sort last.
* **Graphs** for the selected product (click a row, or use the arrow keys):
  buy order and sell offer, margin, margin %, volume, estimated profit/day, and
  time at top before being beaten, over all stored history. Hover a graph to read
  exact values.
* **Live updates**: the page checks for a new snapshot every 10 seconds and
  updates the list and graphs when one arrives.

`serve` options: `--port 8000`, `--host 127.0.0.1`, `--tax 1.25`.

## How the numbers are worked out

* **Buy order** = highest open buy order. **Sell offer** = lowest open sell offer.
* **Margin** = sell offer × (1 − tax) − buy order. Tax defaults to 1.25%.
* **Margin %** = margin ÷ buy order × 100.
* **Volume** = items insta-bought and insta-sold over the last 7 days (Hypixel's figures).
* **Profit/day** = margin × min(insta-buys/week, insta-sells/week) ÷ 7. This is a rough
  ceiling: it assumes you could fill every trade on the slower side at the current margin.
* **Time at top before being beaten** follows the best price from snapshot to snapshot.
  If the next best sell offer is lower, the old one was undercut. If it is higher, the
  old one was filled or cancelled: its time at the top counts, but it isn't an undercut.
  Buy orders work the same way, mirrored (a higher next bid = overbid). Gaps over 90 s
  (collector not running) aren't counted. Expected time = time at top ÷ times beaten
  (1 ÷ the rate). The list uses the last 24 hours, the graph a rolling 1-hour window.
  It's a lower bound on how fast you get beaten: two undercuts inside one 20 s
  snapshot look like one. "none seen" means it stayed on top the whole time observed.

* **The two estimate columns use Hypixel's weighted prices** (`quick_status` buyPrice /
  sellPrice: volume-weighted over the top ~2% of each book), so one tiny token order
  barely moves them. Margin, Margin %, Profit/day and the graphs still use the best
  buy order and sell offer, which is what you'd actually place at.
* **Expected profit/day** = (μ − caution × σ) × V × top share, where
  * μ, σ = mean and standard deviation of the per-snapshot weighted-price margin over 24 hours
    (caution 0 = average margin, 1 ≈ a bad hour, 2 ≈ close to the worst seen);
  * V = min(24h-average insta-buys, insta-sells) per week ÷ 7;
  * top share = (1 − e^(−λR)) ÷ (λR): the expected share of the time your order is
    at the top if undercuts arrive at rate λ (from the time-at-top data, last 24h)
    and you relist every R seconds. The smaller of the two sides is used.
  Hover a cell to see the numbers that went into it.
* **Return per coin/day** = (risk-adjusted margin ÷ 24h-average weighted buy order) × flips per day.
  * Your fill rates: buy orders fill from insta-sells and sell offers from insta-buys,
    each times that side's top share (as above), in items per second.
  * Order size q = max(1, what the slower side fills in one relist interval, rounded up).
  * Holding time H = q ÷ buy fill rate + q ÷ sell fill rate (coins are tied up from
    placing the buy order until the sell offer fills). Flips per day = 1 day ÷ H.
  Busy items cycle about every 2R, so they rank mostly by margin %; thin items take
  longer per cycle and drop. Hover a cell for q, H and the margin % per flip.

## Polling

Hypixel publishes a new Bazaar snapshot about every 20 seconds. A fixed 20 s timer
drifts against their clock and eventually skips one, so instead each poll is timed
for about 2 s after the next expected update and retried every 2 s until it shows up.
`--interval 60` captures every third snapshot instead.

## Nix

```bash
nix run . -- collect --once        # run without installing
nix run . -- serve                 # the web page
nix build                          # ./result/bin/bazaar-tracker (runs the tests too)
nix develop                        # shell with python3 + sqlite
nix profile install .              # put bazaar-tracker on your PATH
```

The first run creates `flake.lock`; commit it if you put this in git. The
package source is limited to the code files, so a big `bazaar.db` in this
folder is never copied into the Nix store.

## What gets stored

| table | what |
|---|---|
| `products` | product id lookup (`ENCHANTED_DIAMOND` -> 17) |
| `snapshots` | one row per API update stored (`ts` = API `lastUpdated`, seconds) |
| `quotes` | the timeseries: one row per product per snapshot (pruned after `--retain-days`, default 7) |
| `spells` / `spell_state` | finished / still-open stretches of one price at the top of each side of the book |
| `avg_state` | running sums behind the 24h averages, updated as each snapshot arrives |

Hypixel's field names are backwards from what you'd expect, so they are
translated on the way in:

* `insta_sell` = highest buy order (top of `sell_summary`).
* `insta_buy` = lowest sell offer (top of `buy_summary`).
* `buy_price_avg` / `sell_price_avg` = Hypixel's `quick_status` weighted averages.
* `buy_moving_week` / `sell_moving_week` = items insta-bought / insta-sold in the last 7 days.

## Disk use

The API updates about every 20 seconds and lists ~2,260 products. Each
snapshot is about 170 KB in SQLite, so capturing every snapshot is about
735 MB per day, or roughly 5 GB with the 7-day retention.
Lower it with `--retain-days 2` (about 1.5 GB) or `--interval 60`.

## Tests

```bash
python -m unittest -v
```
