"""
对候选订单强制撤单或按配置的价格、局数、盘数、抢七及平均返水条件撤单。

合并原 position_order_cancel / in_game_cancel / in_game_order_cancel。只关注"撤单判定",
不做订单分类:候选集必须由前置 condition `exposure_source`(兼容旧 `select_orders`)写入
`scratch["cancel_candidates"]`;缺失或为空均 fail-closed。对应参数未配置
就不跑该条校验:

- `price_drift`:BUY 使用 `book_side`。SELL 使用对应的另一侧。以订单所属腿在该侧的
  有效报价与**订单自身价**比较。BUY 计算盘口价减订单价。SELL 计算订单价减盘口价。
  概率差达到 `price_drift` 时触发。配置
  `serve_plus` 后,赛中仓位仅在订单下单盘不同于开仓盘时、赛前仓位在任一有效赛中比分时
  视为跨盘;跨盘且订单下单比分对应的是目标 outcome 的对手发球,该订单阈值才增加
  `serve_plus`;无法可靠判断时仍使用原阈值。
- `game_drift`:`当前局数 - baseline >= game_drift`;baseline = 订单 `arb:order_score` 的局数,
  空/不可解析按 **0**。
- `min_tp_set` / `min_sl_set`:仅对绑定 `position_id` 且 `intent=recovery` 的平仓单,当前盘低于
  对应止盈/止损有效阈值时撤(pair 运行时覆盖优先,否则配置值)。两者互斥。
- `tie_break=true`:当前盘比分进入对应赛制的抢七(可含括号小分)或 PMS period 为 `TB<N>` 时撤。
- `mean_rebate` 内配置 `min_rate` 或 `max_rate`。当前平均返水率严格小于 `max_rate`
  或严格大于 `min_rate` 时撤。

- `force=true`:跳过所有撤单条件,无条件撤销候选活动订单。

命中任一即把该订单计入定向撤单;全不命中返回 False。
"""

from __future__ import annotations

import math
import re

from src.arbitrage.common.opportunity import order_intent
from src.arbitrage.common.opportunity import order_origin
from src.arbitrage.common.opportunity import order_score
from src.arbitrage.common.tennis_score import tennis_tiebreak_at
from src.arbitrage.common.venues import probability_from_price
from src.arbitrage.strategy.actions.score_selection import _SCORE_PART
from src.arbitrage.strategy.actions.score_selection import _pair_roles
from src.arbitrage.strategy.actions.score_selection import _side_role
from src.arbitrage.strategy.actions.serve_gate import server_role_at_score
from src.arbitrage.strategy.checks.mean_rebate import mean_rebate_quote
from src.arbitrage.strategy.checks.quote_legs import instrument_info
from src.arbitrage.strategy.checks.quote_legs import pair_instrument_ids
from src.arbitrage.strategy.checks.quote_legs import pair_positions
from src.arbitrage.strategy.checks.quote_legs import venue_of
from src.arbitrage.strategy.condition import Check
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.in_game_positions import current_set_number
from src.arbitrage.strategy.queries.exposure_source import CANCEL_CANDIDATES


_TIE_BREAK_PERIOD = re.compile(r"TB[1-9]\d*", re.IGNORECASE)


class OrderCancelCheck(Check):
    """强制撤单,或按价格 / 累计局数 / 仓位盘数条件撤销候选订单。"""

    def __init__(
        self,
        book_side: str = "ask",
        price_drift: float | None = None,
        serve_plus: float | None = None,
        game_drift: int | None = None,
        min_tp_set: int | None = None,
        min_sl_set: int | None = None,
        tie_break: bool = False,
        force: bool = False,
        *,
        mean_rebate: dict[str, float] | None = None,
    ) -> None:
        if not isinstance(force, bool):
            raise ValueError("order_cancel: force must be a boolean")
        if not isinstance(tie_break, bool):
            raise ValueError("order_cancel: tie_break must be a boolean")
        self._mean_rebate = _parse_mean_rebate(mean_rebate)
        self._force = force
        self._tie_break = tie_break
        self._book_side = str(book_side).lower()
        if self._book_side not in {"ask", "bid"}:
            raise ValueError("order_cancel: book_side must be ask or bid")
        if price_drift is not None:
            price_drift = float(price_drift)
            if not math.isfinite(price_drift) or not 0 <= price_drift < 1:
                raise ValueError("order_cancel: price_drift must be in [0, 1)")
        self._price_drift = price_drift
        self._serve_plus = _validate_serve_plus(price_drift, serve_plus)
        if game_drift is not None and (
            isinstance(game_drift, bool) or not isinstance(game_drift, int) or game_drift < 0
        ):
            raise ValueError("order_cancel: game_drift must be a non-negative integer")
        self._game_drift = game_drift
        _validate_min_set("min_tp_set", min_tp_set)
        _validate_min_set("min_sl_set", min_sl_set)
        if min_tp_set is not None and min_sl_set is not None:
            raise ValueError("order_cancel: min_tp_set and min_sl_set are mutually exclusive")
        self._min_set_kind = (
            "tp" if min_tp_set is not None else "sl" if min_sl_set is not None else None
        )
        self._configured_min_set = min_tp_set if min_tp_set is not None else min_sl_set
        if (
            not force
            and price_drift is None
            and game_drift is None
            and self._min_set_kind is None
            and not tie_break
            and self._mean_rebate is None
        ):
            raise ValueError(
                "order_cancel: force or at least one cancel condition is required",
            )

    def passes(self, ctx: EvalContext) -> bool:  # noqa: C901 - 保持非 force 原路径不变
        if ctx.cache is None or ctx.pair_registry is None:
            return False
        candidates = ctx.scratch.get(CANCEL_CANDIDATES)
        if not isinstance(candidates, list) or not candidates:
            return False
        candidate_ids = set(candidates)

        if self._force:
            return self._force_cancel(ctx, candidate_ids)

        current_games = _total_games(_current_score(ctx))
        runtime_min_set = None
        if self._min_set_kind is not None and ctx.in_game_position_store is not None:
            getter = getattr(ctx.in_game_position_store, f"min_{self._min_set_kind}_set")
            runtime_min_set = getter(ctx.pair_id)
        min_set = runtime_min_set if runtime_min_set is not None else self._configured_min_set
        current_set = current_set_number(
            pair_id=ctx.pair_id,
            pair_registry=ctx.pair_registry,
            sports_store=ctx.sports_store,
        )
        position_id_fn = getattr(ctx.cache, "position_id", None)
        opposite_book_side = "bid" if self._book_side == "ask" else "ask"
        tie_break_hit = self._tie_break and _tie_break_in_progress(ctx)
        rebate_hit = self._mean_rebate_hit(ctx)
        first_serve = _first_serve(ctx) if self._serve_plus is not None else None
        pair_roles = _pair_roles(ctx) if self._serve_plus is not None else set()
        positions_by_id = _positions_by_id(ctx) if self._serve_plus is not None else {}

        triggers = []
        for instrument_id in pair_instrument_ids(ctx):
            book = ctx.cache.order_book(instrument_id)
            info = instrument_info(ctx, instrument_id)
            quote_claim = str(info.get("quote_claim") or "yes").lower()
            venue = venue_of(instrument_id)
            for order in ctx.cache.orders_open(instrument_id=instrument_id) or ():
                raw_client_order_id = getattr(order, "client_order_id", None)
                client_order_id = str(raw_client_order_id or "")
                if not client_order_id:
                    continue
                if client_order_id not in candidate_ids:
                    continue

                price_hit = False
                current_probability = None
                if self._price_drift is not None:
                    side = getattr(order, "side", None)
                    side_name = str(getattr(side, "name", side) or "").rsplit(".", 1)[-1].upper()
                    is_sell = side_name == "SELL"
                    book_side = opposite_book_side if is_sell else self._book_side
                    current_probability = _book_probability(book, book_side)
                if self._price_drift is not None and current_probability is not None:
                    order_price = _number(getattr(order, "price", None))
                    if order_price is not None:
                        try:
                            order_probability = probability_from_price(
                                venue,
                                order_price,
                                quote_claim,
                            )
                            drift = current_probability - order_probability
                            if is_sell:
                                drift = -drift
                            effective_price_drift = self._price_drift
                            if self._serve_plus is not None and pair_roles == {"home", "away"}:
                                server_role = server_role_at_score(
                                    first_serve,
                                    order_score(order),
                                    set_games=ctx.set_games,
                                )
                                target_role = _side_role(
                                    ctx,
                                    {"instrument_id": str(instrument_id)},
                                    pair_roles,
                                )
                                if (
                                    server_role is not None
                                    and target_role is not None
                                    and server_role != target_role
                                    and _order_is_in_different_set_from_position(
                                        ctx,
                                        order,
                                        raw_client_order_id,
                                        position_id_fn,
                                        positions_by_id,
                                    )
                                ):
                                    effective_price_drift += self._serve_plus
                            price_hit = drift >= 0 and (
                                drift >= effective_price_drift
                                or math.isclose(
                                    drift,
                                    effective_price_drift,
                                    rel_tol=0.0,
                                    abs_tol=1e-12,
                                )
                            )
                        except (KeyError, TypeError, ValueError, ZeroDivisionError):
                            price_hit = False

                game_hit = False
                if self._game_drift is not None and current_games is not None:
                    placed = _total_games(order_score(order))
                    baseline = placed if placed is not None else 0
                    game_hit = current_games - baseline >= self._game_drift

                below_min_set = False
                if self._min_set_kind is not None and min_set is not None and current_set > 0:
                    position_id = (
                        position_id_fn(raw_client_order_id) if callable(position_id_fn) else None
                    )
                    below_min_set = (
                        position_id is not None
                        and order_intent(order) == "recovery"
                        and current_set < min_set
                    )

                if price_hit or game_hit or below_min_set or tie_break_hit or rebate_hit:
                    triggers.append(client_order_id)

        if not triggers:
            return False
        ctx.scratch["cancel_pair_orders"] = {
            "reason": "order_cancel",
            "client_order_ids": sorted(set(triggers)),
            "book_side": self._book_side,
            "price_drift": self._price_drift,
            "serve_plus": self._serve_plus,
            "game_drift": self._game_drift,
            "tie_break": self._tie_break,
            "min_tp_set": min_set if self._min_set_kind == "tp" else None,
            "min_sl_set": min_set if self._min_set_kind == "sl" else None,
        }
        return True

    def _mean_rebate_hit(self, ctx: EvalContext) -> bool:
        if self._mean_rebate is None:
            return False
        quote = mean_rebate_quote(ctx)
        if quote is None:
            return False
        rate, _ = quote
        min_rate, max_rate = self._mean_rebate
        # 计算 1 - sum(prob) 的浮点舍入不应把等于阈值视为越过阈值。
        return (
            min_rate is not None
            and rate > min_rate
            and not math.isclose(rate, min_rate, rel_tol=0.0, abs_tol=1e-12)
        ) or (
            max_rate is not None
            and rate < max_rate
            and not math.isclose(rate, max_rate, rel_tol=0.0, abs_tol=1e-12)
        )

    def _force_cancel(self, ctx: EvalContext, candidate_ids: set[str]) -> bool:
        triggers = []
        for instrument_id in pair_instrument_ids(ctx):
            for order in ctx.cache.orders_open(instrument_id=instrument_id) or ():
                client_order_id = str(getattr(order, "client_order_id", None) or "")
                if client_order_id and client_order_id in candidate_ids:
                    triggers.append(client_order_id)
        if not triggers:
            return False
        ctx.scratch["cancel_pair_orders"] = {
            "reason": "order_cancel",
            "client_order_ids": sorted(set(triggers)),
            "force": True,
            "book_side": self._book_side,
            "price_drift": self._price_drift,
            "serve_plus": self._serve_plus,
            "game_drift": self._game_drift,
            "tie_break": self._tie_break,
            "min_tp_set": None,
            "min_sl_set": None,
        }
        return True


def _parse_mean_rebate(
    config: dict[str, float] | None,
) -> tuple[float | None, float | None] | None:
    if config is None:
        return None
    if not isinstance(config, dict) or not config or config.keys() - {"min_rate", "max_rate"}:
        raise ValueError("order_cancel: mean_rebate must contain min_rate or max_rate")
    for name, rate in config.items():
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate):
            raise ValueError(f"order_cancel: mean_rebate.{name} must be a finite number")
    return config.get("min_rate"), config.get("max_rate")


def _validate_min_set(name: str, value: int | None) -> None:
    if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
        raise ValueError(f"order_cancel: {name} must be a positive integer")


def _validate_serve_plus(
    price_drift: float | None,
    serve_plus: float | None,
) -> float | None:
    if serve_plus is None:
        return None
    if isinstance(serve_plus, bool):
        raise ValueError("order_cancel: serve_plus must be a non-negative number")
    value = float(serve_plus)
    if not math.isfinite(value) or value < 0:
        raise ValueError("order_cancel: serve_plus must be a non-negative number")
    if price_drift is None:
        raise ValueError("order_cancel: serve_plus requires price_drift")
    if price_drift + value >= 1:
        raise ValueError("order_cancel: price_drift + serve_plus must be in [0, 1)")
    return value


def _current_score(ctx: EvalContext) -> str:
    if ctx.sports_store is None or ctx.pair_registry is None:
        return ""
    game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
    state = ctx.sports_store.get(game_id) if game_id is not None else None
    return str(getattr(state, "score", "") or "")


def _positions_by_id(ctx: EvalContext) -> dict[str, object]:
    result = {}
    for position in pair_positions(ctx):
        position_id = getattr(position, "id", None) or getattr(position, "position_id", None)
        if position_id is not None:
            result[str(position_id)] = position
    return result


def _order_is_in_different_set_from_position(
    ctx: EvalContext,
    order,
    raw_client_order_id,
    position_id_fn,
    positions_by_id: dict[str, object],
) -> bool:
    if not callable(position_id_fn):
        return False
    position_id = position_id_fn(raw_client_order_id)
    position = positions_by_id.get(str(position_id or ""))
    opening_order_id = getattr(position, "opening_order_id", None)
    if opening_order_id is None:
        return False
    opening_order = ctx.cache.order(opening_order_id)
    if opening_order is None:
        return False
    placed_score = score_key(order_score(order))
    if placed_score is None:
        return False
    if order_origin(opening_order) == "pre_game":
        return True
    opening_score = score_key(order_score(opening_order))
    return opening_score is not None and len(placed_score) != len(opening_score)


def _first_serve(ctx: EvalContext) -> str:
    if ctx.sports_store is None or ctx.pair_registry is None:
        return ""
    game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
    state = ctx.sports_store.get(game_id) if game_id is not None else None
    return str(getattr(state, "first_serve", "") or "").lower()


def _tie_break_in_progress(ctx: EvalContext) -> bool:
    if ctx.sports_store is None or ctx.pair_registry is None:
        return False
    game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
    state = ctx.sports_store.get(game_id) if game_id is not None else None
    period = str(getattr(state, "period", "") or "")
    if _TIE_BREAK_PERIOD.fullmatch(period) is not None:
        return True
    score = str(getattr(state, "score", "") or "")
    parts = [part.strip() for part in score.split(",") if part.strip()]
    matches = [_SCORE_PART.match(part) for part in parts]
    if not matches or any(match is None for match in matches):
        return False
    current = matches[-1]
    return (
        current is not None
        and int(current.group(1)) == int(current.group(2)) == tennis_tiebreak_at(ctx.set_games)
    )


def _total_games(score: str) -> int | None:
    parts = [part.strip() for part in str(score or "").split(",") if part.strip()]
    matches = [_SCORE_PART.match(part) for part in parts]
    if not matches or any(match is None for match in matches):
        return None
    return sum(int(match.group(1)) + int(match.group(2)) for match in matches if match is not None)


def _book_probability(book, side: str) -> float | None:
    if book is None:
        return None
    fn = getattr(book, f"best_{side}_price", None)
    if callable(fn):
        try:
            value = fn()
        except Exception:
            return None
    elif isinstance(book, dict):
        value = book.get(side)
        if value is None:
            value = book.get(f"best_{side}")
    else:
        return None
    value = _number(value)
    return value if value is not None and math.isfinite(value) and 0 < value < 1 else None


def _number(value) -> float | None:
    if value is None:
        return None
    fn = getattr(value, "as_double", None)
    try:
        return float(fn()) if callable(fn) else float(value)
    except (TypeError, ValueError):
        return None
