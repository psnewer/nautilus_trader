"""历史策略回放对生产 profit gate 的接线测试。"""

from types import SimpleNamespace

import pytest

from scripts.arbitrage_audit.replay_strategy_log import _associate_historical_trend_directions
from scripts.arbitrage_audit.replay_strategy_log import _Cache
from scripts.arbitrage_audit.replay_strategy_log import _historical_trend_baseline
from scripts.arbitrage_audit.replay_strategy_log import _Instrument
from scripts.arbitrage_audit.replay_strategy_log import _load_paper_frames
from scripts.arbitrage_audit.replay_strategy_log import _paper_payload
from scripts.arbitrage_audit.replay_strategy_log import _PaperReplay
from scripts.arbitrage_audit.replay_strategy_log import _Portfolio
from scripts.arbitrage_audit.replay_strategy_log import _parse_log
from scripts.arbitrage_audit.replay_strategy_log import _parse_start_price_change
from scripts.arbitrage_audit.replay_strategy_log import _replay_pair
from scripts.arbitrage_audit.replay_strategy_log import _Registry
from scripts.arbitrage_audit.replay_strategy_log import _strategy_risk_config
from scripts.arbitrage_audit.replay_strategy_log import _trigger_ratio_at_order
from src.arbitrage.common.tennis_score import tennis_set_games
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.consecutive_triggers import TriggerObservation
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.actions.serve_gate import ServeGateAction
from src.arbitrage.strategy.condition import EvalContext


@pytest.mark.asyncio
async def test_replay_serve_gate_can_resolve_both_sides():
    pair = "Tennis|Home|Away"
    cache = _Cache("atp")
    cache.set_books([
        {"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.28, "best_ask": 0.29},
        {"venue": "POLYMARKET", "outcome": "no", "best_bid": 0.71, "best_ask": 0.72},
    ])
    ctx = EvalContext(
        pair_id=pair,
        cache=cache,
        pair_registry=_Registry(pair, 1),
        sports_store=SimpleNamespace(get=lambda _: SimpleNamespace(first_serve="away", score="1-2")),
    )
    ctx.scratch["legs"] = [
        {"instrument_id": "pmyes.POLYMARKET"},
        {"instrument_id": "pmno.POLYMARKET"},
    ]

    await ServeGateAction(serve=False).execute(ctx)

    assert ctx.scratch["legs"] == [{"instrument_id": "pmno.POLYMARKET"}]


def test_replay_next_gen_uses_short_sets_with_atp_binding():
    pair = "Tennis|Home|Away"
    cache = _Cache("atp", "Next Gen ATP Finals")
    cache.set_books([{"venue": "ORBITEXCH", "outcome": "yes", "best_bid": 0.48, "best_ask": 0.49}])

    assert tennis_set_games(cache, _Registry(pair, 1), pair) == 4
    assert cache.instrument("oeyes.ORBITEXCH").info["competition_raw"] == "atp"


def test_replay_resolves_risk_for_selected_strategy():
    config = {
        "risk": {"max_probability": 0.9, "prob_buy_only": True, "match_tp": 0.2},
        "strategy": {"strategies": {
            "atp": {"risk": {"max_probability": 0.8, "prob_buy_only": False}},
            "wta": {},
        }},
    }
    assert _strategy_risk_config(config, "wta") == config["risk"]
    atp = _strategy_risk_config(config, "atp")
    assert (atp["max_probability"], atp["prob_buy_only"], atp["match_tp"]) == (0.8, False, 0.2)


def _observation(ts_ns: int, score: str, outcome: str) -> TriggerObservation:
    return TriggerObservation(
        ts_ns=ts_ns,
        event_name="MarketOrderBookDeltas",
        score_raw=score,
        score_key=score_key(score),
        outcome=outcome,
        legs=(),
        candidate_ids=(),
        rates=(),
        passed=True,
    )


def test_historical_trend_directions_ignore_pair_in_flight_schedule() -> None:
    pair = "Tennis|A|B"
    associated = _associate_historical_trend_directions(
        {pair: {100: (), 110: ()}},
        {pair: {110}},
        {pair: [130]},
        {pair: [(120, "no", "down")]},
    )

    assert associated == {pair: {100: {"no": "down"}}}


def test_historical_skip_matches_request_id_and_supports_old_logs(tmp_path) -> None:
    path = tmp_path / "nohup.out"
    pair = "Tennis|A|B"
    schedule = f"Strategy evaluate scheduled: pair_id={pair}, sport=Tennis, "
    skip = f"Strategy evaluate skipped: pair_id={pair}, reason=pair_in_flight"
    event = "event=OrderBookDeltas, order_books=[]"
    messages = [
        schedule + "request_id=1, " + event,
        schedule + "request_id=2, " + event,
        skip + ", request_id=1",
        schedule + event,
        skip,
    ]
    path.write_text("".join(
        f"2026-12-22T01:00:00.{index:09d}Z [INFO] {message}\n"
        for index, message in enumerate(messages, 1)
    ))

    evaluations, _, _, _, _, _, skipped, _, _ = _parse_log(path, set(), {})
    assert skipped[pair] == {ts for ts in evaluations[pair] if ts % 1_000_000_000 in {1, 4}}


@pytest.mark.asyncio
async def test_paper_market_log_fills_resting_sell_when_only_bid_changes(tmp_path) -> None:
    path = tmp_path / "nohup.out"
    pair = "Tennis|A|B"
    path.write_text(
        'Paper trade frame: {"pair_id":"Tennis|A|B","ts_processed":100,"ticks":[]}\n'
        'Paper market frame: {"pair_id":"Tennis|A|B","ts_processed":100,"books":[["yes",0.42,0.45]]}\n'
    )
    trades, markets = _load_paper_frames(path, {pair})
    market = markets[pair][0]
    assert trades[pair][0]["_line"] < market["_line"]
    paper = _PaperReplay(pair, 10_000.0)
    cache = _Cache("ATP")
    token = "pmyes.POLYMARKET"
    try:
        await paper.exchange._on_market_prices(token, 0.40, 0.45)
        buy = await paper.exchange.place(_paper_payload(token, "BUY", 0.45, 5, 1, "GTC", False))
        assert paper.store.order(buy["orderID"])["status"] == "MATCHED"
        sell = await paper.exchange.place(_paper_payload(token, "SELL", 0.42, 5, 2, "GTC", False))
        assert paper.store.order(sell["orderID"])["status"] == "LIVE"

        await paper.feed_market_frame(cache, market, "2-1", "S1")

        assert paper.store.order(sell["orderID"])["status"] == "MATCHED"
    finally:
        await paper.close()


def test_historical_trend_baseline_preserves_recorded_direction() -> None:
    baseline = _historical_trend_baseline(
        {"yes": 0.60, "no": 0.25316456},
        {"no": "down"},
    )

    assert baseline is not None
    assert baseline["yes"] == 0.60
    assert baseline["no"] > 0.25316456


def test_historical_trend_baseline_rejects_invalid_direction() -> None:
    assert _historical_trend_baseline(
        {"yes": 0.60, "no": 0.40},
        {"no": "unknown"},
    ) is None


def test_parse_production_start_price_change() -> None:
    captured = _parse_start_price_change(
        "Start price captured: pair=Tennis|A|B game=123 source=PMSPORTS "
        "prices={'yes': 0.49, 'no': 0.53}",
    )
    updated = _parse_start_price_change(
        "Start price updated at draw: pair=Tennis|A|B game=123 source=PMSPORTS "
        "prices={'yes': 0.15, 'no': 0.86}",
    )

    assert captured == ("Tennis|A|B", False, "PMSPORTS", {"yes": 0.49, "no": 0.53})
    assert updated == ("Tennis|A|B", True, "PMSPORTS", {"yes": 0.15, "no": 0.86})


def test_parse_production_start_price_change_rejects_incomplete_prices() -> None:
    assert _parse_start_price_change(
        "Start price captured: pair=Tennis|A|B game=123 source=PMSPORTS "
        "prices={'yes': 0.49}",
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ask_no", "recorded_draw", "expected"),
    [
        (0.45, [], {"yes": 0.55, "no": 0.45}),
        (0.65, [], {}),
        (0.45, [(45, True, "PMSPORTS", {"yes": 0.49, "no": 0.52})], {"yes": 0.49, "no": 0.52}),
    ],
)
async def test_replay_draw_can_set_start_price_without_pre_match_prices(
    ask_no, recorded_draw, expected,
) -> None:
    books = repr([
        {"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.54, "best_ask": 0.55},
        {"venue": "POLYMARKET", "outcome": "no", "best_bid": ask_no - 0.01, "best_ask": ask_no},
    ])
    _, _, _, _, prices = await _replay_pair(
        "Tennis|A|B",
        123,
        {25: ("MarketOrderBookDeltas", books)},
        [(20, "1-0", "S1", "InProgress"), (40, "1-1", "S1", "InProgress")],
        [(10, "IN_PLAY", "FLASHSCORE")],
        [],
        recorded_draw,
        set(),
        {},
        {"strategy": {}, "arbitrage": {"share": 5.05, "max_leg_share": 10, "fx": 1}},
        "atp",
    )
    assert prices.first_price == {}
    assert prices.start_price == expected


def test_replay_pm_instrument_uses_production_minimums() -> None:
    instrument = _Instrument("pmno.POLYMARKET", "POLYMARKET", "no", "atp")

    assert instrument.min_quantity == 5.0
    assert "min_buy_notional" not in instrument.info


def test_trigger_ratio_uses_live_store_and_current_draw_boundary() -> None:
    pair = "Tennis|A|B"
    history_key = "pre_rebate_original_leg"
    store = ConsecutiveTriggerStore()
    for observation in (
        _observation(11, "0-0", "yes"),
        _observation(21, "1-0", "yes"),
        _observation(31, "1-1", "no"),
        _observation(41, "2-1", "yes"),
        _observation(51, "2-2", "no"),
        _observation(61, "3-2", "yes"),
    ):
        store.append(pair, history_key, observation)
    sports = SimpleNamespace(
        get=lambda _game_id: SimpleNamespace(score="3-2"),
        score_history=lambda _game_id: tuple(
            SimpleNamespace(score=score, ts_event=ts_ns)
            for ts_ns, score in (
                (10, "0-0"),
                (20, "1-0"),
                (30, "1-1"),
                (40, "2-1"),
                (50, "2-2"),
                (60, "3-2"),
            )
        ),
    )

    assert _trigger_ratio_at_order(
        trigger_store=store,
        sports_store=sports,
        pair_id=pair,
        game_id=1,
        history_key=history_key,
        when=None,
    ) == "4:2"
    assert _trigger_ratio_at_order(
        trigger_store=store,
        sports_store=sports,
        pair_id=pair,
        game_id=1,
        history_key=history_key,
        when="current_draw",
    ) == "3:1"


@pytest.mark.asyncio
async def test_closed_profit_triggers_production_match_tp_gate() -> None:
    paper = _PaperReplay("Tennis|A|B", 10_000.0)
    token_id = "pmyes.POLYMARKET"
    try:
        await paper.exchange._on_market_prices(token_id, 0.30, 0.31)
        buy = await paper.exchange.place(
            _paper_payload(token_id, "BUY", 0.31, 5.05, 1, "GTC", False),
        )
        assert buy["success"] is True

        await paper.exchange._on_market_prices(token_id, 0.83, 0.84)
        sell = await paper.exchange.place(
            _paper_payload(token_id, "SELL", 0.83, 5.05, 2, "GTC", False),
        )
        assert sell["success"] is True

        portfolio = _Portfolio(paper)
        exposures = portfolio.outcome_exposures("Tennis|A|B")
        assert exposures["yes"].net_profit == pytest.approx(2.626)
        assert exposures["no"].net_profit == pytest.approx(2.626)
        open_only = portfolio.outcome_exposures("Tennis|A|B", include_realized_pnl=False)
        assert all(exposure.net_profit == 0.0 for exposure in open_only.values())

        allowed, reason = paper.profit_gate_allows(
            [{"instrument_id": "pmno.POLYMARKET", "intent": "arbitrage"}],
            {"match_tp": 0.01, "match_sl": -0.01},
            5.05,
        )
        assert allowed is False
        assert reason == "match_tp gate: pair=Tennis|A|B all_profit>0.0505"
    finally:
        await paper.close()


@pytest.mark.asyncio
async def test_recovery_order_keeps_production_profit_gate_exception() -> None:
    paper = _PaperReplay("Tennis|A|B", 10_000.0)
    try:
        allowed, reason = paper.profit_gate_allows(
            [{"instrument_id": "pmyes.POLYMARKET", "intent": "recovery"}],
            {"match_tp": -1.0, "match_sl": -2.0},
            5.05,
        )
        assert allowed is True
        assert reason == ""
    finally:
        await paper.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage_mode", [False, True])
async def test_dynamic_replay_orders_frames_across_matches_before_applying_result(tmp_path, monkeypatch, stage_mode):
    from scripts.arbitrage_audit.replay_strategy_log import _load_match_outcomes
    from scripts.arbitrage_audit.replay_strategy_log import _load_tournament_stages
    from scripts.arbitrage_audit.replay_strategy_log import _replay_dynamic
    from src.arbitrage.strategy import registry as registry_module
    from src.arbitrage.strategy.bool_expr import AndExpr
    from src.arbitrage.strategy.bool_expr import OrExpr
    from src.arbitrage.strategy.condition import Action
    from src.arbitrage.strategy.condition import Condition
    from src.arbitrage.strategy.enjure import POST, PRE, START
    from src.arbitrage.strategy.registry import BindingDecision
    from src.arbitrage.strategy.registry import Strategy
    from src.arbitrage.strategy.registry import StrategyRegistry

    log = tmp_path / "nohup.out"
    line = (
        "2026-12-12T09:00:00.000000002Z [INFO] Match outcome confirmed: game=999 "
        "winner=away source=FLASHSCORE event_id=e1 scopes=(('finished', 'ATP', 'Tennis'),)\n"
    )
    stage_line = (
        "2026-12-12T09:00:00.000000002Z [INFO] PM discovery: Flashscore round game=100 "
        "{'stage': 'main_later'}\n"
    )
    log.write_text(line + line + stage_line)
    outcomes = _load_match_outcomes(log)
    assert len(outcomes) == 1
    timestamp = outcomes[0].ts_event
    seen = []

    class RecordStrategy(Action):
        def __init__(self, label):
            self.label = label

        async def execute(self, ctx):
            seen.append((ctx.pair_id, self.label))

    registry = StrategyRegistry()
    labels = (PRE, POST, START) if stage_mode else ("old", "new")
    for index, label in enumerate(labels):
        definition = Strategy(
            "sport:Tennis", Condition(self_hits=AndExpr(), actions=[RecordStrategy(label)]),
            Condition(self_hits=OrExpr()),
            metadata={"id": label},
        )
        registry.add_definition(definition)
        if index == 0:
            registry.register_sport("Tennis", definition)
    monkeypatch.setitem(
        registry_module._DECISIONS, "switch",
        BindingDecision(lambda params, ids: {}, lambda result, active, data, params: ("new", data)),
    )
    spec = (
        {"type": "enjure", "params": {"strategy_ids": list(labels), "share": 5}}
        if stage_mode else {"type": "switch"}
    )
    registry.configure_decision("sport:Tennis", labels[0], spec)

    config = {"arbitrage": {"share": 5.0, "max_leg_share": 5.0, "fx": 1.0}}
    inputs = {
        "Tennis|A|B": (
            "Tennis|A|B", 100, {timestamp + 1: ("MatchedPair", "[]")},
            [], [], [], [], set(), {}, config, "ATP",
        ),
        "Tennis|C|D": (
            "Tennis|C|D", 200, {timestamp - 1: ("MatchedPair", "[]")},
            [], [], [], [], set(), {}, config, "ATP",
        ),
    }
    audit = []
    results = await _replay_dynamic(
        inputs, registry, outcomes, audit=audit, tournament_stages=_load_tournament_stages(log),
    )

    assert set(results) == set(inputs)
    if stage_mode:
        routes = [record for record in audit if record.get("kind") == "route"]
        assert [(record["pair_id"], record["strategy_id"]) for record in routes] == [
            ("Tennis|C|D", PRE), ("Tennis|A|B", START),
        ]
    else:
        assert seen == [("Tennis|C|D", "old"), ("Tennis|A|B", "new")]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", [
    "player_recent_revert", "first_frame_market_profit", "first_frame_signal_profit",
])
@pytest.mark.parametrize("native_execution", [False, True])
async def test_match_decision_replay_uses_settled_paper_and_locks_next_match(kind, native_execution):
    from scripts.arbitrage_audit.replay_strategy_log import _replay_dynamic
    from src.arbitrage.matching.events import MatchOutcome
    from src.arbitrage.strategy.bool_expr import AndExpr
    from src.arbitrage.strategy.bool_expr import OrExpr
    from src.arbitrage.strategy.condition import Action
    from src.arbitrage.strategy.condition import Condition
    from src.arbitrage.strategy.execution_plan import ExecutionPlan
    from src.arbitrage.strategy.execution_plan import PreparedOrder
    from src.arbitrage.strategy.registry import Strategy
    from src.arbitrage.strategy.registry import StrategyRegistry

    class Buy(Action):
        async def execute(self, ctx):
            if not ctx.cache.orders():
                ctx.scratch["execution_plan"] = ExecutionPlan.submit(ctx.pair_id, [PreparedOrder(
                    spec={"instrument_id": "pmyes.POLYMARKET", "side": "BUY", "price": 0.5, "qty": 5},
                    venue="POLYMARKET", role="yes",
                )])

    registry = StrategyRegistry()
    idle = Strategy("", Condition(self_hits=OrExpr()), Condition(self_hits=OrExpr()), metadata={"id": "idle"})
    buy = Strategy("", Condition(self_hits=AndExpr(), actions=[Buy()]),
                   Condition(self_hits=OrExpr()), metadata={"id": "buy"})
    registry.add_definition(idle)
    registry.add_definition(buy)
    registry.register_sport("Tennis", idle)
    registry.configure_decision(
        "sport:Tennis", "idle", {"type": kind, "params": {"strategy_ids": ["idle", "buy"]}}, pacify=True,
    )

    book = repr([{"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.35, "best_ask": 0.4}])
    config = {"arbitrage": {"share": 5.0, "max_leg_share": 5.0, "fx": 1.0}}
    first, second = "Tennis|A|B", "Tennis|A|C"
    inputs = {
        first: (first, 1, {100: ("OrderBookDeltas", book)}, [],
                [(99, "IN_PLAY", "PMSPORTS")], [], [], set(), {}, config, "atp"),
        second: (second, 2, {300: ("OrderBookDeltas", book), 310: ("OrderBookDeltas", book)}, [],
                 [(299, "IN_PLAY", "PMSPORTS")], [], [], set(), {}, config, "atp"),
    }
    winner = "away" if kind == "player_recent_revert" else "home"
    audit = []
    await _replay_dynamic(
        inputs, registry, [MatchOutcome(1, winner, "FLASHSCORE", 200, ((first, "atp", "Tennis"),))],
        audit=audit, native_execution=native_execution, fees={first: {"*": 0}, second: {"*": 0}},
    )
    assert [(r["game_id"], r["strategy_id"]) for r in audit if r["kind"] == "route"] == [(1, "idle"), (2, "buy")]
    settlement = next(r for r in audit if r["kind"] == "candidate_settlement" and r["strategy_id"] == "buy")
    assert settlement["profit"] == (-2 if winner == "away" else 3)


@pytest.mark.asyncio
@pytest.mark.parametrize(("limits", "tif", "statuses", "denial"), [
    ((0.50,), "GTC", ("FILLED",), None),
    ((0.35,), "GTC", ("OPEN",), None),
    ((0.35,), "IOC", ("CANCELED",), None),
    ((0.35,), "FAK", ("CANCELED",), None),
    ((0.35,), "FOK", ("CANCELED",), None),
    ((0.35, 0.50), "IOC", ("CANCELED",), "insufficient paper balance"),
])
async def test_replay_completes_submission_before_next_frame(limits, tif, statuses, denial):
    from src.arbitrage.strategy.execution_plan import ExecutionPlan
    from src.arbitrage.strategy.execution_plan import PreparedOrder

    pair = "Tennis|A|B"
    token = "pmyes.POLYMARKET"
    paper = _PaperReplay(pair, 3.0 if denial else 100.0)
    cache = _Cache("atp")
    cache.set_books([{"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.38, "best_ask": 0.40}])
    try:
        await paper.feed(cache, 100, "1-0", "S1")
        plan = ExecutionPlan.submit(pair, [
            PreparedOrder(
                spec={"instrument_id": token, "side": "BUY", "price": price, "qty": 5, "time_in_force": tif},
                venue="POLYMARKET", role="yes",
            )
            for price in limits
        ])
        denials = await paper.submit(
            plan, source_tree="arbitrage", cache=cache, risk_config={}, share=5,
            timestamp=110, event="OrderBookDeltas", score="1-0", period="S1", phase="IN_PLAY", trigger_ratio="",
        )
        assert [item["reason"] for item in denials] == ([denial] if denial else [])
        assert tuple(order.status for order in cache.orders()) == statuses
        assert not paper.exchange._background_tasks
        if statuses == ("FILLED",):
            order = cache.orders()[0]
            assert order.fill_ts_ns == 110
            assert order.fill_price == 0.40
        if statuses == ("OPEN",):
            await paper.feed_market_frame(cache, {"ts_processed": 120, "books": [("yes", 0.34, 0.35)]}, "1-1", "S1")
            order = cache.orders()[0]
            assert (order.status, order.fill_ts_ns, order.fill_price) == ("FILLED", 120, 0.35)
    finally:
        await paper.close()


@pytest.mark.asyncio
async def test_native_replay_evaluates_strategy_with_fills_and_settlement():
    from decimal import Decimal

    from src.arbitrage.matching.events import MatchOutcome
    from src.arbitrage.strategy.bool_expr import AndExpr
    from src.arbitrage.strategy.bool_expr import OrExpr
    from src.arbitrage.strategy.condition import Action
    from src.arbitrage.strategy.condition import Condition
    from src.arbitrage.strategy.execution_plan import ExecutionPlan
    from src.arbitrage.strategy.execution_plan import PreparedOrder
    from src.arbitrage.strategy.registry import Strategy
    from src.arbitrage.strategy.registry import StrategyRegistry

    token = "pmyes.POLYMARKET"
    pair = "Tennis|A|B"

    class Plan(Action):
        async def execute(self, ctx):
            if ctx.ts_now_ns == 120:
                assert ctx.cache.positions_open()[0].quantity == 5.0
                spec = {"instrument_id": token, "side": "BUY", "price": 0.30, "qty": 5}
            elif ctx.ts_now_ns == 130:
                ctx.scratch["execution_plan"] = ExecutionPlan.cancel_pair(pair, "test")
                return
            else:
                spec = {"instrument_id": token, "side": "BUY", "price": 0.45, "qty": 5}
            ctx.scratch["execution_plan"] = ExecutionPlan.submit(pair, [
                PreparedOrder(spec=spec, venue="POLYMARKET", role="yes"),
            ])

    registry = StrategyRegistry()
    strategy = Strategy("", Condition(self_hits=AndExpr(), actions=[Plan()]),
                        Condition(self_hits=OrExpr()), metadata={"id": "test"})
    registry.add_definition(strategy)
    registry.register_sport("Tennis", strategy)
    book = repr([{"venue": "POLYMARKET", "outcome": "yes", "best_bid": 0.39, "best_ask": 0.40}])
    orders, denials, positions, balance, _, payout = await _replay_pair(
        pair, 42, {ts: ("OrderBookDeltas", book) for ts in (110, 120, 130)}, [],
        [(100, "IN_PLAY", "FLASHSCORE")], [], [], set(), {},
        {"arbitrage": {"share": 5, "max_leg_share": 5, "fx": 1}}, "atp",
        native_execution=True, outcome=MatchOutcome(42, "home", "FLASHSCORE", 140, ()),
        strategy_registry=registry, fees={"*": Decimal("0.05")},
    )
    assert not denials
    assert [(order.status, order.fill_ts_ns, order.cancel_ts_ns) for order in orders] == [
        ("FILLED", 110, None), ("CANCELED", None, 130),
    ]
    assert orders[0].fill_fee == pytest.approx(0.06)
    assert positions[0].quantity == 5
    assert balance == pytest.approx(9997.94)
    assert payout == 5
