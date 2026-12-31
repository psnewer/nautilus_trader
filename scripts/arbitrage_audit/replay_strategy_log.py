"""
用当前配置和真实策略树逐帧回放 nohup 日志。

该工具只做离线审计,不连接远端、不下真单。它把日志中的 MatchedPair、OBD、比分、
phase 与 first_serve 按原始时间顺序送入同一场次回放;比分/phase 复用生产
``SportsGameDataProcessor`` 的变化过滤、Store 和 PhaseStore,再使用生产
``evaluate_tree_to_plan`` 生成执行计划,并把 PM 订单交给
现有 ``PolymarketPaperExchange`` / ``PaperStore``。每场日志盘口逐帧喂给 paper matcher,
由同一套账本语义处理挂单、成交、撤单、余额与仓位。日志没有 L2 队列和完整 Risk 异步
上下文,输出只称“paper 模拟成交”,不是实盘成交。
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import gzip
import hashlib
import json
import logging
import math
import re
import sys
import tempfile
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from heapq import heappop
from heapq import heappush
from pathlib import Path
from types import SimpleNamespace


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from launchers.arb_node import register_builtin_checks_and_actions
from nautilus_trader.adapters.polymarket.common.parsing import calculate_commission
from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_PHASE
from nautilus_trader.adapters.polymarket.sports import SPORTS_CHANNEL_SCORE
from nautilus_trader.adapters.polymarket.sports import SportsGameDataFilter
from nautilus_trader.adapters.polymarket.sports import SportsGameDataProcessor
from nautilus_trader.adapters.polymarket.sports import SportsGameStateStore
from nautilus_trader.adapters.polymarket.sports import SportsGameUpdate
from nautilus_trader.model.enums import LiquiditySide
from src.arbitrage.common.pair_prices import PairPriceStore
from src.arbitrage.common.sports_phase import SportsPhaseStore
from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.paper.parallel import ParallelPaper
from src.arbitrage.paper.polymarket import PaperServerConfig
from src.arbitrage.paper.polymarket import PaperStore
from src.arbitrage.paper.polymarket import PolymarketPaperExchange
from src.arbitrage.risk.engine import ArbitrageLiveRiskEngine
from src.arbitrage.risk.portfolio import OutcomeExposure
from src.arbitrage.strategy import match_decisions
from src.arbitrage.strategy.checks.quote_legs import best_probabilities_by_outcome
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.condition import evaluate_tree_to_plan
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.consecutive_triggers import is_nonzero_current_set_draw
from src.arbitrage.strategy.consecutive_triggers import same_set
from src.arbitrage.strategy.consecutive_triggers import score_key
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore
from src.arbitrage.strategy.json_loader import build_strategy_registry


ANSI = re.compile(r"\x1b\[[0-9;]*m")
ISO_TS = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+)Z")
LOCAL_TS = re.compile(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),(\d{3})")
SCORE_RE = re.compile(
    r"Sports score updated: game=(\d+).*? score=(.*?) "
    r"period=([^ ]+) elapsed=.*? status=(.*)$",
)
PHASE_RE = re.compile(
    r"(?:Sports|Flashscore) phase updated: game=(\d+) phase=([^ ]+) source=([^ ]+)",
)
SERVE_RE = re.compile(
    r"Flashscore serve snapshot: game=(\d+).*?flashscore_score='([^']*)'.*?"
    r"stored_first_serve='(home|away)'.*?verified=True",
)
PMS_SERVE_RE = re.compile(
    r"PMS first serve stored: game=(\d+) score='([^']*)' first_serve='(home|away)'",
)
SCHEDULE_RE = re.compile(
    r"evaluate scheduled: pair_id=(Tennis\|.+?), sport=.*?, "
    r"event=([^,]+), order_books=(\[.*\])$",
)
SKIP_RE = re.compile(r"evaluate skipped: pair_id=(Tennis\|.+?), reason=pair_in_flight")
RESULT_RE = re.compile(r"Strategy evaluate result: pair_id=(Tennis\|.+?), arb_hit=")
REQUEST_ID_RE = re.compile(r", request_id=(\d+)(?:,|$)")
TREND_RE = re.compile(
    r"TrendGate: pair=(Tennis\|.+?) drop leg=.*? "
    r"outcome=([^ ]+) direction=([^ ]+)",
)
TREND_PRICE_RE = re.compile(r"Trend price updated: pair=(Tennis\|.+?) prices=(\{.*\})$")
START_PRICE_RE = re.compile(
    r"Start price (captured|updated at draw): pair=(Tennis\|.+?) "
    r"game=\d+ source=([^ ]+) prices=(\{.*\})$",
)
MATCH_OUTCOME_RE = re.compile(
    r"Match outcome confirmed: game=(\d+) winner=(home|away) "
    r"source=(\S+) event_id=\S+ scopes=(\(.*\))$",
)
TRADE_FRAME_MARKER = "Paper trade frame: "
MARKET_FRAME_MARKER = "Paper market frame: "
INSTRUMENT_IDS = {
    ("POLYMARKET", "yes"): "pmyes.POLYMARKET",
    ("POLYMARKET", "no"): "pmno.POLYMARKET",
    ("ORBITEXCH", "yes"): "oeyes.ORBITEXCH",
    ("ORBITEXCH", "no"): "oeno.ORBITEXCH",
    ("SHARPEXCH", "yes"): "seyes.SHARPEXCH",
    ("SHARPEXCH", "no"): "seno.SHARPEXCH",
}


def _open_text(path: Path):
    return (
        gzip.open(path, "rt", errors="replace")
        if path.suffix == ".gz"
        else path.open(errors="replace")
    )


def _timestamp_ns(line: str) -> int | None:
    match = ISO_TS.search(line)
    if match:
        whole, fraction = match.group(1).split(".")
        return int(datetime.fromisoformat(whole + "+00:00").timestamp()) * 1_000_000_000 + int(
            fraction[:9].ljust(9, "0"),
        )
    match = LOCAL_TS.search(line)
    if match:
        value = datetime.strptime(".".join(match.groups()), "%Y-%m-%d %H:%M:%S.%f").replace(
            tzinfo=timezone(timedelta(hours=8)),
        )
        return int(value.timestamp() * 1_000_000_000)
    return None


def _winner_from_score(score: str) -> str | None:
    yes_sets = no_sets = 0
    for token in str(score or "").split(","):
        match = re.match(r"\s*(\d+)\s*-\s*(\d+)", token)
        if match is None:
            continue
        left, right = map(int, match.groups())
        yes_sets += left > right
        no_sets += right > left
    if yes_sets >= 2 and yes_sets > no_sets:
        return "yes"
    if no_sets >= 2 and no_sets > yes_sets:
        return "no"
    return None


class _Instrument:
    def __init__(self, instrument_id: str, venue: str, outcome: str, competition: str):
        self.id = instrument_id
        self.info = {
            "claim": outcome,
            "selection_role": {"yes": "home", "no": "away"}.get(outcome, ""),
            "quote_claim": "yes",
            "venue": venue,
            "competition": competition,
            "competition_raw": competition,
        }
        self.competition_name = competition
        if venue in {"ORBITEXCH", "SHARPEXCH"} and outcome == "no":
            self.info["exec_instrument_id"] = INSTRUMENT_IDS[(venue, "yes")]
        self.min_quantity = 5.0 if venue == "POLYMARKET" else None
        self.max_quantity = None
        self.size_precision = 2
        self.price_precision = 3 if venue == "POLYMARKET" else 8


class _Book:
    def __init__(self, bid, ask):
        self._bid = bid
        self._ask = ask

    def best_bid_price(self):
        return self._bid

    def best_ask_price(self):
        return self._ask


@dataclass
class _Order:
    client_order_id: str
    instrument_id: str
    side: str
    price: float
    quantity: float
    venue: str
    role: str
    tags: list[str]
    ts_submitted: int
    status: str = "OPEN"
    filled_qty: float = 0.0
    position_id: str | None = None
    submit_score: str = ""
    submit_period: str = ""
    submit_phase: str = ""
    submit_event: str = ""
    trigger_ratio: str = ""
    fill_ts_ns: int | None = None
    fill_price: float | None = None
    fill_fee: float = 0.0
    fill_score: str = ""
    fill_period: str = ""
    cancel_ts_ns: int | None = None
    cancel_score: str = ""
    cancel_period: str = ""
    cancel_reason: str = ""
    source_tree: str = ""
    strategy_id: str = ""

    def is_closed(self) -> bool:
        return self.status in {"FILLED", "CANCELED", "DENIED", "REJECTED", "EXPIRED"}


@dataclass
class _Position:
    id: str
    instrument_id: str
    side: str
    quantity: float
    opening_order_id: str
    avg_px_open: float


class _Cache:
    def __init__(self, competition: str, tournament_name: str | None = None):
        self._competition = competition
        self._tournament_name = tournament_name or competition
        self._general = {}
        self._books = {}
        self._instruments = {}
        self._orders: list[_Order] = []
        self._positions: dict[str, _Position] = {}
        self._position_ids_by_order: dict[str, str] = {}

    def set_books(self, books):
        self._books = {}
        for item in books:
            venue = str(item["venue"]).upper()
            outcome = str(item["outcome"]).lower()
            instrument_id = INSTRUMENT_IDS.get((venue, outcome))
            if instrument_id is None:
                continue
            if instrument_id not in self._instruments:
                instrument = _Instrument(instrument_id, venue, outcome, self._competition)
                instrument.competition_name = self._tournament_name
                self._instruments[instrument_id] = instrument
            self._books[instrument_id] = _Book(item.get("best_bid"), item.get("best_ask"))

    def instrument(self, instrument_id):
        return self._instruments.get(str(instrument_id))

    def order_book(self, instrument_id):
        return self._books.get(str(instrument_id))

    def positions_open(self, instrument_id=None):
        values = [position for position in self._positions.values() if position.quantity > 1e-9]
        if instrument_id is None:
            return values
        return [
            position
            for position in values
            if str(position.instrument_id) == str(instrument_id)
        ]

    def positions(self, instrument_id=None):
        return self.positions_open(instrument_id=instrument_id)

    def orders_open(self, instrument_id=None):
        values = [order for order in self._orders if order.status == "OPEN"]
        if instrument_id is None:
            return values
        return [order for order in values if str(order.instrument_id) == str(instrument_id)]

    def orders(self, instrument_id=None):
        if instrument_id is None:
            return list(self._orders)
        return [
            order
            for order in self._orders
            if str(order.instrument_id) == str(instrument_id)
        ]

    def order(self, client_order_id):
        target = str(client_order_id)
        return next(
            (order for order in self._orders if order.client_order_id == target),
            None,
        )

    def position_id(self, client_order_id):
        return self._position_ids_by_order.get(str(client_order_id))

    def add_order(self, order: _Order) -> None:
        self._orders.append(order)
        if order.position_id is not None:
            self._position_ids_by_order[order.client_order_id] = order.position_id

    def position_for_instrument(self, instrument_id: str) -> _Position | None:
        position = self._positions.get(str(instrument_id))
        return position if position is not None and position.quantity > 1e-9 else None

    def get(self, key):
        return self._general.get(key)

    def add(self, key, value):
        self._general[key] = value

    def delete(self, key):
        self._general.pop(key, None)


class _Registry:
    def __init__(self, pair_id: str, game_id: int):
        self._pair_id = pair_id
        self._game_id = game_id

    def instrument_ids_for_pair(self, pair_id):
        return list(INSTRUMENT_IDS.values())

    def get(self, instrument_id):
        return self._pair_id

    def game_id_for_pair(self, pair_id):
        return self._game_id


class _Portfolio:
    def __init__(self, paper: _PaperReplay):
        self._paper = paper
        self._shares = {}

    def sync(self, cache: _Cache) -> None:
        self._shares = {}
        for position in cache.positions_open():
            instrument = cache.instrument(position.instrument_id)
            info = getattr(instrument, "info", None) or {}
            role = str(info.get("claim") or info.get("selection_role") or "").lower()
            venue = str(position.instrument_id).rsplit(".", 1)[-1].lower()
            if role:
                self._shares[(venue, role)] = float(position.quantity)

    def outcome_shares(self, pair_id, venue):
        result = {}
        for (stored_venue, role), share in self._shares.items():
            if venue is None or stored_venue == str(venue).lower():
                result[role] = result.get(role, 0.0) + share
        return result

    def outcome_shares_for_venue(self, pair_id, venue, claim):
        return {
            role: share
            for (stored_venue, role), share in self._shares.items()
            if stored_venue == str(venue).lower()
        }

    def outcome_exposures(self, pair_id: str, account_id=None, include_realized_pnl: bool = True):
        return self._paper.outcome_exposures(pair_id, account_id, include_realized_pnl)


def _load_pair_catalog(path: Path) -> dict[str, dict]:
    rows = json.loads(path.read_text())
    if not isinstance(rows, list):
        raise ValueError("pair catalog must be a JSON array")
    result = {}
    for row in rows:
        pair_id = str(row.get("pair_id", "")).strip()
        game_id = row.get("game_id")
        competition = str(row.get("competition", "")).strip()
        if not pair_id or game_id is None or not competition:
            raise ValueError(f"invalid pair catalog row: {row!r}")
        result[pair_id] = {**row, "game_id": int(game_id)}
    return result


def _parse_start_price_change(line: str):
    match = START_PRICE_RE.search(line)
    if match is None:
        return None
    try:
        raw_prices = ast.literal_eval(match.group(4))
        prices = {str(outcome): float(value) for outcome, value in raw_prices.items()}
    except (AttributeError, SyntaxError, TypeError, ValueError):
        return None
    if set(prices) != {"yes", "no"} or any(value <= 0 for value in prices.values()):
        return None
    return match.group(2), match.group(1) == "updated at draw", match.group(3), prices


def _parse_log(path: Path, selected_pairs: set[str], catalog: dict[str, dict]):  # noqa: C901
    evaluations = defaultdict(dict)
    scores_by_game = defaultdict(list)
    phases_by_game = defaultdict(list)
    serves_by_game = defaultdict(list)
    game_ids = {pair: row["game_id"] for pair, row in catalog.items()}
    skip_times = defaultdict(list)
    scheduled_requests = {}
    skipped = defaultdict(set)
    result_times = defaultdict(list)
    trend_rows = defaultdict(list)
    start_price_rows = defaultdict(list)
    all_pairs = set()
    with _open_text(path) as stream:
        for raw in stream:
            line = ANSI.sub("", raw.rstrip())
            timestamp = _timestamp_ns(line)
            if timestamp is None:
                continue
            start_price_change = _parse_start_price_change(line)
            if start_price_change is not None:
                pair, update, source, prices = start_price_change
                if not selected_pairs or pair in selected_pairs:
                    start_price_rows[pair].append((timestamp, update, source, prices))
                continue
            score_match = SCORE_RE.search(line)
            if score_match:
                game_id = int(score_match.group(1))
                score = score_match.group(2).split("->")[-1].strip()
                scores_by_game[game_id].append(
                    (
                        timestamp,
                        "" if score == "<none>" else score,
                        score_match.group(3),
                        score_match.group(4).strip(),
                    ),
                )
                continue
            phase_match = PHASE_RE.search(line)
            if phase_match:
                phases_by_game[int(phase_match.group(1))].append(
                    (timestamp, phase_match.group(2), phase_match.group(3)),
                )
                continue
            serve_match = PMS_SERVE_RE.search(line) or SERVE_RE.search(line)
            if serve_match:
                serves_by_game[int(serve_match.group(1))].append(
                    (timestamp, serve_match.group(2), serve_match.group(3)),
                )
                continue
            schedule_match = SCHEDULE_RE.search(line)
            if schedule_match:
                pair = schedule_match.group(1)
                all_pairs.add(pair)
                if not selected_pairs or pair in selected_pairs:
                    evaluations[pair][timestamp] = (
                        schedule_match.group(2),
                        schedule_match.group(3),
                    )
                    if request_id := REQUEST_ID_RE.search(line[:schedule_match.start(3)]):
                        scheduled_requests[pair, request_id[1]] = timestamp
                continue
            skip_match = SKIP_RE.search(line)
            if skip_match and (not selected_pairs or skip_match.group(1) in selected_pairs):
                pair = skip_match[1]
                if request_id := REQUEST_ID_RE.search(line, skip_match.end()):
                    scheduled_at = scheduled_requests.pop((pair, request_id[1]), None)
                    if scheduled_at is not None:
                        skipped[pair].add(scheduled_at)
                else:
                    skip_times[pair].append(timestamp)
                continue
            result_match = RESULT_RE.search(line)
            if result_match and (not selected_pairs or result_match.group(1) in selected_pairs):
                pair = result_match[1]
                if request_id := REQUEST_ID_RE.search(line, result_match.end()):
                    scheduled_requests.pop((pair, request_id[1]), None)
                else:
                    result_times[pair].append(timestamp)
                continue
            trend_match = TREND_RE.search(line)
            if trend_match and (not selected_pairs or trend_match.group(1) in selected_pairs):
                trend_rows[trend_match.group(1)].append(
                    (timestamp, trend_match.group(2), trend_match.group(3)),
                )
    for game_id in scores_by_game:
        scores_by_game[game_id] = sorted(
            {row[0]: row for row in scores_by_game[game_id]}.values(),
        )
    for game_id in phases_by_game:
        phases_by_game[game_id] = sorted(
            {row[0]: row for row in phases_by_game[game_id]}.values(),
        )
    for pair, times in skip_times.items():
        scheduled = sorted(evaluations.get(pair, {}))
        for skipped_at in sorted(times):
            candidates = [
                value
                for value in scheduled
                if value <= skipped_at and skipped_at - value <= 2_000_000_000
            ]
            if candidates:
                skipped[pair].add(candidates[-1])
    scores = {
        pair: scores_by_game.get(game_id, [])
        for pair, game_id in game_ids.items()
        if not selected_pairs or pair in selected_pairs
    }
    phases = {
        pair: phases_by_game.get(game_id, [])
        for pair, game_id in game_ids.items()
        if not selected_pairs or pair in selected_pairs
    }
    serves = {
        pair: sorted(serves_by_game.get(game_id, []))
        for pair, game_id in game_ids.items()
        if not selected_pairs or pair in selected_pairs
    }
    historical_trends = _associate_historical_trend_directions(
        evaluations,
        skipped,
        result_times,
        trend_rows,
    )
    return (
        evaluations,
        scores,
        phases,
        serves,
        start_price_rows,
        game_ids,
        skipped,
        historical_trends,
        all_pairs,
    )


def _associate_historical_trend_directions(
    evaluations,
    skipped,
    result_times,
    trend_rows,
) -> dict[str, dict[int, dict[str, str]]]:
    """把生产 TrendGate 方向日志关联到实际执行的 scheduled evaluation。"""
    associated = {}
    for pair, pair_evaluations in evaluations.items():
        pair_associated = _associate_pair_trend_directions(
            pair_evaluations,
            skipped.get(pair, set()),
            result_times.get(pair, ()),
            trend_rows.get(pair, ()),
        )
        if pair_associated:
            associated[pair] = pair_associated
    return associated


def _associate_pair_trend_directions(evaluations, skipped, result_times, trend_rows):
    events = [
        (timestamp, 0, "schedule", None)
        for timestamp in evaluations
        if timestamp not in skipped
    ]
    events.extend(
        (timestamp, 1, "trend", (outcome, direction))
        for timestamp, outcome, direction in trend_rows
    )
    events.extend((timestamp, 2, "result", None) for timestamp in result_times)

    associated = {}
    active_timestamp = None
    directions = defaultdict(set)
    for timestamp, _priority, kind, payload in sorted(events):
        if kind == "schedule":
            # 前一轮若没有 result 就无法确定 action 边界,直接丢弃其不完整证据。
            active_timestamp = timestamp
            directions = defaultdict(set)
            continue
        if active_timestamp is None:
            continue
        if kind == "trend":
            outcome, direction = payload
            directions[str(outcome)].add(str(direction))
            continue
        collapsed = _collapse_trend_directions(directions)
        if collapsed is not None:
            associated[active_timestamp] = collapsed
        active_timestamp = None
        directions = defaultdict(set)
    return associated


def _collapse_trend_directions(directions) -> dict[str, str] | None:
    if not directions or any(len(values) != 1 for values in directions.values()):
        return None
    return {
        outcome: next(iter(values))
        for outcome, values in directions.items()
    }


def _historical_trend_baseline(
    current: dict[str, float] | None,
    directions: dict[str, str] | None,
) -> dict[str, float] | None:
    """把生产 action 记录的方向转换成仅供回放比较的完整 trend baseline。"""
    if not current or not directions or not set(directions).issubset(current):
        return None
    if any(direction not in {"up", "down", "flat"} for direction in directions.values()):
        return None
    baseline = {}
    for outcome, value in current.items():
        price = float(value)
        direction = directions.get(outcome, "flat")
        if direction == "up":
            baseline[outcome] = math.nextafter(price, -math.inf)
        elif direction == "down":
            baseline[outcome] = math.nextafter(price, math.inf)
        else:
            baseline[outcome] = price
    return baseline


def _strategy_risk_config(config: dict, strategy_id: str) -> dict:
    import msgspec

    from src.arbitrage.config.schema import StrategyRiskConfig
    from src.arbitrage.risk.config import ArbRiskParams

    defaults = config.get("risk", {})
    overrides = config.get("strategy", {}).get("strategies", {}).get(strategy_id, {}).get("risk")
    if overrides is None:
        return defaults
    parsed = msgspec.convert(overrides, type=StrategyRiskConfig)
    return asdict(ArbRiskParams().with_overrides(defaults).with_overrides(msgspec.to_builtins(parsed)))


def _probability_risk_allows(legs, risk_config: dict) -> bool:
    minimum = float(risk_config.get("min_probability", 0.0))
    maximum = float(risk_config.get("max_probability", 1.0))
    buy_only = bool(risk_config.get("prob_buy_only", False))
    for leg in legs:
        side = str(leg.get("side", "BUY")).upper()
        if buy_only and side != "BUY":
            continue
        try:
            probability = float(leg["price"])
        except (KeyError, TypeError, ValueError):
            return False
        if not minimum <= probability <= maximum:
            return False
    return True


def _book_snapshot(books) -> dict[str, dict[str, float | None]]:
    result = {}
    for item in books:
        venue = str(item.get("venue", "")).upper()
        outcome = str(item.get("outcome", "")).lower()
        result[f"{venue}:{outcome}"] = {
            "best_bid": item.get("best_bid"),
            "best_ask": item.get("best_ask"),
        }
    return result


def _pm_ask_prices(books) -> dict[str, float] | None:
    snapshot = _book_snapshot(books)
    result = {}
    for outcome in ("yes", "no"):
        value = snapshot.get(f"POLYMARKET:{outcome}", {}).get("best_ask")
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        result[outcome] = value
    return result


def _pm_changed(previous, current) -> bool:
    if previous is None:
        return False
    before = _book_snapshot(previous)
    after = _book_snapshot(current)
    return any(
        before.get(f"POLYMARKET:{outcome}") != after.get(f"POLYMARKET:{outcome}")
        for outcome in ("yes", "no")
    )


def _update_price_state(price_store, cache, registry, pair, books, event, phase, pm_changed, *, infer_trend=True):
    state = price_store.get(pair)
    pm_prices = _pm_ask_prices(books)
    pm_clean = pm_prices is not None and 0.98 <= sum(pm_prices.values()) <= 1.02
    is_obd = event in {"MarketOrderBookDeltas", "OrderBookDeltas"}
    if (
        is_obd
        and pm_changed
        and phase == "PRE"
        and state is not None
        and not state.first_price
        and pm_clean
    ):
        price_store.capture_first(pair, pm_prices)
    if is_obd and pm_changed and pm_clean:
        price_store.update_extremes(pair, pm_prices)
    if is_obd and infer_trend:
        probabilities = best_probabilities_by_outcome(cache, registry, pair)
        if probabilities is not None and set(probabilities) == {"yes", "no"}:
            total = sum(probabilities.values())
            if 1.0 < total < 1.02:
                price_store.update_trend(pair, probabilities)
    state = price_store.get(pair)
    if (
        event in {"MarketOrderBookDeltas", "OrderBookDeltas", "SportsGameUpdate"}
        and phase == "IN_PLAY"
        and state is not None
        and state.first_price
        and pm_clean
    ):
        price_store.capture_start(pair, pm_prices)


class _ReplayPaperExchange(PolymarketPaperExchange):
    """关闭外部 WS,只接收日志帧的现有 PM paper exchange。"""

    def __init__(self, config, store, condition_id: str, fees=None) -> None:
        super().__init__(config, store)
        self._condition_id = condition_id
        self.fees = fees or {}
        self.changed_orders: dict[str, dict | None] = {}

    def _fill_order(self, order, taker_price, *, immediate):
        trade = super()._fill_order(order, taker_price, immediate=immediate)
        if trade is not None:
            self.changed_orders[str(order["id"])] = trade
        return trade

    async def cancel(self, order_id: str) -> bool:
        canceled = await super().cancel(order_id)
        if canceled:
            self.changed_orders[order_id] = None
        return canceled

    def _fill_commission(self, order, price, *, immediate):
        if not immediate:
            return 0.0
        rate = self.fees.get(order["asset_id"], self.fees.get("*", Decimal(0)))
        if rate is None:
            raise ValueError(
                f"{self._condition_id}: 即时成交缺少 PM 费率，请提供带费率日志、目录或 --assume-pm-taker-fee",
            )
        return calculate_commission(
            Decimal(str(order["original_size"])), Decimal(str(price)), rate, LiquiditySide.TAKER,
        )

    async def resolve_market(self, token_id: str) -> str:
        return self._condition_id

    async def ensure_market_subscription(self, token_id: str) -> None:
        return None

    async def broadcast(self, payload) -> None:
        return None

    def _schedule_after_place(self, order_id: str) -> None:
        # 回放在登记提交回执后主动完成后处理。
        return None


class _PaperReplay:
    def __init__(self, pair: str, starting_balance: float, fees=None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arb-paper-replay-")
        database = str(Path(self._tmp.name) / "paper.sqlite3")
        self.store = PaperStore(database, starting_balance, reset=True)
        self.exchange = _ReplayPaperExchange(
            PaperServerConfig(database_path=database, starting_balance=starting_balance),
            self.store,
            condition_id=pair,
            fees=fees,
        )
        self._pair = pair
        self._starting_balance = float(starting_balance)
        self._sequence = 0
        self._venue_order_by_client: dict[str, str] = {}
        self._orders_by_venue: dict[str, _Order] = {}
        self._opening_order_by_token: dict[str, str] = {}

    def outcome_exposures(
        self, _pair_id: str, _account_id=None, include_realized_pnl: bool = True,
    ) -> dict[str, OutcomeExposure]:
        """按生产 Portfolio 公式从 paper 现金与当前 PM LONG 仓位重建 outcome exposure。"""
        positions = {
            str(row["token_id"]): row
            for row in self.store.positions()
        }
        costs = {}
        quantities = {}
        for outcome in ("yes", "no"):
            row = positions.get(INSTRUMENT_IDS[("POLYMARKET", outcome)])
            quantity = float(row["current_size"]) if row is not None else 0.0
            avg_price = float(row["avg_price"]) if row is not None else 0.0
            quantities[outcome] = quantity
            costs[outcome] = quantity * avg_price
        balance = self.store.balance_units() / 1_000_000
        realized = balance - self._starting_balance + sum(costs.values()) if include_realized_pnl else 0.0
        return {
            outcome: OutcomeExposure(
                net_profit=(
                    realized
                    + quantities[outcome]
                    - costs[outcome]
                    - sum(cost for other, cost in costs.items() if other != outcome)
                ),
                liability=sum(cost for other, cost in costs.items() if other != outcome),
            )
            for outcome in ("yes", "no")
        }

    def profit_gate_allows(self, specs: list[dict], risk_config: dict, share: float) -> tuple[bool, str]:
        """直接调用生产 Risk 的 match_tp/match_sl 判定;recovery 例外也由生产方法决定。"""
        gate = _ReplayProfitGate(
            pair_id=self._pair,
            portfolio=self,
            risk_config=risk_config,
            share=share,
        )
        for spec in specs:
            order = SimpleNamespace(
                account_id=None,
                instrument_id=str(spec.get("instrument_id") or ""),
                tags=[f"arb:intent={spec.get('intent', 'arbitrage')}"],
            )
            if not gate.check(order):
                return False, gate.denial_reason
        return True, ""

    def next_client_order_id(self) -> str:
        self._sequence += 1
        return f"REPLAY-{self._sequence:06d}"

    async def feed(self, cache: _Cache, timestamp: int, score: str, period: str) -> None:
        for outcome in ("yes", "no"):
            instrument_id = INSTRUMENT_IDS[("POLYMARKET", outcome)]
            bid, ask = _best_prices(cache, instrument_id)
            await self.exchange._on_market_prices(instrument_id, bid, ask)
        self.sync_cache(cache, timestamp, score, period)

    async def feed_market_frame(self, cache: _Cache, frame: dict, score: str, period: str) -> None:
        for outcome, bid, ask in frame["books"]:
            outcome = {"home": "yes", "away": "no"}.get(outcome, outcome)
            instrument_id = INSTRUMENT_IDS.get(("POLYMARKET", outcome))
            if instrument_id is not None:
                await self.exchange._on_market_prices(instrument_id, bid, ask)
        self.sync_cache(cache, frame["ts_processed"], score, period)

    def feed_trade(self, cache: _Cache, frame: dict, score: str, period: str) -> None:
        ticks = {
            INSTRUMENT_IDS[("POLYMARKET", outcome)]: tick
            for tick in frame["ticks"]
            if (outcome := {"home": "yes", "away": "no"}.get(tick["outcome"], tick["outcome"]))
            in {"yes", "no"}
        }
        for order in cache.orders():
            tick = ticks.get(order.instrument_id)
            if order.status != "OPEN" or tick is None:
                continue
            venue_order_id = self._venue_order_by_client[order.client_order_id]
            stored = self.store.order(venue_order_id)
            if stored is not None:
                trade = self.exchange.match_public_trade(
                    stored, float(tick["price"]), tick["aggressor"] == "BUYER",
                    order.ts_submitted, frame["ts_event"], frame["ts_received"],
                )
                if trade is not None:
                    self.exchange._placement_sent.discard(venue_order_id)
        self.sync_cache(cache, frame["ts_processed"], score, period)

    async def submit(
        self,
        plan,
        *,
        source_tree: str,
        cache: _Cache,
        risk_config: dict,
        risk_by_order=None,
        share: float,
        timestamp: int,
        event: str,
        score: str,
        period: str,
        phase: str,
        trigger_ratio: str,
    ) -> list[dict]:
        specs = [prepared.spec for prepared in plan.orders]
        risks = [risk_config] * len(specs) if risk_by_order is None else risk_by_order
        if any(not _probability_risk_allows([spec], risk) for spec, risk in zip(specs, risks, strict=True)):
            return [_denial(timestamp, event, score, period, phase, source_tree, "probability_denied", specs)]
        for spec, risk in zip(specs, risks, strict=True):
            profit_allowed, profit_reason = self.profit_gate_allows([spec], risk, share)
            if not profit_allowed:
                return [_denial(
                    timestamp, event, score, period, phase, source_tree, profit_reason, specs,
                )]
        accepted_ids = []
        denials = []
        for prepared in plan.orders:
            spec = prepared.spec
            if str(prepared.venue).upper() != "POLYMARKET":
                denials.append(_denial(timestamp, event, score, period, phase, source_tree, "non_pm_unsupported", specs))
                break
            client_order_id = self.next_client_order_id()
            response = await self.exchange.place(
                _paper_payload(
                    token_id=str(spec["instrument_id"]),
                    side=str(spec["side"]),
                    price=float(spec["price"]),
                    size=float(spec["qty"]),
                    salt=self._sequence,
                    order_type=str(spec.get("time_in_force") or "GTC"),
                    post_only=bool(spec.get("post_only", False)),
                ),
            )
            if not response.get("success"):
                denials.append(_denial(
                    timestamp,
                    event,
                    score,
                    period,
                    phase,
                    source_tree,
                    str(response.get("errorMsg") or "paper_rejected"),
                    specs,
                ))
                break
            venue_order_id = str(response["orderID"])
            accepted_ids.append(venue_order_id)
            self._venue_order_by_client[client_order_id] = venue_order_id
            self.store.update_order_metadata(
                venue_order_id,
                {
                    "client_order_id": client_order_id,
                    "pair_id": spec.get("pair_id"),
                    "opportunity_id": spec.get("opportunity_id"),
                    "leg_key": spec.get("leg_key"),
                    "intent": spec.get("intent"),
                    "origin": spec.get("origin"),
                    "instrument_id": str(spec["instrument_id"]),
                    "outcome": str(prepared.role),
                    "strategy_id": source_tree,
                    "order_score": score,
                    "ts_submitted_ns": timestamp,
                },
            )
            order = _Order(
                client_order_id=client_order_id,
                instrument_id=str(spec["instrument_id"]),
                side=str(spec["side"]).upper(),
                price=float(spec["price"]),
                quantity=float(spec["qty"]),
                venue="POLYMARKET",
                role=str(prepared.role).lower(),
                tags=_order_tags(spec, score, timestamp),
                ts_submitted=timestamp,
                position_id=str(spec["position_id"]) if spec.get("position_id") else None,
                submit_score=score,
                submit_period=period,
                submit_phase=phase,
                submit_event=event,
                trigger_ratio=trigger_ratio,
                source_tree=source_tree,
            )
            cache.add_order(order)
            self._orders_by_venue[venue_order_id] = order
            self.exchange.changed_orders.setdefault(venue_order_id, None)
        for venue_order_id in accepted_ids:
            await self.exchange.complete_placement(venue_order_id)
        if accepted_ids:
            self.sync_cache(cache, timestamp, score, period)
        return denials

    async def cancel(self, plan, cache: _Cache, timestamp: int, score: str, period: str) -> None:
        selected = set(plan.cancel_order_ids)
        for order in list(cache.orders_open()):
            if selected and order.client_order_id not in selected:
                continue
            venue_order_id = self._venue_order_by_client.get(order.client_order_id)
            if venue_order_id is None:
                continue
            if await self.exchange.cancel(venue_order_id):
                order.cancel_ts_ns = timestamp
                order.cancel_score = score
                order.cancel_period = period
                order.cancel_reason = str(plan.reason or "cancel_pair")
        self.sync_cache(cache, timestamp, score, period)

    def sync_cache(self, cache: _Cache, timestamp: int, score: str, period: str) -> None:
        changes = self.exchange.changed_orders
        if not changes:
            return
        filled = any(trade is not None for trade in changes.values())
        # 保留原缓存顺序。同一帧多笔开仓时，仓位的开仓订单归属不随撮合顺序改变。
        tracked_changes = changes.keys() & self._orders_by_venue.keys()
        for venue_order_id in sorted(tracked_changes, key=lambda oid: self._orders_by_venue[oid].client_order_id):
            order = self._orders_by_venue[venue_order_id]
            row = self.store.order(venue_order_id)
            old_status = order.status
            order.status = {"LIVE": "OPEN", "MATCHED": "FILLED"}.get(row["status"], row["status"])
            order.filled_qty = float(row["size_matched"])
            if old_status != "FILLED" and order.status == "FILLED":
                trade = changes[venue_order_id]
                order.fill_ts_ns = timestamp
                order.fill_price = float(trade["price"])
                order.fill_fee = float(trade.get("commission", 0.0))
                order.fill_score = score
                order.fill_period = period
                if order.side == "BUY" and order.instrument_id not in cache._positions:
                    self._opening_order_by_token[order.instrument_id] = order.client_order_id
        changes.clear()
        if not filled:
            return
        positions = {}
        for row in self.store.positions():
            instrument_id = str(row["token_id"])
            opening = self._opening_order_by_token.get(instrument_id, "")
            positions[instrument_id] = _Position(
                id=f"POS-{instrument_id}",
                instrument_id=instrument_id,
                side="LONG",
                quantity=float(row["current_size"]),
                opening_order_id=opening,
                avg_px_open=float(row["avg_price"]),
            )
        cache._positions = positions
        self._opening_order_by_token = {
            token: opening
            for token, opening in self._opening_order_by_token.items()
            if token in positions
        }

    async def close(self) -> None:
        await self.exchange.stop()
        self._tmp.cleanup()


class _ReplayProfitGate:
    """使审计账本可直接调用生产 `_check_profit_gates` 的最小适配层。"""

    def __init__(self, *, pair_id: str, portfolio, risk_config: dict, share: float) -> None:
        self._pair_id = pair_id
        self._portfolio = portfolio
        self._params = SimpleNamespace(
            match_tp=float(risk_config.get("match_tp", 0.05)),
            match_sl=float(risk_config.get("match_sl", -0.05)),
        )
        self._arbitrage_params = SimpleNamespace(share=float(share))
        self.denial_reason = ""

    def _pair_id_for_order(self, _order) -> str:
        return self._pair_id

    def _params_for_order(self, _order):
        return self._params

    def _deny_order(self, *, order, reason: str) -> None:
        self.denial_reason = str(reason)

    def check(self, order) -> bool:
        return ArbitrageLiveRiskEngine._check_profit_gates(self, order)


def _order_tags(spec: dict, score: str, timestamp: int) -> list[str]:
    tags = [
        f"arb:opportunity_id={spec.get('opportunity_id', '')}",
        f"arb:pair_id={spec.get('pair_id', '')}",
        f"arb:leg_key={spec.get('leg_key', '')}",
        f"arb:expected_legs={','.join(spec.get('expected_legs') or ())}",
        f"arb:intent={spec.get('intent', 'arbitrage')}",
        f"arb:order_score={score}",
        f"arb:order_score_ts_ns={timestamp}",
    ]
    for name in ("origin", "magic"):
        if spec.get(name) is not None:
            tags.append(f"arb:{name}={spec[name]}")
    return tags


def _tag_value(order: _Order, name: str) -> str:
    prefix = f"arb:{name}="
    return next(
        (tag[len(prefix):] for tag in order.tags if tag.startswith(prefix)),
        "",
    )


def _order_record(order: _Order) -> dict:
    return {
        "client_order_id": order.client_order_id,
        "instrument_id": order.instrument_id,
        "venue": order.venue,
        "outcome": order.role,
        "side": order.side,
        "limit_price": order.price,
        "quantity": order.quantity,
        "filled_quantity": order.filled_qty,
        "origin": _tag_value(order, "origin"),
        "intent": _tag_value(order, "intent"),
        "magic": _tag_value(order, "magic"),
        "source_tree": order.source_tree,
        "strategy_id": order.strategy_id,
        "status": order.status,
        "submit_ts_ns": order.ts_submitted,
        "submit_score": order.submit_score,
        "submit_period": order.submit_period,
        "submit_phase": order.submit_phase,
        "submit_event": order.submit_event,
        "trigger_ratio": order.trigger_ratio,
        "fill_ts_ns": order.fill_ts_ns,
        "fill_price": order.fill_price,
        "fill_fee": order.fill_fee,
        "fill_score": order.fill_score,
        "fill_period": order.fill_period,
        "cancel_ts_ns": order.cancel_ts_ns,
        "cancel_score": order.cancel_score,
        "cancel_period": order.cancel_period,
        "cancel_reason": order.cancel_reason,
        "position_id": order.position_id,
    }


def _paper_payload(token_id, side, price, size, salt, order_type, post_only) -> dict:
    side = str(side).upper()
    if side == "BUY":
        maker_amount = round(price * size * 1_000_000)
        taker_amount = round(size * 1_000_000)
    else:
        maker_amount = round(size * 1_000_000)
        taker_amount = round(price * size * 1_000_000)
    return {
        "order": {
            "salt": salt,
            "maker": "0x0000000000000000000000000000000000000001",
            "signer": "0x0000000000000000000000000000000000000001",
            "taker": "0x0000000000000000000000000000000000000000",
            "tokenId": token_id,
            "makerAmount": str(maker_amount),
            "takerAmount": str(taker_amount),
            "expiration": "0",
            "nonce": "0",
            "feeRateBps": "0",
            "side": side,
            "signatureType": 0,
            "signature": "0x00",
        },
        "owner": "paper-replay",
        "orderType": order_type,
        "postOnly": post_only,
    }


def _denial(timestamp, event, score, period, phase, source_tree, reason, specs) -> dict:
    return {
        "timestamp_ns": timestamp,
        "event": event,
        "score": score,
        "period": period,
        "phase": phase,
        "source_tree": source_tree,
        "reason": reason,
        "orders": specs,
    }


def _best_prices(cache: _Cache, instrument_id: str) -> tuple[float | None, float | None]:
    book = cache.order_book(instrument_id)
    if book is None:
        return None, None
    try:
        bid = book.best_bid_price()
        ask = book.best_ask_price()
        return (
            float(bid) if bid is not None else None,
            float(ask) if ask is not None else None,
        )
    except (TypeError, ValueError):
        return None, None


def _trigger_ratio_at_order(
    *,
    trigger_store: ConsecutiveTriggerStore,
    sports_store: SportsGameStateStore,
    pair_id: str,
    game_id: int,
    history_key: str,
    when: str | None,
) -> str:
    state = sports_store.get(game_id)
    current_score = score_key(getattr(state, "score", "") if state is not None else "")
    if current_score is None:
        return ""
    history = [
        observation
        for observation in trigger_store.history(pair_id, history_key)
        if same_set(observation.score_key, current_score)
    ]
    if when == "current_draw":
        cutoff_ns = None
        for score_state in reversed(tuple(sports_store.score_history(game_id))):
            parsed = score_key(getattr(score_state, "score", ""))
            if parsed is None or not same_set(parsed, current_score):
                continue
            left, right, _, _ = parsed[-1]
            if left != right:
                continue
            cutoff_ns = int(getattr(score_state, "ts_event", 0) or 0)
            break
        if not cutoff_ns:
            return ""
        history = [observation for observation in history if observation.ts_ns < cutoff_ns]
    counts = {
        outcome: len({
            observation.score_key
            for observation in history
            if observation.passed and observation.outcome == outcome
        })
        for outcome in ("yes", "no")
    }
    if not any(counts.values()):
        return ""
    return f"{counts['yes']}:{counts['no']}"


def _trigger_count_settings(actions) -> tuple[str, str | None]:
    for action in actions:
        if action.__class__.__name__ == "TriggerCountAction":
            return str(action._history_key), action._when
    return "pre_rebate_original_leg", None


@dataclass
class _ReplayGameSelection:
    snapshot: Mapping[str, str] | None = None
    held_position: bool = False
    pairs_with_open_orders: set[str] = field(default_factory=set)
    pairs_with_positions: set[str] = field(default_factory=set)
    handover_scopes: set[str] = field(default_factory=set)
    evicted: bool = False
    pacified_strategies: dict[str, str] = field(default_factory=dict)
    tournament_stage: str | None = None
    first_signals: dict = field(default_factory=dict)

    def refresh(self, pair: str, snapshot: Mapping[str, str], cache: _Cache) -> None:
        if any(not order.is_closed() for order in cache.orders()):
            self.pairs_with_open_orders.add(pair)
        else:
            self.pairs_with_open_orders.discard(pair)
        if cache.positions_open():
            self.pairs_with_positions.add(pair)
        else:
            self.pairs_with_positions.discard(pair)
        self.held_position |= any(order.filled_qty > 0 for order in cache.orders())
        if self.held_position or self.pairs_with_open_orders:
            if self.snapshot is None:
                self.snapshot = snapshot
        else:
            self.snapshot = None
            self.handover_scopes.clear()

    def select(self, registry, pair, competition, competition_pm, *, in_play=False, game_id=None, market=None):
        current = registry.selection_snapshot()
        scope = registry.decision_scope(
            pair, competition, "Tennis", competition_pm=competition_pm, tournament_stage=self.tournament_stage,
        )
        if registry.pacifies(scope):
            snapshot = current if self.snapshot is None else self.snapshot
            strategy_id = self.pacified_strategies.get(scope, snapshot.get(scope, current[scope]))
            if in_play and scope not in self.pacified_strategies:
                kind = registry.match_decision_kind(scope)
                if kind is not None:
                    candidates = registry.decision_candidate_ids(scope)
                    if kind != match_decisions.SIGNAL or all(sid in self.first_signals for sid in candidates):
                        sid, _ = registry.select_match(scope, game_id, pair, market, self.first_signals)
                        if self.snapshot is None:
                            strategy_id = sid
                self.pacified_strategies[scope] = strategy_id
            return registry.get_for(
                pair, competition, "Tennis", competition_pm=competition_pm,
                snapshot={**current, scope: strategy_id},
                tournament_stage=self.tournament_stage,
            ), False
        switch = registry.switch_strategy(scope)
        if switch is not None:
            if self.snapshot is not None and (
                scope in self.handover_scopes or self.snapshot.get(scope) != current.get(scope)
            ):
                if self.pairs_with_open_orders or self.pairs_with_positions:
                    self.handover_scopes.add(scope)
                    return switch, True
                self.handover_scopes.discard(scope)
                self.snapshot = {**self.snapshot, scope: current[scope]}
            snapshot = current
        else:
            snapshot = self.snapshot
        return registry.get_for(
            pair, competition, "Tennis", competition_pm=competition_pm, snapshot=snapshot,
            tournament_stage=self.tournament_stage,
        ), False


def _load_match_outcomes(path: Path) -> list[MatchOutcome]:
    outcomes = {}
    with _open_text(path) as stream:
        for raw in stream:
            line = ANSI.sub("", raw.rstrip())
            match = MATCH_OUTCOME_RE.search(line)
            timestamp = _timestamp_ns(line) if match else None
            if timestamp is None:
                continue
            game_id, winner, source, scopes = match.groups()
            outcomes.setdefault(
                int(game_id),
                MatchOutcome(int(game_id), winner, source, timestamp, ast.literal_eval(scopes)),
            )
    return sorted(outcomes.values(), key=lambda outcome: outcome.ts_event)


def _load_tournament_stages(path: Path) -> dict[int, tuple[int, str]]:
    stages = {}
    marker = "Flashscore round game="
    with _open_text(path) as stream:
        for raw in stream:
            if marker not in raw:
                continue
            line = ANSI.sub("", raw.rstrip())
            timestamp = _timestamp_ns(line)
            gid, _, payload = line.split(marker, 1)[1].partition(" ")
            if timestamp is not None and gid.isdecimal():
                try:
                    metadata = ast.literal_eval(payload)
                except (SyntaxError, ValueError):
                    continue
                stage = metadata.get("stage") if isinstance(metadata, dict) else None
                if isinstance(stage, str):
                    stages.setdefault(int(gid), (timestamp, stage))
    return stages


async def _replay_pair(*args, **kwargs):
    async for _, result in _replay_pair_frames(*args, **kwargs):
        if result is not None:
            return result


async def _replay_pair_frames(  # noqa: C901
    pair,
    game_id,
    pair_evaluations,
    pair_scores,
    pair_phases,
    pair_serves,
    pair_start_prices,
    skipped,
    historical_trends,
    config,
    competition,
    *,
    pair_trades=(),
    pair_market_frames=(),
    trend_prices=(),
    fixed_strategy=None,
    candidate_state=None,
    fees=None,
    tournament_name=None,
    strategy_registry=None,
    game_selection: _ReplayGameSelection | None = None,
    routing_audit=None,
    capture_signal=False,
    native_execution=False,
    outcome=None,
):
    cache = _Cache(competition, tournament_name)
    registry = _Registry(pair, game_id)
    sports = SportsGameStateStore(cache)
    phase_store = SportsPhaseStore(cache)
    published_sports: list[tuple[SportsGameUpdate, str]] = []
    sports_processor = SportsGameDataProcessor(
        store=sports,
        phase_store=phase_store,
        data_filter=SportsGameDataFilter(),
        subscribed_channels=lambda _game_id: {SPORTS_CHANNEL_PHASE, SPORTS_CHANNEL_SCORE},
        publish=lambda update, channel: published_sports.append((update, channel)),
        log=logging.getLogger("arb-replay-sports"),
    )
    trigger_stores = defaultdict(ConsecutiveTriggerStore)
    position_stores = defaultdict(InGamePositionRuntimeStore)
    starting_balance = float(config.get("execution", {}).get("paper", {}).get("starting_balance", 10_000.0))
    if native_execution:
        from scripts.arbitrage_audit.nt_replay_execution import NativeReplayExecution

        first_timestamp = min(
            min(pair_evaluations),
            min((frame["ts_processed"] for frame in pair_trades), default=math.inf),
            min((frame["ts_processed"] for frame in pair_market_frames), default=math.inf),
            outcome.ts_event if outcome is not None else math.inf,
        )
        paper = NativeReplayExecution(pair, starting_balance, fees, first_timestamp, outcome)
    else:
        paper = _PaperReplay(pair, starting_balance, fees)
    if candidate_state is not None:
        candidate_state.update(paper=paper, cache=cache)
    portfolio = _Portfolio(paper)
    price_store = PairPriceStore(cache)
    price_store.initialize(pair, ("yes", "no"))
    if strategy_registry is None:
        strategy_registry = build_strategy_registry(
            SimpleNamespace(**config["strategy"]), arbitrage_share=config["arbitrage"]["share"],
        )
    risk_by_strategy = {
        strategy_id: _strategy_risk_config(config, strategy_id)
        for strategy_id in strategy_registry.definitions()
    }
    defaults = {
        "share": float(config["arbitrage"]["share"]),
        "max_leg_share": float(config["arbitrage"]["max_leg_share"]),
        "fx": float(config["arbitrage"]["fx"]),
    }
    denials = []
    if candidate_state is not None:
        candidate_state["denials"] = denials
    previous_books = None
    current_books = None
    has_logged_draw_prices = any(update for _, update, _, _ in pair_start_prices)
    last_route = None

    async def evaluate(timestamp: int, event: str, books, *, market_frame: bool, evaluate_strategy=True) -> None:
        nonlocal previous_books, last_route
        if books is None:
            return
        state = sports.get(game_id)
        phase_state = phase_store.get(game_id)
        score = str(getattr(state, "score", "") or "")
        period = str(getattr(state, "period", "") or "")
        phase = str(getattr(phase_state, "phase", "UNKNOWN") or "UNKNOWN")
        _update_price_state(
            price_store,
            cache,
            registry,
            pair,
            books,
            event,
            phase,
            market_frame and _pm_changed(previous_books, books),
            infer_trend=not trend_prices,
        )
        if evaluate_strategy and not trend_prices and timestamp in historical_trends:
            historical_baseline = _historical_trend_baseline(
                best_probabilities_by_outcome(cache, registry, pair), historical_trends[timestamp],
            )
            if historical_baseline is not None:
                price_store.update_trend(pair, historical_baseline)
        if market_frame:
            previous_books = books
            await paper.feed(cache, timestamp, score, period)
        portfolio.sync(cache)
        snapshot = strategy_registry.selection_snapshot() if game_selection is not None else None
        if game_selection is not None:
            game_selection.refresh(pair, snapshot, cache)
        if not evaluate_strategy or (
            candidate_state is not None and candidate_state.get("skip_strategy", False)
        ):
            return
        handover = False
        if game_selection is not None and fixed_strategy is None:
            market = None
            if phase == "IN_PLAY" and strategy_registry.has_match_decisions and not game_selection.pacified_strategies:
                scope = strategy_registry.decision_scope(
                    pair, competition, "Tennis", competition_pm=competition,
                    tournament_stage=game_selection.tournament_stage,
                )
                if strategy_registry.match_decision_kind(scope) in (match_decisions.MARKET, match_decisions.SIGNAL):
                    quotes = {(book["venue"], book["outcome"]): (book["best_bid"], book["best_ask"])
                              for book in books}
                    prices = price_store.get(pair)
                    market = match_decisions.market_features(
                        game_selection.tournament_stage, quotes, prices.start_price, score,
                    )
            strategy, handover = game_selection.select(
                strategy_registry, pair, competition, competition, in_play=phase == "IN_PLAY",
                game_id=game_id, market=market,
            )
        else:
            strategy = fixed_strategy or strategy_registry.get_for(
                sport="Tennis", competition=None, pair_id=pair, competition_pm=competition,
            )
        if strategy is None:
            return
        strategy_id = strategy.metadata["id"]
        route = (strategy_id, handover)
        if routing_audit is not None and route != last_route:
            routing_audit.append({
                "kind": "route", "pair_id": pair, "game_id": game_id, "ts_event": timestamp,
                "strategy_id": strategy_id, "handover": handover,
            })
            last_route = route
        trigger_store = trigger_stores[strategy_id]
        base_context = {
            "pair_id": pair,
            "cache": cache,
            "pair_registry": registry,
            "sports_store": sports,
            "phase_store": phase_store,
            "consecutive_trigger_store": trigger_store,
            "in_game_position_store": position_stores[strategy_id],
            "portfolio": portfolio,
            "strategy_defaults": defaults,
            "event_name": event,
            "ts_now_ns": timestamp,
        }
        arb_context = EvalContext(**base_context, tree_kind="arbitrage")
        comp_context = EvalContext(**base_context, tree_kind="compensation")
        arb_result, comp_result = await asyncio.gather(
            evaluate_tree_to_plan(strategy.arbitrage_tree, arb_context),
            evaluate_tree_to_plan(strategy.compensation_tree, comp_context),
        )
        comp_plan = comp_context.scratch.get("execution_plan") if comp_result.hit else None
        arb_plan = arb_context.scratch.get("execution_plan") if arb_result.hit else None
        plan = comp_plan or arb_plan
        source_tree = "compensation" if comp_plan is not None else "arbitrage"
        if capture_signal and phase == "IN_PLAY" and "first_signal" not in candidate_state:
            def quote_for(instrument_id):
                _, ask = _best_prices(cache, instrument_id)
                rates = paper.exchange.fees
                return ask, float(rates.get(str(instrument_id), rates.get("*")) or 0)

            candidate_state["first_signal"] = (
                timestamp, match_decisions.signal_features(plan, quote_for, defaults["share"]),
            )
        if plan is None:
            return
        if plan.kind == "cancel_pair":
            await paper.cancel(plan, cache, timestamp, score, period)
            portfolio.sync(cache)
            if game_selection is not None:
                game_selection.refresh(pair, snapshot, cache)
            return
        trigger_ratio = ""
        if source_tree == "arbitrage":
            history_key, when = _trigger_count_settings(arb_result.pending_actions)
            trigger_ratio = _trigger_ratio_at_order(
                trigger_store=trigger_store,
                sports_store=sports,
                pair_id=pair,
                game_id=game_id,
                history_key=history_key,
                when=when,
            )
        position_owners = {}
        if handover:
            positions = {str(position.id): position for position in cache.positions_open()}
            for prepared in plan.orders:
                if (position_id := prepared.spec.get("position_id")) is not None:
                    position = positions.get(str(position_id))
                    opening = cache.order(position.opening_order_id) if position is not None else None
                    if opening is None or opening.strategy_id not in risk_by_strategy:
                        return
                    position_owners[str(position_id)] = opening.strategy_id
        for group in plan.submit_groups():
            owners = [
                position_owners.get(str(prepared.spec.get("position_id")), strategy_id)
                for prepared in group.orders
            ]
            order_count = len(cache.orders())
            rejected = await paper.submit(
                group,
                source_tree=source_tree,
                cache=cache,
                risk_config=risk_by_strategy[strategy_id],
                risk_by_order=[risk_by_strategy[owner] for owner in owners] if handover else None,
                share=float(config["arbitrage"]["share"]),
                timestamp=timestamp,
                event=event,
                score=score,
                period=period,
                phase=phase,
                trigger_ratio=trigger_ratio,
            )
            for order, owner in zip(cache.orders()[order_count:], owners):
                order.strategy_id = owner
            denials.extend(rejected)
        portfolio.sync(cache)
        if game_selection is not None:
            game_selection.refresh(pair, snapshot, cache)

    home, away = [*pair.split("|", 2), "", ""][1:3]
    frames = []
    for timestamp, (event, books_text) in pair_evaluations.items():
        frames.append((timestamp, 30, "strategy", (event, books_text)))
    for timestamp, score, period, status in pair_scores:
        frames.append((timestamp, 10, "score", (score, period, status)))
    for timestamp, phase, source in pair_phases:
        frames.append((timestamp, 20, "phase", (phase, source)))
    for timestamp, external_score, first_serve in pair_serves:
        frames.append((timestamp, 25, "serve", (external_score, first_serve)))
    for timestamp, update, source, prices in pair_start_prices:
        frames.append((timestamp, 27, "start_price", (update, source, prices)))
    for index, (timestamp, prices) in enumerate(trend_prices):
        frames.append((timestamp, 28, "trend_price", (index, prices)))
    for index, frame in enumerate(pair_trades):
        frames.append((frame["ts_processed"], 31, "paper", (frame.get("_line", index), frame)))
    for frame in pair_market_frames:
        frames.append((frame["ts_processed"], 31, "paper", (frame["_line"], frame)))

    for timestamp, _priority, kind, payload in sorted(frames):
        yield timestamp, None
        if native_execution and outcome is not None and timestamp >= outcome.ts_event:
            break
        if game_selection is not None and game_selection.evicted:
            continue
        if kind == "trend_price":
            price_store.update_trend(pair, payload[1])
            continue
        if kind == "paper":
            _, frame = payload
            state = sports.get(game_id)
            score = str(getattr(state, "score", "") or "")
            period = str(getattr(state, "period", "") or "")
            if "books" in frame:
                await paper.feed_market_frame(cache, frame, score, period)
            else:
                paper.feed_trade(cache, frame, score, period)
            portfolio.sync(cache)
            if game_selection is not None:
                game_selection.refresh(pair, strategy_registry.selection_snapshot(), cache)
            continue
        if kind == "start_price":
            update, source, prices = payload
            phase_store.advance(game_id, "IN_PLAY", source=source, ts_event=timestamp)
            if update:
                price_store.update_start(pair, prices)
            else:
                price_store.capture_start(pair, prices)
            continue
        if kind == "strategy":
            event, books_text = payload
            current_books = ast.literal_eval(books_text)
            cache.set_books(current_books)
            await evaluate(
                timestamp,
                event,
                current_books,
                market_frame=event in {"MarketOrderBookDeltas", "OrderBookDeltas"},
                evaluate_strategy=timestamp not in skipped,
            )
            continue

        if kind == "serve":
            _, first_serve = payload
            sports.set_first_serve(game_id, first_serve=first_serve)
            continue

        previous = sports.get(game_id)
        previous_phase = phase_store.get(game_id)
        if kind == "score":
            score, period, status = payload
            phase = previous_phase.phase if previous_phase is not None else ""
            ended = phase == "POST" or str(status).lower() in {"finished", "ended", "final"}
            live = phase == "IN_PLAY" or (not ended and str(status).lower() in {"inprogress", "in_play", "live"})
            source = "PMSPORTS"
        else:
            phase, source = payload
            score = str(getattr(previous, "score", "") or "")
            period = str(getattr(previous, "period", "") or "")
            ended = phase == "POST"
            live = phase == "IN_PLAY"
            status = "Finished" if ended else ("InProgress" if live else "")
        update = SportsGameUpdate(
            ts_event=timestamp,
            ts_init=timestamp,
            game_id=int(game_id),
            league=competition,
            home_team=home,
            away_team=away,
            status=str(status),
            score=str(score),
            period=str(period),
            elapsed="",
            live=live,
            ended=ended,
            finished_ts="",
            first_serve=str(getattr(previous, "first_serve", "") or ""),
        )
        if source == "FLASHSCORE":
            changed = phase_store.advance(game_id, phase, source=source, ts_event=timestamp)
            if changed:
                published_sports.extend(
                    ((update, SPORTS_CHANNEL_PHASE), (update, SPORTS_CHANNEL_SCORE)),
                )
        else:
            sports_processor.process(update)
        while published_sports:
            # Processor 负责准入、Store/PhaseStore 写入和通道变化判定;真正的策略调度
            # 以日志中随后出现的 Strategy evaluate scheduled 为锚,保持生产异步时序。
            published_update, channel = published_sports.pop(0)
            if (
                has_logged_draw_prices
                or current_books is None
                or channel != SPORTS_CHANNEL_SCORE
                or not is_nonzero_current_set_draw(published_update.score)
                or price_store.get(pair).first_price
            ):
                continue
            phase_state = phase_store.get(game_id)
            history = sports.score_history(game_id)
            if (
                phase_state is None
                or phase_state.phase != "IN_PLAY"
                or not history
                or history[-1].ts_event != published_update.ts_event
                or history[-1].score != published_update.score
            ):
                continue
            # 用比分到达前最近的盘口重建旧日志缺失的平局价格。
            pm_prices = _pm_ask_prices(current_books)
            if pm_prices is not None and 0.98 <= sum(pm_prices.values()) <= 1.02:
                price_store.update_start(pair, pm_prices)
    orders = cache.orders()
    positions = cache.positions_open()
    balance = paper.store.balance_units() / 1_000_000
    if candidate_state is not None:
        candidate_state["balance"] = balance
    await paper.close()
    result = (orders, denials, positions, balance, price_store.get(pair))
    if native_execution:
        result += (paper.settlement_payout,)
    yield None, result


class _ReplayCandidateRounds(ParallelPaper):
    """用离线候选账本为现有 Paper 轮次统计提供输入。"""

    def __init__(self, registry):
        super().__init__(None, registry, None, SimpleNamespace(runtime_prior=False), None, {}, None)
        self.states = {}

    def _has_inventory(self, pair_id, sid):
        state = self.states.get((pair_id, sid))
        return state is not None and bool(state["cache"].positions_open() or state["cache"].orders_open())

    def _cash_flow(self, pair_id, sid):
        state = self.states.get((pair_id, sid))
        if state is None:
            return Decimal(0)
        paper = state["paper"]
        balance = state["balance"] if "balance" in state else paper.store.balance_units() / 1_000_000
        return Decimal(str(round(balance - paper._starting_balance, 6)))

    def result(self, outcome, competitions_pm, audit, *, native_execution=False):
        pair_ids = self._game_pairs.pop(outcome.game_id, set())
        profits = defaultdict(Decimal)
        for pair in sorted(pair_ids):
            for sid in self._active_candidates.pop(pair, ()):
                state = self.states.get((pair, sid))
                if state is None:
                    continue
                if native_execution:
                    payout = state["paper"].settlement_payout
                else:
                    token = INSTRUMENT_IDS[("POLYMARKET", "yes" if outcome.winner == "home" else "no")]
                    payout = sum(position.quantity for position in state["cache"].positions_open(token))
                cash = self._cash_flow(pair, sid)
                profit = cash + Decimal(str(payout))
                profits[sid] += profit
                if audit is not None:
                    audit.append({
                        "kind": "candidate_settlement", "pair_id": pair, "game_id": outcome.game_id,
                        "strategy_id": sid, "ts_event": outcome.ts_event, "winner": outcome.winner,
                        "cash_flow": cash, "payout": payout, "profit": profit,
                    })
        return self._publish_result(
            outcome, competitions_pm,
            lambda result, pm, stats: self.registry.apply_result(
                result, logging.getLogger("arb-replay-strategy").error,
                competitions_pm=pm, paper_snapshot=stats,
            ),
            profits, self._game_rounds.pop(outcome.game_id, {}),
        )


async def _replay_dynamic(
    inputs, registry, outcomes, trades=None, *, market_frames=None, trend_prices=None, fees=None, audit=None,
    tournament_stages=None,
    tournament_names=None,
    native_execution=False,
):
    """按时间归并评估帧和所有比赛结果，同场的多个 pair 共享保留状态。"""
    game_selections = defaultdict(_ReplayGameSelection)
    next_frames = []
    results = {}
    candidate_rounds = _ReplayCandidateRounds(registry) if registry.uses_paper_decisions else None
    runners = defaultdict(dict)
    bindings_by_pair = {}
    finished = set()
    definitions = registry.definitions()
    tournament_stages = tournament_stages or {}
    tournament_names = tournament_names or {}

    def stage_at(game, timestamp):
        known = tournament_stages.get(game)
        return known[1] if known is not None and known[0] <= timestamp else None
    outcome_by_game = {outcome.game_id: outcome for outcome in outcomes}
    for pair, args in inputs.items():
        game_id = args[1]
        execution_options = {
            "native_execution": native_execution,
            "outcome": outcome_by_game.get(game_id) if native_execution else None,
        }
        pair_trades = () if trades is None else trades.get(pair, ())
        pair_market_frames = () if market_frames is None else market_frames.get(pair, ())
        pair_trend_prices = () if trend_prices is None else trend_prices.get(pair, ())
        pair_fees = None if fees is None else fees.get(pair)
        frames = _replay_pair_frames(
            *args, strategy_registry=registry,
            pair_trades=pair_trades, pair_market_frames=pair_market_frames, trend_prices=pair_trend_prices,
            fees=pair_fees, tournament_name=tournament_names.get(pair),
            game_selection=game_selections[game_id] if game_id else None,
            **execution_options,
            routing_audit=audit if (
                registry.has_switch_strategies or registry.has_pacify_bindings or registry.has_stage_decisions
            ) else None,
        )
        timestamp, result = await anext(frames)
        if result is None:
            heappush(next_frames, (timestamp, pair, frames))
        else:
            results[pair] = result
        if candidate_rounds is not None and result is None:
            # 已知的后续阶段只用来准备候选；每帧仍按当时已经收到的阶段过滤。
            known_stage = tournament_stages.get(game_id)
            bindings = registry.paper_bindings(
                pair, args[-1], "Tennis", competition_pm=args[-1],
                tournament_stage=known_stage[1] if known_stage is not None else None,
            )
            bindings_by_pair[pair] = bindings
            capture_signal = any(
                registry.match_decision_kind(scope) == match_decisions.SIGNAL for scope in bindings
            )
            for sid in dict.fromkeys(sid for ids in bindings.values() for sid in ids):
                state = {}
                candidate = _replay_pair_frames(
                    *args, strategy_registry=registry, pair_trades=pair_trades,
                    pair_market_frames=pair_market_frames, trend_prices=pair_trend_prices,
                    fixed_strategy=definitions[sid], candidate_state=state, fees=pair_fees,
                    tournament_name=tournament_names.get(pair), capture_signal=capture_signal,
                    **execution_options,
                )
                await anext(candidate)
                runners[pair][sid] = candidate
                candidate_rounds.states[pair, sid] = state
    pending_outcomes = iter(outcomes)
    outcome = next(pending_outcomes, None)
    log = logging.getLogger("arb-replay-strategy")
    while next_frames or outcome is not None:
        if outcome is not None and (not next_frames or outcome.ts_event <= next_frames[0][0]):
            if registry.has_stage_decisions:
                outcome = replace(outcome, tournament_stage=stage_at(outcome.game_id, outcome.ts_event))
            pm = {inputs[pair][-1] for pair, _, _ in outcome.scopes if pair in inputs}
            if candidate_rounds is None:
                registry.apply_result(outcome, log.error, competitions_pm=pm)
            else:
                pairs = sorted(candidate_rounds._game_pairs.get(outcome.game_id, ()))
                if native_execution:
                    for pair in pairs:
                        for sid in candidate_rounds._active_candidates.get(pair, ()):
                            await candidate_rounds.states[pair, sid]["paper"].close()
                records = candidate_rounds.result(outcome, pm, audit, native_execution=native_execution)
                if audit is not None:
                    audit.extend(records)
                for pair in pairs:
                    for sid, candidate in runners.pop(pair, {}).items():
                        state = candidate_rounds.states[pair, sid]
                        if audit is not None:
                            audit.append(_candidate_orders(
                                pair, outcome.game_id, sid, (state["cache"].orders(), state["denials"]),
                            ))
                        await state["paper"].close()
                        await candidate.aclose()
                    for sid in definitions:
                        candidate_rounds.states.pop((pair, sid), None)
            if registry.has_match_decisions:
                registry.discard_match_decision(outcome.game_id)
            finished.add(outcome.game_id)
            game_selections[outcome.game_id].evicted = True
            outcome = next(pending_outcomes, None)
            continue
        timestamp, pair, frames = heappop(next_frames)
        game = inputs[pair][1]
        stage = stage_at(game, timestamp)
        selection = game_selections.get(game)
        if selection is not None and selection.snapshot is None and not selection.pacified_strategies:
            selection.tournament_stage = stage
        if candidate_rounds is not None and game not in finished and runners.get(pair):
            bindings = bindings_by_pair[pair]
            if registry.has_stage_decisions:
                competition = inputs[pair][-1]
                bindings = registry.paper_bindings(
                    pair, competition, "Tennis", competition_pm=competition, tournament_stage=stage,
                )
            active_candidates = frozenset(sid for ids in bindings.values() for sid in ids)
            if timestamp in inputs[pair][2] and timestamp not in inputs[pair][7]:
                candidate_rounds._game_pairs[game].add(pair)
                candidate_rounds._active_candidates[pair] = active_candidates.intersection(runners[pair])
                candidate_rounds._enter_rounds(game, {
                    scope: (candidate_rounds._rounds[scope], ids)
                    for scope, ids in bindings.items() if scope in registry.selection_snapshot()
                }, False)
            for sid, candidate in tuple(runners[pair].items()):
                state = candidate_rounds.states[pair, sid]
                state["skip_strategy"] = sid not in active_candidates
                _, candidate_result = await anext(candidate)
                if (signal := state.get("first_signal")) is not None and signal[0] == timestamp:
                    selection.first_signals[sid] = signal[1]
                if candidate_result is not None:
                    del runners[pair][sid]
                    if audit is not None:
                        audit.append(_candidate_orders(pair, game, sid, candidate_result))
        next_timestamp, result = await anext(frames)
        if selection is not None:
            selection.first_signals.clear()
        if result is None:
            heappush(next_frames, (next_timestamp, pair, frames))
        else:
            results[pair] = result
    if candidate_rounds is not None:
        for pair, candidates in runners.items():
            for sid, candidate in candidates.items():
                state = candidate_rounds.states[pair, sid]
                paper, cache = state["paper"], state["cache"]
                if audit is not None:
                    audit.append(_candidate_orders(
                        pair, inputs[pair][1], sid, (cache.orders(), state["denials"]),
                    ))
                await paper.close()
                await candidate.aclose()
    return results


def _candidate_orders(pair, game, sid, result):
    return {
        "kind": "candidate_orders", "pair_id": pair, "game_id": game, "strategy_id": sid,
        "orders": [_order_record(order) for order in result[0]], "denials": result[1],
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _format_time(timestamp_ns: int) -> str:
    value = datetime.fromtimestamp(timestamp_ns / 1_000_000_000, UTC)
    return value.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _write_xlsx(path: Path, rows: list[dict], metadata: dict) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.styles import PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    detail = workbook.active
    detail.title = "赛中订单生命周期"
    headers = [
        "比赛",
        "game_id",
        "订单ID",
        "来源树",
        "origin",
        "intent",
        "magic",
        "venue",
        "outcome",
        "side",
        "限价",
        "qty",
        "最终状态",
        "提交时间(北京)",
        "提交事件",
        "提交比分",
        "触发次数比(YES:NO)",
        "提交盘",
        "模拟成交时间(北京)",
        "模拟成交价",
        "模拟成交比分",
        "模拟成交盘",
        "撤单时间(北京)",
        "撤单比分",
        "撤单盘",
        "撤单原因",
        "position_id",
        "订单归属策略",
    ]
    detail.append(headers)
    for row in rows:
        for order in row["orders"]:
            detail.append(
                [
                    row["pair"].removeprefix("Tennis|").replace("|", " vs "),
                    row["game_id"],
                    order["client_order_id"],
                    order["source_tree"],
                    order["origin"],
                    order["intent"],
                    order["magic"],
                    order["venue"],
                    order["outcome"],
                    order["side"],
                    order["limit_price"],
                    order.get("filled_quantity", order["quantity"])
                    if order["status"] == "FILLED" else order["quantity"],
                    order["status"],
                    _format_time(order["submit_ts_ns"]),
                    order["submit_event"],
                    order["submit_score"],
                    order["trigger_ratio"],
                    order["submit_period"],
                    _format_time(order["fill_ts_ns"]) if order["fill_ts_ns"] else "",
                    order["fill_price"],
                    order["fill_score"],
                    order["fill_period"],
                    _format_time(order["cancel_ts_ns"]) if order["cancel_ts_ns"] else "",
                    order["cancel_score"],
                    order["cancel_period"],
                    order["cancel_reason"],
                    order["position_id"],
                    order.get("strategy_id", ""),
                ],
            )

    summary = workbook.create_sheet("比赛汇总")
    summary.append(
        [
            "比赛",
            "game_id",
            "最终比分",
            "胜方",
            "赛中订单数",
            "BUY",
            "SELL",
            "模拟成交",
            "未成交挂单",
            "已撤单",
            "赛中风控拒绝计划",
            "已采first_price",
            "已采start_price",
            "已有trend_price",
        ],
    )
    for row in rows:
        summary.append(
            [
                row["pair"].removeprefix("Tennis|").replace("|", " vs "),
                row["game_id"],
                row["final_score"],
                row["winner"],
                len(row["orders"]),
                sum(order["side"] == "BUY" for order in row["orders"]),
                sum(order["side"] == "SELL" for order in row["orders"]),
                sum(order["status"] == "FILLED" for order in row["orders"]),
                sum(order["status"] == "OPEN" for order in row["orders"]),
                sum(order["status"] == "CANCELED" for order in row["orders"]),
                len(row["denials"]),
                bool(row["final_price_state"].get("first_price")),
                bool(row["final_price_state"].get("start_price")),
                bool(row["final_price_state"].get("trend_price")),
            ],
        )

    notes = workbook.create_sheet("回放说明")
    notes.append(["项目", "值"])
    for key, value in metadata.items():
        notes.append([key, value])
    notes.append(["口径", "按日志时间顺序重新执行当前策略树;不是读取历史下单瞬间。"])
    notes.append(["范围", "运行完整 PRE/IN_PLAY 状态,报表展示 pair catalog 内 origin=in_game 的 ATP/WTA 订单。"])
    notes.append(["执行机制", "复用 PolymarketPaperExchange / PaperStore;逐场把日志 PM bid/ask 帧注入 paper matcher。"])
    notes.append(
        [
            "模拟限制",
            "日志只有 best bid/ask,无法还原队列、深度和部分成交;触价按全额成交,结果不是实盘成交。",
        ],
    )
    notes.append(["撮合", "新单交叉时按对手最优价成交;后续盘口触价时按订单限价成交,与 PM paper 口径一致。"])
    notes.append(
        [
            "pair_in_flight",
            "反事实回放默认忽略历史忙状态。显式复用时仍更新价格状态和模拟撮合，只跳过策略树。",
        ],
    )
    notes.append(
        [
            "趋势基准",
            "优先按日志中的趋势基准更新帧恢复。旧日志从盘口快照重建，并用同次评估的 TrendGate 方向校准。",
        ],
    )

    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
        for index, column in enumerate(sheet.columns, start=1):
            width = min(max(len(str(cell.value or "")) for cell in column) + 2, 60)
            sheet.column_dimensions[get_column_letter(index)].width = width
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def _load_paper_frames(path: Path, pairs: set[str]) -> tuple[dict, dict]:
    trades = defaultdict(list)
    markets = defaultdict(list)
    with _open_text(path) as stream:
        for number, line in enumerate(stream, 1):
            if TRADE_FRAME_MARKER in line:
                marker, frames = TRADE_FRAME_MARKER, trades
            elif MARKET_FRAME_MARKER in line:
                marker, frames = MARKET_FRAME_MARKER, markets
            else:
                continue
            _, _, payload = ANSI.sub("", line).partition(marker)
            frame = json.loads(payload)
            if frame["pair_id"] in pairs:
                frame["_line"] = number
                frames[frame["pair_id"]].append(frame)
    return dict(trades), dict(markets)


def _load_public_trade_frames(path: Path, pairs: set[str]) -> dict[str, list[dict]]:
    return _load_paper_frames(path, pairs)[0]


def _load_trend_prices(path: Path, pairs: set[str]) -> dict[str, list[tuple[int, dict]]]:
    updates = defaultdict(list)
    with _open_text(path) as stream:
        for raw in stream:
            if "Trend price updated: " not in raw:
                continue
            line = ANSI.sub("", raw.rstrip())
            match = TREND_PRICE_RE.search(line)
            if match and match[1] in pairs and (timestamp := _timestamp_ns(line)) is not None:
                updates[match[1]].append((timestamp, ast.literal_eval(match[2])))
    return dict(updates)


def _load_replay_fees(path, inputs, catalog, assumed):
    rates = {pair: {"*": assumed} for pair in inputs}
    for pair in inputs:
        if (rate := catalog.get(pair, {}).get("taker_fee_rate")) is not None:
            rates[pair]["*"] = Decimal(str(rate))
    with _open_text(path) as stream:
        for line in stream:
            if "Paper market fees: " not in line:
                continue
            record = json.loads(ANSI.sub("", line).split("Paper market fees: ", 1)[1])
            if record["pair_id"] not in rates:
                continue
            pair_rates = rates[record["pair_id"]]
            for outcome, _, rate in record["markets"]:
                outcome = {"home": "yes", "away": "no"}.get(outcome, outcome)
                if outcome in {"yes", "no"}:
                    token = INSTRUMENT_IDS["POLYMARKET", outcome]
                    value = Decimal(rate)
                    if token in pair_rates and pair_rates[token] != value:
                        raise ValueError(f"{record['pair_id']}: 日志期间 PM 费率变更，暂无法回放动态选策")
                    pair_rates[token] = value
    return rates


def _export_logged_paper_audit(path, output):
    markers = {
        "Paper order accepted: ": "order_accepted",
        "Paper order canceled: ": "order_canceled",
        "Paper fill: ": "fill",
        "Paper comparison fill: ": "live_fill",
        "Paper comparison result: ": "pair_result",
        "Paper decision input: ": "decision_input",
        "Paper decision result: ": "decision_result",
        "Paper market fees: ": "market_fees",
        MARKET_FRAME_MARKER: "market_frame",
        "Binding decision failed: ": "decision_error",
        "Match decision: ": "match_decision",
    }
    count = 0
    with _open_text(path) as source, output.open("w") as target:
        for number, raw in enumerate(source, 1):
            for marker, kind in markers.items():
                if marker not in raw:
                    continue
                line = ANSI.sub("", raw.rstrip())
                payload = line.split(marker, 1)[1]
                record = {
                    "kind": kind, "line": number, "ts_ns": _timestamp_ns(line),
                    "data": json.loads(payload) if payload.startswith("{") else payload,
                }
                target.write(json.dumps(record, ensure_ascii=False) + "\n")
                count += 1
                break
            else:
                if "Strategy evaluate scheduled: " in raw and ", handover=" in raw:
                    line = ANSI.sub("", raw.rstrip())
                    data = line.split("Strategy evaluate scheduled: ", 1)[1].split(", order_books=", 1)[0]
                    target.write(json.dumps({
                        "kind": "route", "line": number, "ts_ns": _timestamp_ns(line), "data": data,
                    }, ensure_ascii=False) + "\n")
                    count += 1
    print(f"在线 Paper 审计: {output}（{count} 条）")


async def _main(args) -> int:
    config = json.loads(args.config.read_text())
    catalog = _load_pair_catalog(args.pair_catalog) if args.pair_catalog else {}
    tournament_names = {
        pair: (row.get("tournament_stage") or {}).get("tournament")
        for pair, row in catalog.items()
    }
    selected_pairs = {
        f"Tennis|{value}" if not value.startswith("Tennis|") else value for value in args.pair
    }
    if catalog:
        selected_pairs = (selected_pairs & set(catalog)) if selected_pairs else set(catalog)
    (
        evaluations,
        scores,
        phases,
        serves,
        start_prices,
        game_ids,
        skipped,
        historical_trends,
        all_pairs,
    ) = _parse_log(args.log, selected_pairs, catalog)
    trades, market_frames = _load_paper_frames(args.log, set(evaluations))
    trend_prices = _load_trend_prices(args.log, set(evaluations))
    inputs = {
        pair: (
            pair,
            game_ids.get(pair, 0),
            evaluations[pair],
            scores.get(pair, []),
            phases.get(pair, []),
            serves.get(pair, []),
            start_prices.get(pair, []),
            skipped.get(pair, set()) if args.use_historical_pair_in_flight else set(),
            historical_trends.get(pair, {}),
            config,
            str(catalog.get(pair, {}).get("competition") or args.competition),
        )
        for pair in sorted(evaluations)
    }
    confirmed_winners = {}
    dynamic_results = {}
    decision_audit = []
    has_decisions = any(binding.get("decision") is not None for binding in config["strategy"]["bindings"])
    native_execution = getattr(args, "nt_execution", False)
    if native_execution and not has_decisions:
        outcomes = {outcome.game_id: outcome for outcome in _load_match_outcomes(args.log)}
        native_fees = _load_replay_fees(args.log, inputs, catalog, getattr(args, "assume_pm_taker_fee", None))
    if has_decisions:
        registry = build_strategy_registry(
            SimpleNamespace(**config["strategy"]), arbitrage_share=config["arbitrage"]["share"],
        )
        outcomes = _load_match_outcomes(args.log)
        if not outcomes:
            raise ValueError("动态选策回放需要含已确认比赛结果的日志")
        if any(not game_ids.get(pair) for pair in inputs):
            raise ValueError("动态选策回放需要 pair catalog 提供每场比赛的 game_id")
        confirmed_winners = {outcome.game_id: outcome.winner for outcome in outcomes}
        fees = None
        if native_execution or registry.uses_paper_decisions:
            if config.get("execution", {}).get("paper", {}).get("runtime_prior", False):
                raise ValueError("离线候选选策回放仅支持 runtime_prior=false")
            if any(strategy.order_filled_tree is not None for strategy in registry.definitions().values()):
                raise ValueError("离线候选选策回放暂不支持 order_filled_tree")
            fees = _load_replay_fees(args.log, inputs, catalog, getattr(args, "assume_pm_taker_fee", None))
        dynamic_results = await _replay_dynamic(
            inputs, registry, outcomes, trades, market_frames=market_frames,
            trend_prices=trend_prices, fees=fees, audit=decision_audit,
            tournament_stages=_load_tournament_stages(args.log) if (
                registry.has_stage_decisions or registry.has_match_decisions
            ) else None,
            tournament_names=tournament_names, native_execution=native_execution,
        )
    rows = []
    for pair, replay_args in inputs.items():
        if has_decisions:
            result = dynamic_results[pair]
        elif native_execution:
            outcome = outcomes.get(game_ids.get(pair))
            result = await _replay_pair(
                *replay_args, pair_trades=trades.get(pair, ()), pair_market_frames=market_frames.get(pair, ()),
                trend_prices=trend_prices.get(pair, ()), tournament_name=tournament_names.get(pair),
                native_execution=True, outcome=outcome, fees=native_fees[pair],
            )
        elif pair in trades or pair in market_frames or pair in trend_prices:
            result = await _replay_pair(
                *replay_args, pair_trades=trades.get(pair, ()), pair_market_frames=market_frames.get(pair, ()),
                trend_prices=trend_prices.get(pair, ()),
                tournament_name=tournament_names.get(pair),
            )
        else:
            result = await _replay_pair(*replay_args, tournament_name=tournament_names.get(pair))
        all_orders, denials, positions, balance, final_price_state, *settlement = result
        pair_score_rows = scores.get(pair) or [(None, "", "", "")]
        final_score = pair_score_rows[-1][1]
        winner = (
            confirmed_winners.get(game_ids.get(pair))
            if dynamic_results else (
                {"home": "yes", "away": "no"}.get(outcome.winner)
                if native_execution and outcome is not None else _winner_from_score(final_score)
            )
        )
        orders = [
            _order_record(order)
            for order in all_orders
            if _tag_value(order, "origin") == "in_game"
        ]
        in_game_denials = [denial for denial in denials if denial["phase"] == "IN_PLAY"]
        rows.append(
            {
                "pair": pair,
                "game_id": game_ids.get(pair, 0),
                "orders": orders,
                "denials": in_game_denials,
                "positions": [
                    {
                        "position_id": position.id,
                        "instrument_id": position.instrument_id,
                        "quantity": position.quantity,
                        "opening_order_id": position.opening_order_id,
                        "avg_px_open": position.avg_px_open,
                    }
                    for position in positions
                ],
                "ending_balance": balance,
                **({"settlement_payout": settlement[0]} if settlement else {}),
                "final_score": final_score,
                "winner": winner,
                "final_price_state": {
                    "first_price": dict(final_price_state.first_price),
                    "start_price": dict(final_price_state.start_price),
                    "trend_price": dict(final_price_state.trend_price),
                },
            }
        )
        print(f"{pair}: final={final_score or '-'} winner={winner or '-'}")
        if not orders and not in_game_denials:
            print("  无赛中订单或风控拒绝")
        for order in orders:
            print(
                f"  {order['submit_score']} {order['submit_period']} "
                f"{order['side']} {order['outcome']}@{order['limit_price']} {order['status']}",
            )
        for denial in in_game_denials:
            print(f"  {denial['score']} {denial['period']} {denial['reason']}")
    if args.output:
        args.output.write_text(json.dumps(rows, ensure_ascii=False, indent=2))
        print(f"JSON: {args.output}")
    audit_path = getattr(args, "decision_audit", None)
    if audit_path is None and decision_audit and (report := args.output or args.xlsx):
        audit_path = report.with_suffix(".decisions.json")
    if audit_path is not None:
        audit_path.write_text(json.dumps(decision_audit, ensure_ascii=False, indent=2, default=str))
        print(f"选策审计: {audit_path}")
    if args.xlsx:
        metadata = {
            "日志": str(args.log.resolve()),
            "日志 SHA256": _sha256(args.log),
            "配置": str(args.config.resolve()),
            "配置 SHA256": _sha256(args.config),
            "pair catalog": str(args.pair_catalog.resolve()) if args.pair_catalog else "-",
            "catalog SHA256": _sha256(args.pair_catalog) if args.pair_catalog else "-",
            "日志全部 pair": len(all_pairs),
            "纳入 pair": len(evaluations),
            "排除 pair": len(all_pairs - set(evaluations)),
            "生成时间": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "模拟执行": "NT L1" if native_execution else "Paper",
            "历史 pair_in_flight": "复用" if args.use_historical_pair_in_flight else "忽略",
            "趋势基准更新帧": sum(map(len, trend_prices.values())),
            "公开成交帧": sum(map(len, trades.values())),
            "Paper 纯撮合盘口帧": sum(map(len, market_frames.values())),
            "动态选策审计": str(audit_path) if audit_path is not None else "-",
            "start_price": (
                "优先采用实盘价格记录。中途接入且无平局价格记录时用非零平局前最近的合格盘口重建。"
            ),
        }
        _write_xlsx(args.xlsx, rows, metadata)
        print(f"Excel: {args.xlsx}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path, help="nohup.out 或 .gz 日志")
    parser.add_argument("--config", type=Path, default=Path("arb_config.json"))
    parser.add_argument(
        "--pair", action="append", default=[], help="选手1|选手2; 可重复,缺省回放全部"
    )
    parser.add_argument(
        "--competition", default="ATP Main Tour", help="日志缺少 competition 时使用的分类占位"
    )
    parser.add_argument("--pair-catalog", type=Path, help="pair_id/game_id/competition JSON 数组")
    parser.add_argument(
        "--use-historical-pair-in-flight",
        action="store_true",
        help="按历史 pair_in_flight 跳过策略树，仍更新价格状态和模拟撮合。默认关闭",
    )
    parser.add_argument("--nt-execution", action="store_true", help="使用 NT 模拟交易所执行回放的 PM 订单")
    parser.add_argument("--output", type=Path, help="可选 JSON 输出")
    parser.add_argument("--decision-audit", type=Path, help="候选订单、轮次统计和选策结果 JSON")
    parser.add_argument("--export-logged-paper-audit", type=Path, help="只提取在线 Paper 审计日志到 JSONL")
    parser.add_argument("--assume-pm-taker-fee", type=Decimal, help="日志和目录缺少费率时使用的显式估算系数")
    parser.add_argument("--xlsx", type=Path, help="可选 Excel 输出")
    args = parser.parse_args()
    if args.export_logged_paper_audit is not None:
        if args.log.resolve() == args.export_logged_paper_audit.resolve():
            parser.error("审计输出不能覆盖源日志")
        _export_logged_paper_audit(args.log, args.export_logged_paper_audit)
        return 0
    if args.assume_pm_taker_fee is not None and (
        not args.assume_pm_taker_fee.is_finite() or not 0 <= args.assume_pm_taker_fee <= 1
    ):
        parser.error("--assume-pm-taker-fee 必须在 0 到 1 之间")
    register_builtin_checks_and_actions()
    logging.disable(logging.INFO)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
