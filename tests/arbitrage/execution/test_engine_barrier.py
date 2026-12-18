"""ArbLiveExecutionEngine opportunity barrier 单测。"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest

from nautilus_trader.common.component import LiveClock
from nautilus_trader.common.component import MessageBus
from nautilus_trader.config import LiveExecEngineConfig
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import CancelOrder
from nautilus_trader.execution.messages import QueryOrder
from nautilus_trader.execution.messages import SubmitOrder
from nautilus_trader.execution.reports import OrderStatusReport
from nautilus_trader.live.execution_engine import LiveExecutionEngine
from nautilus_trader.model.enums import AccountType
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.enums import OrderType
from nautilus_trader.model.enums import TimeInForce
from nautilus_trader.model.events import OrderCancelRejected
from nautilus_trader.model.identifiers import AccountId
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import ClientOrderId
from nautilus_trader.model.identifiers import TraderId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.identifiers import VenueOrderId
from nautilus_trader.model.objects import Price
from nautilus_trader.model.objects import Quantity
from nautilus_trader.portfolio.portfolio import Portfolio
from nautilus_trader.test_kit.mocks.exec_clients import MockExecutionClient
from nautilus_trader.test_kit.stubs.component import TestComponentStubs
from nautilus_trader.test_kit.stubs.events import TestEventStubs
from nautilus_trader.trading.strategy import Strategy
from src.arbitrage.common.opportunity import RISK_LEG_DENIED_TOPIC
from src.arbitrage.common.opportunity import CancelOpportunityMeta
from src.arbitrage.common.opportunity import OpportunityMeta
from src.arbitrage.common.opportunity import cancel_params_from_meta
from src.arbitrage.common.positions import pair_positions_digest
from src.arbitrage.common.realized_pnl import RealizedPnlLedger
from src.arbitrage.common.venue_liveness import VenueExecutionLiveness
from src.arbitrage.execution.engine import ArbLiveExecutionEngine
from src.arbitrage.execution.engine import _CommandGroupContext
from src.arbitrage.execution.reconciliation import GuardedReports
from src.arbitrage.execution.reconciliation import ReconciliationStateSnapshot
from tests.arbitrage.risk._factories import pm_instrument


class _RecordingExecutionClient(MockExecutionClient):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.residual_cancels = []
        self.executing_pairs: set[str] = set()   # #316:模拟归属各 pair 的在飞 session

    def _cancel_residual_orders(self, instrument_id, residual: list) -> None:
        self.residual_cancels.append((instrument_id, list(residual)))

    def _pair_execution_active(self, pair_id, resolve_pair) -> bool:
        # #316:barrier 的 session 源(per-pair);测试直接设 `executing_pairs`,不走 registry 兜底。
        return pair_id in self.executing_pairs


class _Ctx:
    def __init__(self) -> None:
        self.clock = LiveClock()
        self.trader_id = TraderId("TESTER-000")
        self.loop = asyncio.new_event_loop()
        self.msgbus = MessageBus(trader_id=self.trader_id, clock=self.clock)
        self.cache = TestComponentStubs.cache()
        self.instrument = pm_instrument("match_X", "home")
        self.cache.add_instrument(self.instrument)
        self.client = _RecordingExecutionClient(
            client_id=ClientId("POLYMARKET"),
            venue=Venue("POLYMARKET"),
            account_type=AccountType.CASH,
            base_currency=None,
            msgbus=self.msgbus,
            cache=self.cache,
            clock=self.clock,
        )
        self.engine = ArbLiveExecutionEngine(
            loop=self.loop,
            msgbus=self.msgbus,
            cache=self.cache,
            clock=self.clock,
            config=LiveExecEngineConfig(),
        )
        self.engine.register_client(self.client)
        self.liveness = VenueExecutionLiveness()
        self.engine.configure_arb(venue_liveness=self.liveness)
        self.portfolio = Portfolio(msgbus=self.msgbus, cache=self.cache, clock=self.clock)
        self.strategy = Strategy()
        self.strategy.register(
            trader_id=self.trader_id,
            portfolio=self.portfolio,
            msgbus=self.msgbus,
            cache=self.cache,
            clock=self.clock,
        )

    def submit_cmd(
        self,
        leg_key: str,
        expected=("pm:home:0", "oe:away:1"),
        intent: str = "arbitrage",
        opportunity_id: str = "opp-1",
        pair_id: str = "pair-1",
        positions_digest: str | None = None,
        wait_for_legs: bool = True,
    ) -> SubmitOrder:
        positions_baseline = positions_digest or pair_positions_digest(
            self.cache,
            [self.instrument.id],
        )
        order = self.strategy.order_factory.limit(
            self.instrument.id,
            OrderSide.BUY,
            Quantity.from_int(10),
            self.instrument.make_price(0.4),
            tags=[
                f"arb:opportunity_id={opportunity_id}",
                f"arb:pair_id={pair_id}",
                f"arb:leg_key={leg_key}",
                f"arb:expected_legs={','.join(expected)}",
                f"arb:intent={intent}",
                *([] if wait_for_legs else ["arb:wait_for_legs=false"]),
                f"arb:positions_digest={positions_baseline}",
            ],
        )
        return SubmitOrder(
            trader_id=self.trader_id,
            strategy_id=self.strategy.id,
            position_id=None,
            order=order,
            command_id=UUID4(),
            ts_init=self.clock.timestamp_ns(),
        )

    def cancel_cmd(
        self,
        cancel_key: str,
        expected=("cancel-a", "cancel-b"),
        opportunity_id: str = "cancel-opp-1",
        pair_id: str = "pair-1",
    ) -> CancelOrder:
        return CancelOrder(
            trader_id=self.trader_id,
            strategy_id=self.strategy.id,
            instrument_id=self.instrument.id,
            client_order_id=ClientOrderId(cancel_key),
            venue_order_id=None,
            command_id=UUID4(),
            ts_init=self.clock.timestamp_ns(),
            params=cancel_params_from_meta(
                CancelOpportunityMeta(
                    opportunity_id=opportunity_id,
                    pair_id=pair_id,
                    cancel_key=cancel_key,
                    expected_cancels=tuple(expected),
                ),
            ),
        )


def test_barrier_waits_until_all_legs_pass_before_release():
    ctx = _Ctx()
    first = ctx.submit_cmd("pm:home:0")
    second = ctx.submit_cmd("oe:away:1")

    ctx.engine._execute_command(first)
    assert len(ctx.client.commands) == 0

    ctx.engine._execute_command(second)
    assert len(ctx.client.commands) == 2


def test_independent_leg_release_requires_current_positions():
    ctx = _Ctx()
    stale = ctx.submit_cmd("pm:home:0", positions_digest="stale", wait_for_legs=False)
    ctx.engine._execute_command(stale)
    assert len(ctx.client.commands) == 0

    sibling = ctx.submit_cmd("oe:away:1", wait_for_legs=False)
    ctx.engine._execute_command(sibling)
    assert len(ctx.client.commands) == 1


def test_submit_pipeline_trace_preserves_single_leg_dispatch():
    ctx = _Ctx()
    command = ctx.submit_cmd("pm:home:0", expected=("pm:home:0",))

    ctx.engine.execute(command)
    ctx.loop.run_until_complete(asyncio.sleep(0))
    queued = ctx.engine._cmd_queue.get_nowait()
    ctx.engine._execute_command(queued)

    assert str(command.order.client_order_id) not in ctx.engine._arb_submit_enqueued_ns
    assert ctx.client.commands == [command]


def test_pending_cancel_inflight_failure_preserves_missing_order_retries(monkeypatch):
    ctx = _Ctx()
    order = ctx.submit_cmd("pm:home:0", expected=("pm:home:0",)).order
    order.apply(TestEventStubs.order_submitted(order, ctx.client.account_id))
    order.apply(TestEventStubs.order_accepted(order, ctx.client.account_id))
    ctx.cache.add_order(order)
    order.apply(TestEventStubs.order_pending_cancel(order))
    ctx.cache.update_order(order)
    order_id = order.client_order_id
    queries = []
    monkeypatch.setattr(ctx.engine, "_execute_command", queries.append)
    ctx.engine.inflight_check_max_retries = 1
    ctx.engine._recon_check_retries[order_id] = ctx.engine.open_check_missing_retries

    ctx.loop.run_until_complete(ctx.engine._check_inflight_orders())
    assert len(queries) == 1
    assert isinstance(queries[0], QueryOrder)
    assert queries[0].client_order_id == order_id
    assert ctx.engine._recon_check_retries[order_id] == ctx.engine.open_check_missing_retries

    ctx.loop.run_until_complete(ctx.engine._handle_missing_orders_at_venue({order_id}, set()))
    assert order.status == OrderStatus.PENDING_CANCEL
    assert ctx.engine._recon_check_retries[order_id] == ctx.engine.open_check_missing_retries

    ctx.engine._ts_last_query[order_id] -= ctx.engine._inflight_check_threshold_ns
    ctx.loop.run_until_complete(ctx.engine._check_inflight_orders())

    assert order.status == OrderStatus.ACCEPTED
    assert order.is_open
    assert isinstance(order.last_event, OrderCancelRejected)
    assert order.last_event.reason == "UNKNOWN"
    assert order.last_event.reconciliation is True
    assert ctx.engine._recon_check_retries[order_id] == ctx.engine.open_check_missing_retries
    assert order_id not in ctx.engine._inflight_check_attempts
    assert order_id not in ctx.engine._ts_last_query

    monkeypatch.setattr(ctx.engine, "_open_check_threshold_ns", 0)
    ctx.loop.run_until_complete(ctx.engine._handle_missing_orders_at_venue({order_id}, set()))
    assert order.status == OrderStatus.REJECTED
    assert order.last_event.reason == "ORDER_NOT_FOUND_AT_VENUE"
    assert order_id not in ctx.engine._recon_check_retries


@pytest.mark.parametrize("batch_report", [False, True])
def test_pending_cancel_report_does_not_restart_inflight_check(monkeypatch, batch_report):
    ctx = _Ctx()
    order = ctx.submit_cmd("pm:home:0").order
    order.apply(TestEventStubs.order_submitted(order, ctx.client.account_id))
    order.apply(TestEventStubs.order_accepted(order, ctx.client.account_id))
    order.apply(
        TestEventStubs.order_filled(
            order,
            ctx.instrument,
            last_qty=Quantity.from_int(9),
            last_px=order.price,
        ),
    )
    ctx.cache.add_order(order)
    order.apply(TestEventStubs.order_pending_cancel(order))
    ctx.cache.update_order(order)
    order_id = order.client_order_id
    ctx.engine.inflight_check_max_retries = 1
    queries = []
    monkeypatch.setattr(ctx.engine, "_execute_command", queries.append)

    report = OrderStatusReport(
        account_id=ctx.client.account_id,
        instrument_id=order.instrument_id,
        client_order_id=order_id,
        venue_order_id=order.venue_order_id,
        order_side=order.side,
        order_type=order.order_type,
        time_in_force=order.time_in_force,
        order_status=OrderStatus.PARTIALLY_FILLED,
        price=order.price,
        quantity=order.quantity,
        filled_qty=order.filled_qty,
        report_id=UUID4(),
        ts_accepted=0,
        ts_last=0,
        ts_init=0,
    )

    ctx.loop.run_until_complete(ctx.engine._check_inflight_orders())
    assert len(queries) == 1
    assert isinstance(queries[0], QueryOrder)
    query_ts = ctx.engine._ts_last_query[order_id]
    ctx.engine._recon_check_retries[order_id] = 2

    if batch_report:
        ctx.engine._reconcile_order_reports([report], {order_id})
    else:
        assert ctx.engine.reconcile_execution_report(report)

    assert order.status == OrderStatus.PENDING_CANCEL
    assert order_id not in ctx.engine._recon_check_retries
    assert ctx.engine._inflight_check_attempts[order_id] == 1
    assert ctx.engine._ts_last_query[order_id] == query_ts

    ctx.engine._ts_last_query[order_id] -= ctx.engine._inflight_check_threshold_ns
    ctx.loop.run_until_complete(ctx.engine._check_inflight_orders())

    assert len(queries) == 1
    assert order.status == OrderStatus.PARTIALLY_FILLED
    assert order.filled_qty == report.filled_qty
    assert isinstance(order.last_event, OrderCancelRejected)
    assert order.last_event.reason == "UNKNOWN"
    assert order_id not in ctx.engine._inflight_check_attempts
    assert order_id not in ctx.engine._ts_last_query


def test_cancel_barrier_waits_until_all_commands_before_release():
    ctx = _Ctx()
    first = ctx.cancel_cmd("cancel-a")
    second = ctx.cancel_cmd("cancel-b")

    ctx.engine._execute_command(first)
    assert len(ctx.client.commands) == 0

    ctx.engine._execute_command(second)
    assert ctx.client.commands == [first, second]


def test_cancel_barrier_rejects_group_when_other_execution_is_active(monkeypatch):
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}   # #316:同 pair(cancel 默认 pair-1)有执行在飞 → 拒
    rejected = []
    monkeypatch.setattr(
        ctx.engine,
        "_reject_cancel",
        lambda command, reason: rejected.append((command.client_order_id.value, reason)),
    )

    ctx.engine._execute_command(ctx.cancel_cmd("cancel-a"))
    ctx.engine._execute_command(ctx.cancel_cmd("cancel-b"))

    assert [item[0] for item in rejected] == ["cancel-a", "cancel-b"]
    assert len(ctx.client.commands) == 0


def test_cancel_group_is_blocked_by_pending_submit_group(monkeypatch):
    ctx = _Ctx()
    rejected = []
    monkeypatch.setattr(
        ctx.engine,
        "_reject_cancel",
        lambda command, reason: rejected.append((command.client_order_id.value, reason)),
    )
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0"))

    ctx.engine._execute_command(ctx.cancel_cmd("cancel-a"))
    ctx.engine._execute_command(ctx.cancel_cmd("cancel-b"))

    assert [item[0] for item in rejected] == ["cancel-a", "cancel-b"]
    assert ("submit", "opp-1") in ctx.engine._arb_command_groups
    assert ("cancel", "cancel-opp-1") not in ctx.engine._arb_command_groups


def test_cancel_barrier_timeout_rejects_arrived_commands(monkeypatch):
    ctx = _Ctx()
    rejected = []
    monkeypatch.setattr(
        ctx.engine,
        "_reject_cancel",
        lambda command, reason: rejected.append((command.client_order_id.value, reason)),
    )
    ctx.engine._execute_command(ctx.cancel_cmd("cancel-a"))

    timer = SimpleNamespace(name="arb_group_timeout:cancel:cancel-opp-1")
    ctx.engine._on_group_timeout(timer)

    assert rejected == [("cancel-a", "cancel opportunity barrier timeout")]
    assert ("cancel", "cancel-opp-1") not in ctx.engine._arb_command_groups


def test_barrier_releases_when_positions_unchanged_ignoring_open_order_state():
    """#317:barrier 只校验 position 基线;position 不变即 release,open-order 集变化(如窗口内
    正常撤单,改 order 集、不动 position)不再误拒。submit_cmd 用真实 position 基线,release 重算一致。"""
    ctx = _Ctx()
    first = ctx.submit_cmd("pm:home:0")
    second = ctx.submit_cmd("oe:away:1")

    ctx.engine._execute_command(first)
    ctx.engine._execute_command(second)

    assert len(ctx.client.commands) == 2                 # 两腿都 release,无 order-digest 拦截


def test_barrier_denies_all_legs_when_pair_positions_changed(monkeypatch):
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))
    first = ctx.submit_cmd("pm:home:0", positions_digest="baseline")
    second = ctx.submit_cmd("oe:away:1", positions_digest="baseline")
    monkeypatch.setattr(
        "src.arbitrage.execution.engine.pair_positions_digest",
        lambda cache, instrument_ids: "changed",
    )

    ctx.engine._execute_command(first)
    ctx.engine._execute_command(second)

    assert len(ctx.client.commands) == 0
    assert len(_denied_reasons(denied)) == 2
    assert ("submit", "opp-1") not in ctx.engine._arb_command_groups


def test_barrier_denies_legacy_opportunity_without_positions_baseline():
    ctx = _Ctx()
    first = ctx.submit_cmd("pm:home:0")
    second = ctx.submit_cmd("oe:away:1")
    first.order.tags[:] = [tag for tag in first.order.tags if "positions_digest" not in tag]
    second.order.tags[:] = [tag for tag in second.order.tags if "positions_digest" not in tag]

    ctx.engine._execute_command(first)
    ctx.engine._execute_command(second)

    assert len(ctx.client.commands) == 0


def test_barrier_denies_opportunity_when_leg_positions_digests_differ():
    ctx = _Ctx()
    first = ctx.submit_cmd("pm:home:0", positions_digest="first")
    second = ctx.submit_cmd("oe:away:1", positions_digest="second")

    ctx.engine._execute_command(first)
    ctx.engine._execute_command(second)

    assert len(ctx.client.commands) == 0


def test_barrier_deny_blocks_pending_leg():
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))
    first = ctx.submit_cmd("pm:home:0")

    ctx.engine._execute_command(first)
    ctx.msgbus.publish(topic=RISK_LEG_DENIED_TOPIC, msg={
        "opportunity_id": "opp-1",
        "pair_id": "pair-1",
        "leg_key": "oe:away:1",
        "client_order_id": "x",
        "reason": "risk blocked",
    })

    assert len(ctx.client.commands) == 0
    assert denied


def test_barrier_timeout_blocks_pending_leg():
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))
    first = ctx.submit_cmd("pm:home:0")

    ctx.engine._execute_command(first)
    ctx.engine._on_group_timeout(
        type("Evt", (), {"name": "arb_group_timeout:submit:opp-1"})(),
    )

    assert len(ctx.client.commands) == 0
    assert denied


def test_barrier_cancel_only_blocks_all_new_submits_when_residual_exists():
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))
    first = ctx.submit_cmd("pm:home:0")
    second = ctx.submit_cmd("oe:away:1")
    residual = ctx.submit_cmd("pm:home:0").order
    ctx.engine._opportunity_residuals = (
        lambda barrier_ctx: [(ctx.client, ctx.instrument.id, [residual])]
    )

    ctx.engine._execute_command(first)
    ctx.engine._execute_command(second)

    assert len(ctx.client.commands) == 0
    assert ctx.client.residual_cancels == [(ctx.instrument.id, [residual])]
    assert len(denied) == 2


def test_barrier_cancel_only_fires_even_with_execution_session_in_flight():
    """多腿机会:准入后中途冒出在飞执行/撤单 session,cancel-only 动作仍照常触发(不被 ≤1 派生态阻塞)。

    准入闸只在 ctx 创建(首腿)那一刻查同 pair 执行在飞,故 session 必须在首腿之后出现才落到本场景;
    末腿到达时 ctx 已存在、不再查闸,`_release`→`_cancel_only` 也全程不看执行态。
    """
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))
    first = ctx.submit_cmd("pm:home:0")
    second = ctx.submit_cmd("oe:away:1")
    residual = ctx.submit_cmd("pm:home:0").order
    ctx.engine._opportunity_residuals = (
        lambda barrier_ctx: [(ctx.client, ctx.instrument.id, [residual])]
    )

    ctx.engine._execute_command(first)            # 首腿:准入闸 False(无 session)→ ctx 建立
    ctx.client.executing_pairs.add("pair-1")       # 中途:同 pair 撤单/执行 session 冒出(多腿窗口)
    ctx.engine._execute_command(second)            # 末腿:ctx 已存在、不再查闸 → _release → cancel-only

    # cancel-only 不被在飞 session 阻塞:残单撤单照常发起(且新腿仍被拒,不是放行)
    assert ctx.client.residual_cancels == [(ctx.instrument.id, [residual])]
    assert len(ctx.client.commands) == 0
    assert len(denied) == 2


def test_barrier_residual_check_is_pair_wide_even_for_single_leg_opportunity():
    ctx = _Ctx()
    allowed = ctx.submit_cmd("pm:away:0", expected=("pm:away:0",))
    residual_instrument = pm_instrument("match_X", "home", token="tok-home-residual")
    residual = ctx.strategy.order_factory.limit(
        residual_instrument.id,
        OrderSide.BUY,
        Quantity.from_int(10),
        residual_instrument.make_price(0.4),
    )

    class _FakePairRegistry:
        def instrument_ids_for_pair(self, pair_id):
            assert pair_id == "pair-1"
            return {str(allowed.order.instrument_id), str(residual_instrument.id)}

    class _FakeCache:
        def orders_open(self, instrument_id=None):
            return [residual] if str(instrument_id) == str(residual_instrument.id) else []

    fake_engine = type("FakeEngine", (), {})()
    fake_engine._pair_registry = _FakePairRegistry()
    fake_engine._cache = _FakeCache()
    fake_engine._log = ctx.engine._log
    fake_engine._residual_check_instrument_ids = (
        lambda barrier_ctx: ArbLiveExecutionEngine._residual_check_instrument_ids(fake_engine, barrier_ctx)
    )
    fake_engine._client_for_instrument = lambda instrument_id: ctx.client
    fake_engine._find_client_for_command = lambda command: ctx.client
    barrier_ctx = _CommandGroupContext(
        kind="submit",
        group_id="opp-1",
        pair_id="pair-1",
        meta=OpportunityMeta(
            opportunity_id="opp-1",
            pair_id="pair-1",
            leg_key="pm:away:0",
            expected_legs=("pm:away:0",),
        ),
        expected={"pm:away:0"},
        commands={"pm:away:0": allowed},
    )

    residuals = ArbLiveExecutionEngine._opportunity_residuals(fake_engine, barrier_ctx)

    assert residuals == [(ctx.client, residual_instrument.id, [residual])]


# ── #261:barrier 单点 + 纯派生态(#316 起 per-pair ≤1 执行)──────────────
def _denied_reasons(events):
    return [getattr(e, "reason", "") for e in events if type(e).__name__ == "OrderDenied"]


def test_second_opportunity_denied_while_first_waits_in_barrier():
    """派生源 ①:barrier 里还有**同 pair** 非墓碑 ctx → 新同 pair 机会丢弃;跨 pair 放行(#316)。"""
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda e: denied.append(e))

    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0"))          # opp-1(pair-1)第一腿,等第二腿

    # 同 pair(pair-1)新机会 → 拒
    ctx.engine._execute_command(
        ctx.submit_cmd("pm:home:0", opportunity_id="opp-2", pair_id="pair-1"),
    )
    assert ctx.engine._arb_command_groups[("submit", "opp-2")].terminal == "denied"
    assert len(ctx.client.commands) == 0                              # 谁都没下到 venue
    assert any("another opportunity" in r or "denied" in r for r in _denied_reasons(denied))

    # 跨 pair(pair-2)新机会 → 放行(非墓碑,等第二腿)
    ctx.engine._execute_command(
        ctx.submit_cmd("pm:home:0", opportunity_id="opp-3", pair_id="pair-2"),
    )
    assert ctx.engine._arb_command_groups[("submit", "opp-3")].terminal is None


def test_same_pair_opportunity_denied_but_cross_pair_allowed_while_session_live():
    """#316 per-pair ≤1:同 pair 有 session 在飞 → 新同 pair 机会丢弃;跨 pair 机会放行。

    #254 的 PM accepted→fill 无预扣窗口原靠"全局 ≤1 执行"兜底;#264 起 PM calculated account
    在 open/accepted 单上 native locking 占用余额,该窗口不再依赖全局 ≤1(见 refactor.md #316/#254),
    故执行槽收窄为 per-pair、跨 pair 并发放行。
    """
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}                           # pair-1 有 session 在飞
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda e: denied.append(e))

    # 同 pair(pair-1)新机会 → 拒(墓碑)
    ctx.engine._execute_command(
        ctx.submit_cmd("pm:home:0", opportunity_id="opp-2", pair_id="pair-1"),
    )
    assert ctx.engine._arb_command_groups[("submit", "opp-2")].terminal == "denied"
    assert len(ctx.client.commands) == 0
    assert _denied_reasons(denied)

    # 跨 pair(pair-2)新机会 → 放行(ctx 建立、非墓碑,等第二腿)
    ctx.engine._execute_command(
        ctx.submit_cmd("pm:home:0", opportunity_id="opp-3", pair_id="pair-2"),
    )
    assert ctx.engine._arb_command_groups[("submit", "opp-3")].terminal is None


def test_tombstone_denies_late_legs_and_pops_when_complete():
    """墓碑:被拒机会的后到腿立刻被拒;`denied` 集齐即提前 pop,不空等 barrier timer。

    没有墓碑的话会出现「B1 被拒 → A 执行结束 → B2 另建 ctx 空等 2s」,那个 ctx 期间
    会挡住合法新机会。
    """
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0", opportunity_id="opp-2"))
    assert ctx.engine._arb_command_groups[("submit", "opp-2")].terminal == "denied"

    ctx.client.executing_pairs.clear()                               # 执行结束
    ctx.engine._execute_command(ctx.submit_cmd("oe:away:1", opportunity_id="opp-2"))

    # 后到腿没有另建 ctx、没有被放行;墓碑已随 denied 集齐被清掉
    assert len(ctx.client.commands) == 0
    assert ("submit", "opp-2") not in ctx.engine._arb_command_groups


def test_tombstone_does_not_block_a_legitimate_new_opportunity():
    """墓碑自身必须被 `_other_execution_in_flight` 跳过,否则它会挡住别人。"""
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0", opportunity_id="opp-2"))
    assert ctx.engine._arb_command_groups[("submit", "opp-2")].terminal == "denied"

    ctx.client.executing_pairs.clear()
    assert ctx.engine._other_execution_in_flight_for_pair("pair-1") is False   # 墓碑不算在飞


def test_tombstone_is_reclaimed_by_barrier_timer_when_legs_never_complete():
    """结构保证:某腿根本没发出(如 submitter 的 instrument 缺失)→ `denied` 永远凑不齐,
    只能靠 barrier timer 回收。提前 pop 是路径,timer 是保证,不能只留路径。"""
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0", opportunity_id="opp-2"))
    assert ("submit", "opp-2") in ctx.engine._arb_command_groups

    ctx.engine._on_group_timeout(
        type("Evt", (), {"name": "arb_group_timeout:submit:opp-2"})(),
    )
    assert ("submit", "opp-2") not in ctx.engine._arb_command_groups


def test_new_opportunity_allowed_once_nothing_in_flight():
    """闸不是单向的:执行结束后新机会必须能正常通过(验非空断言)。"""
    ctx = _Ctx()
    ctx.client.executing_pairs = {"pair-1"}
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0", opportunity_id="opp-2"))
    assert len(ctx.client.commands) == 0

    ctx.client.executing_pairs.clear()
    ctx.engine._execute_command(ctx.submit_cmd("pm:home:0", opportunity_id="opp-3"))
    ctx.engine._execute_command(ctx.submit_cmd("oe:away:1", opportunity_id="opp-3"))
    assert len(ctx.client.commands) == 2                                # 两腿都下到 venue


# ── #263:leg_denied 早于 sibling ctx 的竞态(拒单通知先到)──────────────
def test_leg_denied_before_sibling_ctx_leaves_no_orphan():
    """Risk 队列发的 leg_denied 早于 Exec 队列建 ctx → 建持久墓碑,sibling 腿命中被拒,不成孤儿。

    #263 前:`ctx is None → return` 丢弃拒单;sibling 腿随后建 ctx 成孤儿,占住全局执行槽
    直到 barrier 超时(#261 后阻断所有机会 → deny 风暴)。这里验证 sibling 腿到达时被立即拒、
    且机会即时清出 `_arb_command_groups`(denied 集齐),不占槽。
    """
    ctx = _Ctx()
    denied = []
    ctx.msgbus.subscribe(topic="events.order.*", handler=lambda event: denied.append(event))

    # 拒单通知先到(sibling 的 ctx 还没建),带 expected_legs
    ctx.msgbus.publish(topic=RISK_LEG_DENIED_TOPIC, msg={
        "opportunity_id": "opp-1",
        "pair_id": "pair-1",
        "leg_key": "oe:away:1",
        "expected_legs": ["pm:home:0", "oe:away:1"],
        "client_order_id": "x",
        "reason": "NOTIONAL_LESS_THAN_MIN",
    })
    # 墓碑已建、在等 sibling,但对全局闸不算"在执行"
    assert ("submit", "opp-1") in ctx.engine._arb_command_groups
    assert ctx.engine._other_execution_in_flight_for_pair("pair-1") is False

    # sibling(过 Risk 的那条腿)随后到 barrier
    sibling = ctx.submit_cmd("pm:home:0")
    ctx.engine._execute_command(sibling)

    assert len(ctx.client.commands) == 0                 # sibling 没下到 venue
    assert denied                                        # sibling 被拒
    assert ("submit", "opp-1") not in ctx.engine._arb_command_groups


def test_leg_denied_tombstone_reclaimed_by_timer_when_sibling_never_arrives():
    """结构兜底:sibling 腿始终不来(如它也在 Risk 被拒但通知丢失)→ barrier timer 回收墓碑。"""
    ctx = _Ctx()
    ctx.msgbus.publish(topic=RISK_LEG_DENIED_TOPIC, msg={
        "opportunity_id": "opp-1",
        "pair_id": "pair-1",
        "leg_key": "oe:away:1",
        "expected_legs": ["pm:home:0", "oe:away:1"],   # 两腿,只来了一条拒单
        "client_order_id": "x",
        "reason": "risk blocked",
    })
    assert ("submit", "opp-1") in ctx.engine._arb_command_groups

    ctx.engine._on_group_timeout(
        type("Evt", (), {"name": "arb_group_timeout:submit:opp-1"})(),
    )
    assert ("submit", "opp-1") not in ctx.engine._arb_command_groups


def test_leg_denied_without_expected_legs_cleans_immediately():
    """expected_legs 缺失(非 arb / 旧格式)→ 退化为无竞态保护:立即清,不留墓碑。"""
    ctx = _Ctx()
    ctx.msgbus.publish(topic=RISK_LEG_DENIED_TOPIC, msg={
        "opportunity_id": "opp-1",
        "pair_id": "pair-1",
        "leg_key": "oe:away:1",
        "client_order_id": "x",
        "reason": "risk blocked",
    })
    assert ("submit", "opp-1") not in ctx.engine._arb_command_groups


def test_stale_order_report_batch_is_discarded_at_engine_boundary(monkeypatch):
    ctx = _Ctx()
    command = ctx.submit_cmd("pm:home:0", expected=("pm:home:0",))
    command.order.apply(TestEventStubs.order_submitted(command.order, ctx.client.account_id))
    ctx.cache.add_order(command.order)
    snapshot = SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: False)

    async def fake_query(_command):
        return GuardedReports([], snapshot=snapshot)

    ctx.client.generate_order_status_reports = fake_query
    reports, venue_reported_ids = ctx.loop.run_until_complete(
        ctx.engine._query_order_status_reports(),
    )

    assert reports == []
    assert venue_reported_ids == {command.order.client_order_id}
    assert ctx.liveness.order_alive(ctx.client.venue)


def test_stale_position_report_batch_is_failed_at_engine_boundary(monkeypatch):
    ctx = _Ctx()
    snapshot = SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: False)
    report = SimpleNamespace(account_id=ctx.client.account_id, instrument_id=ctx.instrument.id)

    async def fake_query(_command):
        return GuardedReports([report], snapshot=snapshot)

    ctx.client.generate_position_status_reports = fake_query
    venue_positions, failed_venues = ctx.loop.run_until_complete(
        ctx.engine._query_position_status_reports(),
    )

    assert venue_positions == {}
    assert failed_venues == {ctx.client.venue}
    assert ctx.liveness.position_alive(ctx.client.venue)


def test_periodic_order_query_exception_marks_only_order_dead():
    ctx = _Ctx()
    ctx.liveness.mark_order_alive(ctx.client.venue)
    ctx.liveness.mark_position_alive(ctx.client.venue)
    order = ctx.submit_cmd("pm:home:0", expected=("pm:home:0",)).order
    order.apply(TestEventStubs.order_submitted(order, ctx.client.account_id))
    order.apply(TestEventStubs.order_accepted(order, ctx.client.account_id))
    ctx.cache.add_order(order)

    async def fake_query(_command):
        raise RuntimeError("order unavailable")

    ctx.client.generate_order_status_reports = fake_query
    reports, venue_reported_ids = ctx.loop.run_until_complete(
        ctx.engine._query_order_status_reports(),
    )
    ctx.engine._recon_check_retries[order.client_order_id] = 1
    ctx.loop.run_until_complete(
        ctx.engine._handle_missing_orders_at_venue(
            {order.client_order_id},
            venue_reported_ids,
        ),
    )

    assert reports == []
    assert venue_reported_ids == {order.client_order_id}
    assert ctx.engine._recon_check_retries[order.client_order_id] == 1
    assert not ctx.liveness.order_alive(ctx.client.venue)
    assert ctx.liveness.position_alive(ctx.client.venue)


def test_external_open_order_reconciliation_indexes_account_and_execution_client():
    ctx = _Ctx()
    account_id = AccountId("POLYMARKET-001")
    ctx.client._set_account_id(account_id)
    client_order_id = ClientOrderId("EXTERNAL-OPEN-1")
    venue_order_id = VenueOrderId("VENUE-OPEN-1")
    report = OrderStatusReport(
        account_id=None,
        instrument_id=ctx.instrument.id,
        client_order_id=client_order_id,
        venue_order_id=venue_order_id,
        order_side=OrderSide.BUY,
        order_type=OrderType.LIMIT,
        time_in_force=TimeInForce.GTC,
        order_status=OrderStatus.ACCEPTED,
        price=Price.from_str("0.40"),
        quantity=Quantity.from_int(5),
        filled_qty=Quantity.zero(6),
        report_id=UUID4(),
        ts_accepted=ctx.clock.timestamp_ns(),
        ts_last=ctx.clock.timestamp_ns(),
        ts_init=ctx.clock.timestamp_ns(),
    )

    assert ctx.engine._reconcile_order_report(report, trades=[])

    order = ctx.cache.order(client_order_id)
    assert order is not None
    assert order.status == OrderStatus.ACCEPTED
    assert report.account_id == account_id
    assert order.account_id == account_id
    assert ctx.cache.client_id(client_order_id) == ctx.client.id
    assert ctx.cache.client_order_id(venue_order_id) == client_order_id


def test_periodic_position_query_exception_marks_only_position_dead():
    ctx = _Ctx()
    ctx.liveness.mark_order_alive(ctx.client.venue)
    ctx.liveness.mark_position_alive(ctx.client.venue)

    async def fake_query(_command):
        raise RuntimeError("position unavailable")

    ctx.client.generate_position_status_reports = fake_query
    venue_positions, failed_venues = ctx.loop.run_until_complete(
        ctx.engine._query_position_status_reports(),
    )

    assert venue_positions == {}
    assert failed_venues == {ctx.client.venue}
    assert ctx.liveness.order_alive(ctx.client.venue)
    assert not ctx.liveness.position_alive(ctx.client.venue)


def test_mass_status_delegates_to_super_with_per_pair_guard(monkeypatch):
    """#318:启动 mass-status 不再整体 abort;逐 report 的 per-pair 判定交给 super 里的
    `_reconciliation_report_is_current`。super 被 mock,验证委托发生(不 all-or-nothing)。"""
    ctx = _Ctx()
    snapshot = SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: False)
    parent_calls = []

    def fake_reconcile(_engine, _mass_status):
        parent_calls.append(True)
        return True

    monkeypatch.setattr(LiveExecutionEngine, "_reconcile_execution_mass_status", fake_reconcile)
    mass_status = SimpleNamespace(
        client_id=ctx.client.id,
        _arb_reconciliation_batches={
            "position": GuardedReports([], snapshot=snapshot),
        },
    )
    result = ctx.engine._reconcile_execution_mass_status(mass_status)

    assert result is True
    assert parent_calls == [True]
    assert ctx.engine._arb_startup_position_reconcile_clients == [ctx.client]


def test_valid_position_report_batch_commits_deferred_payload():
    ctx = _Ctx()
    snapshot = SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: True)
    applied = []

    async def fake_query(_command):
        return GuardedReports([], snapshot=snapshot, payload={"instrument": 1.25})

    ctx.client.generate_position_status_reports = fake_query
    ctx.client.apply_reconciliation_batch = lambda kind, batch, applied_instruments: applied.append(
        (kind, batch.payload),
    )
    venue_positions, failed_venues = ctx.loop.run_until_complete(
        ctx.engine._query_position_status_reports(),
    )

    assert venue_positions == {}
    assert failed_venues == set()
    assert applied == [("position", {"instrument": 1.25})]


def test_valid_position_batch_selective_offset_and_fresh_snapshot():
    """#318:position 批通过后 realized offset 按通过的 instrument 选择性 commit,且给通过的 report
    附上重新捕获的 fresh 真快照(供 NT 逐 report 应用前 per-pair 校验)。"""
    ctx = _Ctx()
    ledger = RealizedPnlLedger()
    ctx.client._realized_pnl_ledger = ledger
    report = SimpleNamespace(instrument_id=ctx.instrument.id)
    snapshot = SimpleNamespace(
        is_current_for_instruments=lambda client, instrument_ids: True,
        kind="position",
    )
    applied = []

    async def fake_query(_command):
        return GuardedReports(
            [report],
            snapshot=snapshot,
            payload={str(ctx.instrument.id): 1.25},
        )

    def apply_batch(kind, batch, applied_instruments):
        applied.append((kind, set(applied_instruments)))

    ctx.client.generate_position_status_reports = fake_query
    ctx.client.apply_reconciliation_batch = apply_batch

    venue_positions, failed_venues = ctx.loop.run_until_complete(
        ctx.engine._query_position_status_reports(),
    )

    assert venue_positions == {ctx.instrument.id: report}
    assert failed_venues == set()
    assert applied == [("position", {str(ctx.instrument.id)})]
    assert isinstance(report._arb_reconciliation_snapshot, ReconciliationStateSnapshot)
    assert report._arb_reconciliation_snapshot.kind == "position"


def test_position_batch_validates_and_commits_closed_only_realized_instrument():
    """Realized payload 中没有 PositionReport 的 closed-only instrument 也必须经摘要校验后提交。"""
    ctx = _Ctx()
    current_id = str(ctx.instrument.id)
    closed_only_id = "closed-only.POLYMARKET"
    checked = []
    snapshot = SimpleNamespace(
        is_current_for_instruments=lambda client, instrument_ids: checked.append(
            {str(instrument_id) for instrument_id in instrument_ids},
        ) or True,
        kind="position",
    )
    report = SimpleNamespace(instrument_id=ctx.instrument.id)
    applied = []

    async def fake_query(_command):
        return GuardedReports(
            [report],
            snapshot=snapshot,
            payload={current_id: 0.75, closed_only_id: -0.75},
        )

    ctx.client.generate_position_status_reports = fake_query
    ctx.client.apply_reconciliation_batch = (
        lambda kind, batch, applied_instruments: applied.append(set(applied_instruments))
    )

    ctx.loop.run_until_complete(ctx.engine._query_position_status_reports())

    assert {current_id} in checked
    assert {closed_only_id} in checked
    assert applied == [{current_id, closed_only_id}]


def test_position_batch_skips_stale_closed_only_realized_instrument():
    """closed-only instrument 在请求期间变化时仍受 #318 保护,不得提交陈旧 realized。"""
    ctx = _Ctx()
    current_id = str(ctx.instrument.id)
    closed_only_id = "closed-only.POLYMARKET"
    snapshot = SimpleNamespace(
        is_current_for_instruments=lambda client, instrument_ids: closed_only_id not in {
            str(instrument_id) for instrument_id in instrument_ids
        },
        kind="position",
    )
    report = SimpleNamespace(instrument_id=ctx.instrument.id)
    applied = []

    async def fake_query(_command):
        return GuardedReports(
            [report],
            snapshot=snapshot,
            payload={current_id: 0.75, closed_only_id: -0.75},
        )

    ctx.client.generate_position_status_reports = fake_query
    ctx.client.apply_reconciliation_batch = (
        lambda kind, batch, applied_instruments: applied.append(set(applied_instruments))
    )

    venue_positions, failed_venues = ctx.loop.run_until_complete(
        ctx.engine._query_position_status_reports(),
    )

    assert venue_positions == {ctx.instrument.id: report}
    assert failed_venues == {ctx.client.venue}
    assert applied == [{current_id}]


def test_mass_status_commits_closed_only_realized_instrument_after_validation(monkeypatch):
    """启动 mass-status 同样不能因 closed-only instrument 没有 report 而漏提交。"""
    ctx = _Ctx()
    closed_only_id = "closed-only.POLYMARKET"
    checked = []
    applied = []
    snapshot = SimpleNamespace(
        is_current_for_instruments=lambda client, instrument_ids: checked.append(
            {str(instrument_id) for instrument_id in instrument_ids},
        ) or True,
    )
    batch = GuardedReports([], snapshot=snapshot, payload={closed_only_id: -0.75})
    mass_status = SimpleNamespace(
        client_id=ctx.client.id,
        _arb_reconciliation_batches={"position": batch},
    )

    monkeypatch.setattr(
        LiveExecutionEngine,
        "_reconcile_execution_mass_status",
        lambda _engine, _mass_status: True,
    )
    ctx.client.apply_reconciliation_batch = (
        lambda kind, deferred, applied_instruments: applied.append(set(applied_instruments))
    )

    assert ctx.engine._reconcile_execution_mass_status(mass_status) is True
    assert checked == [{closed_only_id}]
    assert applied == [{closed_only_id}]


def test_stale_single_order_report_is_discarded_at_apply_boundary(monkeypatch):
    ctx = _Ctx()
    parent_calls = []

    def fake_reconcile(_engine, _report, _trades, _is_external=True):
        parent_calls.append(True)
        return True

    monkeypatch.setattr(LiveExecutionEngine, "_reconcile_order_report", fake_reconcile)
    report = SimpleNamespace(
        id="report-1",
        account_id=ctx.client.account_id,
        instrument_id=ctx.instrument.id,
        _arb_reconciliation_snapshot=SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: False),
    )

    assert ctx.engine._reconcile_order_report(report, []) is False
    assert parent_calls == []


def test_flat_position_report_inherits_empty_batch_snapshot(monkeypatch):
    ctx = _Ctx()
    parent_calls = []

    def fake_reconcile(_engine, _report):
        parent_calls.append(True)
        return True

    monkeypatch.setattr(LiveExecutionEngine, "_reconcile_position_report", fake_reconcile)
    snapshot = SimpleNamespace(is_current_for_instruments=lambda client, instrument_ids: False)
    ctx.engine._arb_position_reconciliation_snapshots[ctx.instrument.id.venue] = snapshot

    report = ctx.engine._create_flat_position_report(
        ctx.instrument.id,
        ctx.client.account_id,
    )

    assert report._arb_reconciliation_snapshot is snapshot
    assert ctx.engine._reconcile_position_report(report) is False
    assert parent_calls == []


@pytest.mark.parametrize("payout", [Decimal("1"), Decimal("0.5")])
def test_settlement_reconciliation_uses_payout_not_market_price(monkeypatch, payout):
    ctx = _Ctx()
    report = ctx.engine._create_flat_position_report(ctx.instrument.id, AccountId("POLYMARKET-001"))
    report._settlement_price = payout

    def unexpected(*args, **kwargs):
        pytest.fail("结算不得按盘面推算价格或复用历史订单")

    monkeypatch.setattr("nautilus_trader.live.execution_engine.calculate_reconciliation_price", unexpected)
    monkeypatch.setattr(ctx.engine, "_find_matching_cached_order", unexpected)
    adjustment = ctx.engine._create_position_reconciliation_report(
        report, ctx.instrument, Decimal("5"), ctx.instrument.make_qty(5), Decimal("0.40"),
    )

    assert adjustment.avg_px == payout
    assert adjustment.order_side == OrderSide.SELL
    assert adjustment._is_settlement


def test_periodic_position_reconcile_refreshes_authoritative_balance_last(monkeypatch):
    ctx = _Ctx()
    events = []

    async def refresh_balance():
        events.append("balance_refreshed")

    async def fake_check(engine):
        events.append("position_applied")
        engine._arb_position_reconcile_clients = [ctx.client]

    ctx.client._refresh_account_state_after_position_reconcile = refresh_balance
    monkeypatch.setattr(LiveExecutionEngine, "_check_positions_consistency", fake_check)

    ctx.loop.run_until_complete(ctx.engine._check_positions_consistency())

    assert events == ["position_applied", "balance_refreshed"]


def test_startup_reconcile_refreshes_authoritative_balance_last(monkeypatch):
    ctx = _Ctx()
    events = []

    async def refresh_balance():
        assert not ctx.engine._startup_reconciliation_event.is_set()
        events.append("balance_refreshed")

    async def fake_reconcile(engine, _timeout_secs=10.0):
        events.append("position_applied")
        engine._arb_startup_position_reconcile_clients = [ctx.client]
        engine._startup_reconciliation_event.set()
        return True

    ctx.client._refresh_account_state_after_position_reconcile = refresh_balance
    monkeypatch.setattr(LiveExecutionEngine, "reconcile_execution_state", fake_reconcile)

    result = ctx.loop.run_until_complete(ctx.engine.reconcile_execution_state())

    assert result is True
    assert events == ["position_applied", "balance_refreshed"]
    assert ctx.engine._startup_reconciliation_event.is_set()
