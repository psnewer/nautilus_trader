"""用 NT 模拟交易所执行离线回放生成的单场 PM 策略计划。"""

from decimal import Decimal
from types import SimpleNamespace

from nautilus_trader.backtest.config import BacktestEngineConfig
from nautilus_trader.backtest.config import SimulationModuleConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.modules import SimulationModule
from nautilus_trader.common.config import LoggingConfig
from nautilus_trader.core import Data
from nautilus_trader.model.currencies import USDC
from nautilus_trader.model.data import CustomData
from nautilus_trader.model.data import DataType
from nautilus_trader.model.data import InstrumentClose
from nautilus_trader.model.data import QuoteTick
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.enums import AssetClass
from nautilus_trader.model.enums import InstrumentCloseType
from nautilus_trader.model.enums import LiquiditySide
from nautilus_trader.model.enums import OmsType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import TimeInForce
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import BinaryOption
from nautilus_trader.model.objects import Money
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity
from nautilus_trader.trading.strategy import Strategy
from scripts.arbitrage_audit import replay_strategy_log as replay
from src.arbitrage.paper.nt_fee import PolymarketBacktestFee
from src.arbitrage.paper.polymarket import PolymarketPaperExchange
from src.arbitrage.risk.portfolio import OutcomeExposure


class _Start(Data):
    def __init__(self, timestamp):
        self._timestamp = timestamp

    @property
    def ts_init(self):
        return self._timestamp

    @property
    def ts_event(self):
        return self._timestamp


class _ExchangeAccess(SimulationModule):
    def process(self, ts_now):
        pass

    def log_diagnostics(self, logger):
        pass

    def reset(self):
        pass


class _Orders(Strategy):
    def __init__(self):
        super().__init__()
        self.fills = {}
        self.errors = {}

    def on_order_filled(self, event):
        self.fills.setdefault(str(event.client_order_id), []).append(event)

    def on_order_denied(self, event):
        self.errors[str(event.client_order_id)] = event.reason

    def on_order_rejected(self, event):
        self.errors[str(event.client_order_id)] = event.reason


class NativeReplayExecution:
    """从 NT 成交和仓位构建策略使用的回放视图。"""

    def __init__(self, pair, starting_balance, fees, timestamp, outcome):
        self._pair = pair
        self._starting_balance = starting_balance
        self.balance = starting_balance
        self.outcome = outcome
        self.settlement_payout = None
        self.timestamp = timestamp
        self.store = self
        self.exchange = SimpleNamespace(fees=fees)
        self.sides = ("yes", "no")
        self.sequence = 0
        self.native_orders = {}
        self.audit_orders = {}
        self.orders = _Orders()
        tokens = {side: InstrumentId.from_str(replay.INSTRUMENT_IDS["POLYMARKET", side])
                  for side in self.sides}
        rates = {iid: fees.get(str(iid), fees.get("*")) for iid in tokens.values()}
        if any(rate is None for rate in rates.values()):
            raise ValueError(f"{pair}: NT 回放要求明确 PM 手续费率")
        self.engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(bypass_logging=True)))
        module = _ExchangeAccess(SimulationModuleConfig())
        winner = "yes" if outcome and outcome.winner == "home" else "no"
        self.venue = tokens["yes"].venue
        self.engine.add_venue(
            self.venue, OmsType.NETTING, AccountType.CASH, [Money(starting_balance, USDC)],
            fee_model=PolymarketBacktestFee(), modules=[module], use_message_queue=False,
            settlement_prices={iid: float(side == winner) for side, iid in tokens.items()} if outcome else None,
        )
        self.matcher = module.exchange
        for side, iid in tokens.items():
            self.engine.add_instrument(BinaryOption(
                instrument_id=iid, raw_symbol=iid.symbol, asset_class=AssetClass.ALTERNATIVE,
                currency=USDC, price_precision=3, size_precision=2,
                price_increment=Price.from_str("0.001"), size_increment=Quantity.from_str("0.01"),
                activation_ns=0, expiration_ns=4_102_444_800_000_000_000,
                min_quantity=Quantity.from_int(5), maker_fee=Decimal(0), taker_fee=rates[iid],
                outcome=side, description=pair, ts_event=0, ts_init=0,
            ))
        self.engine.add_strategy(self.orders)
        self._run_clock_marker(timestamp)

    def _run_clock_marker(self, timestamp):
        marker = _Start(timestamp)
        self.engine.add_data([CustomData(DataType(_Start), marker)], client_id=ClientId("REPLAY"))
        self.engine.run(streaming=True)
        self.engine.clear_data()

    def _advance(self, timestamp):
        self.timestamp = timestamp
        self.orders.clock.set_time(timestamp)
        self.matcher.process(timestamp)

    def _quote(self, side, bid, ask, timestamp):
        if bid is not None and ask is not None and (bid <= 0 or ask <= 0 or bid >= ask):
            return
        iid = InstrumentId.from_str(replay.INSTRUMENT_IDS["POLYMARKET", side])
        bid_price = Price(bid if bid is not None else 0, 3)
        ask_price = Price(ask if ask is not None else 1, 3)
        if bid_price >= ask_price:
            return
        self.matcher.process_quote_tick(QuoteTick(
            iid, bid_price, ask_price,
            Quantity(1_000_000 if bid is not None else 0, 2),
            Quantity(1_000_000 if ask is not None else 0, 2),
            timestamp, timestamp,
        ))

    async def feed(self, cache, timestamp, score, period):
        books = [(side, *replay._best_prices(cache, replay.INSTRUMENT_IDS["POLYMARKET", side]))
                 for side in self.sides]
        await self.feed_market_frame(cache, {"books": books, "ts_processed": timestamp}, score, period)

    async def feed_market_frame(self, cache, frame, score, period):
        timestamp = frame["ts_processed"]
        self._advance(timestamp)
        for side, bid, ask in frame["books"]:
            side = {"home": "yes", "away": "no"}.get(side, side)
            if side in self.sides:
                self._quote(side, bid, ask, timestamp)
        self._sync(cache, timestamp, score, period)

    def feed_trade(self, cache, frame, score, period):
        timestamp = frame["ts_processed"]
        self._advance(timestamp)
        ticks = {
            replay.INSTRUMENT_IDS["POLYMARKET", side]: tick
            for tick in frame["ticks"]
            if (side := {"home": "yes", "away": "no"}.get(tick["outcome"], tick["outcome"])) in self.sides
        }
        for audit in cache.orders_open():
            tick = ticks.get(audit.instrument_id)
            if tick is None:
                continue
            order = self.native_orders[audit.client_order_id]
            if not PolymarketPaperExchange.public_trade_crosses(
                audit.side, order.time_in_force.name, audit.price, float(tick["price"]),
                tick["aggressor"] == "BUYER", audit.ts_submitted, frame["ts_event"], frame["ts_received"],
            ):
                continue
            # 原事件时间用于逐单准入。NT 负责已命中订单的成交、手续费和仓位。
            self.matcher.get_matching_engine(order.instrument_id).apply_fills(
                order, [(order.price, order.leaves_qty)], LiquiditySide.MAKER,
            )
        self._sync(cache, timestamp, score, period)

    def outcome_exposures(self, _pair_id, _account_id=None, include_realized_pnl=True):
        positions = {str(position.instrument_id): position for position in self.orders.cache.positions_open()}
        sizes, costs = {}, {}
        for side in self.sides:
            position = positions.get(replay.INSTRUMENT_IDS["POLYMARKET", side])
            sizes[side] = float(position.quantity) if position is not None else 0.0
            costs[side] = sizes[side] * position.avg_px_open if position is not None else 0.0
        cash = self.balance - self._starting_balance if include_realized_pnl else -sum(costs.values())
        return {side: OutcomeExposure(cash + sizes[side], costs["no" if side == "yes" else "yes"])
                for side in self.sides}

    profit_gate_allows = replay._PaperReplay.profit_gate_allows

    async def submit(self, plan, *, source_tree, cache, risk_config, share, timestamp, event,
                     score, period, phase, trigger_ratio, risk_by_order=None):
        specs = [prepared.spec for prepared in plan.orders]
        risks = [risk_config] * len(specs) if risk_by_order is None else risk_by_order
        def deny(reason):
            return [replay._denial(timestamp, event, score, period, phase, source_tree, reason, specs)]

        if any(not replay._probability_risk_allows([spec], risk) for spec, risk in zip(specs, risks, strict=True)):
            return deny("probability_denied")
        for spec, risk in zip(specs, risks, strict=True):
            allowed, reason = self.profit_gate_allows([spec], risk, share)
            if not allowed:
                return deny(reason)

        self._advance(timestamp)
        for prepared in plan.orders:
            if prepared.venue.upper() != "POLYMARKET":
                return deny("non_pm_unsupported")
            spec = prepared.spec
            self.sequence += 1
            identifier = f"REPLAY-{self.sequence:06d}"
            iid = InstrumentId.from_str(str(spec["instrument_id"]))
            side = str(spec["side"]).upper()
            tif = str(spec.get("time_in_force") or "GTC")
            order = self.orders.order_factory.limit(
                instrument_id=iid, order_side=OrderSide[side], quantity=Quantity(float(spec["qty"]), 2),
                price=Price(float(spec["price"]), 3), time_in_force=TimeInForce["IOC" if tif == "FAK" else tif],
                post_only=bool(spec.get("post_only")), reduce_only=side == "SELL", client_order_id=ClientOrderId(identifier),
            )
            self.orders.submit_order(order)
            if (reason := self.orders.errors.pop(identifier, None)) is not None:
                return deny(reason)
            self.native_orders[identifier] = order
            audit = replay._Order(
                identifier, str(iid), side, float(order.price), float(order.quantity), "POLYMARKET",
                str(prepared.role).lower(), replay._order_tags(spec, score, timestamp), timestamp,
                position_id=spec.get("position_id"), submit_score=score, submit_period=period,
                submit_phase=phase, submit_event=event, trigger_ratio=trigger_ratio, source_tree=source_tree,
            )
            self.audit_orders[identifier] = audit
            cache.add_order(audit)
            self._sync(cache, timestamp, score, period)
        return []

    async def cancel(self, plan, cache, timestamp, score, period):
        self._advance(timestamp)
        ids = set(plan.cancel_order_ids)
        for audit in cache.orders_open():
            if ids and audit.client_order_id not in ids:
                continue
            self.orders.cancel_order(self.native_orders[audit.client_order_id])
            if self.native_orders[audit.client_order_id].status.name == "CANCELED":
                audit.cancel_ts_ns = timestamp
                audit.cancel_score = score
                audit.cancel_period = period
                audit.cancel_reason = str(plan.reason or "cancel_pair")
        self._sync(cache, timestamp, score, period)

    def _sync(self, cache, timestamp, score, period):
        for identifier, native in self.native_orders.items():
            audit = self.audit_orders[identifier]
            audit.status = "OPEN" if native.is_open else native.status.name
            for fill in self.orders.fills.pop(identifier, ()):
                qty, price = float(fill.last_qty), float(fill.last_px)
                self.balance += qty * price * (-1 if audit.side == "BUY" else 1) - float(fill.commission)
                audit.fill_price = ((audit.fill_price or 0) * audit.filled_qty + price * qty) / (audit.filled_qty + qty)
                audit.filled_qty += qty
                audit.fill_fee += float(fill.commission)
                audit.fill_ts_ns, audit.fill_score, audit.fill_period = timestamp, score, period
        cache._positions = {
            str(position.instrument_id): replay._Position(
                f"POS-{position.instrument_id}", str(position.instrument_id), position.side.name,
                float(position.quantity), str(position.opening_order_id), position.avg_px_open,
            )
            for position in self.orders.cache.positions_open()
        }

    def balance_units(self):
        return round(self.balance * 1_000_000)

    async def close(self):
        if self.engine is None:
            return
        if self.outcome is not None:
            timestamp = self.outcome.ts_event
            self._advance(timestamp)
            winner = "yes" if self.outcome.winner == "home" else "no"
            for side in self.sides:
                iid = InstrumentId.from_str(replay.INSTRUMENT_IDS["POLYMARKET", side])
                self.matcher.process_instrument_close(InstrumentClose(
                    iid, Price(float(side == winner), 3), InstrumentCloseType.CONTRACT_EXPIRED,
                    timestamp, timestamp,
                ))
            settlement_fills = [
                fill for order_id, fills in self.orders.fills.items()
                if order_id not in self.native_orders for fill in fills
            ]
            self.settlement_payout = sum(
                float(fill.last_px) * float(fill.last_qty) - float(fill.commission)
                for fill in settlement_fills
            )
        self._run_clock_marker(self.timestamp)
        self.engine.end()
        self.engine.dispose()
        self.engine = None
