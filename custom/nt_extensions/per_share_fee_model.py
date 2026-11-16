from nautilus_trader.backtest.models import FeeModel
from nautilus_trader.model.objects import Money


class PerShareFeeModel(FeeModel):
    """
    Charges `commission_per_share` on every share filled.

    `PerContractFeeModel` takes its rate as a `Money`, which rounds a sub-cent rate like $0.0035
    to zero, so the rate is kept as a float here and only the fill's total is rounded.
    """

    def __init__(self, commission_per_share: float, currency) -> None:
        """Charge `commission_per_share`, in `currency`, on every share filled."""
        self._commission_per_share = commission_per_share
        self._currency = currency

    def get_commission(self, order, fill_qty, fill_px, instrument) -> Money:
        """Return the commission on one fill of `fill_qty` shares."""
        return Money(self._commission_per_share * float(fill_qty), self._currency)
