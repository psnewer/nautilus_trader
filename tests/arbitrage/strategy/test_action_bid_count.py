"""验证同盘买单上限及持仓、平仓后的买入拦截。"""

from types import SimpleNamespace

import pytest

from launchers.arb_node import register_builtin_checks_and_actions
from src.arbitrage.strategy.check_action_registry import build_action
from tests.arbitrage.strategy._live_state import live_context


HOME = "H.POLYMARKET"
AWAY = "A.POLYMARKET"


def _order(side, score="6-3, 1-0", status="ACCEPTED", filled_qty=0):
    return SimpleNamespace(
        instrument_id=HOME, side=side, status=status, filled_qty=filled_qty,
        tags=[f"arb:order_score={score}"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("orders", "positions", "expected"),
    [
        ([], [], "BUY"),
        ([_order("BUY")], [], None),
        ([_order("BUY", status="FILLED", filled_qty=5)], [], None),
        ([_order("BUY", status="CANCELED")], [], "BUY"),
        ([_order("BUY", status="CANCELED", filled_qty=1)], [], None),
        ([_order("BUY"), _order("SELL", status="ACCEPTED")], [], None),
        ([_order("BUY"), _order("SELL", status="FILLED", filled_qty=5)], [], None),
        ([_order("BUY", "4-2"), _order("SELL", status="FILLED", filled_qty=5)], [], None),
        ([_order("SELL", status="CANCELED")], [], "BUY"),
        ([_order("BUY"), _order("SELL", status="CANCELED")], [], None),
        ([_order("BUY"), _order("SELL", "4-2")], [], None),
        ([_order("BUY", "4-2")], [], "BUY"),
        ([_order("BUY")], [SimpleNamespace(
            id="POS-1", instrument_id=HOME, side="LONG", quantity=5,
        )], "SELL"),
        ([], [SimpleNamespace(
            id="POS-2", instrument_id=AWAY, side="LONG", quantity=5,
        )], None),
    ],
)
async def test_bid_count_applies_after_place_bets(orders, positions, expected):
    register_builtin_checks_and_actions()
    ctx = live_context(
        infos={HOME: {"claim": "yes"}, AWAY: {"claim": "no"}},
        instrument_ids=[HOME, AWAY],
        order_history=orders,
        positions=positions,
        sports_store={42: SimpleNamespace(score="6-3, 2-1")},
    )
    ctx.pair_registry.register(ctx.pair_id, [HOME, AWAY], game_id=42)
    ctx.scratch["legs"] = [
        {"instrument_id": AWAY, "venue": "POLYMARKET", "claim": "no", "price": 0.4, "qty": 5},
    ]
    await build_action({"type": "place_bets", "params": {"limit": False}}).execute(ctx)
    assert "execution_plan" in ctx.scratch
    await build_action({"type": "bid_count"}).execute(ctx)
    plan = ctx.scratch.get("execution_plan")
    if expected is None:
        assert plan is None
    else:
        assert plan is not None
        assert [order.spec["side"] for order in plan.orders] == [expected]
