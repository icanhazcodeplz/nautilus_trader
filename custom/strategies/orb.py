"""
The 5-minute opening range breakout on "Stocks in Play".

From Zarattini, Barbon & Aziz, "A Profitable Day Trading Strategy For The U.S. Equity Market"
(custom/5min_momentum_paper.pdf). What was tried with it, and how it did, is written up in
custom/claude_plans/orb-5min-backtest-experiments.md.

Each day, of the stocks that pass the daily criteria (see `custom/backtest_utils/orb_data.py`),
the `top_n` with the highest relative volume in the opening range are traded: a stop order at the
range's high if the range closed up, at its low if it closed down, a stop loss 10% of the ATR from
the fill, and whatever is left closed at the end of the session.

One departure from the paper by default: an entry that hasn't triggered by `entry_cutoff` (10:00)
is canceled, where the paper leaves it working all day. The rest are off by default; see the
comments in `OrbStrategyConfig`:

- `take_profit_r` closes a position at a multiple of its risk, and `exit_time` can be earlier.
- `min_opening_move_atr` and `min_opening_dollar_volume` skip selected symbols whose opening range
  was indecisive or thin. `FILTERED_ORB_CONFIG` is the setting of these found on 2026's trades.
- `side` trades only the long or the short breakouts, and `skip_unshortable_shorts` leaves out
  the shorts the broker wouldn't lend for.
- `market_against_bps` skips breakouts against the direction the market (SPY) took over the same
  opening range.
- `exchanges` widens the candidates beyond NASDAQ, and `min_entry_price` and `max_entry_price`
  narrow them to a price range.
- `allocation_slots` sizes each position as a larger share of the account.

A `schedule` gives chosen days a config of their own (or none, to sit the day out), which is how
the walk-forward tuning of `custom/backtest_scripts/orb_walk_forward.py` is run.

Unlike `BaseStrategy` this trades many symbols from one account, on bars, so it stands alone.
"""

from datetime import date

import pandas as pd

from custom.strategies.base import ET_TZ
from nautilus_trader.common.enums import LogColor
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.data import Bar
from nautilus_trader.model.data import BarType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.events import PositionClosed
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy


def orb_bar_type(symbol: str, venue: str, minutes: int) -> BarType:
    """Return the type of the externally aggregated bars the strategy trades `symbol` on."""
    return BarType.from_str(f"{symbol}.{venue}-{minutes}-MINUTE-LAST-EXTERNAL")


class OrbStrategyConfig(StrategyConfig, frozen=True, kw_only=True):
    """Settings of `OrbStrategy`. The defaults are the paper's, but for `entry_cutoff`."""

    venue: str = "ALPACA"
    opening_range_minutes: int = 5
    # Positions per day, taken from the highest relative volume down. Each is allocated 1/top_n of
    # the account.
    top_n: int = 20
    # Each position is allocated 1/allocation_slots of the account instead, for a selection that
    # leaves most of its slots empty. Nothing stops more than this many being ordered on a day.
    allocation_slots: int | None = None
    min_relative_volume: float = 1.0
    min_open_price: float = 5.0
    # Only symbols whose entry would trigger between these prices are traded. `None` leaves that
    # side open. With `rank_within_entry_prices` they alone are ranked, so the `top_n` are the
    # highest relative volumes among them. Without it every symbol is ranked, and those of the
    # `top_n` outside the prices aren't ordered, their slots staying empty.
    min_entry_price: float | None = None
    max_entry_price: float | None = None
    rank_within_entry_prices: bool = True
    # Alpaca's names for the exchanges whose symbols are candidates; see `orb_data.EXCHANGES`
    exchanges: tuple[str, ...] = ("NASDAQ",)
    stop_loss_atr_fraction: float = 0.10
    # Share of a position's allocated capital lost if its stop loss fills at its price
    risk_per_trade: float = 0.01
    # Cap on a position's notional, as a multiple of its allocated capital
    max_leverage: float = 4.0
    market_open: str = "09:30"
    # An entry that hasn't triggered by this time is canceled, so a symbol that breaks out later
    # isn't traded that day. `None` leaves entries working until `exit_time`.
    entry_cutoff: str | None = "10:00"
    exit_time: str = "16:00"
    # Of the `top_n`, only those whose opening range moved at least this many ATRs from open to
    # close, and traded at least this many dollars, are ordered. Their slots stay empty.
    min_opening_move_atr: float = 0.0
    min_opening_dollar_volume: float = 0.0
    # A limit order this many stop distances in profit from each fill. `None` holds to `exit_time`.
    take_profit_r: float | None = None
    # "long" or "short" orders only the selected symbols that broke that way
    side: str = "both"
    # Longs aren't ordered on a day `market_symbol`'s opening range fell at least this many basis
    # points from its open to its close, nor shorts on a day it rose that much. `None` orders both.
    market_against_bps: float | None = None
    market_symbol: str = "SPY"
    # Shorts aren't ordered in the symbols the strategy is given as `unshortable`. Their slots stay
    # empty.
    skip_unshortable_shorts: bool = False


# Chosen on 2026-01-02..2026-11-10, the same days it is reported on. See the note where it is run.
FILTERED_ORB_CONFIG = OrbStrategyConfig(
    entry_cutoff="09:40",
    min_opening_move_atr=0.25,
    min_opening_dollar_volume=5_000_000,
    take_profit_r=10.0,
)


def entry_price_allowed(config: OrbStrategyConfig, open_price, high, low, close) -> bool:
    """Whether an opening range's breakout order would sit within `config`'s entry prices."""
    # A doji isn't ordered, and is placed by its open
    entry_price = high if close > open_price else low if close < open_price else open_price
    if config.min_entry_price is not None and entry_price < config.min_entry_price:
        return False
    return config.max_entry_price is None or entry_price <= config.max_entry_price


def rank_by_relative_volume(opening, day_universe, config: OrbStrategyConfig) -> list[tuple[float, str]]:
    """
    The day's selection: the `top_n` (relative_volume, symbol) of those that pass, highest first.

    `opening` is each symbol's opening range as (symbol, open, high, low, close, volume) and
    `day_universe` that day's {symbol: (atr, avg_opening_range_volume)}. A function of its own so
    the backtest runner can tell which symbols a day will select, and load finer data for just those.
    """
    ranked = []
    for symbol, open_price, high, low, close, volume in opening:
        if symbol not in day_universe or open_price <= config.min_open_price:
            continue
        if config.rank_within_entry_prices and not entry_price_allowed(config, open_price, high, low, close):
            continue
        relative_volume = volume / day_universe[symbol][1]
        if relative_volume >= config.min_relative_volume:
            ranked.append((relative_volume, symbol))
    ranked.sort(reverse=True)
    return ranked[: config.top_n]


class OrbStrategy(Strategy):
    """The opening range breakout described in this module's docstring, on bars or trade ticks."""

    # Bars are stamped at their close, and several share a timestamp. A day's selection and its
    # exit run this long after, once every bar stamped at that time has been seen.
    _AFTER_BARS = pd.Timedelta(seconds=1)

    # What a day's config in a `schedule` may change. The rest are needed before a day's selection
    # or size the account, and always come from the strategy's own config.
    SCHEDULED_FIELDS = (
        "entry_cutoff",
        "stop_loss_atr_fraction",
        "take_profit_r",
        "side",
        "min_opening_move_atr",
        "min_opening_dollar_volume",
        "market_against_bps",
    )

    def __init__(
        self,
        config: OrbStrategyConfig,
        universe: dict[date, dict[str, tuple[float, float]]],
        schedule: dict[date, OrbStrategyConfig | None] | None = None,
        unshortable: frozenset[str] = frozenset(),
    ) -> None:
        """
        Create the strategy for the days in `universe`.

        `universe` is {day: {symbol: (atr, avg_opening_range_volume)}}: the symbols that pass the
        daily criteria on each day, with the two numbers the strategy needs about the 14 sessions
        before it. See `custom.backtest_utils.orb_data.build_universe`.

        `schedule` is {day: config} for the days that trade with other settings than `config`: its
        `SCHEDULED_FIELDS` are used that day, or with `None` nothing is ordered at all.

        `unshortable` is the symbols the broker won't lend, for `skip_unshortable_shorts`. See
        `custom.backtest_utils.orb_data.unshortable_symbols`.
        """
        super().__init__(config)
        self.universe = universe
        self.schedule = schedule or {}
        self.unshortable = unshortable
        self.venue = Venue(config.venue)
        # One row per closed position; see `on_position_closed`
        self.trades: list[dict] = []
        # One row per day: how many symbols were candidates, selected and ordered
        self.selections: list[dict] = []

        self._day_by_opening_bar_ns: dict[int, date] = {}
        self._day_by_alert: dict[str, date] = {}
        self._opening_bars: dict[date, list[Bar]] = {}
        # What was decided at selection for each entry order and, once it fills, each instrument
        self._entry_by_order = {}
        self._entry_by_instrument = {}

    def on_start(self) -> None:
        """Subscribe to every candidate's bars and set each day's selection, cutoff and exit alerts."""
        symbols = sorted({symbol for day_symbols in self.universe.values() for symbol in day_symbols})
        for symbol in symbols:
            self.subscribe_bars(orb_bar_type(symbol, self.config.venue, self.config.opening_range_minutes))
        self.subscribe_bars(
            orb_bar_type(self.config.market_symbol, self.config.venue, self.config.opening_range_minutes)
        )

        now = self.clock.utc_now()
        for day in self.universe:
            opening_bar_close = self._et(day, self.config.market_open) + pd.Timedelta(
                minutes=self.config.opening_range_minutes
            )
            exit_at = self.session_end(day, self.config)
            if opening_bar_close < now:
                continue
            self._day_by_opening_bar_ns[opening_bar_close.value] = day
            alerts = [
                (f"select-{day}", opening_bar_close + self._AFTER_BARS, self._on_select),
                (f"exit-{day}", exit_at, self._on_exit),
            ]
            day_config = self._config_for(day)
            if day_config is not None and day_config.entry_cutoff is not None:
                alerts.append((f"cutoff-{day}", self._et(day, day_config.entry_cutoff), self._on_entry_cutoff))
            for name, alert_time, callback in alerts:
                self._day_by_alert[name] = day
                self.clock.set_time_alert(name=name, alert_time=alert_time, callback=callback)

    def _config_for(self, day: date) -> OrbStrategyConfig | None:
        """The config whose `SCHEDULED_FIELDS` apply on `day`, or `None` if it is sat out."""
        return self.schedule.get(day, self.config)

    @classmethod
    def session_end(cls, day: date, config: OrbStrategyConfig) -> pd.Timestamp:
        """When `day`'s positions are closed: once the bar stamped `exit_time` has been seen."""
        return cls._et(day, config.exit_time) + cls._AFTER_BARS

    @staticmethod
    def _et(day: date, wall_clock: str) -> pd.Timestamp:
        return pd.Timestamp(f"{day} {wall_clock}", tz=ET_TZ).tz_convert("UTC")

    def on_bar(self, bar: Bar) -> None:
        """Keep the bars that close an opening range, for that day's selection."""
        day = self._day_by_opening_bar_ns.get(bar.ts_event)
        if day is not None:
            self._opening_bars.setdefault(day, []).append(bar)

    def _on_select(self, event) -> None:
        day = self._day_by_alert[event.name]
        day_universe = self.universe[day]
        # Yesterday's, kept until now as its positions close after the exit alert has returned
        self._entry_by_order.clear()
        self._entry_by_instrument.clear()
        bars = {bar.bar_type.instrument_id.symbol.value: bar for bar in self._opening_bars.pop(day, [])}
        market_bar = bars.pop(self.config.market_symbol, None)
        market_bps = None
        if market_bar is not None:
            market_bps = (float(market_bar.close) / float(market_bar.open) - 1) * 10_000
        opening = [
            (symbol, float(bar.open), float(bar.high), float(bar.low), float(bar.close), float(bar.volume))
            for symbol, bar in bars.items()
        ]
        ranked = rank_by_relative_volume(opening, day_universe, self.config)

        account = self.portfolio.account(self.venue)
        equity = float(account.balance_total(USD))
        allocated = equity / (self.config.allocation_slots or self.config.top_n)
        day_config = self._config_for(day)
        if day_config is not None and day_config.market_against_bps is not None and market_bps is None:
            self.log.warning(f"{day}: no opening bar for {self.config.market_symbol}; not filtering on it")
        ordered = 0
        for relative_volume, symbol in ranked if day_config is not None else ():
            atr = day_universe[symbol][0]
            ordered += self._submit_entry(
                day, day_config, symbol, atr, relative_volume, bars[symbol], allocated, market_bps
            )

        self.selections.append(
            {
                "day": day,
                "equity": equity,
                "market_bps": market_bps,
                "candidates": len(day_universe),
                "selected": len(ranked),
                "ordered": ordered,
            }
        )
        self.log.info(
            f"{day}: equity {equity:,.2f}, {len(day_universe)} candidates, {len(ranked)} selected, {ordered} ordered",
            color=LogColor.BLUE,
        )

    def _submit_entry(
        self,
        day: date,
        day_config: OrbStrategyConfig,
        symbol: str,
        atr: float,
        relative_volume: float,
        bar: Bar,
        allocated: float,
        market_bps: float | None,
    ) -> bool:
        """Place the breakout stop order for one selected symbol. False if there is nothing to place."""
        opening, closing = float(bar.open), float(bar.close)
        if closing == opening:
            return False  # A doji gives no direction
        if not entry_price_allowed(self.config, opening, float(bar.high), float(bar.low), closing):
            return False
        if abs(closing - opening) < day_config.min_opening_move_atr * atr:
            return False
        if float(bar.volume) * closing < day_config.min_opening_dollar_volume:
            return False
        is_long = closing > opening
        if day_config.side != "both" and day_config.side != ("long" if is_long else "short"):
            return False
        if not is_long and self.config.skip_unshortable_shorts and symbol in self.unshortable:
            return False
        if day_config.market_against_bps is not None and market_bps is not None:
            market_against = -market_bps if is_long else market_bps
            if market_against >= day_config.market_against_bps:
                return False
        instrument = self.cache.instrument(bar.bar_type.instrument_id)
        trigger_price = instrument.make_price(float(bar.high) if is_long else float(bar.low))

        stop_distance = day_config.stop_loss_atr_fraction * atr
        qty_by_risk = self.config.risk_per_trade * allocated / stop_distance
        qty_by_leverage = self.config.max_leverage * allocated / float(trigger_price)
        qty = int(min(qty_by_risk, qty_by_leverage))
        if qty < 1:
            return False

        order = self.order_factory.stop_market(
            instrument_id=instrument.id,
            order_side=OrderSide.BUY if is_long else OrderSide.SELL,
            quantity=Quantity.from_int(qty),
            trigger_price=trigger_price,
        )
        self._entry_by_order[order.client_order_id] = {
            "day": day,
            "symbol": symbol,
            "side": "long" if is_long else "short",
            "relative_volume": relative_volume,
            "atr": atr,
            "stop_distance": stop_distance,
            "take_profit_r": day_config.take_profit_r,
            "trigger_price": float(trigger_price),
        }
        self.submit_order(order)
        return True

    def on_order_filled(self, event: OrderFilled) -> None:
        """Protect each fill of an entry with a stop loss and, if set, a take profit."""
        entry = self._entry_by_order.get(event.client_order_id)
        if entry is None:
            return  # A stop loss or the end-of-day close
        self._entry_by_instrument[event.instrument_id] = entry

        # One stop loss per fill, each measured from its own fill price
        is_long = event.order_side == OrderSide.BUY
        instrument = self.cache.instrument(event.instrument_id)
        offset = -entry["stop_distance"] if is_long else entry["stop_distance"]
        stop_loss = self.order_factory.stop_market(
            instrument_id=event.instrument_id,
            order_side=OrderSide.SELL if is_long else OrderSide.BUY,
            quantity=event.last_qty,
            trigger_price=instrument.make_price(float(event.last_px) + offset),
            reduce_only=True,
        )
        self.submit_order(stop_loss)
        if entry["take_profit_r"] is not None:
            target = float(event.last_px) - entry["take_profit_r"] * offset
            take_profit = self.order_factory.limit(
                instrument_id=event.instrument_id,
                order_side=stop_loss.side,
                quantity=event.last_qty,
                price=instrument.make_price(target),
                reduce_only=True,
            )
            self.submit_order(take_profit)

    def _on_entry_cutoff(self, event) -> None:
        for order in self.cache.orders_open(strategy_id=self.id):
            if order.client_order_id in self._entry_by_order:
                self.cancel_order(order)

    def _on_exit(self, event) -> None:
        for order in self.cache.orders_open(strategy_id=self.id):
            self.cancel_order(order)
        for position in self.cache.positions_open(strategy_id=self.id):
            self.close_position(position)

    def on_position_closed(self, event: PositionClosed) -> None:
        """Cancel what is left of the position's exit orders and record the trade."""
        # Whichever of the stop loss and take profit didn't close it
        for order in self.cache.orders_open(instrument_id=event.instrument_id, strategy_id=self.id):
            if order.client_order_id not in self._entry_by_order:
                self.cancel_order(order)
        # Not popped: an entry filled in parts can be stopped out of one part before the next fills
        entry = self._entry_by_instrument.get(event.instrument_id)
        if entry is None:
            self.log.error(f"Position closed on {event.instrument_id} without a recorded entry")
            return
        qty = float(event.peak_qty)
        pnl = float(event.realized_pnl)  # Net of commissions
        risk = entry["stop_distance"] * qty
        self.trades.append(
            {
                **entry,
                "qty": qty,
                "entry_price": event.avg_px_open,
                "exit_price": event.avg_px_close,
                "entry_time": pd.Timestamp(event.ts_opened, unit="ns", tz="UTC").tz_convert(ET_TZ),
                "exit_time": pd.Timestamp(event.ts_closed, unit="ns", tz="UTC").tz_convert(ET_TZ),
                "pnl": pnl,
                "pnl_r": pnl / risk,
            }
        )
