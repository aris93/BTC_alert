# BTC crash-rebound + breakout alerts for 1–3 day alt trades

`monitor.py` is a Python program with no dependencies beyond the standard library. It checks BTC and 7 large alts and emails you (and pushes through ntfy) when:

* a BTC crash has passed and the rebound has started (the "green dot"), or
* BTC breaks out of a quiet range on a confirmed daily close.

It runs free on GitHub Actions every 15 minutes. Every threshold and every number quoted in an alert comes from `research_alts.js` (Binance data, Aug 2017 → 8 Dec 2026). Not financial advice: these are measured hit rates on small samples, not guarantees.

## Status (14 Dec 2026)

* **Runs on GitHub Actions** in the repo `BTC_alert`, workflow `btc-capitulation-monitor`, every 15 minutes, day and night. Every price check, every alert and the saved state are on GitHub.
* **Started by this laptop:** GitHub's own timer fires only a few times a day for this repo, so the laptop task "BTC monitor GitHub clock" starts a run every 15 minutes (see "On this PC"). The laptop must be on, plugged in and signed in; a locked screen is fine. While it is off, asleep or out of battery, only GitHub's rare own runs check anything.
* **Alerts:**
  * Email to your Gmail, sent from Gmail with an app password. High-priority alerts are marked important.
  * The ntfy app (topic in the repo secrets).
* **The 4 Dec crash:**
  * `CRASH-SETUP` came 4 Dec 23:00 UTC at $46,019.
  * `REBOUND-BUY` came 5 Dec 18:00 UTC at $44,411.
  * `REBOUND-FAILED` stays armed until the episode closes: it fires on a BTC 1h close below $41,328. The episode closes 7 days after BTC last met the crash condition (3-day or 14-day return ≤ −20%), and no new `CRASH-SETUP` comes before that.
* **The Windows task that checked prices on this laptop ("BTC capitulation monitor") was removed on 14 Dec 2026**, so it can't be switched on next to GitHub by mistake: both together would send every alert twice. "To switch back to the laptop" under "On this PC" brings it back.

## Alerts

| alert | rule | when it fires |
|---|---|---|
| `CRASH-SETUP` (low priority) | BTC 3-day return ≤ −20% **or** 14-day return ≤ −20% (last completed 1h close vs daily closes) | heads-up only, do not buy |
| `REBOUND-BUY` (the green dot) | after a setup: BTC 1h close ≥ +3% above its lowest 1h close since the setup **and** median of 7 alts (ETH SOL XRP DOGE ADA LINK AVAX) ≥ +5% above their own lows | crash over for BTC *and* alts, bounce started |
| `REBOUND-FAILED` | after a BUY: a BTC 1h close below the post-setup low | exit signal; no second BUY for that crash |
| `BREAKOUT` | on the completed daily candle: 21-day close range ≤ 15%, close ≥ 2% above that range's high, quote volume ≥ 1.5× its 20-day average, close above the 200-day average | at the first run after 00:00 UTC (confirmed on the close, never intraday) |
| `BREAKOUT-FAILED` | a daily close back below the old range high within 3 days | exit signal |
| `MONITOR-DOWN` / `MONITOR-OK` | no exchange answered for 4 runs in a row (~1 h) / data is back | |

**Cadence:**
* Full checks run every 4h, 2h, 1h, 30m or 15m as BTC approaches the crash condition:
  * 3-day return ≤ −6/−10/−15/−20%;
  * 14-day return ≤ −8/−12/−15/−20%.
* Every 15 min while waiting for the rebound.
* Every 30 min for 72 h after a BUY.
* A full check on the first run of each UTC day.
* A price tripwire forces a full check between scheduled ones: a drop of 4% down to 2% since the last full check, depending on the level.
* A run up to 5 minutes before a check is due does that check, because runs come every 15 minutes, a few seconds early or late. (Until 9 Dec 2026 a run even a second early skipped it, and a third of the checks came 15 minutes late.)

**Data:** Binance → data-api.binance.vision → Kraken → Coinbase → Bitstamp. GitHub's US runners get HTTP 451 from Binance. A source whose newest candle is stale is skipped.

**Delivery:**
* Each send is tried 3 times.
* An alert that still fails is kept in the state file and re-sent on each later run for 24 h, marked "delayed".

## Results

Alts are the 7 above, and each alt × event is one trade. Outcomes are over the next 72 h. A 4h/1h bar that hits both the target and the stop counts as a loss.

### 1. Which crash definition (buying at the alert-day close)

| trigger | alerts/yr | last 12 months | alts +5% in 3 d | +5% before −5% | +5% before −10% | median worst dip | median 24 h |
|---|---|---|---|---|---|---|---|
| random day | — | — | 46% | 40% | 44% | −5% | 0% |
| 20% in 3 d | 1.1 | 5 Feb, 4 Dec | 95% | 23% | 61% | −10% | +12% |
| 20% in 7 d | 2.1 | 5 Feb, 4 Dec | 90% | 50% | 76% | −9% | +5% |
| 20% in 14 d | 2.5 | 5 Feb, 6 Jun, 18 Nov, 4 Dec | 79% | 43% | 68% | −9% | +4% |
| 15% in 3 d or 20% in 7 d | 2.6 | 5 Feb, 4 Dec | 88% | 54% | 77% | −9% | +6% |
| **20% in 3 d or 20% in 14 d (deployed setup)** | **2.6** | **5 Feb, 6 Jun, 18 Nov, 4 Dec** | **79%** | **43%** | **68%** | **−9%** | **+4%** |

### 2. Why the BUY waits for the green dot (23 crash setups since 2017, 1h bars)

| entry | median hours after setup | alts +5% in 3 d | +5% before −5% | +5% before −10% | median worst dip | median 24 h |
|---|---|---|---|---|---|---|
| at the crash trigger itself | 0 | 59% | 10% | 41% | −12% | −1% |
| **BTC +3% & alts +5% off lows (deployed)** | **16** | **78%** | **68%** | **72%** | **−5%** | **+2%** |
| alts +5% only | 14 | 77% | 71% | 73% | −5% | +2.5% |
| BTC +3% only | 14 | 76% | 61% | 67% | −6% | +2% |
| BTC +5% & alts +5% | 16 | 70% | 63% | 67% | −5% | +2% |
| BTC +3% & alts +8% | 23 | 68% | 61% | 65% | −5% | +1% |
| BTC +8% (the earlier "green dot", `REBOUND`) | 31 | 59% | 47% | 52% | −5% | −1% |

* Waiting a little is what fixes the drawdown (−12% → −5%), so a tight −5% stop works. Waiting longer gives away the pop.
* BTC made a new post-setup low within 7 days after 13/23 BUYs → `REBOUND-FAILED`. Re-entering on a second bounce after such a failure was poor (+5% before −5%: 40%, worst dip −14%), so the monitor does not re-arm.
* The thresholds were picked from this 19-combination grid on the same 23 events. Neighbouring settings score similarly, so the conclusion (enter on an early joint bounce) is robust. The exact 3%/5% is tuned in-sample.

### 3. Breakout

| rule | alerts | alts +5% in 3 d | +5% before −5% | +10% within 7 d | median worst dip |
|---|---|---|---|---|---|
| plain: close above a ≤10% 21-day range | 38 | 45% | 40% | — | −4% |
| **deployed: range ≤15%, close ≥2% above, volume ≥1.5×, above 200-day MA** (in-sample) | 20 | 72% | 65% | 57% | −3% |
| **walk-forward**: each year 2020–26 pick the best of 72 variants on prior years only, apply to that year | 33 | 56% (18/33 events) | — | — | — |
| random day | — | 45% (2020–26) | 40% | 37% | −5% |

* **Honest estimate for the deployed rule:** between the 56% out-of-sample and the 72% in-sample figure. The yearly pick kept changing, which is what overfitting looks like. Treat breakouts as the lower-conviction alert.
* **"Verified, not a false alarm":**
  * The alert only uses the completed daily close.
  * Waiting for one more daily close above the range did not help: 55% vs 55% of events out-of-sample (exploratory run, not in `research_alts.js`). It also costs a day of the move.
  * Only 1 of 20 breakouts closed back below the range within 3 days (13 Aug 2025; alts +2%). `BREAKOUT-FAILED` reports that case.

### 4. Replays of this monitor on real data (`replay.py`, every 15 min, state on disk)

| alert | time (UTC) | BTC |
|---|---|---|
| BREAKOUT (19 Aug candle) | 20 Aug 2026 00:00 | $69,335 → alts' median 3-day peak +23% |
| BREAKOUT (21 Sep candle) | 22 Sep 2026 00:00 | $86,620 → +3% (a dud) |
| CRASH-SETUP | 4 Dec 2026 23:00 | $46,019 |
| **REBOUND-BUY** | **5 Dec 2026 18:00** | **$44,411** (BTC +7.5% off $41,328; alts median +5.9%) |

After the 5 Dec BUY, to 8 Dec 11:00 (66 h):
* Alts' median best was +8.9% and median worst −2.2%.
* 6 of the 7 alts reached +5%, and none touched −5% first.

Chart: `out/chart_dec2026_v2.png`. `state/monitor_state.json` was seeded with this episode (`python replay.py --seed-state`).

### Caveats

* There are 23–24 crash events and 20 breakouts. Alts move together, so the independent sample is the event count.
* Entry is at the alert bar's close. Real fills during crashes will be worse; spreads and fees are not included.
* These are large-cap alts only. Small caps pump harder and also fail harder.

## Running it

### On GitHub (live)

GitHub runs `.github/workflows/btc-monitor.yml` every 15 min, at minutes 4, 19, 34 and 49 of each hour. Those minutes avoid GitHub's busiest slots (:00, :15, :30, :45), when scheduled runs get delayed or dropped. A push of code to `main` also starts a run; the monitor's own state commits don't. Every run starts from the newest `main`, so a run that waited behind another one still sees the state that run saved. Each run executes `python3 monitor.py --once`, which does a full check if one is due and otherwise only the price tripwire. When the state changes, it commits `state/monitor_state.json` back to the repo.

* **Where alerts go:** repo → Settings → Secrets and variables → Actions. Set these:
  * `NTFY_TOPIC`;
  * `SMTP_USER` (your Gmail address);
  * `SMTP_PASSWORD`: a 16-letter Gmail **app password** from https://myaccount.google.com/apppasswords, not your normal password.

  Optional: `EMAIL_TO` (default: `SMTP_USER`), `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`. Secrets never appear in the code or the logs.
* **Test:** Actions → btc-capitulation-monitor → Run workflow, then tick `test_alert`. The run turns red if a channel fails. From this PC: `gh workflow run btc-monitor.yml -f test_alert=true`.
* **See what it did:** each run's log is on the Actions tab. The current state is the latest `state/monitor_state.json`. To read it here, run `git pull`, then `python monitor.py --status`.
* **Limits:**
  * Scheduled runs are best effort: they can start 5–15 min late, and GitHub can skip some when it is busy. On 8 Dec 2026 the first schedule (`*/15`) had not started a single run after 4 hours, which is why it moved off the busy minutes. GitHub's scheduler still fires only a few times a day for this repo, so the laptop task "BTC monitor GitHub clock" starts the runs (see "On this PC").
  * Public repos get unlimited Actions minutes. A private repo would need the cron at `*/30` (about 1,440 min/month).
  * GitHub pauses schedules in repos with no activity for 60 days. The monitor's own state commits count as activity. If GitHub ever emails that the workflow was disabled, re-enable it on the Actions tab.

### On this PC

```powershell
pip install -r requirements-research.txt
python run_all.py
```

`run_all.py` runs everything in about 2 minutes and ends with the headline numbers. Each step's log goes to `out/logs/`. The steps:

1. Fetch fresh candles.
2. Run the 41 tests.
3. Replay the live monitor.
4. Run the earlier capitulation study and its replays, backtest and optimization.
5. Run one live check as a dry run, on a copy of the state, sending nothing.

Use `--offline` to skip the network steps and `--skip-tests` to skip the tests.

| command | what it does |
|---|---|
| `python monitor.py --once --force --dry-run` | one live check that prints alerts and sends nothing (add `--state <copy>` to leave `state/` alone) |
| `python monitor.py --status` | the saved episode, breakout and cadence, and where alerts go |
| `python monitor.py --test-alert` | send a test on every channel in `alerts.env` and report each one |
| `python replay.py` | the replays above → `out/replay_v2_alerts.json`, `out/chart_dec2026_v2.png`; `--seed-state` re-seeds `state/` |
| `node research_alts.js` | re-runs the alt research from Binance (Node ≥18 or a browser console) |
| `python frequency.py` | how often sell-offs and rebounds happened at each threshold (last 12 months and 2012–2026) |
| `python -m pytest tests -q` | 41 tests: parsers, failure handling, alert delivery, both replays, exact match with the chat's alerts, parity with pandas, and the capitulation study's regression tests |
| `python windows_task.py` | reinstall the laptop backup task (removed 14 Dec 2026) and start one run; then `--disable` / `--enable` pause and resume it, `--status` shows its log |
| `python windows_task.py --clock --status` | the laptop clock for GitHub: last and next tick and its log (`--clock --disable` pauses it) |
| `python github_clock.py --dry-run` | says whether the clock would start a GitHub run now, without starting one |

**Local settings and the backup task:**

* Local runs read their settings from `alerts.env`, which stays private and out of git. The template is `alerts.env.example`.
* The Windows task **BTC capitulation monitor** ran `pythonw.exe monitor.py --once --log state\monitor.log` every 15 minutes while you were logged in. It was removed on 14 Dec 2026, so it can't be switched on next to GitHub by mistake. Never run both: every alert would come twice, and the two copies would keep separate state.
* The Windows task **BTC monitor GitHub clock** (since 8 Dec 2026) fills in for GitHub's scheduler, which fires only a few times a day for this repo. Every 15 minutes it runs `github_clock.py`. That script starts one GitHub run (like "Run workflow") unless GitHub's own schedule fires regularly: 3 or more scheduled runs in the last hour, the newest under 15 minutes old. A stray scheduled run doesn't count. It checks no prices itself, so it is safe next to GitHub: all checks, alerts and state stay there. It needs GitHub CLI signed in on this PC and works only while the PC is on, awake and you are signed in. Its log is `state/github_clock.log`. If GitHub's own runs ever come every 15 minutes, it stands back by itself; remove it with `python windows_task.py --clock --remove`.
* To switch back to the laptop:
  1. Disable the workflow on GitHub's Actions tab, and pause the clock: `python windows_task.py --clock --disable`.
  2. Run `git pull`, so the laptop starts from GitHub's latest state.
  3. Run `python windows_task.py`. It reinstalls the task and starts one run at once.
* `certs/isrg_roots.pem` (ISRG Root X2, copied from certifi's Mozilla bundle) is trusted on top of the system store. This PC's Windows store lacks that root, so Python rejected ntfy.sh's Let's Encrypt certificate as "expired".

## What changed from the chat's version

`monitor.py` is the chat's monitor v2 (crash + breakout) with this project's alert delivery added. `tests/test_monitor.py` checks that its replay sends the chat's alerts word for word and ends in the chat's seeded state.

* **Alert delivery:**
  * Email through Gmail, alongside ntfy and Telegram.
  * Settings can come from `alerts.env` instead of the environment.
  * 3 tries per send, and the 24 h outbox for alerts that still fail.
  * `--dry-run`, `--status`, `--log` and `--set`.
* **Robustness:**
  * A failed daily-candle fetch now counts toward `MONITOR-DOWN`, as a failed hourly fetch does, instead of crashing the run.
  * Stale sources are skipped.
  * A test alert that fails turns the workflow run red.
* **Safety:**
  * `replay.py` writes `state/` only with `--seed-state`.
  * `--status` doesn't print the ntfy topic, because the logs of a public repo are public.

## Earlier study: BTC capitulation (2012–2026) and the previous monitor

Until 8 Dec 2026 the live monitor alerted on BTC capitulation: a 90-day drawdown ≤ −20% **and** a 3-day return ≤ −20% on daily closes, with FLUSH, CLOSE-CONFIRMED, REBOUND (+8% off the low) and BREAKDOWN alerts. That monitor is kept as `monitor_capitulation.py` with its own state file, replay (`replay_capitulation.py`) and tests.

The new crash setup keeps the 3-day ≤ −20% leg, because the study found the drawdown condition added nothing to it. It adds the 14-day leg and the alt-based BUY above.

### How the rule was chosen

* Features are causal: day t uses only data up to t. The grid covered 90d drawdown × 7d return × 3d return × RSI14 × volume z-score (2,400 rules).
* **Outcome per signal:** enter at the signal-day close.
  * Success = the close reaches **+15% before −15%** within 60 days.
  * Secondary target: ±10% within 45 days.
  * Signals within 14 days of each other count as one episode.
* **Selection score:** the lower 95% Wilson bound of the hit rate, which penalises small n.
* **Walk-forward:** for each year Y (2016–2026), the rule is picked on 2012…Y−1 only and applied in Y. From 2017 on, the ±15% target picked `dd90≤−20% & r3≤−20%` every year.

### Results (BTC daily, 2012 → 2026-12-07)

| entry set | episodes | P(+15% before −15%, 60d) | 95% CI | median extra downside (90d) | median 90d return |
|---|---:|---:|---|---:|---:|
| all days (every 7th) | 779 | 51% | [48%,55%] | -13% | +10% |
| first day dd90<=-20% | 39 | 59% | [43%,73%] | -12% | +18% |
| first day dd90<=-30% | 27 | 44% | [28%,63%] | -24% | -10% |
| FLUSH rule A (dd90≤−20%, 7d≤−10%, 3d≤−15%) | 36 | 67% | [50%,80%] | -8% | +16% |
| CAPITULATION rule B (dd90≤−20%, 3d≤−20%) | 16 | 81% | [57%,93%] | -4% | +29% |

* **Depth alone doesn't predict the rebound; the speed of the flush does.** RSI and volume-spike filters added nothing once the 3-day drop was in the rule.
* **Out of sample (walk-forward 2017–2026):** 5/8 = 62% (CI 31–86%), vs a 49% base rate.
* **Since 2018:**
  * 2 clean bounces (2018-02, 2020-03);
  * 1 failure (2018-11, −26% more);
  * 2 that hit neither level in 60 days (2022-06, 2022-11).

### What the previous monitor would have done (`intraday_backtest.py`, every hourly close since Aug 2017)

* It caught 10/10 daily-close capitulations.
* Entered at the confirmed close, 6/9 went +15% before −15% scored on daily closes, but only 5/9 on hourly closes.
* The median deepest wick in the following 60 days was −17%. A stop 10–15% below the entry, triggered by hourly prices, would have been hit in most episodes.
* `optimize.py`, robustness and a purged walk-forward:
  * the rule sits on a plateau, not a spike: neighbouring rules score 63–82%;
  * no selection method beat it by more than noise.

That monitor's v2 fixed four bugs in the chat's first version (frozen in `legacy/monitor_chat.py`). Each fix is tested in `tests/test_capitulation_fixes.py`:
1. Only L4 daily closes extend an episode.
2. An L4 daily close that no intraday check caught still alerts.
3. `BREAKDOWN` is measured from the confirmed close.
4. The failure counter is saved.

### Data caveat

Coin Metrics community daily data (CC BY-NC 4.0) runs to 2026-05-23. Binance BTCUSDT daily closes take over after that. On the overlap the closes differ by a median of 0.13%, but by up to 5.6% on crash days. The 5 Feb 2026 crash is an example: its 3-day drop was −20.1% on Binance prices but −19.3% on Coin Metrics.

## Files

| file | purpose |
|---|---|
| `monitor.py` | the live monitor (stdlib only) |
| `.github/workflows/btc-monitor.yml` | the 15-min GitHub schedule; commits `state/monitor_state.json` |
| `state/monitor_state.json` | the monitor's memory between runs (episode, breakout, cadence, unsent alerts) |
| `alerts.env.example` | template for local settings (`alerts.env` is private and ignored by git) |
| `certs/isrg_roots.pem` | Let's Encrypt root that this PC's Windows store lacks |
| `replay.py` | replays the live monitor (Dec 2026 crash, Aug–Sep 2026 breakouts) + chart; seeds the state |
| `research_alts.js` | reproduces the alt tables above from Binance |
| `frequency.py` | frequency vs reliability of sell-off thresholds |
| `windows_task.py` | the backup Windows task (install, `--status`, `--enable`, `--disable`, `--remove`) |
| `run_all.py` | whole pipeline + headline numbers |
| `fetch_data.py` | incremental Binance / Coin Metrics download (stdlib only) |
| `monitor_capitulation.py`, `replay_capitulation.py` | the previous monitor (capitulation alerts) and its replay |
| `research.py`, `capdetect.py`, `calib.py`, `fastcalib.py`, `data_io.py` | the capitulation study: features, episodes, grid search and walk-forward |
| `intraday_backtest.py`, `optimize.py` | the previous monitor on every hour since 2017; robustness + purged walk-forward |
| `legacy/monitor_chat.py` | the chat's first monitor, frozen for A/B tests |
| `tests/` | the 41 tests; `tests/expected/` holds the chat's outputs for exact regression |
| `data/` | candles (`btc_daily_close_qvol_2025-06-01.txt` and `hourly_closes_2026-12-03.json` feed `replay.py`); `data/snapshot_20261207/` is the chat's first study's frozen inputs |
| `out/` | results and charts |
