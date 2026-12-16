"""ArbitrageLiveRiskEngine 拦截:cpdef 覆盖派发 + 自 emit deny + 单场 profit gates + 余额。"""

import asyncio
from types import SimpleNamespace

from nautilus_trader.common.component import LiveClock
from nautilus_trader.common.component import MessageBus
from nautilus_trader.config import ExecEngineConfig
from nautilus_trader.config import LiveRiskEngineConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.engine import ExecutionEngine
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.identifiers import AccountId
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.objects import Quantity
from nautilus_trader.test_kit.mocks.exec_clients import MockExecutionClient
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.trading.strategy import Strategy
from src.arbitrage.common.opportunity import RISK_LEG_DENIED_TOPIC
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.params import ArbitrageParams
from src.arbitrage.common.venue_liveness import VenueExecutionLiveness
from src.arbitrage.common.venues import PositionOutcomeInvariantError
from src.arbitrage.risk.config import ArbRiskParams
from src.arbitrage.risk.engine import ArbitrageLiveRiskEngine
from src.arbitrage.risk.portfolio import ArbitragePortfolio
from src.arbitrage.risk.portfolio import OutcomeExposure
from tests.arbitrage.risk._factories import oe_account_state
from tests.arbitrage.risk._factories import oe_instrument
from tests.arbitrage.risk._factories import pm_account_state
from tests.arbitrage.risk._factories import pm_instrument
from tests.arbitrage.risk._factories import se_account_state
from tests.arbitrage.risk._factories import se_instrument


class _Ctx:
    """共享构造:cache + portfolio + ArbitrageLiveRiskEngine。"""

    def __init__(
        self,
        params: ArbRiskParams | None = None,
        *,
        arbitrage_params: ArbitrageParams | None = None,
        venue_liveness=None,
    ):
        arbitrage_params = arbitrage_params or ArbitrageParams(share=100.0, fx=1.0)
        self.clock = LiveClock()
        self.trader_id = TraderId("TESTER-000")
        self.loop = asyncio.new_event_loop()
        self.msgbus = MessageBus(trader_id=self.trader_id, clock=self.clock)
        self.cache = TestComponentStubs.cache()
        self.portfolio = ArbitragePortfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.portfolio.configure_arb(share=arbitrage_params.share)
        self.engine = ArbitrageLiveRiskEngine(
            loop=self.loop,
            portfolio=self.portfolio,
            msgbus=self.msgbus,
            cache=self.cache,
            clock=self.clock,
            config=LiveRiskEngineConfig(),
        )
        self.engine.configure_arb(
            params or ArbRiskParams(),
            venue_liveness=venue_liveness,
            arbitrage_params=arbitrage_params,
        )


class _DuckOrder:
    def __init__(self, instrument_id, account_id=None, price=None, qty=None, tags=None, side="BUY"):
        self.instrument_id = instrument_id
        self.account_id = account_id
        self._price = price
        self.price = price
        self.leaves_qty = qty
        self.tags = tags or []
        self.client_order_id = "COID-DUCK"
        self.side = side

    @property
    def has_price(self):
        return self._price is not None


# ── 单场 profit gates(risk-6.7.2 / 6.7.3 / 6.7.4）────────────────────
def _gate_ctx(params, *, exposures=None, share=22.5):
    ctx = _Ctx(params, arbitrage_params=ArbitrageParams(share=share, fx=1.0))
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    # #34:pair_id 来自 PairRegistry,非 info["competition"]。模拟 matching 已注册。
    registry = PairRegistry()
    registry.register("match_X", [pm.id])
    ctx.portfolio.configure_arb(pair_registry=registry)
    ctx.portfolio.outcome_exposures = lambda pair_id, account_id=None: exposures or {}
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(pm.id, AccountId("POLYMARKET-001"))
    return ctx, order, denials


def test_match_tp_gate_denies():
    ctx, order, denials = _gate_ctx(
        ArbRiskParams(match_tp=0.05),
        exposures={
            "home": OutcomeExposure(net_profit=1.20, liability=0.0),
            "away": OutcomeExposure(net_profit=1.30, liability=0.0),
        },
    )
    assert ctx.engine._check_profit_gates(order) is False
    assert any("match_tp" in d for d in denials)


def test_match_tp_gate_passes_when_any_outcome_not_above_threshold():
    ctx, order, denials = _gate_ctx(
        ArbRiskParams(match_tp=0.05),
        exposures={
            "home": OutcomeExposure(net_profit=1.20, liability=0.0),
            "away": OutcomeExposure(net_profit=1.00, liability=0.0),
        },
    )
    assert ctx.engine._check_profit_gates(order) is True
    assert denials == []


def test_match_sl_gate_denies():
    ctx, order, denials = _gate_ctx(
        ArbRiskParams(match_sl=-0.05),
        exposures={
            "home": OutcomeExposure(net_profit=-1.20, liability=2.0),
            "away": OutcomeExposure(net_profit=-1.30, liability=2.0),
        },
    )
    assert ctx.engine._check_profit_gates(order) is False
    assert any("match_sl" in d for d in denials)


def test_match_sl_gate_passes_when_any_outcome_not_below_threshold():
    ctx, order, denials = _gate_ctx(
        ArbRiskParams(match_sl=-0.05),
        exposures={
            "home": OutcomeExposure(net_profit=-1.20, liability=2.0),
            "away": OutcomeExposure(net_profit=-1.00, liability=2.0),
        },
    )
    assert ctx.engine._check_profit_gates(order) is True
    assert denials == []


def test_gates_pass_when_within_thresholds():
    ctx, order, denials = _gate_ctx(
        ArbRiskParams(match_tp=0.05, match_sl=-0.05),
        exposures={
            "home": OutcomeExposure(net_profit=0.50, liability=1.0),
            "away": OutcomeExposure(net_profit=-0.50, liability=1.0),
        },
    )
    assert ctx.engine._check_profit_gates(order) is True
    assert denials == []


def test_liveness_gate_checks_all_expected_leg_venues():
    liveness = VenueExecutionLiveness(("POLYMARKET", "ORBITEXCH"))
    liveness.mark_order_alive("POLYMARKET")
    liveness.mark_position_alive("POLYMARKET")
    ctx = _Ctx(venue_liveness=liveness)
    pm = pm_instrument("match_X", "home")
    order = _DuckOrder(
        pm.id,
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:home:0",
            "arb:expected_legs=pm:home:0,oe:away:1",
        ],
    )
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_required_venues_alive(order) is False
    assert denials and "ORBITEXCH" in denials[0]


def test_liveness_gate_passes_when_required_venues_alive():
    liveness = VenueExecutionLiveness(("POLYMARKET", "ORBITEXCH"))
    for venue in ("POLYMARKET", "ORBITEXCH"):
        liveness.mark_order_alive(venue)
        liveness.mark_position_alive(venue)
    ctx = _Ctx(venue_liveness=liveness)
    pm = pm_instrument("match_X", "home")
    order = _DuckOrder(
        pm.id,
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:home:0",
            "arb:expected_legs=pm:home:0,oe:away:1",
        ],
    )

    assert ctx.engine._check_required_venues_alive(order) is True


def test_liveness_gate_parses_sharpexch_expected_leg():
    liveness = VenueExecutionLiveness(("POLYMARKET", "SHARPEXCH"))
    liveness.mark_order_alive("POLYMARKET")
    liveness.mark_position_alive("POLYMARKET")
    ctx = _Ctx(venue_liveness=liveness)
    pm = pm_instrument("match_X", "home")
    order = _DuckOrder(
        pm.id,
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:home:0",
            "arb:expected_legs=pm:home:0,sharpexch:away:1",
        ],
    )
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_required_venues_alive(order) is False
    assert denials and "SHARPEXCH" in denials[0]

    liveness.mark_order_alive("SHARPEXCH")
    liveness.mark_position_alive("SHARPEXCH")
    assert ctx.engine._check_required_venues_alive(order) is True


def test_liveness_gate_denies_unparseable_expected_leg_key():
    liveness = VenueExecutionLiveness(("POLYMARKET",))
    liveness.mark_order_alive("POLYMARKET")
    liveness.mark_position_alive("POLYMARKET")
    ctx = _Ctx(venue_liveness=liveness)
    pm = pm_instrument("match_X", "home")
    order = _DuckOrder(
        pm.id,
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:home:0",
            "arb:expected_legs=pm:home:0,pmsports:event:1",
        ],
    )
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_required_venues_alive(order) is False
    assert denials and "__UNSUPPORTED_EXPECTED_LEG__" in denials[0]


# ── 赔率/概率门控(risk-6.7.1e)───────────────────────────────────
def test_probability_gate_denies_pm_price_outside_bounds():
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    pm = pm_instrument("match_X", "home")
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    low = _DuckOrder(pm.id, price=0.02)
    high = _DuckOrder(pm.id, price=0.98)

    assert ctx.engine._check_probability_gate(pm, low) is False
    assert ctx.engine._check_probability_gate(pm, high) is False
    assert len(denials) == 2
    assert all("probability gate" in reason for reason in denials)


def test_probability_gate_allows_inclusive_pm_bounds():
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    pm = pm_instrument("match_X", "home")

    assert ctx.engine._check_probability_gate(pm, _DuckOrder(pm.id, price=0.03)) is True
    assert ctx.engine._check_probability_gate(pm, _DuckOrder(pm.id, price=0.97)) is True


def test_probability_gate_converts_oe_decimal_odds_to_probability():
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    oe = oe_instrument("match_X", "away", 2)
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=2.0)) is True
    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=40.0)) is False
    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=1.02)) is False
    assert len(denials) == 2


def test_probability_gate_converts_sharpexch_decimal_odds_to_probability():
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    se = se_instrument("match_X", "away", 2)
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_probability_gate(se, _DuckOrder(se.id, price=2.0)) is True
    assert ctx.engine._check_probability_gate(se, _DuckOrder(se.id, price=40.0)) is False
    assert ctx.engine._check_probability_gate(se, _DuckOrder(se.id, price=1.02)) is False
    assert len(denials) == 2


def test_probability_gate_lay_order_uses_complement_probability():
    """#228:decimal venue 的 SELL(lay)单,隐含概率 = 1−1/price(获得的是 no 敞口)。"""
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    oe = oe_instrument("match_X", "away", 2)
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    # lay@2.0 → prob=0.50 通过;lay@1.02 → prob≈0.0196 < 0.03 拒;lay@40 → prob=0.975 > 0.97 拒
    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=2.0, side="SELL")) is True
    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=1.02, side="SELL")) is False
    assert ctx.engine._check_probability_gate(oe, _DuckOrder(oe.id, price=40.0, side="SELL")) is False
    assert len(denials) == 2


def test_probability_gate_pm_sell_uses_acquired_complement_probability():
    """PM 减仓 SELL 应按获得的互补敞口概率检查。"""
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.95))
    pm = pm_instrument("match_X", "away")

    assert ctx.engine._check_probability_gate(pm, _DuckOrder(pm.id, price=0.96, side="SELL")) is True


def test_probability_gate_buy_only_skips_sell_but_still_checks_buy():
    ctx = _Ctx(ArbRiskParams(
        min_probability=0.03,
        max_probability=0.97,
        prob_buy_only=True,
    ))
    pm = pm_instrument("match_X", "away")
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_probability_gate(
        pm,
        _DuckOrder(pm.id, price=0.99, side="SELL"),
    ) is True
    assert ctx.engine._check_probability_gate(
        pm,
        _DuckOrder(pm.id, price=0.99, side="BUY"),
    ) is False
    assert len(denials) == 1


def test_profit_gate_denies_when_portfolio_invariant_is_broken():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    order = _DuckOrder(pm.id)
    ctx.engine._pair_id_for_order = lambda _: "match_X"
    ctx.portfolio.outcome_exposures = lambda *_: (_ for _ in ()).throw(
        PositionOutcomeInvariantError("probability venue position cannot be SHORT"),
    )
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)

    assert ctx.engine._check_profit_gates(order) is False
    assert denials == ["portfolio invariant: probability venue position cannot be SHORT"]


def test_probability_bounds_hot_update_rejects_invalid_interval():
    ctx = _Ctx(ArbRiskParams(min_probability=0.03, max_probability=0.97))
    ctx.msgbus.publish(topic=TOPIC_RISK_PARAMS, msg=SetRiskParamsCommand(min_probability=0.98))
    assert ctx.engine._params.min_probability == 0.03
    assert ctx.engine._params.max_probability == 0.97


def test_strategy_risk_uses_native_order_owner_for_both_gates():
    ctx, order, denials = _gate_ctx(ArbRiskParams(), exposures={
        "yes": OutcomeExposure(net_profit=2, liability=0),
        "no": OutcomeExposure(net_profit=2, liability=0),
    })
    strategy = StrategyId("ATP-001")
    ctx.engine.register_strategy_risk(strategy, {"max_probability": 0.80, "match_tp": 0.20})
    order._price = order.price = 0.85
    instrument = ctx.cache.instrument(order.instrument_id)
    order.strategy_id = strategy
    assert not ctx.engine._check_probability_gate(instrument, order)
    assert ctx.engine._check_profit_gates(order)
    order.strategy_id = StrategyId("WTA-001")
    assert ctx.engine._check_probability_gate(instrument, order)
    assert not ctx.engine._check_profit_gates(order)
    assert ["probability gate" in denials[0], "match_tp" in denials[1]] == [True, True]


def test_risk_hot_update_keeps_strategy_overrides_and_rejects_invalid_merge():
    ctx = _Ctx()
    strategy = StrategyId("ATP-001")
    ctx.engine.register_strategy_risk(strategy, {"max_probability": 0.80})
    order = SimpleNamespace(strategy_id=strategy)
    ctx.msgbus.publish(topic=TOPIC_RISK_PARAMS, msg=SetRiskParamsCommand(min_probability=0.10))
    assert ctx.engine._params_for_order(order).min_probability == 0.10
    assert ctx.engine._params_for_order(order).max_probability == 0.80
    ctx.msgbus.publish(topic=TOPIC_RISK_PARAMS, msg=SetRiskParamsCommand(min_probability=0.85))
    assert ctx.engine._params.min_probability == 0.10


def test_probability_buy_only_hot_update_validates_boolean():
    ctx = _Ctx(ArbRiskParams())

    ctx.msgbus.publish(topic=TOPIC_RISK_PARAMS, msg=SetRiskParamsCommand(prob_buy_only=True))
    assert ctx.engine._params.prob_buy_only is True

    ctx.msgbus.publish(topic=TOPIC_RISK_PARAMS, msg=SetRiskParamsCommand(prob_buy_only="false"))
    assert ctx.engine._params.prob_buy_only is True


# ── 余额(Q17:统一读 account free,成本按 venue capability）────────────
def test_balance_pm_uses_total_and_probability_cost():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=40))
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(pm.id, price=0.9, qty=Quantity.from_int(50))  # cost = 45 > total 40
    assert ctx.engine._check_balance(pm, order) is False
    assert any("Insufficient balance" in d for d in denials)


def test_balance_pm_does_not_self_deduct_open_orders():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=30))
    order = _DuckOrder(pm.id, price=0.2, qty=Quantity.from_int(100))   # cost = 20 < total 30
    assert ctx.engine._check_balance(pm, order) is True


def test_balance_pm_sell_reduction_requires_no_quote_balance():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=0))
    order = _DuckOrder(pm.id, price=0.8, qty=Quantity.from_int(100), side="SELL")

    assert ctx.engine._check_balance(pm, order) is True


def test_balance_oe_uses_total_not_free():
    ctx = _Ctx()
    oe = oe_instrument("match_X", "away", 2)
    ctx.cache.add_instrument(oe)
    # 判别性:free(40) < cost(50) ≤ total(100)。读 free 会 deny,读 total 放行 → 证明门控读 total。
    ctx.cache.add_account(_oe_account(ctx, total=100, free=40))
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(oe.id, price=2.5, qty=Quantity.from_int(50))    # OE cost = USD size = 50
    assert ctx.engine._check_balance(oe, order) is True
    assert denials == []


def test_balance_decimal_lay_uses_liability_not_stake():
    ctx = _Ctx()
    oe = oe_instrument("match_X", "away", 2)
    ctx.cache.add_instrument(oe)
    # OE free==total(locked=0,#319 前后 WS 余额恒等);cost=liability(40)>total(30) → deny。
    ctx.cache.add_account(_oe_account(ctx, total=30, free=30))
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(oe.id, price=5.0, qty=Quantity.from_int(10), side="SELL")

    assert ctx.engine._check_balance(oe, order) is False
    assert any("cost=40.0000" in reason for reason in denials)


def test_balance_uses_opportunity_venue_total_for_each_leg():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=10))
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(
        pm.id,
        price=0.2,
        qty=Quantity.from_int(5),  # 单腿 cost=1,但同 venue 整组需要 12
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:away:0:buy",
            "arb:expected_legs=pm:away:0:reduce,pm:away:0:buy",
            "arb:venue_required_balance=12.0",
        ],
    )

    assert ctx.engine._check_balance(pm, order) is False
    assert any("cost=12.0000" in reason for reason in denials)


def test_balance_sharpexch_uses_total_not_free():
    ctx = _Ctx()
    se = se_instrument("match_X", "away", 2)
    ctx.cache.add_instrument(se)
    # 判别性:free(40) < cost(50) ≤ total(100)。读 free 会 deny,读 total 放行 → 证明门控读 total。
    ctx.cache.add_account(_se_account(ctx, total=100, free=40))
    denials = []
    ctx.engine._deny_order = lambda order, reason: denials.append(reason)
    order = _DuckOrder(se.id, price=2.5, qty=Quantity.from_int(50))

    assert ctx.engine._check_balance(se, order) is True
    assert denials == []


def _pm_account(ctx, total):
    state = pm_account_state(total)
    from nautilus_trader.accounting.factory import AccountFactory
    return AccountFactory.create(state)


def _oe_account(ctx, total, free):
    from nautilus_trader.accounting.factory import AccountFactory
    return AccountFactory.create(oe_account_state(total, free))


def _se_account(ctx, total, free):
    from nautilus_trader.accounting.factory import AccountFactory
    return AccountFactory.create(se_account_state(total, free))


def _register_pair(ctx, pair_id, instruments):
    registry = PairRegistry()
    registry.register(pair_id, [instrument.id for instrument in instruments])
    ctx.portfolio.configure_arb(pair_registry=registry)


# ── cpdef 覆盖派发 + 自 emit deny + 不泄漏(risk-6.7.1）──────────────
def test_check_order_override_dispatched_and_denies_on_real_submit_path():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=100))

    # exec 链:用于断言 deny 时不路由到 execution
    exec_engine = ExecutionEngine(
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
        config=ExecEngineConfig(),
    )
    venue = Venue("POLYMARKET")
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"), venue=venue, account_type=AccountType.CASH,
        base_currency=None, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)

    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda e: denied.append(e))

    # 强制 profit gate deny(只有我们的覆盖会这样拒)
    _register_pair(ctx, "match_X", [pm])
    ctx.portfolio.outcome_exposures = lambda pair_id, account_id=None: {
        "home": OutcomeExposure(net_profit=-2.0, liability=2.0),
        "away": OutcomeExposure(net_profit=-2.0, liability=2.0),
    }
    ctx.engine.configure_arb(
        ArbRiskParams(match_sl=-0.05),
        venue_liveness=None,
        arbitrage_params=ArbitrageParams(share=22.5, fx=1.0),
    )

    strategy = Strategy()
    strategy.register(trader_id=ctx.trader_id, portfolio=ctx.portfolio, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock)
    order = strategy.order_factory.limit(pm.id, OrderSide.BUY, Quantity.from_int(10), pm.make_price(0.4))
    cmd = SubmitOrder(trader_id=ctx.trader_id, strategy_id=strategy.id, position_id=None,
                      order=order, command_id=UUID4(), ts_init=ctx.clock.timestamp_ns())

    ctx.engine._handle_submit_order(cmd)  # 同步走真实 _check_order 派发链

    assert len(denied) >= 1, "deny 事件未发出(覆盖未派发或未自调 _deny_order)"
    assert exec_engine.command_count == 0, "deny 后订单仍泄漏到 execution"


def test_small_pm_buy_with_legacy_metadata_reaches_execution():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=100))

    exec_engine = ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"), venue=Venue("POLYMARKET"), account_type=AccountType.CASH,
        base_currency=None, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))

    strategy = Strategy()
    strategy.register(
        trader_id=ctx.trader_id,
        portfolio=ctx.portfolio,
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
    )
    order = strategy.order_factory.limit(pm.id, OrderSide.BUY, Quantity.from_int(5), pm.make_price(0.1))
    cmd = SubmitOrder(
        trader_id=ctx.trader_id,
        strategy_id=strategy.id,
        position_id=None,
        order=order,
        command_id=UUID4(),
        ts_init=ctx.clock.timestamp_ns(),
    )

    ctx.engine._handle_submit_order(cmd)

    assert not denied
    assert exec_engine.command_count == 1


def test_pm_share_minimum_denies_buy_and_sell_on_real_submit_path():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=100))

    exec_engine = ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"), venue=Venue("POLYMARKET"), account_type=AccountType.CASH,
        base_currency=None, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)
    strategy = Strategy()
    strategy.register(
        trader_id=ctx.trader_id,
        portfolio=ctx.portfolio,
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
    )

    buy = strategy.order_factory.limit(
        pm.id,
        OrderSide.BUY,
        Quantity.from_str("4.99"),
        pm.make_price(0.5),
    )
    ctx.engine._handle_submit_order(SubmitOrder(
        trader_id=ctx.trader_id,
        strategy_id=strategy.id,
        position_id=None,
        order=buy,
        command_id=UUID4(),
        ts_init=ctx.clock.timestamp_ns(),
    ))
    assert exec_engine.command_count == 0

    sell = strategy.order_factory.limit(
        pm.id,
        OrderSide.SELL,
        Quantity.from_str("4.99"),
        pm.make_price(0.5),
    )
    ctx.engine._handle_submit_order(SubmitOrder(
        trader_id=ctx.trader_id,
        strategy_id=strategy.id,
        position_id=None,
        order=sell,
        command_id=UUID4(),
        ts_init=ctx.clock.timestamp_ns(),
    ))
    assert exec_engine.command_count == 0


def test_recovery_intent_skips_profit_gates_on_real_submit_path():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=100))

    exec_engine = ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"), venue=Venue("POLYMARKET"), account_type=AccountType.CASH,
        base_currency=None, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda e: denied.append(e))

    # 普通套利会被 profit gate 拦;recovery intent 只跳过 profit gates,应继续路由到 execution。
    _register_pair(ctx, "match_X", [pm])
    ctx.portfolio.outcome_exposures = lambda pair_id, account_id=None: {
        "home": OutcomeExposure(net_profit=-2.0, liability=2.0),
        "away": OutcomeExposure(net_profit=-2.0, liability=2.0),
    }
    ctx.engine.configure_arb(
        ArbRiskParams(match_sl=-0.05),
        venue_liveness=None,
        arbitrage_params=ArbitrageParams(share=22.5, fx=1.0),
    )

    strategy = Strategy()
    strategy.register(trader_id=ctx.trader_id, portfolio=ctx.portfolio, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock)
    order = strategy.order_factory.limit(
        pm.id, OrderSide.BUY, Quantity.from_int(10), pm.make_price(0.4),
        tags=["arb:intent=recovery"],
    )
    cmd = SubmitOrder(trader_id=ctx.trader_id, strategy_id=strategy.id, position_id=None,
                      order=order, command_id=UUID4(), ts_init=ctx.clock.timestamp_ns())

    ctx.engine._handle_submit_order(cmd)

    assert denied == []
    assert exec_engine.command_count == 1


def test_submit_pipeline_trace_preserves_risk_routing():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=100))

    exec_engine = ExecutionEngine(
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
        config=ExecEngineConfig(),
    )
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"),
        venue=Venue("POLYMARKET"),
        account_type=AccountType.CASH,
        base_currency=None,
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)
    strategy = Strategy()
    strategy.register(
        trader_id=ctx.trader_id,
        portfolio=ctx.portfolio,
        msgbus=ctx.msgbus,
        cache=ctx.cache,
        clock=ctx.clock,
    )
    order = strategy.order_factory.limit(
        pm.id,
        OrderSide.BUY,
        Quantity.from_int(10),
        pm.make_price(0.4),
        tags=["arb:intent=recovery"],
    )
    command = SubmitOrder(
        trader_id=ctx.trader_id,
        strategy_id=strategy.id,
        position_id=None,
        order=order,
        command_id=UUID4(),
        ts_init=ctx.clock.timestamp_ns(),
    )

    # 必须走 Strategy 实盘使用的 MessageBus endpoint,不能直接调 engine.execute,
    # 否则 endpoint 注册或派发回归时测试仍会虚假通过。
    ctx.msgbus.send(endpoint="RiskEngine.execute", msg=command)
    ctx.loop.run_until_complete(asyncio.sleep(0))
    queued = ctx.engine._cmd_queue.get_nowait()
    ctx.engine._execute_command(queued)

    client_order_id = str(order.client_order_id)
    assert client_order_id not in ctx.engine._arb_submit_enqueued_ns
    assert client_order_id not in ctx.engine._arb_submit_dequeued_ns
    assert exec_engine.command_count == 1


def test_recovery_intent_still_checks_balance():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=1))

    exec_engine = ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    exec_client = MockExecutionClient(
        client_id=ClientId("POLYMARKET"), venue=Venue("POLYMARKET"), account_type=AccountType.CASH,
        base_currency=None, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock,
    )
    exec_engine.register_client(exec_client)
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda e: denied.append(e))

    strategy = Strategy()
    strategy.register(trader_id=ctx.trader_id, portfolio=ctx.portfolio, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock)
    order = strategy.order_factory.limit(
        pm.id, OrderSide.BUY, Quantity.from_int(10), pm.make_price(0.4),
        tags=["arb:intent=recovery"],
    )
    cmd = SubmitOrder(trader_id=ctx.trader_id, strategy_id=strategy.id, position_id=None,
                      order=order, command_id=UUID4(), ts_init=ctx.clock.timestamp_ns())

    ctx.engine._handle_submit_order(cmd)

    assert len(denied) >= 1
    assert exec_engine.command_count == 0


def test_opportunity_deny_publishes_domain_message():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ctx.cache.add_account(_pm_account(ctx, total=1))
    ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    domain_msgs = []
    ctx.msgbus.subscribe(topic=RISK_LEG_DENIED_TOPIC, handler=lambda msg: domain_msgs.append(msg))

    strategy = Strategy()
    strategy.register(trader_id=ctx.trader_id, portfolio=ctx.portfolio, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock)
    order = strategy.order_factory.limit(
        pm.id, OrderSide.BUY, Quantity.from_int(10), pm.make_price(0.4),
        tags=[
            "arb:opportunity_id=opp-1",
            "arb:pair_id=pair-1",
            "arb:leg_key=pm:home:0",
            "arb:expected_legs=pm:home:0,oe:away:1",
            "arb:intent=arbitrage",
        ],
    )

    ctx.engine._deny_order(order, "blocked")

    assert domain_msgs == [{
        "opportunity_id": "opp-1",
        "pair_id": "pair-1",
        "leg_key": "pm:home:0",
        "expected_legs": ["pm:home:0", "oe:away:1"],   # #263:供 barrier 竞态墓碑算全集
        "client_order_id": str(order.client_order_id),
        "reason": "blocked",
    }]


def test_non_opportunity_deny_does_not_publish_domain_message():
    ctx = _Ctx()
    pm = pm_instrument("match_X", "home")
    ctx.cache.add_instrument(pm)
    ExecutionEngine(msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock, config=ExecEngineConfig())
    domain_msgs = []
    ctx.msgbus.subscribe(topic=RISK_LEG_DENIED_TOPIC, handler=lambda msg: domain_msgs.append(msg))

    strategy = Strategy()
    strategy.register(trader_id=ctx.trader_id, portfolio=ctx.portfolio, msgbus=ctx.msgbus, cache=ctx.cache, clock=ctx.clock)
    order = strategy.order_factory.limit(pm.id, OrderSide.BUY, Quantity.from_int(10), pm.make_price(0.4))

    ctx.engine._deny_order(order, "blocked")

    assert domain_msgs == []


# ── 控制台命令(#119:web publish → 引擎 apply,方案乙)─────────────────
from nautilus_trader.model.enums import TradingState  # noqa: E402
from src.arbitrage.common.control import TOPIC_ARBITRAGE_PARAMS  # noqa: E402
from src.arbitrage.common.control import TOPIC_RISK_PARAMS  # noqa: E402
from src.arbitrage.common.control import TOPIC_TRADING_STATE  # noqa: E402
from src.arbitrage.common.control import SetArbitrageParamsCommand  # noqa: E402
from src.arbitrage.common.control import SetRiskParamsCommand  # noqa: E402
from src.arbitrage.common.control import SetTradingStateCommand  # noqa: E402


def test_trading_state_command_halts_and_resumes():
    ctx = _Ctx()
    assert ctx.engine.trading_state == TradingState.ACTIVE  # NT 默认
    ctx.msgbus.publish(topic=TOPIC_TRADING_STATE, msg=SetTradingStateCommand("HALTED"))
    assert ctx.engine.trading_state == TradingState.HALTED
    ctx.msgbus.publish(topic=TOPIC_TRADING_STATE, msg=SetTradingStateCommand("ACTIVE"))
    assert ctx.engine.trading_state == TradingState.ACTIVE


def test_invalid_trading_state_command_ignored():
    ctx = _Ctx()
    ctx.msgbus.publish(topic=TOPIC_TRADING_STATE, msg=SetTradingStateCommand("BOGUS"))
    assert ctx.engine.trading_state == TradingState.ACTIVE  # 非法值不 apply


def test_risk_params_command_hot_updates_only_given_fields():
    ctx = _Ctx(ArbRiskParams(match_tp=0.05, match_sl=-0.05))
    ctx.msgbus.publish(
        topic=TOPIC_RISK_PARAMS,
        msg=SetRiskParamsCommand(min_probability=0.04),
    )
    p = ctx.engine._params
    assert p.match_tp == 0.05 and p.match_sl == -0.05    # 未给的不动
    assert p.min_probability == 0.04 and p.max_probability == 0.97


def test_arbitrage_params_command_hot_updates_only_given_fields():
    ctx = _Ctx(arbitrage_params=ArbitrageParams(share=100.0, max_leg_share=90.0, fx=1.0))
    ctx.msgbus.publish(
        topic=TOPIC_ARBITRAGE_PARAMS,
        msg=SetArbitrageParamsCommand(
            share=50.0,
            max_leg_share=80.0,
            evaluate_on_depth_change=True,
        ),
    )
    p = ctx.engine._arbitrage_params
    assert p.share == 50.0
    assert p.max_leg_share == 80.0
    assert p.fx == 1.0
    assert p.evaluate_on_depth_change is True


# 注:HALTED 经 NT 原生 egress(_execution_gateway→_deny_command→_deny_order)拦 submit,
# 是 NT 框架行为,代码核实(risk/engine.pyx:1124)即可,不在此处做脆弱集成测试。
