"""比赛阶段 self_hits 判据。

框架首个实用 `self_hits` 叶子(此前全是 `{}` = vacuous truth)。只读 sports 现状,
不保存跨轮状态。详细设计见 strategy §4.3 / §3.10。
"""

from __future__ import annotations

from src.arbitrage.common.sports_phase import PHASE_IN_PLAY
from src.arbitrage.common.sports_phase import PHASE_PRE
from src.arbitrage.strategy.bool_expr import StateQuery
from src.arbitrage.strategy.condition import EvalContext


class InGameQuery(StateQuery):
    """比赛进行中 = phase 为 ``IN_PLAY``。"""

    def matches(self, ctx: EvalContext) -> bool:
        return game_stage(ctx) == "in_game"


class PreGameQuery(StateQuery):
    """明确赛前 = phase 为 ``PRE``。

    Store 无记录或 phase 缺失均是 UNKNOWN，不能由 ``NOT in_game`` 反推为赛前。
    """

    def matches(self, ctx: EvalContext) -> bool:
        return game_stage(ctx) == "pre_game"


def game_stage(ctx: EvalContext) -> str | None:
    """仅从明确的 PRE 或 IN_PLAY 推导策略阶段。"""
    pair_registry = ctx.pair_registry
    if pair_registry is None:
        return None

    phase = None
    phase_store = ctx.phase_store
    if phase_store is not None:
        game_id = pair_registry.game_id_for_pair(ctx.pair_id)
        if game_id is not None:
            state = phase_store.get(game_id)
            phase = getattr(state, "phase", None) if state is not None else None

    if phase == PHASE_IN_PLAY:
        return "in_game"

    if phase == PHASE_PRE:
        return "pre_game"
    return None
