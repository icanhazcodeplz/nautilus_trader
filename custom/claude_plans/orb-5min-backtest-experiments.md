# 5-minute opening range breakout: experiments and results

Research notes from 2026-11-11 to 2026-11-16 on branch `orb_5min_backtest`. Everything described here
is uncommitted on that branch.

## Summary

- The paper's strategy does not reproduce on Alpaca data. The paper reports about 41% a year; a
  tick-accurate backtest of the same rules made +8.4% in 2026 (SPY made +10.8%), and lost money in
  2025.
- 5-minute bars alone cannot backtest this strategy. With a stop 10% of ATR away, the entry bar
  usually also touches the stop, and the bar cannot say which came first. The same 2026 run reads
  +71.9% or −61.0% depending on that assumption. All results of record use trade ticks.
- Re-tuning parameters on recent history (walk-forward, weekly or monthly) did not beat a fixed
  setting. Trailing performance did not predict the next period, and more options made it worse.
- With zero commission, wider stops (0.25–0.50 ATR) and a 2–3R take profit give a small, steady edge.
  The best fixed setting on NASDAQ made +31.7% over 2022–2026 with a 3.9% max drawdown.
- No version made at least 3% in every year from 2020 to 2026. 2020, 2023 and 2025 are the weak
  years.
- The latest version trades only stocks entering between $10 and $20 from the day's top 20 across
  NASDAQ, NYSE and NYSE American. At one-fifth of a $25,000 account per trade it made +46.6% over
  2022–2026 (7.3% max drawdown) and +9.4% over 2020–2021. At $100,000 the same trades fill worse and
  the figures drop to +32.8% and +5.2%.

## Research beforehand

### The paper

`custom/5min_momentum_paper.pdf`: Zarattini, Barbon and Aziz, "A Profitable Day Trading Strategy For
The U.S. Equity Market". The rules as implemented:

- **Universe:** open above $5, 14-day average volume at least 1M shares, 14-day ATR above $0.50.
- **Selection:** relative volume is the 09:30–09:35 volume divided by the average of the prior 14
  days' opening-range volume. Require at least 1.0 and take the top 20 each day.
- **Entry:** stop order at the opening range high if the first 5-minute candle closed up, at the low
  if it closed down. No trade on a doji.
- **Stop loss:** 10% of the 14-day ATR from the fill.
- **Exit:** 16:00.
- **Sizing:** risk 1% of the capital allocated to the position, at most 4x leverage, $25,000 start,
  $0.0035 per share commission.
- **Paper's result (2016–2023):** 1,637% total, 41.6% a year, Sharpe 2.81.

My sizing interpretation: each of the 20 slots gets equity / 20, risks 1% of that slot at the stop,
and its notional is capped at 4x the slot.

### Engine behaviour found while building the backtest

These had to be understood before the nautilus results could be trusted:

- In this fork the stop trigger uses the last trade price, and for bars that price is set after the
  matching pass, so bar-driven stops trigger one step late. The runner adds a "settle" bar after
  each bar as a workaround. Trade ticks are not affected.
- Orders had to be processed immediately (`use_message_queue=False`), otherwise stop losses filled at
  the bar close.
- Resting limit orders never fill with the default fill model in this fork. A take profit ran to
  +140R before this was noticed. `custom/nt_extensions/trade_through_fill_model.py` fills a limit
  order once a trade prints strictly beyond its price.
- The stock per-contract fee model rounds $0.0035 to zero, so
  `custom/nt_extensions/per_share_fee_model.py` was added.
- ATR and average volume are computed on split-adjusted daily bars and converted back to raw prices
  with the ratio of raw to adjusted open.
- Only one nautilus backtest can run per Python process (logging cannot be initialised twice).

### Shortability and fundamentals

- Alpaca reports only today's `shortable` flag. There is no history, and delisted symbols report
  not shortable. Every shortable stock was also easy to borrow.
- Float, sector and industry came from `/Users/brent/code/stock_data/data/fundamentals.db` (table
  `fundamentals`, 6,297 symbols). These are also today's values applied to past trades.

## Data

### How it was downloaded

All data comes from Alpaca (SIP feed) through `custom/backtest_utils/orb_data.py`, which reuses the
client and trade fetcher in `custom/backtest_utils/alpaca_download.py`. The download is staged so
that expensive data is fetched only for symbols that can be traded:

1. **Symbol list.** `listed_assets()` requests assets per exchange (NASDAQ, NYSE, AMEX) and keeps
   plain 1–5 letter tickers, including inactive ones. It stores the exchange and today's shortable
   flag. 9,657 symbols: NASDAQ 6,512, NYSE 2,819, NYSE American 326.
2. **Daily bars** for every symbol, raw and split-adjusted, with 45 calendar days of warm-up.
   `screen()` computes ATR and average volume and marks which symbols pass the paper's filters each
   day.
3. **5-minute bars.** For each day, only the 09:30 bar for symbols that pass the screen (plus the
   history needed for average opening-range volume), and the full session for the symbols that get
   selected.
4. **Trade ticks** for each day's selected symbols only, for the full session (09:35 to 16:00),
   fetched in 60-minute slices. Trades on exchange "D" with excluded conditions and zero-size trades
   are dropped. The download is incremental: it fetches only new symbols and the part of the window
   not yet stored.
5. **SPY** opening bars and daily bars for the market filters and the benchmark.

`prepare_orb_data(start_day, end_day, download=True, exchanges=...)` runs all of this and returns the
universe. `run_orb_backtest(..., download=False)` uses only what is cached.

Order of downloads: 2026 first, then July–December 2025, January–June 2025, 2022–2024, 2020–2021,
and finally NYSE and NYSE American for the whole period. The 2022–2024 5-minute bars alone took
about 2.5 hours.

### Where it is stored

Everything is under `catalog/orb/` (33 GB) as plain parquet files, not Nautilus catalog files.

| Path | Contents | Size |
|---|---|---|
| `assets.json` | Symbol, exchange and today's shortable flag, with the fetch date | 244 KB |
| `daily_bars.parquet`, `daily_bars_range.json` | Daily bars for all three exchanges, 2019-11-17 to 2026-11-10 | 352 MB |
| `five_min_bars/<day>.parquet` and `.json` | 5-minute bars per day; the json lists which symbols have the full session and which only the open | 3.3 GB |
| `trades/<day>.parquet` and `.json` | Trade ticks for the day's selected symbols, 1,724 sessions from 2020-01-02 to 2026-11-10 | 16 GB |
| `market_opening_bars.parquet`, `market_daily_bars.parquet` | SPY | small |
| `fast_sim_cache/` | Fast simulator records, NASDAQ top 20 | 6.8 GB |
| `fast_sim_cache_exchanges=NASDAQ+NYSE+AMEX/` | Same, top 20 across three exchanges | 4.1 GB |
| `fast_sim_cache_min_entry_price=10p0_max_entry_price=20p0_exchanges=NASDAQ+NYSE+AMEX/` | Same, top 20 chosen only among $10–20 stocks | 2.4 GB |

The fast simulator caches can be deleted and rebuilt from the trades. About 14 GB of disk was free
at the end.

Backtest outputs are in `data/backtest_runs/ORB/<run>/`: `trades.csv`, `daily.csv`, `summary.csv`,
`equity.html` and `config.json`.

## Code

| File | Purpose |
|---|---|
| `custom/strategies/orb.py` | `OrbStrategyConfig` and `OrbStrategy` |
| `custom/backtest_scripts/orb_backtest_runner.py` | `run_orb_backtest(start_day, end_day, config, starting_capital, commission_per_share, download, ticks, label, schedule)` |
| `custom/backtest_utils/orb_data.py` | Downloads, screening, universe |
| `custom/backtest_utils/orb_fast_sim.py` | Fast simulator: `load_records`, `simulate_trade`, `trade_return` |
| `custom/backtest_scripts/orb_walk_forward.py` | Walk-forward tuning, gate, ensemble, and the nautilus confirmation of a schedule |
| `custom/backtest_utils/orb_report.py` | Return statistics, SPY benchmark, equity chart |
| `custom/backtest_utils/backtest_run_utils.py` | `add_bar_venue` |
| `custom/nt_extensions/` | `per_share_fee_model.py`, `trade_through_fill_model.py` |

Options added to `OrbStrategyConfig` along the way: `entry_cutoff`, `exit_time`,
`stop_loss_atr_fraction`, `take_profit_r`, `side`, `min_opening_move_atr`,
`min_opening_dollar_volume`, `market_against_bps`, `exchanges`, `min_entry_price`,
`max_entry_price`, `rank_within_entry_prices`, `skip_unshortable_shorts`, `allocation_slots`. The
strategy also takes a per-day `schedule` of configs for walk-forward runs.

The one-off analysis scripts were written to a temporary session folder and are not in the repo.

### Two simulators

- **Nautilus** on trade ticks is the backtest of record. It takes about 8 minutes for five years of
  the latest version and 60–85 minutes for five years of a full top-20 version.
- **The fast simulator** replays each stock-day's ticks in numpy and scores thousands of parameter
  sets in seconds. It fills whole orders at the triggering trade price with no share rounding. With
  commissions it ran 1.3–2.7 points of return above nautilus per year. With zero commission it
  matches nautilus when 0.3–0.4 cents a share of slippage per side is charged; the grids below use
  0.4 cents.

The t-stat throughout is the mean daily return over its standard deviation, times the square root of
the number of days.

## Experiments and results

### 1. Paper replication, 2026, NASDAQ, with commissions

| Version | Total return | Note |
|---|---|---|
| 5-minute bars only, no entry cutoff | +71.9%, or −61.0% pessimistic | 46% of trades cannot be resolved from bars |
| 5-minute bars only, 10:00 entry cutoff | +68.1%, or −54.5% pessimistic | |
| Ticks 09:35–10:00, bars after, 10:00 cutoff | +9.5% | 2,951 trades, Sharpe 0.81 |
| Ticks for the full session, 10:00 cutoff | +8.4% | Sharpe 0.73, t about 0.7 |
| SPY | +10.8% | |

The 10:00 entry cutoff is a departure from the paper, added at the user's request. In the tick runs
about 72% of trades stop out before 10:00 at an average of −1.18R, and the 13% held to the close
average +8.4R.

### 2. Variant search on 2026 (overfit)

About 150 variants were tried on 2026 using the same 20 stocks a day. The best required an opening
move of at least 0.25 ATR, at least $5M of opening dollar volume, a 09:40 cutoff and a 10R take
profit (`FILTERED_ORB_CONFIG`).

- Nautilus, 2026: +25.8%, t about 3.7.
- Nautilus, July–December 2025: −9.0%.

The filters that helped in 2026 reversed sign in 2025. This variant is overfit.

### 3. Walk-forward tuning on a rolling window

Every Y sessions, pick the parameter set with the best t-stat over the previous X sessions and trade
it for the next Y. The grid had 216 sets (cutoff, stop, take profit, side, two filters) plus cash,
later 432 with a SPY filter option.

| Setting | 2026 fast simulator | 2026 nautilus | July–December 2025 nautilus |
|---|---|---|---|
| X=60, Y=5 | +13.4%, t 2.23 | +10.7%, t 1.83 | −6.2%, t −1.51 |
| X=80, Y=10 | +19.3%, t 3.00 | +16.9%, t 2.71 | −2.6%, t −0.83 |
| X=60, Y=5 with SPY filter option | +19.0%, t 3.11 | +16.3%, t 2.70 | |

On July–December 2025, 18 of the 20 X/Y combinations lost money while SPY made +11.0%.

### 4. SPY relationships (2026, walk-forward 60/5 trades)

- Daily returns have no correlation with SPY close-to-close (0.01) or open-to-close (−0.05).
- SPY's first 5 minutes averages 10 basis points in absolute size.
- Trades aligned with SPY's first 5 minutes averaged +0.39R; trades against it −0.03R. Shorts after
  SPY rose 10 basis points or more averaged −0.46R.
- `market_against_bps` blocks longs when SPY's first 5 minutes is down by the threshold and shorts
  when it is up. At 5, 10 and 15 basis points it gave +16.9%, +19.0% and +16.8% inside the 2026
  walk-forward. As a fixed rule across all parameter sets it did not help the median set.

### 5. Robustness design on 2022–2024, scored on 2025–2026 (fast simulator)

- **Walk-forward** was roughly flat over 2022–2024: −19% to +14% depending on X and Y.
- **Gate** (trade only when the training t-stat is above a threshold): did not help. High training
  scores were not predictive.
- **Ensemble** (spread over the top K sets): no consistent improvement.
- **Smaller grids:** fewer choices did better. A single fixed setting beat nearly all tuning.
- **Overnight gap filters:** a SPY gap filter was a coin flip (48–54% of sets improved). A filter on
  the stock's own gap hurt (5–33% of sets improved).
- **Best fixed setting on 2022–2024:** the paper's rules plus a 10R take profit, +56.4%, t 2.60. On
  the 2025–2026 holdout it made +7.1% (2025 −8.0%, 2026 +16.4%).

Nautilus over 2022–2026 for that setting, with commissions: +15.5%, t 0.76, 20.9% max drawdown
(2022 +21.2%, 2023 −5.1%, 2024 +9.6%, 2025 −17.8%, 2026 +11.4%). One trade, TOP on 2023-04-28,
gapped through its stop for −86R.

### 6. Take profit equal to the stop (nautilus, 2022–2026, with commissions)

| Stop | Take profit | Total return |
|---|---|---|
| 0.10 ATR | 1R | −61.6% |
| 0.30 ATR | 1R | −13.8% |
| 1.00 ATR | 1R | +5.1% |
| 0.30 ATR | 3R | +19.9%, 6.9% max drawdown |

Tight stops are destroyed by slippage and commission. Commission alone cost about 0.055R per trade
at a 0.10 ATR stop.

### 7. Zero commission and monthly re-tuning

From here on commission is zero, matching the user's Alpaca account.

Nautilus, 2022–2026, fixed settings:

| Cutoff | Stop | Take profit | Total | t | Max drawdown |
|---|---|---|---|---|---|
| 10:00 | 0.30 ATR | 3R | +40.0% | 2.92 | 5.3% |
| 09:40 | 0.20 ATR | 3R | +26.8% | 2.20 | |
| 10:00 | 0.10 ATR | 3R | −0.6% | | 15.6% |

Monthly re-tuning (calendar months, 6–8 month lookback, option list re-chosen yearly) was tested in
the fast simulator. None of the systems made 3% in every year, and all did worse than the fixed
setting: fixed both sides made +22.4% over 2023–2026, choosing the side monthly +15.4%, 12 options
+10.3%, 24 options about zero, 48 options negative. A rule that traded the opposite side after one
side had been significantly better made about +24% to +26%, still short of 3% in 2023.

### 8. Fixed setting chosen by neighbour robustness (NASDAQ)

A grid of 2,000 fixed settings, both sides: 5 cutoffs (09:40, 09:50, 10:00, 10:30, none) × 10 stops
(0.15 to 0.75 ATR) × 10 take profits (1.5R to 8R and none) × 4 exits (11:00, 12:00, 14:00, 16:00).

Selection rule, applied to 2022–2026 only: total return at least 20%, every neighbouring setting
positive, then the lowest drawdown. 598 settings made at least 20% and all had positive neighbours.
The pick was **09:40 cutoff, 0.35 ATR stop, 3R take profit, 14:00 exit**. 2020–2021 was held back
and downloaded afterwards.

Nautilus:

| Year | Pick | Pick, shorts only in shortable stocks |
|---|---|---|
| 2020 | −1.0% | −1.9% |
| 2021 | +12.6% | +9.9% |
| 2022 | +7.6% | +6.0% |
| 2023 | +2.8% | +2.9% |
| 2024 | +7.6% | +4.8% |
| 2025 | +0.8% | +0.7% |
| 2026 | +9.9% | +8.4% |
| 2022–2026 | +31.7%, t 2.98, max drawdown 3.9% | +24.8%, t 2.50, max drawdown 3.5% |
| 2020–2021 | +11.5%, max drawdown 3.7% | +7.8%, max drawdown 4.7% |

On 2020–2021 all 2,000 settings were positive in the fast simulator, and the rank correlation of
totals between the two periods was 0.18. The broad region holds up; the specific pick is not
special.

### 9. Shortability check

Of the pick's 9,246 short trades:

| Group | Trades | Average | Total |
|---|---|---|---|
| Shortable today | 7,804 | +0.012R | +93R |
| Active but not shortable today | 1,236 | +0.151R | +187R |
| Inactive today | 206 | | +15R |

Most of the short profit came from stocks that cannot be shorted today. `skip_unshortable_shorts`
was added and is on in every later run.

### 10. Which stocks performed best

- **Entry price:** $10–20 was best for both sides and positive in all seven years (longs +0.138R,
  shorts +0.077R). In finer bins, longs at $12.50–15 averaged +0.300R (t 4.2) and longs at $5–7.50
  lost (−0.108R). Shorts were patchy across bins.
- **Float:** no trend, except that shorts in stocks with a float above 500M shares lost.
- **Industry:** nothing persisted from one period to the next.

### 11. Three exchanges, $10–20 entry price (nautilus, zero commission, shortable filter)

Two readings of "top 20, $10–20 only" were run. The grid and the selection rule are the same as in
section 8.

| | A. All 20 slots filled from $10–20 stocks | B. Top 20 from all stocks, trade only the $10–20 ones |
|---|---|---|
| Grid on 2022–2026 | 26% of settings positive, median −3.1% | 98% positive, median +4.5% |
| Pick | 09:40, 0.50 ATR, 2.5R, 16:00 | 09:40, 0.25 ATR, 3R, 11:00 |
| Trades per day | about 10 | about 2.2 |
| 2020 | +2.5% | +0.5% |
| 2021 | +2.0% | +2.8% |
| 2022 | +0.6% | +5.2% |
| 2023 | +4.3% | +1.8% |
| 2024 | +4.8% | +2.8% |
| 2025 | −1.2% | +0.6% |
| 2026 | +4.7% | +2.7% |
| 2022–2026 | +13.8%, t 1.79, max drawdown 4.6% | +13.8%, t 3.27, max drawdown 1.5% |
| 2020–2021 | +4.5%, max drawdown 3.2% | +3.3%, t 1.35, max drawdown 2.2% |

Reading A is weak because filling 20 slots from a narrow price band reaches down to stocks with
only about 1.6 times normal volume, and ranks 11–20 lose money. Reading B keeps only stocks with
high relative volume. For A, no setting met the 20% threshold; for B the threshold was lowered to
10% because each trade uses only one-twentieth of the account.

### 12. Position sizing and account size for reading B (nautilus)

`allocation_slots=5` gives each trade one-fifth of the account instead of one-twentieth. The number
of trades per day is not capped.

| Year | 1/20, $25k | 1/5, $25k | 1/5, $100k | 1/5, $100k, long only |
|---|---|---|---|---|
| 2020 | +0.5% | −0.2% | −2.4% | −3.5% |
| 2021 | +2.8% | +9.6% | +7.7% | +12.4% |
| 2022 | +5.2% | +20.6% | +17.6% | +7.1% |
| 2023 | +1.8% | +4.9% | +3.1% | −1.2% |
| 2024 | +2.8% | +7.3% | +5.1% | +7.9% |
| 2025 | +0.6% | −0.7% | −3.0% | +5.3% |
| 2026 (to Nov 10) | +2.7% | +8.9% | +7.4% | +3.6% |
| 2022–2026 total | +13.8% | +46.6% | +32.8% | +24.5% |
| 2022–2026 t-stat | 3.27 | 2.48 | 1.85 | 1.94 |
| 2022–2026 max drawdown | 1.5% | 7.3% | 8.3% | 5.1% |
| 2022–2026 average per trade | +0.119R | +0.090R | +0.067R | +0.095R |
| 2020–2021 total | +3.3% | +9.4% | +5.2% | +8.4% |
| 2020–2021 max drawdown | 2.2% | 8.9% | 9.5% | 7.2% |
| 2020–2021 average per trade | +0.070R | +0.050R | +0.029R | +0.080R |

- **Bigger orders fill worse.** Nautilus fills against the actual traded volume. Each step up in
  order size costs about 0.02–0.03R per trade, so returns grow by less than the size while drawdown
  grows by more.
- **Shorts are unreliable.** They carried 2022, 2023 and 2026 and lost in 2021, 2024 and 2025. Long
  only fixes 2025 but turns 2023 negative.
- **Account usage at one-fifth sizing:** positions typically add up to about a quarter of the
  account, 0.6–0.7 times at the 95th percentile, and 1.2 times on the busiest day. More than five
  trades in a day happened on 26 of 1,724 days.
- **Largest single loss:** the RF long on 2023-03-13 at 5.4R, about 1.3% of the starting account at
  one-fifth sizing.

## Result directories

All under `data/backtest_runs/ORB/`. Names start with `top20_<start>_<end>`.

| Suffix | Experiment |
|---|---|
| (none), `_filtered` | Sections 1 and 2 |
| `_walk_forward_train60_test5`, `_train80_test10`, `_no_market_filter`; `walk_forward_<dates>/` | Section 3 |
| `_tp10` | Section 5 |
| `_zc_c1000_s30_tp3`, `_zc_c1000_s10_tp3`, `_zc_c0940_s20_tp3` | Section 7 |
| `_zc_c0940_s35_tp3_x1400`, with `_shortable` | Section 8 |
| `_3x_p10to20_zc_c0940_s50_tp2h_x1600_shortable` | Section 11, reading A |
| `_3x_top20all_p10to20_zc_c0940_s25_tp3_x1100_shortable` | Section 11, reading B |
| the same with `_fifth`, `_fifth_100k`; `_long_fifth_100k` | Section 12 |

In the labels, `zc` is zero commission, `c` the entry cutoff, `s` the stop in hundredths of ATR,
`tp` the take profit in R, `x` the exit time and `3x` three exchanges. The 2026 paper run directory
was overwritten by later runs of the same name, so it holds the full-session tick version.

## How to rerun

Run one backtest per process, with the repo root on the path:

```python
# save as a file, then: PYTHONPATH=. .venv/bin/python <file> 2022-01-01 2026-11-10
import sys
from custom.backtest_scripts.orb_backtest_runner import run_orb_backtest
from custom.strategies.orb import OrbStrategyConfig

if __name__ == "__main__":
    run_orb_backtest(
        sys.argv[1], sys.argv[2],
        OrbStrategyConfig(
            entry_cutoff="09:40", stop_loss_atr_fraction=0.25, take_profit_r=3.0, exit_time="11:00",
            exchanges=("NASDAQ", "NYSE", "AMEX"),
            min_entry_price=10.0, max_entry_price=20.0, rank_within_entry_prices=False,
            skip_unshortable_shorts=True, allocation_slots=5,
        ),
        starting_capital=100_000, commission_per_share=0.0, download=False, label="_my_label",
    )
```

Labels must not contain dots. The walk-forward tuner runs with
`python -m custom.backtest_scripts.orb_walk_forward` (add `nautilus` to confirm the schedule in
nautilus).

## Caveats

- **In-sample selection.** Every pick was chosen on 2022–2026. Only 2020–2021 was held back, and it
  is the weaker period in every version.
- **Survivorship.** The symbol list is today's listing. Stocks delisted before now are included only
  if Alpaca still has an asset record for them.
- **Today's flags on past trades.** Shortability, float and sector are today's values.
- **No bid-ask spread.** Nautilus fills at trade prices. Real fills on stop orders in $10–20 stocks
  will be somewhat worse.
- **Gaps through the stop.** A halt or news gap can lose many R on one trade (TOP −86R with a tight
  stop, RF −5.4R with the latest settings).
- **Parameter ideas leaked across periods.** The take profit and the 09:40 cutoff were first found
  on 2026 data.
- **Small edge.** The latest version averages under 0.1R per trade over about 450 trades a year, so
  a year's result is easily within noise of zero.
