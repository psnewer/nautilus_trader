"""StrategyEvaluator —— Q21 完整集成:on_data → 查 → live state → 并行 evaluate → 候选选择。

对应用例:strategy-4.framework.eval.{1-5}
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from nautilus_trader.common.component import MessageBus
from nautilus_trader.common.component import TestClock
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.market_order_book import MarketOrderBookDeltas
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from src.arbitrage.common.control import SetArbitrageParamsCommand
from src.arbitrage.common.market_books import market_book_topic
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.common.sports_phase import PHASE_IN_PLAY
from src.arbitrage.common.sports_phase import PHASE_POST
from src.arbitrage.common.sports_phase import PHASE_PRE
from src.arbitrage.matching.events import MatchedPair
from src.arbitrage.matching.events import PairEvicted
from src.arbitrage.strategy.actions.place_bets import PlaceBetsAction
from src.arbitrage.strategy.actor import StrategyEvaluator
from src.arbitrage.strategy.actor import StrategyEvaluatorConfig
from src.arbitrage.strategy.actor import _RuntimeDeps
from src.arbitrage.strategy.bool_expr import AndExpr
from src.arbitrage.strategy.bool_expr import StateQuery
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import AndCheckExpr
from src.arbitrage.strategy.condition import Check
from src.arbitrage.strategy.condition import Condition
from src.arbitrage.strategy.execution_plan import ExecutionPlan
from src.arbitrage.strategy.execution_plan import PreparedOrder
from src.arbitrage.strategy.registry import Strategy
from src.arbitrage.strategy.registry import StrategyRegistry
from src.arbitrage.strategy.router import StrategyRouter


# ── 工具:fake loop / actions / portfolio ────────────────────────
class _FakeTask:
    """最小 task-like(#260):承载 coro + done-callback。

    真 `asyncio.Task` 完成时由 loop 自动触发 callback;fake loop 没有 loop,故由 `_drain`
    await 完 coro 后显式 `_complete(...)`,让 `_on_eval_done` 与生产同形地拿到 result/exception。
    """

    def __init__(self, coro):
        self.coro = coro
        self._callbacks = []
        self._result = None
        self._exc = None

    def add_done_callback(self, cb):
        self._callbacks.append(cb)

    def cancelled(self):
        return False

    def exception(self):
        return self._exc

    def result(self):
        if self._exc is not None:
            raise self._exc
        return self._result

    def _complete(self, result=None, exc=None):
        self._result, self._exc = result, exc
        for cb in self._callbacks:
            cb(self)


class _FakeLoop:
    def __init__(self):
        self.tasks = []
    def create_task(self, coro):
        task = _FakeTask(coro)
        self.tasks.append(task)
        return task


class _RecordingAction(Action):
    """记录 execute 调用(应被 actor 经 create_task 触发)。"""
    def __init__(self, name: str = "act"):
        self.name = name
        self.calls = 0
    async def execute(self, ctx):
        self.calls += 1


class _CaptureDefaultsAction(Action):
    def __init__(self):
        self.defaults = None

    async def execute(self, ctx):
        self.defaults = dict(ctx.strategy_defaults)


class _CaptureSportsStoreAction(Action):
    def __init__(self):
        self.value = None

    async def execute(self, ctx):
        self.value = ctx.sports_store


class _CaptureEventNameAction(Action):
    def __init__(self):
        self.value = None
        self.calls = 0

    async def execute(self, ctx):
        self.calls += 1
        self.value = ctx.event_name


class _CaptureOrderTriggerAction(Action):
    def __init__(self):
        self.calls = 0
        self.event_name = None
        self.event = None
        self.order = None

    async def execute(self, ctx):
        self.calls += 1
        self.event_name = ctx.event_name
        self.event = ctx.trigger_event
        self.order = ctx.trigger_order


class _SetSubmitPlanAction(Action):
    async def execute(self, ctx):
        ctx.scratch["execution_plan"] = ExecutionPlan.submit(
            ctx.pair_id,
            [PreparedOrder(
                spec={
                    "instrument_id": "H.POLYMARKET",
                    "side": "SELL",
                    "qty": 1.0,
                    "price": 0.5,
                },
                venue="POLYMARKET",
                role="yes",
            )],
        )


class _CaptureScratchLegsAction(Action):
    def __init__(self):
        self.legs = None

    async def execute(self, ctx):
        self.legs = list(ctx.scratch.get("legs") or [])


class _StubCheck(Check):
    def __init__(self, returns: bool):
        self._returns = returns
    def passes(self, ctx):
        return self._returns


class _ConstantQuery(StateQuery):
    def __init__(self, value: bool):
        self._value = value

    def matches(self, ctx):
        return self._value


class _SetScratchLegsCheck(Check):
    def __init__(self, legs: list[dict]):
        self._legs = legs

    def passes(self, ctx):
        ctx.scratch["legs"] = list(self._legs)
        return True


class _SetCancelRequestCheck(Check):
    def passes(self, ctx):
        ctx.scratch["cancel_pair_orders"] = {"reason": "spread_cancel_recovery"}
        ctx.scratch["legs"] = [{
            "instrument_id": "H.POLYMARKET",
            "venue": "POLYMARKET",
            "price": 0.5,
            "qty": 8.0,
            "share_if_wins": 8.0,
        }]
        return True


def _strategy(arb_hit: bool, comp_hit: bool, arb_action=None, comp_action=None) -> Strategy:
    """构造一个策略,arb/comp 树各一叶子,通过无状态查询控制命中。"""
    arb_tree = Condition(
        self_hits=_ConstantQuery(arb_hit),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[arb_action] if arb_action else [],
    )
    comp_tree = Condition(
        self_hits=_ConstantQuery(comp_hit),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[comp_action] if comp_action else [],
    )
    return Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree)


def _harness(
    execution_active: bool = False,
    log_evaluations: bool = False,
    pair_inflight=None,
    arbitrage_params=None,
):
    clock = TestClock()
    msgbus = MessageBus(trader_id=TraderId("T-000"), clock=clock)
    cache = TestComponentStubs.cache()
    portfolio = Portfolio(msgbus=msgbus, cache=cache, clock=clock)

    pair_reg = PairRegistry()
    strat_reg = StrategyRegistry()
    loop = _FakeLoop()

    router = StrategyRouter(
        pair_reg, strat_reg, arbitrage_params or ArbitrageParams(), log_evaluations=log_evaluations,
    )
    router.register_base(portfolio=portfolio, msgbus=msgbus, cache=cache, clock=clock)
    active_flag = {"v": execution_active}
    deps = _RuntimeDeps(
        pair_registry=pair_reg,
        strategy_registry=strat_reg,
        portfolio=object(),
        is_pair_executing=lambda pid: active_flag["v"],
        loop=loop,
        router=router,
        pair_inflight=pair_inflight,               # §6.10 §7:per-pair 串行闸(默认 None=不串行)
    )
    actor = StrategyEvaluator(
        StrategyEvaluatorConfig(log_evaluations=log_evaluations),
        deps,
    )
    actor.register(
        trader_id=TraderId("T-000"),
        portfolio=portfolio,
        msgbus=msgbus,
        cache=cache,
        clock=clock,
    )
    router.add_evaluator("", actor)
    actor.start()
    return actor, router, pair_reg, strat_reg, loop, active_flag


async def _drain(loop, *, expect_exception: bool = False):
    """跑光 fake loop 中所有 task,并按生产同形触发 done-callback(#260)。

    默认异常照旧上抛(否则新引入的错误会被 `_FakeTask` 吞掉而测试仍绿);
    故意制造异常的用例传 `expect_exception=True`,拿回异常列表自行断言。
    """
    raised = []
    while loop.tasks:
        task = loop.tasks.pop(0)
        try:
            result = await task.coro
        except Exception as e:                 # noqa: BLE001 — 复刻 Task 捕获异常的语义
            task._complete(exc=e)              # callback 要能看到 exception(闸据此释放)
            raised.append(e)
            if not expect_exception:
                raise
        else:
            task._complete(result=result)
    return raised


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _mp(
    pair_id: str = "match_X",
    *,
    confidence: float = 0,
    outcomes: list[str] | None = None,
    tradable_instrument_ids: list[str] | None = None,
    venue_instrument_ids: dict[str, list[str]] | None = None,
    anchor_instrument_ids: list[str] | None = None,
    order_books_managed: bool = False,
) -> MatchedPair:
    """构造当前主 schema 的 MatchedPair;测试不再构造旧 PM/OE 投影字段。"""
    if tradable_instrument_ids is None and venue_instrument_ids is not None:
        tradable_instrument_ids = [iid for ids in venue_instrument_ids.values() for iid in ids]
    return MatchedPair(
        ts_event=0,
        ts_init=0,
        pair_id=pair_id,
        sport="Soccer",
        competition="EPL",
        confidence=confidence,
        outcomes=list(outcomes or ["yes", "no"]),
        anchor_instrument_ids=list(anchor_instrument_ids or []),
        tradable_instrument_ids=list(tradable_instrument_ids or []),
        venue_instrument_ids=dict(venue_instrument_ids or {}),
        order_books_managed=order_books_managed,
    )


# ── eval.1: MatchedPair → 直接拿 pair_id/sport/comp,无需 instrument 反查 ─
def test_matched_pair_routes_directly_with_embedded_pair_id():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))
    mp = _mp(confidence=1.0)
    router.on_data(mp)
    _run(_drain(loop))
    assert arb_action.calls == 1


def test_runtime_falls_through_no_plan_leaf_and_dispatches_next_plan():
    actor, router, _, strat_reg, loop, _ = _harness()
    submitted = []
    no_plan = _RecordingAction("no-plan")

    async def fake_submitter(spec):
        submitted.append(spec)

    actor._make_submitter = lambda *args: fake_submitter
    arb_tree = Condition(
        self_hits=_ConstantQuery(True),
        sub_conditions=[
            Condition(
                self_hits=_ConstantQuery(True),
                checktion=AndCheckExpr(_StubCheck(True)),
                actions=[no_plan],
            ),
            Condition(
                self_hits=_ConstantQuery(True),
                checktion=AndCheckExpr(_StubCheck(True)),
                actions=[_SetSubmitPlanAction()],
            ),
        ],
    )
    comp_tree = Condition(self_hits=_ConstantQuery(False))
    strat_reg.register_pair(
        "match_X",
        Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree),
    )

    router.on_data(_mp())
    _run(_drain(loop))

    assert no_plan.calls == 1
    assert len(submitted) == 1
    assert submitted[0]["instrument_id"] == "H.POLYMARKET"


def test_eval_context_strategy_defaults_read_arbitrage_params():
    actor, router, pair_reg, strat_reg, loop, _ = _harness(
        arbitrage_params=ArbitrageParams(share=40.0, max_leg_share=100.0, fx=1.33),
    )
    action = _CaptureDefaultsAction()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))

    assert action.defaults == {"share": 40.0, "max_leg_share": 100.0}


def test_evaluator_injects_sports_store_into_eval_context():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    action = _CaptureSportsStoreAction()
    arb_tree = Condition(
        self_hits=AndExpr(),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[action],
    )
    strat_reg.register_pair(
        "match_X",
        Strategy(
            scope_key="pair:match_X",
            arbitrage_tree=arb_tree,
            compensation_tree=Condition(self_hits=_ConstantQuery(False)),
        ),
    )

    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))

    assert action.value is actor._sports_store
    assert action.value is not None


# ── OBD 触发:所有 tradable venue 均可驱动机会评估 ─────────────────────────
def _obd(iid_str: str):
    """最小 OrderBookDeltas 替身:on_order_book_deltas 只读 `.instrument_id`。"""
    return SimpleNamespace(instrument_id=InstrumentId.from_str(iid_str))


def test_obd_from_decimal_venue_triggers_eval():
    """OE/SE(decimal 赔率盘)的 OBD 触发机会评估。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    pair_reg.register("match_X", ["A.ORBITEXCH", "H.POLYMARKET"])
    router._top_ask_changed = MagicMock(return_value=True)
    router._update_trend_price = MagicMock()
    arb_action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))

    router.on_order_book_deltas(_obd("A.ORBITEXCH"))
    _run(_drain(loop))

    assert arb_action.calls == 1


def test_obd_from_probability_venue_triggers_eval():
    """PM(probability 概率盘)的 OBD 同样触发机会评估。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    pair_reg.register("match_X", ["A.ORBITEXCH", "H.POLYMARKET"])
    router._top_ask_changed = MagicMock(return_value=True)
    router._update_trend_price = MagicMock()
    arb_action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))

    router.on_order_book_deltas(_obd("H.POLYMARKET"))
    _run(_drain(loop))

    assert arb_action.calls == 1


def test_obd_injects_event_name_into_eval_context():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    pair_reg.register("match_X", ["H.POLYMARKET"])
    action = _CaptureEventNameAction()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    router._top_ask_changed = MagicMock(return_value=True)
    router._update_trend_price = MagicMock()

    router.on_order_book_deltas(_obd("H.POLYMARKET"))
    _run(_drain(loop))

    assert action.value == "OrderBookDeltas"


def test_market_obd_routes_each_pair_once_and_injects_market_event_name(monkeypatch):
    actor, router, pair_reg, strat_reg, loop, _ = _harness(
        arbitrage_params=ArbitrageParams(evaluate_on_depth_change=True),
    )
    pair_reg.register("match_X", ["Y.POLYMARKET", "N.POLYMARKET"])
    action = _CaptureEventNameAction()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    router._update_trend_price = MagicMock()
    batch = MarketOrderBookDeltas(
        venue=Venue("POLYMARKET"),
        market_id="condition",
        deltas=(_obd("Y.POLYMARKET"), _obd("N.POLYMARKET")),
        ts_event=0,
        ts_init=0,
    )

    router.on_data(batch)
    _run(_drain(loop))

    assert action.value == "MarketOrderBookDeltas"
    assert action.calls == 1


def test_market_price_memory_handler_runs_before_strategy_route(monkeypatch):
    actor, router, pair_reg, _, _, _ = _harness()
    router.start()
    mp = _market_pair(actor)
    pair_reg.register(mp.pair_id, mp.tradable_instrument_ids)
    monkeypatch.setattr("src.arbitrage.strategy.router.subscribe_market_book", lambda *a, **k: None)
    router.on_data(mp)
    subscription = router._market_obd_subscribed[("POLYMARKET", "0xcond")]
    order = []
    router._capture_first_price = lambda deltas: order.append("prices")
    router._update_extreme_prices = lambda deltas: None
    router._update_trend_price = lambda deltas: None
    router._route_eval_market = lambda batch: order.append("eval")
    actor.msgbus.subscribe(
        topic=market_book_topic(subscription),
        handler=router.on_data,
        priority=0,
    )
    batch = MarketOrderBookDeltas(
        venue=Venue("POLYMARKET"),
        market_id="0xcond",
        deltas=(_obd(mp.venue_instrument_ids["POLYMARKET"][0]),),
        ts_event=0,
        ts_init=0,
    )

    actor.msgbus.publish(topic=market_book_topic(subscription), msg=batch)

    assert order == ["prices", "eval"]


def test_depth_only_obd_does_not_trigger_evaluation_by_default():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    pair_reg.register("match_X", ["H.POLYMARKET"])
    action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    router._top_ask_changed = MagicMock(return_value=False)
    router._update_trend_price = MagicMock()

    router.on_order_book_deltas(_obd("H.POLYMARKET"))
    _run(_drain(loop))

    assert action.calls == 0
    router._update_trend_price.assert_called_once()


def test_depth_only_obd_triggers_evaluation_when_enabled():
    actor, router, pair_reg, strat_reg, loop, _ = _harness(
        arbitrage_params=ArbitrageParams(evaluate_on_depth_change=True),
    )
    pair_reg.register("match_X", ["H.POLYMARKET"])
    action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    router._top_ask_changed = MagicMock(return_value=False)
    router._update_trend_price = MagicMock()

    router.on_order_book_deltas(_obd("H.POLYMARKET"))
    _run(_drain(loop))

    assert action.calls == 1


def test_depth_switch_hot_update_rejects_non_boolean_value():
    actor, router, *_ = _harness()

    router._on_set_arbitrage_params_cmd(
        SetArbitrageParamsCommand(evaluate_on_depth_change="false"),
    )

    assert router._arbitrage_params.evaluate_on_depth_change is False


# ── eval.2: 无挂载 → no-op,不 fire ───────────────────────────────
def test_no_strategy_mounted_no_op():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction()
    # 不挂任何策略
    mp = _mp("match_unknown")
    router.on_data(mp)
    _run(_drain(loop))
    assert arb_action.calls == 0
    assert loop.tasks == []                # 没创建 evaluate task


# ── 订单成交终态触发树 ─────────────────────────────────────────────
def _terminal_event(client_order_id="O-1"):
    return SimpleNamespace(client_order_id=client_order_id)


def _terminal_order(*, status, filled_qty, client_order_id="O-1"):
    return SimpleNamespace(
        client_order_id=client_order_id,
        instrument_id=InstrumentId.from_str("H.POLYMARKET"),
        status=status,
        filled_qty=filled_qty,
        tags=[],
    )


def test_order_filled_callback_only_dispatches_full_fill():
    full = _terminal_order(status=OrderStatus.FILLED, filled_qty=5.0)
    partial = _terminal_order(status=OrderStatus.PARTIALLY_FILLED, filled_qty=2.0)
    dispatched = MagicMock()
    fake = SimpleNamespace(
        _router=SimpleNamespace(paper=None),
        cache=SimpleNamespace(order=lambda coid: full),
        _dispatch_order_filled_tree=dispatched,
    )

    event = _terminal_event()
    StrategyEvaluator.on_order_filled(fake, event)
    fake.cache = SimpleNamespace(order=lambda coid: partial)
    StrategyEvaluator.on_order_filled(fake, event)

    dispatched.assert_called_once_with(full, event)


def test_canceled_or_expired_dispatches_only_when_order_has_a_fill():
    dispatched = MagicMock()
    order = _terminal_order(status=OrderStatus.CANCELED, filled_qty=0.0)
    fake = SimpleNamespace(
        cache=SimpleNamespace(order=lambda coid: order),
        _filled_qty=StrategyEvaluator._filled_qty,
        _dispatch_order_filled_tree=dispatched,
        _dispatch_partially_filled_terminal=lambda event: (
            StrategyEvaluator._dispatch_partially_filled_terminal(fake, event)
        ),
    )
    event = _terminal_event()

    StrategyEvaluator.on_order_canceled(fake, event)
    StrategyEvaluator.on_order_expired(fake, event)
    assert dispatched.call_count == 0

    order.filled_qty = 1.25
    StrategyEvaluator.on_order_canceled(fake, event)
    StrategyEvaluator.on_order_expired(fake, event)
    assert dispatched.call_count == 2


def test_order_filled_tree_runs_directly_and_exposes_terminal_context():
    from src.arbitrage.common.pair_inflight import PairInFlightGate

    gate = PairInFlightGate()
    assert gate.try_enter("match_X") is True
    actor, _, pair_reg, strat_reg, loop, active_flag = _harness(
        execution_active=True,
        pair_inflight=gate,
    )
    pair_reg.register("match_X", ["H.POLYMARKET"])
    action = _CaptureOrderTriggerAction()
    strategy = _strategy(False, False)
    strategy.order_filled_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[action],
    )
    strat_reg.register_pair("match_X", strategy)
    event = _terminal_event()
    order = _terminal_order(status=OrderStatus.FILLED, filled_qty=5.0)

    assert actor._dispatch_order_filled_tree(order, event) is True
    assert actor._dispatch_order_filled_tree(order, event) is False
    _run(_drain(loop))

    assert active_flag["v"] is True
    assert gate.is_in_flight("match_X") is True
    assert action.calls == 1
    assert action.event_name == "SimpleNamespace"
    assert action.event is event
    assert action.order is order


def test_order_filled_tree_plan_uses_unified_dispatch_exit():
    actor, _, pair_reg, strat_reg, loop, _ = _harness()
    pair_reg.register("match_X", ["H.POLYMARKET"])
    submitted = []

    async def submitter(spec):
        submitted.append(spec)

    actor._make_submitter = lambda *args: submitter
    strategy = _strategy(False, False)
    strategy.order_filled_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[_SetSubmitPlanAction()],
    )
    strat_reg.register_pair("match_X", strategy)

    actor._dispatch_order_filled_tree(
        _terminal_order(status=OrderStatus.FILLED, filled_qty=5.0),
        _terminal_event(),
    )
    _run(_drain(loop))

    assert submitted == [{
        "instrument_id": "H.POLYMARKET",
        "side": "SELL",
        "qty": 1.0,
        "price": 0.5,
    }]


# ── eval.3: Q19 让路 — execution_active True → 跳过整轮 ──────────
def test_execution_active_skips_evaluation():
    actor, router, pair_reg, strat_reg, loop, active_flag = _harness(execution_active=True)
    arb_action = _RecordingAction()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))
    # _evaluate_and_fire 跑了但开头就 return(execution_active)→ 没 fire
    assert arb_action.calls == 0


def test_log_evaluations_enabled_keeps_evaluator_behavior():
    """log_evaluations 只增加评估锚点日志,不改变 Q21 fire 语义。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness(log_evaluations=True)
    arb_action = _RecordingAction("arb")
    comp_action = _RecordingAction("comp")
    strat_reg.register_pair("match_X", _strategy(True, True, arb_action=arb_action, comp_action=comp_action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))

    assert arb_action.calls == 1
    assert comp_action.calls == 1


def test_log_evaluations_enabled_covers_skip_paths():
    """log_evaluations=True 时无策略 / 执行在飞路径仍保持 no-op。"""
    actor, router, pair_reg, strat_reg, loop, active_flag = _harness(
        execution_active=True,
        log_evaluations=True,
    )
    arb_action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))
    router.on_data(_mp("match_unknown"))
    router.on_data(_mp())
    _run(_drain(loop))

    assert arb_action.calls == 0
    assert loop.tasks == []


def test_send_eval_selects_pm_binding_from_raw_category():
    registry = StrategyRegistry()
    selected = SimpleNamespace(metadata={"id": "atp"})
    registry.register_competition_pm("atp", selected)
    instruments = {
        "Y.POLYMARKET": SimpleNamespace(info={"competition": "Tennis", "competition_raw": "atp"}),
        "Y.ORBITEXCH": SimpleNamespace(info={"competition_raw": "wta"}),
    }
    fake = SimpleNamespace(
        _strategy_registry=registry, _competition_pm_by_pair={}, _game_selections={},
        _pair_registry=SimpleNamespace(
            instrument_ids_for_pair=lambda _: instruments, game_id_for_pair=lambda _: 1,
        ),
        cache=SimpleNamespace(instrument=lambda iid: instruments[str(iid)]),
    )
    fake._pm_competition = lambda pair: StrategyRouter._pm_competition(fake, pair)
    request = StrategyRouter.make_request(fake, "match_X", "Tennis", "Tennis", "OrderBookDeltas")
    assert request.strategy is selected
    assert request.competition == "Tennis"
    assert request.competition_pm == "atp"


def test_scheduled_log_includes_pair_top_of_book_values():
    books = {
        "Y.POLYMARKET": {"bid": 0.40, "ask": 0.42},
        "N.POLYMARKET": {"bid": 0.55, "ask": 0.57},
    }
    infos = {
        "Y.POLYMARKET": {"claim": "yes"},
        "N.POLYMARKET": {"claim": "no"},
    }
    fake = SimpleNamespace(
        paper=None,
        cache=SimpleNamespace(
            instrument=lambda iid: SimpleNamespace(info=infos[str(iid)]),
            order_book=lambda iid: books[str(iid)],
        ),
        _pair_registry=SimpleNamespace(
            instrument_ids_for_pair=lambda pair_id: set(books),
        ),
        _strategy_registry=SimpleNamespace(
            get_for=lambda *args, **kwargs: SimpleNamespace(metadata={}),
        ),
        _log_evaluations=True,
        _evaluation_sequence=0,
        _log=MagicMock(),
        _evaluators={"": SimpleNamespace(is_running=False)},
    )
    fake.make_request = lambda *args: StrategyRouter.make_request(fake, *args)
    fake._send_evaluation = lambda request: StrategyRouter._send_evaluation(fake, request)
    fake._pm_competition = lambda _: None
    fake._game_selections = {}
    fake._pair_registry.game_id_for_pair = lambda _: None
    fake._strategy_registry.has_decisions = False
    fake._pair_order_book_values = lambda pair_id: StrategyRouter._pair_order_book_values(
        fake,
        pair_id,
    )

    StrategyRouter._dispatch_eval(
        fake,
        "match_X",
        "Tennis",
        "ATP",
        event_name="OrderBookDeltas",
    )

    expected = [
        {
            "venue": "POLYMARKET",
            "outcome": "no",
            "best_bid": 0.55,
            "best_ask": 0.57,
        },
        {
            "venue": "POLYMARKET",
            "outcome": "yes",
            "best_bid": 0.40,
            "best_ask": 0.42,
        },
    ]
    assert fake._pair_order_book_values("match_X") == expected
    scheduled = fake._log.info.call_args_list[0].args[0]
    assert "request_id=1" in scheduled
    assert "event=OrderBookDeltas" in scheduled
    assert f"order_books={expected}" in scheduled


# ── eval.4:两树 Action 链独立规划 ──────────────────────────────────
def test_both_hit_runs_both_planning_chains():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction("arb")
    comp_action = _RecordingAction("comp")
    strat_reg.register_pair("match_X", _strategy(True, True, arb_action=arb_action, comp_action=comp_action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))
    assert arb_action.calls == 1
    assert comp_action.calls == 1


def test_pair_order_canceler_reloads_and_cancels_all_pair_open_orders():
    first = SimpleNamespace(client_order_id="A")
    second = SimpleNamespace(client_order_id="B")
    outside = SimpleNamespace(client_order_id="OUT")
    pair_registry = PairRegistry()
    pair_registry.register("p", ["H.POLYMARKET", "A.ORBITEXCH"])
    orders = {
        "H.POLYMARKET": [first],
        "A.ORBITEXCH": [second],
        "X.SHARPEXCH": [outside],
    }

    def orders_open(*, instrument_id):
        assert isinstance(instrument_id, InstrumentId)
        return orders.get(str(instrument_id), [])

    fake = SimpleNamespace(
        _pair_registry=pair_registry,
        cache=SimpleNamespace(orders_open=orders_open),
        cancel_order=MagicMock(),
    )

    canceler = StrategyEvaluator._make_pair_order_canceler(fake)

    assert canceler("p") == 2
    assert {call.args[0].client_order_id for call in fake.cancel_order.call_args_list} == {"A", "B"}
    params = [call.kwargs["params"]["arb_cancel_opportunity"] for call in fake.cancel_order.call_args_list]
    assert len({item["opportunity_id"] for item in params}) == 1
    assert {item["cancel_key"] for item in params} == {"A", "B"}
    assert all(set(item["expected_cancels"]) == {"A", "B"} for item in params)


def test_pair_order_canceler_can_target_selected_open_orders():
    first = SimpleNamespace(client_order_id="A")
    second = SimpleNamespace(client_order_id="B")
    pair_registry = PairRegistry()
    pair_registry.register("p", ["H.POLYMARKET", "A.ORBITEXCH"])
    orders = {
        "H.POLYMARKET": [first],
        "A.ORBITEXCH": [second],
    }

    fake = SimpleNamespace(
        _pair_registry=pair_registry,
        cache=SimpleNamespace(
            orders_open=lambda *, instrument_id: orders.get(str(instrument_id), []),
        ),
        cancel_order=MagicMock(),
    )

    canceler = StrategyEvaluator._make_pair_order_canceler(fake)

    assert canceler("p", ("A",)) == 1
    assert [call.args[0].client_order_id for call in fake.cancel_order.call_args_list] == ["A"]
    params = fake.cancel_order.call_args.kwargs["params"]["arb_cancel_opportunity"]
    assert params["expected_cancels"] == ["A"]


def test_arb_and_comp_evaluation_scratch_is_isolated():
    """套利树与补偿树同轮命中时,套利 action 不得读到补偿树写入的单腿 legs。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _CaptureScratchLegsAction()
    comp_action = _RecordingAction("comp")
    arb_legs = [
        {"instrument_id": "H.POLYMARKET", "venue": "POLYMARKET", "role": "home"},
        {"instrument_id": "A.ORBITEXCH", "venue": "ORBITEXCH", "role": "away"},
    ]
    comp_legs = [
        {"instrument_id": "A.POLYMARKET", "venue": "POLYMARKET", "role": "away"},
    ]
    arb_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck(arb_legs)),
        actions=[arb_action],
    )
    comp_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck(comp_legs)),
        actions=[comp_action],
    )
    strat_reg.register_pair(
        "match_X",
        Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree),
    )
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))

    assert arb_action.legs == arb_legs
    assert comp_action.calls == 1


# ── eval.5: 补救兜底 — arb 没命中 + comp 命中 → fire comp ─────────
def test_comp_hit_when_arb_miss_fires_comp():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction("arb")
    comp_action = _RecordingAction("comp")
    strat_reg.register_pair("match_X", _strategy(False, True, arb_action=arb_action, comp_action=comp_action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))
    assert arb_action.calls == 0
    assert comp_action.calls == 1


# ── 边界:两边都 miss → 无 fire ────────────────────────────────────
def test_both_miss_no_fire():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction(); comp_action = _RecordingAction()
    strat_reg.register_pair("match_X", _strategy(False, False, arb_action=arb_action, comp_action=comp_action))
    mp = _mp()
    router.on_data(mp)
    _run(_drain(loop))
    assert arb_action.calls == 0 and comp_action.calls == 0


# ── slice 10a(#50):EvalContext.submitter 由 evaluator 注入 ─────
def test_submitter_wired_into_eval_context():
    """`_evaluate_and_fire` 构造 EvalContext 时 `submitter=self._make_submitter()`;
    Action 拿到的 ctx.submitter 应是 callable(不是 None)。"""
    captured = []
    class _CaptureCtxAction(Action):
        async def execute(self, ctx):
            captured.append(ctx)

    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    capture_action = _CaptureCtxAction()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=capture_action))
    mp = _mp(confidence=1.0)
    router.on_data(mp)
    _run(_drain(loop))

    assert len(captured) == 1
    ctx = captured[0]
    assert ctx.submitter is not None              # slice 10a:submitter 已注入
    assert callable(ctx.submitter)
    assert callable(ctx.pair_order_canceler)
    assert ctx.positions_digest is not None


def test_submitter_uses_native_strategy_submit_order_path():
    """原生路径必须先写 NT Cache，再把 SubmitOrder 路由到 RiskEngine。"""
    from nautilus_trader.execution.messages import SubmitOrder
    from nautilus_trader.model.identifiers import StrategyId
    from tests.arbitrage.risk._factories import oe_instrument

    actor, *_ = _harness()
    instrument = oe_instrument("ATP-native-submit", "home")
    actor.cache.add_instrument(instrument)
    commands = []
    actor.msgbus.register(endpoint="RiskEngine.execute", handler=commands.append)

    _run(actor._make_submitter()({
        "instrument_id": instrument.id,
        "side": "BUY",
        "qty": 7.0,
        "price": 2.0,
    }))

    assert len(commands) == 1
    command = commands[0]
    assert isinstance(command, SubmitOrder)
    assert command.strategy_id == StrategyId("ARB-EVAL-001")
    assert actor.cache.order(command.order.client_order_id) is command.order
    assert actor.cache.orders_open(instrument_id=instrument.id) == []


@pytest.mark.parametrize("latest", ["next", "later"])
def test_switch_strategy_routes_inventory_then_returns_to_latest_selection(monkeypatch, latest):
    from src.arbitrage.matching.events import MatchOutcome
    from src.arbitrage.strategy import registry as registry_module
    from src.arbitrage.strategy.registry import BindingDecision
    from src.arbitrage.strategy.router import _GameSelection

    _, router, pairs, registry, _, _ = _harness()
    for sid in ("initial", "next", "later", "handover"):
        definition = _strategy(False, False)
        definition.metadata["id"] = sid
        registry.add_definition(definition)
    registry.register_sport("Tennis", registry.definitions()["initial"])
    monkeypatch.setitem(registry_module._DECISIONS, "switch_test", BindingDecision(
        lambda params, ids: {},
        lambda outcome, active, data, params: ("next" if outcome.game_id == 1 else latest, data),
    ))
    registry.configure_decision(
        "sport:Tennis", "initial", {"type": "switch_test"},
        switch_strategy="handover",
    )
    pairs.register("p", [], game_id=123)
    snapshot = registry.selection_snapshot()
    state = _GameSelection(snapshot, resting_orders={"open"}, had_position=True)
    router._game_selections[123] = state
    old_request = router.make_request("p", "Tennis", "ATP", "SportsGameUpdate")
    assert old_request.strategy.metadata["id"] == "initial"
    registry.apply_result(
        MatchOutcome(1, "home", "FLASHSCORE", 1, ((None, "ATP", "Tennis"),)), pytest.fail,
    )
    handover = router.make_request("p", "Tennis", "ATP", "SportsGameUpdate")
    assert handover.handover and handover.strategy.metadata["id"] == "handover"
    assert router.begin_plan(old_request)
    router.finish_plan(old_request)
    registry.apply_result(
        MatchOutcome(2, "away", "FLASHSCORE", 2, ((None, "ATP", "Tennis"),)), pytest.fail,
    )
    assert router.make_request("p", "Tennis", "ATP", "SportsGameUpdate").handover
    state.resting_orders.clear()
    request = router.make_request("p", "Tennis", "ATP", "SportsGameUpdate")
    assert not request.handover
    assert request.strategy.metadata["id"] == latest


def test_switch_strategy_preserves_native_owner_for_close_and_cancel():
    from nautilus_trader.model.enums import OmsType
    from nautilus_trader.model.identifiers import PositionId
    from nautilus_trader.model.position import Position
    from nautilus_trader.test_kit.stubs.events import TestEventStubs
    from src.arbitrage.strategy.router import EvaluationRequest
    from tests.arbitrage.risk._factories import pm_instrument

    owner, router, pairs, registry, loop, _ = _harness()
    instrument = pm_instrument("ATP", "home")
    owner.cache.add_instrument(instrument)
    pairs.register("p", [instrument.id], game_id=123)
    definition = _strategy(False, False)
    definition.metadata["id"] = "handover"
    manager = StrategyEvaluator(
        StrategyEvaluatorConfig(order_id_tag="002"),
        _RuntimeDeps(pairs, registry, object(), lambda _: False, loop, router, definition=definition),
    )
    manager.register(
        trader_id=TraderId("T-000"), portfolio=owner.portfolio, cache=owner.cache,
        msgbus=owner.msgbus, clock=owner.clock,
    )
    manager.start()
    router.add_evaluator("handover", manager)
    submits, cancels = [], []
    owner.msgbus.register(endpoint="RiskEngine.execute", handler=submits.append)
    owner.msgbus.register(endpoint="ExecEngine.execute", handler=cancels.append)
    order_spec = {"instrument_id": instrument.id, "side": "BUY", "qty": 7, "price": 0.42}
    _run(owner._make_submitter()(order_spec))
    order = submits[0].order
    for event in (TestEventStubs.order_submitted(order), TestEventStubs.order_accepted(order)):
        order.apply(event)
        owner.cache.update_order(order)

    request = EvaluationRequest(
        "p", "SportsGameUpdate", definition, game_id=123, snapshot={},
        switch_enabled=True, handover=True,
    )
    assert manager._make_pair_order_canceler(request)("p") == 1
    assert cancels[0].strategy_id == owner.id
    assert cancels[0].client_order_id == order.client_order_id

    position_id = PositionId("POSITION-PM")
    fill = TestEventStubs.order_filled(order, instrument, position_id=position_id)
    owner.cache.add_position(Position(instrument, fill), OmsType.NETTING)
    close = ExecutionPlan.submit("p", [PreparedOrder(
        spec={**order_spec, "side": "SELL", "position_id": position_id},
        venue="POLYMARKET", role="yes",
    )])
    _run(manager._dispatch_plan(request, close, manager._make_submitter(request), None, "compensation"))
    assert submits[-1].strategy_id == owner.id
    assert submits[-1].order.strategy_id == owner.id
    assert submits[-1].position_id == position_id
    assert len(submits) == 2


def test_submitter_tags_latest_sports_score_at_order_creation():
    """生产 submitter 在构造 NT Order 前经 pair 路由读取最新比分帧。"""
    from nautilus_trader.execution.messages import SubmitOrder
    from tests.arbitrage.risk._factories import oe_instrument

    actor, _, pair_reg, *_ = _harness()
    instrument = oe_instrument("ATP-score-tag", "home")
    actor.cache.add_instrument(instrument)
    pair_reg.register("match_X", [str(instrument.id)], game_id=123)
    actor._sports_store = MagicMock()
    actor._sports_store.get.return_value = SimpleNamespace(
        score="7-6(7-4), 2-2",
        ts_event=1791820079000000000,
    )
    commands = []
    actor.msgbus.register(endpoint="RiskEngine.execute", handler=commands.append)

    _run(actor._make_submitter()({
        "instrument_id": instrument.id,
        "side": "BUY",
        "qty": 7.0,
        "price": 2.0,
        "opportunity_id": "opp-score",
        "pair_id": "match_X",
        "leg_key": "orbitexch:home:0",
        "expected_legs": ("orbitexch:home:0",),
    }))

    assert len(commands) == 1
    command = commands[0]
    assert isinstance(command, SubmitOrder)
    assert "arb:order_score=7-6(7-4), 2-2" in command.order.tags
    assert "arb:order_score_ts_ns=1791820079000000000" in command.order.tags
    actor._sports_store.get.assert_called_once_with(123)


def test_submitter_binds_inventory_sell_to_existing_position_id():
    """PM inventory SELL 经 NT 原生 SubmitOrder 绑定要关闭的 Position。"""
    from nautilus_trader.execution.messages import SubmitOrder
    from nautilus_trader.model.identifiers import PositionId
    from tests.arbitrage.risk._factories import pm_instrument

    actor, *_ = _harness()
    instrument = pm_instrument("ATP-native-reduce", "home")
    actor.cache.add_instrument(instrument)
    commands = []
    actor.msgbus.register(endpoint="RiskEngine.execute", handler=commands.append)
    position_id = PositionId(f"{instrument.id}-EXTERNAL")

    _run(actor._make_submitter()({
        "instrument_id": instrument.id,
        "side": "SELL",
        "qty": 5.0,
        "price": 0.8,
        "position_id": position_id,
    }))

    assert len(commands) == 1
    command = commands[0]
    assert isinstance(command, SubmitOrder)
    assert command.position_id == position_id
    assert actor.cache.position_id(command.order.client_order_id) == position_id


# ── 非目标数据类型(无 pair 信息)→ silently no-op ──────────────
def test_non_routable_data_silently_skipped():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    router.on_data(SimpleNamespace())                   # 既无 instrument_id 也非 MatchedPair
    router.on_data("garbage")
    router.on_data(None)
    _run(_drain(loop))
    assert loop.tasks == []                            # 全 skip,无 evaluate task


def _market_pair(actor):
    from tests.arbitrage.matching.test_actor import _oe
    from tests.arbitrage.matching.test_actor import _pm

    instruments = [
        _pm("ATP", "A", "B", "home", "h"),
        _pm("ATP", "A", "B", "away", "a"),
        _oe("ATP", "A", "B", "home", 11),
        _oe("ATP", "A", "B", "away", 12),
    ]
    for instrument in instruments:
        actor.cache.add_instrument(instrument)
    ids = [str(instrument.id) for instrument in instruments]
    return _mp(
        tradable_instrument_ids=ids,
        venue_instrument_ids={"POLYMARKET": ids[:2], "ORBITEXCH": ids[2:]},
        order_books_managed=True,
    )


def test_matched_pair_subscribes_market_obd_deduped(monkeypatch):
    """MatchedPair 按 venue market 订阅；同 market 再来不重复订。"""
    actor, router, *_ = _harness()
    calls = []
    monkeypatch.setattr(
        "src.arbitrage.strategy.router.subscribe_market_book",
        lambda _actor, subscription, *, managed: calls.append((subscription, managed)),
    )
    mp = _market_pair(actor)
    actor._pair_registry.register(mp.pair_id, mp.tradable_instrument_ids, game_id=888)
    router.on_data(mp)
    assert {subscription.key for subscription, _ in calls} == {
        ("POLYMARKET", "0xcond"), ("ORBITEXCH", "1-123"),
    }
    assert {subscription.game_id for subscription, _ in calls} == {888}
    assert all(managed is False for _, managed in calls)
    router.on_data(mp)                                  # 再来同 pair → 去重,不再订
    assert len(calls) == 2


def test_matched_pair_without_managed_books_creates_strategy_books(monkeypatch):
    """关闭 matching 概率校验时，Strategy 仍以 managed=True 建立 order books。"""
    actor, router, *_ = _harness()
    calls = []
    monkeypatch.setattr(
        "src.arbitrage.strategy.router.subscribe_market_book",
        lambda _actor, subscription, *, managed: calls.append((subscription.key, managed)),
    )

    mp = _market_pair(actor)
    mp.order_books_managed = False
    router.on_data(mp)

    assert all(managed is True for _, managed in calls)


def test_matched_pair_obd_subscription_uses_tradable_ids_not_anchor_ids(monkeypatch):
    """strategy-pmsports-anchor.1:PMSPORTS anchor 不参与 OBD 订阅。"""
    actor, router, *_ = _harness()
    calls = []
    monkeypatch.setattr(
        "src.arbitrage.strategy.router.subscribe_market_book",
        lambda _actor, subscription, *, managed: calls.extend(map(str, subscription.instrument_ids)),
    )
    mp = _market_pair(actor)
    mp.anchor_instrument_ids = ["anchor.PMSPORTS"]

    router.on_data(mp)

    assert set(calls) == set(mp.tradable_instrument_ids)
    assert "anchor.PMSPORTS" not in calls


def test_matched_pair_obd_subscription_consumes_only_main_fields(monkeypatch):
    """venue-registry.10:Strategy 只消费 MatchedPair 主字段。"""
    actor, router, *_ = _harness()
    calls = []
    monkeypatch.setattr(
        "src.arbitrage.strategy.router.subscribe_market_book",
        lambda _actor, subscription, *, managed: calls.append(subscription.key),
    )
    mp = _market_pair(actor)

    router.on_data(mp)

    assert set(calls) == {("POLYMARKET", "0xcond"), ("ORBITEXCH", "1-123")}


# ── eval.15(§6.10 §7,#84):同 pair 并发触发 → per-pair 闸只放一次 fire ──
def test_same_pair_concurrent_eval_fires_once():
    from src.arbitrage.common.pair_inflight import PairInFlightGate

    gate = PairInFlightGate()
    actor, router, pair_reg, strat_reg, loop, _ = _harness(pair_inflight=gate)
    arb_action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=arb_action))
    mp = _mp(confidence=1.0)
    # drain 前两次触发(模拟同突发并发):第一次 try_enter 成功派发评估;第二次 gate busy → 不派发
    router.on_data(mp)
    router.on_data(mp)
    assert len(loop.tasks) == 1                        # 只派发了一个评估 task(第二个被闸挡)
    _run(_drain(loop))
    assert arb_action.calls == 1                       # 只 fire 一次
    # #260:`_RecordingAction` 不提交任何订单 → 所有权未交出 → 闸必须归还。
    # 旧断言是 `is True`(fire 即持有),那正是泄漏本身:action 空转也永久占闸,该 pair 再不被评估。
    assert gate.is_in_flight("match_X") is False


# ── eval.16(§6.10 §7):不同 pair 不互相阻塞 ──
def test_different_pairs_not_blocked():
    from src.arbitrage.common.pair_inflight import PairInFlightGate

    gate = PairInFlightGate()
    actor, router, pair_reg, strat_reg, loop, _ = _harness(pair_inflight=gate)
    a1, a2 = _RecordingAction("p1"), _RecordingAction("p2")
    strat_reg.register_pair("P1", _strategy(True, False, arb_action=a1))
    strat_reg.register_pair("P2", _strategy(True, False, arb_action=a2))

    router.on_data(_mp("P1", confidence=1.0))
    router.on_data(_mp("P2", confidence=1.0))
    assert len(loop.tasks) == 2                        # 不同 pair 各派发
    _run(_drain(loop))
    assert a1.calls == 1 and a2.calls == 1


def test_running_loop_task_dispatch_uses_current_loop():
    """已注册 NT executor 时,当前 loop 内的回调直接在注册 loop 创建 task。"""
    async def scenario():
        actor, router, pair_reg, strat_reg, loop, _ = _harness(log_evaluations=True)
        executor = ThreadPoolExecutor(max_workers=1)
        actor.register_executor(asyncio.get_running_loop(), executor)
        action = _RecordingAction("arb")
        strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))

        try:
            router.on_data(_mp(confidence=1.0))
            for _ in range(5):
                await asyncio.sleep(0)
        finally:
            executor.shutdown(wait=True)

        assert loop.tasks == []
        assert action.calls == 1

    _run(scenario())


def test_registered_executor_loop_used_without_running_loop():
    """NT msgbus 同步回调无 running loop 时,仍投递到 register_executor 注入的 loop。"""
    actor, router, pair_reg, strat_reg, fallback_loop, _ = _harness(log_evaluations=True)
    action = _RecordingAction("arb")
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))

    nt_loop = asyncio.new_event_loop()
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        actor.register_executor(nt_loop, executor)
        router.on_data(_mp(confidence=1.0))
        for _ in range(5):
            nt_loop.run_until_complete(asyncio.sleep(0))

        assert fallback_loop.tasks == []
        assert action.calls == 1
    finally:
        executor.shutdown(wait=True)
        nt_loop.close()


# ── eval.17 已删除(#108):strategy⊥健康检查互斥(`_hc_running` + `health_check.*`)退役 ——
# 执行页 reload 已迁 NT reconciliation,competition 页 reload 在另一张页、OE 下单 page.evaluate
# 与焦点无关,不冲突。详见 synchronization §8.6 / refactor #108。


# ── PMSPORTS phase 状态消费与生命周期回收───────────────────────────────
def _sports_update(game_id=888, *, ts=1, live=True, ended=False, score="1-0"):
    from nautilus_trader.adapters.polymarket.sports import SportsGameUpdate

    return SportsGameUpdate(
        ts_event=ts, ts_init=ts, game_id=game_id, league="x", home_team="A", away_team="B",
        status="InProgress", score=score, period="Q1", elapsed="", live=live, ended=ended,
        finished_ts="",
    )


def _store_sports_update(actor, update):
    actor._get_sports_store().put(update)
    phase = PHASE_POST if update.ended else PHASE_IN_PLAY if update.live else PHASE_PRE
    actor._get_phase_store().advance(
        update.game_id,
        phase,
        source="PMSPORTS",
        ts_event=update.ts_event,
    )


def _publish_sports_score(actor, update):
    from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
    from nautilus_trader.adapters.polymarket.sports import sports_data_type

    actor.msgbus.publish(
        topic=f"data.{sports_data_type(update.game_id, SPORTS_CHANNEL_SCORE).topic}",
        msg=update,
    )


def test_sports_score_update_triggers_each_registered_pair_once():
    """strategy-4.sports.2:比分变化按 game 扇出同场全部 pair。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    a1, a2 = _RecordingAction("m1"), _RecordingAction("m2")
    strat_reg.register_pair("m1", _strategy(True, False, arb_action=a1))
    strat_reg.register_pair("m2", _strategy(True, False, arb_action=a2))
    pair_reg.register("m1", ["H1.PM", "H2.OE"], game_id=888)
    pair_reg.register("m2", ["A1.PM", "A2.OE"], game_id=888)

    router.on_data(_sports_update(888))
    _run(_drain(loop))

    assert a1.calls == 1 and a2.calls == 1


def test_sports_score_update_evaluates_both_trees():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    arb_action = _RecordingAction("arb")
    comp_action = _RecordingAction("comp")
    strat_reg.register_pair(
        "m1",
        _strategy(True, True, arb_action=arb_action, comp_action=comp_action),
    )
    pair_reg.register("m1", ["H1.PM"], game_id=888)

    router.on_data(_sports_update(888))
    _run(_drain(loop))

    assert arb_action.calls == 1
    assert comp_action.calls == 1


def test_sports_update_unregistered_game_is_noop():
    """strategy-4.sports.3:Store 有状态但 PairRegistry 无 pair → 不创建评估 task,不报错。"""
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    router.on_data(_sports_update(999))
    assert loop.tasks == []


def test_sports_score_update_bypasses_pair_inflight_gate():
    """score 不被 OBD 的 pair-in-flight 门丢弃，也不释放 OBD 持有的闸。"""
    from src.arbitrage.common.pair_inflight import PairInFlightGate

    gate = PairInFlightGate()
    actor, router, pair_reg, strat_reg, loop, _ = _harness(pair_inflight=gate)
    a1 = _RecordingAction("m1")
    strat_reg.register_pair("m1", _strategy(True, False, arb_action=a1))
    pair_reg.register("m1", ["H1.PM"], game_id=888)

    assert gate.try_enter("m1")            # m1 已在飞
    router.on_data(_sports_update(888))
    _run(_drain(loop))

    assert a1.calls == 1
    assert gate.is_in_flight("m1") is True


def test_matched_pair_subscribes_only_score_channel():
    """strategy-4.sports.1:只消费合并了 score/phase 变化的 score 通道。"""
    from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_PHASE
    from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
    from nautilus_trader.adapters.polymarket.sports import sports_data_type

    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    action = _RecordingAction("m1")
    strat_reg.register_pair("m1", _strategy(True, False, arb_action=action))
    pair_reg.register("m1", ["H1.PM"], game_id=888)   # matching 注册先于 MatchedPair 发布

    router.start()   # FSM → RUNNING(handle_data 门槛)+ on_start
    router.on_data(_mp("m1", tradable_instrument_ids=["H1.PM"]))   # → 订 game 888(自身也评估一次)
    assert 888 in router._sports_subscribed
    _run(_drain(loop))
    calls_after_mp = action.calls

    actor.msgbus.publish(topic=f"data.{sports_data_type(888, SPORTS_CHANNEL_PHASE).topic}", msg=_sports_update(888))
    _run(_drain(loop))  # 未订 phase，不触发
    actor.msgbus.publish(
        topic=f"data.{sports_data_type(888, SPORTS_CHANNEL_SCORE).topic}",
        msg=_sports_update(888),
    )
    _run(_drain(loop))

    assert action.calls == calls_after_mp + 1


def test_confirmed_eviction_releases_sports_and_obd_subscriptions(monkeypatch):
    """strategy-4.sports.6:ended 分发完毕后释放本场全部订阅(sports + 各腿 OBD)→
    与 matching 侧退订汇合归零,触发 NT 收尾 + 内存回收。"""
    from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
    from nautilus_trader.adapters.polymarket.sports import sports_data_type

    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    a1 = _RecordingAction("m1")
    strat_reg.register_pair("m1", _strategy(True, False, arb_action=a1))
    mp = _market_pair(actor)
    mp.pair_id = "m1"
    pair_reg.register("m1", mp.tradable_instrument_ids, game_id=888)
    monkeypatch.setattr("src.arbitrage.strategy.router.subscribe_market_book", lambda *a, **k: None)
    monkeypatch.setattr("src.arbitrage.strategy.router.unsubscribe_market_book", lambda *a, **k: None)

    router.start()
    router.on_data(mp)
    _run(_drain(loop))
    assert 888 in router._sports_subscribed
    assert router._pair_market_obd["m1"] == {
        ("POLYMARKET", "0xcond"), ("ORBITEXCH", "1-123"),
    }
    assert set(router._market_obd_subscribed) == router._pair_market_obd["m1"]
    score_topic = f"data.{sports_data_type(888, SPORTS_CHANNEL_SCORE).topic}"
    assert sorted(sub.priority for sub in actor.msgbus.subscriptions(score_topic)) == [0, 5]
    calls_before_ended = a1.calls

    _publish_sports_score(actor, _sports_update(888, live=False, ended=True))
    _run(_drain(loop))

    assert a1.calls == calls_before_ended
    assert 888 in router._sports_subscribed
    pair_reg.unregister_pair("m1")
    router.on_data(PairEvicted(ts_event=1, ts_init=1, pair_id="m1"))
    assert 888 not in router._sports_subscribed
    assert "m1" not in router._pair_market_obd
    assert router._market_obd_subscribed == {}
    assert actor.msgbus.subscriptions(score_topic) == []


# ── PairPriceStore:PM 初始/开赛价格快照──────────────────────────────
def _wire_pair_price_books(router, pair_reg, *, yes_ask: float, no_ask: float, game_id=888):
    from tests.arbitrage.matching.test_actor import _add_order_book
    from tests.arbitrage.matching.test_actor import _pm

    yes = _pm("EPL", "Arsenal", "Chelsea", "home", f"price-y-{game_id}", claim="yes")
    no = _pm("EPL", "Arsenal", "Chelsea", "home", f"price-n-{game_id}", claim="no")
    router.cache.add_instrument(yes)
    router.cache.add_instrument(no)
    _add_order_book(router.cache, yes.id, yes_ask)
    _add_order_book(router.cache, no.id, no_ask)
    pair_reg.register("match_X", [str(yes.id), str(no.id)], game_id=game_id)
    router.on_data(_mp(
        "match_X",
        outcomes=["yes", "no"],
        tradable_instrument_ids=[str(yes.id), str(no.id)],
        venue_instrument_ids={"POLYMARKET": [str(yes.id), str(no.id)]},
    ))
    return yes, no


def test_first_price_captures_when_sports_state_confirmed_pre():
    # 明确 PRE 时采集赛前首价。
    actor, router, pair_reg, _, loop, _ = _harness()
    yes, _ = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))  # PRE

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    state = router._get_pair_price_store().get("match_X")
    assert state.first_price == {"yes": 0.44, "no": 0.56}
    assert state.start_price == {}


def test_first_price_does_not_capture_when_sports_state_unknown():
    # 无 phase 记录是 UNKNOWN，不得反推为赛前。
    actor, router, pair_reg, _, loop, _ = _harness()
    yes, _ = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    # 不 put 任何 sports 状态 → sports_store.get(888) 返 None

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").first_price == {}


def test_first_price_rejects_dirty_sum_and_non_pm_obd():
    actor, router, pair_reg, _, loop, _ = _harness()
    _, _wire_no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.7)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))  # PRE:让流程走到 sum 校验

    router.on_order_book_deltas(_obd("A.ORBITEXCH"))
    router.on_order_book_deltas(_obd(str(_wire_no.id)))
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").first_price == {}


@pytest.mark.parametrize(("yes_ask", "no_ask"), [(0.48, 0.50), (0.51, 0.51)])
def test_first_price_accepts_clean_sum_boundaries(yes_ask, no_ask):
    actor, router, pair_reg, _, loop, _ = _harness()
    yes, _ = _wire_pair_price_books(router, pair_reg, yes_ask=yes_ask, no_ask=no_ask)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").first_price == {
        "yes": yes_ask,
        "no": no_ask,
    }


@pytest.mark.parametrize(("yes_ask", "no_ask"), [(0.479, 0.50), (0.511, 0.51)])
def test_first_price_rejects_sum_outside_clean_boundaries(yes_ask, no_ask):
    actor, router, pair_reg, _, loop, _ = _harness()
    yes, _ = _wire_pair_price_books(router, pair_reg, yes_ask=yes_ask, no_ask=no_ask)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").first_price == {}


def test_first_price_is_not_captured_after_game_is_live():
    actor, router, pair_reg, _, loop, _ = _harness()
    yes, _ = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=True, ended=False))

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").first_price == {}


def test_extreme_prices_update_without_first_price_and_require_clean_sum():
    from tests.arbitrage.matching.test_actor import _add_order_book

    actor, router, pair_reg, _, loop, _ = _harness()
    yes, no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=True, ended=False))

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))
    state = router._get_pair_price_store().get("match_X")
    assert state.first_price == {}
    assert state.up_price == {"yes": 0.44, "no": 0.56}
    assert state.down_price == {"yes": 0.44, "no": 0.56}

    _add_order_book(actor.cache, yes.id, 0.7)
    _add_order_book(actor.cache, no.id, 0.3)
    router.on_order_book_deltas(_obd(str(no.id)))
    _run(_drain(loop))
    state = router._get_pair_price_store().get("match_X")
    assert state.up_price == {"yes": 0.7, "no": 0.56}
    assert state.down_price == {"yes": 0.44, "no": 0.3}

    _add_order_book(actor.cache, yes.id, 0.48)
    _add_order_book(actor.cache, no.id, 0.49)
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))
    state = router._get_pair_price_store().get("match_X")
    assert state.up_price == {"yes": 0.7, "no": 0.56}
    assert state.down_price == {"yes": 0.44, "no": 0.3}

    _add_order_book(actor.cache, yes.id, 0.9)
    _add_order_book(actor.cache, no.id, 0.9)
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))
    state = router._get_pair_price_store().get("match_X")
    assert state.up_price == {"yes": 0.7, "no": 0.56}
    assert state.down_price == {"yes": 0.44, "no": 0.3}


def test_start_price_not_captured_without_witnessed_first_price():
    # late-join 护栏:没采到 first_price → 收到 live phase 也不采 start_price,保持为空。
    # 本用例不发送明确 PRE 状态，因此没有见证 first_price。
    actor, router, pair_reg, _, loop, _ = _harness()
    router.start()
    _wire_pair_price_books(router, pair_reg, yes_ask=0.48, no_ask=0.50)

    update = _sports_update(888, live=True, ended=False)
    _store_sports_update(actor, update)
    _publish_sports_score(actor, update)
    _run(_drain(loop))

    state = router._get_pair_price_store().get("match_X")
    assert state.first_price == {}
    assert state.start_price == {}


def test_start_price_retries_after_dirty_live_snapshot_until_clean_obd():
    # 明确 PRE 时采 first_price；首个 live 快照不干净时保持为空，后续 PM OBD
    # 带来 [0.98,1.02] 内完整向量后再首次写入。
    from tests.arbitrage.matching.test_actor import _add_order_book

    actor, router, pair_reg, _, loop, _ = _harness()
    router.start()
    yes, no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").first_price == {"yes": 0.44, "no": 0.56}

    _add_order_book(actor.cache, yes.id, 0.8)
    _add_order_book(actor.cache, no.id, 0.7)
    update = _sports_update(888, live=True, ended=False)
    _store_sports_update(actor, update)
    _publish_sports_score(actor, update)
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == {}

    _add_order_book(actor.cache, yes.id, 0.48)
    _add_order_book(actor.cache, no.id, 0.50)
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    state = router._get_pair_price_store().get("match_X")
    assert state.start_price == {"yes": 0.48, "no": 0.50}


@pytest.mark.parametrize(("yes_ask", "no_ask"), [(0.48, 0.50), (0.51, 0.51)])
def test_start_price_accepts_clean_sum_boundaries(yes_ask, no_ask):
    actor, router, pair_reg, _, loop, _ = _harness()
    router.start()
    yes, no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    from tests.arbitrage.matching.test_actor import _add_order_book

    _add_order_book(actor.cache, yes.id, yes_ask)
    _add_order_book(actor.cache, no.id, no_ask)
    update = _sports_update(888, live=True, ended=False)
    _store_sports_update(actor, update)
    _publish_sports_score(actor, update)
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").start_price == {
        "yes": yes_ask,
        "no": no_ask,
    }


@pytest.mark.parametrize("has_first_price", [True, False])
def test_nonzero_current_set_draw_updates_start_price_only_on_score_event(has_first_price):
    from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
    from nautilus_trader.adapters.polymarket.sports import sports_data_type
    from tests.arbitrage.matching.test_actor import _add_order_book

    actor, router, pair_reg, _, loop, _ = _harness()
    router.start()
    yes, no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    if has_first_price:
        _store_sports_update(actor, _sports_update(888, live=False, ended=False))
        router.on_order_book_deltas(_obd(str(yes.id)))
        _run(_drain(loop))

    _add_order_book(actor.cache, yes.id, 0.48)
    _add_order_book(actor.cache, no.id, 0.50)
    initial_start = {"yes": 0.48, "no": 0.50} if has_first_price else {}
    live = _sports_update(888, live=True, ended=False, score="0-0")
    _store_sports_update(actor, live)
    _publish_sports_score(actor, live)
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == initial_start

    _add_order_book(actor.cache, yes.id, 0.55)
    _add_order_book(actor.cache, no.id, 0.45)
    zero_draw = _sports_update(888, ts=2, live=True, ended=False, score="0-0")
    _store_sports_update(actor, zero_draw)
    _publish_sports_score(actor, zero_draw)
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == initial_start

    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == initial_start

    leading = _sports_update(888, ts=3, live=True, ended=False, score="1-0")
    _store_sports_update(actor, leading)
    _publish_sports_score(actor, leading)
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == initial_start

    draw = _sports_update(888, ts=4, live=True, ended=False, score="1-1")
    _store_sports_update(actor, draw)
    observed_start_prices = []
    price_store = router._get_pair_price_store()

    def observe_after_preprocessing(_update):
        observed_start_prices.append(price_store.get("match_X").start_price)

    score_topic = f"data.{sports_data_type(888, SPORTS_CHANNEL_SCORE).topic}"
    actor.msgbus.subscribe(score_topic, observe_after_preprocessing, priority=1)
    _publish_sports_score(actor, draw)
    _run(_drain(loop))
    assert observed_start_prices == [{"yes": 0.55, "no": 0.45}]
    assert router._get_pair_price_store().get("match_X").start_price == {
        "yes": 0.55,
        "no": 0.45,
    }

    _add_order_book(actor.cache, yes.id, 0.60)
    _add_order_book(actor.cache, no.id, 0.40)
    same_score_phase_update = _sports_update(
        888,
        ts=5,
        live=True,
        ended=False,
        score="1-1",
    )
    _store_sports_update(actor, same_score_phase_update)
    _publish_sports_score(actor, same_score_phase_update)
    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X").start_price == {
        "yes": 0.55,
        "no": 0.45,
    }


def test_nonzero_draw_does_not_update_start_price_from_dirty_pm_vector():
    from tests.arbitrage.matching.test_actor import _add_order_book

    actor, router, pair_reg, _, loop, _ = _harness()
    router.start()
    yes, no = _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    _store_sports_update(actor, _sports_update(888, live=False, ended=False))
    router.on_order_book_deltas(_obd(str(yes.id)))
    _run(_drain(loop))

    _add_order_book(actor.cache, yes.id, 0.48)
    _add_order_book(actor.cache, no.id, 0.50)
    live = _sports_update(888, live=True, ended=False, score="0-0")
    _store_sports_update(actor, live)
    _publish_sports_score(actor, live)
    _run(_drain(loop))

    _add_order_book(actor.cache, yes.id, 0.70)
    _add_order_book(actor.cache, no.id, 0.60)
    draw = _sports_update(888, ts=2, live=True, ended=False, score="2-2")
    _store_sports_update(actor, draw)
    _publish_sports_score(actor, draw)
    _run(_drain(loop))

    assert router._get_pair_price_store().get("match_X").start_price == {
        "yes": 0.48,
        "no": 0.50,
    }


def test_eviction_deletes_pair_prices_after_last_evaluation_finishes():
    actor, router, pair_reg, strat_reg, loop, _ = _harness()
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=_RecordingAction("m1")))
    _wire_pair_price_books(router, pair_reg, yes_ask=0.44, no_ask=0.56)
    from src.arbitrage.strategy.consecutive_triggers import TriggerObservation

    actor._consecutive_trigger_store.append(
        "match_X",
        "pre_rebate",
        TriggerObservation(1, "MarketOrderBookDeltas", "1-0", ((1, 0, None, None),), "yes", (), (), ()),
    )
    # MatchedPair 已创建一轮评估但尚未执行；ended 自身不新建评估，只把清理延后到既有 task 完成。
    assert router._get_pair_price_store().get("match_X") is not None
    assert actor._consecutive_trigger_store.history("match_X", "pre_rebate")

    router.on_data(_sports_update(888, live=False, ended=True))
    assert router._get_pair_price_store().get("match_X") is not None
    pair_reg.unregister_pair("match_X")
    router.on_data(PairEvicted(ts_event=1, ts_init=1, pair_id="match_X"))
    assert router._get_pair_price_store().get("match_X") is not None

    _run(_drain(loop))
    assert router._get_pair_price_store().get("match_X") is None
    assert actor._consecutive_trigger_store.history("match_X", "pre_rebate") == ()
    assert 888 not in router._price_pairs_by_game


def test_pair_evicted_deletes_in_game_position_override():
    actor, router, _, _, _, _ = _harness()
    actor._in_game_position_store.set_min_tp_set("match_X", 4)
    actor._in_game_position_store.set_min_sl_set("match_X", 2)

    router.on_data(PairEvicted(
        ts_event=1,
        ts_init=1,
        pair_id="match_X",
        reason="test",
    ))

    assert actor._in_game_position_store.min_tp_set("match_X") is None
    assert actor._in_game_position_store.min_sl_set("match_X") is None

# ── #260:pair 闸的唯一出口 = `_on_eval_done`(加锁/释放同层对称)──────
class _RaisingAction(Action):
    async def execute(self, ctx):
        raise RuntimeError("action boom")


def _gate_harness(action):
    from src.arbitrage.common.pair_inflight import PairInFlightGate

    gate = PairInFlightGate()
    actor, router, pair_reg, strat_reg, loop, _ = _harness(pair_inflight=gate)
    strat_reg.register_pair("match_X", _strategy(True, False, arb_action=action))
    return gate, router, loop


def test_gate_released_even_when_actions_submit():
    """#261:闸只保证"同 pair 不并发评估" → 评估结束**无条件**释放,有没有下单都一样。

    旧行为("已 fire 则持有,交执行释放")需要一个跨组件交接判据,而判据会漏 —— 那正是
    #260 泄漏的根源。全局 ≤1 执行改由 barrier 用派生态保证,见 `test_engine_barrier.py`。
    """
    gate, router, loop = _gate_harness(_RecordingAction("arb"))

    router.on_data(_mp(confidence=1.0))
    _run(_drain(loop))

    assert gate.is_in_flight("match_X") is False


def test_gate_released_when_actions_submit_nothing():
    """action 跑了但零提交(上游清空 legs / 内部 abort)→ 闸必须归还。

    #105 ② 的出口枚举缺这一条:既未 fire-abort(finally 不释放),又无 SubmitOrder 到 Risk
    (barrier 不触发)、无 session(exec_finished 不触发)→ 旧代码下该 pair 永久失效。
    """
    gate, router, loop = _gate_harness(_RecordingAction("arb"))

    router.on_data(_mp(confidence=1.0))
    _run(_drain(loop))

    assert gate.is_in_flight("match_X") is False


def test_gate_released_when_action_raises():
    """action 链中途抛异常 → task 以 exception 完成 → 闸归还(不是永久占用)。

    注:`_on_eval_done` 里那条 `Strategy evaluate failed` 日志本测试**不断言** —— NT `Logger`
    是只读 Cython 属性、`init_logging` 每进程只能调一次,拦不住;该日志靠代码审查保证。
    这里断言的是可观测的闸行为。
    """
    gate, router, loop = _gate_harness(_RaisingAction())

    router.on_data(_mp(confidence=1.0))
    raised = _run(_drain(loop, expect_exception=True))

    assert [type(e).__name__ for e in raised] == ["RuntimeError"]
    assert gate.is_in_flight("match_X") is False


def test_gate_released_when_task_scheduling_fails():
    """`_create_task` 抛(如非 loop 线程调 create_task)→ 协程从未排程,闸安全归还且异常上抛。"""
    import pytest

    gate, router, loop = _gate_harness(_RecordingAction("arb"))
    loop.create_task = MagicMock(side_effect=RuntimeError("Non-thread-safe operation"))

    with pytest.raises(RuntimeError, match="Non-thread-safe"):
        router.on_data(_mp(confidence=1.0))

    assert gate.is_in_flight("match_X") is False


def test_released_gate_allows_reevaluation():
    """零提交释放后,同 pair 下一轮能再次被评估(不是永久失效)。"""
    action = _RecordingAction("arb")
    gate, router, loop = _gate_harness(action)

    router.on_data(_mp(confidence=1.0))
    _run(_drain(loop))
    router.on_data(_mp(confidence=1.0))
    _run(_drain(loop))

    assert action.calls == 2
    assert gate.is_in_flight("match_X") is False


# ── 两树计划统一分发:补偿优先 ──────────────────────────────────────

def test_both_plans_select_compensation_without_inheriting_arb_spread():
    actor, router, _, strat_reg, loop, _ = _harness()
    submitted = []

    async def fake_submitter(spec):
        submitted.append(spec)

    actor._make_submitter = lambda *args: fake_submitter
    legs = [{
        "instrument_id": "H.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "role": "yes",
        "price": 0.5,
        "qty": 8.0,
    }]
    arb_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck(legs)),
        actions=[PlaceBetsAction(spread=0.05)],
    )
    comp_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck(legs)),
        actions=[PlaceBetsAction(intent="recovery")],
    )
    strat_reg.register_pair(
        "match_X",
        Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree),
    )

    router.on_data(_mp())
    _run(_drain(loop))

    assert len(submitted) == 1
    assert submitted[0]["intent"] == "recovery"
    assert submitted[0]["price"] == 0.5


def test_spread_cancel_recovery_completes_comp_tree_then_wins_dispatch():
    actor, router, _, strat_reg, loop, _ = _harness()
    submitted = []
    canceled = []

    async def fake_submitter(spec):
        submitted.append(spec)

    actor._make_submitter = lambda *args: fake_submitter
    actor._make_pair_order_canceler = lambda: (
        lambda pair_id, **kwargs: canceled.append(pair_id) or 2
    )
    arb_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck([{
            "instrument_id": "H.POLYMARKET",
            "venue": "POLYMARKET",
            "price": 0.5,
            "qty": 8.0,
        }])),
        actions=[PlaceBetsAction(spread=0.05)],
    )
    comp_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetCancelRequestCheck()),
        actions=[PlaceBetsAction(intent="recovery")],
    )
    strat_reg.register_pair(
        "match_X",
        Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree),
    )

    router.on_data(_mp())
    _run(_drain(loop))

    assert submitted == []
    assert canceled == ["match_X"]


def test_comp_hit_without_plan_falls_back_to_arb_plan():
    actor, router, _, strat_reg, loop, _ = _harness()
    submitted = []

    async def fake_submitter(spec):
        submitted.append(spec)

    actor._make_submitter = lambda *args: fake_submitter
    arb_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_SetScratchLegsCheck([{
            "instrument_id": "H.POLYMARKET",
            "venue": "POLYMARKET",
            "price": 0.5,
            "qty": 8.0,
        }])),
        actions=[PlaceBetsAction()],
    )
    comp_tree = Condition(
        self_hits=_ConstantQuery(True),
        checktion=AndCheckExpr(_StubCheck(True)),
        actions=[_RecordingAction("comp")],
    )
    strat_reg.register_pair(
        "match_X",
        Strategy(scope_key="pair:match_X", arbitrage_tree=arb_tree, compensation_tree=comp_tree),
    )

    router.on_data(_mp())
    _run(_drain(loop))

    assert len(submitted) == 1
    assert submitted[0]["intent"] == "arbitrage"


@pytest.mark.parametrize("filled", [False, True])
def test_dynamic_binding_routes_native_instances_and_preserves_exposure_owner(monkeypatch, filled):
    from nautilus_trader.test_kit.stubs.events import TestEventStubs

    from src.arbitrage.matching.events import TOPIC_MATCH_OUTCOME
    from src.arbitrage.matching.events import MatchOutcome
    from src.arbitrage.strategy import registry as registry_module
    from src.arbitrage.strategy.registry import BindingDecision
    from tests.arbitrage.risk._factories import oe_instrument

    first, router, pairs, registry, loop, _ = _harness()
    instrument = oe_instrument("ATP-native-routing", "home")
    first.cache.add_instrument(instrument)
    seen = []

    class PlaceOnce(Action):
        async def execute(self, ctx):
            seen.append(("old", ctx.pair_id))
            if ctx.event_name == "MatchedPair":
                ctx.scratch["execution_plan"] = ExecutionPlan.submit(
                    ctx.pair_id,
                    [PreparedOrder(
                        spec={
                            "instrument_id": str(instrument.id), "side": "BUY",
                            "qty": 7.0, "price": 2.0, "post_only": True,
                        },
                        venue="ORBITEXCH",
                        role="yes",
                    )],
                )

    class RecordSecond(Action):
        async def execute(self, ctx):
            seen.append(("new", ctx.pair_id))

    old = _strategy(True, False, arb_action=PlaceOnce())
    new = _strategy(True, False, arb_action=RecordSecond())
    old.metadata["id"], new.metadata["id"] = "old", "new"
    registry.add_definition(old)
    registry.add_definition(new)
    registry.register_sport("Tennis", old)

    decisions = []

    def decide(outcome, strategy_id, data, params):
        decisions.append((outcome.winner, data["runs"]))
        return "new", {"runs": data["runs"] + 1}

    monkeypatch.setitem(
        registry_module._DECISIONS, "test_switch",
        BindingDecision(lambda params, ids: {"runs": 0}, decide),
    )
    registry.configure_decision("sport:Tennis", "old", {"type": "test_switch"})
    first._definition = old
    router.add_evaluator("old", first)
    second = StrategyEvaluator(
        StrategyEvaluatorConfig(order_id_tag="002"),
        _RuntimeDeps(pairs, registry, object(), lambda _: False, loop, router, definition=new),
    )
    second.register(
        trader_id=TraderId("T-000"), portfolio=first.portfolio, cache=first.cache,
        msgbus=first.msgbus, clock=first.clock,
    )
    second.start()
    router.add_evaluator("new", second)
    router.start()

    commands = []
    first.msgbus.register(endpoint="RiskEngine.execute", handler=commands.append)
    pairs.register("active", [instrument.id], game_id=888)
    pairs.register("untouched", [], game_id=999)
    matched = _mp("active", tradable_instrument_ids=[str(instrument.id)])
    matched.sport, matched.competition = "Tennis", "ATP"
    router.on_data(matched)
    _run(_drain(loop))
    assert len(commands) == 1
    order = commands[0].order
    assert order.strategy_id == first.id
    assert order.is_post_only
    assert order.quantity.as_double() == 7.0
    assert order.price.as_double() == 2.0

    def publish_order(event):
        order.apply(event)
        first.cache.update_order(order)
        first.msgbus.publish(topic=f"events.order.{first.id}", msg=event)

    publish_order(TestEventStubs.order_accepted(order))
    first.msgbus.publish(
        topic=TOPIC_MATCH_OUTCOME,
        msg=MatchOutcome(777, "away", "FLASHSCORE", 1, (
            ("other1", "ATP", "Tennis"), ("other2", "ATP", "Tennis"),
        )),
    )
    assert decisions == [("away", 0)]
    router._dispatch_eval("active", "Tennis", "ATP", event_name="SportsGameUpdate")
    router._dispatch_eval("untouched", "Tennis", "ATP", event_name="SportsGameUpdate")
    _run(_drain(loop))
    assert seen == [("old", "active"), ("old", "active"), ("new", "untouched")]

    if filled:
        publish_order(TestEventStubs.order_filled(order, instrument))
    else:
        publish_order(TestEventStubs.order_canceled(order))
    router._dispatch_eval("active", "Tennis", "ATP", event_name="SportsGameUpdate")
    _run(_drain(loop))
    assert seen[-1] == ("old" if filled else "new", "active")
    assert len(commands) == 1


def test_first_frame_signal_routes_after_paper_and_locks_selected_strategy():
    from decimal import Decimal

    from src.arbitrage.matching.events import MatchOutcome
    from src.arbitrage.strategy import match_decisions

    actor, router, pairs, registry, loop, _ = _harness()
    scope = "sport:Tennis"
    visited = []

    class Record(Action):
        async def execute(self, ctx):
            visited.append(ctx.pair_id)

    idle = _strategy(False, False)
    chosen = _strategy(True, False, arb_action=Record())
    for sid, definition in (("idle", idle), ("chosen", chosen)):
        definition.metadata["id"] = sid
        registry.add_definition(definition)
        router.add_evaluator(sid, actor)
    registry.register_sport("Tennis", idle)
    registry.configure_decision(scope, "idle", {
        "type": match_decisions.SIGNAL, "params": {"strategy_ids": ["idle", "chosen"]},
    }, pacify=True)

    market = match_decisions.market_features(None, {}, {}, None)
    signal = (1., 0., 0., 0., 0., 0., 0.)
    signals = {"idle": match_decisions.EMPTY_SIGNAL, "chosen": signal}
    registry.select_match(scope, 1, "Tennis|X|Y", market, signals)
    registry.apply_result(
        MatchOutcome(1, "home", "FLASHSCORE", 1, (("Tennis|X|Y", "ATP", "Tennis"),)),
        pytest.fail, paper_snapshot={scope: {
            "idle": SimpleNamespace(match_profit=Decimal(0)),
            "chosen": SimpleNamespace(match_profit=Decimal(2)),
        }},
    )
    pair = "Tennis|A|B"
    pairs.register(pair, [], game_id=2)
    router.start()
    router._get_phase_store().advance(2, PHASE_IN_PLAY, source="PMSPORTS", ts_event=2)
    paper = SimpleNamespace(config=SimpleNamespace(runtime_prior=False), active={}, evaluate=MagicMock(return_value=True))
    router.paper = paper
    actor._definition = chosen
    router._dispatch_eval(pair, "Tennis", "ATP", event_name="MarketOrderBookDeltas")
    router._dispatch_eval(pair, "Tennis", "ATP", event_name="MarketOrderBookDeltas")
    assert paper.evaluate.call_count == 1
    assert not loop.tasks
    paper.evaluate.call_args.kwargs["on_signals"](signals)
    assert router._game_selections[2].pacified_strategies[scope] == "chosen"
    _run(_drain(loop))
    assert visited == [pair]
    router._dispatch_eval(pair, "Tennis", "ATP", event_name="MarketOrderBookDeltas")
    assert paper.evaluate.call_args.args[0].strategy is chosen
    assert "on_signals" not in paper.evaluate.call_args.kwargs
    _run(_drain(loop))
