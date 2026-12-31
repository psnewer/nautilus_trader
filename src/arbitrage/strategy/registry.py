"""
Strategy / StrategyRegistry —— 按 scope 索引 + 挂载存在锁定(Q21-a)。

scope 优先级:**具体比赛(pair_id)> competition_PM > competition > sport**。
查找规则:**挂载存在就锁定本 scope**(即使本轮没命中也不下放到更低优先级 scope)—— 运营在
该 scope 挂 = 承诺该 scope 全权负责该 pair_id;留 None 即明示"该层无意见"。

每 scope **单策略**(Q21 收回"同 scope 并行多策略"):dict[scope] → 1 个 Strategy。
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from types import MappingProxyType

from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.strategy import enjure
from src.arbitrage.strategy import itf_enjure
from src.arbitrage.strategy import match_decisions
from src.arbitrage.strategy.condition import Condition


@dataclass
class Strategy:
    """策略 = 行情套利/补救树 + 可选订单成交终态树。"""

    scope_key: str                                  # "pair_id:X" / "comp:EPL" / "sport:Soccer";编码见 ScopeKey 约定
    arbitrage_tree: Condition
    compensation_tree: Condition
    order_filled_tree: Condition | None = None
    metadata: dict = field(default_factory=dict)    # 可选:策略名、描述、参数


@dataclass(frozen=True, slots=True)
class StageRouting:
    """阶段默认策略及归类规则，返回 None 表示跳过该绑定。"""

    defaults: Mapping[str, str]
    normalize: Callable[[str | None], str | None]


@dataclass(frozen=True, slots=True)
class BindingDecision:
    """初始化并校验配置，随后按场更新该绑定的选择和数据。"""

    initialize: Callable[[dict, frozenset[str]], dict]
    decide: Callable[[MatchOutcome, str, dict, dict], tuple[str, dict]]
    decide_with_paper: Callable[[MatchOutcome, str, dict, dict, Mapping], tuple[str, dict]] | None = None
    match_kind: str | None = None
    stage_routing: StageRouting | None = None
    inherits_arbitrage_share: bool = False


_DECISIONS: dict[str, BindingDecision] = {}


def register_binding_decision(name: str, decision: BindingDecision) -> None:
    if not name or name in _DECISIONS:
        raise ValueError(f"invalid or duplicate binding decision: {name!r}")
    _DECISIONS[name] = decision


def _initialize_enjure_net_wins(params: dict, _strategy_ids: frozenset[str]) -> dict:
    if set(params) != {"strategy_ids"} or len(params["strategy_ids"]) < 2:
        raise ValueError("default decision requires at least two decision.params.strategy_ids")
    return {}


def _keep_current(_result, current, data, _params):
    return current, data


def _decide_enjure_net_wins(_result, current, data, params, stats):
    """只按本 binding 当前轮次选择，利润并列时沿用候选配置顺序。"""
    if current not in stats:
        return current, data
    alternatives = [sid for sid in params["strategy_ids"] if sid != current and sid in stats]
    if not alternatives:
        return current, data

    def profit(sid):
        return stats[sid].since_switch_profit

    def net_wins(sid):
        return stats[sid].since_switch_wins - stats[sid].since_switch_losses

    lowest = min(alternatives, key=profit)
    if net_wins(current) >= 3:
        return lowest, {"rule": "net_wins"}
    if profit(current) > 0 and profit(lowest) < 0:
        return lowest, {"rule": "positive_profit"}
    losing = [sid for sid in alternatives if net_wins(sid) <= -3]
    return (
        (min(losing, key=profit), {"rule": "alternative_net_losses"})
        if losing else (current, {"rule": "hold"})
    )


_DEFAULT_DECISION = BindingDecision(_initialize_enjure_net_wins, _keep_current, _decide_enjure_net_wins)
register_binding_decision(
    "enjure", BindingDecision(
        enjure.initialize, _keep_current, enjure.decide,
        stage_routing=StageRouting(enjure.DEFAULTS, enjure.normalize_stage),
        inherits_arbitrage_share=True,
    ),
)
register_binding_decision(
    "itf_enjure", BindingDecision(
        itf_enjure.initialize, _keep_current, itf_enjure.decide,
        stage_routing=StageRouting(itf_enjure.DEFAULTS, itf_enjure.normalize_stage),
        inherits_arbitrage_share=True,
    ),
)


def _initialize_rolling_profit(params: dict, _strategy_ids: frozenset[str]) -> dict:
    allowed = {"strategy_ids", "window", "prior_matches", "min_advantage"}
    if set(params) - allowed or len(params.get("strategy_ids", ())) < 2:
        raise ValueError("rolling_profit requires at least two candidate strategies and known parameters")
    for name, default, minimum in (("window", 40, 1), ("prior_matches", 20, 0)):
        value = params.get(name, default)
        if type(value) is not int or value < minimum:
            raise ValueError(f"{name} must be an integer >= {minimum}")
    advantage = params.get("min_advantage", 0.10)
    if type(advantage) not in (int, float):
        raise ValueError("min_advantage must be a non-negative finite number")
    threshold = Decimal(str(advantage))
    if not threshold.is_finite() or threshold < 0:
        raise ValueError("min_advantage must be a non-negative finite number")
    return {"window": []}


def _decide_rolling_profit(_result, current, data, params, stats):
    """按同一批已结算比赛的候选费后净利润决定是否换策。"""
    ids = params["strategy_ids"]
    profits = {sid: getattr(stats.get(sid), "match_profit", None) for sid in ids}
    if any(profit is None for profit in profits.values()):
        return current, {**data, "rule": "rolling_incomplete"}
    length = params.get("window", 40)
    window = [*data["window"], profits][-length:]
    data = {"window": window, "rule": "rolling_warmup"}
    if len(window) < length:
        return current, data
    totals = {sid: sum(match[sid] for match in window) for sid in ids}
    best = max(ids, key=totals.__getitem__)
    threshold = Decimal(str(params.get("min_advantage", 0.10)))
    required = threshold * (length + params.get("prior_matches", 20))
    if totals[best] - totals[current] > required:
        return best, {**data, "rule": "rolling_profit"}
    return current, {**data, "rule": "rolling_hold"}


register_binding_decision(
    "rolling_profit",
    BindingDecision(_initialize_rolling_profit, _keep_current, _decide_rolling_profit),
)

for _kind in (match_decisions.PLAYER, match_decisions.MARKET, match_decisions.SIGNAL):
    register_binding_decision(
        _kind, BindingDecision(match_decisions.initialize, _keep_current, match_kind=_kind),
    )


@dataclass(slots=True)
class _DecisionState:
    function: BindingDecision
    params: dict
    strategy_id: str
    data: dict
    candidates: tuple[str, ...] | None
    pacify: bool = False
    match: match_decisions.MatchDecisionState | None = None


class StrategyRegistry:
    """按比赛、PM 原始赛事、归一化赛事和运动项目索引绑定。"""

    def __init__(self) -> None:
        self._by_pair: dict[str, Strategy] = {}
        self._by_competition: dict[str, Strategy] = {}
        self._by_competition_pm: dict[str, Strategy] = {}
        self._pm_scopes: dict[str, str] = {}
        self._by_sport: dict[str, Strategy] = {}
        self._catalog: dict[str, Strategy] = {}
        self._decisions: dict[str, _DecisionState] = {}
        self._stage_bindings: dict[str, StageRouting] = {}
        self._switch_strategies: dict[str, Strategy] = {}
        self._selection_snapshot: Mapping[str, str] = MappingProxyType({})

    # ── 挂载 ────────────────────────────────────────────────────────
    def register_pair(self, pair_id: str, strategy: Strategy) -> None:
        self._by_pair[pair_id] = strategy

    def register_competition(self, competition: str, strategy: Strategy) -> None:
        self._by_competition[competition] = strategy

    def register_competition_pm(self, competition: str, strategy: Strategy) -> None:
        members = tuple(member.strip() for member in competition.split(","))
        if not all(members) or len(set(members)) != len(members):
            raise ValueError(f"invalid competition_PM categories: '{competition}'")
        scope = f"competition_PM:{','.join(sorted(members))}"
        for member in members:
            existing = self._pm_scopes.get(member)
            if existing is not None and existing != scope:
                raise ValueError(f"competition_PM category '{member}' already belongs to '{existing}'")
        for member in members:
            self._by_competition_pm[member] = strategy
            self._pm_scopes[member] = scope

    @property
    def has_competition_pm_bindings(self) -> bool:
        return bool(self._by_competition_pm)

    def register_sport(self, sport: str, strategy: Strategy) -> None:
        self._by_sport[sport] = strategy

    def unregister_pair(self, pair_id: str) -> None:
        self._by_pair.pop(pair_id, None)
        self._unregister_decision(f"pair:{pair_id}")

    def unregister_competition(self, competition: str) -> None:
        self._by_competition.pop(competition, None)
        self._unregister_decision(f"competition:{competition}")

    def unregister_sport(self, sport: str) -> None:
        self._by_sport.pop(sport, None)
        self._unregister_decision(f"sport:{sport}")

    def _unregister_decision(self, scope: str) -> None:
        self._switch_strategies.pop(scope, None)
        routing = self._stage_bindings.pop(scope, None)
        if routing is not None:
            for stage in routing.defaults:
                key = f"{scope}::{stage}"
                self._decisions.pop(key, None)
                self._switch_strategies.pop(key, None)
            self._refresh_selection_snapshot()
        if self._decisions.pop(scope, None) is not None:
            self._refresh_selection_snapshot()

    def definitions(self) -> dict[str, Strategy]:
        """返回启动器要装配的策略定义。"""
        return self._catalog.copy()

    def add_definition(self, strategy: Strategy) -> None:
        self._catalog[strategy.metadata["id"]] = strategy

    def configure_decision(
        self, scope: str, initial_strategy_id: str, spec: dict, *,
        switch_strategy: str | None = None, pacify: bool = False,
        require_candidates: bool = False,
        arbitrage_share: float | None = None,
    ) -> None:
        if not isinstance(spec, dict) or set(spec) - {"type", "params"}:
            raise ValueError("decision must contain type and optional params")
        params = spec.get("params", {})
        function = _DEFAULT_DECISION
        if "type" in spec:
            name = spec["type"]
            if not isinstance(name, str) or name not in _DECISIONS:
                raise ValueError(f"unknown binding decision: {name!r}")
            function = _DECISIONS[name]
        if not isinstance(params, dict):
            raise ValueError("decision params must be a dictionary")
        candidates = params.get("strategy_ids")
        if ("strategy_ids" in params or require_candidates) and (
            not isinstance(candidates, list)
            or any(not isinstance(sid, str) or sid not in self._catalog for sid in candidates)
            or initial_strategy_id not in candidates
            or len(set(candidates)) != len(candidates)
        ):
            raise ValueError("decision.params.strategy_ids must list unique known IDs including strategy_id")
        if not isinstance(pacify, bool):
            raise ValueError("pacify must be a boolean")
        if pacify and switch_strategy is not None:
            raise ValueError("pacify=true cannot be combined with switch_strategy")
        if switch_strategy is not None and (
            not isinstance(switch_strategy, str) or switch_strategy not in self._catalog
        ):
            raise ValueError(f"unknown switch_strategy: {switch_strategy!r}")
        if function.inherits_arbitrage_share:
            if arbitrage_share is None:
                raise ValueError("stage decision requires arbitrage.share")
            params = {**params, "share": arbitrage_share}
        data = function.initialize(deepcopy(params), frozenset(self._catalog))
        if not isinstance(data, dict):
            raise ValueError("decision initializer must return a dictionary")
        if (routing := function.stage_routing) is not None:
            self._unregister_decision(scope)
            self._stage_bindings[scope] = routing
            for stage, default in routing.defaults.items():
                key = f"{scope}::{stage}"
                self._decisions[key] = _DecisionState(
                    function, deepcopy(params), default, {}, tuple(candidates), pacify,
                )
                if switch_strategy is not None:
                    self._switch_strategies[key] = self._catalog[switch_strategy]
            self._refresh_selection_snapshot()
            return
        match = None
        if function.match_kind is not None:
            if not pacify:
                raise ValueError(f"{name} requires pacify=true")
            match = match_decisions.MatchDecisionState(function.match_kind, tuple(candidates))
        if scope in self._stage_bindings:
            self._unregister_decision(scope)
        previous = self._decisions.get(scope)
        self._decisions[scope] = _DecisionState(
            function, deepcopy(params), initial_strategy_id, deepcopy(data),
            tuple(candidates) if candidates is not None else None, pacify, match,
        )
        if switch_strategy is None:
            self._switch_strategies.pop(scope, None)
        else:
            self._switch_strategies[scope] = self._catalog[switch_strategy]
        if previous is None or previous.strategy_id != initial_strategy_id:
            self._refresh_selection_snapshot()

    def _refresh_selection_snapshot(self) -> None:
        self._selection_snapshot = MappingProxyType(
            {scope: state.strategy_id for scope, state in self._decisions.items()},
        )

    def selection_snapshot(self) -> Mapping[str, str]:
        """返回当前可跨评估共享的只读快照。"""
        return self._selection_snapshot

    @property
    def has_decisions(self) -> bool:
        return bool(self._decisions)

    @property
    def has_stage_decisions(self) -> bool:
        return bool(self._stage_bindings)

    def _decision_key(self, scope, stage):
        routing = self._stage_bindings.get(scope)
        if routing is None:
            return scope
        normalized = routing.normalize(stage)
        return f"{scope}::{normalized}" if normalized is not None else None

    def result_scopes(self, result: MatchOutcome, *, competitions_pm=()) -> tuple[str, ...]:
        scopes = {scope for pair in result.scopes for scope in self._scope_keys(*pair)}
        scopes.update(self._pm_scopes.get(value) for value in competitions_pm)
        scopes = {self._decision_key(scope, result.tournament_stage) for scope in scopes}
        return tuple(sorted(scopes.intersection(self._decisions)))

    def apply_result(
        self, result: MatchOutcome, on_error: Callable[[str], None], *, competitions_pm=(),
        paper_snapshot: Mapping | None = None,
    ) -> tuple[str, ...]:
        changed = []
        for scope in self.result_scopes(result, competitions_pm=competitions_pm):
            state = self._decisions[scope]
            if state.function.stage_routing is not None:
                state.data.pop("reset_round", None)
            try:
                if state.match is not None:
                    if paper_snapshot is not None:
                        state.match.settle(result, paper_snapshot[scope])
                    continue
                args = result, state.strategy_id, deepcopy(state.data), deepcopy(state.params)
                if paper_snapshot is not None and state.function.decide_with_paper is not None:
                    strategy_id, data = state.function.decide_with_paper(*args, paper_snapshot[scope])
                else:
                    strategy_id, data = state.function.decide(*args)
                if not isinstance(strategy_id, str) or strategy_id not in self._catalog:
                    raise ValueError(f"unknown strategy_id returned: {strategy_id!r}")
                if state.candidates is not None and strategy_id not in state.candidates:
                    raise ValueError(f"strategy_id outside binding candidates: {strategy_id!r}")
                if not isinstance(data, dict):
                    raise ValueError("decision must return a dictionary as data")
                state.data = deepcopy(data)
                if state.strategy_id != strategy_id:
                    state.strategy_id = strategy_id
                    changed.append(scope)
            except Exception as exc:
                on_error(f"Binding decision failed: scope={scope} game_id={result.game_id} error={exc!r}")
        if changed:
            self._refresh_selection_snapshot()
        return tuple(changed)

    def decision_candidate_ids(self, scope: str) -> tuple[str, ...]:
        state = self._decisions[scope]
        return state.candidates or (state.strategy_id,)

    def decision_rule(self, scope: str) -> str | None:
        state = self._decisions[scope]
        if state.function.stage_routing is not None or state.function.decide_with_paper in (
            _decide_enjure_net_wins, _decide_rolling_profit,
        ):
            return state.data.get("rule")
        return None

    def decision_round_resets(self, scope, changed):
        state = self._decisions[scope]
        if state.function.stage_routing is not None:
            return state.data.get("reset_round", False)
        return changed

    @property
    def uses_paper_decisions(self) -> bool:
        return any(
            state.function.decide_with_paper is not None or state.match is not None
            for state in self._decisions.values()
        )

    @property
    def has_match_decisions(self) -> bool:
        return any(state.match is not None for state in self._decisions.values())

    def match_decision_kind(self, scope):
        state = self._decisions.get(scope)
        return state.function.match_kind if state is not None else None

    def match_coefficients(self, scope):
        return self._decisions[scope].match.coefficients()

    def select_match(self, scope, game_id, pair_id, market=None, signals=None, coefficients=None):
        state = self._decisions[scope]
        return state.match.select(game_id, pair_id, state.strategy_id, market, signals or {}, coefficients)

    def discard_match_decision(self, game_id):
        for state in self._decisions.values():
            if state.match is not None:
                state.match.pending.pop(game_id, None)

    def _scope_keys(self, pair_id, competition, sport, competition_pm=None):
        return (
            f"pair:{pair_id}" if pair_id is not None else None,
            self._pm_scopes.get(competition_pm),
            f"competition:{competition}" if competition is not None else None,
            f"sport:{sport}" if sport is not None else None,
        )

    def _binding(self, pair_id, competition, sport, competition_pm):
        scopes = self._scope_keys(pair_id, competition, sport, competition_pm)
        for key, scope, bindings in zip(
            (pair_id, competition_pm, competition, sport),
            scopes,
            (self._by_pair, self._by_competition_pm, self._by_competition, self._by_sport),
            strict=True,
        ):
            if key in bindings:
                return scope, bindings[key]
        return None, None

    def decision_scope(self, pair_id, competition, sport, *, competition_pm=None, tournament_stage=None) -> str | None:
        scope, _ = self._binding(pair_id, competition, sport, competition_pm)
        scope = self._decision_key(scope, tournament_stage)
        return scope if scope in self._decisions else None

    def switch_strategy(self, scope: str | None) -> Strategy | None:
        return self._switch_strategies.get(scope)

    def pacifies(self, scope: str | None) -> bool:
        state = self._decisions.get(scope)
        return state is not None and state.pacify

    @property
    def has_pacify_bindings(self) -> bool:
        return any(state.pacify for state in self._decisions.values())

    @property
    def has_switch_strategies(self) -> bool:
        return bool(self._switch_strategies)

    def paper_candidates(
        self, pair_id, competition, sport, *, competition_pm=None, tournament_stage=None,
    ) -> tuple[Strategy, ...]:
        scope, initial = self._binding(pair_id, competition, sport, competition_pm)
        scope = self._decision_key(scope, tournament_stage)
        if scope is None:
            return ()
        decision = self._decisions.get(scope)
        if decision is not None and decision.candidates is not None:
            return tuple(self._catalog[sid] for sid in decision.candidates)
        return (initial,) if initial is not None else ()

    def paper_bindings(self, pair_id, competition, sport, *, competition_pm=None, tournament_stage=None) -> dict:
        """收集本场匹配的绑定候选，接管策略只在独立配置为候选时参与。"""
        scopes = self._scope_keys(pair_id, competition, sport, competition_pm)
        result = {}
        for key, scope, bindings in zip(
            (pair_id, competition_pm, competition, sport),
            scopes,
            (self._by_pair, self._by_competition_pm, self._by_competition, self._by_sport),
            strict=True,
        ):
            if key in bindings and (scope := self._decision_key(scope, tournament_stage)) is not None:
                result[scope] = (
                    self.decision_candidate_ids(scope) if scope in self._decisions
                    else (bindings[key].metadata["id"],)
                )
        return result

    # ── 查询(Q21-a 挂载锁定)──────────────────────────────────────
    def get_for(
        self,
        pair_id: str | None,
        competition: str | None,
        sport: str | None,
        *,
        competition_pm: str | None = None,
        snapshot: Mapping[str, str] | None = None,
        tournament_stage: str | None = None,
    ) -> Strategy | None:
        """按 scope 优先级选策，挂了就锁定本 scope，不降级。
        都没挂返 None(evaluator 端 no-op)。"""
        scope, initial = self._binding(pair_id, competition, sport, competition_pm)
        scope = self._decision_key(scope, tournament_stage)
        if scope is None:
            return None
        if snapshot is not None and scope in snapshot:
            return self._catalog[snapshot[scope]]
        if snapshot is None and scope in self._decisions:
            return self._catalog[self._decisions[scope].strategy_id]
        return initial
