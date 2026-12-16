"""ShareLimitModification:单一 legs + candidate 数组直接缩放。"""

import asyncio
from types import SimpleNamespace

import pytest

from src.arbitrage.common.venues import PositionOutcomeInvariantError
from src.arbitrage.risk.portfolio import OutcomeExposure
from src.arbitrage.strategy.actions.candi_select import CandiSelectAction
from src.arbitrage.strategy.actions.place_bets import PlaceBetsAction
from src.arbitrage.strategy.actions.share_limit import ShareLimitModification
from src.arbitrage.strategy.condition import EvalContext
from tests.arbitrage.strategy._live_state import live_context


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


class _Portfolio:
    def __init__(self, pm=None, oe=None, se=None):
        self._pm = pm or {}
        self._oe = oe or {}
        self._se = se or {}

    def outcome_shares_for_venue(self, pair_id, venue, account_id):
        if venue == "polymarket":
            return self._pm
        if venue == "orbitexch":
            return self._oe
        if venue == "sharpexch":
            return self._se
        return {}

    def outcome_shares(self, pair_id, account_id):
        outcomes = set(self._pm) | set(self._oe) | set(self._se)
        return {
            outcome: sum(shares.get(outcome, 0.0) for shares in (self._pm, self._oe, self._se))
            for outcome in outcomes
        }


class _RecordingPortfolio(_Portfolio):
    def __init__(self, shares=None):
        super().__init__()
        self.calls = []
        self._shares = shares or {}

    def outcome_shares_for_venue(self, pair_id, venue, account_id):
        self.calls.append((pair_id, venue, account_id))
        return self._shares


class _InvariantPortfolio(_Portfolio):
    def outcome_shares_for_venue(self, pair_id, venue, account_id):
        raise PositionOutcomeInvariantError("position instrument missing claim")


def test_single_legs_are_adjusted_in_share_limit():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"home": 60.0}, oe={"away": 20.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "home", "price": 0.4, "share_if_wins": 50.0},
        {"venue": "ORBITEXCH", "role": "away", "price": 2.0, "share_if_wins": 50.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["share_limit_scale"] == 0.8
    assert ctx.scratch["adjusted_share"] == 40.0
    assert ctx.scratch["legs"][0]["qty"] == 40.0
    assert ctx.scratch["legs"][0]["share_if_wins"] == 40.0
    assert ctx.scratch["legs"][1]["qty"] == 20.0
    assert ctx.scratch["legs"][1]["share_if_wins"] == 40.0


def test_single_legs_missing_share_are_cleared():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"home": 0.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "home", "price": 0.4},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_single_legs_are_cleared_when_portfolio_invariant_is_broken():
    ctx = EvalContext(pair_id="p", portfolio=_InvariantPortfolio())
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 50.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_candidates_are_individually_share_limited_and_output_as_array():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"home": 20.0}, oe={"away": 50.0}))
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "A",
            "base_share": 100.0,
            "legs": [
                {"venue": "POLYMARKET", "role": "home", "qty": 100.0, "share_if_wins": 100.0},
                {"venue": "ORBITEXCH", "role": "away", "price": 2.0, "qty": 50.0, "share_if_wins": 100.0},
            ],
        },
        {
            "candidate_id": "B",
            "base_share": 40.0,
            "legs": [
                {"venue": "POLYMARKET", "role": "home", "qty": 40.0, "share_if_wins": 40.0},
                {"venue": "ORBITEXCH", "role": "away", "price": 2.0, "qty": 20.0, "share_if_wins": 40.0},
            ],
        },
    ]
    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    adjusted = ctx.scratch["candidates"]
    assert [c["candidate_id"] for c in adjusted] == ["A", "B"]
    assert adjusted[0]["share_limit_scale"] == 0.5
    assert adjusted[0]["adjusted_share"] == 50.0
    assert adjusted[0]["legs"][0]["qty"] == 50.0
    assert adjusted[0]["legs"][1]["qty"] == 25.0
    assert adjusted[1]["share_limit_scale"] == 1.0
    assert adjusted[1]["adjusted_share"] == 40.0


def test_sharpexch_legs_are_adjusted_like_decimal_odds_venue():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(se={"home": 60.0, "away": 40.0}))
    ctx.scratch["legs"] = [
        {"venue": "SHARPEXCH", "role": "home", "price": 2.0, "share_if_wins": 100.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["share_limit_scale"] == 0.8
    assert ctx.scratch["adjusted_share"] == 80.0
    assert ctx.scratch["legs"][0]["qty"] == 40.0
    assert ctx.scratch["legs"][0]["share_if_wins"] == 80.0


def test_candidates_with_no_remaining_are_removed():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"home": 100.0}))
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "blocked",
            "base_share": 20.0,
            "legs": [{"venue": "POLYMARKET", "role": "home", "qty": 20.0, "share_if_wins": 20.0}],
        },
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["candidates"] == []


def test_candidates_missing_share_are_removed():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"home": 0.0}))
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "missing",
            "legs": [{"venue": "POLYMARKET", "role": "home", "price": 0.4}],
        },
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert ctx.scratch["candidates"] == []


def test_share_limit_uses_strategy_default_max_leg_share_when_param_absent():
    ctx = EvalContext(
        pair_id="p",
        portfolio=_Portfolio(pm={"home": 60.0}),
        strategy_defaults={"share": 50.0, "max_leg_share": 100.0},
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "home", "price": 0.4, "share_if_wins": 50.0},
    ]

    _run(ShareLimitModification().execute(ctx))

    assert ctx.scratch["share_limit_scale"] == 0.8
    assert ctx.scratch["legs"][0]["qty"] == 40.0


def test_probability_venue_remaining_uses_leg_venue_for_portfolio_lookup():
    portfolio = _RecordingPortfolio({"home": 60.0})
    ctx = EvalContext(pair_id="p", portfolio=portfolio)
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "home", "price": 0.4, "share_if_wins": 50.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert portfolio.calls == [("p", "polymarket", None)]


def test_share_limit_param_max_leg_share_overrides_strategy_default():
    ctx = EvalContext(
        pair_id="p",
        portfolio=_Portfolio(pm={"home": 60.0}),
        strategy_defaults={"share": 50.0, "max_leg_share": 100.0},
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "home", "price": 0.4, "share_if_wins": 50.0},
    ]

    _run(ShareLimitModification(max_leg_share=80.0).execute(ctx))

    assert ctx.scratch["share_limit_scale"] == 0.4
    assert ctx.scratch["legs"][0]["qty"] == 20.0


def test_current_position_gate_defaults_to_disabled():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 20.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "no", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["no"]


def test_current_position_gate_false_keeps_existing_behavior():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 20.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "no", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(
        ShareLimitModification(
            max_leg_share=100.0,
            current_position_gate=False,
        ).execute(ctx),
    )

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["no"]


def test_current_position_gate_keeps_only_legs_matching_existing_outcome():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(oe={"yes": 20.0, "no": 0.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.6, "share_if_wins": 10.0},
        {"venue": "POLYMARKET", "role": "no", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(
        ShareLimitModification(
            max_leg_share=100.0,
            current_position_gate=True,
        ).execute(ctx),
    )

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_position_gate_does_not_filter_when_there_is_no_position():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 0.0, "no": 0.0}))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.6, "share_if_wins": 10.0},
        {"venue": "POLYMARKET", "role": "no", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_position_gate=True).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes", "no"]


def test_current_position_gate_keeps_both_outcomes_when_both_are_held():
    ctx = EvalContext(
        pair_id="p",
        portfolio=_Portfolio(pm={"yes": 20.0}, oe={"no": 15.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.6, "share_if_wins": 10.0},
        {"venue": "POLYMARKET", "role": "no", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_position_gate=True).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes", "no"]


def test_current_position_gate_filters_candidate_legs_and_drops_empty_candidates():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 20.0, "no": 0.0}))
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "mixed",
            "rate": 0.1,
            "legs": [
                {"venue": "POLYMARKET", "role": "yes", "qty": 10.0, "share_if_wins": 10.0},
                {"venue": "POLYMARKET", "role": "no", "qty": 10.0, "share_if_wins": 10.0},
            ],
        },
        {
            "candidate_id": "opposite-only",
            "legs": [
                {"venue": "POLYMARKET", "role": "no", "qty": 10.0, "share_if_wins": 10.0},
            ],
        },
    ]

    _run(
        ShareLimitModification(
            max_leg_share=100.0,
            current_position_gate=True,
        ).execute(ctx),
    )

    assert [candidate["candidate_id"] for candidate in ctx.scratch["candidates"]] == ["mixed"]
    assert ctx.scratch["candidates"][0]["rate"] == 0.1
    assert [leg["role"] for leg in ctx.scratch["candidates"][0]["legs"]] == ["yes"]


def test_current_position_gate_requires_boolean_param():
    try:
        ShareLimitModification(current_position_gate="true")
    except ValueError as exc:
        assert "current_position_gate must be a boolean" in str(exc)
    else:
        raise AssertionError("expected ValueError")


@pytest.mark.parametrize(
    ("positions", "opposite_position", "current_position_gate", "kept"),
    [
        ({}, True, False, []),
        ({"yes": 0.0}, True, False, []),
        ({"yes": 20.0}, True, False, ["no"]),
        ({"no": 20.0}, True, False, ["yes"]),
        ({"yes": 20.0, "no": 15.0}, True, False, ["yes", "no"]),
        ({"yes": 20.0}, True, True, []),
        ({}, False, False, ["yes", "no"]),
        ({"yes": 20.0}, {"enable": True}, False, ["no"]),
        ({}, {"enable": False, "different_game": True}, False, ["yes", "no"]),
        ({}, {"enable": False, "position_tp": True}, False, ["yes", "no"]),
        ({}, {"enable": True, "position_tp": True}, False, []),
    ],
)
def test_opposite_position_filters_legs(positions, opposite_position, current_position_gate, kept):
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(oe=positions))
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "share_if_wins": 10.0},
        {"venue": "POLYMARKET", "role": "no", "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(
        opposite_position=opposite_position, current_position_gate=current_position_gate,
    ).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == kept


def test_opposite_position_filters_candidate_legs_before_share_scaling():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 20.0}))
    yes = {"venue": "POLYMARKET", "role": "yes", "qty": 10.0, "share_if_wins": 10.0}
    no = {**yes, "role": "no"}
    ctx.scratch["candidates"] = [
        {"candidate_id": "mixed", "rate": 0.1, "legs": [yes, no]},
        {"candidate_id": "same-only", "legs": [yes]},
    ]

    _run(ShareLimitModification(max_leg_share=5.0, opposite_position=True).execute(ctx))

    candidate, = ctx.scratch["candidates"]
    assert candidate["candidate_id"] == "mixed"
    assert candidate["rate"] == 0.1
    assert [(leg["role"], leg["qty"]) for leg in candidate["legs"]] == [("no", 5.0)]


def test_opposite_position_requires_boolean_param():
    with pytest.raises(ValueError, match="opposite_position must be a boolean"):
        ShareLimitModification(opposite_position="true")


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"enable": "true"}, "opposite_position.enable"),
        ({"enable": True, "different_game": 1}, "opposite_position.different_game"),
        ({"enable": True, "position_tp": 1}, "opposite_position.position_tp"),
        ({"enable": True, "position_tp_reverse": 1}, "opposite_position.position_tp_reverse"),
        ({"enable": True, "break_tp": True}, "opposite_position.break_tp"),
        ({"enable": True, "break_tp": 0}, "opposite_position.break_tp"),
        ({"enable": True, "break_tp": 1.0}, "opposite_position.break_tp"),
        ({"unknown": True}, "unknown fields"),
    ],
)
def test_opposite_position_validates_object_fields(params, message):
    with pytest.raises(ValueError, match=message):
        ShareLimitModification(opposite_position=params)


@pytest.mark.parametrize(
    ("opening_scores", "current_score", "position_side", "kept"),
    [
        (["4-3"], " 4 - 3 ", "LONG", []),
        (["4-3"], "4-4", "LONG", ["no"]),
        (["6-4, 0-0"], "4-6, 0-0", "LONG", ["no"]),
        (["6-6(1-2)"], "6-6(2-2)", "LONG", ["no"]),
        ([None], "4-4", "LONG", []),
        (["4-3"], "", "LONG", []),
        (["4-3"], "4-4", "SHORT", ["yes"]),
        (["4-4", "4-3"], "4-4", "LONG", ["no"]),
    ],
)
def test_opposite_position_different_game_checks_opening_order_score(
    opening_scores, current_score, position_side, kept,
):
    orders = [
        SimpleNamespace(client_order_id=f"open-{i}", tags=[f"arb:order_score={score}"] if score else [])
        for i, score in enumerate(opening_scores)
    ]
    positions = [
        SimpleNamespace(
            id=f"pos-{i}", opening_order_id=order.client_order_id, instrument_id="Y.ORBITEXCH",
            quantity=5.0, side=position_side,
        )
        for i, order in enumerate(orders)
    ]
    held = "yes" if position_side == "LONG" else "no"
    ctx = live_context(
        infos={"Y.ORBITEXCH": {"claim": "yes"}},
        positions=positions,
        orders=orders,
        portfolio=_Portfolio(oe={held: 5.0 * len(positions)}),
        sports_store=SimpleNamespace(get=lambda _: SimpleNamespace(score=current_score)),
    )
    ctx.pair_registry.register(ctx.pair_id, ["Y.ORBITEXCH"], game_id=42)
    ctx.scratch["legs"] = [{"role": "yes"}, {"role": "no"}]

    _run(ShareLimitModification(
        opposite_position={"enable": True, "different_game": True},
    ).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == kept


@pytest.mark.parametrize(
    ("opening_score", "current_score", "first_serve", "side", "set_games", "different_game", "kept"),
    [
        ("2-2", "3-2", "home", "LONG", 6, False, []),
        ("3-2", "4-2", "home", "LONG", 6, True, ["no"]),
        ("4-2", "4-3", "home", "LONG", 6, True, []),
        ("4-2", "4-3", "home", "SHORT", 6, False, ["yes"]),
        ("2-2", "3-2", "away", "LONG", 6, False, ["no"]),
        ("3-2", "4-2", "", "LONG", 6, False, []),
        ("5-4", "6-4, 0-0", "", "LONG", 6, True, ["no"]),
        ("6-6(2-2)", "6-6(4-2)", "home", "LONG", 6, False, []),
        ("6-6(2-2)", "7-6(7-4), 0-0", "", "LONG", 6, False, ["no"]),
        ("3-3(2-2)", "4-3(7-4), 0-0", "", "LONG", 4, False, ["no"]),
        ("6-6(2-2)", "6-7(4-7), 1-0", "away", "LONG", 6, False, []),
        ("6-6(2-2)", "6-7(4-7), 1-0", "home", "LONG", 6, False, ["no"]),
        (None, "6-4, 0-0", "home", "LONG", 6, False, []),
    ],
)
def test_opposite_position_tp_requires_an_improvement_for_the_held_side(
    opening_score, current_score, first_serve, side, set_games, different_game, kept,
):
    order = SimpleNamespace(
        client_order_id="opening",
        tags=[f"arb:order_score={opening_score}"] if opening_score else [],
    )
    position = SimpleNamespace(
        opening_order_id=order.client_order_id, instrument_id="Y.ORBITEXCH", quantity=5.0, side=side,
    )
    held = "yes" if side == "LONG" else "no"
    ctx = live_context(
        infos={"Y.ORBITEXCH": {"claim": "yes"}},
        positions=[position],
        orders=[order],
        portfolio=_Portfolio(oe={held: 5.0}),
        sports_store=SimpleNamespace(get=lambda _: SimpleNamespace(score=current_score, first_serve=first_serve)),
    )
    ctx.pair_registry.register(ctx.pair_id, ["Y.ORBITEXCH"], game_id=42)
    ctx.__dict__["set_games"] = set_games
    ctx.scratch["legs"] = [{"role": "yes"}, {"role": "no"}]

    _run(ShareLimitModification(opposite_position={
        "enable": True, "different_game": different_game, "position_tp": True,
    }).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == kept


def test_opposite_position_removes_ineligible_selected_legs():
    ctx = EvalContext(pair_id="p", portfolio=_Portfolio(pm={"yes": 20.0}))
    selected = {"legs": [{"venue": "POLYMARKET", "role": "yes", "share_if_wins": 10.0}]}
    ctx.scratch.update(candidates=[selected], selected_candidate=selected, legs=selected["legs"])

    _run(ShareLimitModification(opposite_position=True).execute(ctx))

    assert ctx.scratch["candidates"] == []
    assert ctx.scratch["selected_candidate"]["legs"] == []
    assert ctx.scratch["legs"] == []


class _ExposurePortfolio(_Portfolio):
    def __init__(self, profits, **positions):
        super().__init__(**positions)
        self._profits = profits

    def outcome_exposures(self, pair_id):
        return {role: OutcomeExposure(value, 0.0) for role, value in self._profits.items()}


def _position_tp_reverse_context(portfolio, held="yes", current_score=None, *, opening_score=None, first_serve="home", **kwargs):
    default_opening, improved_score = ("2-0", "4-0") if held == "yes" else ("4-2", "4-3")
    opening_score = default_opening if opening_score is None else opening_score
    instrument_id = f"{held.upper()}.ORBITEXCH"
    order = SimpleNamespace(client_order_id="opening", tags=[f"arb:order_score={opening_score}"])
    position = SimpleNamespace(
        opening_order_id=order.client_order_id, instrument_id=instrument_id, quantity=5.0, side="LONG",
    )
    infos = {instrument_id: {"claim": held}, "N.POLYMARKET": {"claim": "no"}}
    ctx = live_context(
        infos=infos, positions=[position], orders=[order], portfolio=portfolio,
        sports_store=SimpleNamespace(get=lambda _: SimpleNamespace(
            score=improved_score if current_score is None else current_score, first_serve=first_serve,
        )),
        **kwargs,
    )
    ctx.pair_registry.register(ctx.pair_id, list(infos), game_id=42)
    return ctx


@pytest.mark.parametrize(
    ("opening", "current", "held", "first_serve", "set_games", "position_tp", "passes"),
    [
        ("6-3, 2-2", "6-3, 3-2", "yes", "home", 6, False, True),
        ("6-4, 2-2", "6-4, 3-2", "yes", "home", 6, False, False),
        ("6-4, 3-2", "6-4, 4-2", "yes", "home", 6, True, True),
        ("6-4, 4-2", "6-4, 4-3", "yes", "home", 6, False, False),
        ("6-4, 4-2", "6-4, 4-3", "no", "home", 6, False, True),
        ("5-4", "6-4, 2-0", "yes", "home", 6, True, False),
        ("6-4, 6-6(2-1)", "6-4, 6-6(4-1)", "yes", "home", 6, False, False),
        ("6-4, 6-6(6-4)", "6-4, 7-6(7-4)", "yes", "home", 6, True, False),
        ("4-2, 2-1", "4-2, 3-1", "yes", "home", 4, False, True),
        ("6-4, 3-2", "6-4, 4-2", "yes", "", 6, False, False),
        ("", "6-4, 4-2", "yes", "home", 6, False, False),
        ("3-2", "4-2", "yes", "home", 6, False, False),
        ("3-2", "4-2", "yes", "home", 6, True, False),
        ("6-4, 4-6, 3-2", "6-4, 4-6, 4-2", "yes", "home", 6, False, False),
    ],
)
def test_opposite_position_break_tp(opening, current, held, first_serve, set_games, position_tp, passes):
    ctx = _position_tp_reverse_context(
        _Portfolio(oe={held: 5.0}), held, current, opening_score=opening, first_serve=first_serve,
    )
    ctx.__dict__["set_games"] = set_games
    ctx.scratch["legs"] = [{"role": "yes"}, {"role": "no"}]

    _run(ShareLimitModification(opposite_position={
        "enable": True, "break_tp": 2, "position_tp": position_tp,
    }).execute(ctx))

    opposite = "no" if held == "yes" else "yes"
    assert [leg["role"] for leg in ctx.scratch["legs"]] == ([opposite] if passes else [])


def test_position_tp_reverse_skips_profit_check_after_break_advantage_is_lost(monkeypatch):
    portfolio = _ExposurePortfolio({"yes": 2.7775, "no": -2.2725}, pm={"yes": 5.05})
    monkeypatch.setattr(portfolio, "outcome_exposures", lambda _: pytest.fail("利润预算不应执行"))
    ctx = _position_tp_reverse_context(portfolio, current_score="6-6(6-3)")
    ctx.scratch["candidates"] = [{"legs": [{"venue": "POLYMARKET", "role": "no", "price": 0.53}]}]

    _run(ShareLimitModification(opposite_position={
        "enable": True, "different_game": True, "position_tp_reverse": True,
    }).execute(ctx))

    assert ctx.scratch["candidates"] == []


@pytest.mark.parametrize("shape", ["legs", "selected_candidate", "candidates"])
@pytest.mark.parametrize(("yes_profit", "no_profit", "expected"), [
    (3.0, -2.0, 12.0),
    (0.0, 0.0, None),
    (3.0, 0.0, None),
    (-1.0, -2.0, None),
    (0.0, -2.0, None),
])
def test_position_tp_reverse_replaces_share_or_blocks_orders(shape, yes_profit, no_profit, expected):
    ctx = _position_tp_reverse_context(_ExposurePortfolio(
        {"yes": yes_profit, "no": no_profit}, oe={"yes": 10.0},
    ))
    leg = {"venue": "POLYMARKET", "role": "no", "price": 0.25, "qty": 5.0, "share_if_wins": 5.0}
    if shape == "legs":
        ctx.scratch[shape] = [leg]
    elif shape == "selected_candidate":
        ctx.scratch[shape] = {"legs": [leg]}
    else:
        ctx.scratch[shape] = [{"legs": [leg]}]

    _run(ShareLimitModification(opposite_position={"enable": True, "position_tp_reverse": True}).execute(ctx))

    if shape == "selected_candidate":
        output = ctx.scratch[shape].get("legs", [])
        assert output == ctx.scratch["legs"]
    elif shape == "candidates":
        output = [item for candidate in ctx.scratch[shape] for item in candidate["legs"]]
    else:
        output = ctx.scratch[shape]
    if expected is None:
        assert output == []
    else:
        result, = output
        assert (result["qty"], result["share_if_wins"], result["cost"]) == (expected, expected, yes_profit)


@pytest.mark.parametrize("max_share", [None, 1.0])
def test_position_tp_reverse_uses_final_order_price_without_share_limit(max_share):
    ctx = _position_tp_reverse_context(
        _ExposurePortfolio({"yes": 3.0, "no": -2.0}, oe={"yes": 10.0}, pm={"no": 2.0}),
        strategy_defaults={"max_leg_share": 1.0},
    )
    ctx.scratch["candidates"] = [{"legs": [{
        "instrument_id": "N.POLYMARKET", "venue": "POLYMARKET", "role": "no",
        "price": 0.25, "qty": 5.0, "share_if_wins": 5.0,
    }]}]
    _run(ShareLimitModification(
        max_leg_share=max_share, opposite_position={"enable": True, "position_tp_reverse": True},
    ).execute(ctx))
    assert ctx.scratch["candidates"][0]["legs"][0]["share_if_wins"] == pytest.approx(12.0)
    _run(CandiSelectAction().execute(ctx))
    _run(PlaceBetsAction(spread=-0.05).execute(ctx))

    order, = ctx.scratch["execution_plan"].orders
    assert order.spec["price"] == pytest.approx(0.30)
    assert order.spec["qty"] == pytest.approx(10.0)


def test_position_tp_reverse_uses_oe_lay_liability_and_economic_opposite_direction():
    ctx = _position_tp_reverse_context(_ExposurePortfolio({"yes": -2.0, "no": 6.0}, oe={"no": 10.0}), held="no")
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH", "exec_instrument_id": "N.ORBITEXCH", "claim": "yes",
        "venue": "ORBITEXCH", "lay_price": 2.5, "qty": 1.0, "share_if_wins": 2.5,
    }]
    _run(ShareLimitModification(opposite_position={"enable": True, "position_tp_reverse": True}).execute(ctx))
    _run(PlaceBetsAction().execute(ctx))

    leg, = ctx.scratch["legs"]
    assert (leg["qty"], leg["share_if_wins"], leg["cost"]) == (4.0, 10.0, 6.0)
    order, = ctx.scratch["execution_plan"].orders
    assert (order.spec["side"], order.spec["qty"], order.spec["price"]) == ("SELL", 4.0, 2.5)


def test_position_tp_reverse_uses_the_budget_once_for_a_multileg_candidate():
    ctx = _position_tp_reverse_context(_ExposurePortfolio({"yes": 6.0, "no": -2.0}, oe={"yes": 10.0}))
    ctx.scratch["candidates"] = [{"legs": [
        {"role": "no", "venue": "POLYMARKET", "price": 0.25},
        {"role": "no", "venue": "ORBITEXCH", "price": 2.0},
    ]}]
    _run(ShareLimitModification(opposite_position={"enable": True, "position_tp_reverse": True}).execute(ctx))

    candidate, = ctx.scratch["candidates"]
    assert [(leg["qty"], leg["cost"]) for leg in candidate["legs"]] == [(12.0, 3.0), (3.0, 3.0)]


def test_current_order_gate_defaults_to_disabled():
    order = SimpleNamespace(instrument_id="N.ORBITEXCH")
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET", "N.ORBITEXCH"],
        orders=[order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_order_gate_blocks_all_legs_for_any_pair_open_order():
    order = SimpleNamespace(instrument_id="N.ORBITEXCH")
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET", "N.ORBITEXCH"],
        orders=[order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_current_order_gate_blocks_all_candidates_before_outcome_filtering():
    order = SimpleNamespace(instrument_id="Y.POLYMARKET")
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET", "N.POLYMARKET"],
        orders=[order],
        portfolio=_Portfolio(pm={"yes": 20.0}),
    )
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "opposite",
            "legs": [
                {"venue": "POLYMARKET", "role": "no", "qty": 10.0, "share_if_wins": 10.0},
            ],
        },
    ]
    ctx.scratch["selected_candidate"] = dict(ctx.scratch["candidates"][0])
    ctx.scratch["legs"] = list(ctx.scratch["candidates"][0]["legs"])

    _run(
        ShareLimitModification(
            current_position_gate=True,
            current_order_gate={"enable": True},
        ).execute(ctx),
    )

    assert ctx.scratch["candidates"] == []
    assert ctx.scratch["selected_candidate"] == {}
    assert ctx.scratch["legs"] == []


def test_current_order_gate_allows_when_pair_has_no_open_order():
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_order_gate_ignores_open_order_outside_pair():
    outside_order = SimpleNamespace(instrument_id="X.ORBITEXCH")
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[outside_order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_order_gate_missing_live_state_fails_closed():
    ctx = EvalContext(pair_id="p")
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_current_order_gate_requires_object_param():
    try:
        ShareLimitModification(current_order_gate=True)
    except ValueError as exc:
        assert "current_order_gate must be an object" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_current_order_gate_can_ignore_submitted_start_game_open_order():
    open_order = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-1",
        ts_submitted=123,
        status="SUBMITTED",
        tags=["arb:intent=start_game"],
    )
    historical_view = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-1",
        ts_submitted=123,
        status="SUBMITTED",
        tags=["arb:intent=start_game"],
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[open_order],
        order_history=[historical_view],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(
        current_order_gate={
            "enable": True,
            "ignore_start_price": True,
        },
    ).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_order_gate_blocks_unsubmitted_open_order():
    order = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-1",
        ts_submitted=0,
        tags=["arb:intent=start_game"],
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(
        current_order_gate={
            "enable": True,
            "ignore_start_price": True,
        },
    ).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_current_order_gate_ignores_start_game_order_even_with_other_history():
    current = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-2",
        ts_submitted=200,
        status="SUBMITTED",
        tags=["arb:intent=start_game"],
    )
    denied = SimpleNamespace(
        instrument_id="N.POLYMARKET",
        client_order_id="O-1",
        ts_submitted=0,
        status="DENIED",
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET", "N.POLYMARKET"],
        orders=[current],
        order_history=[denied, current],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(
        current_order_gate={
            "enable": True,
            "ignore_start_price": True,
        },
    ).execute(ctx))

    assert [leg["role"] for leg in ctx.scratch["legs"]] == ["yes"]


def test_current_order_gate_blocks_submitted_non_start_game_order():
    current = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-2",
        ts_submitted=200,
        status="SUBMITTED",
        tags=["arb:intent=arbitrage"],
    )
    prior = SimpleNamespace(
        instrument_id="N.POLYMARKET",
        client_order_id="O-1",
        ts_submitted=100,
        status="SUBMITTED",
        tags=["arb:intent=start_game"],
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET", "N.POLYMARKET"],
        orders=[current],
        order_history=[prior, current],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(
        current_order_gate={
            "enable": True,
            "ignore_start_price": True,
        },
    ).execute(ctx))

    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize("status", ["INITIALIZED", "SUBMITTED"])
def test_current_order_gate_blocks_inflight_order_missing_from_orders_open(status):
    order = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-inflight",
        status=status,
        ts_submitted=0 if status == "INITIALIZED" else 123,
        tags=["arb:intent=arbitrage"],
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[],
        order_history=[order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize("status", ["DENIED", "REJECTED", "CANCELED", "EXPIRED", "FILLED"])
def test_current_order_gate_ignores_terminal_order_history(status):
    order = SimpleNamespace(
        instrument_id="Y.POLYMARKET",
        client_order_id="O-terminal",
        status=status,
        ts_submitted=123,
        tags=["arb:intent=arbitrage"],
    )
    ctx = live_context(
        instrument_ids=["Y.POLYMARKET"],
        orders=[],
        order_history=[order],
        portfolio=_Portfolio(pm={"yes": 0.0}),
    )
    ctx.scratch["legs"] = [
        {"venue": "POLYMARKET", "role": "yes", "price": 0.4, "share_if_wins": 10.0},
    ]

    _run(ShareLimitModification(current_order_gate={"enable": True}).execute(ctx))

    assert ctx.scratch["legs"]


def test_current_order_gate_rejects_removed_spread_param():
    try:
        ShareLimitModification(
            current_order_gate={
                "enable": True,
                "ignore_start_price": True,
                "spread": 0.05,
            },
        )
    except ValueError as exc:
        assert "unknown fields: ['spread']" in str(exc)
    else:
        raise AssertionError("expected ValueError")
