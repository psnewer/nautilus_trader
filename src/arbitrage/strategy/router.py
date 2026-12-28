"""NT Actor 按 binding 派发评估，集中维护盘口、比分订阅和参考价格。"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING

from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
from nautilus_trader.adapters.polymarket.sports import SPORTS_CLIENT
from nautilus_trader.adapters.polymarket.sports import SportsGameStateStore
from nautilus_trader.adapters.polymarket.sports import SportsGameUpdate
from nautilus_trader.adapters.polymarket.sports import sports_data_type
from nautilus_trader.common.actor import Actor
from nautilus_trader.live.trade_frame import TRADE_FRAME_READY
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.model.market_order_book import MarketOrderBookDeltas
from src.arbitrage.common.control import TOPIC_ARBITRAGE_PARAMS
from src.arbitrage.common.control import SetArbitrageParamsCommand
from src.arbitrage.common.market_books import MarketBookSubscription
from src.arbitrage.common.market_books import market_book_subscriptions
from src.arbitrage.common.market_books import market_book_topic
from src.arbitrage.common.market_books import subscribe_market_book
from src.arbitrage.common.market_books import unsubscribe_market_book
from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.common.sports_phase import PHASE_IN_PLAY
from src.arbitrage.common.sports_phase import PHASE_PRE
from src.arbitrage.common.sports_phase import SportsPhaseStore
from src.arbitrage.common.venues import POLYMARKET
from src.arbitrage.common.venues import venue_id_from_instrument_id
from src.arbitrage.matching.events import TOPIC_MATCH_OUTCOME
from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.matching.events import MatchedPair
from src.arbitrage.matching.events import PairEvicted
from src.arbitrage.strategy import match_decisions
from src.arbitrage.strategy.checks.quote_legs import best_ask
from src.arbitrage.strategy.checks.quote_legs import best_probabilities_by_outcome
from src.arbitrage.strategy.consecutive_triggers import is_nonzero_current_set_draw
from src.arbitrage.strategy.registry import Strategy
from src.arbitrage.strategy.registry import StrategyRegistry

if TYPE_CHECKING:
    from src.arbitrage.strategy.actor import StrategyEvaluator


def _best_bid(book) -> float | None:
    if book is None:
        return None
    fn = getattr(book, "best_bid_price", None)
    if callable(fn):
        try:
            value = fn()
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    if isinstance(book, dict):
        value = book.get("bid")
        if value is None:
            value = book.get("best_bid")
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    return None


@dataclass(frozen=True, slots=True)
class EvaluationRequest:
    pair_id: str
    event_name: str
    strategy: Strategy
    sport: str | None = None
    competition: str | None = None
    game_id: int | None = None
    snapshot: Mapping[str, str] | None = None
    competition_pm: str | None = None
    switch_enabled: bool = False
    handover: bool = False
    request_id: int | None = None
    pacify_scope: str | None = None
    tournament_stage: str | None = None
    paper_tournament_stage: str | None = None


@dataclass(slots=True)
class _GameSelection:
    snapshot: Mapping[str, str]
    tournament_stage: str | None = None
    resting_orders: set[ClientOrderId] = field(default_factory=set)
    pending_orders: set[ClientOrderId] = field(default_factory=set)
    had_position: bool = False
    submissions: int = 0
    handover_scopes: set[str] = field(default_factory=set)
    pacified_strategies: dict[str, str] = field(default_factory=dict)

    @property
    def pinned(self) -> bool:
        return self.had_position or bool(self.resting_orders)


class StrategyRouter(Actor):
    """公共订阅和价格状态的所有者，按 binding 定向派发评估。"""

    def __init__(
        self,
        pair_registry: PairRegistry,
        strategy_registry: StrategyRegistry,
        arbitrage_params: ArbitrageParams,
        *,
        log_evaluations: bool = False,
    ) -> None:
        super().__init__()
        self._pair_registry = pair_registry
        self._strategy_registry = strategy_registry
        self._arbitrage_params = arbitrage_params
        self._log_evaluations = log_evaluations
        self._evaluation_sequence = 0
        self._evaluators: dict[str, StrategyEvaluator] = {}
        self._configured_id_by_native: dict[StrategyId, str] = {}
        self._game_selections: dict[int, _GameSelection] = {}
        self._pending_match_decisions: set[int] = set()
        self._competition_pm_by_pair: dict[str, str] = {}
        self._market_obd_subscribed: dict[tuple[str, str], MarketBookSubscription] = {}
        self._sports_store = None                 # #250:SportsGameStateStore(lazy,注册后经 self.cache 建)
        self._phase_store = None
        self._sports_subscribed: set[int] = set()  # #250:已订 sports 状态的 gameId
        self._pair_market_obd: dict[str, set[tuple[str, str]]] = {}
        self._pair_price_store = None
        self._price_pairs_by_game: dict[int, set[str]] = {}
        self._price_game_by_pair: dict[str, int] = {}
        self._price_cleanup_pending: set[str] = set()
        self._last_best_ask: dict[str, float] = {}
        self.paper = None

    def add_evaluator(self, strategy_id: str, evaluator: StrategyEvaluator) -> None:
        self._evaluators[strategy_id] = evaluator
        self._configured_id_by_native[evaluator.id] = strategy_id

    def evaluator_for_owner(self, strategy_id: StrategyId) -> StrategyEvaluator | None:
        return self._evaluators.get(self._configured_id_by_native.get(strategy_id))

    @property
    def arbitrage_params(self) -> ArbitrageParams:
        return self._arbitrage_params

    def _on_match_outcome(self, outcome: MatchOutcome) -> None:
        if self.is_running:
            competitions_pm = frozenset(
                self._pm_competition(pair) for pair, _, _ in outcome.scopes if pair
            )
            if self._strategy_registry.has_stage_decisions:
                stage = next((
                    value for pair, _, _ in outcome.scopes if pair
                    if (value := self._tournament_stage(pair)) is not None
                ), None)
                outcome = replace(outcome, tournament_stage=stage)
            if outcome.game_id in self._pending_match_decisions:
                self._pending_match_decisions.discard(outcome.game_id)
                self._game_selections.pop(outcome.game_id, None)
            if self.paper is not None:
                self.paper.finish(outcome, competitions_pm=competitions_pm, on_ready=self._on_paper_result)
            else:
                self._strategy_registry.apply_result(outcome, self._log.error, competitions_pm=competitions_pm)

    def _on_paper_result(self, outcome, competitions_pm, snapshot) -> tuple[str, ...]:
        if not self.is_running:
            return ()
        changed = self._strategy_registry.apply_result(
            outcome, self._log.error, competitions_pm=competitions_pm, paper_snapshot=snapshot,
        )
        if self._strategy_registry.has_match_decisions:
            self._strategy_registry.discard_match_decision(outcome.game_id)
        return changed

    def _pm_competition(self, pair_id: str) -> str | None:
        """读取 PM 原始分类；只在启用对应绑定时访问腿元数据。"""
        if not self._strategy_registry.has_competition_pm_bindings:
            return None
        cached = self._competition_pm_by_pair.get(pair_id)
        if cached is not None:
            return cached
        values = set()
        for raw_id in self._pair_registry.instrument_ids_for_pair(pair_id):
            if venue_id_from_instrument_id(raw_id) != POLYMARKET:
                continue
            instrument = self.cache.instrument(InstrumentId.from_str(str(raw_id)))
            value = (getattr(instrument, "info", None) or {}).get("competition_raw")
            if isinstance(value, str) and value:
                values.add(value)
        if len(values) != 1:
            return None
        value = values.pop()
        self._competition_pm_by_pair[pair_id] = value
        return value

    def _tournament_stage(self, pair_id: str) -> str | None:
        for raw_id in self._pair_registry.instrument_ids_for_pair(pair_id):
            if venue_id_from_instrument_id(raw_id) == POLYMARKET:
                instrument = self.cache.instrument(InstrumentId.from_str(str(raw_id)))
                info = getattr(instrument, "info", None) or {}
                value = (info.get("flashscore_round") or {}).get("stage")
                if isinstance(value, str):
                    return value
        return None

    def begin_plan(self, request: EvaluationRequest) -> bool:
        """在计划执行前保留选策快照，覆盖提交到交易所确认之间的窗口。"""
        if request.game_id is None or request.snapshot is None:
            return True
        if self._pair_registry.game_id_for_pair(request.pair_id) != request.game_id:
            return False
        state = self._game_selections.get(request.game_id)
        if state is None:
            state = self._game_selections[request.game_id] = _GameSelection(
                request.snapshot, tournament_stage=request.tournament_stage,
            )
        elif state.pacified_strategies and not (state.pinned or state.pending_orders or state.submissions):
            # 仅有 pacify 锁时，其它 binding 仍按本轮请求建立订单归属。
            state.snapshot = request.snapshot
            state.tournament_stage = request.tournament_stage
        if not request.switch_enabled:
            selected = self._strategy_registry.get_for(
                request.pair_id, request.competition, request.sport,
                competition_pm=request.competition_pm,
                tournament_stage=request.tournament_stage,
                snapshot=(
                    {**state.snapshot, **state.pacified_strategies}
                    if state.pacified_strategies else state.snapshot
                ),
            )
            if selected is None or selected.metadata["id"] != request.strategy.metadata["id"]:
                self._log.info(
                    f"Strategy execution skipped: pair_id={request.pair_id}, reason=game_strategy_changed",
                )
                return False
        state.submissions += 1
        return True

    def finish_plan(self, request: EvaluationRequest) -> None:
        if request.snapshot is None or (state := self._game_selections.get(request.game_id)) is None:
            return
        state.submissions -= 1
        self._release_unused_selection(request.game_id, state)

    def track_submission(self, request: EvaluationRequest, client_order_id) -> None:
        if request.snapshot is not None and (state := self._game_selections.get(request.game_id)):
            state.pending_orders.add(client_order_id)

    def order_changed(self, game_id: int, order) -> None:
        state = self._game_selections.get(game_id)
        if state is None:
            return
        order_id = order.client_order_id
        if order.is_open:
            state.resting_orders.add(order_id)
            state.pending_orders.discard(order_id)
        if order.filled_qty.as_double() > 0:
            state.had_position = True
        if order.is_closed:
            state.resting_orders.discard(order_id)
            state.pending_orders.discard(order_id)
        self._release_unused_selection(game_id, state)

    def position_changed(self, game_id: int) -> None:
        if state := self._game_selections.get(game_id):
            state.had_position = True

    def submission_failed(self, request: EvaluationRequest, client_order_id) -> None:
        if state := self._game_selections.get(request.game_id):
            state.pending_orders.discard(client_order_id)
            self._release_unused_selection(request.game_id, state)

    def _release_unused_selection(self, game_id: int, state: _GameSelection) -> None:
        if not (state.pinned or state.pending_orders or state.submissions or state.pacified_strategies):
            self._game_selections.pop(game_id, None)

    def _game_has_inventory(self, game_id: int, state: _GameSelection) -> bool:
        if state.resting_orders:
            return True
        for pair_id in self._pair_registry.pair_ids_for_game(game_id):
            for raw_id in self._pair_registry.instrument_ids_for_pair(pair_id):
                instrument_id = InstrumentId.from_str(str(raw_id))
                if any(
                    position.strategy_id in self._configured_id_by_native
                    for position in self.cache.positions_open(instrument_id=instrument_id)
                ):
                    return True
        return False

    def make_request(
        self,
        pair_id: str,
        sport,
        competition,
        event_name: str,
        *,
        definition: Strategy | None = None,
    ) -> EvaluationRequest | None:
        game_id = self._pair_registry.game_id_for_pair(pair_id)
        state = self._game_selections.get(game_id)
        competition_pm = self._pm_competition(pair_id)
        stage = None
        paper_stage = None
        if self._strategy_registry.has_decisions and (
            self._strategy_registry.has_stage_decisions or self._strategy_registry.has_match_decisions
        ):
            paper_stage = self._tournament_stage(pair_id)
            stage = (
                state.tournament_stage
                if state is not None and (
                    state.pinned or state.pending_orders or state.submissions or state.pacified_strategies
                )
                else paper_stage
            )
        snapshot = None
        switch = None
        handover = False
        pacify_scope = None
        if self._strategy_registry.has_decisions and game_id is not None:
            current = self._strategy_registry.selection_snapshot()
            snapshot = state.snapshot if state is not None and state.pinned else current
            if self._strategy_registry.has_switch_strategies or self._strategy_registry.has_pacify_bindings:
                scope = self._strategy_registry.decision_scope(
                    pair_id, competition, sport, competition_pm=competition_pm, tournament_stage=stage,
                )
                switch = self._strategy_registry.switch_strategy(scope)
                if self._strategy_registry.pacifies(scope):
                    pacify_scope = scope
                    locked = state.pacified_strategies.get(scope) if state is not None else None
                    if locked is not None:
                        snapshot = {**current, scope: locked}
                    elif state is not None and (state.pending_orders or state.submissions):
                        snapshot = state.snapshot
            if switch is not None:
                snapshot = current
                if definition is None and state is not None and (
                    scope in state.handover_scopes or state.snapshot.get(scope) != current.get(scope)
                ):
                    handover = self._game_has_inventory(game_id, state)
                    if handover:
                        state.handover_scopes.add(scope)
                    else:
                        state.handover_scopes.discard(scope)
                        state.snapshot = {**state.snapshot, scope: current[scope]}
        strategy = definition or (switch if handover else None) or self._strategy_registry.get_for(
            pair_id, competition, sport, competition_pm=competition_pm, snapshot=snapshot,
            tournament_stage=stage,
        )
        if strategy is not None:
            return EvaluationRequest(
                pair_id, event_name, strategy, sport, competition, game_id, snapshot,
                competition_pm, switch_enabled=switch is not None, handover=handover,
                pacify_scope=pacify_scope, tournament_stage=stage, paper_tournament_stage=paper_stage,
            )
        return None

    def _dispatch_eval(self, pair_id: str, sport, competition, *, event_name: str) -> None:
        request = self.make_request(pair_id, sport, competition, event_name)
        if request is None:
            if self._log_evaluations:
                self._log.info(
                    f"Strategy evaluate skipped: pair_id={pair_id}, sport={sport}, "
                    f"competition={competition}, reason=no_strategy",
                )
            return
        scope = request.pacify_scope
        game = request.game_id
        state = self._game_selections.get(game) if scope is not None else None
        evaluator = self._evaluators[request.strategy.metadata.get("id", "")]
        if scope is not None and evaluator.is_running:
            phase_store = self._get_phase_store()
            phase = phase_store.get(game) if phase_store is not None else None
            if phase is not None and phase.phase == PHASE_IN_PLAY:
                if state is None:
                    state = self._game_selections[game] = _GameSelection(
                        request.snapshot, tournament_stage=request.tournament_stage,
                    )
                if self._strategy_registry.match_decision_kind(scope) is not None:
                    if game in self._pending_match_decisions:
                        return
                    if scope not in state.pacified_strategies:
                        self._select_match_request(request, state)
                        return
                state.pacified_strategies.setdefault(scope, request.strategy.metadata["id"])
        self._send_evaluation(request)

    def _select_match_request(self, request, state):
        registry = self._strategy_registry
        game, scope, pair = request.game_id, request.pacify_scope, request.pair_id
        kind = registry.match_decision_kind(scope)
        market = None
        if kind != match_decisions.PLAYER:
            books = {
                (row["venue"], match_decisions.outcome_key(row["outcome"])): (row["best_bid"], row["best_ask"])
                for row in self._pair_order_book_values(pair)
            }
            price = self._get_pair_price_store().get(pair)
            score = self._get_sports_store().get(game)
            market = match_decisions.market_features(
                request.tournament_stage, books, getattr(price, "start_price", None), getattr(score, "score", None),
            )
        coefficients = registry.match_coefficients(scope)

        def select(signals):
            self._pending_match_decisions.discard(game)
            if (
                self._game_selections.get(game) is not state
                or self._pair_registry.game_id_for_pair(pair) != game
                or not self.is_running
            ):
                return
            if kind == match_decisions.SIGNAL and not all(
                sid in signals for sid in registry.decision_candidate_ids(scope)
            ):
                computed, rule = request.strategy.metadata["id"], "match_incomplete_signals"
            else:
                computed, rule = registry.select_match(scope, game, pair, market, signals, coefficients)
            pinned = state.pinned or state.pending_orders or state.submissions
            sid = request.strategy.metadata["id"] if pinned else computed
            state.pacified_strategies.setdefault(scope, sid)
            self._log.info(
                f"Match decision: game={game} scope={scope} strategy={sid} rule={rule} "
                f"market={market} signals={signals}",
            )
            chosen = replace(
                request, strategy=registry.definitions()[sid], snapshot={**request.snapshot, scope: sid},
            )
            if kind == match_decisions.SIGNAL:
                self.paper.active[pair] = sid
                self._send_evaluation(chosen, evaluate_paper=False)
            else:
                self._send_evaluation(chosen)

        if kind == match_decisions.SIGNAL:
            self._pending_match_decisions.add(game)
            if self.paper.evaluate(request, self.cache, self.clock.timestamp_ns(), on_signals=select):
                return
        select({})

    def _send_evaluation(self, request, *, evaluate_paper=True):
        pair_id, sport, competition, event_name = (
            request.pair_id, request.sport, request.competition, request.event_name,
        )
        evaluator = self._evaluators[request.strategy.metadata.get("id", "")]
        if self._log_evaluations:
            self._evaluation_sequence += 1
            request = replace(request, request_id=self._evaluation_sequence)
            self._log.info(
                f"Strategy evaluate scheduled: pair_id={pair_id}, sport={sport}, "
                f"competition={competition}, strategy_id={request.strategy.metadata.get('id', '')}, "
                f"handover={request.handover}, request_id={request.request_id}, event={event_name}, "
                f"order_books={self._pair_order_book_values(pair_id)}",
            )
        has_live_inventory = False
        if (
            self.paper is not None
            and self.paper.config.runtime_prior
            and self._strategy_registry.has_decisions
        ):
            state = self._game_selections.get(request.game_id)
            has_live_inventory = state is not None and (
                bool(state.pending_orders or state.submissions)
                or self._game_has_inventory(request.game_id, state)
            )
        if self.paper is not None and evaluate_paper:
            self.paper.evaluate(
                request, self.cache, self.clock.timestamp_ns(), has_live_inventory=has_live_inventory,
            )
        if evaluator.is_running:
            self._msgbus.send(
                endpoint=evaluator.evaluation_endpoint,
                msg=request,
            )

    def on_start(self) -> None:
        # slice 10d(#52)修 Gap A:`subscribe_data` 强制 SubscribeData cmd 路由,需 client_id/instrument_id;
        # custom 组件间事件用 `msgbus.subscribe(topic)` 直订。
        # NT publish_data 经 `data.{DataType.topic}` 发布,无 metadata 时带尾部 `*`(= `data.MatchedPair*`);
        # 订阅串必须带同款 `*`,否则精确串不匹配带星 publish topic → on_data 永不触发。
        self._msgbus.subscribe(
            topic=f"data.{MatchedPair.__name__}*",
            handler=self.handle_data,
        )
        self._msgbus.subscribe(
            topic=f"data.{PairEvicted.__name__}*",
            handler=self.handle_data,
        )
        self._msgbus.subscribe(topic=TOPIC_ARBITRAGE_PARAMS, handler=self._on_set_arbitrage_params_cmd)
        self._msgbus.subscribe(topic=TOPIC_MATCH_OUTCOME, handler=self._on_match_outcome)
        if self.paper is not None:
            self._msgbus.subscribe(topic=TRADE_FRAME_READY, handler=self._on_paper_trade_frame)

    def on_stop(self) -> None:
        for topic, handler in (
            (f"data.{MatchedPair.__name__}*", self.handle_data),
            (f"data.{PairEvicted.__name__}*", self.handle_data),
            (TOPIC_ARBITRAGE_PARAMS, self._on_set_arbitrage_params_cmd),
            (TOPIC_MATCH_OUTCOME, self._on_match_outcome),
        ):
            self._msgbus.unsubscribe(topic=topic, handler=handler)
        for game_id in tuple(self._sports_subscribed):
            self._release_game_subscriptions(game_id)
        for key in tuple(self._market_obd_subscribed):
            self._release_market(key)
        self._pair_market_obd.clear()
        if self.paper is not None:
            self._msgbus.unsubscribe(topic=TRADE_FRAME_READY, handler=self._on_paper_trade_frame)
            self.paper.unsubscribe_trades()
            self.paper.stop()

    def _on_paper_trade_frame(self, frame) -> None:
        if self.is_running:
            self.paper.trade(frame, self.cache, self.clock.timestamp_ns())

    def on_data(self, data) -> None:
        if isinstance(data, PairEvicted):
            if self.paper is not None:
                self.paper.evict(data.pair_id)
            game_id = self._price_game_by_pair.get(data.pair_id)
            for key in self._pair_market_obd.pop(data.pair_id, set()):
                if not any(key in keys for keys in self._pair_market_obd.values()):
                    self._release_market(key)
            if game_id is not None and not self._pair_registry.pair_ids_for_game(game_id):
                self._release_game_subscriptions(game_id)
                self._game_selections.pop(game_id, None)
                self._pending_match_decisions.discard(game_id)
                if self._strategy_registry.has_match_decisions and not (
                    self.paper is not None and self.paper.is_finishing(game_id)
                ):
                    self._strategy_registry.discard_match_decision(game_id)
            self._price_cleanup_pending.add(data.pair_id)
            if not self._has_eval_task(data.pair_id):
                self._delete_pair_price(data.pair_id)
            return
        # 1. MatchedPair fire → 按 venue market 订阅 OBD，并按场订阅 sports。
        if isinstance(data, MatchedPair):
            self._initialize_pair_prices(data)
            self._ensure_obd_subscribed(data)
            self._ensure_sports_subscribed(data)
            if self.paper is not None:
                self.paper.subscribe_trades(data.pair_id)
        # 2. score 预处理已完成，在默认优先级按 game 派发评估。
        if isinstance(data, SportsGameUpdate):
            if not data.ended:
                self._route_sports_score_update(data)
            return
        if isinstance(data, MarketOrderBookDeltas):
            self._route_eval_market(data)
            return
        self._route_eval(data)

    def on_order_book_deltas(self, deltas) -> None:
        # slice 10e:OBD-driven 重评 —— 订阅的 OBD 由 NT 投到此回调;经 instrument_id→PairRegistry→pair_id 评估
        # 所有 tradable venue 的 OBD 都可触发;NT 已在本回调前更新对应 book cache。
        price_changed = self._top_ask_changed(deltas)
        self._capture_first_price(deltas)
        self._update_extreme_prices(deltas)
        self._update_trend_price(deltas)
        instrument_id = getattr(deltas, "instrument_id", None)
        pair_id = self._pair_registry.get(instrument_id) if instrument_id is not None else None
        if pair_id is not None:
            self._capture_start_price_for_pair(pair_id)
        if not price_changed and not self._arbitrage_params.evaluate_on_depth_change:
            if self.paper is not None and pair_id is not None:
                self.paper.market(pair_id, self.cache, self.clock.timestamp_ns())
            return
        self._route_eval(deltas, event_name="OrderBookDeltas")

    def _update_pair_prices_from_market(self, batch: MarketOrderBookDeltas) -> None:
        """高优先级同步 handler：在 Strategy 路由前更新完整 pair 价格内存。"""
        if not self.is_running:
            return
        representatives = {}
        for deltas in batch.deltas:
            pair_id = self._pair_registry.get(deltas.instrument_id)
            if pair_id is not None:
                representatives.setdefault(pair_id, deltas)
        for deltas in representatives.values():
            self._capture_first_price(deltas)
            self._update_extreme_prices(deltas)
            self._update_trend_price(deltas)
            pair_id = self._pair_registry.get(deltas.instrument_id)
            if pair_id is not None:
                self._capture_start_price_for_pair(pair_id)

    def _route_eval_market(self, batch: MarketOrderBookDeltas) -> None:
        price_changed = False
        pair_ids = set()
        for deltas in batch.deltas:
            instrument_id = deltas.instrument_id
            key = str(instrument_id)
            current = best_ask(self.cache.order_book(instrument_id))
            if current is not None and math.isfinite(current) and current > 0:
                previous = self._last_best_ask.get(key)
                self._last_best_ask[key] = current
                if previous is not None and current != previous:
                    price_changed = True
            pair_id = self._pair_registry.get(instrument_id)
            if pair_id is not None:
                pair_ids.add(pair_id)
        if not price_changed and not self._arbitrage_params.evaluate_on_depth_change:
            if self.paper is not None:
                for pair_id in pair_ids:
                    self.paper.market(pair_id, self.cache, self.clock.timestamp_ns())
            return
        for pair_id in sorted(pair_ids):
            sport, competition = self._pair_scope(pair_id)
            self._dispatch_eval(
                pair_id,
                sport,
                competition,
                event_name="MarketOrderBookDeltas",
            )

    def _top_ask_changed(self, deltas) -> bool:
        """记录单腿最新 best ask，仅返回本帧是否发生真实顶价变化。"""
        iid = getattr(deltas, "instrument_id", None)
        if iid is None:
            return False
        key = str(iid)
        new_best = best_ask(self.cache.order_book(iid))
        if new_best is None or not math.isfinite(new_best) or new_best <= 0:
            return False
        prev = self._last_best_ask.get(key)
        self._last_best_ask[key] = new_best
        return prev is not None and new_best != prev

    def _route_eval(self, data, *, event_name: str | None = None) -> None:
        target = self._extract_evaluation_target(data)
        if target is None:
            return
        pair_id, sport, competition = target
        source = event_name or type(data).__name__
        self._dispatch_eval(
            pair_id,
            sport,
            competition,
            event_name=source,
        )

    def _route_sports_score_update(self, update: SportsGameUpdate) -> None:
        """score 通道消息按 game 扇出；变化过滤由 Sports DataClient 负责。"""
        game_id = int(update.game_id)
        for pair_id in sorted(self._pair_registry.pair_ids_for_game(game_id)):
            sport, competition = self._pair_scope(pair_id)
            self._dispatch_eval(
                pair_id,
                sport,
                competition,
                event_name="SportsGameUpdate",
            )

    def _ensure_sports_subscribed(self, mp: MatchedPair) -> None:
        """#250:MatchedPair 到达时订该 pair 所属场的 sports 状态。

        gid 经 PairRegistry 反查(matching 注册先于发布,同步时序安全);无 gid 的 pair
        (无 sports 覆盖的赛事)静默跳过。
        """
        gid = self._pair_registry.game_id_for_pair(mp.pair_id)
        if gid is None:
            return
        if gid in self._sports_subscribed:
            return
        score_type = sports_data_type(gid, SPORTS_CHANNEL_SCORE)
        topic = f"data.{score_type.topic}"
        self._sports_subscribed.add(gid)
        try:
            self._msgbus.subscribe(
                topic=topic,
                handler=self._capture_start_prices,
                priority=5,
            )
            self.subscribe_data(score_type, client_id=ClientId(SPORTS_CLIENT))
        except Exception as e:  # noqa: BLE001 — 订阅失败不挡 OBD 主链路;同场下个 MatchedPair 重试
            self._sports_subscribed.discard(gid)
            for handler in (self._capture_start_prices, self.handle_data):
                if self._msgbus.is_subscribed(topic, handler):
                    self._msgbus.unsubscribe(topic=topic, handler=handler)
            self._log.warning(f"sports subscribe game {gid} failed: {e!r}")

    def _release_game_subscriptions(self, game_id: int) -> None:
        """退订比分的两个回调，和 Matching 的 phase 退订汇合后释放比分状态。"""
        if game_id in self._sports_subscribed:
            self._sports_subscribed.discard(game_id)
            score_type = sports_data_type(game_id, SPORTS_CHANNEL_SCORE)
            try:
                self._msgbus.unsubscribe(
                    topic=f"data.{score_type.topic}",
                    handler=self._capture_start_prices,
                )
                self.unsubscribe_data(score_type, client_id=ClientId(SPORTS_CLIENT))
            except Exception as e:  # noqa: BLE001
                self._log.warning(
                    f"sports unsubscribe game {game_id} channel {SPORTS_CHANNEL_SCORE} failed: {e!r}",
                )

    def _release_market(self, key: tuple[str, str]) -> None:
        subscription = self._market_obd_subscribed.pop(key, None)
        if subscription is None:
            return
        for instrument_id in subscription.instrument_ids:
            self._last_best_ask.pop(str(instrument_id), None)
        try:
            self._msgbus.unsubscribe(
                topic=market_book_topic(subscription),
                handler=self._update_pair_prices_from_market,
            )
            unsubscribe_market_book(self, subscription)
        except Exception as exc:
            self._log.warning(f"Market OBD unsubscribe {key} failed: {exc!r}")

    def _pair_scope(self, pair_id: str) -> tuple[str | None, str | None]:
        """从该 pair 任一腿的 instrument.info 解析 (sport, competition)(策略 scope 查找用)。"""
        from nautilus_trader.model.identifiers import InstrumentId

        for iid_str in sorted(self._pair_registry.instrument_ids_for_pair(pair_id)):
            inst = self.cache.instrument(InstrumentId.from_str(iid_str))
            info = getattr(inst, "info", None) if inst is not None else None
            if info and (info.get("sport") or info.get("competition")):
                return info.get("sport"), info.get("competition")
        return None, None

    def _pair_order_book_values(self, pair_id: str) -> list[dict]:
        """返回本次评估时该 pair 全部可交易腿的 live top-of-book。"""
        values = []
        for iid_str in sorted(self._pair_registry.instrument_ids_for_pair(pair_id)):
            instrument_id = InstrumentId.from_str(iid_str)
            instrument = self.cache.instrument(instrument_id)
            info = getattr(instrument, "info", None) or {}
            outcome = str(info.get("claim") or info.get("selection_role") or "").strip().lower()
            book = self.cache.order_book(instrument_id)
            values.append({
                "venue": venue_id_from_instrument_id(instrument_id),
                "outcome": outcome or None,
                "best_bid": _best_bid(book),
                "best_ask": best_ask(book),
            })
        return values

    def _has_eval_task(self, pair_id: str) -> bool:
        return any(evaluator.has_pending_tasks(pair_id) for evaluator in self._evaluators.values())

    def _cleanup_pair_price_if_ready(self, pair_id: str) -> None:
        if pair_id in self._price_cleanup_pending and not self._has_eval_task(pair_id):
            self._delete_pair_price(pair_id)

    def _initialize_pair_prices(self, mp: MatchedPair) -> None:
        game_id = self._pair_registry.game_id_for_pair(mp.pair_id)
        if game_id is None:
            return
        gid = int(game_id)
        if mp.pair_id not in self._price_game_by_pair and self._strategy_registry.has_decisions:
            self._recover_strategy_selection(gid, mp)
        self._price_pairs_by_game.setdefault(gid, set()).add(mp.pair_id)
        self._price_game_by_pair[mp.pair_id] = gid
        store = self._get_pair_price_store()
        if store is not None:
            store.initialize(mp.pair_id, mp.outcomes)

    def _recover_strategy_selection(self, game_id: int, pair: MatchedPair) -> None:
        """从 NT Cache 已知的原生订单、仓位恢复场次归属。"""
        stage = self._tournament_stage(pair.pair_id) if self._strategy_registry.has_stage_decisions else None
        scope = self._strategy_registry.decision_scope(
            pair.pair_id, pair.competition, pair.sport, competition_pm=self._pm_competition(pair.pair_id),
            tournament_stage=stage,
        )
        positions = []
        orders = []
        for raw_id in self._pair_registry.instrument_ids_for_pair(pair.pair_id):
            instrument_id = InstrumentId.from_str(str(raw_id))
            positions.extend(
                position for position in self.cache.positions(instrument_id=instrument_id)
                if position.strategy_id in self._configured_id_by_native
            )
            orders.extend(
                order for order in self.cache.orders_open(instrument_id=instrument_id)
                if order.strategy_id in self._configured_id_by_native
            )
        if not positions and not orders:
            return
        state = self._game_selections.get(game_id)
        if state is None:
            state = self._game_selections[game_id] = _GameSelection(
                self._strategy_registry.selection_snapshot(), tournament_stage=stage,
            )
        if scope is not None:
            first = (
                min(positions, key=lambda position: (position.ts_init, str(position.id)))
                if positions else
                min(orders, key=lambda order: (order.ts_init, str(order.client_order_id)))
            )
            state.snapshot = {
                **state.snapshot, scope: self._configured_id_by_native[first.strategy_id],
            }
            if self._strategy_registry.pacifies(scope):
                state.pacified_strategies.setdefault(scope, self._configured_id_by_native[first.strategy_id])
        state.had_position |= bool(positions)
        state.resting_orders.update(order.client_order_id for order in orders)

    def _capture_first_price(self, deltas) -> None:
        instrument_id = getattr(deltas, "instrument_id", None)
        if instrument_id is None or venue_id_from_instrument_id(instrument_id) != POLYMARKET:
            return
        pair_id = self._pair_registry.get(instrument_id)
        game_id = self._price_game_by_pair.get(pair_id) if pair_id is not None else None
        if pair_id is None or game_id is None:
            return
        phase_store = self._get_phase_store()
        sports_state = phase_store.get(game_id) if phase_store is not None else None
        # 仅明确 PRE 可采集；无状态是 UNKNOWN，不得反推为赛前。
        if sports_state is None or sports_state.phase != PHASE_PRE:
            return
        store = self._get_pair_price_store()
        state = store.get(pair_id) if store is not None else None
        if state is None or state.first_price:
            return
        prices = self._pm_ask_prices(pair_id, state.outcomes)
        if prices is None or not 0.98 <= sum(prices.values()) <= 1.02:
            return
        store.capture_first(pair_id, prices)

    def _update_extreme_prices(self, deltas) -> None:
        """用满足 commission 区间的完整 PM 向量更新 outcome 历史极值。"""
        instrument_id = getattr(deltas, "instrument_id", None)
        if instrument_id is None or venue_id_from_instrument_id(instrument_id) != POLYMARKET:
            return
        pair_id = self._pair_registry.get(instrument_id)
        if pair_id is None:
            return
        store = self._get_pair_price_store()
        state = store.get(pair_id) if store is not None else None
        if state is None:
            return
        prices = self._pm_ask_prices(pair_id, state.outcomes)
        if prices is None or not 0.98 <= sum(prices.values()) <= 1.02:
            return
        store.update_extremes(pair_id, prices)

    def _update_trend_price(self, deltas) -> None:
        """在无套利 commission 区间内，用跨 venue 最优概率整组刷新趋势基准。"""
        instrument_id = getattr(deltas, "instrument_id", None)
        pair_id = self._pair_registry.get(instrument_id) if instrument_id is not None else None
        if pair_id is None:
            return
        store = self._get_pair_price_store()
        state = store.get(pair_id) if store is not None else None
        if state is None:
            return
        prices = best_probabilities_by_outcome(self.cache, self._pair_registry, pair_id)
        if prices is None or set(prices) != set(state.outcomes):
            return
        total = sum(prices.values())
        if 1.0 < total < 1.02 and prices != state.trend_price:
            if store.update_trend(pair_id, prices) and self._log_evaluations:
                self._log.info(f"Trend price updated: pair={pair_id} prices={prices}")

    def _capture_start_prices(self, update: SportsGameUpdate) -> None:
        """在比分评估派发前同步维护开赛价。"""
        if not self.is_running:
            return
        phase_store = self._get_phase_store()
        phase_state = phase_store.get(update.game_id) if phase_store is not None else None
        if phase_state is None or phase_state.phase != PHASE_IN_PLAY:
            return
        current_set_draw = is_nonzero_current_set_draw(update.score) and self._is_score_change(update)
        for pair_id in sorted(self._price_pairs_by_game.get(int(update.game_id), set())):
            self._capture_start_price_for_pair(pair_id, update=current_set_draw)

    def _is_score_change(self, update: SportsGameUpdate) -> bool:
        """判断当前消息是否是 Store 新追加的不同比分帧。"""
        history = self._get_sports_store().score_history(update.game_id)
        if not history:
            return False
        latest = history[-1]
        return latest.score == update.score and latest.ts_event == update.ts_event

    def _capture_start_price_for_pair(self, pair_id: str, *, update: bool = False) -> None:
        game_id = self._price_game_by_pair.get(pair_id)
        phase_store = self._get_phase_store()
        phase_state = phase_store.get(game_id) if phase_store is not None and game_id is not None else None
        if phase_state is None or phase_state.phase != PHASE_IN_PLAY:
            return
        store = self._get_pair_price_store()
        state = store.get(pair_id) if store is not None else None
        # 普通开赛采集要求赛前见证。非零平局可以独立建立基准。
        if state is None or (not update and not state.first_price):
            return
        prices = self._pm_ask_prices(pair_id, state.outcomes)
        if prices is None or not 0.98 <= sum(prices.values()) <= 1.02:
            return
        changed = store.update_start(pair_id, prices) if update else store.capture_start(pair_id, prices)
        if changed:
            operation = "updated at draw" if update else "captured"
            self._log.info(
                f"Start price {operation}: pair={pair_id} game={game_id} "
                f"source={phase_state.source} prices={prices}",
            )

    def _pm_ask_prices(self, pair_id: str, outcomes: tuple[str, ...]) -> dict[str, float] | None:
        expected = set(outcomes)
        prices: dict[str, float] = {}
        for iid_str in sorted(self._pair_registry.instrument_ids_for_pair(pair_id)):
            instrument_id = InstrumentId.from_str(iid_str)
            if venue_id_from_instrument_id(instrument_id) != POLYMARKET:
                continue
            instrument = self.cache.instrument(instrument_id)
            info = getattr(instrument, "info", None) if instrument is not None else None
            outcome = str(
                (info or {}).get("claim")
                or (info or {}).get("selection_role")
                or "",
            ).strip().lower()
            if outcome not in expected or outcome in prices:
                return None
            price = best_ask(self.cache.order_book(instrument_id))
            if price is None or not math.isfinite(price) or price <= 0:
                return None
            prices[outcome] = float(price)
        if set(prices) != expected:
            return None
        return {outcome: prices[outcome] for outcome in outcomes}

    def _delete_pair_price(self, pair_id: str) -> None:
        self._competition_pm_by_pair.pop(pair_id, None)
        self._price_cleanup_pending.discard(pair_id)
        store = self._get_pair_price_store()
        if store is not None:
            store.delete(pair_id)
        for evaluator in self._evaluators.values():
            evaluator.clear_pair_runtime(pair_id)
        game_id = self._price_game_by_pair.pop(pair_id, None)
        if game_id is None:
            return
        pair_ids = self._price_pairs_by_game.get(game_id)
        if pair_ids is None:
            return
        pair_ids.discard(pair_id)
        if not pair_ids:
            self._price_pairs_by_game.pop(game_id, None)

    def _ensure_obd_subscribed(self, mp: MatchedPair) -> None:
        """按 venue 原生 market 订阅 OBD；同 market 多腿共享一个上游批次。"""
        game_id = self._pair_registry.game_id_for_pair(mp.pair_id)
        try:
            subscriptions = market_book_subscriptions(
                self.cache,
                mp.tradable_instrument_ids,
                game_id=game_id,
            )
        except ValueError as exc:
            self._log.warning(f"Market OBD subscription build failed for {mp.pair_id}: {exc}")
            return
        for subscription in subscriptions:
            key = subscription.key
            self._pair_market_obd.setdefault(mp.pair_id, set()).add(key)
            if key in self._market_obd_subscribed:
                continue
            self._market_obd_subscribed[key] = subscription
            try:
                self._msgbus.subscribe(
                    topic=market_book_topic(subscription),
                    handler=self._update_pair_prices_from_market,
                    priority=5,
                )
                subscribe_market_book(
                    self,
                    subscription,
                    managed=not mp.order_books_managed,
                )
            except Exception as e:  # noqa: BLE001 — 单 market 订阅失败不挡其它
                self._market_obd_subscribed.pop(key, None)
                self._msgbus.unsubscribe(
                    topic=market_book_topic(subscription),
                    handler=self._update_pair_prices_from_market,
                )
                self._log.warning(f"Market OBD subscribe {key} failed: {e!r}")

    def _get_sports_store(self):
        """#250:lazy 建 SportsGameStateStore，供状态查询读取 PMS Cache。"""
        if self._sports_store is None:
            try:
                self._sports_store = SportsGameStateStore(self.cache)
            except Exception:  # noqa: BLE001 — 未注册 harness 无 cache
                return None
        return self._sports_store

    def _get_phase_store(self):
        if self._phase_store is None:
            try:
                self._phase_store = SportsPhaseStore(self.cache)
            except Exception as e:  # noqa: BLE001
                self._log.warning(f"SportsPhaseStore unavailable: {e!r}")
        return self._phase_store

    def _get_pair_price_store(self):
        """lazy 建 PairPriceStore，保存 pair 参考价与趋势基准。"""
        if self._pair_price_store is None:
            try:
                self._pair_price_store = PairPriceStore(self.cache)
            except Exception:  # noqa: BLE001 — 未注册 harness 无 cache
                return None
        return self._pair_price_store

    def _on_set_arbitrage_params_cmd(self, cmd) -> None:
        if not isinstance(cmd, SetArbitrageParamsCommand):
            return
        if (
            cmd.evaluate_on_depth_change is not None
            and not isinstance(cmd.evaluate_on_depth_change, bool)
        ):
            self._log.warning(
                "invalid arbitrage params hot-update: "
                f"evaluate_on_depth_change={cmd.evaluate_on_depth_change!r}",
            )
            return
        overrides = {
            k: v
            for k, v in (
                ("share", cmd.share),
                ("max_leg_share", cmd.max_leg_share),
                ("fx", cmd.fx),
                ("evaluate_on_depth_change", cmd.evaluate_on_depth_change),
            )
            if v is not None
        }
        if overrides:
            self._arbitrage_params = replace(self._arbitrage_params, **overrides)

    def _extract_evaluation_target(self, data) -> tuple[str, str | None, str | None] | None:
        """返 (pair_id, sport, competition) 或 None(跳过该 event)。"""
        # MatchedPair:直接带 pair_id/sport/competition
        if isinstance(data, MatchedPair):
            return (data.pair_id, data.sport, data.competition)
        # 通用:经 instrument_id → PairRegistry → pair_id;sport/comp 从 instrument.info
        iid = getattr(data, "instrument_id", None)
        if iid is None:
            return None
        pair_id = self._pair_registry.get(iid)
        if pair_id is None:
            return None
        inst = self.cache.instrument(iid)
        if inst is None or not getattr(inst, "info", None):
            return (pair_id, None, None)
        return (pair_id, inst.info.get("sport"), inst.info.get("competition"))
