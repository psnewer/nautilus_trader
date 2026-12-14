"""VenueReplaceAction:非 PM 腿替换为同 outcome 的 PM 当前报价腿。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.strategy.actions.share_limit import ShareLimitModification
from src.arbitrage.strategy.actions.venue_replace import VenueReplaceAction
from tests.arbitrage.strategy._live_state import live_context


def _run(coro):
    try:
        return asyncio.run(coro)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())


def _book(ask, bid=None):
    book = MagicMock()
    book.best_ask_price.return_value = ask
    book.best_bid_price.return_value = bid
    return book


def _ctx(*, with_start=True):
    ctx = live_context(
        books={
            "Y.POLYMARKET": _book(0.40),
            "N.POLYMARKET": _book(0.55),
            "Y.ORBITEXCH": _book(0.35),
            "N.SHARPEXCH": _book(0.50),
        },
        infos={
            "Y.POLYMARKET": {"claim": "yes"},
            "N.POLYMARKET": {"claim": "no"},
            "Y.ORBITEXCH": {"claim": "yes"},
            "N.SHARPEXCH": {
                "claim": "no",
                "quote_claim": "no",
                "exec_instrument_id": "Y.SHARPEXCH",
            },
        },
    )
    if with_start:
        store = PairPriceStore(ctx.cache)
        store.initialize(ctx.pair_id, ("yes", "no"))
        store.capture_start(ctx.pair_id, {"yes": 0.40, "no": 0.60})
    return ctx


def _mixed_candidate():
    pm_yes = {
        "instrument_id": "Y.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "price": 0.40,
        "prob": 0.40,
        "role": "yes",
        "claim": "yes",
        "qty": 80.0,
        "share_if_wins": 80.0,
        "cost": 32.0,
    }
    return pm_yes, {
        "candidate_id": "mixed",
        "rate": 0.1,
        "legs": [
            pm_yes,
            {
                "instrument_id": "N.SHARPEXCH",
                "exec_instrument_id": "Y.SHARPEXCH",
                "lay_price": 2.0,
                "venue": "SHARPEXCH",
                "side": "BUY",
                "price": 2.0,
                "prob": 0.50,
                "role": "no",
                "claim": "no",
                "qty": 60.0,
                "share_if_wins": 120.0,
                "cost": 60.0,
            },
        ],
    }


def _dynamic_ctx(*, yes_ask, no_ask, yes_bid, no_bid, start_yes, start_no):
    ctx = live_context(
        books={
            "Y.POLYMARKET": _book(yes_ask, yes_bid),
            "N.POLYMARKET": _book(no_ask, no_bid),
        },
        infos={
            "Y.POLYMARKET": {"claim": "yes"},
            "N.POLYMARKET": {"claim": "no"},
        },
    )
    store = PairPriceStore(ctx.cache)
    store.initialize(ctx.pair_id, ("yes", "no"))
    store.capture_start(ctx.pair_id, {"yes": start_yes, "no": start_no})
    return ctx


def _with_period(ctx, period):
    instrument_ids = ctx.pair_registry.instrument_ids_for_pair(ctx.pair_id)
    ctx.pair_registry.register(ctx.pair_id, instrument_ids, game_id=7)
    ctx.sports_store = SimpleNamespace(
        get=lambda game_id: SimpleNamespace(period=period) if game_id == 7 else None,
    )
    return ctx


def test_pm_price_false_keeps_original_order_prob():
    ctx = _ctx()
    pm_yes, candidate = _mixed_candidate()
    ctx.scratch["candidates"] = [candidate]

    _run(VenueReplaceAction(pm_price=False).execute(ctx))

    candidate = ctx.scratch["candidates"][0]
    yes_leg, no_leg = candidate["legs"]
    assert yes_leg == pm_yes
    # pm_price=False:保持原 order 隐含概率 0.50(不用 PM ask 0.55),PM price=prob,
    # qty=share,cost=share×prob=60(与原 decimal 腿 cost 一致)。
    assert no_leg == {
        "instrument_id": "N.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "price": 0.50,
        "prob": 0.50,
        "role": "no",
        "claim": "no",
        "qty": 120.0,
        "share_if_wins": 120.0,
        "cost": 60.0,
    }
    assert candidate["rate"] == 0.1


def test_default_uses_pm_live_price():
    ctx = _ctx()
    pm_yes, candidate = _mixed_candidate()
    ctx.scratch["candidates"] = [candidate]

    _run(VenueReplaceAction().execute(ctx))  # 默认 pm_price=True

    candidate = ctx.scratch["candidates"][0]
    yes_leg, no_leg = candidate["legs"]
    assert yes_leg == pm_yes
    # 默认用 PM 实时 ask 0.55(不用原 order prob 0.50);qty=share=120 不变,
    # cost=share×prob=120×0.55=66。
    assert no_leg == {
        "instrument_id": "N.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "price": 0.55,
        "prob": 0.55,
        "role": "no",
        "claim": "no",
        "qty": 120.0,
        "share_if_wins": 120.0,
        "cost": 66.0,
    }
    assert candidate["rate"] == 0.1


def test_invalid_pm_price_param_raises():
    import pytest

    with pytest.raises(ValueError):
        VenueReplaceAction(pm_price="yes")


@pytest.mark.parametrize("value", [0, 1, "true"])
def test_invalid_pm_gate_param_raises(value):
    with pytest.raises(ValueError, match="pm_gate must be a boolean"):
        VenueReplaceAction(pm_gate=value)


@pytest.mark.parametrize(
    ("params", "expected_ids"),
    [
        ({"pm_gate": True}, ["Y.POLYMARKET"]),
        ({"pm_gate": False}, ["N.POLYMARKET"]),
        ({}, ["Y.POLYMARKET", "N.POLYMARKET"]),
    ],
)
def test_pm_gate_filters_candidates_before_replacement(params, expected_ids):
    ctx = _ctx()
    _, candidate = _mixed_candidate()
    ctx.scratch["candidates"] = [candidate]

    _run(VenueReplaceAction(**params).execute(ctx))

    [result] = ctx.scratch["candidates"]
    assert result["candidate_id"] == "mixed"
    assert result["rate"] == 0.1
    assert [leg["instrument_id"] for leg in result["legs"]] == expected_ids


@pytest.mark.parametrize(("pm_gate", "leg_index"), [(True, 1), (False, 0)])
def test_pm_gate_clears_legs_only_input_when_no_leg_matches(pm_gate, leg_index):
    ctx = _ctx()
    _, candidate = _mixed_candidate()
    ctx.scratch["legs"] = [candidate["legs"][leg_index]]

    _run(VenueReplaceAction(pm_gate=pm_gate).execute(ctx))

    assert ctx.scratch["legs"] == []


@pytest.mark.parametrize(("pm_gate", "expected_id"), [(True, "Y.POLYMARKET"), (False, "N.POLYMARKET")])
def test_pm_gate_updates_selected_candidate_and_legs_together(pm_gate, expected_id):
    ctx = _ctx()
    _, candidate = _mixed_candidate()
    ctx.scratch["selected_candidate"] = candidate
    ctx.scratch["legs"] = candidate["legs"]

    _run(VenueReplaceAction(pm_gate=pm_gate).execute(ctx))

    assert ctx.scratch["selected_candidate"]["legs"] == ctx.scratch["legs"]
    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == [expected_id]


def test_invalid_convert_param_raises():
    with pytest.raises(ValueError, match="convert must be a boolean"):
        VenueReplaceAction(convert="true")


@pytest.mark.parametrize("name", ["deviate_convert", "attitude"])
def test_invalid_dynamic_convert_param_raises(name):
    with pytest.raises(ValueError, match=f"{name} must be a boolean"):
        VenueReplaceAction(**{name: "true"})


@pytest.mark.parametrize("value", [0, 1, 0.3, "true", "invalid"])
def test_invalid_tier_ignore_param_raises(value):
    with pytest.raises(ValueError, match="tier_ignore must be a boolean"):
        VenueReplaceAction(tier_ignore=value)


@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "1"])
def test_invalid_set_exempt_param_raises(value):
    with pytest.raises(ValueError, match="set_exempt must be a positive integer"):
        VenueReplaceAction(set_exempt=value)


@pytest.mark.parametrize(
    "value",
    [True, -0.01, 1.01, float("nan"), float("inf"), "0.5"],
)
def test_invalid_random_convert_param_raises(value):
    with pytest.raises(ValueError, match=r"random_convert must be a finite number in \[0, 1\]"):
        VenueReplaceAction(random_convert=value)


def test_first_mayor_reverse_requires_boolean():
    with pytest.raises(ValueError, match="first_mayor_reverse must be a boolean"):
        VenueReplaceAction(first_mayor_reverse="true")


@pytest.mark.parametrize(
    ("state", "start", "expected"),
    [
        ("never", (0.4, 0.6), ["yes", "no"]),
        ("open", (0.4, 0.6), ["yes", "no"]),
        ("closed_position", (0.4, 0.6), ["no"]),
        ("closed_fill", (0.6, 0.4), ["yes"]),
        ("closed_fill", (0.5, 0.5), []),
        ("closed_fill", None, []),
    ],
)
def test_second_mayor_filters_buys_only_after_holding_and_flat(state, start, expected):
    ctx = _ctx(with_start=False)
    if start is not None:
        store = PairPriceStore(ctx.cache)
        store.initialize(ctx.pair_id, ("yes", "no"))
        store.capture_start(ctx.pair_id, dict(zip(("yes", "no"), start, strict=True)))
    position = SimpleNamespace(instrument_id="Y.ORBITEXCH")
    ctx.cache._positions = [position] if state == "open" else []
    ctx.cache.positions = lambda *, instrument_id: (
        [position] if state == "closed_position" and str(instrument_id) == position.instrument_id
        else ctx.cache.positions_open(instrument_id=instrument_id)
    )
    ctx.cache._order_history = [
        SimpleNamespace(instrument_id="Y.POLYMARKET", filled_qty=5.05 if state == "closed_fill" else 0),
    ]
    yes, mixed = _mixed_candidate()
    no = mixed["legs"][1]
    sell = {**yes, "side": "SELL"}
    ctx.scratch["candidates"] = [
        {"candidate_id": "yes", "legs": [yes]},
        {"candidate_id": "no", "legs": [no]},
        {"candidate_id": "sell", "legs": [sell]},
    ]

    _run(VenueReplaceAction(second_mayor=True).execute(ctx))

    assert [c["candidate_id"] for c in ctx.scratch["candidates"]] == [*expected, "sell"]


def test_second_mayor_filters_final_direction_and_prunes_selected_candidate():
    ctx = _ctx()  # NO 的 start_price 更高
    yes, _ = _mixed_candidate()
    no = {**yes, "instrument_id": "N.POLYMARKET", "claim": "no", "role": "no"}
    ctx.cache.positions = lambda **_: []
    ctx.cache._order_history = [
        SimpleNamespace(instrument_id="N.POLYMARKET", filled_qty=5.05),
    ]
    ctx.scratch.update(legs=[no], selected_candidate={"legs": [no]})

    _run(VenueReplaceAction(convert=True, second_mayor=True).execute(ctx))

    assert ctx.scratch["selected_candidate"] == {}
    assert ctx.scratch["legs"] == []


def test_second_mayor_requires_boolean():
    with pytest.raises(ValueError, match="second_mayor must be a boolean"):
        VenueReplaceAction(second_mayor="true")


@pytest.mark.parametrize(
    ("yes_ask", "no_ask", "start", "source", "expected"),
    [
        (0.75, 0.25, (0.4, 0.6), "yes", "yes"),
        (0.75, 0.25, (0.4, 0.6), "no", "yes"),
        (0.25, 0.75, (0.6, 0.4), "yes", "no"),
        (0.50, 0.50, (0.4, 0.6), "no", "yes"),
        (0.75, 0.25, (0.5, 0.5), "yes", "yes"),
        (0.40, 0.55, None, "no", "no"),
        (0.75, None, (0.6, 0.4), "yes", "yes"),
    ],
)
def test_first_mayor_reverse_compares_start_prices_and_trades_at_live_ask(
    yes_ask, no_ask, start, source, expected,
):
    if start is None:
        ctx = _ctx(with_start=False)
    else:
        ctx = _dynamic_ctx(
            yes_ask=yes_ask, no_ask=no_ask, yes_bid=None, no_bid=None,
            start_yes=start[0], start_no=start[1],
        )
    ctx.cache.positions = lambda **_: []
    yes, _ = _mixed_candidate()
    if source == "no":
        yes = {**yes, "instrument_id": "N.POLYMARKET", "claim": "no", "role": "no"}
    selected = {"legs": [yes]}
    ctx.scratch.update(legs=selected["legs"], selected_candidate=selected)

    _run(VenueReplaceAction(pm_price=False, first_mayor_reverse=True).execute(ctx))

    leg, = ctx.scratch["legs"]
    assert ctx.scratch["selected_candidate"]["legs"] == [leg]
    assert leg["claim"] == expected
    if expected != source:
        price = yes_ask if expected == "yes" else no_ask
        assert (leg["price"], leg["qty"], leg["cost"]) == (price, 80.0, 80.0 * price)


@pytest.mark.parametrize(
    ("has_position_record", "filled_qty", "expected"),
    [(True, 0.0, "no"), (False, 5.0, "no"), (False, 0.0, "yes")],
)
def test_first_mayor_reverse_uses_closed_positions_and_order_fills(
    has_position_record, filled_qty, expected,
):
    ctx = _ctx()
    ctx.cache.positions = lambda *, instrument_id: (
        [SimpleNamespace(quantity=0)] if has_position_record and str(instrument_id) == "Y.ORBITEXCH"
        else []
    )
    ctx.cache._order_history = [
        SimpleNamespace(instrument_id="Y.POLYMARKET", status="CANCELED", filled_qty=filled_qty),
    ]
    _, candidate = _mixed_candidate()
    candidate["legs"] = candidate["legs"][1:]
    ctx.scratch["candidates"] = [candidate]

    _run(VenueReplaceAction(first_mayor_reverse=True).execute(ctx))

    leg, = ctx.scratch["candidates"][0]["legs"]
    assert leg["claim"] == expected
    assert leg["venue"] == "POLYMARKET"


def test_first_mayor_reverse_runs_after_random_convert_and_respects_set_exempt():
    ctx = _with_period(_ctx(), "S2")
    yes, _ = _mixed_candidate()
    ctx.cache.positions = lambda **_: []
    ctx.scratch["legs"] = [yes]

    _run(VenueReplaceAction(first_mayor_reverse=True, random_convert=1).execute(ctx))
    assert ctx.scratch["legs"][0]["claim"] == "yes"

    _, candidate = _mixed_candidate()
    ctx.scratch["legs"] = candidate["legs"][1:]
    _run(VenueReplaceAction(first_mayor_reverse=True, set_exempt=2).execute(ctx))
    assert ctx.scratch["legs"][0]["claim"] == "no"


def test_random_convert_zero_keeps_existing_behavior(monkeypatch):
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]
    monkeypatch.setattr(
        "src.arbitrage.strategy.actions.venue_replace._RANDOM",
        SimpleNamespace(random=lambda: pytest.fail("random_convert=0 must not sample")),
    )

    _run(VenueReplaceAction(random_convert=0).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_random_convert_one_flips_final_leg_using_opposite_pm_live_price():
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(pm_price=False, random_convert=1).execute(ctx))

    assert ctx.scratch["legs"] == [{
        "instrument_id": "N.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "price": 0.55,
        "prob": 0.55,
        "role": "no",
        "claim": "no",
        "qty": 80.0,
        "share_if_wins": 80.0,
        "cost": 44.0,
    }]


@pytest.mark.parametrize(
    ("sample", "expected_instrument"),
    [(0.24, "N.POLYMARKET"), (0.25, "Y.POLYMARKET")],
)
def test_random_convert_uses_strict_probability_boundary(
    monkeypatch,
    sample,
    expected_instrument,
):
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]
    monkeypatch.setattr(
        "src.arbitrage.strategy.actions.venue_replace._RANDOM",
        SimpleNamespace(random=lambda: sample),
    )

    _run(VenueReplaceAction(random_convert=0.25).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == expected_instrument


def test_convert_hit_is_exempt_from_random_convert(monkeypatch):
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]
    monkeypatch.setattr(
        "src.arbitrage.strategy.actions.venue_replace._RANDOM",
        SimpleNamespace(random=lambda: pytest.fail("convert hit must not sample")),
    )

    _run(VenueReplaceAction(convert=True, random_convert=1).execute(ctx))

    leg = ctx.scratch["legs"][0]
    assert leg["instrument_id"] == "N.POLYMARKET"
    assert leg["price"] == 0.55
    assert leg["prob"] == 0.55
    assert leg["qty"] == 80.0
    assert leg["cost"] == 44.0


def test_set_exempt_disables_random_convert(monkeypatch):
    ctx = _with_period(_ctx(), "S2")
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]
    monkeypatch.setattr(
        "src.arbitrage.strategy.actions.venue_replace._RANDOM",
        SimpleNamespace(random=lambda: pytest.fail("set_exempt hit must not sample")),
    )

    _run(VenueReplaceAction(random_convert=1, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_tier_ignore_precedes_set_exempt_and_blocks_lower_tier():
    ctx = _with_period(_ctx(), "S2")
    ctx.cache.instrument("Y.ORBITEXCH").competition_name = "WTA Beijing"
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(tier_ignore=True, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_set_exempt_disables_convert_for_native_pm_leg():
    ctx = _with_period(_ctx(), "S2")
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_set_exempt_disables_attitude():
    ctx = _with_period(_dynamic_ctx(
        yes_ask=0.41,
        no_ask=0.59,
        yes_bid=0.40,
        no_bid=0.58,
        start_yes=0.40,
        start_no=0.60,
    ), "S2")
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(attitude=True, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_set_exempt_disables_deviate_convert():
    ctx = _with_period(_dynamic_ctx(
        yes_ask=0.49,
        no_ask=0.51,
        yes_bid=0.48,
        no_bid=0.50,
        start_yes=0.40,
        start_no=0.60,
    ), "s2")
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(deviate_convert=True, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


@pytest.mark.parametrize("period", ["S1", "Q2", "", None])
def test_set_exempt_does_not_apply_without_matching_explicit_set(period):
    ctx = _with_period(_ctx(), period)
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True, set_exempt=2).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"


@pytest.mark.parametrize(
    "competition",
    [
        "ATP Challenger Porto 2",
        "WTA 125K Bari",
        "WTA Beijing",
        "UTR Pro Tennis Series",
        "ITF M25 Monastir",
    ],
)
def test_tier_ignore_blocks_lower_tier_from_oe_raw_competition(competition):
    ctx = _ctx()
    ctx.cache.instrument("Y.ORBITEXCH").competition_name = competition
    ctx.cache.instrument("Y.ORBITEXCH").info["competition"] = "Tennis"
    _, candidate = _mixed_candidate()
    ctx.scratch["legs"] = list(candidate["legs"])
    ctx.scratch["candidates"] = [candidate]
    ctx.scratch["selected_candidate"] = candidate

    _run(VenueReplaceAction(tier_ignore=True, convert=True).execute(ctx))

    assert ctx.scratch["legs"] == []
    assert ctx.scratch["candidates"] == []
    assert ctx.scratch["selected_candidate"] == {}


@pytest.mark.parametrize("tier_ignore", [None, False])
def test_tier_ignore_disabled_keeps_existing_behavior(tier_ignore):
    ctx = _ctx()
    ctx.cache.instrument("Y.ORBITEXCH").competition_name = "WTA Beijing"
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(tier_ignore=tier_ignore).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"


def test_tier_ignore_does_not_use_grouped_info_competition():
    ctx = _ctx()
    ctx.cache.instrument("Y.ORBITEXCH").info["competition"] = "WTA 125K Bari"
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(tier_ignore=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"


def test_tier_ignore_non_lower_tier_keeps_existing_behavior():
    ctx = _ctx()
    ctx.cache.instrument("Y.ORBITEXCH").competition_name = "ATP Masters 1000 Shanghai"
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(tier_ignore=True, convert=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"


def test_missing_start_price_allows_default_replacement():
    ctx = _ctx(with_start=False)
    _, candidate = _mixed_candidate()
    ctx.scratch["candidates"] = [candidate]

    _run(VenueReplaceAction().execute(ctx))

    assert [leg["instrument_id"] for leg in ctx.scratch["candidates"][0]["legs"]] == [
        "Y.POLYMARKET",
        "N.POLYMARKET",
    ]


def test_dynamic_convert_uses_source_outcome_start_without_requiring_complete_pair_start():
    ctx = live_context(
        books={
            "Y.POLYMARKET": _book(0.40, 0.40),
            "N.POLYMARKET": _book(0.60, 0.59),
            "Y.ORBITEXCH": _book(0.35),
        },
        infos={
            "Y.POLYMARKET": {"claim": "yes"},
            "N.POLYMARKET": {"claim": "no"},
            "Y.ORBITEXCH": {"claim": "yes"},
        },
    )
    store = PairPriceStore(ctx.cache)
    # 模拟旧 Cache 中仅当前 outcome 有 start；动态判断不再要求 pair 两侧都存在。
    store.initialize(ctx.pair_id, ("yes",))
    store.capture_start(ctx.pair_id, {"yes": 0.40})
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(attitude=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"


@pytest.mark.parametrize("params", [{"attitude": True}, {"deviate_convert": True}])
def test_missing_start_price_skips_dynamic_rule_and_keeps_default_replacement(params):
    ctx = _ctx(with_start=False)
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(**params).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"


def test_convert_still_takes_priority_when_start_price_is_missing():
    ctx = _ctx(with_start=False)
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True, attitude=True, deviate_convert=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == 0.55


def test_convert_target_pm_leg_uses_opposite_pm_live_price():
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True).execute(ctx))

    assert ctx.scratch["legs"] == [{
        "instrument_id": "N.POLYMARKET",
        "venue": "POLYMARKET",
        "side": "BUY",
        "price": 0.55,
        "prob": 0.55,
        "role": "no",
        "claim": "no",
        "qty": 80.0,
        "share_if_wins": 80.0,
        "cost": 44.0,
    }]


def test_convert_target_pm_leg_ignores_pm_price_false_and_uses_opposite_live_price():
    ctx = _ctx()
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(pm_price=False, convert=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == 0.55
    assert ctx.scratch["legs"][0]["prob"] == 0.55
    assert ctx.scratch["legs"][0]["qty"] == 80.0
    assert ctx.scratch["legs"][0]["cost"] == 44.0


def test_convert_takes_priority_over_dynamic_commission_gate():
    ctx = _dynamic_ctx(
        yes_ask=0.40,
        no_ask=0.65,
        yes_bid=0.39,
        no_bid=0.64,
        start_yes=0.40,
        start_no=0.60,
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True, attitude=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == 0.65


@pytest.mark.parametrize(
    ("yes_ask", "no_ask"),
    [(0.40, 0.58), (0.44, 0.58)],
)
def test_attitude_converts_on_bid_at_or_below_start_with_clean_commission_boundaries(
    yes_ask,
    no_ask,
):
    ctx = _dynamic_ctx(
        yes_ask=yes_ask,
        no_ask=no_ask,
        yes_bid=0.40,
        no_bid=0.57,
        start_yes=0.40,
        start_no=0.60,
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(attitude=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == no_ask


@pytest.mark.parametrize("yes_bid", [0.48, 0.52])
def test_deviate_convert_includes_1_2_and_1_3_boundaries(yes_bid):
    ctx = _dynamic_ctx(
        yes_ask=yes_bid + 0.01,
        no_ask=0.99 - yes_bid,
        yes_bid=yes_bid,
        no_bid=0.98 - yes_bid,
        start_yes=0.40,
        start_no=0.60,
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(deviate_convert=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == pytest.approx(0.99 - yes_bid)


def test_dynamic_convert_does_not_trigger_outside_ranges():
    ctx = _dynamic_ctx(
        yes_ask=0.48,
        no_ask=0.52,
        yes_bid=0.47,
        no_bid=0.51,
        start_yes=0.40,
        start_no=0.60,
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(attitude=True, deviate_convert=True).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_dynamic_convert_requires_clean_pm_ask_commission():
    ctx = _dynamic_ctx(
        yes_ask=0.40,
        no_ask=0.65,
        yes_bid=0.39,
        no_bid=0.64,
        start_yes=0.40,
        start_no=0.60,
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(attitude=True).execute(ctx))

    assert ctx.scratch["legs"] == [pm_yes]


def test_dynamic_convert_can_flip_external_leg_when_convert_does_not_apply():
    ctx = _dynamic_ctx(
        yes_ask=0.41,
        no_ask=0.59,
        yes_bid=0.40,
        no_bid=0.58,
        start_yes=0.40,
        start_no=0.60,
    )
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(convert=True, attitude=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "N.POLYMARKET"
    assert ctx.scratch["legs"][0]["price"] == 0.59


def test_convert_does_not_flip_external_leg_before_replacement():
    ctx = _ctx()
    ctx.scratch["legs"] = [{
        "instrument_id": "Y.ORBITEXCH",
        "venue": "ORBITEXCH",
        "role": "yes",
        "prob": 0.35,
        "share_if_wins": 75.0,
    }]

    _run(VenueReplaceAction(convert=True).execute(ctx))

    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"
    assert ctx.scratch["legs"][0]["claim"] == "yes"


def test_convert_target_pm_leg_without_opposite_quote_is_dropped():
    ctx = live_context(
        books={"Y.POLYMARKET": _book(0.40)},
        infos={"Y.POLYMARKET": {"claim": "yes"}},
    )
    pm_yes, _ = _mixed_candidate()
    ctx.scratch["legs"] = [pm_yes]

    _run(VenueReplaceAction(convert=True).execute(ctx))

    assert ctx.scratch["legs"] == []


def test_legs_only_replaces_every_external_leg():
    ctx = _ctx()
    ctx.scratch["legs"] = [
        {
            "instrument_id": "Y.ORBITEXCH",
            "venue": "ORBITEXCH",
            "role": "yes",
            "share_if_wins": 75.0,
        },
        {
            "instrument_id": "N.SHARPEXCH",
            "venue": "SHARPEXCH",
            "role": "no",
            "share_if_wins": 90.0,
        },
    ]

    _run(VenueReplaceAction().execute(ctx))

    assert [leg["instrument_id"] for leg in ctx.scratch["legs"]] == [
        "Y.POLYMARKET",
        "N.POLYMARKET",
    ]
    assert [leg["share_if_wins"] for leg in ctx.scratch["legs"]] == [75.0, 90.0]
    assert [leg["qty"] for leg in ctx.scratch["legs"]] == [75.0, 90.0]


def test_candidate_without_corresponding_pm_quote_is_dropped():
    ctx = live_context(
        books={"Y.POLYMARKET": _book(0.40), "N.SHARPEXCH": _book(0.50)},
        infos={
            "Y.POLYMARKET": {"claim": "yes"},
            "N.SHARPEXCH": {"claim": "no"},
        },
    )
    ctx.scratch["candidates"] = [
        {
            "candidate_id": "missing-pm-no",
            "legs": [
                {
                    "instrument_id": "N.SHARPEXCH",
                    "venue": "SHARPEXCH",
                    "role": "no",
                    "share_if_wins": 100.0,
                },
            ],
        },
    ]

    _run(VenueReplaceAction().execute(ctx))

    assert ctx.scratch["candidates"] == []


def test_selected_candidate_and_legs_are_updated_together():
    ctx = _ctx()
    selected = {
        "candidate_id": "selected",
        "legs": [
            {
                "instrument_id": "Y.ORBITEXCH",
                "venue": "ORBITEXCH",
                "role": "yes",
                "share_if_wins": 50.0,
            },
        ],
    }
    ctx.scratch["selected_candidate"] = selected
    ctx.scratch["legs"] = selected["legs"]

    _run(VenueReplaceAction().execute(ctx))

    assert ctx.scratch["selected_candidate"]["legs"] == ctx.scratch["legs"]
    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"
    assert ctx.scratch["legs"][0]["share_if_wins"] == 50.0


@pytest.mark.parametrize("pm_gate", [False, True])
def test_cancel_plan_is_not_rewritten(pm_gate):
    ctx = _ctx()
    original = [{"instrument_id": "N.SHARPEXCH", "venue": "SHARPEXCH", "role": "no"}]
    ctx.scratch["legs"] = original
    ctx.scratch["cancel_pair_orders"] = True

    _run(VenueReplaceAction(pm_gate=pm_gate).execute(ctx))

    assert ctx.scratch["legs"] is original


def test_share_limit_after_replace_reads_pm_position_limit():
    class _Portfolio:
        def __init__(self):
            self.calls = []

        def outcome_shares_for_venue(self, pair_id, venue, account_id):
            self.calls.append((pair_id, venue, account_id))
            return {"yes": 80.0}

    ctx = _ctx()
    portfolio = _Portfolio()
    ctx.portfolio = portfolio
    ctx.scratch["legs"] = [
        {
            "instrument_id": "Y.ORBITEXCH",
            "venue": "ORBITEXCH",
            "role": "yes",
            "share_if_wins": 50.0,
        },
    ]

    _run(VenueReplaceAction().execute(ctx))
    _run(ShareLimitModification(max_leg_share=100.0).execute(ctx))

    # 替换后 venue 变 PM,share_limit 必须按 PM 持仓查额度(不再按原 ORBITEXCH)。
    assert portfolio.calls == [("p", "polymarket", None)]
    assert ctx.scratch["legs"][0]["instrument_id"] == "Y.POLYMARKET"
    assert ctx.scratch["legs"][0]["share_if_wins"] == 20.0
