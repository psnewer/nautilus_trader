"""验证并跑账户、同场换源与独立结算。"""

import asyncio
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nautilus_trader.model.enums import OrderSide
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.config.schema import PaperExecutionConfig
from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.paper.parallel import ParallelPaper
from src.arbitrage.risk.config import ArbRiskParams
from src.arbitrage.strategy import registry as registry_module
from src.arbitrage.strategy.bool_expr import AndExpr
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


@pytest.mark.parametrize(("runtime_prior", "resting"), [(False, False), (True, False), (True, True)])
def test_parallel_paper_fans_out_switches_source_and_settles(monkeypatch, caplog, runtime_prior, resting):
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
            PaperExecutionConfig(runtime_prior=runtime_prior),
            lambda: ArbRiskParams(), {}, asyncio.get_running_loop(),
        )
        paper.evaluate(EvaluationRequest("p", "MatchedPair", definitions["a"], "Tennis", "ATP"), cache, 1)
        await paper.tasks["p"]
        assert set(paper.accounts) == ({"b"} if runtime_prior else {"a", "b"})
        event = SimpleNamespace(
            instrument_id=instrument.id, client_order_id="real-order", trade_id="real-trade",
            last_qty=5, last_px=0.45, order_side=OrderSide.BUY, commission=Decimal("0.05"),
        )
        paper.live_fill(definitions["a"], event, cache)
        paper.live_fill(definitions["a"], event, cache)
        paper.evaluate(EvaluationRequest("p", "SportsGameUpdate", definitions["b"], "Tennis", "ATP"), cache, 2)
        paper.live_fill(definitions["b"], event, cache)
        await paper.tasks["p"]
        match = paper.accounts["b"].matches["p"]
        assert bool(match.orders_open()) == resting
        assert bool(match.positions) != resting
        assert ("p", "b") not in paper.live

        paper.evaluate(EvaluationRequest("p", "Flatten", definitions["b"], "Tennis", "ATP"), cache, 3)
        paper.live_fill(definitions["b"], event, cache)
        paper.live_fill(definitions["b"], SimpleNamespace(**{
            **vars(event), "trade_id": "after-clear",
        }), cache)
        await paper.tasks["p"]
        assert not match.has_inventory
        if runtime_prior:
            assert paper.live[("p", "b")].fills == {("real-order", "after-clear")}

        paper.finish(MatchOutcome(123, "home", "FLASHSCORE", 4, (("p", "ATP", "Tennis"),)))
        paper.evict("p")
        await paper.tasks["p"]
        assert paper.accounts["a"].exchange.store.balance_units() == 10_002_964_000
        for account in paper.accounts.values():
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
