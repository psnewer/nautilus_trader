"""验证并跑账户、同场换源与独立结算。"""

import asyncio
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nautilus_trader.model.enums import AggressorSide
from nautilus_trader.model.enums import OrderSide
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.config.schema import PaperExecutionConfig
from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.paper.parallel import ParallelPaper
from src.arbitrage.risk.config import ArbRiskParams
from src.arbitrage.strategy import registry as registry_module
from src.arbitrage.strategy.bool_expr import AndExpr
from src.arbitrage.strategy.bool_expr import OrExpr
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import Condition
from src.arbitrage.strategy.execution_plan import ExecutionPlan
from src.arbitrage.strategy.execution_plan import PreparedOrder
from src.arbitrage.strategy.registry import BindingDecision
from src.arbitrage.strategy.registry import Strategy
from src.arbitrage.strategy.registry import StrategyRegistry
from src.arbitrage.strategy.router import EvaluationRequest
from tests.arbitrage.risk._factories import pm_instrument


class _BuyOnce(Action):
    def __init__(self, token, *, resting=False, flatten=False):
        self.token = token
        self.resting = resting
        self.flatten = flatten

    async def execute(self, ctx):
        if ctx.event_name == "Flatten":
            if not self.flatten:
                return
            positions = ctx.cache.positions_open()
            if not positions:
                ctx.scratch["execution_plan"] = ExecutionPlan.cancel_pair(ctx.pair_id, "flatten")
                return
            position = positions[0]
            ctx.scratch["execution_plan"] = ExecutionPlan.submit(ctx.pair_id, [PreparedOrder(
                spec={
                    "instrument_id": self.token, "side": "SELL", "price": 0.3, "qty": position.quantity,
                    "position_id": position.id, "intent": "recovery",
                },
                venue="POLYMARKET",
                role="yes",
            )])
            return
        if ctx.cache.orders():
            return
        ctx.scratch["execution_plan"] = ExecutionPlan.submit(ctx.pair_id, [PreparedOrder(
            spec={"instrument_id": self.token, "side": "BUY", "price": 0.38 if self.resting else 0.5, "qty": 5},
            venue="POLYMARKET",
            role="yes",
        )])


@pytest.mark.parametrize(("competition_pm", "pre", "post", "start"), [
    ("atp", "atp_pre_rebate", "atp_post_rebate", "one_with_start"),
    ("itf_m", "itf_pre_rebate", "itf_post_rebate", "itf_with_start"),
])
@pytest.mark.parametrize("legacy_share", [False, True])
def test_stage_enjure_paper_tracks_independent_rounds_and_resets_on_return(
    competition_pm, pre, post, start, legacy_share,
):
    scope = f"competition_PM:{competition_pm}"
    registry = StrategyRegistry()
    for sid in (pre, post, start):
        definition = Strategy(scope, Condition(self_hits=AndExpr()),
                              Condition(self_hits=AndExpr()), metadata={"id": sid})
        registry.add_definition(definition)
        if sid == pre:
            registry.register_competition_pm(competition_pm, definition)
    params = {"strategy_ids": [pre, post, start]}
    if legacy_share:
        params["share"] = 100
    registry.configure_decision(scope, pre, {
        "type": "itf_enjure" if competition_pm == "itf_m" else "enjure",
        "params": params,
    }, arbitrage_share=5)
    paper = ParallelPaper(None, registry, None, SimpleNamespace(runtime_prior=False), None, {}, None)

    def settle(game, stage, profits):
        result = MatchOutcome(game, "home", "FLASHSCORE", game, (), stage)
        key, = registry.result_scopes(result, competitions_pm={competition_pm})
        records = paper._publish_result(
            result, {competition_pm},
            lambda event, pm, stats: registry.apply_result(
                event, pytest.fail, competitions_pm=pm, paper_snapshot=stats,
            ),
            dict(zip((pre, post, start), map(Decimal, profits), strict=True)),
            {key: (paper._rounds[key], {})},
        )
        return records[0]

    assert registry.get_for(
        "p", "ATP", "Tennis", competition_pm=competition_pm, tournament_stage="other",
    ).metadata["id"] == pre
    assert registry.get_for(
        "p", "ATP", "Tennis", competition_pm=competition_pm, tournament_stage="main_later",
    ).metadata["id"] == start
    first = settle(1, "main_first_two", (0, 11, 0))
    assert first["selected"] == start and not first["reset_round"]
    other_stage = "other" if competition_pm == "itf_m" else None
    assert settle(2, other_stage, (0, 200, 0))["selected"] == pre
    back = settle(3, "main_first_two", (0, -2, 11))
    assert back["selected"] == post and back["reset_round"]
    assert back["stats"][post]["since_switch_profit"] == 9
    assert settle(4, "main_first_two", (0, 1, 0))["round"] == 1

    if competition_pm == "itf_m":
        for stage in ("qualifying_first", "qualifying_later", None, "unknown"):
            route = {"competition_pm": competition_pm, "tournament_stage": stage}
            args = ("p", "Tennis", "Tennis")
            assert registry.get_for(*args, **route) is None
            assert registry.decision_scope(*args, **route) is None
            assert registry.paper_candidates(*args, **route) == ()
            assert registry.paper_bindings(*args, **route) == {}
            result = MatchOutcome(5, "home", "FLASHSCORE", 5, (), stage)
            assert registry.result_scopes(result, competitions_pm={competition_pm}) == ()
    else:
        assert settle(5, "qualifying_first", (6, 0, 0))["rule"] == "qualifying_wait"
        assert settle(6, "qualifying_first", (-8, 0, 0))["rule"] == "qualifying_take_loss"
        reset = settle(7, "qualifying_first", (8, 0, 0))
        assert reset["selected"] == pre and not reset["changed"] and reset["reset_round"]
        assert settle(8, "qualifying_later", (6, -1, 0))["selected"] == post
        assert settle(9, "qualifying_later", (0, 7, 0))["reset_round"]

    assert settle(10, "final", (-6, 6, -1))["selected"] == pre
    hold = settle(11, "final", (6, -2, 0))
    assert hold["selected"] == pre and hold["rule"] == "final_recovery"
    assert settle(12, "final", (1, 0, 0))["reset_round"]
    assert settle(13, "final", (0, 6, -1))["selected"] == start
    assert settle(14, "final", (0, -2, 0))["reset_round"]


@pytest.mark.parametrize(("runtime_prior", "resting"), [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("native_execution", [False, True])
def test_parallel_paper_fans_out_switches_source_and_settles(
    monkeypatch, caplog, runtime_prior, resting, native_execution,
):
    caplog.set_level(logging.INFO, logger="src.arbitrage.paper.parallel")
    instrument = pm_instrument("ATP", "home")
    instrument.info.update({"claim": "yes", "selection_role": "home"})
    instrument = type(instrument).from_dict({
        **type(instrument).to_dict(instrument), "taker_fee": "0.03",
    })
    registry = StrategyRegistry()
    monkeypatch.setitem(registry_module._DECISIONS, "parallel_test", BindingDecision(
        lambda params, ids: {},
        lambda result, active, data, params: ("b", data),
        lambda result, active, data, params, stats: ("b", data),
    ))
    for sid in ("a", "b"):
        strategy = Strategy(
            scope_key="sport:Tennis",
            arbitrage_tree=Condition(
                self_hits=AndExpr(),
                actions=[_BuyOnce(instrument.id, resting=resting and sid == "b", flatten=sid == "b")],
            ),
            compensation_tree=Condition(self_hits=AndExpr()),
            metadata={"id": sid},
        )
        registry.add_definition(strategy)
    definitions = registry.definitions()
    registry.register_sport("Tennis", definitions["a"])
    registry.configure_decision(
        "sport:Tennis", "a", {"type": "parallel_test", "params": {"strategy_ids": ["a", "b"]}},
        require_candidates=True,
    )
    pairs = PairRegistry()
    pairs.register("p", [instrument.id], game_id=123)
    cache = SimpleNamespace(
        instrument=lambda _: instrument,
        order_book=lambda _: SimpleNamespace(best_bid_price=lambda: 0.39, best_ask_price=lambda: 0.4),
        get=lambda _: None,
    )

    async def run():
        paper = ParallelPaper(
            SimpleNamespace(arbitrage_params=ArbitrageParams()), registry, pairs,
            PaperExecutionConfig(runtime_prior=runtime_prior, native_execution=native_execution),
            lambda: ArbRiskParams(), {}, asyncio.get_running_loop(),
        )
        paper.evaluate(EvaluationRequest("p", "MatchedPair", definitions["a"], "Tennis", "ATP"), cache, 1)
        await paper.tasks[123]
        assert set(paper.accounts) == ({"b"} if runtime_prior else {"a", "b"})
        event = SimpleNamespace(
            instrument_id=instrument.id, client_order_id="real-order", trade_id="real-trade",
            last_qty=5, last_px=0.45, order_side=OrderSide.BUY, commission=Decimal("0.05"),
        )
        paper.live_fill(definitions["a"], event, cache)
        paper.live_fill(definitions["a"], event, cache)
        paper.evaluate(EvaluationRequest("p", "SportsGameUpdate", definitions["b"], "Tennis", "ATP"), cache, 2)
        paper.live_fill(definitions["b"], event, cache)
        await paper.tasks[123]
        match = paper.accounts["b"].matches["p"]
        assert bool(match.orders_open()) == resting
        assert bool(match.positions) != resting
        assert ("p", "b") not in paper.live

        paper.evaluate(EvaluationRequest("p", "Flatten", definitions["b"], "Tennis", "ATP"), cache, 3)
        paper.live_fill(definitions["b"], event, cache)
        paper.live_fill(definitions["b"], SimpleNamespace(**{
            **vars(event), "trade_id": "after-clear",
        }), cache)
        await paper.tasks[123]
        assert not match.has_inventory
        if runtime_prior:
            assert paper.live[("p", "b")].fills == {("real-order", "after-clear")}

        snapshots = []

        def on_ready(outcome, competitions_pm, snapshot):
            snapshots.append(snapshot)
            return registry.apply_result(outcome, pytest.fail, paper_snapshot=snapshot)

        result = MatchOutcome(123, "home", "FLASHSCORE", 4, (("p", "ATP", "Tennis"),))
        paper.finish(result, on_ready=on_ready)
        paper.finish(result, on_ready=on_ready)
        paper.evict("p")
        await paper.tasks[123]
        assert len(snapshots) == 1
        stats = snapshots[0]["sport:Tennis"]["a"]
        assert stats.cumulative_profit == Decimal("5.664" if runtime_prior else "2.964")
        assert stats.since_switch_profit == stats.cumulative_profit
        assert stats.cumulative_wins == stats.since_switch_wins == 1
        assert registry.selection_snapshot()["sport:Tennis"] == "b"
        assert paper._rounds["sport:Tennis"] == 1
        exchange = paper.accounts["a"].exchange
        units = exchange.balance_units() if native_execution else exchange.store.balance_units()
        assert units == 10_002_964_000
        for account in paper.accounts.values():
            if native_execution:
                assert not account.exchange.strategy.cache.positions_open()
            else:
                assert not account.exchange.store.positions()
            assert not account.matches
            await account.exchange.stop()

    asyncio.run(run())
    results = {
        row["strategy_id"]: row
        for record in caplog.records
        if record.getMessage().startswith("Paper comparison result: ")
        for row in [json.loads(record.getMessage().removeprefix("Paper comparison result: "))]
    }
    assert results["a"]["paper_pnl"] == pytest.approx(2.964)
    assert results["a"]["live_pnl"] == pytest.approx(2.7 if runtime_prior else 0)
    assert results["a"]["total_pnl"] == pytest.approx(5.664 if runtime_prior else 2.964)
    paper_b = 0.0 if resting else -0.12169
    assert results["b"]["paper_pnl"] == pytest.approx(paper_b, abs=1e-5)
    assert results["b"]["live_pnl"] == pytest.approx(2.7 if runtime_prior else 0)


@pytest.mark.parametrize("runtime_prior", [True, False])
def test_paper_combines_pairs_and_keeps_old_round_until_flat(monkeypatch, runtime_prior):
    scopes = ("competition:ATP", "sport:Tennis")
    registry = StrategyRegistry()
    for sid in ("a", "b", "manager"):
        registry.add_definition(Strategy("", None, None, metadata={"id": sid}))
    definitions = registry.definitions()
    registry.register_sport("Tennis", definitions["a"])
    registry.register_competition("ATP", definitions["a"])
    monkeypatch.setitem(registry_module._DECISIONS, "round_test", BindingDecision(
        lambda params, ids: {},
        lambda result, active, data, params: (("b" if result.game_id == 1 and params["switch"] else active), data),
    ))
    for scope in scopes:
        registry.configure_decision(scope, "a", {
            "type": "round_test", "params": {"strategy_ids": ["a", "b"], "switch": scope == scopes[0]},
        }, switch_strategy="manager")

    async def run():
        paper = ParallelPaper(
            None, registry, PairRegistry(), PaperExecutionConfig(runtime_prior=runtime_prior),
            None, {}, asyncio.get_running_loop(),
        )
        bindings = registry.paper_bindings("p", "ATP", "Tennis")
        assert bindings == {scope: ("a", "b") for scope in scopes}
        pair_profits = {"first": Decimal("5"), "p": Decimal("-4"), "q": Decimal("2")}

        async def finish_pair(pair, winner, timestamp):
            return {"a": pair_profits[pair]}

        monkeypatch.setattr(paper, "_finish_pair", finish_pair)
        snapshots = []

        def on_ready(result, competitions_pm, snapshot):
            snapshots.append(snapshot)
            return registry.apply_result(result, pytest.fail, paper_snapshot=snapshot)

        def enter(game, *, occupied=False):
            paper._enter_rounds(game, {
                scope: (paper._rounds[scope], ids) for scope, ids in bindings.items()
            }, occupied)

        paper._game_pairs[2].update(("p", "q"))
        enter(1)
        enter(2)
        paper.finish(MatchOutcome(1, "home", "FLASHSCORE", 1, (("first", "ATP", "Tennis"),)), on_ready=on_ready)
        await paper.tasks[1]
        enter(2, occupied=True)
        assert paper._game_rounds[2][scopes[0]][0] == (0 if runtime_prior else 1)
        monkeypatch.setattr(paper, "_cash_flow", lambda pair, sid: Decimal("-3") if pair == "p" and sid == "a" else Decimal(0))
        enter(2)
        result = MatchOutcome(2, "home", "FLASHSCORE", 2, (("p", "ATP", "Tennis"), ("q", "ATP", "Tennis")))
        paper.finish(result, on_ready=on_ready)
        await paper.tasks[2]
        switched, unchanged = (snapshots[-1][scope]["a"] for scope in scopes)
        assert switched.cumulative_profit == unchanged.cumulative_profit == Decimal("3")
        assert switched.cumulative_wins == switched.cumulative_losses == 1
        assert switched.since_switch_profit == Decimal("1" if runtime_prior else "-2")
        assert (switched.since_switch_wins, switched.since_switch_losses) == (
            (1, 0) if runtime_prior else (0, 1)
        )
        assert unchanged.since_switch_profit == Decimal("3")
        assert (unchanged.since_switch_wins, unchanged.since_switch_losses) == (1, 1)

    asyncio.run(run())


@pytest.mark.parametrize("complementary", [False, True])
@pytest.mark.parametrize("native_execution", [False, True])
def test_paper_trade_matches_resting_order_before_later_cancel(complementary, caplog, native_execution):
    caplog.set_level(logging.INFO, logger="src.arbitrage.paper.parallel")
    instrument = pm_instrument("ATP", "home")
    opposite = pm_instrument("ATP", "away", token="tok2")
    pairs = PairRegistry()
    pairs.register("p", [instrument.id, opposite.id], game_id=123)
    registry = StrategyRegistry()
    strategy = Strategy(
        scope_key="sport:Tennis",
        arbitrage_tree=Condition(self_hits=AndExpr(), actions=[_BuyOnce(instrument.id, resting=True)]),
        compensation_tree=Condition(self_hits=AndExpr()),
        metadata={"id": "a"},
    )
    registry.add_definition(strategy)
    registry.register_sport("Tennis", strategy)
    cache = SimpleNamespace(
        instrument={instrument.id: instrument, opposite.id: opposite}.get,
        order_book=lambda _: SimpleNamespace(best_bid_price=lambda: 0.37, best_ask_price=lambda: 0.4),
        get=lambda _: None,
    )

    async def run():
        subscriptions = set()
        router = SimpleNamespace(
            arbitrage_params=ArbitrageParams(),
            subscribe_trade_ticks=subscriptions.add,
            unsubscribe_trade_ticks=subscriptions.remove,
        )
        paper = ParallelPaper(router, registry, pairs, PaperExecutionConfig(native_execution=native_execution),
                              lambda: ArbRiskParams(), {}, asyncio.get_running_loop())
        paper.subscribe_trades("p")
        assert subscriptions == {instrument.id, opposite.id}
        paper.evaluate(EvaluationRequest("p", "MatchedPair", strategy, "Tennis", "ATP"), cache, 1_000_000)
        tick = SimpleNamespace(
            instrument_id=opposite.id if complementary else instrument.id,
            price=0.62 if complementary else 0.38,
            aggressor_side=AggressorSide.BUYER if complementary else AggressorSide.SELLER,
            ts_init=2_000_000, ts_event=2_000_000,
        )
        def send_trade():
            views = (tick,)
            if complementary:
                views += (SimpleNamespace(**{
                    **vars(tick),
                    "instrument_id": instrument.id,
                    "price": 0.38,
                    "aggressor_side": (
                        AggressorSide.SELLER if tick.aggressor_side == AggressorSide.BUYER
                        else AggressorSide.BUYER
                    ),
                }),)
            paper.trade(SimpleNamespace(tick=tick, ticks=views), cache, 2_000_000)

        send_trade()  # 订单尚未生效，旧成交不能触发它。
        await paper.tasks[123]
        account = paper.accounts["a"]
        match = account.matches["p"]
        assert len(match.orders_open()) == 1
        tick.ts_event = 0
        send_trade()
        assert 123 not in paper.tasks
        assert len(match.orders_open()) == 1
        tick.ts_event = 2_000_000
        side = tick.aggressor_side
        tick.aggressor_side = AggressorSide.SELLER if complementary else AggressorSide.BUYER
        send_trade()
        assert 123 not in paper.tasks
        assert len(match.orders_open()) == 1
        tick.aggressor_side = side
        paper._enqueue(123, asyncio.sleep, 0)
        send_trade()
        send_trade()
        assert len(paper._pending[123]) == 2  # 前一任务加一次撮合。
        await paper.tasks[123]
        await account._cancel(match)
        assert not match.orders_open()
        assert match.positions[str(instrument.id)].avg_px_open == pytest.approx(0.38)
        assert match.cash_flow == pytest.approx(-1.90)
        for timestamp in (3_000_000, 4_000_000):
            paper.market("p", cache, timestamp)
            await paper.tasks[123]
        markets = [
            json.loads(record.message.removeprefix("Paper market frame: "))
            for record in caplog.records if record.message.startswith("Paper market frame: ")
        ]
        assert len(markets) == 1
        assert markets[0]["ts_processed"] == 3_000_000
        paper.evict("p")
        await paper.tasks[123]
        assert not subscriptions
        await account.exchange.stop()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_paper_reports_first_frame_plans_with_and_without_buy():
    pair = "Tennis|A|B"
    instrument = pm_instrument("ATP", "home")
    token = str(instrument.id)
    registry = StrategyRegistry()
    empty = Condition(self_hits=OrExpr())
    idle = Strategy("", empty, empty, metadata={"id": "idle"})
    buy = Strategy("", Condition(self_hits=AndExpr(), actions=[_BuyOnce(token)]),
                   empty, metadata={"id": "buy"})
    registry.add_definition(idle)
    registry.add_definition(buy)
    registry.register_sport("Tennis", idle)
    registry.configure_decision("sport:Tennis", "idle", {
        "type": "first_frame_signal_profit", "params": {"strategy_ids": ["idle", "buy"]},
    }, pacify=True)
    pairs = PairRegistry()
    pairs.register(pair, [instrument.id], game_id=42)
    paper = ParallelPaper(SimpleNamespace(arbitrage_params=ArbitrageParams()), registry, pairs,
                          PaperExecutionConfig(), lambda: ArbRiskParams(), {}, asyncio.get_running_loop())
    cache = SimpleNamespace(
        instrument=lambda _: instrument,
        order_book=lambda _: SimpleNamespace(best_bid_price=lambda: 0.38, best_ask_price=lambda: 0.40),
        get=lambda _: None,
    )
    captured = []
    request = EvaluationRequest(pair, "OrderBookDeltas", idle, "Tennis", "ATP", game_id=42)
    paper._enqueue(42, asyncio.sleep, 0)
    assert paper.evaluate(request, cache, 100, on_signals=captured.append)
    await paper.tasks[42]
    assert len(captured) == 1
    assert captured[0]["idle"] == (0.,) * 7
    assert captured[0]["buy"][0] == 1
    assert captured[0]["buy"][3] == 1
    assert len(paper.accounts["buy"].matches[pair].orders) == 1
    for account in paper.accounts.values():
        await account.exchange.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(("trade_first", "late"), [(True, False), (False, False), (True, True)])
async def test_online_paper_and_nt_trade_cancel_order(trade_first, late):
    from scripts.arbitrage_audit.nt_replay_execution import NativeReplayExecution
    from scripts.arbitrage_audit.replay_strategy_log import _Cache

    pair, game = "Tennis|A|B", 42
    token = "pmyes.POLYMARKET"
    info = pm_instrument("ATP", "home")
    info_fields = type(info).to_dict(info)
    info_fields.update(id=token, raw_symbol="pmyes")
    instrument = type(info).from_dict(info_fields)
    pairs = PairRegistry()
    pairs.register(pair, [instrument.id], game_id=game)
    registry = StrategyRegistry()
    strategy = Strategy("", Condition(self_hits=AndExpr(), actions=[_BuyOnce(instrument.id, resting=True)]),
                        Condition(self_hits=OrExpr()), metadata={"id": "test"})
    registry.add_definition(strategy)
    registry.register_sport("Tennis", strategy)
    paper = ParallelPaper(
        SimpleNamespace(arbitrage_params=ArbitrageParams(), subscribe_trade_ticks=lambda _: None),
        registry, pairs, PaperExecutionConfig(), lambda: ArbRiskParams(), {}, asyncio.get_running_loop(),
    )
    cache = _Cache("atp")
    cache.set_books([{"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.37, "best_ask": 0.40}])
    online_cache = SimpleNamespace(
        instrument=lambda _: instrument, order_book=lambda _: cache.order_book(token), get=lambda _: None,
    )
    start, trade_time = 1_000_000, 2_000_000
    native = NativeReplayExecution(pair, 10_000, {"*": Decimal(0)}, start, None)
    try:
        paper.subscribe_trades(pair)
        request = EvaluationRequest(pair, "MatchedPair", strategy, "Tennis", "ATP")
        paper.evaluate(request, online_cache, start)
        await paper.tasks[game]
        account = paper.accounts["test"]
        match = account.matches[pair]
        await native.feed(cache, start, "", "")
        order = ExecutionPlan.submit(pair, [PreparedOrder(
            spec={"instrument_id": token, "side": "BUY", "price": 0.38, "qty": 5}, venue="POLYMARKET", role="yes",
        )])
        assert not await native.submit(order, source_tree="arbitrage", cache=cache, risk_config={}, share=5,
                                       timestamp=start, event="MatchedPair", score="", period="", phase="IN_PLAY",
                                       trigger_ratio="")
        cancel = ExecutionPlan.cancel_pair(pair, "对照撤单")
        event_time = trade_time
        if late:
            # 公开成交发生于订单生效后、较新盘口之前，抵达处理队列时盘口已更新。
            paper.market(pair, online_cache, trade_time - 100_000)
            await paper.tasks[game]
            await native.feed(cache, trade_time - 100_000, "", "")
            event_time = trade_time - 200_000
        tick = SimpleNamespace(instrument_id=instrument.id, price=0.38, aggressor_side=AggressorSide.SELLER,
                               ts_init=trade_time, ts_event=event_time)

        async def cancel_both():
            await account._cancel(match)
            await native.cancel(cancel, cache, trade_time, "", "")

        if not trade_first:
            await cancel_both()
        paper.trade(SimpleNamespace(tick=tick, ticks=(tick,)), online_cache, trade_time)
        if game in paper.tasks:
            await paper.tasks[game]
        native.feed_trade(cache, {"ts_processed": trade_time,
                                  "ts_event": event_time,
                                  "ts_received": trade_time,
                                  "ticks": [{"outcome": "yes", "price": 0.38, "aggressor": "SELLER"}]}, "", "")
        if trade_first:
            await cancel_both()

        expected = "FILLED" if trade_first else "CANCELED"
        online_order = next(iter(match.orders.values()))
        native_order = cache.orders()[0]
        assert online_order.status.name == expected
        assert online_order.filled_qty == (5 if trade_first else 0)
        assert native_order.status == expected
        assert native_order.filled_qty == (5 if trade_first else 0)
        assert account.exchange.store.balance_units() == native.balance_units()
    finally:
        await native.close()
        for account in paper.accounts.values():
            await account.exchange.stop()


@pytest.mark.asyncio
async def test_nt_trade_does_not_fill_an_order_newer_than_the_trade():
    from scripts.arbitrage_audit.nt_replay_execution import NativeReplayExecution
    from scripts.arbitrage_audit.replay_strategy_log import _Cache

    pair, token = "Tennis|A|B", "pmyes.POLYMARKET"
    cache = _Cache("atp")
    cache.set_books([{"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.37, "best_ask": 0.40}])
    start, submitted, event, received = 1_000_000, 3_000_000, 2_000_000, 4_000_000
    native = NativeReplayExecution(pair, 10_000, {"*": Decimal(0)}, start, None)
    try:
        await native.feed(cache, start, "", "")
        plan = ExecutionPlan.submit(pair, [PreparedOrder(
            spec={"instrument_id": token, "side": "BUY", "price": 0.38, "qty": 5}, venue="POLYMARKET", role="yes",
        )])
        assert not await native.submit(plan, source_tree="arbitrage", cache=cache, risk_config={}, share=5,
                                       timestamp=submitted, event="MatchedPair", score="", period="",
                                       phase="IN_PLAY", trigger_ratio="")
        native.feed_trade(cache, {
            "ts_processed": received, "ts_event": event, "ts_received": received,
            "ticks": [{"outcome": "yes", "price": 0.38, "aggressor": "SELLER"}],
        }, "", "")
        assert cache.orders()[0].status == "OPEN"
    finally:
        await native.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native_execution", [False, True])
@pytest.mark.parametrize("resting", [False, True])
async def test_parallel_candidates_share_cash_across_matches_but_not_strategies(
    native_execution, resting, monkeypatch,
):
    instruments = {
        pair: pm_instrument("ATP", "home", token=pair)
        for pair in ("first", "second")
    }
    pairs = PairRegistry()
    for game_id, (pair, instrument) in enumerate(instruments.items(), 1):
        pairs.register(pair, [instrument.id], game_id=game_id)
    registry = StrategyRegistry()
    monkeypatch.setitem(registry_module._DECISIONS, "keep_test", BindingDecision(
        lambda params, ids: {}, lambda result, active, data, params: (active, data),
    ))

    class BuyMarket(Action):
        async def execute(self, ctx):
            await _BuyOnce(instruments[ctx.pair_id].id, resting=resting).execute(ctx)

    for sid in ("a", "b"):
        strategy = Strategy("", Condition(self_hits=AndExpr(), actions=[BuyMarket()]),
                            Condition(self_hits=OrExpr()), metadata={"id": sid})
        registry.add_definition(strategy)
    definitions = registry.definitions()
    registry.register_sport("Tennis", definitions["a"])
    registry.configure_decision("sport:Tennis", "a", {
        "type": "keep_test", "params": {"strategy_ids": ["a", "b"]},
    })
    by_id = {inst.id: inst for inst in instruments.values()}
    cache = SimpleNamespace(
        instrument=by_id.get, get=lambda _: None,
        order_book=lambda _: SimpleNamespace(best_bid_price=lambda: 0.39, best_ask_price=lambda: 0.40),
    )
    paper = ParallelPaper(
        SimpleNamespace(arbitrage_params=ArbitrageParams()), registry, pairs,
        PaperExecutionConfig(starting_balance=3, native_execution=native_execution),
        lambda: ArbRiskParams(), {}, asyncio.get_running_loop(),
    )
    try:
        for game_id, pair in enumerate(instruments, 1):
            paper.evaluate(EvaluationRequest(pair, "MatchedPair", definitions["a"], "Tennis", "ATP"), cache, game_id)
            await paper.tasks[game_id]
        assert paper.accounts["a"].exchange is not paper.accounts["b"].exchange
        for account in paper.accounts.values():
            first = account.matches["first"]
            if resting:
                assert first.orders_open()[0].quantity == 5
            else:
                assert first.positions_open()[0].quantity == 5
            assert not account.matches["second"].orders
    finally:
        for account in paper.accounts.values():
            await account.exchange.stop()
