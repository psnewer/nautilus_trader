"""筛掉当前盘净破发领先的选手腿。"""

from src.arbitrage.common.tennis_score import home_net_breaks
from src.arbitrage.common.tennis_score import tennis_set_complete
from src.arbitrage.strategy.actions.game_count import filter_scratch_legs
from src.arbitrage.strategy.actions.score_selection import _pair_roles
from src.arbitrage.strategy.actions.score_selection import _side_role
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import score_key


class BreakGateAction(Action):
    """按当前盘相对发球局的净破发筛腿。"""

    async def execute(self, ctx: EvalContext) -> None:
        if ctx.sports_store is None or ctx.pair_registry is None:
            return
        pair_roles = _pair_roles(ctx)
        if pair_roles != {"home", "away"}:
            return
        game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
        state = ctx.sports_store.get(game_id) if game_id is not None else None
        first_serve = getattr(state, "first_serve", None)
        score = score_key(getattr(state, "score", ""))
        if not score or first_serve not in {"home", "away"} or getattr(state, "ended", False):
            return
        set_games = ctx.set_games
        previous_sets = score[:-1]
        home, away, _, _ = score[-1]
        if tennis_set_complete(home, away, set_games) or any(
            not tennis_set_complete(left, right, set_games) for left, right, _, _ in previous_sets
        ):
            return
        prior_games = sum(left + right for left, right, _, _ in previous_sets)
        home_serves_first = (first_serve == "home") == (prior_games % 2 == 0)
        net = home_net_breaks(home, away, set_games, home_serves_first=home_serves_first)
        if net == 0:
            return
        leader = "home" if net > 0 else "away"

        def keep_legs(legs) -> list[dict]:
            if not isinstance(legs, list):
                return []
            return [leg for leg in legs if _side_role(ctx, leg, pair_roles) != leader]

        filter_scratch_legs(ctx, keep_legs)
