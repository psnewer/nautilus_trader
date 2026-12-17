"""每盘最多一张有效买单。已有持仓或成交后拦截买入。"""

import logging

from src.arbitrage.common.opportunity import order_score
from src.arbitrage.strategy.actions.magic_order_gate import _is_active
from src.arbitrage.strategy.actions.magic_order_gate import _pair_orders
from src.arbitrage.strategy.actions.same_set import _current_score_key
from src.arbitrage.strategy.actions.venue_replace import _higher_start_price_outcome
from src.arbitrage.strategy.actions.venue_replace import _start_prices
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

    def __init__(self, start_price_exempt: bool = False) -> None:
        if not isinstance(start_price_exempt, bool):
            raise ValueError("start_price_exempt must be a boolean")
        self._start_price_exempt = start_price_exempt

    async def execute(self, ctx: EvalContext) -> None:
        plan = ctx.scratch.get("execution_plan")
        if not isinstance(plan, ExecutionPlan) or plan.kind != "submit":
            return
        buys = [order for order in plan.orders if order.spec["side"] == "BUY"]
        if not buys:
            return
        if self._start_price_exempt:
            exempt_outcome = _higher_start_price_outcome(_start_prices(ctx))
            if exempt_outcome is not None:
                buys = [order for order in buys if order.role.strip().lower() != exempt_outcome]
                if not buys:
                    return

        current = _current_score_key(ctx)
        if current is None or ctx.cache is None:
            return
        blocked = len(buys) > 1 or bool(pair_positions(ctx))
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
