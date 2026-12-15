"""指定盘号的逐腿已赢局数门槛。"""

from types import SimpleNamespace

import pytest

from launchers.arb_node import register_builtin_checks_and_actions
from src.arbitrage.strategy.actions.game_count import GameCountAction
from src.arbitrage.strategy.check_action_registry import build_action
from tests.arbitrage.strategy._live_state import live_context


_HOME = "H.POLYMARKET"
_AWAY = "A.POLYMARKET"
_INFOS = {
    _HOME: {"selection_role": "home", "claim": "yes"},
    _AWAY: {"selection_role": "away", "claim": "no"},
}


def _context(score):
    sports = {42: SimpleNamespace(score=score)}
    ctx = live_context(infos=_INFOS, instrument_ids=list(_INFOS), sports_store=sports)
    ctx.pair_registry.register(ctx.pair_id, list(_INFOS), game_id=42)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("score", "sets", "minimum", "expected"),
    [
        ("2-1", [1], 2, [_HOME]),
        ("6-4, 0-1", [1, 3], 2, [_HOME, _AWAY]),
        ("6-4, 4-6, 1-3", [1, 3], 3, [_AWAY]),
        ("6-4, 4-6, 1-3", [1, 3], 4, []),
        ("6-6(4-2)", [1], 6, [_HOME, _AWAY]),
        ("6-6(4-2)", [1], 7, []),
        ("0-0", [1], 0, [_HOME, _AWAY]),
        ("6-4", [1], 2, []),
        ("bad", [1], 2, []),
        ("bad", [], 2, [_HOME, _AWAY]),
    ],
)
async def test_game_count_filters_legs_by_current_set(score, sets, minimum, expected):
    register_builtin_checks_and_actions()
    action = build_action({"type": "game_count", "params": {"set": sets, "count": minimum}})
    ctx = _context(score)
    ctx.scratch["legs"] = [
        {"instrument_id": _HOME, "side": "SELL"},
        {"instrument_id": _AWAY, "side": "BUY"},
    ]
    await action.execute(ctx)
    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == expected


@pytest.mark.asyncio
async def test_game_count_filters_candidate_pool_and_selected_candidate():
    ctx = _context("1-3")
    home = {"instrument_id": _HOME, "side": "BUY"}
    away = {"instrument_id": _AWAY, "side": "SELL"}
    cancel = {"cancel_pair_orders": True, "legs": []}
    ctx.scratch["candidates"] = [
        {"legs": [home, away], "rate": 0.2},
        {"legs": [home]},
        cancel,
    ]
    action = GameCountAction(set=[1], count=3)

    await action.execute(ctx)
    assert ctx.scratch["candidates"] == [{"legs": [away], "rate": 0.2}, cancel]
    ctx.scratch["selected_candidate"] = {"legs": [home, away], "rate": 0.2}
    await action.execute(ctx)
    assert ctx.scratch["selected_candidate"] == {"legs": [away], "rate": 0.2}
    assert ctx.scratch["legs"] == [away]
    ctx.scratch["selected_candidate"] = cancel
    await action.execute(ctx)
    assert ctx.scratch["selected_candidate"] is cancel


@pytest.mark.parametrize(
    ("sets", "count"),
    [(1, 2), ([0], 2), ([True], 2), ([1.0], 2), ([1], -1), ([1], True), ([1], "2")],
)
def test_game_count_rejects_invalid_parameters(sets, count):
    with pytest.raises(ValueError, match="game_count"):
        GameCountAction(set=sets, count=count)
