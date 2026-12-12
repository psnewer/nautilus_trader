"""order_cancel:只对 condition/兼容 selector 产出的候选执行 opt-in 撤单判定。"""

from types import SimpleNamespace

import pytest

from nautilus_trader.model.identifiers import InstrumentId
from src.arbitrage.strategy.checks.order_cancel import OrderCancelCheck
from src.arbitrage.strategy.checks.select_orders import CANCEL_CANDIDATES
from src.arbitrage.strategy.checks.select_orders import SelectOrdersCheck
from src.arbitrage.strategy.condition import AndCheckExpr
from src.arbitrage.strategy.condition import Condition
from src.arbitrage.strategy.condition import evaluate_tree
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore
from src.arbitrage.strategy.queries.exposure_source import ExposureSourceQuery
from tests.arbitrage.strategy._live_state import live_context


def _order(
    order_id: str,
    *,
    instrument_id: str = "Y.POLYMARKET",
    price: float = 0.40,
    score: str | None = "0-0",
    intent: str = "arbitrage",
    origin: str = "in_game",
    side: str = "BUY",
):
    tags = [f"arb:intent={intent}"]
    tags.append(f"arb:origin={origin}")
    if score is not None:
        tags.append(f"arb:order_score={score}")
    return SimpleNamespace(
        client_order_id=order_id,
        instrument_id=instrument_id,
        side=side,
        price=price,
        tags=tags,
    )


def _ctx(
    *,
    orders,
    positions=None,
    order_history=None,
    ask=0.40,
    bid=None,
    other_ask=None,
    other_bid=None,
    score="0-0",
    period="S1",
    first_serve="home",
):
    bid = ask - 0.01 if bid is None else bid
    other_ask = 1.0 - ask if other_ask is None else other_ask
    other_bid = 1.0 - bid if other_bid is None else other_bid
    ctx = live_context(
        books={
            "Y.POLYMARKET": {"bid": bid, "ask": ask},
            "N.POLYMARKET": {"bid": other_bid, "ask": other_ask},
        },
        infos={
            "Y.POLYMARKET": {"claim": "yes", "selection_role": "home"},
            "N.POLYMARKET": {"claim": "no", "selection_role": "away"},
        },
        orders=orders,
        positions=positions,
        order_history=order_history,
        sports_store=SimpleNamespace(
            get=lambda game_id: SimpleNamespace(
                score=score,
                period=period,
                first_serve=first_serve,
            ),
        ),
        in_game_position_store=InGamePositionRuntimeStore(),
    )
    ctx.pair_registry.register(
        ctx.pair_id,
        ["Y.POLYMARKET", "N.POLYMARKET"],
        game_id=42,
    )
    ctx.cache.position_id = lambda order_id: None
    return ctx


@pytest.mark.parametrize("competition, cancels", [("Cup Next Gen 2026", True), ("ATP", False)])
def test_tiebreak_cancel_recognizes_short_format_from_oe(competition, cancels):
    ctx = _ctx(orders=[_order("selected")], score="4-3(8-6), 3-3(2-1)", period="S2")
    oe = InstrumentId.from_str("O.ORBITEXCH")
    ctx.cache._instruments[str(oe)] = SimpleNamespace(competition_name=competition)
    ctx.pair_registry.register(ctx.pair_id, ["Y.POLYMARKET", "N.POLYMARKET", str(oe)], game_id=42)
    ctx.scratch[CANCEL_CANDIDATES] = ["selected"]

    assert OrderCancelCheck(tie_break=True).eval(ctx) is cancels
    if cancels:
        assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["selected"]


def _bind_position(ctx, order, *, opening_score, opening_origin="in_game"):
    opening_order = _order("opening", score=opening_score, origin=opening_origin)
    position = SimpleNamespace(
        id="position-1",
        instrument_id=order.instrument_id,
        opening_order_id=opening_order.client_order_id,
    )
    ctx.cache._positions = [position]
    ctx.cache._order_history = [opening_order, order]
    ctx.cache.position_id = lambda order_id: (
        position.id if str(order_id) == str(order.client_order_id) else None
    )


def test_requires_explicit_selected_candidates():
    ctx = _ctx(orders=[_order("o1")], ask=0.60)

    assert OrderCancelCheck(price_drift=0.05).eval(ctx) is False
    assert "cancel_pair_orders" not in ctx.scratch


def test_price_drift_only_cancels_selected_order():
    ctx = _ctx(orders=[_order("selected"), _order("other")], ask=0.46)
    ctx.scratch[CANCEL_CANDIDATES] = ["selected"]

    assert OrderCancelCheck(book_side="ask", price_drift=0.05).eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["selected"]


def test_force_cancels_only_selected_open_orders_without_other_conditions():
    ctx = _ctx(
        orders=[_order("selected"), _order("other")],
        ask=0.46,
        other_ask=0.60,
    )
    ctx.sports_store = None
    ctx.scratch[CANCEL_CANDIDATES] = ["selected", "missing"]

    assert OrderCancelCheck(force=True).eval(ctx) is True
    request = ctx.scratch["cancel_pair_orders"]
    assert request["client_order_ids"] == ["selected"]
    assert request["force"] is True


def test_force_requires_selected_active_order():
    ctx = _ctx(orders=[_order("other")])
    ctx.scratch[CANCEL_CANDIDATES] = ["missing"]

    assert OrderCancelCheck(force=True).eval(ctx) is False
    assert "cancel_pair_orders" not in ctx.scratch


def test_price_drift_includes_threshold_with_float_tolerance():
    ctx = _ctx(orders=[_order("o1")], ask=0.45)
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(book_side="ask", price_drift=0.05).eval(ctx) is True


def test_serve_plus_raises_price_drift_threshold_on_opponent_serve():
    order = _order("o1", score="6-4, 1-0")
    ctx = _ctx(orders=[order], ask=0.46, other_ask=0.54, first_serve="home")
    _bind_position(ctx, order, opening_score="6-4")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is False

    ctx = _ctx(orders=[order], ask=0.47, other_ask=0.53, first_serve="home")
    _bind_position(ctx, order, opening_score="6-4")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["serve_plus"] == 0.02


def test_serve_plus_uses_order_outcome_when_identifying_opponent_serve():
    order = _order(
        "o1",
        instrument_id="N.POLYMARKET",
        price=0.60,
        score="6-4, 0-0",
    )
    ctx = _ctx(orders=[order], ask=0.33, other_ask=0.67, first_serve="home")
    _bind_position(ctx, order, opening_score="6-4")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True


def test_serve_plus_is_not_added_when_order_target_was_serving():
    ctx = _ctx(orders=[_order("o1", score="0-0")], ask=0.45, other_ask=0.55)
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True


def test_serve_plus_is_not_added_when_order_and_position_are_in_same_set():
    order = _order("o1", score="1-0")
    ctx = _ctx(orders=[order], ask=0.46, other_ask=0.54, first_serve="home")
    _bind_position(ctx, order, opening_score="0-0")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True


def test_serve_plus_treats_pre_game_position_as_outside_every_live_set():
    order = _order("o1", score="1-0")
    ctx = _ctx(orders=[order], ask=0.46, other_ask=0.54, first_serve="home")
    _bind_position(ctx, order, opening_score="PRE", opening_origin="pre_game")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is False


def test_serve_plus_is_not_added_without_position_set_evidence():
    order = _order("o1", score="1-0")
    ctx = _ctx(orders=[order], ask=0.46, other_ask=0.54, first_serve="home")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True


@pytest.mark.parametrize(
    ("order_score_value", "first_serve"),
    [
        (None, "home"),
        ("PRE", "home"),
        ("6-6", "home"),
        ("1-0", ""),
    ],
)
def test_serve_plus_falls_back_to_base_drift_without_reliable_serve_evidence(
    order_score_value,
    first_serve,
):
    ctx = _ctx(
        orders=[_order("o1", score=order_score_value)],
        ask=0.45,
        other_ask=0.55,
        first_serve=first_serve,
    )
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05, serve_plus=0.02).eval(ctx) is True


@pytest.mark.parametrize(
    ("book_side", "side", "quote_side"),
    [
        ("ask", "BUY", "ask"),
        ("bid", "SELL", "ask"),
        ("bid", "BUY", "bid"),
        ("ask", "SELL", "bid"),
    ],
)
@pytest.mark.parametrize("other_price", [None, 0.60])
def test_price_drift_uses_target_outcome_quote(book_side, side, quote_side, other_price):
    price = 0.52 if side == "SELL" else 0.40
    ctx = _ctx(orders=[_order("o1", price=price, side=side)], ask=0.46, bid=0.46)
    ctx.cache.order_book("N.POLYMARKET")[quote_side] = other_price
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(book_side=book_side, price_drift=0.05).eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["o1"]


def test_missing_target_quote_only_disables_price_drift_signal():
    ctx = _ctx(orders=[_order("o1", score="0-0")], ask=0.46, score="1-0")
    ctx.cache.order_book("Y.POLYMARKET")["ask"] = None
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(price_drift=0.05).eval(ctx) is False
    assert "cancel_pair_orders" not in ctx.scratch
    assert OrderCancelCheck(price_drift=0.05, game_drift=1).eval(ctx) is True


@pytest.mark.parametrize(("book_side", "canceled"), [("ask", ["buy", "sell"]), ("bid", [])])
def test_price_drift_compares_buy_and_sell_with_opposite_book_sides(book_side, canceled):
    ctx = _ctx(
        orders=[_order("buy", price=0.45), _order("sell", price=0.45, side="SELL")],
        ask=0.47,
        bid=0.43,
        other_ask=0.56,
        other_bid=0.55,
    )
    ctx.scratch[CANCEL_CANDIDATES] = ["buy", "sell"]

    assert OrderCancelCheck(book_side=book_side, price_drift=0.02).eval(ctx) is bool(canceled)
    assert ctx.scratch.get("cancel_pair_orders", {}).get("client_order_ids", []) == canceled


def test_price_drift_keeps_sell_when_best_ask_rises_above_limit():
    ctx = _ctx(orders=[_order("o1", price=0.38271605, side="SELL")], ask=0.40, bid=0.38)
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(book_side="bid", price_drift=0.01).eval(ctx) is False
    assert "cancel_pair_orders" not in ctx.scratch


@pytest.mark.parametrize(
    ("thresholds", "hit"),
    [
        ({"min_rate": 0.09}, True),
        ({"max_rate": 0.11}, True),
        ({"min_rate": 0.10}, False),
        ({"max_rate": 0.10}, False),
        ({"min_rate": 0.11, "max_rate": 0.09}, False),
        ({"min_rate": 0.11, "max_rate": 0.12}, True),
        ({"min_rate": 0.08, "max_rate": 0.09}, True),
    ],
)
def test_mean_rebate_thresholds_cancel_only_selected_open_orders(thresholds, hit):
    ctx = live_context(
        books={
            "Y.POLYMARKET": {"ask": 0.48},
            "N.POLYMARKET": {"ask": 0.50},
            "Y.ORBITEXCH": {"ask": 0.40},
            "N.ORBITEXCH": {"ask": 0.58},
        },
        infos={
            "Y.POLYMARKET": {"claim": "yes"},
            "N.POLYMARKET": {"claim": "no"},
            "Y.ORBITEXCH": {"claim": "yes"},
            "N.ORBITEXCH": {"claim": "no"},
        },
        orders=[_order("buy"), _order("sell", side="SELL"), _order("other")],
    )
    ctx.scratch[CANCEL_CANDIDATES] = ["buy", "sell", "missing"]

    # 跨 venue 最优 ask 是 YES 0.40 和 NO 0.50。平均返水率为 0.10。
    assert OrderCancelCheck(mean_rebate=thresholds).eval(ctx) is hit
    if hit:
        assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["buy", "sell"]
    else:
        assert "cancel_pair_orders" not in ctx.scratch
    assert "legs" not in ctx.scratch


def test_mean_rebate_missing_comparable_quotes_does_not_block_game_drift():
    ctx = _ctx(orders=[_order("o1", score="0-0")], score="1-0")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(mean_rebate={"max_rate": 0.5}).eval(ctx) is False
    assert OrderCancelCheck(mean_rebate={"max_rate": 0.5}, game_drift=1).eval(ctx) is True


def test_missing_order_score_uses_zero_game_baseline():
    ctx = _ctx(orders=[_order("o1", score=None)], score="1-0")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(game_drift=0).eval(ctx) is True


def test_game_drift_includes_threshold():
    order = _order("o1", score="1-1")
    ctx = _ctx(orders=[order], score="2-1")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]
    assert OrderCancelCheck(game_drift=1).eval(ctx) is True

    ctx.sports_store = SimpleNamespace(
        get=lambda game_id: SimpleNamespace(score="1-1", period="S1"),
    )
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]
    assert OrderCancelCheck(game_drift=1).eval(ctx) is False


@pytest.mark.parametrize(
    ("score", "period"),
    [
        ("6-6", "S1"),
        ("6-6(3-4)", "S1"),
        ("", "TB1"),
        ("5-5", "tb3"),
    ],
)
def test_tie_break_cancels_selected_order(score, period):
    ctx = _ctx(orders=[_order("o1")], score=score, period=period)
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(tie_break=True).eval(ctx) is True
    request = ctx.scratch["cancel_pair_orders"]
    assert request["client_order_ids"] == ["o1"]
    assert request["tie_break"] is True


def test_tie_break_does_not_trigger_before_six_all_or_tb_period():
    ctx = _ctx(orders=[_order("o1")], score="5-5", period="S1")
    ctx.scratch[CANCEL_CANDIDATES] = ["o1"]

    assert OrderCancelCheck(tie_break=True).eval(ctx) is False
    assert "cancel_pair_orders" not in ctx.scratch


def test_min_tp_set_only_applies_to_recovery_order_bound_to_position():
    recovery = _order("recovery", intent="recovery")
    ordinary = _order("ordinary", intent="arbitrage")
    ctx = _ctx(orders=[recovery, ordinary], period="S1")
    ctx.cache.position_id = lambda order_id: "P-1" if str(order_id) == "recovery" else None
    ctx.scratch[CANCEL_CANDIDATES] = ["recovery", "ordinary"]

    assert OrderCancelCheck(min_tp_set=2).eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["recovery"]


def test_runtime_tp_and_sl_thresholds_are_independent():
    recovery = _order("recovery", intent="recovery")
    ctx = _ctx(orders=[recovery], period="S2")
    ctx.cache.position_id = lambda order_id: "P-1"
    ctx.in_game_position_store.set_min_tp_set(ctx.pair_id, 3)
    ctx.in_game_position_store.set_min_sl_set(ctx.pair_id, 2)

    ctx.scratch[CANCEL_CANDIDATES] = ["recovery"]
    assert OrderCancelCheck(min_tp_set=1).eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["min_tp_set"] == 3

    ctx.scratch.pop("cancel_pair_orders")
    ctx.scratch[CANCEL_CANDIDATES] = ["recovery"]
    assert OrderCancelCheck(min_sl_set=1).eval(ctx) is False


def test_and_chain_keeps_position_and_ordinary_orders_separate():
    position = _order("position", side="SELL", intent="recovery")
    ordinary = _order("ordinary")
    ctx = _ctx(orders=[position, ordinary], ask=0.46)
    ctx.cache.position_id = lambda order_id: "P-1" if str(order_id) == "position" else None

    position_branch = AndCheckExpr(
        SelectOrdersCheck(position_order=True),
        OrderCancelCheck(price_drift=0.10),
    )
    assert position_branch.eval(ctx) is False
    assert CANCEL_CANDIDATES not in ctx.scratch

    ordinary_branch = AndCheckExpr(
        SelectOrdersCheck(position_order=False),
        OrderCancelCheck(price_drift=0.05),
    )
    assert ordinary_branch.eval(ctx) is True
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["ordinary"]


def test_condition_exposure_source_feeds_order_cancel_without_select_check():
    position = _order("position", side="SELL", intent="recovery")
    ordinary = _order("ordinary")
    ctx = _ctx(orders=[position, ordinary], ask=0.46)
    ctx.cache.position_id = lambda order_id: "P-1" if str(order_id) == "position" else None
    branch = Condition(
        self_hits=ExposureSourceQuery("in_game_order", position_order=False),
        checktion=OrderCancelCheck(price_drift=0.05),
    )

    assert evaluate_tree(branch, ctx).hit is True
    assert ctx.scratch[CANCEL_CANDIDATES] == ["ordinary"]
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["ordinary"]


def test_condition_select_orders_feeds_order_cancel_for_all_open_orders():
    orders = [_order("first", price=0.40), _order("second", price=0.41)]
    ctx = _ctx(orders=orders, ask=0.42, other_ask=0.58)
    branch = AndCheckExpr(
        SelectOrdersCheck(),
        OrderCancelCheck(book_side="ask", price_drift=0.01),
    )

    assert branch.eval(ctx) is True
    assert ctx.scratch[CANCEL_CANDIDATES] == ["first", "second"]
    assert ctx.scratch["cancel_pair_orders"]["client_order_ids"] == ["first", "second"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"book_side": "mid", "price_drift": 0.1},
        {"price_drift": -0.1},
        {"price_drift": 1.0},
        {"serve_plus": 0.01, "game_drift": 1},
        {"price_drift": 0.05, "serve_plus": -0.01},
        {"price_drift": 0.05, "serve_plus": True},
        {"price_drift": 0.9, "serve_plus": 0.1},
        {"game_drift": -1},
        {"game_drift": True},
        {"min_tp_set": 0},
        {"min_sl_set": True},
        {"min_tp_set": 1, "min_sl_set": 1},
        {"tie_break": 1},
        {"mean_rebate": True},
        {"mean_rebate": {}},
        {"mean_rebate": {"rate": 0.01}},
        {"mean_rebate": {"min_rate": False}},
        {"mean_rebate": {"max_rate": float("nan")}},
        {"force": 1},
    ],
)
def test_rejects_invalid_configuration(kwargs):
    with pytest.raises(ValueError):
        OrderCancelCheck(**kwargs)
