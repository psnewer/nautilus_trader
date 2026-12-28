"""按球员历史或首次赛中评估预测本场策略收益。"""

from __future__ import annotations

from math import isfinite

import numpy as np

from src.arbitrage.common.venues import ORBITEXCH
from src.arbitrage.common.venues import POLYMARKET
from src.arbitrage.strategy.enjure import normalize_stage


PLAYER = "player_recent_revert"
MARKET = "first_frame_market_profit"
SIGNAL = "first_frame_signal_profit"
STAGES = ("final", "main_first_two", "main_later", "other", "qualifying_first", "qualifying_later")
MARKET_SIZE = 1 + len(STAGES) + 7
SIGNAL_SIZE = 7
EMPTY_SIGNAL = (0.0,) * SIGNAL_SIZE


def initialize(params, _strategy_ids):
    if set(params) != {"strategy_ids"} or len(params.get("strategy_ids", ())) < 2:
        raise ValueError("match decision requires decision.params.strategy_ids with at least two candidates")
    return {}


def players(pair_id):
    return frozenset(pair_id.split("|")[1:3])


def _favorite(quotes):
    values = tuple(quotes)
    if len(values) != 2 or any(value is None or value <= 0 for value in values):
        return 0.5
    return max(values) / sum(values)


def market_features(stage, books, start_prices, score):
    """用双边报价归一化后的最大概率表达强弱。"""
    stage = normalize_stage(stage)
    pm = [books.get((POLYMARKET, side), (None, None)) for side in ("yes", "no")]
    oe = [books.get((ORBITEXCH, side), (None, None)) for side in ("yes", "no")]
    spread = sum(ask - bid for bid, ask in pm if bid is not None and ask is not None)
    start = start_prices or {}
    return (
        1.0, *(float(stage == value) for value in STAGES),
        (_favorite(ask for _, ask in pm) - 0.5) * 4,
        (_favorite(start.values()) - 0.5) * 4,
        float(not start), spread * 10,
        (_favorite(ask for _, ask in oe) - 0.5) * 4,
        float(all(ask for _, ask in oe)), float(bool(score)),
    )


def outcome_key(role):
    return {"home": "yes", "away": "no"}.get(role, role)


def signal_features(plan, quote_for, share):
    """取策略树中的首个 PM 买单计划及当前帧的预计吃单费。"""
    if plan is not None:
        for order in plan.orders:
            spec = order.spec
            if str(order.venue).upper() != POLYMARKET or spec["side"] != "BUY":
                continue
            ask, rate = quote_for(spec["instrument_id"])
            limit, qty = float(spec["price"]), float(spec["qty"])
            take = ask is not None and not spec.get("post_only", False) and limit >= ask
            fee = qty * rate * ask * (1 - ask) if take else 0.0
            return (
                1.0, (limit - 0.5) * 4, qty / share - 1, float(take),
                float(limit > 0.5), fee * 10, float(outcome_key(str(order.role).lower()) == "yes"),
            )
    return EMPTY_SIGNAL


class MatchDecisionState:
    """每条 binding 保留未结算的特征和训练所需的统计。"""

    def __init__(self, kind, candidates):
        self.kind = kind
        self.candidates = candidates
        self.history = ()
        self.pending = {}
        self.models = {}
        if kind != PLAYER:
            size = MARKET_SIZE + (SIGNAL_SIZE if kind == SIGNAL else 0)
            self.regularizer = np.eye(size) * (50.0 if kind == SIGNAL else 10.0)
            self.models = {sid: (np.zeros((size, size)), np.zeros(size)) for sid in candidates}

    def coefficients(self):
        return {sid: np.linalg.solve(xx + self.regularizer, xy) for sid, (xx, xy) in self.models.items()}

    def select(self, game_id, pair_id, default, market, signals, coefficients=None):
        if self.kind == PLAYER:
            names = players(pair_id)
            scores = dict.fromkeys(self.candidates, 0.0)
            found = False
            for rank, (members, profits) in enumerate(reversed(self.history)):
                if names.isdisjoint(members):
                    continue
                found = True
                for sid, profit in profits.items():
                    scores[sid] += profit * (1 - rank / 100)
            return (self._best(scores, default, min), PLAYER) if found else (default, "match_warmup")

        features = {
            sid: np.array((*market, *signals.get(sid, EMPTY_SIGNAL)) if self.kind == SIGNAL else market)
            for sid in self.candidates
        }
        self.pending[game_id] = features
        scores = {
            sid: float(features[sid] @ beta)
            for sid, beta in (self.coefficients() if coefficients is None else coefficients).items()
        }
        return self._best(scores, default, max), self.kind

    @staticmethod
    def _best(scores, default, select):
        value = select(scores.values())
        return default if scores[default] == value else select(scores, key=scores.__getitem__)

    def settle(self, outcome, stats):
        features = self.pending.pop(outcome.game_id, None)
        profits = {sid: getattr(stats.get(sid), "match_profit", None) for sid in self.candidates}
        if not all(profit is not None and isfinite(profit) for profit in profits.values()):
            return
        profits = {sid: float(profit) for sid, profit in profits.items()}
        if self.kind == PLAYER:
            names = frozenset(name for pair, _, _ in outcome.scopes if pair for name in players(pair))
            self.history = (*self.history[-99:], (names, profits))
        elif features is not None:
            for sid, (xx, xy) in self.models.items():
                x = features[sid]
                xx *= 0.97
                xx += np.outer(x, x)
                xy *= 0.97
                xy += x * profits[sid]
