"""用正式配置装载器验证本地 pre_rebate 策略的最终执行计划。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.sports_phase import PHASE_IN_PLAY
from src.arbitrage.common.sports_phase import PHASE_PRE
from src.arbitrage.config import load_arb_config
from src.arbitrage.config.dispatcher import to_strategy_registry
from src.arbitrage.strategy.condition import evaluate_tree_to_plan
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.consecutive_triggers import TriggerObservation
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore
from tests.arbitrage.strategy._live_state import live_context


_CONFIG = Path(__file__).resolve().parents[5] / "arb_config.json"
_PAIR = "p"
_GAME = 42
_INFOS = {
    "Y.POLYMARKET": {"claim": "yes", "selection_role": "home"},
    "N.POLYMARKET": {"claim": "no", "selection_role": "away"},
    "A.ORBITEXCH": {"competition": "Tennis"},
}
_CROSS_VENUE_INFOS = {
    "Y.POLYMARKET": {"claim": "yes", "selection_role": "home"},
    "N.POLYMARKET": {"claim": "no", "selection_role": "away"},
    "N.ORBITEXCH": {"claim": "no", "selection_role": "away"},
}
_CROSS_VENUE_BOOKS = {
    "Y.POLYMARKET": {"ask": 0.45, "bid": 0.43},
    "N.POLYMARKET": {"ask": 0.55, "bid": 0.53},
    "N.ORBITEXCH": {"ask": 0.45, "bid": 0.44},
}


class _EmptyPortfolio:
    """真实 action 链需要 Portfolio;该场景表示 pair 当前没有任何仓位。"""

    def outcome_shares(self, pair_id, account_id=None):
        return {"yes": 0.0, "no": 0.0}

    def outcome_shares_for_venue(self, pair_id, venue, account_id):
        return {"yes": 0.0, "no": 0.0}


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


@pytest.fixture(scope="module")
def trees():
    if not _CONFIG.exists():
        pytest.skip("arb_config.json not present")
    from launchers import arb_node

    arb_node.register_builtin_checks_and_actions()
    cfg = load_arb_config(_CONFIG)
    strategy = to_strategy_registry(cfg).get_for(None, None, "Tennis")
    assert strategy is not None
    assert strategy.metadata["id"] == "pre_rebate"
    return strategy.arbitrage_tree, strategy.compensation_tree


def _order(
    coid,
    *,
    instrument_id="Y.POLYMARKET",
    side="BUY",
    price=0.40,
    origin="pre_game",
    intent="arbitrage",
    magic=None,
    score="0-0",
    ts=1,
):
    tags = [f"arb:origin={origin}", f"arb:intent={intent}"]
    if magic is not None:
        tags.append(f"arb:magic={magic}")
    if score is not None:
        tags.append(f"arb:order_score={score}")
    return SimpleNamespace(
        client_order_id=coid,
        instrument_id=instrument_id,
        side=side,
        price=price,
        tags=tags,
        ts_submitted=ts,
    )


def _position(
    *,
    instrument_id="Y.POLYMARKET",
    position_id="P-1",
    opening_order_id="O-open",
    quantity=5.0,
    side="LONG",
):
    return SimpleNamespace(
        id=position_id,
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
        opening_order_id=opening_order_id,
    )


def _ctx(
    *,
    competition="atp",
    phase="in",
    score="0-0",
    period="S1",
    books=None,
    orders=(),
    positions=(),
    order_history=None,
    position_ids=None,
    min_set_store=None,
    consecutive_trigger_store=None,
    event_name=None,
    trend_price=None,
    infos=None,
    portfolio=None,
    tree_kind=None,
    share=10.0,
    first_serve=None,
):
    merged_books = {
        "Y.POLYMARKET": {"ask": 0.45, "bid": 0.43},
        "N.POLYMARKET": {"ask": 0.57, "bid": 0.55},
    }
    if books:
        merged_books.update(books)
    phase_value = PHASE_PRE if phase == "pre" else PHASE_IN_PLAY
    store = min_set_store if min_set_store is not None else InGamePositionRuntimeStore()
    resolved_infos = {instrument_id: dict(info) for instrument_id, info in (infos or _INFOS).items()}
    resolved_infos["Y.POLYMARKET"]["competition_raw"] = competition
    ctx = live_context(
        pair_id=_PAIR,
        books=merged_books,
        infos=resolved_infos,
        instrument_ids=list(resolved_infos),
        orders=list(orders),
        order_history=order_history,
        positions=list(positions),
        sports_store=SimpleNamespace(
            get=lambda game_id: SimpleNamespace(score=score, period=period, first_serve=first_serve),
        ),
        phase_store=SimpleNamespace(
            get=lambda game_id: SimpleNamespace(phase=phase_value),
        ),
        in_game_position_store=store,
        consecutive_trigger_store=consecutive_trigger_store,
        event_name=event_name,
        portfolio=portfolio,
        tree_kind=tree_kind,
        strategy_defaults={"share": share, "max_leg_share": share},
    )
    ctx.pair_registry.register(_PAIR, list(resolved_infos), game_id=_GAME)
    if trend_price is not None:
        price_store = PairPriceStore(ctx.cache)
        price_store.initialize(_PAIR, ["yes", "no"])
        price_store.update_trend(_PAIR, trend_price)
    resolved_ids = dict(position_ids or {})
    ctx.cache.position_id = lambda coid: resolved_ids.get(str(coid))
    return ctx


def _evaluate(tree, ctx):
    result = _run(evaluate_tree_to_plan(tree, ctx))
    plan = ctx.scratch.get("execution_plan")
    assert result.hit == (plan is not None)
    return plan


@pytest.mark.parametrize("competition", ["atp", "wta"])
def test_pre_game_has_no_entry_plan(trees, competition):
    arb_tree, _ = trees
    ctx = _ctx(competition=competition, phase="pre", event_name="MarketOrderBookDeltas")
    prices = PairPriceStore(ctx.cache)
    prices.initialize(_PAIR, ("yes", "no"))
    assert prices.capture_first(_PAIR, {"yes": 0.45, "no": 0.57})

    assert _evaluate(arb_tree, ctx) is None


def test_in_game_no_plan_without_cross_venue_quote(trees):
    arb_tree, _ = trees
    ctx = _ctx(event_name="MarketOrderBookDeltas")

    assert _evaluate(arb_tree, ctx) is None


@pytest.mark.parametrize("has_start_order", [False, True], ids=["no-order", "start-order"])
def test_atp_obd_records_trigger_and_only_places_bid_without_active_order(trees, has_start_order):
    arb_tree, _ = trees
    triggers = ConsecutiveTriggerStore()
    ctx = _ctx(
        score="1-1",
        books=_CROSS_VENUE_BOOKS,
        infos=_CROSS_VENUE_INFOS,
        orders=[_order("O-start", intent="start_game")] if has_start_order else [],
        portfolio=_EmptyPortfolio(),
        tree_kind="arbitrage",
        event_name="MarketOrderBookDeltas",
        consecutive_trigger_store=triggers,
        trend_price={"yes": 0.40, "no": 0.50},
    )

    plan = _evaluate(arb_tree, ctx)
    history = triggers.history(_PAIR, "pre_rebate_original_leg")
    assert len(history) == 1
    assert history[0].score_raw == "1-1"
    assert history[0].passed is True
    if has_start_order:
        assert plan is None
        return
    assert plan.kind == "submit"
    assert len(plan.orders) == 1
    spec = plan.orders[0].spec
    assert spec["instrument_id"] == "Y.POLYMARKET"
    assert spec["side"] == "BUY"
    assert spec["price"] == pytest.approx(0.43)
    assert spec["magic"] == "atp_place_bid"
    assert spec["origin"] == "in_game"
    assert spec["post_only"] is True
    assert spec["enable_timeout"] is False


@pytest.mark.parametrize(
    ("score", "period", "start_price", "first_serve", "expect_plan"),
    [
        ("1-1", "S1", {"yes": 0.40, "no": 0.60}, "home", True),
        ("1-1", "S1", {"yes": 0.60, "no": 0.40}, "home", False),
        ("1-1", "S1", {"yes": 0.40, "no": 0.60}, "away", False),
        ("6-3, 3-6, 1-1", "S3", {"yes": 0.40, "no": 0.60}, "home", False),
    ],
    ids=["eligible", "start-price", "serving", "set-three"],
)
def test_wta_score_branch_keeps_most_triggered_outcome_with_max_start_price(
    trees, score, period, start_price, first_serve, expect_plan,
):
    arb_tree, _ = trees
    triggers = ConsecutiveTriggerStore()
    earlier_score = score.removesuffix("1-1") + "1-0"
    triggers.append(
        _PAIR,
        "pre_rebate_original_leg",
        TriggerObservation(
            ts_ns=1,
            event_name="MarketOrderBookDeltas",
            score_raw=earlier_score,
            score_key=score_key(earlier_score),
            outcome="no",
            legs=(),
            candidate_ids=(),
            rates=(),
            passed=True,
        ),
    )
    ctx = _ctx(
        competition="wta",
        score=score,
        period=period,
        books=_CROSS_VENUE_BOOKS,
        infos=_CROSS_VENUE_INFOS,
        portfolio=_EmptyPortfolio(),
        tree_kind="arbitrage",
        event_name="SportsGameUpdate",
        consecutive_trigger_store=triggers,
        first_serve=first_serve,
    )
    ctx.sports_store = SimpleNamespace(
        get=lambda game_id: SimpleNamespace(score=score, period=period, first_serve=first_serve),
        score_history=lambda game_id: (
            SimpleNamespace(score=earlier_score),
            SimpleNamespace(score=score),
        ),
    )
    prices = PairPriceStore(ctx.cache)
    prices.initialize(_PAIR, ("yes", "no"))
    assert prices.capture_start(_PAIR, start_price)

    plan = _evaluate(arb_tree, ctx)
    if expect_plan:
        assert plan.kind == "submit"
        assert len(plan.orders) == 1
        assert plan.orders[0].spec["instrument_id"] == "N.POLYMARKET"
        # BUY 限价取当前 bid，再应用配置的 0.07 spread。
        assert plan.orders[0].spec["price"] == pytest.approx(0.46)
    else:
        assert plan is None


def test_pre_game_regular_order_is_canceled_at_start_without_score_drift(trees):
    _, comp_tree = trees
    ctx = _ctx(orders=[_order("O-prebuy")], tree_kind="compensation")

    plan = _evaluate(comp_tree, ctx)

    assert plan.kind == "cancel_pair"
    assert plan.cancel_order_ids == ("O-prebuy",)


@pytest.mark.parametrize(
    ("side", "ask", "bid", "expected"),
    [
        ("BUY", 0.4100, 0.39, True),
        ("BUY", 0.4099, 0.39, False),
        ("BUY", 0.3800, 0.37, False),
        ("SELL", 0.4200, 0.3900, True),
        ("SELL", 0.4200, 0.3901, False),
        ("SELL", 0.4400, 0.4200, False),
    ],
)
def test_atp_ask_order_uses_directional_price_drift(trees, side, ask, bid, expected):
    _, comp_tree = trees
    tagged = _order("O-ask", side=side, origin="in_game", magic="atp_place_ask")
    untagged = _order("O-other", side=side, origin="in_game")
    ctx = _ctx(
        books={"Y.POLYMARKET": {"ask": ask, "bid": bid}},
        orders=[tagged, untagged],
        tree_kind="compensation",
    )

    plan = _evaluate(comp_tree, ctx)
    if expected:
        assert plan.kind == "cancel_pair"
        assert plan.cancel_order_ids == ("O-ask",)
    else:
        assert plan is None


@pytest.mark.parametrize(("yes_ask", "expected"), [(0.49, False), (0.50, False), (0.51, True)])
def test_atp_bid_order_cancels_only_when_mean_rebate_is_negative(trees, yes_ask, expected):
    _, comp_tree = trees
    infos = {**_CROSS_VENUE_INFOS, "Y.ORBITEXCH": {"claim": "yes", "selection_role": "home"}}
    ctx = _ctx(
        books={
            "Y.POLYMARKET": {"ask": yes_ask},
            "N.POLYMARKET": {"ask": 0.50},
            "Y.ORBITEXCH": {"ask": 0.60},
            "N.ORBITEXCH": {"ask": 0.60},
        },
        infos=infos,
        orders=[_order("O-bid", origin="in_game", magic="atp_place_bid")],
        tree_kind="compensation",
    )

    plan = _evaluate(comp_tree, ctx)
    if expected:
        assert plan.kind == "cancel_pair"
        assert plan.cancel_order_ids == ("O-bid",)
    else:
        assert plan is None


@pytest.mark.parametrize(("score", "expected"), [("0-0", False), ("1-0", True)])
def test_wta_regular_order_cancels_on_game_drift(trees, score, expected):
    _, comp_tree = trees
    ctx = _ctx(
        competition="wta",
        score=score,
        orders=[_order("O-wta", origin="in_game")],
        tree_kind="compensation",
    )

    plan = _evaluate(comp_tree, ctx)
    if expected:
        assert plan.kind == "cancel_pair"
        assert plan.cancel_order_ids == ("O-wta",)
    else:
        assert plan is None


def test_wta_tp_cancel_advances_only_min_tp_set(trees):
    _, comp_tree = trees
    store = InGamePositionRuntimeStore()
    for price in (0.80, 0.43):
        order = _order(
            "O-tp", side="SELL", origin="in_game", intent="recovery",
            magic="in_game_close_in_game_position_tp", price=price,
        )
        ctx = _ctx(
            competition="wta",
            score="6-3, 1-1",
            period="S2",
            orders=[order],
            position_ids={"O-tp": "P-1"},
            min_set_store=store,
            tree_kind="compensation",
        )

        plan = _evaluate(comp_tree, ctx)

        assert plan.kind == "cancel_pair"
        assert plan.cancel_order_ids == ("O-tp",)
        assert store.min_tp_set(_PAIR) == 3
        assert store.min_sl_set(_PAIR) is None


def test_pre_game_reverse_cancels_on_direction_flip(trees):
    _, comp_tree = trees
    ctx = _ctx(
        phase="pre",
        orders=[_order("O-rev")],
        tree_kind="compensation",
        books={"Y.POLYMARKET": {"ask": 0.55}, "N.POLYMARKET": {"ask": 0.45}},
    )

    plan = _evaluate(comp_tree, ctx)

    assert plan.kind == "cancel_pair"
    assert plan.cancel_order_ids == ("O-rev",)
    assert plan.reason == "pre_game_reverse"


@pytest.mark.parametrize("has_duplicate", [False, True])
def test_pre_game_close_uses_ask_plus_spread_and_checks_initialized_order(trees, has_duplicate):
    _, comp_tree = trees
    history = [_order("O-open")]
    if has_duplicate:
        history.append(_order(
            "O-close-initialized", side="SELL", magic="pre_game_close_pre_game_position", ts=0,
        ))
    ctx = _ctx(
        phase="pre",
        tree_kind="compensation",
        order_history=history,
        positions=[_position()],
    )

    plan = _evaluate(comp_tree, ctx)

    if has_duplicate:
        assert plan is None
        return
    assert plan.kind == "submit"
    spec = plan.orders[0].spec
    assert spec["side"] == "SELL"
    assert str(spec["position_id"]) == "P-1"
    assert spec["price"] == pytest.approx(0.48)
    assert spec["intent"] == "recovery"
    assert spec["magic"] == "pre_game_close_pre_game_position"


@pytest.mark.parametrize(
    ("competition", "score", "period", "expected"),
    [
        ("wta", "1-1", "S1", True),
        ("wta", "6-3, 0-1", "S2", True),
        ("wta", "3-6, 2-1", "S2", False),
        ("atp", "6-3, 0-1", "S2", False),
    ],
)
def test_in_game_tp_close_uses_wta_and_completed_sets(trees, competition, score, period, expected):
    _, comp_tree = trees
    ctx = _ctx(
        competition=competition,
        score=score,
        period=period,
        tree_kind="compensation",
        order_history=[_order("O-open", origin="in_game")],
        positions=[_position()],
    )

    plan = _evaluate(comp_tree, ctx)

    if expected:
        assert plan.kind == "submit"
        spec = plan.orders[0].spec
        assert spec["side"] == "SELL"
        assert str(spec["position_id"]) == "P-1"
        assert spec["magic"] == "in_game_close_in_game_position_tp"
        assert spec["price"] == pytest.approx(0.59)
    else:
        assert plan is None
