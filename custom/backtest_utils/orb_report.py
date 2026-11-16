"""Performance statistics for the ORB backtest, laid out like Table 2 of the paper."""

import numpy as np
import pandas as pd
from alpaca.data.timeframe import TimeFrame

from custom.backtest_utils.alpaca_download import NY_TZ
from custom.backtest_utils.orb_data import _fetch_bars
from custom.backtest_utils.orb_data import load_five_min_bars


TRADING_DAYS_PER_YEAR = 252
BENCHMARK_SYMBOL = "SPY"


def daily_returns(trades: pd.DataFrame, selections: pd.DataFrame) -> pd.Series:
    """
    The account's return on each backtest day.

    `selections` has every day with the equity it started on, and every position is closed the
    day it is opened, so a day's return is its trades' net PnL over that equity.
    """
    start_equity = selections.set_index("day")["equity"]
    pnl = trades.groupby("day")["pnl"].sum() if len(trades) else pd.Series(dtype=float)
    return (pnl.reindex(start_equity.index, fill_value=0.0) / start_equity).rename("return")


def benchmark_returns(days) -> pd.Series:
    """Close-to-close returns of `BENCHMARK_SYMBOL` on `days`, dividends and splits adjusted for."""
    start = pd.Timestamp(min(days), tz=NY_TZ) - pd.Timedelta(days=10)
    end = pd.Timestamp(max(days), tz=NY_TZ) + pd.Timedelta(days=1, seconds=-1)
    bars = _fetch_bars([BENCHMARK_SYMBOL], start, end, TimeFrame.Day, "all")
    closes = bars.set_index(bars["ts"].dt.tz_convert(NY_TZ).dt.date)["close"]
    return closes.pct_change().reindex(days).rename("benchmark")


def return_stats(returns: pd.Series, benchmark: pd.Series | None = None) -> dict:
    """Return the paper's Table 2 statistics of daily `returns`, with alpha and beta given `benchmark`."""
    equity = (1 + returns).cumprod()
    total_return = equity.iloc[-1] - 1
    volatility = returns.std() * np.sqrt(TRADING_DAYS_PER_YEAR)
    stats = {
        "Total Return": total_return,
        "IRR": (1 + total_return) ** (TRADING_DAYS_PER_YEAR / len(returns)) - 1,
        "Volatility": volatility,
        "Sharpe Ratio": returns.mean() * TRADING_DAYS_PER_YEAR / volatility if volatility else np.nan,
        # Of the mean daily return against zero
        "t-stat": returns.mean() / returns.std() * np.sqrt(len(returns)) if volatility else np.nan,
        # Of days, as the paper's 54.9% for the S&P 500 shows; the share of winning trades is far lower
        "Hit Ratio": (returns > 0).mean(),
        "MDD": (1 - equity / equity.cummax().clip(lower=1)).max(),
        "Worst Day": returns.min(),
    }
    if benchmark is not None:
        # returns = alpha + beta * benchmark, as in the paper; alpha is annualized
        beta, alpha = np.polyfit(benchmark.to_numpy(), returns.to_numpy(), 1)
        stats["Alpha"] = alpha * TRADING_DAYS_PER_YEAR
        stats["Beta"] = beta
    return stats


def flag_unresolved_entry_bars(trades: pd.DataFrame, minutes: int, ticks_until: str | None = None) -> pd.DataFrame:
    """
    Add `unresolved`: True where the trade outlived the bar it entered on, yet that bar also
    traded at its stop loss price.

    A bar doesn't say whether its low came before or after its high. The backtest guesses (see
    `add_bar_venue`), and when it guesses the adverse extreme came first the position survives the
    bar. With a stop 10% of the ATR from the entry that covers most trades, so how they are
    treated decides the result: `pessimistic_trades` has the other extreme.

    An entry before `ticks_until` (New York "HH:MM") was matched on trades, not a bar, so the
    order it and its stop loss were reached in is known and it is never unresolved.
    """
    trades = trades.copy()
    if len(trades) == 0:
        return trades.assign(unresolved=pd.Series(dtype=bool))
    bar_span = pd.Timedelta(minutes=minutes)
    entry_bar_close = trades["entry_time"].dt.floor(f"{minutes}min")
    # An entry whose trigger was already in the market fills at submission, between bars
    entered_on_bar = trades["entry_time"] - entry_bar_close < pd.Timedelta(seconds=1)
    outlived_bar = trades["exit_time"].dt.floor(f"{minutes}min") > entry_bar_close
    if ticks_until is not None:
        entered_on_bar &= trades["entry_time"].dt.strftime("%H:%M") >= ticks_until

    ranges = []
    for day, day_trades in trades.groupby("day"):
        bars = load_five_min_bars(day)
        bars = bars[bars["symbol"].isin(day_trades["symbol"])]
        bars = bars.assign(day=day, bar_close=bars["ts"] + bar_span)
        ranges.append(bars[["day", "symbol", "bar_close", "high", "low"]])
    keys = pd.DataFrame(
        {"day": trades["day"], "symbol": trades["symbol"], "bar_close": entry_bar_close.dt.tz_convert("UTC")}
    )
    entry_bar = keys.merge(pd.concat(ranges), how="left", on=["day", "symbol", "bar_close"])
    is_long = (trades["side"] == "long").to_numpy()
    stop_price = trades["entry_price"].to_numpy() + np.where(is_long, -1, 1) * trades["stop_distance"].to_numpy()
    low, high = entry_bar["low"].to_numpy(), entry_bar["high"].to_numpy()
    reached_stop = np.where(is_long, low <= stop_price, high >= stop_price)
    trades["unresolved"] = (entered_on_bar & outlived_bar).to_numpy() & reached_stop
    return trades


def pessimistic_trades(trades: pd.DataFrame, commission_per_share: float) -> pd.DataFrame:
    """`trades` with every `unresolved` one stopped out at its stop loss price instead."""
    trades = trades.copy()
    stopped_pnl = -(trades["stop_distance"] + 2 * commission_per_share) * trades["qty"]
    risk = trades["stop_distance"] * trades["qty"]
    trades["pnl"] = trades["pnl"].where(~trades["unresolved"], stopped_pnl)
    trades["pnl_r"] = trades["pnl"] / risk
    return trades


SIMULATED = "ORB + Rel Vol"
PESSIMISTIC = "ORB + Rel Vol (pessimistic)"


def orb_report(trades: pd.DataFrame, selections: pd.DataFrame, commission_per_share: float):
    """
    Return (summary, daily): the paper's Table 2 and the per-day returns and equity behind it.

    `trades` needs `unresolved` from `flag_unresolved_entry_bars`. The summary has the strategy as
    simulated, its pessimistic bound (see `pessimistic_trades`; its returns are each day's PnL over
    the simulated run's equity that morning) and the benchmark over the same days.
    """
    returns = daily_returns(trades, selections)
    pessimistic = daily_returns(pessimistic_trades(trades, commission_per_share), selections)
    benchmark = benchmark_returns(list(returns.index))

    summary = pd.DataFrame(
        {
            SIMULATED: return_stats(returns, benchmark),
            PESSIMISTIC: return_stats(pessimistic, benchmark),
            BENCHMARK_SYMBOL: return_stats(benchmark, benchmark),
        }
    ).T
    if not trades["unresolved"].any():
        summary = summary.drop(index=PESSIMISTIC)  # Identical to the simulated row
    daily = pd.DataFrame({"return": returns, "return_pessimistic": pessimistic, "benchmark": benchmark})
    daily["equity"] = selections.set_index("day")["equity"] * (1 + returns)
    daily["equity_pessimistic"] = daily["equity"].iloc[0] / (1 + returns.iloc[0]) * (1 + pessimistic).cumprod()
    return summary, daily


def format_summary(summary: pd.DataFrame) -> str:
    """Return `orb_report`'s summary as a table of percentages, the ratios in it left as numbers."""
    as_ratio = {"Sharpe Ratio", "t-stat", "Beta"}
    formatted = summary.copy().astype(object)
    for column in summary.columns:
        fmt = "{:.2f}" if column in as_ratio else "{:.1%}"
        formatted[column] = summary[column].map(fmt.format)
    return formatted.to_string()


def format_trade_stats(trades: pd.DataFrame, commission_per_share: float, exit_time: str = "16:00") -> str:
    """Return a few lines on the trades behind a report. `exit_time` is when the strategy closes what is left."""
    if len(trades) == 0:
        return "No trades"
    pessimistic = pessimistic_trades(trades, commission_per_share)
    lines = [
        f"Trades: {len(trades)} over {trades['day'].nunique()} days "
        f"({len(trades) / trades['day'].nunique():.1f} per day), "
        f"{(trades['exit_time'].dt.strftime('%H:%M') < exit_time).mean():.1%} closed before the {exit_time} exit",
        f"Entry bars that also traded at the stop loss, with the trade surviving: {trades['unresolved'].mean():.1%}",
    ]
    cases = [(SIMULATED, trades)] + ([(PESSIMISTIC, pessimistic)] if trades["unresolved"].any() else [])
    for name, frame in cases:
        by_side = frame.groupby("side")["pnl_r"].mean()
        lines.append(
            f"{name}: {(frame['pnl'] > 0).mean():.1%} winners, average {frame['pnl_r'].mean():.3f}R "
            f"(long {by_side.get('long', np.nan):.3f}R, short {by_side.get('short', np.nan):.3f}R), "
            f"total {frame['pnl_r'].sum():.1f}R, net ${frame['pnl'].sum():,.2f}"
        )
    return "\n".join(lines)


def plot_equity(
    daily: pd.DataFrame, starting_capital: float, path, title: str = "5-minute opening range breakout"
) -> None:
    """Save the equity curve against the benchmark's as html, on a log scale as in the paper's Figure 5."""
    import plotly.graph_objects as go

    days = pd.to_datetime(daily.index)
    benchmark_equity = starting_capital * (1 + daily["benchmark"]).cumprod()
    fig = go.Figure()
    fig.add_scatter(x=days, y=daily["equity"], name=SIMULATED, line={"color": "#1f4fd8", "width": 3})
    fig.add_scatter(
        x=days, y=daily["equity_pessimistic"], name=PESSIMISTIC, line={"color": "#1f4fd8", "width": 2, "dash": "dot"}
    )
    fig.add_scatter(x=days, y=benchmark_equity, name=BENCHMARK_SYMBOL, line={"color": "#d62728", "width": 1.5})
    fig.update_yaxes(type="log", tickprefix="$", tickformat=",.0f")
    fig.update_layout(title=title, template="plotly_white")
    fig.write_html(path)
