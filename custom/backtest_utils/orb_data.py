"""
Data for the 5-minute opening range breakout (ORB) backtest in `custom/strategies/orb.py`.

Four steps, each cached under `catalog/orb/` so a re-run only fetches what is missing:

1. Daily bars for every symbol listed on the exchanges asked for (cheap: ~250 bars per symbol
   per year).
2. A screen of those for the paper's daily criteria -- 14-day average volume >= 1M shares, 14-day
   ATR > $0.50, open > $5 -- which decides the only symbol-days worth 5-minute bars.
3. 5-minute bars, one request per day across symbols: the regular session for the symbols that
   pass on that day, and just the 09:30 bar for symbols that pass within the next 14 sessions
   (their relative volume needs the opening range volume of the 14 sessions before).
4. Trades, for only the symbols the strategy selects each day and only the window asked for (see
   `download_trades`), as a 5-minute bar is too coarse for a stop loss 10% of the ATR away.

`listed_assets` is the symbol list behind step 1, with whether each can be shorted today.

The 5-minute bars are plain parquet, one file per day, rather than nautilus catalog files: the
screen needs them as one frame across symbols, and the backtest loads a day at a time.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from itertools import pairwise

import numpy as np
import pandas as pd
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.timeframe import TimeFrameUnit
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import AssetClass
from alpaca.trading.enums import AssetExchange
from alpaca.trading.requests import GetAssetsRequest

from custom.backtest_utils.alpaca_download import NY_TZ
from custom.backtest_utils.alpaca_download import _client
from custom.backtest_utils.alpaca_download import _fetch_slice
from custom.backtest_utils.alpaca_download import api_key
from custom.backtest_utils.alpaca_download import api_secret
from custom.backtest_utils.load_catalog_data import CATALOG_PATH
from nautilus_trader.adapters.alpaca.constants import has_excluded_condition
from nautilus_trader.model.data import TradeTick


ORB_DATA_DIR = CATALOG_PATH / "orb"
DAILY_BARS_PATH = ORB_DATA_DIR / "daily_bars.parquet"
DAILY_BARS_RANGE_PATH = ORB_DATA_DIR / "daily_bars_range.json"
ASSETS_PATH = ORB_DATA_DIR / "assets.json"
# Alpaca's names; AMEX is NYSE American
EXCHANGES = ("NASDAQ", "NYSE", "AMEX")
FIVE_MIN_DIR = ORB_DATA_DIR / "five_min_bars"
TRADES_DIR = ORB_DATA_DIR / "trades"
MARKET_SYMBOL = "SPY"
MARKET_OPENING_BARS_PATH = ORB_DATA_DIR / "market_opening_bars.parquet"
MARKET_DAILY_BARS_PATH = ORB_DATA_DIR / "market_daily_bars.parquet"

LOOKBACK_DAYS = 14
MIN_OPEN_PRICE = 5.0
MIN_AVG_VOLUME = 1_000_000
MIN_ATR = 0.50

SYMBOLS_PER_REQUEST = 200
N_THREADS = 8
FIVE_MINUTES = TimeFrame(5, TimeFrameUnit.Minute)
# Calendar days of daily bars fetched before the first backtest day: 14 sessions of ATR each need
# the close before, and the holidays around the new year thin the calendar out.
DAILY_WARMUP_CALENDAR_DAYS = 45


def listed_assets(download=True):
    """
    {symbol: (exchange, shortable)} for every US equity Alpaca knows on `EXCHANGES`, delisted ones
    included, as of the day it was fetched.

    Inactive symbols are kept so one delisted partway through the year is still traded up to then.
    The list also holds CUSIP-like placeholders for rights, escrows and the like ("003CVR016"),
    which the data API rejects, so only plain tickers are kept. That also drops share classes and
    preferreds written with a dot ("BRK.B").

    Alpaca has no history of what it would lend, so today's answer stands in for every backtest
    day: a symbol that was shortable on the day and isn't now is wrongly skipped, and the reverse
    wrongly traded. Cached with the day it was fetched; `download=False` reads the cache whatever
    its age.
    """
    today = str(pd.Timestamp.now(tz=NY_TZ).date())
    if ASSETS_PATH.exists():
        cached = json.loads(ASSETS_PATH.read_text())
        if not download or cached["fetched"] == today:
            return {symbol: tuple(asset) for symbol, asset in cached["assets"].items()}
    elif not download:
        raise FileNotFoundError(f"{ASSETS_PATH} hasn't been downloaded")
    client = TradingClient(api_key, api_secret, paper=True)
    assets = {}
    for exchange in EXCHANGES:
        request = GetAssetsRequest(asset_class=AssetClass.US_EQUITY, exchange=AssetExchange(exchange))
        for asset in client.get_all_assets(request):
            # A ticker reused after a delisting is listed twice; the active one is the one that trades
            if re.fullmatch(r"[A-Z]{1,5}", asset.symbol) and (asset.symbol not in assets or asset.status == "active"):
                assets[asset.symbol] = (exchange, bool(asset.shortable))
    ORB_DATA_DIR.mkdir(parents=True, exist_ok=True)
    ASSETS_PATH.write_text(json.dumps({"fetched": today, "assets": dict(sorted(assets.items()))}))
    return assets


def exchange_symbols(exchanges, download=True):
    """The symbols of `listed_assets` on `exchanges`, sorted."""
    unknown = set(exchanges) - set(EXCHANGES)
    if unknown:
        raise ValueError(f"{sorted(unknown)} not among {EXCHANGES}")
    return sorted(symbol for symbol, (exchange, _) in listed_assets(download).items() if exchange in exchanges)


def unshortable_symbols(download=True):
    """The symbols of `listed_assets` Alpaca won't lend for a short today."""
    return frozenset(symbol for symbol, (_, shortable) in listed_assets(download).items() if not shortable)


def _fetch_bars(symbols, start, end, timeframe, adjustment):
    """One multi-symbol bars request (alpaca-py follows the pages) as a frame, one row per bar."""
    request = StockBarsRequest(
        symbol_or_symbols=list(symbols),
        start=start,
        end=end,
        timeframe=timeframe,
        feed="sip",
        adjustment=adjustment,
    )
    bars = _client().get_stock_bars(request).data
    return pd.DataFrame(
        [
            (symbol, bar.timestamp, bar.open, bar.high, bar.low, bar.close, bar.volume)
            for symbol, symbol_bars in bars.items()
            for bar in symbol_bars
        ],
        columns=["symbol", "ts", "open", "high", "low", "close", "volume"],
    )


def _fetch_bars_chunked(pool, symbols, start, end, timeframe, adjustment):
    """Submit `symbols` in `SYMBOLS_PER_REQUEST` chunks to `pool`, returning the futures."""
    symbols = sorted(symbols)
    return [
        pool.submit(_fetch_bars, symbols[i : i + SYMBOLS_PER_REQUEST], start, end, timeframe, adjustment)
        for i in range(0, len(symbols), SYMBOLS_PER_REQUEST)
    ]


def _concat(futures):
    return pd.concat([future.result() for future in futures], ignore_index=True)


def _fetch_daily_bars(symbols, start, end):
    with ThreadPoolExecutor(N_THREADS) as pool:
        raw_futures = _fetch_bars_chunked(pool, symbols, start, end, TimeFrame.Day, "raw")
        adjusted_futures = _fetch_bars_chunked(pool, symbols, start, end, TimeFrame.Day, "split")
        raw, adjusted = _concat(raw_futures), _concat(adjusted_futures)
    for frame in (raw, adjusted):
        frame["date"] = frame.pop("ts").dt.tz_convert(NY_TZ).dt.date
    return raw.merge(adjusted, on=["symbol", "date"], suffixes=("", "_adj"))


def download_daily_bars(start_day, end_day, exchanges=("NASDAQ",), force=False):
    """
    Daily bars for every symbol on `exchanges` from `DAILY_WARMUP_CALENDAR_DAYS` before `start_day`
    through `end_day`, cached in `DAILY_BARS_PATH`. The cache may hold other exchanges' symbols too.

    Each row carries the raw bar (what traded that day) and the split-adjusted one. The ratio of
    the two puts a 14-day window that spans a split into one day's share units; see `screen`.
    """
    start = pd.Timestamp(start_day, tz=NY_TZ) - pd.Timedelta(days=DAILY_WARMUP_CALENDAR_DAYS)
    # A second short of the next midnight, which is where the next day's bar is stamped
    end = pd.Timestamp(end_day, tz=NY_TZ) + pd.Timedelta(days=1, seconds=-1)
    requested = {"start": str(start.date()), "end": str(end.date()), "exchanges": sorted(exchanges)}
    held = None
    if DAILY_BARS_PATH.exists() and not force:
        # A cache from before other exchanges were an option holds NASDAQ alone
        cached = {"exchanges": ["NASDAQ"], **json.loads(DAILY_BARS_RANGE_PATH.read_text())}
        covers_days = cached["start"] <= requested["start"] and cached["end"] >= requested["end"]
        missing = sorted(set(exchanges) - set(cached["exchanges"]))
        if covers_days and not missing:
            return pd.read_parquet(DAILY_BARS_PATH)
        if covers_days:
            # The same days for the new exchanges, added to what is held
            held = pd.read_parquet(DAILY_BARS_PATH)
            start = pd.Timestamp(cached["start"], tz=NY_TZ)
            end = pd.Timestamp(cached["end"], tz=NY_TZ) + pd.Timedelta(days=1, seconds=-1)
            requested = {**cached, "exchanges": sorted({*cached["exchanges"], *exchanges})}
            exchanges = missing
        else:
            print(f"Cached daily bars cover {cached}, not {requested}; downloading again")
            requested["exchanges"] = sorted({*cached["exchanges"], *exchanges})
            exchanges = requested["exchanges"]

    symbols = exchange_symbols(exchanges)
    if held is not None:
        symbols = sorted(set(symbols) - set(held["symbol"].unique()))
    print(f"Downloading daily bars for {len(symbols)} {'/'.join(exchanges)} symbols, {start.date()} to {end.date()}")
    daily = _fetch_daily_bars(symbols, start, end)
    if held is not None:
        daily = pd.concat([held, daily], ignore_index=True)
    daily = daily.sort_values(["symbol", "date"], ignore_index=True)
    ORB_DATA_DIR.mkdir(parents=True, exist_ok=True)
    daily.to_parquet(DAILY_BARS_PATH)
    DAILY_BARS_RANGE_PATH.write_text(json.dumps(requested))
    return daily


def screen(daily):
    """
    Add the paper's daily criteria to `daily`: `atr` and `avg_volume` over the `LOOKBACK_DAYS`
    sessions before each day, and `eligible` where they and the day's open pass.

    Both averages are taken on split-adjusted bars and converted to the day's own share units by
    `split_factor` (raw price / adjusted price), so a split inside the window isn't read as a
    $100 range or a tenfold change in volume.
    """
    daily = daily.sort_values(["symbol", "date"], ignore_index=True)
    by_symbol = daily.groupby("symbol", sort=False)
    prev_close = by_symbol["close_adj"].shift(1)
    true_range = np.maximum(
        daily["high_adj"] - daily["low_adj"],
        np.maximum((daily["high_adj"] - prev_close).abs(), (daily["low_adj"] - prev_close).abs()),
    )
    # NaN without a previous close, where the max above would otherwise fall back to high - low
    true_range = true_range.where(prev_close.notna())

    def prior_mean(values):
        mean = values.groupby(daily["symbol"], sort=False).rolling(LOOKBACK_DAYS).mean().droplevel(0)
        return mean.groupby(daily["symbol"], sort=False).shift(1)

    daily["split_factor"] = daily["open"] / daily["open_adj"]
    daily["atr"] = prior_mean(true_range) * daily["split_factor"]
    daily["avg_volume"] = prior_mean(daily["volume_adj"]) / daily["split_factor"]
    daily["eligible"] = (
        (daily["open"] > MIN_OPEN_PRICE) & (daily["avg_volume"] >= MIN_AVG_VOLUME) & (daily["atr"] > MIN_ATR)
    )
    return daily


def _needed_for_history(eligible):
    """
    `eligible` is a days x symbols bool frame. True where a symbol is eligible on any of the next
    `LOOKBACK_DAYS` sessions, i.e. where its opening bar is part of some relative volume.
    """
    upcoming = eligible.shift(-1, fill_value=False)
    # A forward-looking rolling max, as a backward one over the reversed frame
    return upcoming[::-1].rolling(LOOKBACK_DAYS, min_periods=1).max()[::-1].astype(bool)


def _session_bounds(day, open_only):
    start = pd.Timestamp(f"{day} 09:30", tz=NY_TZ)
    # Alpaca's `end` is inclusive of a bar starting on it, so stop a second short of the next one
    end = pd.Timestamp(f"{day} {'09:34:59' if open_only else '15:59:59'}", tz=NY_TZ)
    return start, end


def _day_paths(day):
    return FIVE_MIN_DIR / f"{day}.parquet", FIVE_MIN_DIR / f"{day}.json"


def _download_five_min_day(pool, day, full_symbols, open_symbols):
    """
    Bring one day's file up to the regular session for `full_symbols` and the 09:30 bar for
    `open_symbols`, fetching only what its manifest says hasn't been asked for before.

    The manifest matters because a request can come back empty (a halted or not-yet-listed
    symbol), which would otherwise be asked for again on every run.
    """
    bars_path, manifest_path = _day_paths(day)
    have_full, have_open = set(), set()
    existing = None
    if bars_path.exists():
        manifest = json.loads(manifest_path.read_text())
        have_full, have_open = set(manifest["full"]), set(manifest["open"])
        existing = pd.read_parquet(bars_path)

    need_full = set(full_symbols) - have_full
    need_open = set(open_symbols) - have_open - have_full - need_full
    if not need_full and not need_open:
        return 0

    futures = []
    for symbols, open_only in ((need_full, False), (need_open, True)):
        if symbols:
            start, end = _session_bounds(day, open_only)
            futures += _fetch_bars_chunked(pool, symbols, start, end, FIVE_MINUTES, "raw")
    fetched = _concat(futures)

    frames = [fetched] if existing is None else [existing[~existing["symbol"].isin(need_full)], fetched]
    bars = pd.concat(frames, ignore_index=True).sort_values(["ts", "symbol"], ignore_index=True)
    FIVE_MIN_DIR.mkdir(parents=True, exist_ok=True)
    bars.to_parquet(bars_path)
    manifest = {"full": sorted(have_full | need_full), "open": sorted((have_open | need_open) - need_full)}
    manifest_path.write_text(json.dumps(manifest))
    return len(fetched)


def download_five_min_bars(screened, start_day, end_day):
    """
    Download the 5-minute bars the backtest of `start_day`..`end_day` needs, per `screened`.

    Returns the days x symbols bool frame of eligibility the download was planned from.
    """
    eligible = screened.pivot(index="date", columns="symbol", values="eligible").fillna(False).astype(bool)
    start_day, end_day = pd.Timestamp(start_day).date(), pd.Timestamp(end_day).date()
    eligible.loc[(eligible.index < start_day) | (eligible.index > end_day)] = False
    history = _needed_for_history(eligible)

    total = 0
    with ThreadPoolExecutor(N_THREADS) as pool:
        for day in eligible.index:
            full_symbols = eligible.columns[eligible.loc[day]]
            open_symbols = history.columns[history.loc[day]]
            if len(full_symbols) == 0 and len(open_symbols) == 0:
                continue
            fetched = _download_five_min_day(pool, day, full_symbols, open_symbols)
            total += fetched
            if fetched:
                print(f"{day}: {len(full_symbols)} symbols eligible, {fetched} bars downloaded ({total} total)")
    return eligible


def load_five_min_bars(day):
    """One day's 5-minute bars, `ts` being each bar's start in UTC. `None` if none were downloaded."""
    bars_path, _ = _day_paths(day)
    return pd.read_parquet(bars_path) if bars_path.exists() else None


def opening_range_volumes(days):
    """Days x symbols frame of the 09:30 bar's volume, zero where a downloaded symbol had no bar."""
    volumes = {}
    for day in days:
        bars = load_five_min_bars(day)
        if bars is None:
            continue
        opening = bars[bars["ts"] == pd.Timestamp(f"{day} 09:30", tz=NY_TZ)]
        _, manifest_path = _day_paths(day)
        manifest = json.loads(manifest_path.read_text())
        requested = sorted(set(manifest["full"]) | set(manifest["open"]))
        volumes[day] = opening.set_index("symbol")["volume"].reindex(requested, fill_value=0.0)
    # NaN where a symbol's opening bar wasn't requested that day
    return pd.DataFrame(volumes).T


def _trades_paths(day):
    return TRADES_DIR / f"{day}.parquet", TRADES_DIR / f"{day}.json"


def _trades_frame(symbol, trades):
    """Alpaca trade models as a frame, less the ones `alpaca_download._trade_ticks` drops."""
    return pd.DataFrame(
        [
            (symbol, trade.timestamp, trade.price, trade.size)
            for trade in trades
            if trade.exchange != "D" and trade.size != 0 and not has_excluded_condition(trade.conditions)
        ],
        columns=["symbol", "ts", "price", "size"],
    )


def download_trades(selected, start_time, end_time, slice_minutes=15):
    """
    Download the trades of `selected` ({day: symbols}) from `start_time` up to `end_time`, both
    New York "HH:MM", into one file per day under `TRADES_DIR`.

    A day's manifest records its window and the symbols it holds, all over that whole window. A
    re-run fetches only what is missing: symbols that are new, and for a later `end_time` the
    stretch past what the day already has. A day that starts later than `start_time` is fetched
    again in full.
    """
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    total = 0
    with ThreadPoolExecutor(N_THREADS) as pool:
        for day in sorted(selected):
            trades_path, manifest_path = _trades_paths(day)
            window = [start_time, end_time]
            have, existing, had_end = set(), None, end_time
            if trades_path.exists():
                manifest = json.loads(manifest_path.read_text())
                had_start, had_end = manifest["window"]
                if had_start <= start_time:
                    have, existing = set(manifest["symbols"]), pd.read_parquet(trades_path)
                    window = [had_start, max(had_end, end_time)]
            need = sorted(set(selected[day]) - have)
            spans = [(symbol, *window) for symbol in need]
            if existing is not None and had_end < window[1]:
                spans += [(symbol, had_end, window[1]) for symbol in sorted(have)]
            if not spans:
                continue

            # `is_last=False` on every slice: a trade stamped exactly the window's end is outside it
            futures = [
                (symbol, pool.submit(_fetch_slice, TradeTick, symbol, start, end, False))
                for symbol, span_start, span_end in spans
                for start, end in pairwise(_slice_bounds(day, span_start, span_end, slice_minutes))
            ]
            frames = [] if existing is None else [existing]
            frames += [_trades_frame(symbol, future.result()) for symbol, future in futures]
            trades = pd.concat(frames, ignore_index=True).sort_values(["ts", "symbol"], ignore_index=True)
            trades.to_parquet(trades_path)
            manifest_path.write_text(json.dumps({"window": window, "symbols": sorted(have | set(need))}))
            fetched = len(trades) - (0 if existing is None else len(existing))
            total += fetched
            print(f"{day}: trades to {window[1]}, {len(need)} new symbols, {fetched} downloaded ({total} total)")


def _slice_bounds(day, start_time, end_time, slice_minutes):
    """The edges of `slice_minutes` slices from `start_time` to `end_time`, the last one shorter if need be."""
    start, end = (pd.Timestamp(f"{day} {t}", tz=NY_TZ) for t in (start_time, end_time))
    bounds = list(pd.date_range(start, end, freq=f"{slice_minutes}min"))
    return bounds if bounds[-1] == end else [*bounds, end]


def load_trades(day):
    """One day's downloaded trades, in time order. `None` if none were downloaded."""
    trades_path, _ = _trades_paths(day)
    return pd.read_parquet(trades_path) if trades_path.exists() else None


def _cached_market_bars(path, start_day, end_day, download, fetch):
    """
    The frame cached at `path` if it covers `start_day`..`end_day`, else `fetch(start, end)` over
    the two ranges together, cached in its place. `download=False` returns whatever is cached, or
    `None`.
    """
    # ISO strings, which order as dates do and can be kept in the file's metadata
    start_day, end_day = str(pd.Timestamp(start_day).date()), str(pd.Timestamp(end_day).date())
    cached = pd.read_parquet(path) if path.exists() else None
    if cached is not None:
        asked_start, asked_end = cached.attrs["range"]
        start_day, end_day = min(start_day, asked_start), max(end_day, asked_end)
        if not download or [start_day, end_day] == [asked_start, asked_end]:
            return cached
    elif not download:
        return None
    start = pd.Timestamp(start_day, tz=NY_TZ)
    end = pd.Timestamp(end_day, tz=NY_TZ) + pd.Timedelta(days=1, seconds=-1)
    bars = fetch(start, end)
    # Kept with the file, so days without a bar at either end aren't asked for again
    bars.attrs["range"] = [start_day, end_day]
    ORB_DATA_DIR.mkdir(parents=True, exist_ok=True)
    bars.to_parquet(path)
    return bars


def market_opening_bars(start_day, end_day, download=True):
    """`MARKET_SYMBOL`'s 09:30 5-minute bar of each day from `start_day` to `end_day`, indexed by date."""

    def fetch(start, end):
        bars = _fetch_bars([MARKET_SYMBOL], start, end, FIVE_MINUTES, "raw")
        local = bars["ts"].dt.tz_convert(NY_TZ)
        bars = bars[local.dt.strftime("%H:%M") == "09:30"].drop(columns="symbol")
        bars.index = local[bars.index].dt.date
        return bars

    return _cached_market_bars(MARKET_OPENING_BARS_PATH, start_day, end_day, download, fetch)


def market_overnight_gaps_bps(start_day, end_day, download=True):
    """
    {day: `MARKET_SYMBOL`'s open against the close before, in basis points}, dividends and splits
    adjusted for. Fetched from `DAILY_WARMUP_CALENDAR_DAYS` early so the first day has a close before it.
    """

    def fetch(start, end):
        bars = _fetch_bars([MARKET_SYMBOL], start, end, TimeFrame.Day, "all").drop(columns="symbol")
        bars.index = bars["ts"].dt.tz_convert(NY_TZ).dt.date
        return bars

    early = pd.Timestamp(start_day) - pd.Timedelta(days=DAILY_WARMUP_CALENDAR_DAYS)
    bars = _cached_market_bars(MARKET_DAILY_BARS_PATH, early, end_day, download, fetch)
    if bars is None:
        return {}
    return ((bars["open"] / bars["close"].shift(1) - 1) * 10_000).dropna().to_dict()


def stock_overnight_gaps_bps():
    """{(day, symbol): open against the close before, in basis points}, from the cached daily bars."""
    daily = pd.read_parquet(DAILY_BARS_PATH, columns=["symbol", "date", "open_adj", "close_adj"])
    daily = daily.sort_values(["symbol", "date"], ignore_index=True)
    gaps = (daily["open_adj"] / daily.groupby("symbol", sort=False)["close_adj"].shift(1) - 1) * 10_000
    known = gaps.notna()
    return dict(zip(zip(daily["date"][known], daily["symbol"][known], strict=True), gaps[known], strict=True))


def market_opening_moves_bps(start_day, end_day, download=True):
    """{day: the market's open-to-close move over its opening range, in basis points}."""
    bars = market_opening_bars(start_day, end_day, download)
    if bars is None:
        return {}
    return ((bars["close"].round(2) / bars["open"].round(2) - 1) * 10_000).to_dict()


def build_universe(screened, start_day, end_day):
    """
    The backtest's per-day candidates: {day: {symbol: (atr, avg_opening_range_volume)}}.

    Holds every symbol that passes the daily criteria on that day and has the opening range volume
    of all `LOOKBACK_DAYS` sessions before it. Everything in it is known before that day's open.
    """
    start_day, end_day = pd.Timestamp(start_day).date(), pd.Timestamp(end_day).date()
    all_days = sorted(screened["date"].unique())
    volumes = opening_range_volumes(all_days)
    factors = screened.pivot(index="date", columns="symbol", values="split_factor").reindex(
        index=volumes.index, columns=volumes.columns
    )
    # In split-adjusted share units, so the days of one window are comparable
    adjusted = volumes * factors
    avg_adjusted = adjusted.rolling(LOOKBACK_DAYS).mean().shift(1)
    avg_volume = avg_adjusted / factors

    universe = {}
    candidates = screened[screened["eligible"] & (screened["date"] >= start_day) & (screened["date"] <= end_day)]
    for day, rows in candidates.groupby("date"):
        if day not in avg_volume.index:
            continue
        day_avg = avg_volume.loc[day]
        universe[day] = {
            row.symbol: (float(row.atr), float(day_avg[row.symbol]))
            for row in rows.itertuples()
            if row.symbol in day_avg.index and day_avg[row.symbol] > 0
        }
    return universe


def prepare_orb_data(start_day, end_day, download=True, exchanges=("NASDAQ",)):
    """
    Return (universe, screened) for the symbols of `exchanges` over `start_day`..`end_day`,
    downloading whatever is missing first.

    `download=False` builds the universe from what is already on disk, without calling Alpaca.
    """
    daily = download_daily_bars(start_day, end_day, exchanges) if download else pd.read_parquet(DAILY_BARS_PATH)
    # The cache may hold more exchanges than were asked for
    screened = screen(daily[daily["symbol"].isin(exchange_symbols(exchanges, download))])
    if download:
        download_five_min_bars(screened, start_day, end_day)
    return build_universe(screened, start_day, end_day), screened


if __name__ == "__main__":
    universe, _ = prepare_orb_data("2026-01-01", "2026-11-10")
    sizes = pd.Series({day: len(symbols) for day, symbols in universe.items()})
    print(f"{len(universe)} days, {sizes.mean():.0f} eligible symbols per day ({sizes.min()} to {sizes.max()})")
