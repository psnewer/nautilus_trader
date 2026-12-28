"""NT 模拟交易所使用的 Polymarket 费率。"""

from decimal import Decimal

from nautilus_trader.adapters.polymarket.common.parsing import calculate_commission
from nautilus_trader.backtest.models.fee import FeeModel
from nautilus_trader.model.objects import Money
from src.arbitrage.common.venues import POLYMARKET


class PolymarketBacktestFee(FeeModel):
    """按市场费率计算成交费用。原生到期兑付免收交易费。"""

    def get_commission(self, order, fill_qty, fill_px, instrument):
        if f"EXPIRATION_{POLYMARKET}_CLOSE" in (order.tags or ()):
            return Money(0, instrument.quote_currency)
        commission = calculate_commission(
            Decimal(str(fill_qty)),
            Decimal(str(fill_px)),
            instrument.taker_fee,
            order.liquidity_side,
        )
        return Money(commission, instrument.quote_currency)
