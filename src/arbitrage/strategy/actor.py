"""
StrategyEvaluator —— NT Strategy,唯一运行时策略(Q21):订触发事件 → 查 StrategyRegistry
→ 基于当前 EvalContext 并行 evaluate arb+comp → 各树独立规划 → 补偿优先统一分发。

设计见 `docs/arbitrage/architectures/strategy/architecture.md §3.5 / §4`。

调用关系:
- `on_data(data)` —— NT msgbus 路由进:OrderBookDeltas / MatchedPair / 自定义信号事件
- `_extract_evaluation_target(data)` —— 拿到 (pair_id, sport, competition);MatchedPair 直读,
  其它 event 经 PairRegistry + instrument.info 反查
- `_evaluate_and_fire(strategy, pair_id)` —— Q19 让路检查 + 挂单基线 + asyncio.gather
  并行 evaluate + 补偿候选优先 fire(actions 走 `await`,异常落进本 task)
- `_on_eval_done(pair_id, task)` —— 取得 pair 闸的评估 task 的唯一释放出口(#261)

**规划无外部执行副作用 / fire 在顶层**:`evaluate_tree_to_plan` 只生成 ExecutionPlan，
本类决定 fire arb 还是 comp。
"""

from __future__ import annotations

import asyncio
import math
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import replace
from functools import partial

from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
from nautilus_trader.adapters.polymarket.sports import SPORTS_CLIENT
from nautilus_trader.adapters.polymarket.sports import SportsGameStateStore
from nautilus_trader.adapters.polymarket.sports import SportsGameUpdate
from nautilus_trader.adapters.polymarket.sports import sports_data_type
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.events import OrderExpired
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.model.market_order_book import MarketOrderBookDeltas
from nautilus_trader.trading.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy
from src.arbitrage.common.control import TOPIC_ARBITRAGE_PARAMS
from src.arbitrage.common.control import SetArbitrageParamsCommand
from src.arbitrage.common.market_books import MarketBookSubscription
from src.arbitrage.common.market_books import market_book_subscriptions
from src.arbitrage.common.market_books import market_book_topic
from src.arbitrage.common.market_books import subscribe_market_book
from src.arbitrage.common.market_books import unsubscribe_market_book
from src.arbitrage.common.opportunity import CancelOpportunityMeta
from src.arbitrage.common.opportunity import OpportunityMeta
from src.arbitrage.common.opportunity import cancel_params_from_meta
from src.arbitrage.common.opportunity import meta_from_order
from src.arbitrage.common.opportunity import new_opportunity_id
from src.arbitrage.common.opportunity import order_score_tags
from src.arbitrage.common.opportunity import tags_from_meta
from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.common.positions import pair_positions_digest
from src.arbitrage.common.sports_phase import PHASE_IN_PLAY
from src.arbitrage.common.sports_phase import PHASE_PRE
from src.arbitrage.common.sports_phase import SportsPhaseStore
from src.arbitrage.common.venues import POLYMARKET
from src.arbitrage.common.venues import venue_id_from_instrument_id
from src.arbitrage.matching.events import MatchedPair
from src.arbitrage.matching.events import PairEvicted
from src.arbitrage.strategy.checks.quote_legs import best_ask
from src.arbitrage.strategy.checks.quote_legs import best_probabilities_by_outcome
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.condition import evaluate_tree_to_plan
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.execution_plan import dispatch_execution_plan
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore
from src.arbitrage.strategy.registry import StrategyRegistry


def make_submitter(*, cache, order_factory, submit_order, log, score_snapshot=None):
    """把 Action spec 转成 NT Order，再经 `Strategy.submit_order` 提交。

    `spec` schema:`{instrument_id, side: "BUY"|"SELL", qty: float, price: float, ...}`

    `score_snapshot(pair_id)` 可选；生产路径在构造 Order 前读取最后已知 Sports 比分帧。
    该观测 metadata 缺失或读取失败时写空 tag，不改变订单提交。

    流程:`spec` → 经 `cache.instrument(iid).{size_precision,price_precision}` 构 NT `LimitOrder`
    → `Strategy.submit_order` 发布 initialized event、写 Cache、检查重复 ID并路由 RiskEngine
    → Risk pass 后再进 Execution opportunity barrier / venue ExecClient。

    `cache.instrument(iid)` 返 None(冷启动 / 未订阅)→ 跳过 + warning,不 raise。
    """
    from decimal import ROUND_DOWN
    from decimal import ROUND_HALF_UP
    from decimal import Decimal

    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.enums import TimeInForce
    from nautilus_trader.model.identifiers import ClientOrderId
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.model.identifiers import PositionId
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    async def submit(spec: dict) -> None:
        raw_iid = spec["instrument_id"]
        iid = raw_iid if isinstance(raw_iid, InstrumentId) else InstrumentId.from_str(str(raw_iid))
        inst = cache.instrument(iid)
        if inst is None:
            log.warning(f"submit: instrument {iid} not in cache; skip")
            return
        side_str = spec.get("side", "BUY").upper()
        order_side = OrderSide.BUY if side_str == "BUY" else OrderSide.SELL
        tags = [f"arb:intent={spec.get('intent', 'arbitrage')}"]
        if spec.get("origin") is not None:
            tags.append(f"arb:origin={spec['origin']}")
        if spec.get("magic") is not None:
            tags.append(f"arb:magic={spec['magic']}")
        if all(k in spec for k in ("opportunity_id", "pair_id", "leg_key", "expected_legs")):
            tags = tags_from_meta(OpportunityMeta(
                opportunity_id=str(spec["opportunity_id"]),
                pair_id=str(spec["pair_id"]),
                leg_key=str(spec["leg_key"]),
                expected_legs=tuple(str(v) for v in spec["expected_legs"]),
                positions_digest=spec.get("positions_digest"),
                intent=str(spec.get("intent", "arbitrage")),
                origin=spec.get("origin"),
                venue_required_balance=spec.get("venue_required_balance"),
                enable_timeout=spec.get("enable_timeout"),
                market=spec.get("market"),
                magic=spec.get("magic"),
            ))
        tags.extend(_score_tags(score_snapshot, spec, log))
        # PM 下单量统一保留到 order_size_increment 网格：SELL 向下取整保证不超卖，
        # BUY 正常四舍五入。持仓仍保留 token 真值(1e-6)。
        # OE/SE 无此键，不受影响。
        qty_value = float(spec["qty"])
        grid = (getattr(inst, "info", None) or {}).get("order_size_increment")
        if grid:
            g = Decimal(str(grid))
            rounding = ROUND_DOWN if order_side == OrderSide.SELL else ROUND_HALF_UP
            qty_value = float((Decimal(str(qty_value)) / g).to_integral_value(rounding=rounding) * g)
            if qty_value <= 0:
                log.warning(f"submit: {iid} qty {spec['qty']} rounds to zero on order grid {grid}; skip")
                return
        time_in_force = {
            "GTC": TimeInForce.GTC,
            "IOC": TimeInForce.IOC,
        }.get(str(spec.get("time_in_force", "GTC")).upper())
        if time_in_force is None:
            raise ValueError(f"unsupported time_in_force: {spec.get('time_in_force')!r}")
        order = order_factory.limit(
            instrument_id=iid,
            order_side=order_side,
            quantity=Quantity(qty_value, precision=inst.size_precision),
            price=Price(float(spec["price"]), precision=inst.price_precision),
            time_in_force=time_in_force,
            post_only=bool(spec.get("post_only", False)),
            tags=tags,
            client_order_id=ClientOrderId(f"ARB-{UUID4().value[:8]}"),
        )
        raw_position_id = spec.get("position_id")
        if raw_position_id is None:
            submit_order(order)
        else:
            position_id = (
                raw_position_id
                if isinstance(raw_position_id, PositionId)
                else PositionId(str(raw_position_id))
            )
            submit_order(order, position_id=position_id)

    return submit


def _score_tags(score_snapshot, spec: dict, log) -> list[str]:
    if score_snapshot is None:
        return []
    score = ""
    score_ts_ns = None
    try:
        pair_id = str(spec.get("pair_id") or "")
        snapshot = score_snapshot(pair_id) if pair_id else None
        if snapshot is not None:
            score, score_ts_ns = snapshot
    except Exception as exc:
        # 观测 metadata 不得阻断真钱订单。
        log.warning(f"submit: order score snapshot unavailable: {exc!r}")
    return order_score_tags(score, score_ts_ns)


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


class StrategyEvaluatorConfig(StrategyConfig, frozen=True, kw_only=True):
    """单一运行时 evaluator strategy 的配置。"""

    # NT `Strategy.__init__` 的实际实现要求这里是 str（上游注解仍写 StrategyId）。
    strategy_id: StrategyId | None = "ARB-EVAL"
    order_id_tag: str | None = "001"
    log_evaluations: bool = False


@dataclass(slots=True)
class _RuntimeDeps:
    """非 msgspec config 可放对象的字段(launcher 经 ArbContext 注入)。"""

    pair_registry: PairRegistry
    strategy_registry: StrategyRegistry
    portfolio: object                      # ArbitragePortfolio
    is_pair_executing: Callable[[str], bool]  # §7.5(#316):本 pair 执行在飞 → 跳过本 pair 评估
    loop: object                            # 单测兜底 loop;生产调度使用 NT register_executor 注入的 ActorExecutor loop
    arbitrage_params: ArbitrageParams | None = None  # Web Arbitrage 运行时默认 share/max_leg_share
    pair_inflight: object = None            # PairInFlightGate(§7);None → 不串行(测试/降级)


class StrategyEvaluator(Strategy):
    def __init__(self, config: StrategyEvaluatorConfig, deps: _RuntimeDeps) -> None:
        super().__init__(config=config)
        self._pair_registry = deps.pair_registry
        self._strategy_registry = deps.strategy_registry
        self._portfolio = deps.portfolio
        self._is_pair_executing = deps.is_pair_executing
        self._arbitrage_params = deps.arbitrage_params or ArbitrageParams()
        self._test_loop = deps.loop
        self._registered_task_loop = None
        self._log_evaluations = config.log_evaluations
        self._market_obd_subscribed: dict[tuple[str, str], MarketBookSubscription] = {}
        self._pair_inflight = deps.pair_inflight  # §7:per-pair **评估**串行闸(#261:不进执行段)
        self._sports_store = None                 # #250:SportsGameStateStore(lazy,注册后经 self.cache 建)
        self._phase_store = None
        self._sports_subscribed: set[int] = set()  # #250:已订 sports 状态的 gameId
        self._game_market_obd: dict[int, set[tuple[str, str]]] = {}
        self._pair_price_store = None
        self._consecutive_trigger_store = ConsecutiveTriggerStore()
        self._in_game_position_store = InGamePositionRuntimeStore()
        self._price_pairs_by_game: dict[int, set[str]] = {}
        self._price_game_by_pair: dict[str, int] = {}
        self._price_cleanup_pending: set[str] = set()
        # 仅用于区分真实顶价变化与纯深度帧，不向策略暴露趋势结果。
        self._last_best_ask: dict[str, float] = {}
        self._eval_tasks_by_pair: dict[str, int] = {}
        self._order_filled_tasks_by_pair: dict[str, int] = {}
        self._order_filled_triggered: dict[str, set[str]] = {}

    # ── 生命周期 ─────────────────────────────────────────────────────
    def register_executor(self, loop, executor) -> None:
        super().register_executor(loop, executor)
        self._registered_task_loop = loop

    def on_start(self) -> None:
        # slice 10d(#52)修 Gap A:`subscribe_data` 强制 SubscribeData cmd 路由,需 client_id/instrument_id;
        # custom 组件间事件用 `msgbus.subscribe(topic)` 直订。
        # NT publish_data 经 `data.{DataType.topic}` 发布,无 metadata 时带尾部 `*`(= `data.MatchedPair*`);
        # 订阅串必须带同款 `*`,否则精确串不匹配带星 publish topic → on_data 永不触发。
        self._msgbus.subscribe(
            topic=f"data.{MatchedPair.__name__}*",
            handler=self.on_data,
        )
        self._msgbus.subscribe(
            topic=f"data.{PairEvicted.__name__}*",
            handler=self.on_data,
        )
        # #250:sports 订阅按 game 粒度,在 MatchedPair 到达时逐场发起(`_ensure_sports_subscribed`),
        # ended 分发完毕后退订;on_start 无全局 sports 订阅。
        self._msgbus.subscribe(topic=TOPIC_ARBITRAGE_PARAMS, handler=self._on_set_arbitrage_params_cmd)
        # #108:strategy⊥健康检查互斥(`_hc_running` + `health_check.*`)已退役 —— 旧理由是"健康检查 reload
        # **执行页**会撞下单",但执行页 reload 已迁 NT reconciliation;剩余 competition 页 reload 在另一张页、
        # 且 OE 下单是 page.evaluate(与焦点无关),不冲突。详见 synchronization §8.6 / refactor #108。
        # OBD 不在 on_start 预订；MatchedPair 到达后才按 venue market 订阅批次 OBD。

    # ── data 入口(NT 路由)──────────────────────────────────────────
    def on_data(self, data) -> None:
        if isinstance(data, PairEvicted):
            self._price_cleanup_pending.add(data.pair_id)
            if not self._has_eval_task(data.pair_id):
                self._delete_pair_price(data.pair_id)
            return
        # 1. MatchedPair fire → 按 venue market 订阅 OBD，并按场订阅 sports。
        if isinstance(data, MatchedPair):
            self._initialize_pair_prices(data)
            self._ensure_obd_subscribed(data)
            self._ensure_sports_subscribed(data)
        # 2. score 预处理已完成，在默认优先级处理生命周期并按 game 派发评估。
        if isinstance(data, SportsGameUpdate):
            self._handle_sports_lifecycle(data)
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
            return
        self._route_eval(deltas, event_name="OrderBookDeltas")

    def on_order_filled(self, event: OrderFilled) -> None:
        """完整成交进入可配置终态树；部分成交等待后续终态。"""
        order = self.cache.order(event.client_order_id)
        if order is None or order.status != OrderStatus.FILLED:
            return
        self._dispatch_order_filled_tree(order, event)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """部分成交后撤单时，以最终累计成交仓位触发成交终态树。"""
        self._dispatch_partially_filled_terminal(event)

    def on_order_expired(self, event: OrderExpired) -> None:
        """部分成交后过期与撤单使用同一终态语义。"""
        self._dispatch_partially_filled_terminal(event)

    def _dispatch_partially_filled_terminal(self, event) -> None:
        order = self.cache.order(event.client_order_id)
        if order is None or self._filled_qty(order) <= 0:
            return
        self._dispatch_order_filled_tree(order, event)

    @staticmethod
    def _filled_qty(order) -> float:
        value = getattr(order, "filled_qty", None)
        if value is None:
            return 0.0
        converter = getattr(value, "as_double", None)
        try:
            return float(converter() if callable(converter) else value)
        except (TypeError, ValueError):
            return 0.0

    def _dispatch_order_filled_tree(self, order, event) -> bool:
        """直接调度订单成交终态树，不使用行情评估的 pair 门控或执行让路。"""
        order_key = str(order.client_order_id)
        meta = meta_from_order(order)
        pair_id = meta.pair_id if meta is not None else self._pair_registry.get(order.instrument_id)
        if pair_id is None:
            return False
        triggered = self._order_filled_triggered.get(pair_id)
        if triggered is not None and order_key in triggered:
            return False
        sport, competition = self._pair_scope(pair_id)
        strategy = self._strategy_registry.get_for(pair_id, competition, sport)
        if strategy is None or strategy.order_filled_tree is None:
            return False

        coro = self._evaluate_order_filled_tree(strategy, pair_id, order, event)
        try:
            task = self._create_task(coro)
        except Exception:
            coro.close()
            raise
        self._order_filled_triggered.setdefault(pair_id, set()).add(order_key)
        self._order_filled_tasks_by_pair[pair_id] = (
            self._order_filled_tasks_by_pair.get(pair_id, 0) + 1
        )
        task.add_done_callback(partial(self._on_order_filled_eval_done, pair_id))
        return True

    def _update_pair_prices_from_market(self, batch: MarketOrderBookDeltas) -> None:
        """高优先级同步 handler：在 Strategy 路由前更新完整 pair 价格内存。"""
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

    def _handle_sports_lifecycle(self, update: SportsGameUpdate) -> None:
        """phase 仅维护比赛生命周期，不触发机会评估；ended 负责退订与状态回收。"""
        if not update.ended:
            return
        pair_ids = (
            self._pair_registry.pair_ids_for_game(update.game_id)
            | self._price_pairs_by_game.get(int(update.game_id), set())
        )
        self._price_cleanup_pending.update(pair_ids)
        for pair_id in sorted(pair_ids):
            if not self._has_eval_task(pair_id):
                self._delete_pair_price(pair_id)
        self._release_game_subscriptions(update.game_id)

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
        """#250:比赛终局 —— 退订本场 sports 与各 pair 腿 OBD(与 matching 侧退订汇合后
        归零,NT 收尾 + 内存回收:sports Store 条目、OBD managed book)。"""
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
        for key in sorted(self._game_market_obd.pop(game_id, set())):
            subscription = self._market_obd_subscribed.pop(key, None)
            if subscription is None:
                continue
            for instrument_id in subscription.instrument_ids:
                self._last_best_ask.pop(str(instrument_id), None)
            try:
                self._msgbus.unsubscribe(
                    topic=market_book_topic(subscription),
                    handler=self._update_pair_prices_from_market,
                )
                unsubscribe_market_book(self, subscription)
            except Exception as e:  # noqa: BLE001 — 单腿退订失败不挡其它
                self._log.warning(f"Market OBD unsubscribe {key} failed: {e!r}")

    def _pair_scope(self, pair_id: str) -> tuple[str | None, str | None]:
        """从该 pair 任一腿的 instrument.info 解析 (sport, competition)(策略 scope 查找用)。"""
        from nautilus_trader.model.identifiers import InstrumentId

        for iid_str in sorted(self._pair_registry.instrument_ids_for_pair(pair_id)):
            inst = self.cache.instrument(InstrumentId.from_str(iid_str))
            info = getattr(inst, "info", None) if inst is not None else None
            if info and (info.get("sport") or info.get("competition")):
                return info.get("sport"), info.get("competition")
        return None, None

    def _dispatch_eval(
        self,
        pair_id: str,
        sport,
        competition,
        *,
        event_name: str,
    ) -> bool:
        # scope-priority 查策略(挂载存在锁定,Q21-a)
        strategy = self._strategy_registry.get_for(pair_id, competition, sport)
        if strategy is None:
            if self._log_evaluations:
                self._log.info(
                    f"Strategy evaluate skipped: pair_id={pair_id}, sport={sport}, "
                    f"competition={competition}, reason=no_strategy",
                )
            return self._eval_tasks_by_pair.get(pair_id, 0) > 0
        if self._log_evaluations:
            self._log.info(
                f"Strategy evaluate scheduled: pair_id={pair_id}, sport={sport}, "
                f"competition={competition}, event={event_name}, "
                f"order_books={self._pair_order_book_values(pair_id)}",
            )
        # §6.10 §7:per-pair 串行 —— 同步 acquire(`create_task` 前,首个 await 前)。
        # 同 pair 已在飞(评估中/执行中)→ 直接放弃,不派发评估。单 loop 串行保证同突发后到的评估立刻看到。
        use_pair_gate = event_name != "SportsGameUpdate" and self._pair_inflight is not None
        if use_pair_gate and not self._pair_inflight.try_enter(pair_id):
            if self._log_evaluations:
                self._log.info(f"Strategy evaluate skipped: pair_id={pair_id}, reason=pair_in_flight")
            return self._eval_tasks_by_pair.get(pair_id, 0) > 0
        # acquire 与 release 同层对称 —— 闸在此置位,由本次 task 的 done-callback 唯一释放。
        # #261/#484:闸只管同 pair 非 score 评估；全局 ≤1 执行由 barrier 判定。
        coro = self._evaluate_and_fire(
            strategy,
            pair_id,
            event_name=event_name,
        )
        try:
            task = self._create_task(coro)
        except Exception:
            # 排程失败 → 协程**从未被排程**,一定不会跑、不会下单 → 此处释放闸是安全的。
            # (对比:若协程已排程仅回调挂不上,释放才会造成"闸放了但还在下单",故不在别处这么做。)
            coro.close()
            if use_pair_gate:
                self._pair_inflight.release(pair_id)
            raise                                     # 不吞:排程失败是真故障,要响亮暴露
        self._eval_tasks_by_pair[pair_id] = self._eval_tasks_by_pair.get(pair_id, 0) + 1
        task.add_done_callback(partial(self._on_eval_done, pair_id, release_pair_gate=use_pair_gate))
        return True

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

    def _on_eval_done(self, pair_id: str, task, *, release_pair_gate: bool = True) -> None:
        """取得 pair 闸的评估 task 的唯一释放出口。

        对取得闸的任务，正常返回 / 抛异常 / 被取消都释放；score 未取得闸，因此不释放。
        没有"已 fire 就交给执行"的例外 —— 那条例外正是 #260 泄漏的根源
        (跨组件交接需要判据,判据会漏)。全局 ≤1 执行由 barrier 用派生态另行保证。
        """
        if not task.cancelled() and (exc := task.exception()) is not None:
            # fire-and-forget task 的异常否则会被静默吞掉(只在 GC 时冒一条无上下文的 asyncio 警告)。
            # NT `Logger.error` 不吃 `exc_info`,故手工展开 traceback —— 异常可能来自 action 链任意
            # 深处(见 `web/actor.py:_on_serve_done` 的 `{exc!r}`:那里失败点唯一,这里需要栈定位)。
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self._log.error(f"Strategy evaluate failed: pair_id={pair_id}\n{tb}")
        if release_pair_gate and self._pair_inflight is not None:
            self._pair_inflight.release(pair_id)
        remaining = self._eval_tasks_by_pair.get(pair_id, 0) - 1
        if remaining > 0:
            self._eval_tasks_by_pair[pair_id] = remaining
        else:
            self._eval_tasks_by_pair.pop(pair_id, None)
        self._cleanup_pair_price_if_ready(pair_id)

    def _on_order_filled_eval_done(self, pair_id: str, task) -> None:
        """成交终态树 task 收口；只记录异常和维护生命周期，不释放行情 pair 闸。"""
        if not task.cancelled() and (exc := task.exception()) is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self._log.error(f"Order-filled tree evaluate failed: pair_id={pair_id}\n{tb}")
        remaining = self._order_filled_tasks_by_pair.get(pair_id, 0) - 1
        if remaining > 0:
            self._order_filled_tasks_by_pair[pair_id] = remaining
        else:
            self._order_filled_tasks_by_pair.pop(pair_id, None)
            self._cleanup_pair_price_if_ready(pair_id)

    def _has_eval_task(self, pair_id: str) -> bool:
        return (
            self._eval_tasks_by_pair.get(pair_id, 0) > 0
            or self._order_filled_tasks_by_pair.get(pair_id, 0) > 0
        )

    def _cleanup_pair_price_if_ready(self, pair_id: str) -> None:
        if pair_id in self._price_cleanup_pending and not self._has_eval_task(pair_id):
            self._delete_pair_price(pair_id)

    def _initialize_pair_prices(self, mp: MatchedPair) -> None:
        game_id = self._pair_registry.game_id_for_pair(mp.pair_id)
        if game_id is None:
            return
        store = self._get_pair_price_store()
        if store is None:
            return
        store.initialize(mp.pair_id, mp.outcomes)
        gid = int(game_id)
        self._price_pairs_by_game.setdefault(gid, set()).add(mp.pair_id)
        self._price_game_by_pair[mp.pair_id] = gid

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
        if 1.0 < total < 1.02:
            store.update_trend(pair_id, prices)

    def _capture_start_prices(self, update: SportsGameUpdate) -> None:
        """在比分评估派发前同步维护开赛价。"""
        if not self.is_running:
            return
        phase_store = self._get_phase_store()
        phase_state = phase_store.get(update.game_id) if phase_store is not None else None
        if phase_state is None or phase_state.phase != PHASE_IN_PLAY:
            return
        parsed_score = score_key(update.score)
        current_set_draw = (
            self._is_score_change(update)
            and parsed_score is not None
            and parsed_score[-1][0] == parsed_score[-1][1]
            and parsed_score[-1][0] > 0
        )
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
        # 仅已见证赛前盘口的 pair 才采 start_price；OE/SE 确认 IN_PLAY 后也沿用同一护栏。
        if state is None or not state.first_price:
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
        self._price_cleanup_pending.discard(pair_id)
        self._order_filled_triggered.pop(pair_id, None)
        store = self._get_pair_price_store()
        if store is not None:
            store.delete(pair_id)
        self._consecutive_trigger_store.delete_pair(pair_id)
        self._in_game_position_store.delete_pair(pair_id)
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
            if game_id is not None:
                self._game_market_obd.setdefault(int(game_id), set()).add(key)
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

    # ── 评估主流程 ────────────────────────────────────────────────────
    async def _evaluate_and_fire(
        self,
        strategy,
        pair_id: str,
        *,
        event_name: str | None = None,
    ) -> None:
        """本方法不碰 pair 闸；取得/释放均由 `_dispatch_eval` 与回调配对。"""
        # §7.5(#316):本 pair 执行在飞 → 直接让路(策略前置 pre-check 放弃本 pair 机会;
        # 跨 pair 不再互相饿死,recovery 树不被无关 pair 的执行活动挡住)。
        if self._is_pair_executing(pair_id):
            if self._log_evaluations:
                self._log.info(f"Strategy evaluate skipped: pair_id={pair_id}, reason=pair_executing")
            return
        instrument_ids = self._pair_registry.instrument_ids_for_pair(pair_id)
        positions_digest = pair_positions_digest(self.cache, instrument_ids)  # #317:仅 position
        sports_store = self._get_sports_store()
        phase_store = self._get_phase_store()
        # 套利树 / 补偿树必须各自持有独立 scratch:Check 会把 legs 写入 scratch 给同树 Action 消费,
        # 若两树共用 ctx,补偿树单腿会覆盖套利树双腿。
        submitter = self._make_submitter()
        base_ctx = {
            "pair_id": pair_id,
            "cache": self.cache,
            "pair_registry": self._pair_registry,
            "sports_store": sports_store,
            "phase_store": phase_store,
            "consecutive_trigger_store": self._consecutive_trigger_store,
            "in_game_position_store": self._in_game_position_store,
            "positions_digest": positions_digest,
            "submitter": submitter,
            "pair_order_canceler": self._make_pair_order_canceler(),
            "portfolio": self._portfolio,
            "strategy_defaults": self._strategy_defaults(),
            "event_name": event_name,
            "ts_now_ns": self.clock.timestamp_ns(),
        }
        arb_ctx = EvalContext(**base_ctx, tree_kind="arbitrage")
        comp_ctx = EvalContext(**base_ctx, tree_kind="compensation")
        # 两树并行求值到最终计划；各树 scratch 独立，树内无计划叶会继续兄弟分支。
        arb_res, comp_res = await asyncio.gather(
            self._aevaluate(strategy.arbitrage_tree, arb_ctx),
            self._aevaluate(strategy.compensation_tree, comp_ctx),
        )
        if self._log_evaluations:
            arb_actions_str = [type(a).__name__ for a in arb_res.pending_actions] if arb_res.pending_actions else None
            comp_actions_str = [type(a).__name__ for a in comp_res.pending_actions] if comp_res.pending_actions else None
            self._log.info(
                f"Strategy evaluate result: pair_id={pair_id}, arb_hit={arb_res.hit}, "
                f"arb_actions={arb_actions_str}, "
                f"comp_hit={comp_res.hit}, "
                f"comp_actions={comp_actions_str}",
            )
        # 两树只生成 execution_plan，不产生下单/撤单副作用；顶层仍按补偿 > 套利统一分发。
        arb_plan = arb_ctx.scratch.get("execution_plan")
        comp_plan = comp_ctx.scratch.get("execution_plan")
        plan = comp_plan or arb_plan
        source = "compensation" if comp_plan is not None else "arbitrage"
        if plan is None:
            if self._log_evaluations:
                self._log.info(f"Strategy action skipped: pair_id={pair_id}, reason=no_execution_plan")
            return
        if self._log_evaluations:
            self._log.info(
                f"Strategy execution selected: pair_id={pair_id}, "
                f"source={source}, kind={plan.kind}",
            )
        await dispatch_execution_plan(
            plan,
            submitter=submitter,
            pair_order_canceler=base_ctx["pair_order_canceler"],
            log=self._log,
            source=source,
        )

    async def _evaluate_order_filled_tree(self, strategy, pair_id: str, order, event) -> None:
        """基于已写入 Cache 的订单/仓位终态执行独立树，并沿用标准执行计划出口。"""
        instrument_ids = self._pair_registry.instrument_ids_for_pair(pair_id)
        submitter = self._make_submitter()
        pair_order_canceler = self._make_pair_order_canceler()
        ctx = EvalContext(
            pair_id=pair_id,
            cache=self.cache,
            pair_registry=self._pair_registry,
            sports_store=self._get_sports_store(),
            phase_store=self._get_phase_store(),
            consecutive_trigger_store=self._consecutive_trigger_store,
            in_game_position_store=self._in_game_position_store,
            positions_digest=pair_positions_digest(self.cache, instrument_ids),
            submitter=submitter,
            pair_order_canceler=pair_order_canceler,
            portfolio=self._portfolio,
            strategy_defaults=self._strategy_defaults(),
            event_name=type(event).__name__,
            trigger_event=event,
            trigger_order=order,
            ts_now_ns=self.clock.timestamp_ns(),
        )
        await self._aevaluate(strategy.order_filled_tree, ctx)
        plan = ctx.scratch.get("execution_plan")
        if plan is None:
            return
        await dispatch_execution_plan(
            plan,
            submitter=submitter,
            pair_order_canceler=pair_order_canceler,
            log=self._log,
            source="order_filled",
        )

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

    def _create_task(self, coro):
        """把 coroutine 投递到 NT kernel 为组件注册的运行 loop。

        loop 身份由 NT 保证:`kernel.py:1016` 在 `start_async()`(已跑在 kernel loop 上)内调
        `_register_executor()` → `register_executor(self._loop, ...)`,故 `_registered_task_loop`
        就是真正运行中的那个 loop。`_test_loop` 只用于未注册 executor 的单测 harness。

        **#260:删除了 `call_soon_threadsafe` 兜底分支。** 它防的是"当前不在该 loop 上"(与 f017b78ee0
        那次"loop 身份取错 → 协程静默不跑"是两个不同问题,旧 docstring 把二者混写)。该分支返回
        `Handle` 而非 Task,挂不了 done-callback,会让闸的释放静默失效;且它把"协程会不会跑"变成
        模糊态。按 #105 ② 同款纪律(无兜底猜测):不预防未证实的情况,真发生就让它响亮抛
        `RuntimeError: Non-thread-safe operation ...`,届时按实际成因解决。
        """
        loop = self._registered_executor_loop()
        if loop is None:
            return self._test_loop.create_task(coro)
        return loop.create_task(coro)

    def _registered_executor_loop(self):
        return self._registered_task_loop

    async def _aevaluate(self, tree, ctx):
        """求值到最终计划；无计划叶回滚 scratch 后继续兄弟分支。"""
        return await evaluate_tree_to_plan(tree, ctx)

    def _strategy_defaults(self) -> dict:
        params = self._arbitrage_params
        return {
            "share": params.share,
            "max_leg_share": params.max_leg_share,
        }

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

    # ── slice 10a(#50):submitter 工厂 ───────────────────────────────
    def _make_submitter(self):
        """返 async callable:统一 execution-plan dispatcher 用它提交订单。

        thin wrapper 经 module-level `make_submitter(...)`,最终调用 NT 原生 `Strategy.submit_order`。
        """
        return make_submitter(
            cache=self.cache,
            order_factory=self.order_factory,
            submit_order=self.submit_order,
            log=self._log,
            score_snapshot=self._order_score_snapshot,
        )

    def _order_score_snapshot(self, pair_id: str) -> tuple[str, int | None] | None:
        """读取创建订单前该 pair 最后已知的 Sports 比分帧。"""
        game_id = self._pair_registry.game_id_for_pair(pair_id)
        store = self._get_sports_store()
        if game_id is None or store is None:
            return None
        state = store.get(game_id)
        if state is None:
            return None
        score = str(getattr(state, "score", "") or "").strip()
        if not score:
            return None
        raw_ts = getattr(state, "ts_event", None)
        return score, int(raw_ts) if raw_ts is not None else None

    def _make_pair_order_canceler(self):
        """返同步 callable：重读 pair open orders，并作为同组 NT CancelOrder 送入 barrier。"""
        def cancel(pair_id: str, client_order_ids: tuple[str, ...] = ()) -> int:
            targets = set(client_order_ids)
            seen = set()
            orders = []
            for raw_instrument_id in sorted(
                self._pair_registry.instrument_ids_for_pair(pair_id),
                key=str,
            ):
                instrument_id = (
                    raw_instrument_id
                    if isinstance(raw_instrument_id, InstrumentId)
                    else InstrumentId.from_str(str(raw_instrument_id))
                )
                for order in self.cache.orders_open(instrument_id=instrument_id) or ():
                    client_order_id = str(getattr(order, "client_order_id", "") or "")
                    if targets and client_order_id not in targets:
                        continue
                    key = client_order_id or str(id(order))
                    if key in seen:
                        continue
                    seen.add(key)
                    orders.append(order)
            expected = tuple(
                str(getattr(order, "client_order_id", "") or "")
                for order in orders
            )
            opportunity_id = new_opportunity_id()
            for order in orders:
                cancel_key = str(getattr(order, "client_order_id", "") or "")
                self.cancel_order(
                    order,
                    params=cancel_params_from_meta(
                        CancelOpportunityMeta(
                            opportunity_id=opportunity_id,
                            pair_id=pair_id,
                            cancel_key=cancel_key,
                            expected_cancels=expected,
                        ),
                    ),
                )
            return len(orders)

        return cancel

    # ── 提取评估目标(支持 OrderBookDeltas / MatchedPair / 其它)──────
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
