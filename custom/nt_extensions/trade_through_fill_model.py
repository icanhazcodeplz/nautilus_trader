from nautilus_trader.backtest.models import FillModel
from nautilus_trader.model import BookOrder
from nautilus_trader.model.book import OrderBook
from nautilus_trader.model.enums import BookType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import OrderType


class TradeThroughFillModel(FillModel):
    """
    Fills a resting limit order in full, at its own price, once a trade prints beyond that price.

    In this fork the matching engine fills a limit order only from the book its fill model hands
    back, and the default model hands back none, so without a model like this one a limit order
    never fills. A trade at the limit price itself doesn't fill it: where the order stood in the
    queue is unknown. Other order types get no book, which leaves them to the engine's own logic.
    """

    def get_orderbook_for_fill_simulation(self, instrument, order, best_bid, best_ask, quote, last_trade):
        """Return a book holding `order`'s whole size at its price once a trade is through it, else `None`."""
        if order.order_type != OrderType.LIMIT or last_trade is None:
            return None
        is_buy = order.side == OrderSide.BUY
        if (is_buy and last_trade.price >= order.price) or (not is_buy and last_trade.price <= order.price):
            return None
        book = OrderBook(instrument_id=instrument.id, book_type=BookType.L2_MBP)
        resting = BookOrder(
            side=OrderSide.SELL if is_buy else OrderSide.BUY,
            price=order.price,
            size=order.leaves_qty,
            order_id=1,
        )
        book.add(resting, 0, 0)
        return book
