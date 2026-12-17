"""每盘最多一张有效买单。已有持仓或成交后拦截买入。"""

import logging

from src.arbitrage.common.opportunity import order_score
from src.arbitrage.strategy.actions.magic_order_gate import _is_active
from src.arbitrage.strategy.actions.magic_order_gate import _pair_orders
from src.arbitrage.strategy.actions.same_set import _current_score_key
from src.arbitrage.strategy.checks.quote_legs import pair_positions
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import same_set
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.execution_plan import ExecutionPlan
from src.arbitrage.strategy.leg_plan import object_value


_LOG = logging.getLogger(__name__)


class BidCountAction(Action):
    """检查 place_bets 已生成的真实买卖方向。"""

    async def execute(self, ctx: EvalContext) -> None:
        plan = ctx.scratch.get("execution_plan")
        if not isinstance(plan, ExecutionPlan) or plan.kind != "submit":
            return
        buy_count = sum(order.spec["side"] == "BUY" for order in plan.orders)
        if not buy_count:
            return

        current = _current_score_key(ctx)
        if current is None or ctx.cache is None:
            return
        blocked = buy_count > 1 or bool(pair_positions(ctx))
        for order in _pair_orders(ctx):
            assigned = score_key(order_score(order))
            if assigned is None or not same_set(assigned, current):
                continue
            side = getattr(order, "side", None)
            side_name = str(getattr(side, "name", side) or "").upper()
            filled = (object_value(getattr(order, "filled_qty", None)) or 0) > 0
            if filled or (side_name == "BUY" and _is_active(order)):
                blocked = True
                break

        if blocked:
            ctx.scratch.pop("execution_plan")
            _LOG.info("BidCount: pair=%s set=%s buy limit reached", ctx.pair_id, len(current))
