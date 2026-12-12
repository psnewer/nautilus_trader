"""ScoreSelectionAction：按最新比分和订单方向过滤 candidate、候选池或裸 legs。"""

import asyncio
from types import SimpleNamespace

import pytest

from nautilus_trader.model.identifiers import InstrumentId
from src.arbitrage.strategy.actions.candi_select import CandiSelectAction
from src.arbitrage.strategy.actions.current_set_game_selection import CurrentSetGameSelectionAction
from src.arbitrage.strategy.actions.score_selection import ScoreSelectionAction
from src.arbitrage.strategy.actions.score_selection import _compare_score
from src.arbitrage.strategy.actions.serve_gate import server_role_at_score
from src.arbitrage.strategy.actions.set_selection import SetSelectionAction
from tests.arbitrage.strategy._live_state import live_context


_INFOS = {
    "H.POLYMARKET": {"selection_role": "home", "claim": "yes"},
    "A.POLYMARKET": {"selection_role": "away", "claim": "no"},
}


class _SportsStore:
    def __init__(self, score):
        self._state = SimpleNamespace(score=score) if score is not None else None

    def get(self, game_id):
        assert game_id == 42
        return self._state


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _ctx(score="6-4, 2-3", *, constraints=None, oe_competition=None):
    infos = dict(_INFOS)
    if oe_competition is not None:
        infos["O.ORBITEXCH"] = {}
    ctx = live_context(
        infos=infos,
        sports_store=_SportsStore(score),
        constraints=constraints,
    )
    ctx.pair_registry.register(ctx.pair_id, list(infos), game_id=42)
    if oe_competition is not None:
        ctx.cache.instrument(InstrumentId.from_str("O.ORBITEXCH")).competition_name = oe_competition
    legs = [
        {"instrument_id": "H.POLYMARKET", "side": "BUY", "claim": "yes"},
        {"instrument_id": "A.POLYMARKET", "side": "BUY", "claim": "no"},
        {"instrument_id": "H.POLYMARKET", "side": "SELL", "claim": "yes"},
        {"instrument_id": "A.POLYMARKET", "side": "SELL", "claim": "no"},
    ]
    ctx.scratch["selected_candidate"] = {"candidate_id": "chosen", "rate": 0.1, "legs": legs}
    ctx.scratch["legs"] = legs
    return ctx


@pytest.mark.parametrize("winning_score", ["4-0", "4-1", "4-2", "4-3(8-6)"])
def test_next_gen_score_gates_recognize_completed_short_sets(winning_score):
    competition = "ATP nExTGen Finals - Jeddah"
    score = f"1-4, {winning_score}"
    for action in (ScoreSelectionAction(standing="draw"), SetSelectionAction(standing="draw")):
        ctx = _ctx(score, oe_competition=competition)
        _run(action.execute(ctx))
        assert len(ctx.scratch["legs"]) == 4

    ctx = _ctx(score, oe_competition=competition)
    _run(CurrentSetGameSelectionAction(standing="win|draw|lose").execute(ctx))
    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize("score", ["3-3", "3-3(7-8)"])
@pytest.mark.parametrize("action_type", [ScoreSelectionAction, CurrentSetGameSelectionAction])
def test_next_gen_tiebreak_uses_existing_action_switch(score, action_type):
    ctx = _ctx(score, oe_competition="ATP - Next Gen Finals")
    _run(action_type(standing="draw", tie_break=True).execute(ctx))
    assert len(ctx.scratch["legs"]) == 4

    ctx = _ctx(score, oe_competition="ATP - Next Gen Finals")
    _run(action_type(standing="draw", tie_break=False).execute(ctx))
    assert ctx.scratch["legs"] == []

    ctx = _ctx(score, oe_competition="ATP Main Tour")
    ctx.cache.instrument(InstrumentId.from_str("H.POLYMARKET")).competition_name = "Next Gen"
    _run(action_type(standing="draw", tie_break=False).execute(ctx))
    assert len(ctx.scratch["legs"]) == 4


def test_next_gen_serve_after_short_set_and_during_tiebreak():
    ctx = _ctx(oe_competition="Next Gen ATP Finals")
    assert server_role_at_score("home", "4-3(8-6)", set_games=ctx.set_games) is None
    assert server_role_at_score("home", "4-3(8-6), 0-0", set_games=ctx.set_games) == "away"
    assert server_role_at_score("home", "4-3(8-6), 3-3", set_games=ctx.set_games) is None


def test_win_draw_combination_keeps_winning_instrument_for_both_order_sides():
    ctx = _ctx()  # 主方已赢一盘，即使当前盘 2-3，比赛级仍非落后

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("H.POLYMARKET", "BUY"),
        ("H.POLYMARKET", "SELL"),
    ]
    assert ctx.scratch["selected_candidate"]["rate"] == 0.1


def test_cache_lookup_converts_registry_strings_to_instrument_ids():
    ctx = _ctx()
    original_instrument = ctx.cache.instrument
    seen = []

    def strict_instrument(instrument_id):
        assert isinstance(instrument_id, InstrumentId)
        seen.append(instrument_id)
        return original_instrument(instrument_id)

    ctx.cache.instrument = strict_instrument

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert seen
    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == [
        "H.POLYMARKET",
        "H.POLYMARKET",
    ]


def test_lose_keeps_losing_instrument_for_both_order_sides():
    ctx = _ctx()

    _run(ScoreSelectionAction(standing="lose").execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("A.POLYMARKET", "BUY"),
        ("A.POLYMARKET", "SELL"),
    ]


def test_draw_keeps_both_sides_and_both_order_directions():
    ctx = _ctx("3-3")

    _run(ScoreSelectionAction(standing="draw").execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("H.POLYMARKET", "BUY"),
        ("A.POLYMARKET", "BUY"),
        ("H.POLYMARKET", "SELL"),
        ("A.POLYMARKET", "SELL"),
    ]


@pytest.mark.parametrize(
    ("standing", "expected"),
    [
        ("win", [("H.POLYMARKET", "BUY"), ("H.POLYMARKET", "SELL")]),
        ("lose", [("A.POLYMARKET", "BUY"), ("A.POLYMARKET", "SELL")]),
        (
            " win | lose ",
            [
                ("H.POLYMARKET", "BUY"),
                ("A.POLYMARKET", "BUY"),
                ("H.POLYMARKET", "SELL"),
                ("A.POLYMARKET", "SELL"),
            ],
        ),
    ],
)
def test_standing_accepts_single_values_and_combinations(standing, expected):
    ctx = _ctx()

    _run(ScoreSelectionAction(standing=standing).execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == expected


def test_tie_break_enabled_ignores_tie_break_points():
    ctx = _ctx("6-6(3-4)")

    _run(ScoreSelectionAction(standing="win|draw", tie_break=True).execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("H.POLYMARKET", "BUY"),
        ("A.POLYMARKET", "BUY"),
        ("H.POLYMARKET", "SELL"),
        ("A.POLYMARKET", "SELL"),
    ]


def test_tie_break_explicitly_disabled_cannot_classify_six_all():
    ctx = _ctx("6-6(3-4)")

    _run(ScoreSelectionAction(standing="win|draw", tie_break=False).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_tie_break_default_treats_bare_six_all_as_zero_all():
    ctx = _ctx("6-6")

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("H.POLYMARKET", "BUY"),
        ("A.POLYMARKET", "BUY"),
        ("H.POLYMARKET", "SELL"),
        ("A.POLYMARKET", "SELL"),
    ]


def test_missing_param_passes_every_leg_without_reading_score():
    ctx = _ctx(None)
    before = ctx.scratch["selected_candidate"]

    _run(ScoreSelectionAction().execute(ctx))

    assert ctx.scratch["selected_candidate"] is before
    assert len(ctx.scratch["legs"]) == 4


def test_filters_each_candidate_before_candidate_selection():
    ctx = _ctx()
    ctx.scratch.pop("selected_candidate")
    ctx.scratch.pop("legs")
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "mixed",
            "rate": 0.1,
            "legs": [
                {"instrument_id": "H.POLYMARKET", "side": "BUY", "claim": "yes"},
                {"instrument_id": "A.POLYMARKET", "side": "BUY", "claim": "no"},
            ],
        },
        {
            "candidate_id": "trailing-buy-only",
            "rate": 0.2,
            "legs": [
                {"instrument_id": "A.POLYMARKET", "side": "BUY", "claim": "no"},
            ],
        },
    ]

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert len(ctx.scratch["candidates"]) == 1
    candidate = ctx.scratch["candidates"][0]
    assert candidate["candidate_id"] == "mixed"
    assert candidate["rate"] == 0.1
    assert [leg["instrument_id"] for leg in candidate["legs"]] == ["H.POLYMARKET"]
    assert "selected_candidate" not in ctx.scratch


def test_filters_legs_without_selected_candidate():
    ctx = _ctx()
    ctx.scratch.pop("selected_candidate")

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert [(leg["instrument_id"], leg["side"]) for leg in ctx.scratch["legs"]] == [
        ("H.POLYMARKET", "BUY"),
        ("H.POLYMARKET", "SELL"),
    ]
    assert "selected_candidate" not in ctx.scratch


def test_candidate_pool_preserves_cancel_candidate():
    ctx = _ctx()
    ctx.scratch.clear()
    candidate = {"candidate_id": "cancel", "cancel_pair_orders": True, "legs": []}
    ctx.scratch["candidates"] = [candidate]

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert ctx.scratch["candidates"] == [candidate]


def test_score_before_candi_ignores_minimum_failure_on_dropped_leg():
    ctx = _ctx(
        constraints={
            "H.POLYMARKET": {"min_quantity": 5.0},
            "A.POLYMARKET": {"min_quantity": 5.0},
        },
    )
    ctx.scratch.clear()
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "mixed",
            "legs": [
                {
                    "instrument_id": "H.POLYMARKET",
                    "venue": "POLYMARKET",
                    "side": "BUY",
                    "claim": "yes",
                    "price": 0.6,
                    "qty": 5.0,
                    "share_if_wins": 5.0,
                },
                {
                    "instrument_id": "A.POLYMARKET",
                    "venue": "POLYMARKET",
                    "side": "BUY",
                    "claim": "no",
                    "price": 0.4,
                    "qty": 1.0,
                    "share_if_wins": 1.0,
                },
            ],
        },
    ]

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))
    _run(CandiSelectAction().execute(ctx))

    assert ctx.scratch["selected_candidate"]["candidate_id"] == "mixed"
    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == ["H.POLYMARKET"]


@pytest.mark.parametrize("score", [None, "", "unknown", "6:4"])
def test_configured_action_drops_all_when_score_is_unknown(score):
    ctx = _ctx(score)

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert ctx.scratch["legs"] == []


def test_split_market_no_claim_is_not_misclassified_as_the_named_side():
    infos = {
        "HY.POLYMARKET": {"selection_role": "home", "claim": "yes"},
        "HN.POLYMARKET": {"selection_role": "home", "claim": "no"},
    }
    ctx = live_context(infos=infos, instrument_ids=list(infos), sports_store=_SportsStore("2-0"))
    ctx.pair_registry.register(ctx.pair_id, list(infos), game_id=42)
    legs = [
        {"instrument_id": "HY.POLYMARKET", "side": "BUY", "claim": "yes"},
        {"instrument_id": "HN.POLYMARKET", "side": "BUY", "claim": "no"},
    ]
    ctx.scratch["selected_candidate"] = {"legs": legs}
    ctx.scratch["legs"] = legs

    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))

    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == ["HY.POLYMARKET"]


@pytest.mark.parametrize(
    ("score", "expected"),
    [
        ("6-4, 2-3", 1),
        ("4-6, 6-3, 2-3", -1),
        ("4-6, 6-3, 3-3", 0),
        ("6-4, 6-7(7-9)", 0),
        ("6-7(7-9), 7-5, 4-2", 1),
    ],
)
def test_compare_score_uses_completed_units_then_current_unit(score, expected):
    assert _compare_score(score) == expected


@pytest.mark.parametrize("score", ["6-6", "6-6(1-2)", "6-4, 6-6(4-3)"])
def test_compare_score_rejects_tie_break_when_disabled(score):
    assert _compare_score(score, tie_break=False) is None


@pytest.mark.parametrize(
    ("score", "expected"),
    [("6-6", 0), ("6-6(1-2)", 0), ("6-4, 6-6(4-3)", 1)],
)
def test_compare_score_ignores_tie_break_points_by_default(score, expected):
    assert _compare_score(score) == expected


def test_noop_without_selected_candidate_and_for_cancel_candidate():
    ctx = _ctx()
    ctx.scratch.clear()
    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))
    assert ctx.scratch == {}

    candidate = {"cancel_pair_orders": True, "legs": []}
    ctx.scratch["selected_candidate"] = candidate
    _run(ScoreSelectionAction(standing="win|draw").execute(ctx))
    assert ctx.scratch["selected_candidate"] is candidate


def test_invalid_param_raises():
    with pytest.raises(ValueError, match="standing must be a string"):
        ScoreSelectionAction(standing=True)
    with pytest.raises(ValueError, match="invalid standing values"):
        ScoreSelectionAction(standing="ahead")
    with pytest.raises(ValueError, match="must contain win, draw, or lose"):
        ScoreSelectionAction(standing="win||lose")
    with pytest.raises(ValueError, match="tie_break must be a boolean"):
        ScoreSelectionAction(tie_break="false")
