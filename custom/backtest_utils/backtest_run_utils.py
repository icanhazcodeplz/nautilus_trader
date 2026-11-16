import shutil
from decimal import Decimal
import traceback
import glob
import os

from custom.backtest_scripts.backtest_config import DATA_VENUE, prob_fill_on_limit, latency_model
from custom.backtest_scripts.backtest_config import OPEN_REPLACE_LATENCY_WINDOWS
from custom.backtest_utils.open_replace_latency import OpenReplaceLatency
from custom.nt_extensions.limit_fill_model import LimitFillModel
from custom.nt_extensions.per_share_fee_model import PerShareFeeModel
from custom.nt_extensions.trade_through_fill_model import TradeThroughFillModel
from custom.utils.orders_to_trades import orders_to_trades
from custom.backtest_utils.load_catalog_data import BACKTESTING_CATALOG
from custom.utils.run_utils import performance_stats
from nautilus_trader.common.component import Logger
from nautilus_trader.backtest.engine import BacktestEngine, BacktestEngineConfig
from nautilus_trader.cache.config import CacheConfig
from nautilus_trader.config import LoggingConfig
from nautilus_trader.model.currencies import USD
from nautilus_trader.model.enums import AccountType, BookType, OmsType
from nautilus_trader.model.events import (
    OrderAccepted,
    OrderCanceled,
    OrderExpired,
    OrderFilled,
    OrderInitialized,
    OrderUpdated,
)
from nautilus_trader.model.identifiers import TraderId, Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.persistence.config import StreamingConfig

log = Logger(name="backtest_run_utils")


def build_backtest_engine(artifacts_location, log_level, controller=None, bypass_logging=False):
    """Build a BacktestEngine with standard logging, cache, and streaming config.

    Clears any existing *.log files in artifacts_location.

    `bypass_logging` skips initializing the Rust logger. It can only be initialized once per
    process, so a second engine in the same process panics unless every engine bypasses it.
    """
    streaming = None
    if artifacts_location is not None:
        streaming = StreamingConfig(
            catalog_path=str(artifacts_location),
            include_types=[OrderInitialized, OrderFilled, OrderAccepted, OrderCanceled, OrderUpdated, OrderExpired],
            replace_existing=True,
        )
        for log_file in glob.glob(os.path.join(str(artifacts_location), "*.log")):
            os.remove(log_file)

    engine = BacktestEngine(
        config=BacktestEngineConfig(
            trader_id=TraderId("M-1"),
            logging=LoggingConfig(
                log_level=log_level,
                log_level_file="DEBUG" if artifacts_location is not None else None,
                log_directory=str(artifacts_location) if artifacts_location is not None else "logs",
                log_file_name="DEBUG",
                log_file_max_size=int(10e6),
                log_file_max_backup_count=50,
                log_component_levels=dict(
                    RiskEngine="WARNING",
                    Portfolio="WARNING",
                ),
                use_pyo3=False,
                bypass_logging=bypass_logging,
            ),
            cache=CacheConfig(tick_capacity=1000, bar_capacity=1000),
            streaming=streaming,
            controller=controller,
        )
    )

    # Register the parquet catalog so request_trade_ticks / request_quote_ticks /
    # request_bars called from a strategy's on_start() actually serve data via
    # on_historical_data. Without this, BacktestMarketDataClient no-ops on requests.
    engine.kernel.data_engine.register_catalog(BACKTESTING_CATALOG)

    return engine


def add_default_venue(engine, random_seed):
    engine.add_venue(
        venue=Venue(DATA_VENUE),
        book_type=BookType.L1_MBP,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(100000.0, USD)],
        fill_model=LimitFillModel(prob_fill_on_limit=prob_fill_on_limit, random_seed=random_seed),
        reject_stop_orders=False,
        latency_model=latency_model,
    )
    if OPEN_REPLACE_LATENCY_WINDOWS:
        engine.add_actor(
            OpenReplaceLatency(
                exec_engine=engine.kernel.exec_engine,
                windows=OPEN_REPLACE_LATENCY_WINDOWS,
                modify_latency_ns=latency_model.update_latency_nanos,
                cancel_latency_ns=latency_model.cancel_latency_nanos,
            ),
        )


def add_bar_venue(engine, starting_capital, leverage, commission_per_share):
    """
    Add a venue for strategies that trade on bars rather than ticks.

    Orders are matched against each bar's open, high, low and close in turn, a stop order filling
    at its trigger price, or at the open when the bar gaps through it. The tick venue's latency
    and limit fill models model sub-second behavior, which a bar can't resolve, so neither is used.
    """
    engine.add_venue(
        venue=Venue(DATA_VENUE),
        book_type=BookType.L1_MBP,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=USD,
        starting_balances=[Money(starting_capital, USD)],
        default_leverage=Decimal(leverage),
        fee_model=PerShareFeeModel(commission_per_share, USD),
        # Without it a limit order (the ORB take profit) never fills; see the model
        fill_model=TradeThroughFillModel(),
        # A stop order whose trigger is already in the market fills at the market
        reject_stop_orders=False,
        # Whether a bar's high or low came first is unknown; guess from which the open is nearer
        bar_adaptive_high_low_ordering=True,
        # Process an order as it is submitted, not after the bar that prompted it. A stop loss
        # sent on an entry's fill is then working for the rest of the entry's bar, and fills at
        # its own price there. Queued, it would arrive after the bar and fill at the close.
        use_message_queue=False,
    )


def run_strategy(strategy, engine: BacktestEngine, run_config, artifacts_io=None, raise_errors=False):
    """
    Run `strategy` on a backtest engine and return its performance stats.

    Live runs go through `custom.managers.multiple_stocks.MultipleStocks` instead.

    An exception during the run is logged and swallowed. `raise_errors` re-raises it after cleanup
    instead, for callers that must not treat a failed run's stats as a result (and whose logging
    may be bypassed, hiding the log line).
    """
    strategy.initialize(artifacts_io=artifacts_io, trader_helper=None)
    engine.add_strategy(strategy=strategy)

    try:
        engine.run()
    except Exception as e:
        log.error(f"Exception during run with params {run_config}: {e}")
        log.error(f"Traceback:\n{traceback.format_exc()}")
        if raise_errors:
            raise
    finally:
        orders_report = engine.trader.generate_orders_report()
        stats = performance_stats(engine.portfolio.analyzer)
        if artifacts_io is not None:
            artifacts_io.save_orders_report(orders_report)
            artifacts_io.save_performance_metrics(stats)
            artifacts_io.save_config(run_config)

        engine.dispose()

    return stats


def save_backtest_order_updates(engine, artifacts_io):
    from nautilus_trader.persistence.catalog.parquet import ParquetDataCatalog

    catalog = ParquetDataCatalog(str(artifacts_io.directory))
    relevant_order_updates = catalog.read_backtest(instance_id=str(engine.kernel.instance_id))

    # Drop the same event object seen twice: OrderFilled is published once from
    # _handle_order_fill and once from _handle_event in engine.pyx, and the writer subscribes to
    # every topic. Keyed on `event_id` (which is what order events hash on) via a dict rather than
    # a set, so the surviving order is the streamed one rather than an arbitrary hash order.
    by_id = {}
    for event in relevant_order_updates:
        by_id.setdefault(event.id, event)
    relevant_order_updates = list(by_id.values())

    # Collapse repeated OrderUpdated events for one order down to the last one. A modify re-sent
    # while the first is still in flight is applied twice by the venue, so the same resize shows up
    # as two events. Grouped on (client_order_id, quantity, price, trigger_price), so a genuine
    # reprice at an unchanged quantity is kept.
    latest_update = {}
    for event in relevant_order_updates:
        if not isinstance(event, OrderUpdated):
            continue
        key = (event.client_order_id, event.quantity, event.price, event.trigger_price)
        incumbent = latest_update.get(key)
        if incumbent is None or event.ts_init >= incumbent.ts_init:
            latest_update[key] = event

    kept_updates = set(latest_update.values())
    relevant_order_updates = [
        event for event in relevant_order_updates if not isinstance(event, OrderUpdated) or event in kept_updates
    ]

    # `sort` is stable, so events sharing a ts_event keep the order they were streamed in.
    relevant_order_updates.sort(key=lambda e: e.ts_event)
    artifacts_io.save_backtest_order_updates_to_pkl(relevant_order_updates)
    shutil.rmtree(artifacts_io.directory / "backtest", ignore_errors=True)


def analyze_trades(trades, print_report=False):
    # TODO: Move to run_utils.py and use in live runs?
    if len(trades) == 0:
        return 0
    trades = trades.copy()
    trades = trades[trades["avg_exit_price"] > 0]
    trade_count = len(trades)
    if trade_count == 0:
        return 0
    wins = len(trades[trades["pnl"] > 0])
    losses = len(trades[trades["pnl"] < 0])
    scratches = len(trades[trades["pnl"] == 0])
    win_ratio = round(wins / trade_count, 3)
    if print_report:
        print(f"\nTrades:  {trade_count}   {wins}|{losses}|{scratches} = {win_ratio}")
        print(f"Total PnL: ${round(trades['pnl'].sum(), 2)} | Per trade: ${round(trades['pnl'].mean(), 3)}\n")
    return win_ratio


def analyze_backtest(artifacts_io):
    p_mets = artifacts_io.load_performance_metrics()
    print("\n".join(f"{k}: {round(v, 2)}" for k, v in p_mets.items()))

    orders_report = artifacts_io.load_orders_report()
    trades, exit_legs = orders_to_trades(orders_report)
    analyze_trades(trades, print_report=True)
