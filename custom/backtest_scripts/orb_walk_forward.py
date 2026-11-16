"""
Walk-forward tuning of the opening range breakout (custom/strategies/orb.py).

Every `test_days` sessions, each parameter set in `PARAMETER_GRID` is scored on the `train_days`
sessions before, and the best one trades the next `test_days`. No session is ever traded with
parameters that saw it. Uses `custom.backtest_utils.orb_fast_sim`, so read its caveats.

    python -m custom.backtest_scripts.orb_walk_forward
    python -m custom.backtest_scripts.orb_walk_forward nautilus   # the same schedule, backtested

The second runs the chosen parameters day by day through `run_orb_backtest`, which is the result
of record, and sets its daily returns against the fast simulator's.
"""

import sys
from itertools import product

import numpy as np
import pandas as pd

from custom.backtest_utils.orb_data import market_opening_moves_bps
from custom.backtest_utils.orb_data import market_overnight_gaps_bps
from custom.backtest_utils.orb_data import stock_overnight_gaps_bps
from custom.backtest_utils.orb_fast_sim import load_records
from custom.backtest_utils.orb_fast_sim import simulate_trade
from custom.backtest_utils.orb_fast_sim import trade_return
from custom.strategies.orb import OrbStrategyConfig
from custom.utils.paths import data_subdir


# What is tuned. The first three change how a trade plays out, the rest which trades are taken.
PARAMETER_GRID = {
    "cutoff": ["09:40", "10:00", None],
    "stop_atr": [0.10, 0.20, 0.50],
    "take_profit_r": [None, 10.0],
    "side": ["both", "long", "short"],
    "min_opening_move_atr": [0.0, 0.25],
    "min_opening_dollar_volume": [0.0, 5_000_000.0],
    # No longs when SPY's opening range fell this many basis points, no shorts when it rose as much
    "market_against_bps": [None, 10.0],
}
EXECUTION_PARAMETERS = ("cutoff", "stop_atr", "take_profit_r")
# Which records a value of each other parameter takes, given `record_features`. A parameter left
# out of a grid has the first value here, which takes everything.
SELECTION_FILTERS = {
    "side": ("both", lambda f, v: f["side"] == (1 if v == "long" else -1)),
    "min_opening_move_atr": (0.0, lambda f, v: f["move"] >= v),
    "min_opening_dollar_volume": (0.0, lambda f, v: f["dollars"] >= v),
    "market_against_bps": (None, lambda f, v: f["market_against"] < v),
    # As `market_against_bps`, for the overnight gap (open against the close before) of SPY and of
    # the stock itself: no shorts after a gap up of this many basis points, no longs after one down
    "market_gap_against_bps": (None, lambda f, v: f["market_gap_against"] < v),
    "stock_gap_against_bps": (None, lambda f, v: f["stock_gap_against"] < v),
}
# Staying out is a choice too: it wins whenever nothing scored above zero in training
CASH = "cash"


def record_features(records):
    """
    What the selection parameters filter on, as one array per feature over `records`.

    The `_against` ones are how many basis points SPY's opening range, SPY's overnight gap and the
    stock's own overnight gap went against the record's breakout. Zero where unknown.
    """
    days = sorted({record["day"] for record in records})
    side = np.sign([record["close"] - record["open"] for record in records])
    market_bps = market_opening_moves_bps(days[0], days[-1])
    market_gaps = market_overnight_gaps_bps(days[0], days[-1])
    stock_gaps = stock_overnight_gaps_bps()
    return {
        "side": side,
        "move": np.array([abs(record["close"] - record["open"]) / record["atr"] for record in records]),
        "dollars": np.array([record["volume"] * record["close"] for record in records]),
        "market_against": -side * np.array([market_bps.get(record["day"], 0.0) for record in records]),
        "market_gap_against": -side * np.array([market_gaps.get(record["day"], 0.0) for record in records]),
        "stock_gap_against": -side
        * np.array([stock_gaps.get((record["day"], record["symbol"]), 0.0) for record in records]),
    }


def daily_returns_by_parameters(records, grid=None):
    """(parameter sets, days, returns[set, day]) for every combination in `grid`, plus cash."""
    grid = PARAMETER_GRID if grid is None else grid
    config = OrbStrategyConfig()
    days = sorted({record["day"] for record in records})
    position = {day: i for i, day in enumerate(days)}
    day_index = np.array([position[record["day"]] for record in records])
    features = record_features(records)
    selection_names = list(SELECTION_FILTERS)
    selection_values = [grid.get(name, [SELECTION_FILTERS[name][0]]) for name in selection_names]
    execution_defaults = {"cutoff": "10:00", "stop_atr": 0.10, "take_profit_r": None}

    parameter_sets, rows = [CASH], [np.zeros(len(days))]
    for execution in product(*(grid.get(name, [execution_defaults[name]]) for name in EXECUTION_PARAMETERS)):
        execution = dict(zip(EXECUTION_PARAMETERS, execution, strict=True))
        returns = np.zeros(len(records))
        for i, record in enumerate(records):
            trade = simulate_trade(record, **execution)
            if trade is not None:
                returns[i] = trade_return(trade, config)
        for selection in product(*selection_values):
            taken = np.ones(len(records), bool)
            for name, value in zip(selection_names, selection, strict=True):
                default, takes = SELECTION_FILTERS[name]
                if value != default:
                    taken &= takes(features, value)
            rows.append(np.bincount(day_index[taken], weights=returns[taken], minlength=len(days)))
            parameter_sets.append({**execution, **dict(zip(selection_names, selection, strict=True))})
    return parameter_sets, days, np.array(rows)


def t_stat(returns, axis=-1):
    """Of the mean daily return against zero. Zero where the returns don't vary."""
    deviation = returns.std(axis=axis, ddof=1)
    safe = np.where(deviation > 0, deviation, 1)
    return np.where(deviation > 0, returns.mean(axis=axis) / safe * np.sqrt(returns.shape[axis]), 0.0)


def walk_forward(returns, first_test, train_days, test_days, min_score=None):
    """
    [(first test day index, end index, chosen set index, its training t-stat)] from `first_test` on.

    Each block's set is the one with the highest t-stat over the `train_days` days before it. With
    `min_score`, a block whose best set scored below it is sat out in cash (set 0).
    """
    blocks = []
    for start in range(first_test, returns.shape[1], test_days):
        scores = t_stat(returns[:, start - train_days : start])
        best = int(np.argmax(scores))
        if min_score is not None and scores[best] < min_score:
            best = 0
        blocks.append((start, min(start + test_days, returns.shape[1]), best, float(scores[best])))
    return blocks


def walk_forward_ensemble(returns, first_test, train_days, test_days, top_k=1, min_score=None):
    """
    The daily returns from `first_test` on of trading, each block, the `top_k` sets by t-stat over
    the `train_days` days before it at 1/`top_k` of the size each.

    With `min_score`, sets that scored below it are left out and their share stays in cash, so the
    account trades smaller when fewer sets are convincing and not at all when none is.
    """
    out = []
    for start in range(first_test, returns.shape[1], test_days):
        scores = t_stat(returns[:, start - train_days : start])
        chosen = np.argsort(scores)[::-1][:top_k]
        if min_score is not None:
            chosen = chosen[scores[chosen] >= min_score]
        out.append(returns[chosen, start : start + test_days].sum(axis=0) / top_k)
    return np.concatenate(out)


def stitched(returns, blocks):
    """Return the daily returns of trading each of `walk_forward`'s blocks with its chosen set."""
    return np.concatenate([returns[best, start:end] for start, end, best, _ in blocks])


def describe(parameters):
    """Return a parameter set as a short line, leaving out the filters it doesn't use."""
    if parameters == CASH:
        return CASH
    parts = [
        f"cutoff {parameters['cutoff'] or 'none'}",
        f"stop {parameters['stop_atr']:.2f} ATR",
        f"TP {parameters['take_profit_r']:.0f}R" if parameters["take_profit_r"] else "no TP",
        parameters["side"],
    ]
    if parameters["min_opening_move_atr"]:
        parts.append(f"move >= {parameters['min_opening_move_atr']} ATR")
    if parameters["min_opening_dollar_volume"]:
        parts.append(f"${parameters['min_opening_dollar_volume'] / 1e6:.0f}M+")
    if parameters["market_against_bps"] is not None:
        parts.append(f"not against SPY {parameters['market_against_bps']:.0f}bp")
    if parameters["market_gap_against_bps"] is not None:
        parts.append(f"not against SPY gap {parameters['market_gap_against_bps']:.0f}bp")
    if parameters["stock_gap_against_bps"] is not None:
        parts.append(f"not against own gap {parameters['stock_gap_against_bps']:.0f}bp")
    return ", ".join(parts)


def to_config(parameters) -> OrbStrategyConfig | None:
    """A parameter set as the strategy config that trades it. `None` for cash."""
    if parameters == CASH:
        return None
    return OrbStrategyConfig(
        entry_cutoff=parameters["cutoff"],
        stop_loss_atr_fraction=parameters["stop_atr"],
        take_profit_r=parameters["take_profit_r"],
        side=parameters["side"],
        min_opening_move_atr=parameters["min_opening_move_atr"],
        min_opening_dollar_volume=parameters["min_opening_dollar_volume"],
        market_against_bps=parameters["market_against_bps"],
    )


def run_walk_forward_in_nautilus(
    data_start="2025-07-01", test_start="2026-01-01", end_day="2026-11-10", train_days=60, test_days=5
):
    """
    Backtest the walk-forward's schedule of parameters in nautilus on full-session trades, and
    compare each day with the fast simulator that chose them.

    Returns (summary, comparison frame of the two daily returns).
    """
    from custom.backtest_scripts.orb_backtest_runner import run_orb_backtest

    parameter_sets, days, returns = daily_returns_by_parameters(load_records(data_start, end_day))
    first_test = next(i for i, day in enumerate(days) if str(day) >= test_start)
    blocks = walk_forward(returns, first_test, train_days, test_days)
    schedule = {days[i]: to_config(parameter_sets[best]) for start, end, best, _ in blocks for i in range(start, end)}
    simulated = pd.Series(stitched(returns, blocks), index=days[first_test:], name="fast_sim")

    label = f"_walk_forward_train{train_days}_test{test_days}"
    summary, daily, _ = run_orb_backtest(
        test_start, end_day, OrbStrategyConfig(), download=False, label=label, schedule=schedule
    )
    both = pd.concat([daily["return"].rename("nautilus"), simulated], axis=1)
    missing = both.isna().any(axis=1)
    if missing.any():
        print(f"\n{missing.sum()} days in only one of the two: {list(both.index[missing])}")
    both = both.fillna(0.0)
    print(f"\n{'':10}{'total return':>14}{'t-stat':>8}")
    for name in both:
        print(f"{name:10}{np.prod(1 + both[name]) - 1:>+14.1%}{float(t_stat(both[name].to_numpy())):>8.2f}")
    difference = both["nautilus"] - both["fast_sim"]
    print(
        f"Daily returns: correlation {both['nautilus'].corr(both['fast_sim']):.3f}, "
        f"mean difference {difference.mean():+.4%}, largest {difference.abs().max():.2%} on {difference.abs().idxmax()}"
    )
    directory = data_subdir("backtest_runs", "ORB", f"walk_forward_{test_start}_{end_day}")
    both.to_csv(directory / f"nautilus_vs_fast_sim_train{train_days}_test{test_days}.csv")
    return summary, both


def run_walk_forward(
    data_start="2025-07-01",
    test_start="2026-01-01",
    end_day="2026-11-10",
    train_days=60,
    test_days=5,
    train_grid=(20, 40, 60, 80, 100),
    test_grid=(1, 2, 5, 10),
):
    """
    Print and save the walk-forward of `test_start`..`end_day` for `train_days`/`test_days`, and
    how the total return and t-stat vary over `train_grid` x `test_grid`.

    Returns (blocks frame, sensitivity frame).
    """
    parameter_sets, days, returns = daily_returns_by_parameters(load_records(data_start, end_day))
    first_test = next(i for i, day in enumerate(days) if str(day) >= test_start)
    if first_test < max(train_grid):
        raise ValueError(f"Only {first_test} sessions before {test_start}; need {max(train_grid)}")

    rows = []
    for train, test in product(train_grid, test_grid):
        out = stitched(returns, walk_forward(returns, first_test, train, test))
        total_return = np.prod(1 + out) - 1
        rows.append({"train_days": train, "test_days": test, "total_return": total_return, "t_stat": t_stat(out)})
    sensitivity = pd.DataFrame(rows)

    blocks = walk_forward(returns, first_test, train_days, test_days)
    out = stitched(returns, blocks)
    equity = np.cumprod(1 + out)
    table = pd.DataFrame(
        [
            {
                "from": days[start],
                "to": days[end - 1],
                "parameters": describe(parameter_sets[best]),
                "train_t_stat": score,
                "return": np.prod(1 + returns[best, start:end]) - 1,
                "cumulative": equity[end - first_test - 1] - 1,
            }
            for start, end, best, score in blocks
        ]
    )

    pd.set_option("display.width", 250, "display.max_colwidth", 90, "display.max_rows", 500)
    print(f"Walk-forward {days[first_test]} to {days[-1]}: tuned on the previous {train_days} sessions, ")
    print(f"traded for the next {test_days}, {len(parameter_sets) - 1} parameter sets plus cash\n")
    shown = table.copy()
    for column in ("return", "cumulative"):
        shown[column] = shown[column].map("{:+.2%}".format)
    shown["train_t_stat"] = shown["train_t_stat"].map("{:.2f}".format)
    print(shown.to_string(index=False))
    print(f"\nTotal return {equity[-1] - 1:+.1%}, t-stat {t_stat(out):.2f} over {len(out)} sessions")
    tested = returns[:, first_test:]
    fixed = pd.DataFrame({"total_return": np.prod(1 + tested, axis=1) - 1, "t_stat": t_stat(tested)})
    print(
        f"For scale, the {len(fixed) - 1} fixed parameter sets over the same sessions: total return "
        f"median {fixed['total_return'][1:].median():+.1%}, best {fixed['total_return'].max():+.1%}; "
        f"t-stat median {fixed['t_stat'][1:].median():.2f}, best {fixed['t_stat'].max():.2f}"
    )
    print("\nTotal return by training days (rows) and test days (columns)")
    print(sensitivity.pivot(index="train_days", columns="test_days", values="total_return").map("{:+.1%}".format))
    print("\nt-stat by training days (rows) and test days (columns)")
    print(sensitivity.pivot(index="train_days", columns="test_days", values="t_stat").map("{:.2f}".format))

    directory = data_subdir("backtest_runs", "ORB", f"walk_forward_{test_start}_{end_day}")
    table.to_csv(directory / f"blocks_train{train_days}_test{test_days}.csv", index=False)
    sensitivity.to_csv(directory / "sensitivity.csv", index=False)
    print(f"\nSaved to {directory}")
    return table, sensitivity


if __name__ == "__main__":
    if sys.argv[1:] == ["nautilus"]:
        run_walk_forward_in_nautilus()
    else:
        run_walk_forward()
