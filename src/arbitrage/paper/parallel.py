"""并跑模式的 PM 模拟账户。公开行情和策略树由实盘路由共享。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict
from collections import deque
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from types import MappingProxyType
from types import SimpleNamespace

from nautilus_trader.adapters.polymarket.common.parsing import calculate_commission
from nautilus_trader.adapters.polymarket.sports import SportsGameStateStore
from nautilus_trader.model.enums import AggressorSide
from nautilus_trader.model.enums import LiquiditySide
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import PositionId
from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.sports_phase import SportsPhaseStore
from src.arbitrage.common.venues import POLYMARKET
from src.arbitrage.common.venues import venue_id_from_instrument_id
from src.arbitrage.paper.polymarket import PaperServerConfig
from src.arbitrage.paper.polymarket import PaperStore
from src.arbitrage.paper.polymarket import PolymarketPaperExchange
from src.arbitrage.risk.engine import ArbitrageLiveRiskEngine
from src.arbitrage.risk.portfolio import OutcomeExposure
from src.arbitrage.strategy import match_decisions
from src.arbitrage.strategy.actor import make_submitter
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.condition import evaluate_tree_to_plan
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore


_LOG = logging.getLogger(__name__)


@dataclass
class _Book:
    bid: object
    ask: object

    def best_bid_price(self):
        return self.bid

    def best_ask_price(self):
        return self.ask


@dataclass
class _Match:
    instruments: dict
    orders: dict = field(default_factory=dict)
    positions: dict = field(default_factory=dict)
    order_positions: dict = field(default_factory=dict)
    pending_trade_orders: set = field(default_factory=set)
    skipped_live_fills: set[tuple[str, str]] = field(default_factory=set)
    cash_flow: float = 0.0
    trigger_store: ConsecutiveTriggerStore = field(default_factory=ConsecutiveTriggerStore)
    position_store: InGamePositionRuntimeStore = field(default_factory=InGamePositionRuntimeStore)

    @property
    def has_inventory(self) -> bool:
        return bool(self.positions) or any(order.is_open for order in self.orders.values())

    def instrument(self, instrument_id):
        return self.instruments.get(str(instrument_id))

    def order(self, client_order_id):
        return self.orders.get(str(client_order_id))

    def position_id(self, client_order_id):
        return self.order_positions.get(str(client_order_id))

    def orders_open(self, instrument_id=None):
        return [order for order in self.orders_for(instrument_id) if order.is_open]

    def orders_for(self, instrument_id=None):
        return [
            order for order in self.orders.values()
            if instrument_id is None or str(order.instrument_id) == str(instrument_id)
        ]

    def positions_open(self, instrument_id=None):
        return [
            position for position in self.positions.values()
            if instrument_id is None or str(position.instrument_id) == str(instrument_id)
        ]

    def outcome_shares(self, _pair_id, account_id=None):
        shares = defaultdict(float)
        for token, position in self.positions.items():
            shares[_role(self.instruments[token])] += position.quantity
        return dict(shares)

    def outcome_shares_for_venue(self, pair_id, venue, account_id=None):
        return self.outcome_shares(pair_id) if str(venue).upper() == POLYMARKET else {}

    def outcome_exposures(self, _pair_id, account_id=None, include_realized_pnl=True):
        shares = self.outcome_shares(_pair_id)
        costs = defaultdict(float)
        for token, position in self.positions.items():
            costs[_role(self.instruments[token])] += position.quantity * position.avg_px_open
        cash = self.cash_flow if include_realized_pnl else -sum(costs.values())
        outcomes = {_role(instrument) for instrument in self.instruments.values()} - {None}
        return {
            outcome: OutcomeExposure(
                net_profit=cash + shares.get(outcome, 0),
                liability=sum(cost for role, cost in costs.items() if role != outcome),
            )
            for outcome in outcomes
        }


class _EvaluationCache:
    """策略私有查询与本帧公开盘口的视图。"""

    def __init__(self, match: _Match, books: dict, price_state: dict) -> None:
        self.instrument = match.instrument
        self.order = match.order
        self.orders = match.orders_for
        self.orders_open = match.orders_open
        self.positions = match.positions_open
        self.positions_open = match.positions_open
        self.position_id = match.position_id
        self.order_book = lambda instrument_id: books.get(str(instrument_id))
        self.get = price_state.get


def _role(instrument):
    info = instrument.info or {}
    return info.get("claim") or info.get("selection_role")


def _payout(instrument, winner):
    info = instrument.info or {}
    role = info.get("selection_role")
    if role not in {"home", "away", "draw"}:
        return None
    wins = role == winner
    # 二元主市场的 away/no 是客队 token。独立二元市场的 no 是否定该市场的队伍。
    if info.get("claim") == "no" and str(getattr(instrument, "outcome", "")).lower() == "no":
        wins = not wins
    return float(wins)


class _LocalExchange(PolymarketPaperExchange):
    """只从路由接收盘口。订单不经过 HTTP、签名或 Live Execution。"""

    def __init__(self, balance: float) -> None:
        super().__init__(PaperServerConfig(starting_balance=balance), PaperStore(":memory:", balance))
        self.markets: dict[str, str] = {}
        self.fee_rates: dict[str, Decimal] = {}
        self.fills: dict[str, dict] = {}

    async def resolve_market(self, token_id: str) -> str:
        return self.markets[token_id]

    async def ensure_market_subscription(self, token_id: str) -> None:
        return None

    async def broadcast(self, payload) -> None:
        return None

    async def quote(self, pair_id, instrument, bid, ask, timestamp):
        token = str(instrument.id)
        self.markets[token] = pair_id
        self.fee_rates[token] = getattr(instrument, "taker_fee", Decimal(0))
        await self._on_market_prices(token, bid, ask)

    async def place_order(self, order, timestamp):
        price, qty = float(order.price), float(order.quantity)
        buy = order.side.name == "BUY"
        return await self.place({
            "owner": order.account, "orderType": order.time_in_force.name, "postOnly": order.post_only,
            "order": {
                "salt": str(order.client_order_id), "tokenId": str(order.instrument_id), "side": order.side.name,
                "makerAmount": str(round((price * qty if buy else qty) * 1_000_000)),
                "takerAmount": str(round((qty if buy else price * qty) * 1_000_000)),
            },
        })

    def fill_trade(self, order_id, price, timestamp):
        stored = self.store.order(order_id)
        if stored is not None and self.fill_public_trade(stored, price) is not None:
            self._placement_sent.discard(order_id)

    def settle_market(self, pair_id, payouts, timestamp):
        self.store.settle_market(pair_id, payouts)

    def forget(self, pair_id):
        for token in [token for token, market in self.markets.items() if market == pair_id]:
            self.markets.pop(token)
            self.fee_rates.pop(token, None)
            self._market_books.pop(token, None)
            self._market_ready.pop(token, None)

    async def _after_place(self, order_id: str) -> None:
        self._placement_events.pop(order_id, None)
        if self._pending_trade_events.pop(order_id, None) is None:
            order = self.store.order(order_id)
            if order and order["order_type"] == "IOC":
                await self.cancel(order_id)
            elif order and order["status"] == "LIVE":
                self._placement_sent.add(order_id)

    def _fill_order(self, order, taker_price, *, immediate):
        trade = super()._fill_order(order, taker_price, immediate=immediate)
        if trade is not None:
            self.fills[order["id"]] = trade
        return trade

    def _fill_commission(self, order, price, *, immediate):
        if not immediate:
            return 0.0
        return calculate_commission(
            Decimal(str(order["original_size"])), Decimal(str(price)),
            self.fee_rates[order["asset_id"]], LiquiditySide.TAKER,
        )


class _RiskGate:
    _valid_probability_bounds = staticmethod(ArbitrageLiveRiskEngine._valid_probability_bounds)

    def __init__(self, pair_id, portfolio, params, arbitrage_params) -> None:
        self._pair_id = pair_id
        self._portfolio = portfolio
        self._params = params
        self._arbitrage_params = arbitrage_params

    def _params_for_order(self, _order):
        return self._params

    def _pair_id_for_order(self, _order):
        return self._pair_id

    def _deny_order(self, *, order, reason):
        _LOG.info("Paper order denied: pair=%s order=%s reason=%s", self._pair_id, order.client_order_id, reason)

    def accepts(self, instrument, order):
        return ArbitrageLiveRiskEngine._check_probability_gate(self, instrument, order) and (
            ArbitrageLiveRiskEngine._check_profit_gates(self, order)
        )


class _Account:
    def __init__(self, balance, risk, arbitrage_params, pair_registry, *, native_execution=False) -> None:
        if native_execution:
            from src.arbitrage.paper.nt_parallel import NativeParallelExchange

            self.exchange = NativeParallelExchange(balance)
        else:
            self.exchange = _LocalExchange(balance)
        self.risk = risk
        self.params = arbitrage_params
        self.registry = pair_registry
        self.matches: dict[str, _Match] = {}

    def _sync_fills(self, match: _Match, timestamp: int):
        filled = []
        for order in match.orders.values():
            trade = self.exchange.fills.pop(order.venue_order_id, None)
            if trade is None:
                continue
            token = str(order.instrument_id)
            quantity = float(trade["size"])
            price = float(trade["price"])
            fee = trade.get("commission", 0.0)
            position = match.positions.get(token)
            previous_qty = position.quantity if position else 0.0
            if order.side.name == "BUY":
                new_qty = previous_qty + quantity
                cost = (previous_qty * position.avg_px_open if position else 0.0) + quantity * price
                match.positions[token] = SimpleNamespace(
                    id=position.id if position else PositionId(f"PAPER-{order.client_order_id}"),
                    instrument_id=order.instrument_id, side="LONG",
                    quantity=new_qty, avg_px_open=cost / new_qty,
                    opening_order_id=position.opening_order_id if position else order.client_order_id,
                )
                match.cash_flow -= quantity * price + fee
            else:
                position.quantity -= quantity
                if position.quantity <= 1e-9:
                    del match.positions[token]
                match.cash_flow += quantity * price - fee
            order.is_open = False
            order.is_closed = True
            order.filled_qty = quantity
            order.status = OrderStatus.FILLED
            filled.append((order, SimpleNamespace(
                client_order_id=order.client_order_id, instrument_id=order.instrument_id,
                last_qty=quantity, last_px=price, ts_event=timestamp,
            )))
            _LOG.info("Paper fill: account=%s pair=%s order=%s side=%s token=%s price=%s qty=%s fee=%s ts_ns=%s",
                      order.account, order.pair_id, order.client_order_id, order.side.name,
                      order.instrument_id, price, quantity, fee, timestamp)
        return filled

    async def step(self, strategy, request, frame, *, on_plan=None):
        pair_id = frame.pair_id
        match = self.matches.get(pair_id)
        if match is None:
            if request is None:
                return
            match = self.matches[pair_id] = _Match(frame.instruments)
        match.instruments.update(frame.instruments)
        for token, book in frame.books.items():
            if venue_id_from_instrument_id(token) != POLYMARKET:
                continue
            await self.exchange.quote(
                pair_id, match.instruments[token], float(book.bid) if book.bid is not None else None,
                float(book.ask) if book.ask is not None else None, frame.timestamp,
            )
        filled = self._sync_fills(match, frame.timestamp)
        if request is not None:
            if on_plan is None:
                await self._evaluate(strategy, request, frame, match)
            else:
                await self._evaluate(strategy, request, frame, match, on_plan=on_plan)
        filled.extend(self._sync_fills(match, frame.timestamp))
        await self._after_fills(strategy, request, frame, match, filled)

    def trade_candidates(self, match, ticks):
        candidates = []
        for order in match.orders_open():
            if order.venue_order_id in match.pending_trade_orders:
                continue
            tick = ticks.get(order.instrument_id)
            if tick is None:
                continue
            price = float(tick.price)
            if self.exchange.public_trade_crosses(
                order.side.name, order.time_in_force.name, float(order.price), price,
                tick.aggressor_side == AggressorSide.BUYER, order.ts_submitted,
                tick.ts_event, tick.ts_init,
            ):
                candidates.append((order, price))
        return candidates

    async def trade(self, strategy, frame, match, candidates):
        if self.matches.get(frame.pair_id) is not match:
            return
        for order, price in candidates:
            if not order.is_open or match.order(order.client_order_id) is not order:
                continue
            position_id = match.position_id(order.client_order_id)
            if position_id is not None:
                position = match.positions.get(str(order.instrument_id))
                if position is None or position.id != position_id:
                    continue
            self.exchange.fill_trade(order.venue_order_id, price, frame.timestamp)
        await self._after_fills(strategy, None, frame, match, self._sync_fills(match, frame.timestamp))

    async def _after_fills(self, strategy, request, frame, match, filled):
        while filled and strategy.order_filled_tree is not None:
            order, event = filled.pop(0)
            await self._evaluate(
                strategy, request, frame, match, trigger_order=order, trigger_event=event,
            )
            filled.extend(self._sync_fills(match, frame.timestamp))

    async def _evaluate(
        self, strategy, request, frame, match, *, trigger_order=None, trigger_event=None, on_plan=None,
    ):
        pair_id = frame.pair_id
        cache = _EvaluationCache(match, frame.books, frame.public_state)
        params = self.params()
        common = {
            "pair_id": pair_id, "pair_registry": self.registry, "cache": cache,
            "sports_store": frame.sports_store, "phase_store": frame.phase_store,
            "consecutive_trigger_store": match.trigger_store,
            "in_game_position_store": match.position_store, "portfolio": match,
            "strategy_defaults": {"share": params.share, "max_leg_share": params.max_leg_share},
            "event_name": "OrderFilled" if trigger_order else request.event_name,
            "ts_now_ns": frame.timestamp, "trigger_order": trigger_order,
            "trigger_event": trigger_event,
        }
        if trigger_order is not None:
            ctx = EvalContext(**common)
            await evaluate_tree_to_plan(strategy.order_filled_tree, ctx)
            plan = ctx.scratch.get("execution_plan")
        else:
            arb = EvalContext(**common, tree_kind="arbitrage")
            comp = EvalContext(**common, tree_kind="compensation")
            await asyncio.gather(
                evaluate_tree_to_plan(strategy.arbitrage_tree, arb),
                evaluate_tree_to_plan(strategy.compensation_tree, comp),
            )
            plan = comp.scratch.get("execution_plan") or arb.scratch.get("execution_plan")
        if on_plan is not None:
            def quote_for(instrument_id):
                token = str(instrument_id)
                book = frame.books.get(token)
                ask = float(book.ask) if book is not None and book.ask is not None else None
                return ask, float(self.exchange.fee_rates.get(token, 0))

            on_plan(match_decisions.signal_features(plan, quote_for, params.share))
        if plan is None:
            return
        if plan.kind == "cancel_pair":
            await self._cancel(match, plan.cancel_order_ids)
            return
        if any(prepared.venue.upper() != POLYMARKET for prepared in plan.orders):
            _LOG.info("Paper plan skipped: pair=%s reason=non_pm_order", pair_id)
            return
        for group in plan.submit_groups():
            await self._submit_plan(strategy, frame, match, cache, params, group)

    async def _submit_plan(self, strategy, frame, match, cache, params, plan):
        orders = []
        # 复用实盘的 price/quantity 精度、份数网格与订单标签构造。
        submit = make_submitter(
            cache=cache, order_factory=SimpleNamespace(limit=lambda **kwargs: SimpleNamespace(**kwargs)),
            submit_order=lambda order, **kwargs: orders.append((order, kwargs.get("position_id"))),
            log=_LOG, score_snapshot=lambda _: frame.score,
        )
        for prepared in plan.orders:
            await submit(prepared.spec)
        gate = _RiskGate(frame.pair_id, match, self.risk(), params)
        for order, _ in orders:
            order.side = order.order_side
            order.has_price = True
            order.account_id = None
            instrument = match.instrument(order.instrument_id)
            if (
                float(order.price) <= 0
                or float(order.quantity) <= 0
                or (instrument.min_quantity and order.quantity < instrument.min_quantity)
                or (instrument.max_quantity and order.quantity > instrument.max_quantity)
            ):
                gate._deny_order(order=order, reason="invalid price or quantity")
                return
            if not gate.accepts(instrument, order):
                return
        for order, position_id in orders:
            await self._place(strategy.metadata["id"], frame, match, order, position_id)

    async def _place(self, strategy_id, frame, match, order, position_id):
        token = str(order.instrument_id)
        if token not in self.exchange.markets:
            return
        price, qty = float(order.price), float(order.quantity)
        order.account = strategy_id
        response = await self.exchange.place_order(order, frame.timestamp)
        if not response["success"]:
            _LOG.info("Paper order rejected: strategy=%s pair=%s reason=%s",
                      strategy_id, frame.pair_id, response["errorMsg"])
            return
        order.venue_order_id = response["orderID"]
        order.is_open = True
        order.is_closed = False
        order.filled_qty = 0.0
        order.status = OrderStatus.ACCEPTED
        order.ts_init = frame.timestamp
        order.ts_submitted = frame.now_ns() if frame.now_ns is not None else frame.timestamp
        order.pair_id = frame.pair_id
        client_id = str(order.client_order_id)
        match.orders[client_id] = order
        if position_id is not None:
            match.order_positions[client_id] = position_id
        _LOG.info("Paper order accepted: strategy=%s pair=%s order=%s token=%s side=%s price=%s qty=%s "
                  "position=%s tif=%s post_only=%s tags=%s ts_ns=%s",
                  strategy_id, frame.pair_id, client_id, order.instrument_id, order.side.name,
                  price, qty, position_id, order.time_in_force.name, order.post_only, order.tags, order.ts_submitted)
        if response.get("canceled") or (
            order.time_in_force.name == "IOC" and order.venue_order_id not in self.exchange.fills
        ):
            await self._cancel(match, (client_id,))

    async def _cancel(self, match, ids=()):
        targets = set(ids)
        for order in match.orders_open():
            if targets and str(order.client_order_id) not in targets:
                continue
            if await self.exchange.cancel(order.venue_order_id):
                order.is_open = False
                order.is_closed = True
                order.status = OrderStatus.CANCELED
                _LOG.info("Paper order canceled: strategy=%s pair=%s order=%s",
                          order.account, order.pair_id, order.client_order_id)

    async def finish(self, pair_id, winner, timestamp):
        match = self.matches.get(pair_id)
        if match is None:
            return 0.0
        payouts = {token: _payout(match.instruments[token], winner) for token in match.positions}
        if any(price is None for price in payouts.values()):
            await self._cancel(match)
            return None
        profit = match.cash_flow + sum(
            position.quantity * payouts[token] for token, position in match.positions.items()
        )
        self.exchange.settle_market(pair_id, payouts, timestamp)
        return profit

    async def evict(self, pair_id, *, finished=False):
        match = self.matches.get(pair_id)
        if match is not None:
            await self._cancel(match)
            if finished or not (match.positions or match.orders):
                self.matches.pop(pair_id)
        self.exchange.forget(pair_id)


@dataclass
class _LiveResult:
    cash_flow: float = 0.0
    quantities: dict = field(default_factory=lambda: defaultdict(float))
    instruments: dict = field(default_factory=dict)
    fills: set = field(default_factory=set)
    complete: bool = True

    def profit(self, winner):
        if not self.complete:
            return None
        profit = self.cash_flow
        for token, qty in self.quantities.items():
            if abs(qty) <= 1e-9:
                continue
            payout = _payout(self.instruments[token], winner)
            if payout is None:
                return None
            profit += payout * qty
        return profit


@dataclass(frozen=True, slots=True)
class PaperStrategyStats:
    cumulative_profit: Decimal
    cumulative_wins: int
    cumulative_losses: int
    since_switch_profit: Decimal
    since_switch_wins: int
    since_switch_losses: int
    match_profit: Decimal | None = None


@dataclass(slots=True)
class _Performance:
    profit: Decimal = Decimal(0)
    wins: int = 0
    losses: int = 0

    def add(self, profit: Decimal) -> None:
        self.profit += profit
        self.wins += profit > 0
        self.losses += profit < 0


class ParallelPaper:
    """单 loop 内按场串行。每个候选策略独享一个余额和订单账户。"""

    def __init__(self, router, registry, pair_registry, config, risk, overrides, loop):
        self.router = router
        self.registry = registry
        self.definitions = registry.definitions()
        self.pairs = pair_registry
        self.config = config
        self.base_risk = risk
        self.overrides = overrides
        self.loop = loop
        self.accounts: dict[str, _Account] = {}
        self.live: dict[tuple[str, str], _LiveResult] = {}
        self.active: dict[str, str] = {}
        self._active_candidates: dict[str, frozenset[str]] = {}
        self._logged_market_metadata: dict[str, tuple] = {}
        self._logged_market_books: dict[str, tuple] = {}
        self._trade_subscriptions: dict[str, set[InstrumentId]] = {}
        self._trade_refcounts: dict[InstrumentId, int] = {}
        self.tasks: dict[int | str, asyncio.Task] = {}
        self._pending: dict[int | str, deque] = {}
        self._game_by_pair: dict[str, int] = {}
        self._game_pairs: dict[int, set[str]] = defaultdict(set)
        self._finished_games: set[int] = set()
        self._finish_order: dict[int, tuple | None] = {}
        self._totals: dict[str, _Performance] = defaultdict(_Performance)
        self._rounds: dict[str, int] = defaultdict(int)
        self._round_stats: dict[str, dict[str, _Performance]] = {}
        self._game_rounds: dict[int, dict] = defaultdict(dict)
        self._stopping = False

    def subscribe_trades(self, pair_id):
        members = self._trade_subscriptions.setdefault(pair_id, set())
        for raw in self.pairs.instrument_ids_for_pair(pair_id):
            if venue_id_from_instrument_id(raw) != POLYMARKET:
                continue
            iid = InstrumentId.from_str(str(raw))
            if iid not in members:
                count = self._trade_refcounts.get(iid, 0)
                if count == 0:
                    self.router.subscribe_trade_ticks(iid)
                self._trade_refcounts[iid] = count + 1
                members.add(iid)

    def unsubscribe_trades(self):
        for pair_id in tuple(self._trade_subscriptions):
            self._release_trades(pair_id)

    def _release_trades(self, pair_id):
        for iid in self._trade_subscriptions.pop(pair_id, ()):
            count = self._trade_refcounts[iid] - 1
            if count:
                self._trade_refcounts[iid] = count
            else:
                self._trade_refcounts.pop(iid)
                self.router.unsubscribe_trade_ticks(iid)

    def _queue_key(self, pair_id):
        game_id = self._game_by_pair.get(pair_id)
        if game_id is None:
            game_id = self.pairs.game_id_for_pair(pair_id)
            if game_id is not None and game_id not in self._finished_games:
                self._game_by_pair[pair_id] = game_id
                self._game_pairs[game_id].add(pair_id)
        return pair_id if game_id is None else game_id

    def _enqueue(self, pair_id, operation, *args):
        if self._stopping:
            return
        queue = self._pending.setdefault(pair_id, deque())
        queue.append((operation, args))
        if pair_id in self.tasks:
            return

        async def run():
            try:
                while queue:
                    handler, values = queue.popleft()
                    try:
                        await handler(*values)
                    except Exception:
                        _LOG.exception("Paper task failed: pair=%s", pair_id)
            finally:
                self.tasks.pop(pair_id)
                self._pending.pop(pair_id)

        self.tasks[pair_id] = self.loop.create_task(run())

    def _frame(self, pair_id, cache, timestamp):
        instruments = {}
        books = {}
        for raw in self.pairs.instrument_ids_for_pair(pair_id):
            iid = InstrumentId.from_str(str(raw))
            instrument = cache.instrument(iid)
            if instrument is None:
                continue
            instruments[str(iid)] = instrument
            book = cache.order_book(iid)
            if book is not None:
                books[str(iid)] = _Book(book.best_bid_price(), book.best_ask_price())
        game_id = self.pairs.game_id_for_pair(pair_id)
        keys = [PairPriceStore._key(pair_id)]
        if game_id is not None:
            keys.extend((SportsGameStateStore._key(game_id), SportsPhaseStore._key(game_id)))
        public_state = {key: cache.get(key) for key in keys}
        public_cache = SimpleNamespace(get=public_state.get)
        sports = SportsGameStateStore(public_cache)
        state = sports.get(game_id) if game_id is not None else None
        score = (state.score, state.ts_event) if state is not None else None
        return SimpleNamespace(
            pair_id=pair_id, instruments=instruments, books=books, timestamp=timestamp,
            sports_store=sports, phase_store=SportsPhaseStore(public_cache), score=score,
            public_state=public_state, now_ns=getattr(getattr(self.router, "clock", None), "timestamp_ns", None),
        )

    def evaluate(self, request, cache, timestamp, *, has_live_inventory=False, on_signals=None):
        pair_id = request.pair_id
        # 评估记录也带盘口。后续纯撮合帧需能覆盖这段期间的盘口变化。
        self._logged_market_books.pop(pair_id, None)
        key = self._queue_key(pair_id)
        if self._stopping or key in self._finished_games or (
            on_signals is None
            and request.event_name in {"MarketOrderBookDeltas", "OrderBookDeltas"}
            and key in self.tasks
        ):
            return False
        self.active[pair_id] = request.strategy.metadata["id"]
        bindings = self.registry.paper_bindings(
            pair_id, request.competition, request.sport, competition_pm=request.competition_pm,
            tournament_stage=request.paper_tournament_stage,
        )
        candidates = dict.fromkeys(sid for ids in bindings.values() for sid in ids)
        self._active_candidates[pair_id] = frozenset(candidates)
        if candidates and (frame := self._capture_frame(pair_id, cache, timestamp)) is not None:
            markets = tuple(
                (_role(instrument), token, str(getattr(instrument, "taker_fee", 0)))
                for token, instrument in frame.instruments.items()
                if venue_id_from_instrument_id(token) == POLYMARKET
            )
            if markets and self._logged_market_metadata.get(pair_id) != markets:
                self._logged_market_metadata[pair_id] = markets
                _LOG.info("Paper market fees: %s", json.dumps({
                    "pair_id": pair_id, "ts_ns": timestamp, "markets": markets,
                }, ensure_ascii=False))
            rounds = {
                scope: (self._rounds[scope], ids)
                for scope, ids in bindings.items() if scope in self.registry.selection_snapshot()
            }
            self._enqueue(key, self._step, request, frame, tuple(self.definitions[sid] for sid in candidates),
                          self.active[pair_id], key, rounds, has_live_inventory, on_signals)
            return True
        return False

    def market(self, pair_id, cache, timestamp):
        key = self._queue_key(pair_id)
        if self._stopping or key in self._finished_games or key in self.tasks:
            return
        if (
            any(pair_id in account.matches for account in self.accounts.values())
        ) and (frame := self._capture_frame(pair_id, cache, timestamp)) is not None:
            if _LOG.isEnabledFor(logging.INFO):
                books = tuple(
                    (_role(frame.instruments[token]), float(book.bid) if book.bid is not None else None,
                     float(book.ask) if book.ask is not None else None)
                    for token, book in sorted(frame.books.items())
                    if venue_id_from_instrument_id(token) == POLYMARKET
                )
                if books and self._logged_market_books.get(pair_id) != books:
                    self._logged_market_books[pair_id] = books
                    _LOG.info("Paper market frame: %s", json.dumps({
                        "pair_id": pair_id, "ts_processed": timestamp, "books": books,
                    }, ensure_ascii=False, separators=(",", ":")))
            self._enqueue(key, self._market, frame, self.active.get(pair_id))

    def trade(self, trade_frame, cache, timestamp):
        tick = trade_frame.tick
        if tick.aggressor_side not in {AggressorSide.BUYER, AggressorSide.SELLER}:
            return
        pair_id = self.pairs.get(tick.instrument_id)
        members = self._trade_subscriptions.get(pair_id)
        if members is None or tick.instrument_id not in members:
            return
        key = self._queue_key(pair_id)
        if self._stopping or key in self._finished_games:
            return
        ticks = {item.instrument_id: item for item in trade_frame.ticks if item.instrument_id in members}
        if _LOG.isEnabledFor(logging.INFO):
            _LOG.info("Paper trade frame: %s", json.dumps({
                "pair_id": pair_id,
                "ts_processed": timestamp,
                "ts_event": tick.ts_event,
                "ts_received": tick.ts_init,
                "ticks": [
                    {
                        "instrument_id": str(item.instrument_id),
                        "outcome": _role(instrument),
                        "price": str(item.price),
                        "aggressor": item.aggressor_side.name,
                    }
                    for item in ticks.values()
                    if (instrument := cache.instrument(item.instrument_id)) is not None
                ],
            }, ensure_ascii=False, separators=(",", ":")))
        accounts = tuple(
            (sid, account, match, candidates) for sid, account in self.accounts.items()
            if (match := account.matches.get(pair_id)) is not None
            and (candidates := account.trade_candidates(match, ticks))
        )
        if accounts and (frame := self._capture_frame(pair_id, cache, timestamp)) is not None:
            for _, _, match, candidates in accounts:
                match.pending_trade_orders.update(order.venue_order_id for order, _ in candidates)
            self._enqueue(key, self._trade, frame, accounts)

    async def _trade(self, frame, accounts):
        try:
            for sid, account, match, candidates in accounts:
                await account.trade(self.definitions[sid], frame, match, candidates)
        finally:
            for _, _, match, candidates in accounts:
                match.pending_trade_orders.difference_update(order.venue_order_id for order, _ in candidates)

    def _capture_frame(self, pair_id, cache, timestamp):
        try:
            return self._frame(pair_id, cache, timestamp)
        except Exception:
            _LOG.exception("Paper frame capture failed: pair=%s", pair_id)
            return None

    async def _market(self, frame, selected):
        existing = tuple(
            self.definitions[sid]
            for sid, account in self.accounts.items() if frame.pair_id in account.matches
        )
        await self._step(None, frame, existing, selected)

    async def _step(
        self, request, frame, candidates, selected, key=None, rounds=None, has_live_inventory=False, on_signals=None,
    ):
        if isinstance(key, int) and rounds:
            self._enter_rounds(key, rounds, has_live_inventory)
        signals = {}
        try:
            for strategy in candidates:
                sid = strategy.metadata["id"]
                if self.config.runtime_prior and sid == selected and not self._paper_has_inventory(frame.pair_id, sid):
                    continue
                account = self.accounts.get(sid)
                if account is None:
                    account = self.accounts[sid] = _Account(
                        self.config.starting_balance, lambda sid=sid: self._risk(sid),
                        lambda: self.router.arbitrage_params, self.pairs,
                        native_execution=getattr(self.config, "native_execution", False),
                    )
                if on_signals is None:
                    await account.step(strategy, request, frame)
                else:
                    await account.step(
                        strategy, request, frame, on_plan=lambda signal, sid=sid: signals.__setitem__(sid, signal),
                    )
        finally:
            if on_signals is not None:
                on_signals(signals)

    def _enter_rounds(self, game_id, scheduled_rounds, has_live_inventory):
        rounds = self._game_rounds[game_id]
        for scope, (current, ids) in scheduled_rounds.items():
            previous = rounds.get(scope)
            if previous is None:
                rounds[scope] = (current, {})
                continue
            if previous[0] >= current:
                continue
            pair_ids = self._game_pairs[game_id]
            if (self.config.runtime_prior and has_live_inventory) or any(
                self._has_inventory(pair_id, sid)
                for pair_id in pair_ids for sid in self._active_candidates.get(pair_id, ())
            ):
                continue
            rounds[scope] = (current, {
                sid: sum(self._cash_flow(pair_id, sid) for pair_id in pair_ids) for sid in ids
            })

    def _has_inventory(self, pair_id, sid):
        live = self.live.get((pair_id, sid))
        return self._paper_has_inventory(pair_id, sid) or (
            self.config.runtime_prior
            and live is not None
            and any(abs(qty) > 1e-9 for qty in live.quantities.values())
        )

    def _cash_flow(self, pair_id, sid):
        account = self.accounts.get(sid)
        match = account.matches.get(pair_id) if account is not None else None
        live = self.live.get((pair_id, sid))
        total = (match.cash_flow if match else 0.0) + (live.cash_flow if live else 0.0)
        return Decimal(str(round(total, 6)))

    def _paper_has_inventory(self, pair_id, strategy_id) -> bool:
        account = self.accounts.get(strategy_id)
        match = account.matches.get(pair_id) if account is not None else None
        return match is not None and match.has_inventory

    def _risk(self, strategy_id):
        return self.base_risk().with_overrides(self.overrides.get(strategy_id, {}))

    def live_fill(self, strategy, event, cache):
        if not self.config.runtime_prior or strategy is None:
            return
        sid = strategy.metadata["id"]
        pair_id = self.pairs.get(event.instrument_id)
        if pair_id is None or venue_id_from_instrument_id(event.instrument_id) != POLYMARKET:
            return
        instrument = cache.instrument(event.instrument_id)
        if instrument is None:
            return
        key = self._queue_key(pair_id)
        if key not in self._finished_games and sid in self._active_candidates.get(pair_id, ()):
            self._enqueue(key, self._record_live_fill, pair_id, sid, event, instrument)

    async def _record_live_fill(self, pair_id, sid, event, instrument):
        key = (str(event.client_order_id), str(event.trade_id))
        account = self.accounts.get(sid)
        match = account.matches.get(pair_id) if account is not None else None
        if match is not None:
            if match.has_inventory:
                match.skipped_live_fills.add(key)
                return
            if key in match.skipped_live_fills:
                return
        result = self.live.setdefault((pair_id, sid), _LiveResult())
        if key in result.fills:
            return
        result.fills.add(key)
        token = str(event.instrument_id)
        result.instruments[token] = instrument
        signed_qty = float(event.last_qty) * (1 if event.order_side.name == "BUY" else -1)
        result.quantities[token] += signed_qty
        if result.quantities[token] < -1e-6:
            result.complete = False
        result.cash_flow -= signed_qty * float(event.last_px) + float(event.commission)
        _LOG.info("Paper comparison fill: source=live strategy=%s pair=%s trade=%s", sid, pair_id, key)

    def is_finishing(self, game_id):
        return game_id in self._finish_order

    def finish(self, outcome, *, competitions_pm=(), on_ready=None):
        game_id = outcome.game_id
        if self._stopping or game_id in self._finished_games:
            return
        self._finished_games.add(game_id)
        pair_ids = self._game_pairs[game_id]
        pair_ids.update(pair for pair, _, _ in outcome.scopes if pair is not None)
        for pair_id in pair_ids:
            self._game_by_pair[pair_id] = game_id
        self._finish_order[game_id] = None
        self._enqueue(game_id, self._finish_game, outcome, sorted(pair_ids), competitions_pm, on_ready)

    async def _finish_game(self, outcome, pair_ids, competitions_pm, on_ready):
        profits = {}
        game_id = outcome.game_id
        for pair_id in pair_ids:
            try:
                if pending := self.tasks.get(pair_id):
                    await pending
                pair_profits = await self._finish_pair(pair_id, outcome.winner, outcome.ts_event)
                for sid, value in pair_profits.items():
                    previous = profits.get(sid, Decimal(0))
                    profits[sid] = None if value is None or previous is None else previous + value
            except Exception:
                _LOG.exception("Paper settlement failed: game=%s pair=%s", game_id, pair_id)
                for sid in self._active_candidates.get(pair_id, ()):
                    profits[sid] = None
            finally:
                self._game_by_pair.pop(pair_id, None)
                self._active_candidates.pop(pair_id, None)
                self.active.pop(pair_id, None)
        self._game_pairs.pop(game_id, None)
        self._finish_order[game_id] = (
            outcome, competitions_pm, on_ready, profits, self._game_rounds.pop(game_id, {}),
        )
        while self._finish_order:
            first = next(iter(self._finish_order))
            if self._finish_order[first] is None:
                break
            self._publish_result(*self._finish_order.pop(first))

    def _publish_result(self, outcome, competitions_pm, on_ready, profits, rounds):
        for sid, profit in profits.items():
            if profit is not None:
                self._totals[sid].add(profit)
        scopes = self.registry.result_scopes(outcome, competitions_pm=competitions_pm)
        snapshot = {}
        before = self.registry.selection_snapshot()
        records = {}
        for scope in scopes:
            stats = self._round_stats.setdefault(scope, {})
            entered = rounds.get(scope)
            candidates = {}
            for sid in self.registry.decision_candidate_ids(scope):
                total = self._totals[sid]
                recent = stats.setdefault(sid, _Performance())
                if entered is not None and entered[0] == self._rounds[scope]:
                    profit = profits.get(sid)
                    if profit is not None:
                        recent.add(profit - entered[1].get(sid, Decimal(0)))
                candidates[sid] = PaperStrategyStats(
                    total.profit, total.wins, total.losses, recent.profit, recent.wins, recent.losses,
                    match_profit=profits.get(sid),
                )
            snapshot[scope] = MappingProxyType(candidates)
            records[scope] = {
                "kind": "decision",
                "game_id": outcome.game_id, "scope": scope, "winner": outcome.winner,
                "tournament_stage": outcome.tournament_stage,
                "ts_event": outcome.ts_event, "round": self._rounds[scope], "entered": entered,
                "current": before.get(scope), "profits": profits,
                "stats": {sid: asdict(stat) for sid, stat in candidates.items()},
            }
            _LOG.info("Paper decision input: %s", json.dumps(records[scope], ensure_ascii=False, default=str))
        if on_ready is not None:
            try:
                changed = on_ready(outcome, competitions_pm, MappingProxyType(snapshot))
                after = self.registry.selection_snapshot()
                for scope in scopes:
                    result = {
                        "game_id": outcome.game_id, "scope": scope, "round": self._rounds[scope],
                        "previous": before.get(scope), "selected": after.get(scope),
                        "changed": scope in changed,
                        "reset_round": self.registry.decision_round_resets(scope, scope in changed),
                        "rule": self.registry.decision_rule(scope),
                    }
                    records[scope].update(result)
                    _LOG.info("Paper decision result: %s", json.dumps({
                        **result, "tournament_stage": outcome.tournament_stage,
                    }, ensure_ascii=False))
                for scope in scopes:
                    if not records[scope]["reset_round"]:
                        continue
                    self._rounds[scope] += 1
                    self._round_stats.pop(scope, None)
            except Exception:
                _LOG.exception("Paper result callback failed: game=%s", outcome.game_id)
        return list(records.values())

    async def _finish_pair(self, pair_id, winner, timestamp):
        profits = {}
        live = {sid: result for (pid, sid), result in self.live.items() if pid == pair_id}
        paper = {sid: acct for sid, acct in self.accounts.items() if pair_id in acct.matches}
        for sid in sorted(live.keys() | paper.keys()):
            paper_pnl = await paper[sid].finish(pair_id, winner, timestamp) if sid in paper else 0.0
            live_pnl = live[sid].profit(winner) if sid in live else 0.0
            total = paper_pnl + live_pnl if paper_pnl is not None and live_pnl is not None else None
            profits[sid] = Decimal(str(round(total, 6))) if total is not None else None
            _LOG.info("Paper comparison result: %s", json.dumps({
                "pair_id": pair_id, "strategy_id": sid, "winner": winner,
                "paper_pnl": paper_pnl, "live_pnl": live_pnl, "total_pnl": total,
            }, ensure_ascii=False))
        for account in paper.values():
            await account.evict(pair_id, finished=True)
        for sid in live:
            self.live.pop((pair_id, sid))
        return profits

    def evict(self, pair_id):
        self._logged_market_metadata.pop(pair_id, None)
        self._logged_market_books.pop(pair_id, None)
        self._release_trades(pair_id)
        self.active.pop(pair_id, None)
        key = self._queue_key(pair_id)
        if key not in self._finished_games:
            self._enqueue(key, self._evict, pair_id)

    async def _evict(self, pair_id):
        for account in self.accounts.values():
            await account.evict(pair_id)

    def stop(self):
        self._stopping = True
        tasks = tuple(self.tasks.values())

        async def close():
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(account.exchange.stop() for account in self.accounts.values()))
            self.accounts.clear()
            self.live.clear()
            self.active.clear()

        self.loop.create_task(close())
