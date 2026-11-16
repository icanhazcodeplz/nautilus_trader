#!/usr/bin/env python3
"""
Backtest runner for the 5-minute opening range breakout of `custom/strategies/orb.py`.

`python -m custom.backtest_scripts.orb_backtest_runner` runs the paper's strategy
(custom/5min_momentum_paper.pdf). `... filtered` runs `FILTERED_ORB_CONFIG`, whose settings were
chosen by searching these same days, so its result here is in-sample and flatters it.
"""

import sys

import pandas as pd

from custom.artifacts import dict_to_file
from custom.backtest_utils.backtest_run_utils import add_bar_venue
from custom.backtest_utils.backtest_run_utils import build_backtest_engine
from custom.backtest_utils.orb_data import download_trades
from custom.backtest_utils.orb_data import load_five_min_bars
from custom.backtest_utils.orb_data import load_trades
from custom.backtest_utils.orb_data import market_opening_bars
from custom.backtest_utils.orb_data import prepare_orb_data
from custom.backtest_utils.orb_data import unshortable_symbols
from custom.backtest_utils.orb_report import flag_unresolved_entry_bars
from custom.backtest_utils.orb_report import format_summary
from custom.backtest_utils.orb_report import format_trade_stats
from custom.backtest_utils.orb_report import orb_report
from custom.backtest_utils.orb_report import plot_equity
from custom.strategies.base import ET_TZ
from custom.strategies.orb import FILTERED_ORB_CONFIG
from custom.strategies.orb import OrbStrategy
from custom.strategies.orb import OrbStrategyConfig
from custom.strategies.orb import entry_price_allowed
from custom.strategies.orb import orb_bar_type
from custom.strategies.orb import rank_by_relative_volume
from custom.utils.paths import data_subdir
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import TradeTick
from nautilus_trader.model.enums import AggressorSide
from nautilus_trader.model.identifiers import Symbol
from nautilus_trader.model.identifiers import TradeId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.instruments import Equity
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity


def _orb_opening_range_end(config: OrbStrategyConfig) -> str:
    """The New York "HH:MM" the opening range closes at, which is when entries start working."""
    opened = pd.Timestamp(f"2000-01-01 {config.market_open}")
    return (opened + pd.Timedelta(minutes=config.opening_range_minutes)).strftime("%H:%M")


def _orb_selected_symbols(universe, config: OrbStrategyConfig):
    """
    {day: symbols} the strategy will select, from the same opening bars and ranking it uses, less
    those it won't order for their entry price.
    """
    selected = {}
    for day, day_universe in universe.items():
        bars = load_five_min_bars(day)
        if bars is None:
            continue
        opening = bars[bars["ts"] == pd.Timestamp(f"{day} {config.market_open}", tz=ET_TZ)]
        # Rounded as the bars the strategy sees are
        prices = [opening[name].round(2) for name in ("open", "high", "low", "close")]
        rows = zip(opening["symbol"], *prices, opening["volume"], strict=True)
        ranked = {symbol for _, symbol in rank_by_relative_volume(rows, day_universe, config)}
        selected[day] = [
            symbol
            for symbol, *ohlc in zip(opening["symbol"], *prices, strict=True)
            if symbol in ranked and entry_price_allowed(config, *ohlc)
        ]
    return selected


def _orb_day_bars(day, day_universe, selected, bar_types, config: OrbStrategyConfig, tick_window):
    """
    One day's downloaded 5-minute bars as nautilus bars, stamped at their close.

    Every symbol in `day_universe` gets its opening bar, which is all the strategy reads to make
    its selection. Only the `selected` symbols get the rest of the session, less the bars inside
    `tick_window` ((start, end) timestamps, or `None`), where `_orb_day_ticks` supplies trades.

    Each bar after the opening one is followed a nanosecond later by a "settle" bar of the same
    volume that ticks a cent above the close and back. The matching engine walks a bar's open,
    high, low and close, but this fork's matching core triggers stop orders on the last trade
    price, which the engine sets only after it has matched at each of those. So every price is
    acted on one step late, and a bar's final price not until the next bar, where it counts as a
    gap and fills at that bar's open instead of the stop's own price. The settle bar gives the
    close its step inside its own bar. What is left of the lag: a stop gapped through at a bar's
    open fills at its trigger price, not the open. Setting the last price before matching in
    OrderMatchingEngine._process_trade_bar_* would fix this at the source and make the settle
    bars unnecessary.
    """
    frame = load_five_min_bars(day)
    if frame is None:
        return []
    span = pd.Timedelta(minutes=config.opening_range_minutes)
    is_opening = frame["ts"] == pd.Timestamp(f"{day} {config.market_open}", tz=ET_TZ)
    keep = is_opening & frame["symbol"].isin(day_universe)
    rest = ~is_opening & frame["symbol"].isin(selected)
    if tick_window is not None:
        # A bar wholly inside the window is replaced by its trades
        rest &= ~((frame["ts"] >= tick_window[0]) & (frame["ts"] + span <= tick_window[1]))
    frame = frame[keep | rest]
    closes_ns = (frame["ts"] + span).astype("datetime64[ns, UTC]").astype("int64")
    is_opening = is_opening[frame.index]

    bars = []
    columns = [frame[name] for name in ("symbol", "open", "high", "low", "close", "volume")]
    for symbol, open_, high, low, close, volume, ts, opening in zip(*columns, closes_ns, is_opening, strict=True):
        bar_type = bar_types[symbol]
        close, volume = Price(close, 2), Quantity(volume, 0)
        bars.append(Bar(bar_type, Price(open_, 2), Price(high, 2), Price(low, 2), close, volume, ts, ts))
        if not opening:
            settle_high = Price(float(close) + 0.01, 2)
            bars.append(Bar(bar_type, close, settle_high, close, close, volume, ts + 1, ts + 1))
    return bars


def _orb_day_ticks(day, selected, bar_types, tick_window):
    """
    The `selected` symbols' downloaded trades inside `tick_window` as nautilus trade ticks.

    Consecutive trades of a symbol at one price are merged into the first, with their sizes
    summed. A stop triggers and fills on price alone, so this changes nothing but the count.
    """
    trades = load_trades(day)
    if trades is None:
        return []
    trades = trades[
        trades["symbol"].isin(selected) & (trades["ts"] >= tick_window[0]) & (trades["ts"] < tick_window[1])
    ].copy()
    trades["price"] = trades["price"].round(2)
    by_symbol = trades.groupby("symbol", sort=False)["price"]
    trades["run"] = (trades["price"] != by_symbol.shift()).groupby(trades["symbol"], sort=False).cumsum()
    runs = trades.groupby(["symbol", "run"], sort=False)
    merged = runs.agg(ts=("ts", "first"), price=("price", "first"), size=("size", "sum"))
    merged = merged.reset_index().sort_values("ts", kind="stable")
    ts_ns = merged["ts"].astype("datetime64[ns, UTC]").astype("int64")
    return [
        TradeTick(
            bar_types[symbol].instrument_id,
            Price(price, 2),
            Quantity(max(size, 1), 0),
            AggressorSide.NO_AGGRESSOR,
            TradeId(str(i)),
            ts,
            ts,
        )
        for i, (symbol, price, size, ts) in enumerate(
            zip(merged["symbol"], merged["price"], merged["size"], ts_ns, strict=True)
        )
    ]


def run_orb_backtest(
    start_day: str,
    end_day: str,
    config: OrbStrategyConfig,
    starting_capital: float = 25_000,
    commission_per_share: float = 0.0035,
    download: bool = True,
    ticks: str | None = "session",
    save_artifacts: bool = True,
    log_level: str = "ERROR",
    bypass_logging: bool = False,
    label: str = "",
    schedule: dict | None = None,
):
    """
    Backtest the opening range breakout of `custom/strategies/orb.py` over `start_day`..`end_day`.

    Downloads whatever data is missing first, unless `download` is off. Every symbol that passes
    the paper's daily criteria gets its opening bar each day, so the strategy makes its selection
    from them as it would live.

    `ticks` is how much of the session the selected symbols trade on their actual trades, from the
    end of the opening range: "session" for all of it, "entry" up to `config.entry_cutoff`, the
    only time an entry can fill, or `None` for none. The rest is 5-minute bars. On trades, whether
    a stop loss was hit after its entry or before is known, which a bar that holds both can't say,
    and a stop fills at the price that traded through it. "entry" without a cutoff is all bars.
    `label` is appended to the name of the directory the results are saved in. `schedule` gives
    days a config of their own; see `OrbStrategy`.
    Returns (summary, daily, trades); see `orb_report`.
    """
    start_time = pd.Timestamp.now()
    universe, _ = prepare_orb_data(start_day, end_day, download=download, exchanges=config.exchanges)
    minutes = config.opening_range_minutes
    symbols = sorted({symbol for day_symbols in universe.values() for symbol in day_symbols})
    bar_types = {symbol: orb_bar_type(symbol, config.venue, minutes) for symbol in symbols}

    # The market's opening bar, for `market_against_bps`. It is never in the universe, so never traded.
    market_bars = market_opening_bars(start_day, end_day, download=download)
    market_bar_type = orb_bar_type(config.market_symbol, config.venue, minutes)
    bar_types[config.market_symbol] = market_bar_type

    engine = build_backtest_engine(None, log_level, bypass_logging=bypass_logging)
    add_bar_venue(engine, starting_capital, config.max_leverage, commission_per_share)
    for symbol in [*symbols, config.market_symbol]:
        engine.add_instrument(
            Equity(
                instrument_id=bar_types[symbol].instrument_id,
                raw_symbol=Symbol(symbol),
                currency=USD,
                price_precision=2,
                price_increment=Price.from_str("0.01"),
                lot_size=Quantity.from_int(1),
                ts_event=0,
                ts_init=0,
            )
        )
    unshortable = unshortable_symbols(download) if config.skip_unshortable_shorts else frozenset()
    strategy = OrbStrategy(config, universe, schedule, unshortable)
    engine.add_strategy(strategy)

    if ticks not in ("session", "entry", None):
        raise ValueError(f"ticks must be 'session', 'entry' or None, not {ticks!r}")
    ticks_end = config.exit_time if ticks == "session" else config.entry_cutoff if ticks == "entry" else None
    use_ticks = ticks_end is not None
    selected = _orb_selected_symbols(universe, config)
    window = (_orb_opening_range_end(config), ticks_end)
    if use_ticks and download:
        download_trades(selected, *window)

    # A day at a time, as a year of data doesn't need to be held at once
    for day in sorted(universe):
        day_selected = set(selected.get(day, ()))
        tick_window = tuple(pd.Timestamp(f"{day} {t}", tz=ET_TZ) for t in window) if use_ticks else None
        data = _orb_day_bars(day, universe[day], day_selected, bar_types, config, tick_window)
        if not data:
            continue
        if market_bars is not None and day in market_bars.index:
            bar = market_bars.loc[day]
            ts = (pd.Timestamp(f"{day} {config.market_open}", tz=ET_TZ) + pd.Timedelta(minutes=minutes)).value
            prices = [Price(bar[name], 2) for name in ("open", "high", "low", "close")]
            data.append(Bar(market_bar_type, *prices, Quantity(bar["volume"], 0), ts, ts))
        if use_ticks:
            data += _orb_day_ticks(day, day_selected, bar_types, tick_window)
        engine.add_data(data)
        engine.run(streaming=True)
        engine.clear_data()
    # A streaming run stops at its last bar, a second short of the last day's exit
    engine.run(end=OrbStrategy.session_end(max(universe), config), streaming=True)
    engine.end()

    trades = pd.DataFrame(strategy.trades)
    selections = pd.DataFrame(strategy.selections)
    final_balance = float(engine.portfolio.account(Venue(config.venue)).balance_total(USD))
    open_positions = len(engine.cache.positions_open())
    engine.dispose()

    trades = flag_unresolved_entry_bars(trades, minutes, ticks_end)
    summary, daily = orb_report(trades, selections, commission_per_share)
    print(f"\nORB {start_day} to {end_day}, top {config.top_n} by relative volume, ${starting_capital:,.0f} start")
    print(format_summary(summary))
    print(format_trade_stats(trades, commission_per_share, config.exit_time))
    print(f"Final balance ${final_balance:,.2f}, {open_positions} positions left open")
    print(f"Total Runtime {pd.Timestamp.now() - start_time}")

    if save_artifacts:
        directory = data_subdir("backtest_runs", "ORB", f"top{config.top_n}_{start_day}_{end_day}{label}")
        trades.to_csv(directory / "trades.csv", index=False)
        daily.to_csv(directory / "daily.csv")
        summary.to_csv(directory / "summary.csv")
        plot_equity(daily, starting_capital, directory / "equity.html")
        dict_to_file(
            {
                **config.dict(),
                "starting_capital": starting_capital,
                "commission_per_share": commission_per_share,
                "ticks": ticks if use_ticks else None,
                "schedule": {
                    str(day): day_config and {name: getattr(day_config, name) for name in OrbStrategy.SCHEDULED_FIELDS}
                    for day, day_config in (schedule or {}).items()
                },
            },
            directory / "config.json",
        )
        print(f"Saved to {directory}")
    return summary, daily, trades


if __name__ == "__main__":
    if sys.argv[1:] == ["filtered"]:
        run_orb_backtest("2026-01-01", "2026-11-10", FILTERED_ORB_CONFIG, log_level="ERROR", label="_filtered")
    else:
        run_orb_backtest("2026-01-01", "2026-11-10", OrbStrategyConfig(), log_level="ERROR")
