"""按指定盘中每条腿对应选手已赢的局数筛选。"""

from __future__ import annotations

from src.arbitrage.common.tennis_score import tennis_set_complete
from src.arbitrage.strategy.actions.score_selection import _pair_roles
from src.arbitrage.strategy.actions.score_selection import _side_role
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import score_key


class GameCountAction(Action):
    """只在指定盘内按选手已赢局数筛腿。"""

    def __init__(self, set: list[int], count: int) -> None:
        if not isinstance(set, list) or any(type(number) is not int or number < 1 for number in set):
            raise ValueError("game_count: set must be an array of positive integers")
        if type(count) is not int or count < 0:
            raise ValueError("game_count: count must be a non-negative integer")
        self._sets = frozenset(set)
        self._count = count

    async def execute(self, ctx: EvalContext) -> None:
        eligible_roles = self._eligible_roles(ctx)
        if eligible_roles is None:
            return
        pair_roles = _pair_roles(ctx) if eligible_roles else set()

        def keep_legs(legs) -> list[dict]:
            if not eligible_roles or not isinstance(legs, list):
                return []
            return [leg for leg in legs if _side_role(ctx, leg, pair_roles) in eligible_roles]

        filter_scratch_legs(ctx, keep_legs)

    def _eligible_roles(self, ctx: EvalContext) -> frozenset[str] | None:
        if not self._sets:
            return None
        score = _current_score(ctx)
        if not score:
            return frozenset()
        home, away, _, _ = score[-1]
        if tennis_set_complete(home, away, ctx.set_games):
            return frozenset()
        if len(score) not in self._sets:
            return None
        return frozenset(
            role for role, games in (("home", home), ("away", away)) if games >= self._count
        )


def filter_scratch_legs(ctx: EvalContext, keep_legs) -> None:
    """筛选当前候选形态中的腿，保留撤单计划。"""
    selected = ctx.scratch.get("selected_candidate")
    if isinstance(selected, dict):
        if selected.get("cancel_pair_orders"):
            return
        legs = keep_legs(selected.get("legs"))
        ctx.scratch["selected_candidate"] = {**selected, "legs": legs}
        ctx.scratch["legs"] = legs
    elif "candidates" in ctx.scratch:
        ctx.scratch["candidates"] = _filter_candidates(ctx.scratch["candidates"], keep_legs)
    elif isinstance(ctx.scratch.get("legs"), list):
        ctx.scratch["legs"] = keep_legs(ctx.scratch["legs"])


def _filter_candidates(candidates, keep_legs) -> list[dict]:
    if not isinstance(candidates, list):
        return []
    kept = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("cancel_pair_orders"):
            kept.append(candidate)
            continue
        legs = keep_legs(candidate.get("legs"))
        if legs:
            kept.append({**candidate, "legs": legs})
    return kept


def _current_score(ctx: EvalContext):
    if ctx.sports_store is None or ctx.pair_registry is None:
        return None
    game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
    state = ctx.sports_store.get(game_id) if game_id is not None else None
    return score_key(getattr(state, "score", ""))
