# This is all AI slop done as an experiment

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
# Keeps everything; add --retain-days N to delete data older than N days every hour.
python -m bazaar_tracker collect

# auction house: one full scan + the sales that just ended, every ~60 s. Ctrl+C to stop.
python -m bazaar_tracker ah-collect

# in another terminal: the live web pages at http://127.0.0.1:8000/
# (Bazaar at /, auction house at /ah, crafts & forge at /crafts, shard fusion at /fusion)
python -m bazaar_tracker serve
```

All commands take `--db PATH` (default `bazaar.db`) and `--ah-db PATH` (default
`auctions.db`), both in the current folder. Run the collectors and `serve` against
the same files.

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
  time at top before being beaten. Pick the time range above the graphs (1h, 24h,
  7d, 30d or All). When a range holds more snapshots than the graph is pixels wide,
  each point covers a time bucket and is drawn from its minimum to its maximum;
  past about 40 days per graph width the buckets come from hourly summaries, where
  margin, margin % and profit/day are hourly means (they depend on `--tax`, so
  their min/max can't be stored). Hover a graph to read the values (min – max for
  a bucket).
* **Live updates**: the page checks for a new snapshot every 10 seconds and
  updates the list and graphs when one arrives.

`serve` options: `--port 8000`, `--host 127.0.0.1`, `--tax 1.25`,
`--password-file FILE`.

## Password

Every page and API endpoint needs a login. The password is read from
`--password-file FILE` if given, else the `BAZAAR_TRACKER_PASSWORD` environment
variable, else it is `greg`. Change it by restarting `serve` with a new value.

* Logging in at `/login` sets a session cookie (`HttpOnly`, `SameSite=Strict`) that
  lasts 7 days from login. Sessions are kept in memory, so restarting `serve` logs
  everyone out. `/logout` ends the session.
* Failed logins are rate limited, also in memory. Per client IP the first 5 failures
  are free; after the n-th failure the IP is locked out for min(2^(n−5), 900) seconds.
  A successful login resets the count. Across all IPs at most 100 failures per rolling
  hour are allowed; past that every login (including the right password) is refused
  until the hour slides on. Refused attempts get `429` with `Retry-After`.
* The server speaks plain HTTP, so on a network the password and cookie travel
  unencrypted, and `greg` is easy to guess. Use a long random password if the page is
  reachable from outside your machine.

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

## Auction house (`ah-collect`, page `/ah`)

Every time Hypixel refreshes its auction cache (about once a minute) the collector
fetches `auctions_ended` (sales from the last ~60 s, so it has to be polled every
minute) and then all ~46 pages of `auctions`. Pages are cached separately by Hypixel's
CDN, so around a refresh some can come back one update behind; only those pages are
fetched again until every page shows the same `lastUpdated`. A full scan is about
60 MB of download (the item data is already compressed, so HTTP gzip barely helps):
roughly 86 GB/day.

**Which listings count as the same item.** Each item's NBT is decoded and turned into a key:

* pets: type + rarity + level bucket (1, 2–99, 100, 101–199, 200), e.g. `PET;SCATHA;LEGENDARY;100`;
* enchanted books holding one enchantment: `ENCHANTED_BOOK;ULTIMATE_WISE;5`;
* everything else: the SkyBlock id plus stars and recombobulation, e.g. `HYPERION;S5;R`.
  Reforges, enchantments, gems and so on are ignored.

**The list** (Items tab) has, per key: lowest BIN, 2nd-lowest BIN, active listings, and
over the last 24 hours: median sale price, new listings/h, sales/h, unsold removals/h,
sell-through = sales ÷ (sales + unsold removals), and median time to sell (listing start
to sale). Rates are per hour of *observed* time: stretches where the collector wasn't
running are left out of both the counts and the hours.

* A *new listing* is one first seen in a scan whose start time is at most 150 s before it
  (so listings already up when the collector starts don't count as new).
* An *unsold removal* is a listing that disappears without appearing in `auctions_ended`
  (expired or cancelled). If it turns up in `auctions_ended` later it is switched to sold.
  Listings that disappear across a collector gap are marked unknown and not counted.
* Median time to sell only uses sales whose listing was seen in a scan, so items listed
  and sold within the same minute are missing from it.

**Graphs** for the selected key: lowest and 2nd-lowest BIN (step lines) with the hourly
median sale price, active listings, and sales / new listings / unsold removals per hour.

**Underpriced listings** tab: every active BIN listing with

* value V = min(24h median sale price, lowest BIN among the *other* listings of the key).
  A key with no sales in the last 24 hours has no value, so a lone overpriced listing can't
  set it (this also applies to AH outputs on the crafts page);
* profit = V after AH fees − price, where the fees are the BIN listing fee (1% below 10M,
  2% below 100M, 2.5% from 100M) and the 1% collection tax above 1M (which never takes you
  below 1M). Duration fees are ignored. Derpy's quadrupled tax is not modelled;
* shown when profit ≥ *Min profit* coins, profit ÷ price ≥ *Min profit %* and the key
  sells at least *Min sales/day*. Click the auction cell to copy `/viewauction <id>`.

Only BIN listings are considered. Hypixel's cache is about a minute old, so mods will have
taken most real bargains before they show up here.

## Crafts & forge (page `/crafts`)

Recipes come from the community [NotEnoughUpdates item repo](https://github.com/NotEnoughUpdates/NotEnoughUpdates-REPO)
(the Hypixel API has none). `serve` downloads it on first use, keeps only what it needs
in `neu-recipes.json` next to the database (`--cache-dir` to change), and refreshes it
daily. *Crafts* are crafting-table recipes; *Forge* recipes are listed separately with
their forge time.

For a recipe making n of item o from q_j of each ingredient j:

* profit/craft π = n × sell(o) − Σ q_j × cost(j);
* crafts/day = min(sell volume of o per day ÷ n, min over bought items l of volume_l per day ÷ Q_l),
  where Q_l is how much of l one craft finally uses; profit/day = π × crafts/day;
* forge only: profit per forge hour = π ÷ forge time in hours (Quick Forge ignored).

| | Instant | Patient |
|---|---|---|
| Bazaar ingredient | lowest sell offer (volume: insta-buys) | highest buy order (volume: insta-sells) |
| Bazaar output | highest buy order × (1 − tax) (volume: insta-sells) | lowest sell offer × (1 − tax) (volume: insta-buys) |
| AH ingredient | lowest BIN (volume: sales) | same |
| AH output | V (as above) after AH fees (volume: sales) | same |

An ingredient sold on both markets is bought where it's cheaper. A recipe is listed under
the market its output sells on (Bazaar if it's a Bazaar product, else AH). Only recipes
with π > 0 and every ingredient buyable are shown, and of those only recipes with at
least *Min crafts/day* crafts per day (default 0.1, which hides the ones that can't sell).

**Multi-level** replaces each item's cost with the cheapest way to get it,
c(i) = min(buy(i), min over crafting recipes r → i of Σ q_rj c(j) ÷ n_r), solved as a least
fixed point by repeated relaxation (recipe cycles like block ↔ 9 items are fine because
every cost is positive). The detail panel lists which ingredients get crafted.

**Player filter.** Enter a username to only show that player's unlocked recipes (with a
profile picker). This needs a Hypixel API key: set `HYPIXEL_API_KEY` or pass
`--api-key-file FILE` to `serve`. Usernames are resolved with Mojang's API. Checked:
collection tiers (co-op totals, and the tiers the game has recorded), slayer levels
(from slayer XP) and Heart of the Mountain tier (from HotM XP). Other requirements
(museum, boss collections, skills, …) can't be checked, so those recipes are shown with
an *unverified* tag, as are collection requirements when the player's collections API
setting is off. Recipes with no listed requirement count as unlocked.

## Shard fusion (page `/fusion`)

Lists every profitable shard fusion. Neither the Hypixel API nor the NEU repo has fusion
recipes, so they come from `fusion-data.json` in the latest
[SkyShards-Parser](https://github.com/Campionnn/SkyShards-Parser) release (MIT), which derives
all ~131k recipes from the wiki's fusion rules and checks itself against the wiki. `serve`
downloads it together with NEU's `constants/attribute_shards.json`, caches both in
`fusion-data.json` next to the database (`--cache-dir` to change) and refreshes daily.
Shard prices are the Bazaar products `SHARD_*` from the snapshots `collect` already stores.

**Checks.** Every download is checked before use; any failure rejects it and the previous
copy stays in use (the page says so):

* each shard's ID prefix matches its rarity, and its fuse amount follows the family rule
  (1 for Chameleon, 2 for Reptile / Amphibian / Elemental, and Axolotl, which the wiki
  counts as Amphibian; 5 otherwise);
* each shard's ID and rarity match NEU's shard list for the same Bazaar product;
* every recipe makes 1 or 2 shards, uses known shards, never outputs one of its inputs,
  and no input pair has more than 3 outputs.

Shards missing on one side (in NEU or on the Bazaar but not in the data, or the reverse)
and family differences from NEU are shown as warnings on the page. `bazaar-tracker
fusion-check` runs the checks from the command line and compares the data with
[Coflnet's fusion flips](https://sky.coflnet.com/fusion) (`--no-coflnet` to skip).

**Numbers.** For a recipe r with inputs a, b, output o and listed quantity n_r, fuse amounts
f_a, f_b, tax t and Pure Reptile chance ρ:

* N_r = n_r × (1 + ρ) if a or b is a Reptile family shard (Chameleon included), else n_r;
* cost C_r = f_a c(a) + f_b c(b) (a = b uses f_a + f_b of it); revenue R_r = N_r s(o)(1 − t);
* profit/fusion = R_r − C_r, profit % = 100 × profit ÷ C_r;
* fusions/day = min(sell volume of o per day ÷ N_r, min over bought shards l of
  volume_l per day ÷ Q_l), profit/day = profit/fusion × fusions/day.

Prices and volumes per mode are as on the crafts page (Bazaar rows of the table above).
An empty side of the book (no price) means the shard can't be bought or sold there. Only
recipes with positive profit and at least *Min fusions/day* (default 0.1) are listed.

* **Per output / Per recipe.** Per output (the default) shows each output shard's best
  recipe by profit/day; ▸ expands up to 10 other profitable recipes for it. Per recipe
  lists them all.
* **Multi-step** costs each shard at the cheaper of buying and fusing it,
  c(x) = min(buy(x), min over recipes r → x of (f_a c(a) + f_b c(b)) ÷ N_r), a least fixed
  point found by worklist relaxation (a shard's cost must improve by more than 1e-9
  relative, at most 200 times per shard). A loop of recipes is only used if it gains
  shards, so the costs stay finite. The amounts Q_l of each bought shard solve the linear
  system of the chosen recipes, so loops are counted exactly. The detail panel lists what
  gets fused along the way and what gets bought.
* **Hide thin markets below X %** treats shards whose 24h weighted buy order is below X %
  of the weighted sell offer (the Bazaar page's ratio; no weighted prices = thin) as not
  tradeable. In multi-step mode such a shard can still be fused as an intermediate.
* **Pure Reptile** is a % input. *Look up* fills it from a player's profile (needs the
  Hypixel API key, as on the crafts page): `attributes.stacks.pure_reptile` is the number of
  Crocodile shards syphoned, the level is how many of NEU's cumulative thresholds for its
  rarity that reaches (Rare: 1, 3, 6, 9, 13, 17, 22, 28, 36, 48), and the chance is 2 % per level.
* **History.** Selecting a row charts that recipe (its current inputs, or in multi-step mode
  its current bought shards, and output) priced at every stored snapshot: profit/fusion,
  profit %, fusions/day and profit/day, with the Bazaar page's ranges. Ranges whose points
  are an hour or more apart use hourly mean prices.

The page reloads its list every 60 s (the patient list is large).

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

## What gets stored (Bazaar, `bazaar.db`)

| table | what |
|---|---|
| `products` | product id lookup (`ENCHANTED_DIAMOND` -> 17) |
| `snapshots` | one row per API update stored (`ts` = API `lastUpdated`, seconds) |
| `quotes_hot` | the timeseries for the current hour: one row per product per snapshot, clustered by time so each snapshot is appended in one place |
| `quotes_hour` | every finished hour, one row per product: all its snapshots packed column by column and zlib-compressed (lossless, ~12x smaller) |
| `hour_stats` | per product and hour: the sums behind the 24h averages and the min/max of the graphed series (for long graph ranges) |
| `spells` / `spell_state` | finished / still-open stretches of one price at the top of each side of the book (finished ones kept 25 h: only the last 24 h are used) |
| `avg_state` | running sums behind the 24h averages, updated as each snapshot arrives |

Everything is kept forever unless `collect` is given `--retain-days N` (or you run
`prune --retain-days N`).

Older databases are upgraded automatically the first time any command opens them
(a one-off that took ~45 s for 25 hours of data, then a `VACUUM` to return the
freed space). Stop running collectors from the old version before upgrading.

Hypixel's field names are backwards from what you'd expect, so they are
translated on the way in:

* `insta_sell` = highest buy order (top of `sell_summary`).
* `insta_buy` = lowest sell offer (top of `buy_summary`).
* `buy_price_avg` / `sell_price_avg` = Hypixel's `quick_status` weighted averages.
* `buy_moving_week` / `sell_moving_week` = items insta-bought / insta-sold in the last 7 days.

## What gets stored (auction house, `auctions.db`)

Storage is diff-based, because almost every listing is unchanged from one scan to the next.

| table | what |
|---|---|
| `keys` | item key lookup and display name |
| `scans` | one row per stored scan (`gap` = 1 if the collector had been off) |
| `listings` | one row per auction: inserted when first seen, updated once when it disappears (`closed`, `last_seen`, `outcome` sold / unsold / unknown). Unchanged listings cost nothing per scan. |
| `sales` | every sale from `auctions_ended` |
| `agg` | lowest BIN, 2nd-lowest BIN and listing counts per key, written only when one of them changes (a step function), plus a full row after a collector gap |
| `agg_state` | the current value per key |

`ah-collect` keeps everything unless given `--retain-days N`, which prunes data older
than N days every hour; the aggregate value in force at the cut-off is kept.
`ah-prune --retain-days N` does it by hand. Auction uuids are stored as 16-byte blobs
(older databases are converted automatically on first open).

## Disk use

The API updates about every 20 seconds and lists ~2,260 products. Packed hours
take ~5.7 bytes per product per snapshot, plus ~11 MB/day of hourly summaries:
about 65 MB per day, or ~24 GB per year. A snapshot writes ~0.7 MB to the
SQLite WAL (one ~45 MB write when an hour is packed), against ~14 MB per
snapshot when every product's row went to a different page.

The auction house database grows by the new listings (~385k/day, ~140 bytes each
with indexes) and sales, plus the aggregate rows that changed (about 5% of ~4,300
keys per scan in testing): roughly 20 GB per year.

## Tests

```bash
python -m unittest -v
```
