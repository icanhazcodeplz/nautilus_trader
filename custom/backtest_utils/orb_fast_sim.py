"""
A fast, approximate simulator of opening range breakout variants, for searching over parameters.

It replays the downloaded trades of each day's selected symbols. Not the backtest of record, which
is `run_orb_backtest`. Here every order fills whole at the price of the trade that triggers it (a
take profit at its own price), position sizes aren't rounded to whole shares, and each day is sized
as a fraction of that day's opening equity.

With commissions it has come out one to three points of total return a year above nautilus for the
same settings. Without them, taking 0.3 to 0.4 cents a share off each side of a trade brings the
two together.
"""

import pickle
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

from custom.backtest_utils.orb_data import ORB_DATA_DIR
from custom.backtest_utils.orb_data import load_five_min_bars
from custom.backtest_utils.orb_data import load_trades
from custom.backtest_utils.orb_data import prepare_orb_data
from custom.strategies.base import ET_TZ
from custom.strategies.orb import OrbStrategyConfig
from custom.strategies.orb import rank_by_relative_volume


CACHE_DIR = ORB_DATA_DIR / "fast_sim_cache"
NS_PER_SECOND = 1_000_000_000


def cache_dir(config: OrbStrategyConfig):
    """Where the records of `config`'s selection are cached: `CACHE_DIR` for the default one."""
    default = OrbStrategyConfig()
    fields = ("top_n", "min_relative_volume", "min_open_price", "min_entry_price", "max_entry_price", "exchanges")
    if not config.rank_within_entry_prices:
        # The prices then don't change which symbols are selected, only which are traded
        fields = tuple(name for name in fields if not name.endswith("entry_price"))
    changed = [f"{name}={getattr(config, name)}" for name in fields if getattr(config, name) != getattr(default, name)]
    if not changed:
        return CACHE_DIR
    tag = "_".join(changed).translate(str.maketrans("", "", " '()[]")).replace(",", "+").replace(".", "p")
    return CACHE_DIR.with_name(f"{CACHE_DIR.name}_{tag}")


def _build_day(job):
    day, day_universe, config, directory = job
    bars, trades = load_five_min_bars(day), load_trades(day)
    if bars is None or trades is None:
        return day, 0
    open_ts = pd.Timestamp(f"{day} 09:30", tz=ET_TZ)
    opening = bars[bars["ts"] == open_ts].set_index("symbol")
    prices = [opening[name].round(2) for name in ("open", "high", "low", "close")]
    rows = zip(opening.index, *prices, opening["volume"], strict=True)
    ranked = rank_by_relative_volume(rows, day_universe, config)

    prices = trades["price"].round(2).to_numpy()
    ts_all = trades["ts"].astype("datetime64[ns, UTC]").astype("int64").to_numpy() - open_ts.value
    by_symbol = trades.groupby("symbol", sort=False).indices
    records = []
    for rank, (relative_volume, symbol) in enumerate(ranked):
        bar = opening.loc[symbol]
        idx = by_symbol.get(symbol, np.empty(0, np.int64))
        ts, px = ts_all[idx], prices[idx]
        # Consecutive trades at one price act as one: fills depend on price alone
        keep = np.r_[True, px[1:] != px[:-1]] if len(px) else np.empty(0, bool)
        records.append(
            {
                "day": day,
                "symbol": symbol,
                "rank": rank,
                "relative_volume": relative_volume,
                "atr": day_universe[symbol][0],
                "open": round(bar["open"], 2),
                "high": round(bar["high"], 2),
                "low": round(bar["low"], 2),
                "close": round(bar["close"], 2),
                "volume": bar["volume"],
                "ts": ts[keep],  # ns since 09:30 New York
                "px": px[keep],
            }
        )
    with (directory / f"{day}.pkl").open("wb") as file:
        pickle.dump(records, file, protocol=5)
    return day, len(records)


def load_records(start_day, end_day, config: OrbStrategyConfig | None = None):
    """
    Every (day, selected symbol) of `start_day`..`end_day` as a dict of its opening bar, ATR and
    trades, in day then rank order. Built from the downloaded data on first use and cached per day.

    `config` decides the selection alone: which symbols are candidates and how many are taken.
    """
    config = config or OrbStrategyConfig()
    directory = cache_dir(config)
    directory.mkdir(parents=True, exist_ok=True)
    universe, _ = prepare_orb_data(start_day, end_day, download=False, exchanges=config.exchanges)
    missing = [
        (day, universe[day], config, directory) for day in sorted(universe) if not (directory / f"{day}.pkl").exists()
    ]
    if missing:
        with ProcessPoolExecutor(8) as pool:
            list(pool.map(_build_day, missing))
    records = []
    for day in sorted(universe):
        path = directory / f"{day}.pkl"
        if path.exists():
            with path.open("rb") as file:
                records += pickle.load(file)  # noqa: S301 - our own cache
    return records


def _ns(hhmm):
    hours, minutes = map(int, hhmm.split(":"))
    return ((hours - 9) * 3600 + (minutes - 30) * 60) * NS_PER_SECOND


def simulate_trade(
    record,
    stop_atr=0.10,
    cutoff="10:00",
    exit_at="16:00",
    take_profit_r=None,
    submit="09:35",
):
    """
    One symbol-day of the breakout: (entry price, exit price, side, stop distance, trigger), or
    `None` if it doesn't trade. `cutoff=None` leaves the entry working until `exit_at`.
    """
    side = np.sign(record["close"] - record["open"])
    ts = record["ts"]
    if side == 0 or len(ts) == 0:
        return None
    trigger = record["high"] if side > 0 else record["low"]
    distance = stop_atr * record["atr"]
    signed = record["px"] * side
    first = np.searchsorted(ts, _ns(submit) + NS_PER_SECOND)
    end = np.searchsorted(ts, _ns(exit_at))
    last_entry = np.searchsorted(ts, _ns(cutoff)) if cutoff else end
    hits = np.flatnonzero(signed[first:last_entry] >= trigger * side - 1e-9)
    if len(hits) == 0:
        return None
    entry_index = first + hits[0]
    entry = signed[entry_index]
    after = signed[entry_index + 1 : end]
    if len(after) == 0:
        return None

    stopped = after <= entry - distance + 1e-9
    stop_index = np.argmax(stopped) if stopped.any() else len(after)
    target_index = len(after)
    if take_profit_r is not None:
        reached = after >= entry + take_profit_r * distance - 1e-9
        target_index = np.argmax(reached) if reached.any() else len(after)
    if target_index < stop_index:
        exit_ = entry + take_profit_r * distance
    elif stop_index < len(after):
        exit_ = after[stop_index]
    else:
        exit_ = after[-1]
    return entry * side, exit_ * side, side, distance, trigger


def trade_return(trade, config: OrbStrategyConfig, commission_per_share=0.0035):
    """A `simulate_trade` result as a fraction of the day's opening equity, sized as the strategy does."""
    entry, exit_, side, distance, trigger = trade
    allocated = 1 / (config.allocation_slots or config.top_n)
    shares = min(config.risk_per_trade * allocated / distance, config.max_leverage * allocated / trigger)
    return shares * ((exit_ - entry) * side - 2 * commission_per_share)
