"""并跑 Paper 候选专用的 NT 模拟账户。"""

from nautilus_trader.backtest.config import BacktestEngineConfig
from nautilus_trader.backtest.config import SimulationModuleConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.common.config import LoggingConfig
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.data import InstrumentClose
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.enums import InstrumentCloseType
from nautilus_trader.model.enums import LiquiditySide
from nautilus_trader.model.enums import OmsType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Money
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy
from src.arbitrage.paper.nt_fee import PolymarketBacktestFee
from src.arbitrage.paper.polymarket import PolymarketPaperExchange


class _ExchangeAccess(SimulationModule):
    def process(self, ts_now):
        pass


class _Orders(Strategy):
    def __init__(self, fills):
        super().__init__()
        self.fills = fills
        self.rejections = {}

    def on_order_filled(self, event):
        if not str(event.client_order_id).startswith("EXPIRATION-LEG-"):
            self.fills[str(event.client_order_id)] = {
                "size": float(event.last_qty), "price": float(event.last_px),
                "commission": float(event.commission),
            }

    def on_order_denied(self, event):
        self.rejections[str(event.client_order_id)] = event.reason

    def on_order_rejected(self, event):
        self.rejections[str(event.client_order_id)] = event.reason


class NativeParallelExchange:
    """每个候选使用一个 NT 账户并共享其各场资金。"""

    public_trade_crosses = staticmethod(PolymarketPaperExchange.public_trade_crosses)

    def __init__(self, balance):
        self.markets = {}
        self.fee_rates = {}
        self.fills = {}
        self.instruments = {}
        self.timestamp = 0
        self.starting_balance = balance
        self.engine = None

    def _start(self, first_instrument):
        self.settlement_prices = {first_instrument.id: 0.0}
        self.venue = Venue("POLYMARKET")
        self.engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        access = _ExchangeAccess(SimulationModuleConfig())
        self.engine.add_venue(
            self.venue, OmsType.NETTING, AccountType.CASH, [Money(self.starting_balance, USDC)],
            fee_model=PolymarketBacktestFee(), modules=[access], use_message_queue=False,
            settlement_prices=self.settlement_prices,
        )
        self.matcher = access.exchange
        self.strategy = _Orders(self.fills)
        self.engine.add_strategy(self.strategy)
        self.matcher.initialize_account()
        self.engine.kernel.start()

    def advance(self, timestamp):
        # 同一策略账户的各场队列共享 NT 时钟。
        self.timestamp = max(timestamp, self.timestamp)
        self.strategy.clock.set_time(self.timestamp)
        self.matcher.process(self.timestamp)

    def register(self, pair_id, instrument):
        if self.engine is None:
            self._start(instrument)
        token = str(instrument.id)
        self.markets[token] = pair_id
        self.fee_rates[token] = instrument.taker_fee
        if self.instruments.get(token) is instrument:
            return
        fields = type(instrument).to_dict(instrument)
        # 以比赛赛果驱动结算。
        fields["expiration_ns"] = 4_102_444_800_000_000_000
        simulated = type(instrument).from_dict(fields)
        if token not in self.instruments:
            # 撮合器保留该表的引用。具体兑付价在终场写入。
            self.settlement_prices[instrument.id] = 0.0
            self.engine.add_instrument(simulated)
        else:
            self.engine.kernel.data_engine.process(simulated)
            self.matcher.update_instrument(simulated)
        self.instruments[token] = instrument

    async def quote(self, pair_id, instrument, bid, ask, timestamp):
        self.register(pair_id, instrument)
        if bid is not None and ask is not None and (bid <= 0 or ask <= 0 or bid >= ask):
            return
        self.advance(timestamp)
        bid_price = Price(bid if bid is not None else 0, instrument.price_precision)
        ask_price = Price(ask if ask is not None else 1, instrument.price_precision)
        if bid_price >= ask_price:
            return
        self.matcher.process_quote_tick(QuoteTick(
            instrument.id, bid_price, ask_price,
            Quantity(1_000_000 if bid is not None else 0, instrument.size_precision),
            Quantity(1_000_000 if ask is not None else 0, instrument.size_precision),
            self.timestamp, self.timestamp,
        ))

    async def place_order(self, order, timestamp):
        self.advance(timestamp)
        account = self.matcher.get_account()
        if order.side == OrderSide.BUY:
            balance = float(account.balance_total(USDC))
            reserved = sum(float(open_order.price) * float(open_order.leaves_qty)
                           for open_order in self.matcher.get_open_bid_orders())
            if float(order.price) * float(order.quantity) > balance - reserved + 1e-9:
                return {"success": False, "errorMsg": "insufficient paper balance"}
        else:
            held = sum(float(position.quantity) for position in
                       self.strategy.cache.positions_open(instrument_id=order.instrument_id))
            reserved = sum(float(open_order.leaves_qty)
                           for open_order in self.matcher.get_open_ask_orders(order.instrument_id))
            if float(order.quantity) > held - reserved + 1e-9:
                return {"success": False, "errorMsg": "insufficient paper position"}
        native = self.strategy.order_factory.limit(
            instrument_id=order.instrument_id, order_side=order.side,
            quantity=order.quantity, price=order.price, time_in_force=order.time_in_force,
            post_only=order.post_only, reduce_only=order.side == OrderSide.SELL,
            client_order_id=order.client_order_id, tags=order.tags,
        )
        self.strategy.submit_order(native)
        key = str(native.client_order_id)
        if (reason := self.strategy.rejections.pop(key, None)) is not None:
            return {"success": False, "errorMsg": reason}
        return {"success": True, "orderID": key, "canceled": native.status.name == "CANCELED"}

    def _order(self, order_id):
        return self.strategy.cache.order(ClientOrderId(order_id))

    async def cancel(self, order_id):
        order = self._order(order_id)
        if order is None:
            return False
        if order.is_open:
            self.strategy.cancel_order(order)
        return order.status.name == "CANCELED"

    def fill_trade(self, order_id, _price, timestamp):
        order = self._order(order_id)
        if order is not None and order.is_open:
            self.advance(timestamp)
            self.matcher.get_matching_engine(order.instrument_id).apply_fills(
                order, [(order.price, order.leaves_qty)], LiquiditySide.MAKER,
            )

    def settle_market(self, pair_id, payouts, timestamp):
        if self.engine is None:
            return
        self.advance(timestamp)
        tokens = dict.fromkeys(payouts)
        tokens.update(dict.fromkeys(token for token, market in self.markets.items() if market == pair_id))
        for token in tokens:
            instrument = self.instruments[token]
            payout = payouts.get(token, 0.0)
            self.settlement_prices[instrument.id] = payout
            self.matcher.process_instrument_close(InstrumentClose(
                instrument.id, Price(payout, instrument.price_precision), InstrumentCloseType.CONTRACT_EXPIRED,
                self.timestamp, self.timestamp,
            ))

    def forget(self, pair_id):
        for token in [token for token, market in self.markets.items() if market == pair_id]:
            self.markets.pop(token)
            self.fee_rates.pop(token)

    def balance_units(self):
        if self.engine is None:
            return round(self.starting_balance * 1_000_000)
        return round(self.matcher.get_account().balance_total(USDC).as_decimal() * 1_000_000)

    async def stop(self):
        if self.engine is not None:
            self.engine.kernel.stop()
            self.engine.dispose()
            self.engine = None
