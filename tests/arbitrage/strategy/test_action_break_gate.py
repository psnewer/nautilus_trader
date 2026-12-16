"""验证当前盘净破发方向与候选腿过滤。"""

from types import SimpleNamespace

import pytest

from launchers.arb_node import register_builtin_checks_and_actions
from src.arbitrage.strategy.check_action_registry import build_action
from tests.arbitrage.strategy._live_state import live_context


HOME = "H.POLYMARKET"
AWAY = "A.POLYMARKET"
INFOS = {
    HOME: {"selection_role": "home", "claim": "yes"},
    AWAY: {"selection_role": "away", "claim": "no"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("score", "first_serve", "set_games", "expected"),
    [
        ("1-0", "home", 6, [HOME, AWAY]),
        ("1-0", "away", 6, [AWAY]),
        ("0-1", "home", 6, [HOME]),
        ("4-5", "home", 6, [HOME]),
        ("6-3, 0-1", "home", 6, [HOME, AWAY]),
        ("7-6(7-3), 1-0", "home", 6, [AWAY]),
        ("4-3(7-1), 0-1", "home", 4, [HOME, AWAY]),
        ("6-6(4-1)", "home", 6, [HOME, AWAY]),
        ("4-6", "home", 6, [HOME, AWAY]),
        ("1-1, 2-0", "home", 6, [HOME, AWAY]),
        ("0-2", "", 6, [HOME, AWAY]),
    ],
)
async def test_break_gate_filters_only_current_set_net_break_leader(score, first_serve, set_games, expected):
    register_builtin_checks_and_actions()
    action = build_action({"type": "break_gate"})
    ctx = live_context(
        infos=INFOS, instrument_ids=list(INFOS),
        sports_store={42: SimpleNamespace(score=score, first_serve=first_serve)},
    )
    ctx.pair_registry.register(ctx.pair_id, list(INFOS), game_id=42)
    ctx.__dict__["set_games"] = set_games
    home = {"instrument_id": HOME, "side": "BUY"}
    away = {"instrument_id": AWAY, "side": "SELL"}
    cancel = {"cancel_pair_orders": True}
    ctx.scratch["legs"] = [home, away]
    await action.execute(ctx)
    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == expected

    ctx.scratch["candidates"] = [{"legs": [home, away]}, cancel]
    await action.execute(ctx)
    assert [leg["instrument_id"] for leg in ctx.scratch["candidates"][0]["legs"]] == expected
    assert ctx.scratch["candidates"][1] is cancel

    ctx.scratch["selected_candidate"] = {"legs": [home, away]}
    await action.execute(ctx)
    assert [leg["instrument_id"] for leg in ctx.scratch["selected_candidate"]["legs"]] == expected
