"""当前盘未知或命中配置时清除下单腿。"""

from __future__ import annotations

import logging

from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.in_game_positions import current_set_number


_LOG = logging.getLogger(__name__)


class SetExemptAction(Action):
    """当前盘未知或命中配置时拦截普通下单腿，保留撤单候选。"""

    def __init__(self, set: int | list[int]) -> None:
        sets = set if isinstance(set, list) else [set]
        if not sets or any(type(number) is not int or number <= 0 for number in sets):
            raise ValueError("set_exempt: set must be a positive integer or a non-empty array of positive integers")
        self._sets = frozenset(sets)

    async def execute(self, ctx: EvalContext) -> None:
        current_set = current_set_number(
            pair_id=ctx.pair_id,
            pair_registry=ctx.pair_registry,
            sports_store=ctx.sports_store,
        )
        if current_set > 0 and current_set not in self._sets:
            return
        set_label = current_set if current_set > 0 else "unknown"

        selected = ctx.scratch.get("selected_candidate")
        if isinstance(selected, dict):
            if selected.get("cancel_pair_orders"):
                return
            filtered = dict(selected)
            filtered["legs"] = []
            ctx.scratch["selected_candidate"] = filtered
            ctx.scratch["legs"] = []
        elif "candidates" in ctx.scratch:
            candidates = ctx.scratch.get("candidates")
            if not isinstance(candidates, list):
                ctx.scratch["candidates"] = []
                ctx.scratch["legs"] = []
                _LOG.info(f"SetExempt: pair={ctx.pair_id} current_set={set_label} blocked")
                return
            ctx.scratch["candidates"] = [
                candidate
                for candidate in candidates
                if isinstance(candidate, dict) and candidate.get("cancel_pair_orders")
            ]
            ctx.scratch["legs"] = []
        elif isinstance(ctx.scratch.get("legs"), list):
            ctx.scratch["legs"] = []
        _LOG.info(f"SetExempt: pair={ctx.pair_id} current_set={set_label} blocked")
