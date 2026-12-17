"""按当前盘净破发筛选选手腿。"""

from src.arbitrage.common.tennis_score import home_net_breaks
from src.arbitrage.common.tennis_score import tennis_set_complete
from src.arbitrage.strategy.actions.game_count import filter_scratch_legs
from src.arbitrage.strategy.actions.score_selection import _pair_roles
from src.arbitrage.strategy.actions.score_selection import _side_role
from src.arbitrage.strategy.actions.venue_replace import _higher_start_price_outcome
from src.arbitrage.strategy.actions.venue_replace import _start_prices
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import score_key


class BreakGateAction(Action):
    """按当前盘相对发球局的净破发筛腿。"""

    def __init__(self, start_price_exempt: bool = False, **params) -> None:
        # 配置键 break 是 Python 保留字。
        block_leader = params.pop("break", True)
        if params:
            raise TypeError(f"unexpected break_gate parameters: {', '.join(params)}")
        if not isinstance(block_leader, bool):
            raise ValueError("break must be a boolean")
        if not isinstance(start_price_exempt, bool):
            raise ValueError("start_price_exempt must be a boolean")
        self._block_leader = block_leader
        self._start_price_exempt = start_price_exempt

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
        if net == 0 and self._block_leader:
            return
        leader = "home" if net > 0 else "away" if net < 0 else None
        exempt_role = None
        if self._start_price_exempt:
            outcome = _higher_start_price_outcome(_start_prices(ctx))
            exempt_role = {"yes": "home", "no": "away"}.get(outcome)

        def keep_legs(legs) -> list[dict]:
            if not isinstance(legs, list):
                return []
            kept = []
            for leg in legs:
                role = _side_role(ctx, leg, pair_roles)
                if self._block_leader:
                    passed_break = role != leader
                else:
                    passed_break = leader is not None and role == leader
                if passed_break or (exempt_role is not None and role == exempt_role):
                    kept.append(leg)
            return kept

        filter_scratch_legs(ctx, keep_legs)
