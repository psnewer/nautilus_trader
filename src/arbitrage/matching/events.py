"""
Matching 自定义 Data 事件 —— `MatchedPair` / `PairEvicted`。

`MarketMatchingActor` 成功注册 anchor↔tradable 后发 `MatchedPair`，Strategy 订阅决策；
真正移除已注册 pair 后发 `PairEvicted`，供 Execution 等消费者释放 pair 级资源。
**risk/portfolio/session 不订 `MatchedPair`**——它们经 `PairRegistry` pull 拿 pair_id
(注册与发布同 tick 内由 matching 完成，语义同步)。

走 NT `@customdataclass`(`nautilus_trader.model.custom`)注册为可发布 Data 类型 +
可序列化(arrow + serializer)。同 `InstrumentsRefreshed` 模式。
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field
from typing import Any

import pyarrow as pa

from nautilus_trader.core import Data
from nautilus_trader.model.custom import customdataclass


TOPIC_MATCH_OUTCOME = "arbitrage.match_outcome"


@dataclass(frozen=True, slots=True)
class MatchOutcome:
    """确认终场和胜方后同步发布的进程内事件。"""

    game_id: int
    winner: str
    source: str
    ts_event: int
    scopes: tuple[tuple[str | None, str | None, str | None], ...]
    tournament_stage: str | None = None


@customdataclass
class MatchedPair(Data):
    """跨 venue 匹配上的一个事件 + 各 venue 方向腿的 instrument_id。

    Fields(`@customdataclass` 自动注入 `ts_event` / `ts_init`):
    - `pair_id`           稳定 ID(matching 算出,见架构 §4.3;#228 market 级)
    - `event_key`         所属 event(#228:`competition|home|away`;2-way == pair_id 基础部分)
    - `sport`             标准化 sport
    - `competition`       联赛名(**不是** pair_id,#34)
    - `outcomes`          pair 互斥 outcome 集,统一为 `["yes","no"]`
    - `anchor_instrument_ids` 非交易 anchor 腿(PMSPORTS 等),不参与套利
    - `tradable_instrument_ids` 所有可交易腿,供 strategy/risk 使用
    - `venue_instrument_ids` 按 venue 分组的可交易腿
    - `order_books_managed` Matching 是否已建立 managed order books，供 Strategy 无缝接管
    - `confidence`        total_confidence = home_confidence + away_confidence
    """

    pair_id: str
    sport: str
    competition: str
    confidence: float
    event_key: str = ""
    outcomes: list[str] = field(default_factory=list)
    anchor_instrument_ids: list[str] = field(default_factory=list)
    tradable_instrument_ids: list[str] = field(default_factory=list)
    venue_instrument_ids: dict[str, list[str]] = field(default_factory=dict)
    order_books_managed: bool = False

    _schema = pa.schema(
        {
            "pair_id": pa.string(),
            "event_key": pa.string(),
            "sport": pa.string(),
            "competition": pa.string(),
            "outcomes": pa.list_(pa.string()),
            "anchor_instrument_ids": pa.list_(pa.string()),
            "tradable_instrument_ids": pa.list_(pa.string()),
            "venue_instrument_ids": pa.map_(pa.string(), pa.list_(pa.string())),
            "order_books_managed": pa.bool_(),
            "confidence": pa.float64(),
            "ts_event": pa.int64(),
            "ts_init": pa.int64(),
        },
        metadata={"type": "MatchedPair"},
    )

    def __post_init__(self) -> None:
        if not self.tradable_instrument_ids and self.venue_instrument_ids:
            self.tradable_instrument_ids = _flatten_venue_ids(self.venue_instrument_ids)
        if not self.outcomes:
            self.outcomes = ["yes", "no"]
        if not self.event_key:
            self.event_key = self.pair_id      # #228 兼容默认:2-way 基础形态下两者一致

    def to_dict(self, to_arrow: bool = False) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "event_key": self.event_key,
            "sport": self.sport,
            "competition": self.competition,
            "outcomes": list(self.outcomes),
            "anchor_instrument_ids": list(self.anchor_instrument_ids),
            "tradable_instrument_ids": list(self.tradable_instrument_ids),
            "venue_instrument_ids": {
                str(venue).upper(): list(ids)
                for venue, ids in (self.venue_instrument_ids or {}).items()
            },
            "order_books_managed": self.order_books_managed,
            "confidence": self.confidence,
            "ts_event": self.ts_event,
            "ts_init": self.ts_init,
        }

    @staticmethod
    def from_dict(values: dict[str, Any]) -> "MatchedPair":
        venue_ids = _normalize_venue_instrument_ids(values.get("venue_instrument_ids"))
        tradable_ids = list(
            values.get("tradable_instrument_ids")
            or _flatten_venue_ids(venue_ids)
        )
        anchor_ids = list(values.get("anchor_instrument_ids") or [])
        return MatchedPair(
            ts_event=values["ts_event"],
            ts_init=values["ts_init"],
            pair_id=values["pair_id"],
            event_key=str(values.get("event_key") or ""),
            sport=values["sport"],
            competition=values["competition"],
            outcomes=list(values.get("outcomes") or []),
            confidence=float(values["confidence"]),
            anchor_instrument_ids=anchor_ids,
            tradable_instrument_ids=tradable_ids,
            venue_instrument_ids=venue_ids,
            order_books_managed=bool(values.get("order_books_managed", False)),
        )


@customdataclass
class PairEvicted(Data):
    """Matching 已从 `PairRegistry` 移除的 pair。

    该事件是 pair 生命周期的消费侧清理信号；`reason` 只用于诊断，
    不参与清理判定。
    """

    pair_id: str
    reason: str = ""

    _schema = pa.schema(
        {
            "pair_id": pa.string(),
            "reason": pa.string(),
            "ts_event": pa.int64(),
            "ts_init": pa.int64(),
        },
        metadata={"type": "PairEvicted"},
    )

    def to_dict(self, to_arrow: bool = False) -> dict[str, Any]:
        return {
            "pair_id": self.pair_id,
            "reason": self.reason,
            "ts_event": self.ts_event,
            "ts_init": self.ts_init,
        }

    @staticmethod
    def from_dict(values: dict[str, Any]) -> "PairEvicted":
        return PairEvicted(
            ts_event=values["ts_event"],
            ts_init=values["ts_init"],
            pair_id=values["pair_id"],
            reason=str(values.get("reason") or ""),
        )


def _normalize_venue_instrument_ids(value: Any) -> dict[str, list[str]]:
    if not value:
        return {}
    if isinstance(value, dict):
        return {str(venue).upper(): list(ids) for venue, ids in value.items()}
    return {str(venue).upper(): list(ids) for venue, ids in list(value)}


def _flatten_venue_ids(venue_ids: dict[str, list[str]]) -> list[str]:
    out: list[str] = []
    for ids in venue_ids.values():
        out.extend(ids)
    return out
