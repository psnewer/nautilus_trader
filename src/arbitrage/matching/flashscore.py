"""Flashscore 网球 live feed 解析与 PMSPORTS anchor 映射。"""

from __future__ import annotations

from dataclasses import dataclass

from src.arbitrage.matching.engine import MatchEngine
from src.arbitrage.matching.normalizer import NormalizedEvent
from src.arbitrage.matching.normalizer import normalize_team_name


# AC 区分正常完赛、赛中退赛和开赛前弃权。
_TERMINAL_STAGES = frozenset({"3", "8", "9"})
FLASHSCORE_FEED_BASE = "https://global.flashscore.ninja/2/x/feed"
FLASHSCORE_HEADERS = {
    "Accept": "text/plain",
    "Origin": "https://www.flashscore.com",
    "Referer": "https://www.flashscore.com/",
    "User-Agent": "Mozilla/5.0",
    "x-fsign": "SW9D1eZo",
}


@dataclass(frozen=True, slots=True)
class FlashscoreEvent:
    event_id: str
    status: str
    home_team: str
    away_team: str
    score: str
    first_serve: str | None
    raw: dict[str, str]

    @property
    def winner(self) -> str | None:
        if self.status != "3":
            return None
        return {"1": "home", "2": "away"}.get(self.raw.get("AZ"))


def parse_flashscore_feed(payload: str, *, include_scheduled: bool = False) -> list[FlashscoreEvent]:
    """默认解析赛中与终场记录；Discovery 可同时读取赛前赛程。"""
    by_event_id: dict[str, FlashscoreEvent] = {}
    for record in payload.split("~AA÷")[1:]:
        parsed = _parse_event(record, include_scheduled=include_scheduled)
        if parsed is not None:
            by_event_id[parsed.event_id] = parsed
    return list(by_event_id.values())


def map_flashscore_events(
    anchor_events: list[NormalizedEvent],
    flashscore_events: list[FlashscoreEvent],
    engine: MatchEngine,
    *,
    alternate_names: dict[int, set[tuple[str, str]]] | None = None,
    confirmed_ids: dict[int, str] | None = None,
) -> dict[int, FlashscoreEvent]:
    """同场各来源各自打分，已有比赛关联按 Flashscore ID 延续。"""
    alternate_names = alternate_names or {}
    confirmed_ids = confirmed_ids or {}
    events_by_id = {event.event_id: event for event in flashscore_events}
    mapped: dict[int, FlashscoreEvent] = {}
    used_event_ids = set(confirmed_ids.values())
    rankings: dict[int, dict[str, tuple[float, int]]] = {}
    for anchor in anchor_events:
        game_id = _anchor_game_id(anchor)
        if game_id is None:
            continue
        if game_id in confirmed_ids:
            if event := events_by_id.get(confirmed_ids[game_id]):
                mapped[game_id] = event
            continue
        names = {(anchor.home_team, anchor.away_team)} | alternate_names.get(game_id, set())
        sources = [
            NormalizedEvent(anchor.venue, anchor.sport, anchor.competition, home, away,
                            normalize_team_name(home), normalize_team_name(away))
            for home, away in names
        ]
        scores = rankings.setdefault(game_id, {})
        for event in flashscore_events:
            if event.event_id in used_event_ids:
                continue
            candidate = NormalizedEvent(
                "FLASHSCORE", anchor.sport, anchor.competition, event.home_team, event.away_team,
                normalize_team_name(event.home_team), normalize_team_name(event.away_team),
            )
            for source in sources:
                result = engine.score_pair(source, candidate)
                if result.is_valid:
                    score = (result.total_confidence, result.total_matched_chars)
                    scores[event.event_id] = max(score, scores.get(event.event_id, score))
    # 只接受双方互为唯一最高分的归属，避免同一赛事重复分配。
    claims: dict[str, list[tuple[tuple[float, int], int]]] = {}
    for game_id, scores in rankings.items():
        if scores:
            best = max(scores.values())
            for event_id, score in scores.items():
                if score == best:
                    claims.setdefault(event_id, []).append((score, game_id))
    for event_id, entries in claims.items():
        score, game_id = max(entries)
        if sum(rank == score for rank, _ in entries) == 1 and sum(
            rank == score for rank in rankings[game_id].values()
        ) == 1:
            mapped[game_id] = events_by_id[event_id]
    return mapped


def _parse_event(record: str, *, include_scheduled: bool = False) -> FlashscoreEvent | None:
    event_id, separator, remainder = record.partition("¬")
    if not separator or not event_id:
        return None
    fields = {"AA": event_id}
    for token in remainder.split("¬"):
        key, separator, value = token.partition("÷")
        if separator:
            fields[key] = value

    status = fields.get("AB")
    if status not in {"2", "3"} and not (
        include_scheduled and status == "1" and fields.get("AC") == "1"
    ):
        return None
    if status == "3" and fields.get("AC") not in _TERMINAL_STAGES:
        return None
    home_team = fields.get("AE", "").strip()
    away_team = fields.get("AF", "").strip()
    if not home_team or not away_team:
        return None

    units = _score_units(fields)
    score = ", ".join(f"{home}-{away}" for home, away in units)
    current_serve = fields.get("WC")
    first_serve = None
    if units and units[-1] != (6, 6) and current_serve in {"1", "2"}:
        current_role = "home" if current_serve == "1" else "away"
        first_serve = (
            current_role
            if sum(home + away for home, away in units) % 2 == 0
            else _opposite(current_role)
        )
    return FlashscoreEvent(
        event_id=event_id,
        status=status,
        home_team=home_team,
        away_team=away_team,
        score=score,
        first_serve=first_serve,
        raw=fields,
    )


def _score_units(fields: dict[str, str]) -> tuple[tuple[int, int], ...]:
    units = []
    score_keys = (("BA", "BB"), ("BC", "BD"), ("BE", "BF"), ("BG", "BH"), ("BI", "BJ"))
    for home_key, away_key in score_keys:
        home = fields.get(home_key)
        away = fields.get(away_key)
        if home is None and away is None:
            continue
        if home is None or away is None:
            return ()
        try:
            units.append((int(home), int(away)))
        except ValueError:
            return ()
    return tuple(units)


def _anchor_game_id(anchor: NormalizedEvent) -> int | None:
    if not anchor.legs:
        return None
    info = getattr(anchor.legs[0], "info", None)
    try:
        return int(info.get("game_id")) if isinstance(info, dict) else None
    except (TypeError, ValueError):
        return None


def _opposite(role: str) -> str:
    return "away" if role == "home" else "home"
