"""StrategyRegistry —— scope 优先级 + 挂载存在锁定(Q21-a)。

对应用例:strategy-4.framework.reg.{1-4}
"""

import pytest

from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.strategy import registry as registry_module
from src.arbitrage.strategy.bool_expr import AndExpr
from src.arbitrage.strategy.condition import Condition
from src.arbitrage.strategy.registry import BindingDecision
from src.arbitrage.strategy.registry import Strategy
from src.arbitrage.strategy.registry import StrategyRegistry


def _stub_strategy(scope_key: str) -> Strategy:
    """空叶子条件树占位(测的是 registry 查找,不是 evaluate)。"""
    leaf = Condition(self_hits=AndExpr())
    return Strategy(scope_key=scope_key, arbitrage_tree=leaf, compensation_tree=leaf)


def test_pm_competition_binding_priority():
    registry = StrategyRegistry()
    for scope, bind in [
        ("Tennis", registry.register_sport),
        ("Tennis", registry.register_competition),
        ("atp", registry.register_competition_pm),
        ("wta", registry.register_competition_pm),
        ("specific", registry.register_pair),
    ]:
        bind(scope, _stub_strategy(scope))
    assert registry.get_for("specific", "Tennis", "Tennis", competition_pm="atp").scope_key == "specific"
    assert registry.get_for("other", "Tennis", "Tennis", competition_pm="atp").scope_key == "atp"
    assert registry.get_for("other", "Tennis", "Tennis", competition_pm="wta").scope_key == "wta"
    assert registry.get_for("other", "Tennis", "Tennis").scope_key == "Tennis"


def test_pm_competition_decisions_are_independent(monkeypatch):
    registry = StrategyRegistry()
    observed = []
    monkeypatch.setitem(registry_module._DECISIONS, "pm_test", BindingDecision(
        lambda params, ids: {},
        lambda result, active, data, params: (observed.append(active) or active, data),
    ))
    for category in ("atp", "wta"):
        strategy = _stub_strategy(f"competition_PM:{category}")
        strategy.metadata["id"] = category
        registry.add_definition(strategy)
        registry.register_competition_pm(category, strategy)
        registry.configure_decision(f"competition_PM:{category}", category, {"type": "pm_test"})
    result = MatchOutcome(1, "home", "FLASHSCORE", 1, (("p", "Tennis", "Tennis"),))
    registry.apply_result(result, pytest.fail, competitions_pm=["atp", "atp"])
    assert observed == ["atp"]
    assert registry.decision_scope("p", "Tennis", "Tennis", competition_pm="wta") == "competition_PM:wta"


# ── reg.1: 只挂 sport,该 sport 下任意 pair 都返该策略 ───────────
def test_only_sport_mounted_returns_sport_strategy_for_any_pair():
    r = StrategyRegistry()
    sport_s = _stub_strategy("sport:Soccer")
    r.register_sport("Soccer", sport_s)
    assert r.get_for("any_pair", "any_comp", "Soccer") is sport_s
    assert r.get_for("other_pair", "other_comp", "Soccer") is sport_s
    # 不同 sport → None
    assert r.get_for("pair", "comp", "Tennis") is None


# ── reg.2: 挂 sport + comp,comp 内取 comp 策略,comp 外取 sport 策略 ──
def test_sport_and_competition_mounted_comp_wins_in_scope():
    r = StrategyRegistry()
    sport_s = _stub_strategy("sport:Soccer")
    comp_s = _stub_strategy("comp:EPL")
    r.register_sport("Soccer", sport_s)
    r.register_competition("EPL", comp_s)
    # EPL 内任意 pair → comp 策略
    assert r.get_for("epl_pair_1", "EPL", "Soccer") is comp_s
    # 同 sport 但不同 comp → sport 策略
    assert r.get_for("laliga_pair", "LaLiga", "Soccer") is sport_s


# ── reg.3: 三层都挂,挂载存在锁定不降级(Q21-a 核心)─────────────
def test_pair_mount_locks_scope_even_if_no_hit_downstream():
    """关键不变量:具体比赛挂了 → 返该 pair 策略,**即使** comp/sport 也挂了。
    "挂了就锁定本 scope" — 不降级测试见 evaluator slice(查 registry 返同一个就够)。"""
    r = StrategyRegistry()
    r.register_sport("Soccer", _stub_strategy("sport:Soccer"))
    r.register_competition("EPL", _stub_strategy("comp:EPL"))
    pair_s = _stub_strategy("pair:match_X")
    r.register_pair("match_X", pair_s)
    # 优先级 pair > comp > sport
    assert r.get_for("match_X", "EPL", "Soccer") is pair_s
    # 同 EPL 不同 pair → comp 策略(pair 挂的不影响别的 pair)
    assert r.get_for("match_Y", "EPL", "Soccer").scope_key == "comp:EPL"


# ── reg.4: 都没挂 → None(evaluator 端 no-op)──────────────────
def test_nothing_mounted_returns_none():
    r = StrategyRegistry()
    assert r.get_for("any_pair", "any_comp", "any_sport") is None


# ── 边界:任意层 None 参数都安全 ─────────────────────────────────
def test_none_arguments_safe():
    r = StrategyRegistry()
    r.register_sport("Soccer", _stub_strategy("s"))
    # pair_id / competition 给 None 不查它们;sport 命中
    assert r.get_for(None, None, "Soccer").scope_key == "s"
    # 全 None → None
    assert r.get_for(None, None, None) is None


# ── unregister 清除该 scope 挂载 ──────────────────────────────────
def test_unregister_removes_mount():
    r = StrategyRegistry()
    sport_s = _stub_strategy("sport:Soccer")
    pair_s = _stub_strategy("pair:match_X")
    r.register_sport("Soccer", sport_s)
    r.register_pair("match_X", pair_s)
    r.unregister_pair("match_X")
    # pair 挂载没了 → 降到 sport
    assert r.get_for("match_X", "EPL", "Soccer") is sport_s
    r.unregister_sport("Soccer")
    assert r.get_for("match_X", "EPL", "Soccer") is None


def test_snapshot_is_shared_until_active_selection_changes(monkeypatch):
    registry = StrategyRegistry()
    scope = "sport:Tennis"
    first = _stub_strategy(scope)
    second = _stub_strategy(scope)
    first.metadata["id"] = "first"
    second.metadata["id"] = "second"
    registry.add_definition(first)
    registry.add_definition(second)
    registry.register_sport("Tennis", first)
    decisions = []

    def decide(result, active, data, params):
        count = data["count"] + 1
        decisions.append(count)
        return ("second" if count == 2 else active), {"count": count}

    monkeypatch.setitem(
        registry_module._DECISIONS,
        "snapshot_test",
        BindingDecision(lambda params, ids: {"count": 0}, decide),
    )
    empty = registry.selection_snapshot()
    registry.configure_decision(scope, "first", {"type": "snapshot_test"})
    original = registry.selection_snapshot()
    assert empty == {}
    assert original == {scope: "first"}
    assert registry.selection_snapshot() is original
    with pytest.raises(TypeError):
        original[scope] = "second"

    errors = []
    registry.apply_result(MatchOutcome(1, "home", "FLASHSCORE", 1, (("p", "ATP", "Tennis"),)), errors.append)
    assert registry.selection_snapshot() is original

    registry.apply_result(MatchOutcome(2, "home", "FLASHSCORE", 2, (("q", "ATP", "Tennis"),)), errors.append)
    assert registry._selection_snapshot == {scope: "second"}
    updated = registry.selection_snapshot()
    assert updated == {scope: "second"}
    assert registry.get_for("p", "ATP", "Tennis", snapshot=original) is first
    assert registry.get_for("p", "ATP", "Tennis", snapshot=updated) is second
    assert decisions == [1, 2]
    assert not errors
    registry.unregister_sport("Tennis")
    assert registry.selection_snapshot() == {}
    assert updated == {scope: "second"}


def test_parallel_candidates_are_validated_and_use_the_winning_binding(monkeypatch):
    registry = StrategyRegistry()
    scope = "sport:Tennis"
    strategies = {}
    for sid in ("a", "b", "c"):
        strategy = _stub_strategy(scope)
        strategy.metadata["id"] = sid
        strategies[sid] = strategy
        registry.add_definition(strategy)
    registry.register_sport("Tennis", strategies["a"])
    registry.register_competition_pm("atp", strategies["c"])
    monkeypatch.setitem(registry_module._DECISIONS, "candidates", BindingDecision(
        lambda params, ids: {},
        lambda result, active, data, params: ("c", data),
    ))
    for params in ({}, {"strategy_ids": ["b"]}, {"strategy_ids": ["a", "unknown"]}):
        with pytest.raises(ValueError, match="strategy_ids"):
            registry.configure_decision(
                scope, "a", {"type": "candidates", "params": params}, require_candidates=True,
            )
    registry.configure_decision(
        scope, "a", {"type": "candidates", "params": {"strategy_ids": ["a", "b"]}},
        require_candidates=True,
    )
    assert registry.paper_candidates("p", "ATP", "Tennis", competition_pm="atp") == (strategies["c"],)
    assert registry.paper_candidates("p", "ATP", "Tennis") == (strategies["a"], strategies["b"])
    errors = []
    registry.apply_result(MatchOutcome(1, "home", "FLASHSCORE", 1, (("p", "ATP", "Tennis"),)), errors.append)
    assert errors and "outside binding candidates" in errors[0]
    assert registry.get_for("p", "ATP", "Tennis") is strategies["a"]


@pytest.mark.parametrize("kind", [
    "player_recent_revert", "first_frame_market_profit", "first_frame_signal_profit",
])
def test_match_decision_trains_only_after_settlement_and_leaves_binding_default(kind):
    from decimal import Decimal
    from types import SimpleNamespace

    from src.arbitrage.strategy import match_decisions

    registry = StrategyRegistry()
    scope = "sport:Tennis"
    for sid in ("default", "alternative"):
        strategy = _stub_strategy(scope)
        strategy.metadata["id"] = sid
        registry.add_definition(strategy)
        if sid == "default":
            registry.register_sport("Tennis", strategy)
    spec = {"type": kind, "params": {"strategy_ids": ["default", "alternative"]}}
    with pytest.raises(ValueError, match="pacify"):
        registry.configure_decision(scope, "default", spec)
    registry.configure_decision(scope, "default", spec, pacify=True)

    first = "Tennis|A|B"
    next_pair = "Tennis|C|A"
    market = match_decisions.market_features("main_first_two", {}, {}, "")
    signals = {"default": match_decisions.EMPTY_SIGNAL, "alternative": (1., 0., 0., 0., 0., 0., 0.)}
    assert registry.select_match(scope, 1, first, market, signals)[0] == "default"
    assert registry.select_match(scope, 2, next_pair, market, signals)[0] == "default"

    profit = "-2" if kind == match_decisions.PLAYER else "2"
    stats = {
        "default": SimpleNamespace(match_profit=Decimal(0)),
        "alternative": SimpleNamespace(match_profit=Decimal(profit)),
    }
    result = MatchOutcome(1, "home", "FLASHSCORE", 1, ((first, "ATP", "Tennis"),))
    assert registry.apply_result(result, pytest.fail, paper_snapshot={scope: stats}) == ()
    assert registry.select_match(scope, 3, next_pair, market, signals)[0] == "alternative"
    assert registry.selection_snapshot()[scope] == "default"
    if kind == match_decisions.PLAYER:
        assert registry.select_match(scope, 4, "Tennis|C|D")[0] == "default"
