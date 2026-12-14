"""VenueReplaceAction —— 将执行腿替换为 Polymarket 腿。"""

from __future__ import annotations

import logging
import math
import random
import re
from copy import deepcopy
from numbers import Real

from nautilus_trader.model.identifiers import InstrumentId
from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.venues import POLYMARKET
from src.arbitrage.common.venues import leg_economics
from src.arbitrage.common.venues import qty_from_share
from src.arbitrage.strategy.checks.quote_legs import VALID_OUTCOMES
from src.arbitrage.strategy.checks.quote_legs import pair_instrument_ids
from src.arbitrage.strategy.checks.quote_legs import quote_legs_by_outcome
from src.arbitrage.strategy.competition_tier import lower_tier_oe_competition
from src.arbitrage.strategy.condition import Action
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.leg_plan import object_value


_LOG = logging.getLogger(__name__)
_RANDOM = random.SystemRandom()


class VenueReplaceAction(Action):
    """
    把非 PM 腿替换为同 pair、同 outcome 的 PM 路由腿。

    candidate 本质就是包了元数据的 legs 数组,`ctx.scratch["legs"]` 则是裸 legs 数组;两种
    表示的承重内容都是 legs,故 `legs` / `candidates` / candi_select 之后的
    `selected_candidate` 三种输入形态都支持。

    `pm_price`(默认真)决定替换后 PM 腿的下单价:
      - **不存在 / True**:用 PM 报价腿自身概率(= PM best_ask 隐含概率,PM 实时价);
      - **存在且 False**:沿用原腿的 committed `prob`(两 venue 共享 outcome 概率,不看 PM 实时价)。
    `pm_gate=true` 在替换或反转前只保留原始 PM 腿，`false` 只保留原始非 PM 腿。
    缺失时跳过这道过滤。保留的非 PM 腿继续走 PM 替换。
    `tier_ignore=true` 且 OE 原始 competition 属于 Challenger/WTA/UTR/ITF 时清空本 pair
    的执行腿/候选,阻止低级别赛事继续下单;缺失或 `false` 不增加该门控。
    `convert=true` 时,已经是 PM
    的输入腿改为对手 outcome,并直接使用对手 PM 实时价;
    `pm_price` 对原生 PM 输入腿不起作用。非 PM 输入仍替换为同 outcome PM 腿。
    `convert` 未命中时,`attitude=true` 可在原 outcome PM bid <= start_price 时反转,
    `deviate_convert=true` 可在 bid 位于 `[1.2xstart_price,1.3xstart_price]` 时反转;
    两者均仅在原 outcome 存在 start_price 且完整 PM ask 向量概率和位于 `[0.98,1.02]` 时生效。
    `set_exempt=N` 且当前 sports period 明确为 `SN` 时,上述三种反转都不命中;
    非 PM 腿仍默认替换为同 outcome PM 腿。
    `random_convert=P` 在上述处理完成后,对未命中 `convert` 的最终腿独立按概率 P
    再反转一次;缺失或 0 不增加随机反转,命中 `set_exempt` 时同样豁免。
    `first_mayor_reverse=true` 时，在上述反转之后将从未持仓的 pair 的高价方向切到低价方向。
    方向按双边 start_price 比较，下单价取目标方向的 PM 实时 ask。命中 `set_exempt` 时同样豁免。
    `second_mayor=true` 时，曾持仓且当前空仓的 pair 只保留最终方向的 start_price 严格较高的买入腿。
    缺 start_price 时跳过动态反转。若命中 second_mayor 仓位条件，则拦下买入。
    PM 是 probability venue,qty=share(不随价缩放);price/prob/cost 按所选价重算。
    """

    def __init__(
        self,
        pm_price: bool | None = None,
        pm_gate: bool | None = None,
        convert: bool | None = None,
        deviate_convert: bool | None = None,
        attitude: bool | None = None,
        tier_ignore: bool | None = None,
        set_exempt: int | None = None,
        random_convert: float | None = None,
        first_mayor_reverse: bool = False,
        second_mayor: bool = False,
    ) -> None:
        if pm_price is not None and not isinstance(pm_price, bool):
            raise ValueError("pm_price must be a boolean")
        if pm_gate is not None and not isinstance(pm_gate, bool):
            raise ValueError("pm_gate must be a boolean")
        if convert is not None and not isinstance(convert, bool):
            raise ValueError("convert must be a boolean")
        if deviate_convert is not None and not isinstance(deviate_convert, bool):
            raise ValueError("deviate_convert must be a boolean")
        if attitude is not None and not isinstance(attitude, bool):
            raise ValueError("attitude must be a boolean")
        if tier_ignore is not None and not isinstance(tier_ignore, bool):
            raise ValueError("tier_ignore must be a boolean")
        if not isinstance(first_mayor_reverse, bool):
            raise ValueError("first_mayor_reverse must be a boolean")
        if not isinstance(second_mayor, bool):
            raise ValueError("second_mayor must be a boolean")
        if set_exempt is not None and (
            isinstance(set_exempt, bool) or not isinstance(set_exempt, int) or set_exempt <= 0
        ):
            raise ValueError("set_exempt must be a positive integer")
        if random_convert is not None and (
            isinstance(random_convert, bool)
            or not isinstance(random_convert, Real)
            or not math.isfinite(float(random_convert))
            or not 0 <= float(random_convert) <= 1
        ):
            raise ValueError("random_convert must be a finite number in [0, 1]")
        # 不存在或 True → 用 PM 实时价;仅显式 False 保留旧逻辑(用原 OE/SE prob)。
        self._use_pm_price = pm_price is None or pm_price
        self._pm_gate = pm_gate
        self._convert = bool(convert)
        self._tier_ignore = bool(tier_ignore)
        self._deviate_convert = bool(deviate_convert)
        self._attitude = bool(attitude)
        self._set_exempt = set_exempt
        self._random_convert = float(random_convert or 0.0)
        self._first_mayor_reverse = first_mayor_reverse
        self._second_mayor = second_mayor

    async def execute(self, ctx: EvalContext) -> None:
        if ctx.scratch.get("cancel_pair_orders"):
            return

        if self._pm_gate is not None:
            _apply_pm_gate(ctx, keep_pm=self._pm_gate)

        lower_tier_competition = (
            lower_tier_oe_competition(ctx) if self._tier_ignore else None
        )
        if lower_tier_competition is not None:
            _LOG.info(
                f"VenueReplace: pair={ctx.pair_id} tier_ignore hit "
                f"oe_competition={lower_tier_competition!r}; clear execution candidates",
            )
            _clear_execution_candidates(ctx)
            return

        set_exempt_hit = _set_exempt_hit(ctx, self._set_exempt)
        convert = self._convert and not set_exempt_hit
        deviate_convert = self._deviate_convert and not set_exempt_hit
        attitude = self._attitude and not set_exempt_hit
        random_convert = self._random_convert if not set_exempt_hit else 0.0
        if set_exempt_hit:
            _LOG.info(
                f"VenueReplace: pair={ctx.pair_id} set_exempt={self._set_exempt} hit; "
                "skip convert/attitude/deviate_convert/random_convert/first_mayor_reverse",
            )

        pm_legs = _polymarket_legs_by_outcome(ctx)
        first_reverse_enabled = self._first_mayor_reverse and not set_exempt_hit
        use_dynamic_prices = deviate_convert or attitude
        pm_bids = _polymarket_bids_by_outcome(ctx, pm_legs) if use_dynamic_prices else {}
        start_prices = (
            _start_prices(ctx)
            if use_dynamic_prices or first_reverse_enabled or self._second_mayor
            else {}
        )
        first_reverse_outcome = (
            _first_reverse_outcome(ctx, pm_legs, start_prices)
            if first_reverse_enabled
            else None
        )
        allowed_buy_outcomes = (
            _second_mayor_buy_outcomes(ctx, start_prices)
            if self._second_mayor
            else None
        )

        selected = ctx.scratch.get("selected_candidate")
        if isinstance(selected, dict):
            if selected.get("cancel_pair_orders"):
                return
            replaced = _replace_candidate(
                selected,
                pm_legs,
                ctx.pair_id,
                self._use_pm_price,
                convert,
                deviate_convert,
                attitude,
                pm_bids,
                start_prices,
                random_convert,
                first_reverse_outcome,
                allowed_buy_outcomes,
            )
            if replaced is None:
                ctx.scratch["selected_candidate"] = {}
                ctx.scratch["legs"] = []
                return
            ctx.scratch["selected_candidate"] = replaced
            ctx.scratch["legs"] = replaced["legs"]
            return

        if "candidates" in ctx.scratch:
            ctx.scratch["candidates"] = _replace_candidates(
                ctx.scratch.get("candidates"),
                pm_legs,
                ctx.pair_id,
                self._use_pm_price,
                convert,
                deviate_convert,
                attitude,
                pm_bids,
                start_prices,
                random_convert,
                first_reverse_outcome,
                allowed_buy_outcomes,
            )
            return

        legs = ctx.scratch.get("legs")
        if not legs:
            return
        replaced = _replace_legs(
            legs,
            pm_legs,
            ctx.pair_id,
            self._use_pm_price,
            convert,
            deviate_convert,
            attitude,
            pm_bids,
            start_prices,
            random_convert,
            first_reverse_outcome,
            allowed_buy_outcomes,
        )
        ctx.scratch["legs"] = replaced or []


def _polymarket_legs_by_outcome(ctx: EvalContext) -> dict[str, dict]:
    result = {}
    for outcome, legs in quote_legs_by_outcome(ctx).items():
        pm_legs = [leg for leg in legs if str(leg.get("venue", "")).upper() == POLYMARKET]
        if pm_legs:
            result[outcome] = min(
                pm_legs,
                key=lambda leg: (float(leg["prob"]), str(leg["instrument_id"])),
            )
    return result


def _first_reverse_outcome(
    ctx: EvalContext,
    pm_legs: dict[str, dict],
    start_prices: dict[str, float],
) -> str | None:
    outcome = _higher_start_price_outcome(start_prices)
    if outcome is None or _opposite_outcome(outcome) not in pm_legs:
        return None

    instrument_ids = pair_instrument_ids(ctx)
    if ctx.cache is None or not instrument_ids or _has_position_history(ctx, instrument_ids):
        return None
    return outcome


def _second_mayor_buy_outcomes(ctx: EvalContext, start_prices: dict[str, float]) -> set[str] | None:
    instrument_ids = pair_instrument_ids(ctx)
    if ctx.cache is None or not instrument_ids:
        return None
    if any(ctx.cache.positions_open(instrument_id=instrument_id) for instrument_id in instrument_ids):
        return None
    if not _has_position_history(ctx, instrument_ids):
        return None
    outcome = _higher_start_price_outcome(start_prices)
    return {outcome} if outcome is not None else set()


def _higher_start_price_outcome(start_prices: dict[str, float]) -> str | None:
    yes = _positive_float(start_prices.get("yes"))
    no = _positive_float(start_prices.get("no"))
    if yes is None or no is None or yes == no:
        return None
    return "yes" if yes > no else "no"


def _has_position_history(ctx: EvalContext, instrument_ids: tuple[InstrumentId, ...]) -> bool:
    for instrument_id in instrument_ids:
        if ctx.cache.positions(instrument_id=instrument_id):
            return True
        # 成交记录也能识别已经平仓且仓位对象已清理的场次，回放使用同一路径。
        if any(
            (object_value(getattr(order, "filled_qty", None)) or 0) > 0
            for order in ctx.cache.orders(instrument_id=instrument_id) or ()
        ):
            return True
    return False


def _clear_execution_candidates(ctx: EvalContext) -> None:
    if "selected_candidate" in ctx.scratch:
        ctx.scratch["selected_candidate"] = {}
    if "candidates" in ctx.scratch:
        ctx.scratch["candidates"] = []
    if "legs" in ctx.scratch:
        ctx.scratch["legs"] = []


def _apply_pm_gate(ctx: EvalContext, *, keep_pm: bool) -> None:
    selected = ctx.scratch.get("selected_candidate")
    if isinstance(selected, dict):
        if selected.get("cancel_pair_orders"):
            return
        filtered = dict(selected)
        filtered["legs"] = _filter_legs_by_pm_venue(ctx, selected.get("legs"), keep_pm)
        ctx.scratch["selected_candidate"] = filtered
        ctx.scratch["legs"] = filtered["legs"]
        return

    if "candidates" in ctx.scratch:
        candidates = []
        for candidate in ctx.scratch.get("candidates") or ():
            if not isinstance(candidate, dict):
                continue
            if candidate.get("cancel_pair_orders"):
                candidates.append(candidate)
                continue
            legs = _filter_legs_by_pm_venue(ctx, candidate.get("legs"), keep_pm)
            if not legs:
                continue
            filtered = dict(candidate)
            filtered["legs"] = legs
            candidates.append(filtered)
        ctx.scratch["candidates"] = candidates
        return

    if isinstance(ctx.scratch.get("legs"), list):
        ctx.scratch["legs"] = _filter_legs_by_pm_venue(ctx, ctx.scratch["legs"], keep_pm)


def _filter_legs_by_pm_venue(ctx: EvalContext, legs, keep_pm: bool) -> list[dict]:
    result = []
    for leg in legs if isinstance(legs, list) else ():
        if not isinstance(leg, dict):
            continue
        venue = str(leg.get("venue") or "").upper()
        if venue and (venue == POLYMARKET) == keep_pm:
            result.append(leg)
            continue
        _LOG.info(
            f"VenueReplace[pm_gate]: pair={ctx.pair_id} "
            f"keep_pm={keep_pm} drop leg={leg.get('instrument_id')} venue={leg.get('venue')}",
        )
    return result


def _polymarket_bids_by_outcome(
    ctx: EvalContext,
    pm_legs: dict[str, dict],
) -> dict[str, float]:
    result = {}
    for outcome, leg in pm_legs.items():
        try:
            instrument_id = InstrumentId.from_str(str(leg["instrument_id"]))
            book = ctx.cache.order_book(instrument_id)
            fn = getattr(book, "best_bid_price", None)
            value = fn() if callable(fn) else None
            bid = float(value) if value is not None else None
        except (KeyError, TypeError, ValueError):
            bid = None
        if bid is not None and 0 < bid < 1:
            result[outcome] = bid
    return result


def _start_prices(ctx: EvalContext) -> dict[str, float]:
    state = PairPriceStore(ctx.cache).get(ctx.pair_id) if ctx.cache is not None else None
    return dict(state.start_price) if state is not None else {}


def _set_exempt_hit(ctx: EvalContext, set_exempt: int | None) -> bool:
    if set_exempt is None or ctx.sports_store is None or ctx.pair_registry is None:
        return False
    game_id = ctx.pair_registry.game_id_for_pair(ctx.pair_id)
    if game_id is None:
        return False
    state = ctx.sports_store.get(game_id)
    period = str(getattr(state, "period", "") or "").strip()
    match = re.fullmatch(r"S([1-9]\d*)", period, flags=re.IGNORECASE)
    return match is not None and int(match.group(1)) == set_exempt


def _replace_candidate(
    candidate: dict,
    pm_legs: dict[str, dict],
    pair_id: str,
    use_pm_price: bool,
    convert: bool,
    deviate_convert: bool,
    attitude: bool,
    pm_bids: dict[str, float],
    start_prices: dict[str, float],
    random_convert: float,
    first_reverse_outcome: str | None,
    allowed_buy_outcomes: set[str] | None,
) -> dict | None:
    if candidate.get("cancel_pair_orders"):
        return deepcopy(candidate)
    replaced_legs = _replace_legs(
        candidate.get("legs") or [],
        pm_legs,
        pair_id,
        use_pm_price,
        convert,
        deviate_convert,
        attitude,
        pm_bids,
        start_prices,
        random_convert,
        first_reverse_outcome,
        allowed_buy_outcomes,
    )
    if replaced_legs is None:
        return None
    replaced = deepcopy(candidate)
    replaced["legs"] = replaced_legs
    return replaced


def _replace_candidates(
    candidates,
    pm_legs: dict[str, dict],
    pair_id: str,
    use_pm_price: bool,
    convert: bool,
    deviate_convert: bool,
    attitude: bool,
    pm_bids: dict[str, float],
    start_prices: dict[str, float],
    random_convert: float,
    first_reverse_outcome: str | None,
    allowed_buy_outcomes: set[str] | None,
) -> list[dict]:
    if not isinstance(candidates, list):
        _LOG.warning(f"VenueReplace: pair={pair_id} candidates is not list, clear")
        return []
    result = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        replaced = _replace_candidate(
            candidate,
            pm_legs,
            pair_id,
            use_pm_price,
            convert,
            deviate_convert,
            attitude,
            pm_bids,
            start_prices,
            random_convert,
            first_reverse_outcome,
            allowed_buy_outcomes,
        )
        if replaced is not None:
            result.append(replaced)
    return result


def _replace_legs(
    legs: list[dict],
    pm_legs: dict[str, dict],
    pair_id: str,
    use_pm_price: bool,
    convert: bool,
    deviate_convert: bool,
    attitude: bool,
    pm_bids: dict[str, float],
    start_prices: dict[str, float],
    random_convert: float,
    first_reverse_outcome: str | None,
    allowed_buy_outcomes: set[str] | None,
) -> list[dict] | None:
    if not legs:
        return None
    result = []
    for leg in legs:
        venue = str(leg.get("venue", "")).upper()
        source_outcome = str(leg.get("claim") or leg.get("role") or "").lower()
        convert_target_leg = convert and venue == POLYMARKET
        dynamic_convert = (
            not convert_target_leg
            and _should_dynamic_convert(
                source_outcome,
                pm_legs,
                pm_bids,
                start_prices,
                deviate_convert=deviate_convert,
                attitude=attitude,
            )
        )
        existing_flip = convert_target_leg or dynamic_convert
        outcome = _opposite_outcome(source_outcome) if existing_flip else source_outcome
        random_flip = False
        if not convert_target_leg and random_convert > 0 and outcome in VALID_OUTCOMES:
            sample = _RANDOM.random()
            random_flip = sample < random_convert
            final_outcome = _opposite_outcome(outcome) if random_flip else outcome
            _LOG.info(
                f"VenueReplace random_convert: pair={pair_id} probability={random_convert} "
                f"sample={sample} hit={random_flip} outcome={outcome}->{final_outcome}",
            )
            outcome = final_outcome
        first_flip = first_reverse_outcome is not None and outcome == first_reverse_outcome
        if first_flip:
            outcome = _opposite_outcome(outcome)
            _LOG.info(
                f"VenueReplace first_mayor_reverse: pair={pair_id} "
                f"outcome={first_reverse_outcome}->{outcome}",
            )
        keep_original = venue == POLYMARKET and not existing_flip and not random_flip and not first_flip
        if (
            allowed_buy_outcomes is not None
            and outcome not in allowed_buy_outcomes
            and (not keep_original or str(leg.get("side") or "BUY").upper() == "BUY")
        ):
            _LOG.info(f"VenueReplace second_mayor: pair={pair_id} drop buy outcome={outcome}")
            continue
        if keep_original:
            result.append(deepcopy(leg))
            continue

        share = _share_if_wins(leg)
        pm_leg = pm_legs.get(outcome)
        if outcome not in VALID_OUTCOMES or share is None or share <= 0 or pm_leg is None:
            _LOG.warning(
                f"VenueReplace: pair={pair_id} leg={leg.get('instrument_id')} "
                f"cannot replace outcome={outcome!r} share={share!r}, drop group",
            )
            return None

        replacement = deepcopy(pm_leg)
        # use_pm_price=True(默认):用 PM 报价腿概率(PM 实时 ask);False:用原腿共享 `prob`。
        # PM 是 probability venue,price 即概率;qty=share(不缩放),cost=share×prob。
        prob = _order_prob(leg, pm_leg, pair_id, use_pm_price or existing_flip or random_flip or first_flip)
        qty = qty_from_share(POLYMARKET, share, prob)
        replacement["price"] = prob
        replacement["prob"] = prob
        replacement["qty"] = qty
        replacement["share_if_wins"] = share
        replacement["cost"] = leg_economics(POLYMARKET, prob, qty).loss_if_loses
        result.append(replacement)
    return result or None


def _should_dynamic_convert(
    outcome: str,
    pm_legs: dict[str, dict],
    pm_bids: dict[str, float],
    start_prices: dict[str, float],
    *,
    deviate_convert: bool,
    attitude: bool,
) -> bool:
    if not deviate_convert and not attitude:
        return False
    asks = [_pm_quote_prob(pm_legs.get(role, {})) for role in VALID_OUTCOMES]
    if any(value is None for value in asks) or not 0.98 <= sum(asks) <= 1.02:
        return False
    if outcome not in VALID_OUTCOMES:
        return False
    bid = _positive_float(pm_bids.get(outcome))
    if bid is None:
        return False
    start = _positive_float(start_prices.get(outcome))
    if start is None:
        return False
    if attitude and bid <= start:
        return True
    return deviate_convert and 1.2 * start <= bid <= 1.3 * start


def _opposite_outcome(outcome: str) -> str:
    return "no" if outcome == "yes" else "yes" if outcome == "no" else ""


def _share_if_wins(leg: dict) -> float | None:
    value = leg.get("share_if_wins")
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _positive_float(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _pm_quote_prob(pm_leg: dict) -> float | None:
    return _positive_float(pm_leg.get("prob")) or _positive_float(pm_leg.get("price"))


def _order_prob(
    leg: dict,
    pm_leg: dict,
    pair_id: str,
    use_pm_price: bool,
) -> float:
    """PM 下单价的隐含概率。

    use_pm_price=True(默认):用 PM 报价腿概率(PM 实时 ask);缺报价时告警回退 0。
    use_pm_price=False:用原腿共享 `prob`(两 venue 共享 outcome 概率);裸腿无 committed
    价格时回退 PM 报价腿概率并告警。
    """
    if use_pm_price:
        pm_prob = _pm_quote_prob(pm_leg)
        if pm_prob is not None:
            return pm_prob
        _LOG.warning(
            f"VenueReplace: pair={pair_id} leg={leg.get('instrument_id')} "
            "missing PM quote prob, fallback 0",
        )
        return 0.0
    prob = _positive_float(leg.get("prob"))
    if prob is not None:
        return prob
    fallback = _pm_quote_prob(pm_leg)
    _LOG.warning(
        f"VenueReplace: pair={pair_id} leg={leg.get('instrument_id')} "
        f"missing prob, fallback to PM quote prob={fallback}",
    )
    return fallback if fallback is not None else 0.0
