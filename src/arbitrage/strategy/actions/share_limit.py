"""
ShareLimitModification —— 在 strategy action 链中执行 share limit 缩放。

两种输入:
- 单一机会:读取 `ctx.scratch["legs"]`,按 leg 自带 `share_if_wins/qty` 计算目标 share,
  直接写回调整后的 `qty/share_if_wins/cost`。
- candidate 数组:读取 `ctx.scratch["candidates"]`,对每个 candidate 独立计算 scale,
  输出调整后的 candidate 数组,供后续 `CandiSelectAction` 选择。

可选 `current_position_gate=True` 时,先按 Portfolio 跨 venue 聚合的当前持仓 outcome 筛腿。
可选 `opposite_position={"enable": true}` 时,候选腿的相反 outcome 必须已有正份数持仓。
可选 `current_order_gate={"enable": true}` 时,只要当前 pair 存在任意非终态订单就清空输出；
`ignore_start_price=true` 时忽略 `arb:intent=start_game` 的已提交活动订单。

复用原公式,按 Venue Registry odds_model 分支:
  - probability venue: remaining = max - current[role]（单腿独立检查）
  - decimal odds venue: remaining = max - merged[role]（merge后一边为0）
"""

from __future__ import annotations

import logging
import math
from copy import deepcopy

from src.arbitrage.common.opportunity import order_intent
from src.arbitrage.common.tennis_score import tennis_set_complete
from src.arbitrage.common.tennis_score import tennis_tiebreak_at
from src.arbitrage.common.venues import PositionOutcomeInvariantError
from src.arbitrage.common.venues import is_decimal_odds_venue
from src.arbitrage.common.venues import outcome_for_position
from src.arbitrage.common.venues import venue_id_from_instrument_id
from src.arbitrage.strategy.actions.same_set import _current_score_key
from src.arbitrage.strategy.actions.same_set import _opening_score_key
from src.arbitrage.strategy.checks.quote_legs import instrument_info
from src.arbitrage.strategy.checks.quote_legs import pair_instrument_ids
from src.arbitrage.strategy.checks.quote_legs import pair_positions
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.consecutive_triggers import same_set
from src.arbitrage.strategy.leg_plan import object_value
from src.arbitrage.strategy.leg_plan import position_tp_reverse_size
from src.arbitrage.strategy.leg_plan import resolve_side_and_price


_LOG = logging.getLogger(__name__)


class ShareLimitModification(Action):
    """按当前仓位 outcome 过滤,并按 share limit 调整 legs 或 candidates。"""

    def __init__(
        self,
        max_leg_share: float | None = None,
        current_position_gate: bool = False,
        current_order_gate: dict | None = None,
        opposite_position: dict | bool = False,
    ) -> None:
        if not isinstance(current_position_gate, bool):
            raise ValueError("share_limit: current_position_gate must be a boolean")
        position_gate = _normalize_opposite_position(opposite_position)
        order_gate = _normalize_current_order_gate(current_order_gate)
        self._max_leg_share = float(max_leg_share) if max_leg_share is not None else None
        self._current_position_gate = current_position_gate
        self._opposite_position = position_gate["enable"]
        self._opposite_position_different_game = position_gate["different_game"]
        self._opposite_position_break_tp = position_gate["break_tp"]
        self._opposite_position_tp_reverse = self._opposite_position and position_gate["position_tp_reverse"]
        self._opposite_position_tp = position_gate["position_tp"] or self._opposite_position_tp_reverse
        self._current_order_gate = order_gate["enable"]
        self._ignore_start_price_orders = order_gate["ignore_start_price"]

    async def execute(self, ctx: EvalContext) -> None:
        if not self._apply_gates(ctx):
            return
        if self._opposite_position_tp_reverse:
            if ctx.scratch.get("candidates") or ctx.scratch.get("legs"):
                self._apply_position_tp_reverse(ctx)
        else:
            self._apply_share_limit(ctx)

    def _apply_gates(self, ctx: EvalContext) -> bool:
        if self._current_order_gate and not self._apply_current_order_gate(ctx):
            return False
        if self._opposite_position_tp_reverse and "legs" not in ctx.scratch:
            selected = ctx.scratch.get("selected_candidate")
            if isinstance(selected, dict):
                ctx.scratch["legs"] = selected.get("legs") or []
        if self._current_position_gate or self._opposite_position:
            return self._apply_position_gates(ctx)
        return True

    def _apply_share_limit(self, ctx: EvalContext) -> None:
        max_leg_share = self._configured_max_leg_share(ctx)
        if max_leg_share is None:
            return
        if self._adjust_candidates(ctx):
            return

        legs = ctx.scratch.get("legs", [])
        if not legs:
            return

        portfolio = ctx.portfolio
        if portfolio is None:
            _LOG.warning(f"ShareLimitModification: pair={ctx.pair_id} no portfolio, skip")
            return

        requested_by_leg = []
        remaining_values = []
        scale = 1.0
        for leg in legs:
            venue = str(leg.get("venue", "")).upper()
            role = str(leg.get("role", ""))
            if not venue or not role:
                continue
            requested_share = _leg_share_if_wins(leg, venue)
            if requested_share is None or requested_share <= 0:
                _LOG.warning(
                    f"ShareLimitModification: pair={ctx.pair_id} leg={leg.get('instrument_id')} "
                    "missing qty/share_if_wins, clear legs",
                )
                ctx.scratch["legs"] = []
                return
            if is_decimal_odds_venue(venue):
                try:
                    remaining = self._decimal_remaining(portfolio, ctx.pair_id, venue, role, max_leg_share)
                except PositionOutcomeInvariantError as e:
                    _LOG.error(f"ShareLimitModification: pair={ctx.pair_id} portfolio invariant: {e}")
                    ctx.scratch["legs"] = []
                    return
            else:
                try:
                    remaining = self._probability_remaining(portfolio, ctx.pair_id, venue, role, max_leg_share)
                except PositionOutcomeInvariantError as e:
                    _LOG.error(f"ShareLimitModification: pair={ctx.pair_id} portfolio invariant: {e}")
                    ctx.scratch["legs"] = []
                    return
            if remaining <= 0:
                _LOG.info(
                    f"ShareLimitModification: pair={ctx.pair_id} remaining={remaining:.4f} "
                    f"<= 0, clear legs"
                )
                ctx.scratch["legs"] = []
                return
            scale = min(scale, remaining / requested_share)
            remaining_values.append(remaining)
            requested_by_leg.append((leg, requested_share))

        if not requested_by_leg:
            return

        ctx.scratch["legs"] = _adjust_legs(requested_by_leg, scale)
        ctx.scratch["share_limit_scale"] = scale
        ctx.scratch["adjusted_share"] = min(s for _, s in requested_by_leg) * scale
        _LOG.debug(
            f"ShareLimitModification: pair={ctx.pair_id} scale={scale:.4f} "
            f"adjusted_share={ctx.scratch['adjusted_share']:.4f}"
        )

    def _apply_current_order_gate(self, ctx: EvalContext) -> bool:
        if ctx.cache is None or ctx.pair_registry is None:
            _LOG.warning(
                f"ShareLimitModification[current_order_gate]: pair={ctx.pair_id} "
                "missing cache/pair_registry, clear output",
            )
            self._clear_all_outputs(ctx)
            return False

        try:
            instrument_ids = pair_instrument_ids(ctx)
            for instrument_id in instrument_ids:
                orders = ctx.cache.orders(instrument_id=instrument_id) or ()
                blocking = next(
                    (
                        order
                        for order in orders
                        if _is_active_order(order)
                        and not self._is_ignored_start_price_order(order)
                    ),
                    None,
                )
                if blocking is not None:
                    _LOG.info(
                        f"ShareLimitModification[current_order_gate]: pair={ctx.pair_id} "
                        f"active order exists on instrument={instrument_id}, clear output",
                    )
                    self._clear_all_outputs(ctx)
                    return False
        except (AttributeError, TypeError, ValueError) as exc:
            _LOG.error(
                f"ShareLimitModification[current_order_gate]: pair={ctx.pair_id} "
                f"cannot read active orders: {exc}",
            )
            self._clear_all_outputs(ctx)
            return False
        return True

    def _is_ignored_start_price_order(self, order) -> bool:
        if not self._ignore_start_price_orders:
            return False
        if not _was_submitted(order):
            return False
        return order_intent(order) == "start_game"

    @staticmethod
    def _clear_all_outputs(ctx: EvalContext) -> None:
        ctx.scratch["legs"] = []
        if "candidates" in ctx.scratch:
            ctx.scratch["candidates"] = []
        if "selected_candidate" in ctx.scratch:
            ctx.scratch["selected_candidate"] = {}

    def _apply_position_gates(self, ctx: EvalContext) -> bool:
        gate_name = "opposite_position" if self._opposite_position else "current_position_gate"
        portfolio = ctx.portfolio
        if portfolio is None:
            _LOG.warning(
                f"ShareLimitModification[{gate_name}]: pair={ctx.pair_id} "
                "no portfolio, clear output",
            )
            self._clear_output(ctx)
            return False

        try:
            shares = portfolio.outcome_shares(ctx.pair_id, None)
            current_outcomes = {
                str(outcome).lower()
                for outcome, share in shares.items()
                if float(share) > 0.0
            }
            eligible_held_outcomes = current_outcomes
            if current_outcomes and self._opposite_position:
                if self._opposite_position_break_tp is not None:
                    eligible_held_outcomes &= _different_game_position_outcomes(
                        ctx,
                        break_tp=self._opposite_position_break_tp,
                    )
                elif self._opposite_position_tp:
                    eligible_held_outcomes &= _different_game_position_outcomes(ctx, position_tp=True)
                elif self._opposite_position_different_game:
                    eligible_held_outcomes &= _different_game_position_outcomes(ctx)
        except (AttributeError, TypeError, ValueError, PositionOutcomeInvariantError) as exc:
            _LOG.error(
                f"ShareLimitModification[{gate_name}]: pair={ctx.pair_id} "
                f"cannot read current positions: {exc}",
            )
            self._clear_output(ctx)
            return False

        if not current_outcomes and not self._opposite_position:
            return True

        allowed_outcomes = current_outcomes
        if self._opposite_position:
            opposite_outcomes = {
                outcome
                for outcome, opposite in (("yes", "no"), ("no", "yes"))
                if opposite in eligible_held_outcomes
            }
            allowed_outcomes = (
                current_outcomes & opposite_outcomes
                if self._current_position_gate
                else opposite_outcomes
            )
        return self._filter_position_outputs(ctx, allowed_outcomes, gate_name)

    def _filter_position_outputs(
        self,
        ctx: EvalContext,
        allowed_outcomes: set[str],
        gate_name: str,
    ) -> bool:
        if self._opposite_position and "candidates" in ctx.scratch and "legs" in ctx.scratch:
            legs = self._filter_current_outcome_legs(
                ctx.scratch.get("legs") or [],
                allowed_outcomes,
            )
            ctx.scratch["legs"] = legs
            selected = ctx.scratch.get("selected_candidate")
            if isinstance(selected, dict):
                ctx.scratch["selected_candidate"] = {**selected, "legs": legs}
        if "candidates" in ctx.scratch:
            candidates = ctx.scratch.get("candidates")
            if not isinstance(candidates, list):
                _LOG.warning(
                    f"ShareLimitModification[{gate_name}]: pair={ctx.pair_id} "
                    "candidates is not list, clear candidates",
                )
                ctx.scratch["candidates"] = []
                return False

            filtered_candidates = []
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                legs = self._filter_current_outcome_legs(
                    candidate.get("legs") or [],
                    allowed_outcomes,
                )
                if not legs:
                    continue
                filtered = dict(candidate)
                filtered["legs"] = legs
                filtered_candidates.append(filtered)
            ctx.scratch["candidates"] = filtered_candidates
            return True

        legs = ctx.scratch.get("legs") or []
        ctx.scratch["legs"] = self._filter_current_outcome_legs(legs, allowed_outcomes)
        return True

    def _filter_current_outcome_legs(
        self,
        legs: list[dict],
        current_outcomes: set[str],
    ) -> list[dict]:
        return [
            leg
            for leg in legs
            if str(leg.get("claim") or leg.get("role") or "").lower() in current_outcomes
        ]

    def _clear_output(self, ctx: EvalContext) -> None:
        if self._opposite_position:
            self._clear_all_outputs(ctx)
        elif "candidates" in ctx.scratch:
            ctx.scratch["candidates"] = []
        else:
            ctx.scratch["legs"] = []

    def _apply_position_tp_reverse(self, ctx: EvalContext) -> None:
        try:
            exposures = ctx.portfolio.outcome_exposures(ctx.pair_id)
            yes = float(exposures["yes"].net_profit)
            no = float(exposures["no"].net_profit)
            if not (math.isfinite(yes) and math.isfinite(no)):
                raise ValueError("outcome net profit must be finite")
            if yes < 0 < no:
                target, budget = "yes", no
            elif no < 0 < yes:
                target, budget = "no", yes
            else:
                self._clear_all_outputs(ctx)
                return
            self._resize_position_tp_reverse_outputs(ctx, target, budget)
        except (AttributeError, KeyError, TypeError, ValueError, PositionOutcomeInvariantError) as exc:
            _LOG.error(f"ShareLimitModification[position_tp_reverse]: pair={ctx.pair_id} {exc}")
            self._clear_all_outputs(ctx)

    def _resize_position_tp_reverse_outputs(self, ctx: EvalContext, target: str, budget: float) -> None:
        scratch = ctx.scratch
        if "candidates" in scratch:
            candidates = []
            for candidate in scratch["candidates"]:
                legs = self._resize_position_tp_reverse_legs(candidate["legs"], target, budget)
                if legs:
                    candidates.append({**candidate, "legs": legs})
            scratch["candidates"] = candidates
        legs = self._resize_position_tp_reverse_legs(scratch.get("legs") or [], target, budget)
        scratch["legs"] = legs
        if isinstance(selected := scratch.get("selected_candidate"), dict):
            scratch["selected_candidate"] = {**selected, "legs": legs}

    def _resize_position_tp_reverse_legs(self, legs: list[dict], target: str, budget: float) -> list[dict]:
        eligible = self._filter_current_outcome_legs(legs, {target})
        if not eligible:
            return []
        leg_budget = budget / len(eligible)
        adjusted = []
        for leg in eligible:
            venue = str(leg.get("venue") or "").upper()
            side, price = resolve_side_and_price(leg, venue, {})
            if price is None:
                return []
            size = position_tp_reverse_size(venue, side, price, leg_budget)
            if size is None:
                return []
            qty, share, cost = size
            adjusted.append({
                **leg, "qty": qty, "share_if_wins": share, "cost": cost,
                "position_tp_reverse": leg_budget,
            })
        return adjusted

    def _adjust_candidates(self, ctx: EvalContext) -> bool:
        if "candidates" not in ctx.scratch:
            return False

        max_leg_share = self._configured_max_leg_share(ctx)
        if max_leg_share is None:
            return True
        candidates = ctx.scratch.get("candidates") or []
        if not isinstance(candidates, list):
            _LOG.warning(f"ShareLimitModification: pair={ctx.pair_id} candidates is not list, skip")
            return True

        portfolio = ctx.portfolio
        if portfolio is None:
            _LOG.warning(f"ShareLimitModification: pair={ctx.pair_id} no portfolio, clear candidates")
            ctx.scratch["candidates"] = []
            return True

        adjusted_candidates = []
        for idx, candidate in enumerate(candidates):
            try:
                adjusted = self._adjust_candidate(portfolio, ctx.pair_id, candidate, idx, max_leg_share)
            except PositionOutcomeInvariantError as e:
                _LOG.error(f"ShareLimitModification: pair={ctx.pair_id} portfolio invariant: {e}")
                ctx.scratch["candidates"] = []
                return True
            if adjusted is not None:
                adjusted_candidates.append(adjusted)

        ctx.scratch["candidates"] = adjusted_candidates
        _LOG.debug(
            f"ShareLimitModification: pair={ctx.pair_id} candidates={len(candidates)} "
            f"adjusted={len(adjusted_candidates)}"
        )
        return True

    def _adjust_candidate(
        self,
        portfolio,
        pair_id: str,
        candidate: dict,
        idx: int,
        max_leg_share: float,
    ) -> dict | None:
        legs = candidate.get("legs") or []
        if not legs:
            return None

        base_share = _candidate_base_share(candidate)
        requested_by_leg = []
        remaining_values = []
        scale = 1.0
        # #260:丢弃 candidate 必须留痕 —— 单机会路径对相同条件有 warning(见 `execute` 内
        # "missing qty/share_if_wins, clear legs"),这里原本两处静默 `return None`,
        # 导致候选凭空消失、`CandiSelectAction` 从缩小的集合里选而无从追查。
        for leg in legs:
            venue = str(leg.get("venue", "")).upper()
            role = str(leg.get("role", ""))
            if not venue or not role:
                _LOG.warning(
                    f"ShareLimitModification: pair={pair_id} candidate={idx} "
                    f"leg={leg.get('instrument_id')} missing venue/role, drop candidate",
                )
                return None

            requested_share = _leg_share_if_wins(leg, venue)
            if requested_share is None or requested_share <= 0:
                _LOG.warning(
                    f"ShareLimitModification: pair={pair_id} candidate={idx} "
                    f"leg={leg.get('instrument_id')} missing qty/share_if_wins, drop candidate",
                )
                return None

            if is_decimal_odds_venue(venue):
                remaining = self._decimal_remaining(portfolio, pair_id, venue, role, max_leg_share)
            else:
                remaining = self._probability_remaining(portfolio, pair_id, venue, role, max_leg_share)
            if remaining <= 0:
                # 额度用满是**常态**(单机会路径同条件打 info)。candidate 路径每轮可能命中多次,
                # 故降为 DEBUG:留痕可查,但不刷屏。
                _LOG.debug(
                    f"ShareLimitModification: pair={pair_id} candidate={idx} "
                    f"venue={venue} role={role} remaining={remaining:.4f} <= 0, drop candidate",
                )
                return None
            scale = min(scale, remaining / requested_share)
            remaining_values.append(remaining)
            requested_by_leg.append((leg, requested_share))

        if scale <= 0:
            return None

        adjusted = deepcopy(candidate)
        adjusted_legs = _adjust_legs(requested_by_leg, scale)

        adjusted["legs"] = adjusted_legs
        adjusted["share_limit_scale"] = scale
        adjusted["adjusted_share"] = base_share * scale if base_share > 0 else min(
            leg["share_if_wins"] for leg in adjusted_legs
        )
        adjusted.setdefault("candidate_index", idx)
        return adjusted

    def _probability_remaining(self, portfolio, pair_id: str, venue: str, role: str, max_leg_share: float) -> float:
        """Probability venue:单腿独立检查。"""
        shares = portfolio.outcome_shares_for_venue(pair_id, venue.lower(), None)
        current = shares.get(role, 0.0)
        return max_leg_share - current

    def _decimal_remaining(self, portfolio, pair_id: str, venue: str, role: str, max_leg_share: float) -> float:
        """Decimal odds venue:按二元 outcome 净额计算 remaining。

        OE/SE 平台自动对冲，margin 按净敞口计算；outcome 名称统一为 yes/no，
        但算法只依赖“恰好两个互斥 outcome”，不硬编码名称。
        """
        shares = portfolio.outcome_shares_for_venue(pair_id, venue.lower(), None)
        outcomes = tuple(shares)
        if role not in shares or len(outcomes) != 2:
            return max_leg_share - shares.get(role, 0.0)
        opposite = next(outcome for outcome in outcomes if outcome != role)
        merged = max(0.0, shares.get(role, 0.0) - shares.get(opposite, 0.0))
        return max_leg_share - merged

    def _configured_max_leg_share(self, ctx: EvalContext) -> float | None:
        if self._max_leg_share is not None:
            return self._max_leg_share
        value = (ctx.strategy_defaults or {}).get("max_leg_share")
        return float(value) if value is not None else None


def _different_game_position_outcomes(
    ctx: EvalContext,
    *,
    position_tp: bool = False,
    break_tp: int | None = None,
) -> set[str]:
    current_score = _current_score_key(ctx)
    if current_score is None:
        return set()
    require_break = break_tp is not None
    if require_break and len(current_score) != break_tp:
        return set()
    if position_tp or require_break:
        game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
        state = ctx.sports_store.get(game_id)
        first_serve = str(getattr(state, "first_serve", "") or "").lower()
        set_games = ctx.set_games
        current_advantage = _score_advantage(current_score, set_games, first_serve)
        if current_advantage is None or (require_break and current_advantage[1] is None):
            return set()
    outcomes = set()
    for position in pair_positions(ctx):
        opening_score = _opening_score_key(ctx, position)
        if opening_score is None or opening_score == current_score:
            continue
        if require_break and (
            not same_set(opening_score, current_score)
            or any(
                current < opening
                for current, opening in zip(current_score[-1][:2], opening_score[-1][:2], strict=True)
            )
        ):
            continue
        size = object_value(position.quantity)
        if size is None:
            continue
        instrument_id = position.instrument_id
        outcome = outcome_for_position(
            venue_id_from_instrument_id(instrument_id),
            ("yes", "no"),
            selection_role=None,
            claim=instrument_info(ctx, instrument_id).get("claim"),
            position_side=position.side,
            size=abs(size),
        )
        if outcome is None:
            continue
        if position_tp or require_break:
            opening_advantage = _score_advantage(opening_score, set_games, first_serve)
            # 二元网球的 YES 对应主方。经济方向已包含 OE SHORT 的反转。
            direction = 1 if outcome == "yes" else -1
            if opening_advantage is None:
                continue
            # 同盘的历史盘比分完全一致,累计净破发之差即本盘增量。
            if require_break:
                if (current_advantage[1] - opening_advantage[1]) * direction <= 0:
                    continue
            elif not any(
                (current - opening) * direction > 0
                for current, opening in zip(current_advantage, opening_advantage, strict=True)
                if current is not None and opening is not None
            ):
                continue
        outcomes.add(outcome)
    return outcomes


def _score_advantage(score, set_games: int, first_serve: str) -> tuple[int, int | None] | None:
    """计算相对客方的主方净赢盘和净破发。"""
    net_sets = net_breaks = total_games = 0
    tiebreak = tennis_tiebreak_at(set_games)
    for index, (home, away, _, _) in enumerate(score):
        completed = tennis_set_complete(home, away, set_games)
        if completed:
            net_sets += 1 if home > away else -1
        elif index < len(score) - 1:
            return None
        # 抢七决定局影响下一盘的发球顺序。净破发只统计普通局。
        tiebreak_won_by_home = home == tiebreak + 1 and away == tiebreak
        tiebreak_won_by_away = away == tiebreak + 1 and home == tiebreak
        regular_games = home + away - int(tiebreak_won_by_home or tiebreak_won_by_away)
        home_serves_first = (first_serve == "home") == (total_games % 2 == 0)
        home_service_games = (regular_games + int(home_serves_first)) // 2
        net_breaks += home - int(tiebreak_won_by_home) - home_service_games
        total_games += home + away
    return net_sets, net_breaks if first_serve in {"home", "away"} else None


def _normalize_opposite_position(raw: dict | bool) -> dict[str, bool | int | None]:
    if isinstance(raw, bool):
        raw = {"enable": raw}
    if not isinstance(raw, dict):
        raise ValueError("share_limit: opposite_position must be a boolean or an object")
    params = {"enable": False, "different_game": False, "position_tp": False, "position_tp_reverse": False}
    unknown = set(raw) - params.keys() - {"break_tp"}
    if unknown:
        raise ValueError(f"share_limit: opposite_position has unknown fields: {sorted(unknown)}")
    for name in params:
        value = raw.get(name, False)
        if not isinstance(value, bool):
            raise ValueError(f"share_limit: opposite_position.{name} must be a boolean")
        params[name] = value
    break_tp = raw.get("break_tp")
    if "break_tp" in raw and (type(break_tp) is not int or break_tp < 1):
        raise ValueError("share_limit: opposite_position.break_tp must be a positive integer")
    return {**params, "break_tp": break_tp}


def _normalize_current_order_gate(raw: dict | None) -> dict[str, bool]:
    if raw is None:
        return {"enable": False, "ignore_start_price": False}
    if not isinstance(raw, dict):
        raise ValueError("share_limit: current_order_gate must be an object")
    unknown = set(raw) - {"enable", "ignore_start_price"}
    if unknown:
        raise ValueError(
            f"share_limit: current_order_gate has unknown fields: {sorted(unknown)}",
        )
    enable = raw.get("enable", False)
    ignore_start_price = raw.get("ignore_start_price", False)
    if not isinstance(enable, bool):
        raise ValueError("share_limit: current_order_gate.enable must be a boolean")
    if not isinstance(ignore_start_price, bool):
        raise ValueError(
            "share_limit: current_order_gate.ignore_start_price must be a boolean",
        )
    return {
        "enable": enable,
        "ignore_start_price": ignore_start_price,
    }


def _was_submitted(order) -> bool:
    return int(getattr(order, "ts_submitted", 0) or 0) > 0


_CLOSED_ORDER_STATUSES = {
    "CANCELED",
    "DENIED",
    "EXPIRED",
    "FILLED",
    "REJECTED",
}


def _is_active_order(order) -> bool:
    closed = getattr(order, "is_closed", None)
    if callable(closed):
        closed = closed()
    if isinstance(closed, bool):
        return not closed
    status = getattr(order, "status", None)
    status_name = str(getattr(status, "name", status) or "").upper()
    return status_name not in _CLOSED_ORDER_STATUSES


def _candidate_base_share(candidate: dict) -> float:
    for key in ("base_share", "share", "target_share"):
        value = candidate.get(key)
        if value is not None:
            return float(value)
    shares = [
        float(leg["share_if_wins"])
        for leg in candidate.get("legs", [])
        if leg.get("share_if_wins") is not None
    ]
    return min(shares) if shares else 0.0


def _leg_share_if_wins(leg: dict, venue: str) -> float | None:
    if leg.get("share_if_wins") is not None:
        return float(leg["share_if_wins"])
    if leg.get("qty") is not None:
        qty = float(leg["qty"])
        if is_decimal_odds_venue(venue):
            return qty * float(leg.get("price", 0.0))
        return qty
    return None


def _adjust_legs(requested_by_leg: list[tuple[dict, float]], scale: float) -> list[dict]:
    adjusted_legs = []
    for leg, requested_share in requested_by_leg:
        venue = str(leg.get("venue", "")).upper()
        price = float(leg.get("price", 0.0))
        new_leg = deepcopy(leg)
        new_share = requested_share * scale
        new_leg["share_if_wins"] = new_share
        if "qty" in new_leg:
            new_leg["qty"] = float(new_leg["qty"]) * scale
        elif is_decimal_odds_venue(venue):
            new_leg["qty"] = new_share / price if price > 0 else 0.0
        else:
            new_leg["qty"] = new_share
        if "cost" in new_leg:
            new_leg["cost"] = float(new_leg["cost"]) * scale
        return_leg = new_leg
        adjusted_legs.append(return_leg)
    return adjusted_legs
