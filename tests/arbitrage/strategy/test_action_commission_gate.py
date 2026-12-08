"""CommissionGateAction:按各交易场馆 yes/no best-ask 概率和过滤下单计划。"""

import asyncio

import pytest

from src.arbitrage.strategy.actions.commission_gate import CommissionGateAction
from tests.arbitrage.strategy._live_state import live_context


_INFOS = {
    "Y.POLYMARKET": {"claim": "yes"},
    "N.POLYMARKET": {"claim": "no"},
    "Y.ORBITEXCH": {"claim": "yes"},
    "N.ORBITEXCH": {"claim": "no"},
    "Y.SHARPEXCH": {"claim": "yes"},
    "N.SHARPEXCH": {"claim": "no"},
}
_LEGS = [{"instrument_id": "Y.POLYMARKET", "side": "BUY", "claim": "yes"}]


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _ctx(*, pm_yes=0.49, pm_no=0.50, oe_asks=(0.20, 0.20), se_asks=(0.50, 0.50)):
    asks = {
        "Y.POLYMARKET": pm_yes,
        "N.POLYMARKET": pm_no,
        "Y.ORBITEXCH": oe_asks[0],
        "N.ORBITEXCH": oe_asks[1],
        "Y.SHARPEXCH": se_asks[0],
        "N.SHARPEXCH": se_asks[1],
    }
    books = {iid: {"ask": ask} for iid, ask in asks.items() if ask is not None}
    return live_context(infos=_INFOS, books=books, instrument_ids=list(_INFOS))


def test_below_threshold_passes_legs_unchanged():
    ctx = _ctx(pm_yes=0.49, pm_no=0.50)
    ctx.scratch["legs"] = list(_LEGS)

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["legs"] == _LEGS


@pytest.mark.parametrize("pm_no", [0.51, 0.52])
def test_equal_or_above_threshold_blocks_legs(pm_no):
    ctx = _ctx(pm_yes=0.49, pm_no=pm_no)
    ctx.scratch["legs"] = list(_LEGS)

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_missing_pm_outcome_fails_closed():
    ctx = _ctx(pm_no=None)
    ctx.scratch["legs"] = list(_LEGS)

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize(
    ("pm_yes", "pm_no"),
    [
        (0.49, 0.49),
        (0.51, 0.51),
    ],
)
def test_closed_range_boundaries_pass(pm_yes, pm_no):
    ctx = _ctx(pm_yes=pm_yes, pm_no=pm_no)
    ctx.scratch["legs"] = list(_LEGS)

    _run(
        CommissionGateAction(
            min_commission=0.98,
            max_commission=1.02,
        ).execute(ctx),
    )

    assert ctx.scratch["legs"] == _LEGS


@pytest.mark.parametrize(
    ("pm_yes", "pm_no"),
    [
        (0.48, 0.49),
        (0.51, 0.52),
    ],
)
def test_outside_closed_range_blocks(pm_yes, pm_no):
    ctx = _ctx(pm_yes=pm_yes, pm_no=pm_no)
    ctx.scratch["legs"] = list(_LEGS)

    _run(
        CommissionGateAction(
            min_commission=0.98,
            max_commission=1.02,
        ).execute(ctx),
    )

    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize(
    ("limit", "oe_asks", "se_asks", "allowed"),
    [
        (True, (0.51, 0.51), (0.49, 0.49), True),
        (True, (0.51, 0.52), (0.50, 0.50), False),
        (True, (0.50, 0.50), (0.48, 0.49), False),
        (True, (0.50, None), (0.50, 0.50), False),
        (True, (0.50, 0.50), (None, None), False),
        (False, (0.51, 0.52), (None, None), True),
    ],
)
def test_limit_requires_complete_in_range_quotes_from_each_registered_venue(
    limit, oe_asks, se_asks, allowed,
):
    ctx = _ctx(oe_asks=oe_asks, se_asks=se_asks)
    ctx.scratch["legs"] = list(_LEGS)

    _run(
        CommissionGateAction(
            min_commission=0.98,
            max_commission=1.02,
            limit=limit,
        ).execute(ctx),
    )

    assert ctx.scratch["legs"] == (_LEGS if allowed else [])


def test_limit_uses_strict_threshold_for_non_pm_venues_and_preserves_cancel():
    ctx = _ctx(oe_asks=(0.50, 0.50), se_asks=(0.49, 0.50))
    cancel = {"candidate_id": "cancel", "cancel_pair_orders": True, "legs": []}
    ctx.scratch["candidates"] = [
        {"candidate_id": "submit", "legs": list(_LEGS)},
        cancel,
    ]

    _run(CommissionGateAction(commission=1.0, limit=True).execute(ctx))

    assert ctx.scratch["candidates"] == [cancel]


@pytest.mark.parametrize("value", [0, "true", None])
def test_invalid_limit_fails_fast(value):
    with pytest.raises(ValueError, match="limit must be a boolean"):
        CommissionGateAction(commission=1.0, limit=value)


def test_blocks_selected_candidate_and_synchronizes_legs():
    ctx = _ctx(pm_yes=0.50, pm_no=0.50)
    selected = {"candidate_id": "chosen", "rate": 0.04, "legs": list(_LEGS)}
    ctx.scratch.update(selected_candidate=selected, legs=list(_LEGS))

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["selected_candidate"] == {
        "candidate_id": "chosen",
        "rate": 0.04,
        "legs": [],
    }
    assert ctx.scratch["legs"] == []


def test_blocks_submit_candidates_but_preserves_cancel_candidate():
    ctx = _ctx(pm_yes=0.50, pm_no=0.50)
    cancel = {"candidate_id": "cancel", "cancel_pair_orders": True, "legs": []}
    ctx.scratch["candidates"] = [
        {"candidate_id": "submit", "legs": list(_LEGS)},
        cancel,
    ]

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["candidates"] == [cancel]


def test_cancel_only_input_is_noop_even_without_pm_quotes():
    ctx = _ctx(pm_no=None)
    cancel = {"candidate_id": "cancel", "cancel_pair_orders": True, "legs": []}
    ctx.scratch["selected_candidate"] = cancel

    _run(CommissionGateAction(commission=1.0).execute(ctx))

    assert ctx.scratch["selected_candidate"] is cancel


@pytest.mark.parametrize("value", [None, "bad", float("nan"), float("inf")])
def test_invalid_commission_fails_fast(value):
    with pytest.raises(ValueError, match="finite number"):
        CommissionGateAction(commission=value)


def test_range_requires_both_finite_bounds_in_order():
    with pytest.raises(ValueError, match="min_commission"):
        CommissionGateAction(max_commission=1.02)
    with pytest.raises(ValueError, match="max_commission"):
        CommissionGateAction(min_commission=0.98)
    with pytest.raises(ValueError, match="must be <="):
        CommissionGateAction(min_commission=1.02, max_commission=0.98)
    with pytest.raises(ValueError, match="cannot be combined"):
        CommissionGateAction(commission=1.02, min_commission=0.98, max_commission=1.02)
