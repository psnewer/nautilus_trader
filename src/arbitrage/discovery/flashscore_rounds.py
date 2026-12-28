"""发现阶段补齐 Flashscore 签表轮次。"""

from __future__ import annotations

import asyncio
import re

from nautilus_trader.core.nautilus_pyo3 import HttpError
from nautilus_trader.core.nautilus_pyo3 import HttpTimeoutError
from src.arbitrage.matching.engine import MatchEngine
from src.arbitrage.matching.flashscore import FLASHSCORE_FEED_BASE
from src.arbitrage.matching.flashscore import FLASHSCORE_HEADERS
from src.arbitrage.matching.flashscore import map_flashscore_events
from src.arbitrage.matching.flashscore import parse_flashscore_feed
from src.arbitrage.matching.normalizer import events_from_instruments


_ID = re.compile(r"[A-Za-z0-9]{8}")


def _records(payload: str):
    for block in payload.split("~"):
        yield dict(field.split("÷", 1) for field in block.split("¬") if "÷" in field)


def _draw_refs(payload: str) -> dict[str, tuple[str, str, str]]:
    refs = {}
    draw = None
    for record in _records(payload):
        if "ZA" in record:
            edition, stage = record.get("ZE", ""), record.get("ZC", "")
            draw = (edition, stage, record["ZA"]) if _ID.fullmatch(edition) and _ID.fullmatch(stage) else None
        if "AA" in record and draw is not None:
            refs[record["AA"]] = draw
    return refs


def parse_draw_rounds(payload: str) -> dict[str, tuple[int, str]]:
    """RN 给出签表列顺序；RI 标记当前列，随后各场用 AA 索引。"""
    rounds = {}
    matches = {}
    current = None
    for record in _records(payload):
        if "RN" in record:
            rounds = {}
            current = None
            for column, label in enumerate(record["RN"].split("|"), 1):
                key, sep, name = label.partition("_")
                if sep and key and name:
                    rounds[key] = (column, name)
        if "RI" in record:
            current = rounds.get(record["RI"])
        game_id = record.get("AA")
        if current is not None and game_id and _ID.fullmatch(game_id):
            matches[game_id] = current
    return matches


def tournament_stage(title: str, column: int, label: str) -> str:
    """先区分签表类型，再把签表列折叠为六个选策阶段。"""
    title = title.casefold()
    label = label.strip().casefold()
    if " - qualification" in title:
        return "qualifying_first" if column == 1 else "qualifying_later"
    if label == "semi-finals":
        return "main_later"
    if re.search(r"\b(?:group [a-z0-9]+|round robin|wild card)\b", title):
        return "other"
    if label == "final":
        return "final"
    if label == "quarter-finals" or re.fullmatch(
        r"1/\d+-finals|round of \d+|\d+(?:st|nd|rd|th) round", label,
    ):
        return "main_first_two" if column <= 2 else "main_later"
    return "other"


class FlashscoreRoundDiscovery:
    def __init__(self) -> None:
        self._games: dict[int, dict] = {}
        self._draws: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}
        self._engine = MatchEngine()

    async def enrich(self, client, instruments) -> dict[int, dict]:
        by_game = {}
        for instrument in instruments:
            info = instrument.info
            if not info or str(info.get("competition_raw", "")).lower() not in {"atp", "wta"}:
                continue
            game_id = info.get("game_id")
            if game_id is not None and str(game_id).isdigit():
                by_game.setdefault(int(game_id), []).append(instrument)
        self._games = {gid: value for gid, value in self._games.items() if gid in by_game}
        for gid, value in self._games.items():
            for instrument in by_game[gid]:
                instrument.info["flashscore_round"] = dict(value)
        pending = [legs[0] for gid, legs in by_game.items() if gid not in self._games]
        if not pending:
            return {}

        feed = await self._fetch(client, "f_2_0_2_en_1")
        refs = _draw_refs(feed)
        active_draws = {(value["edition_id"], value["draw_id"]) for value in self._games.values()}
        active_draws.update((edition, stage) for edition, stage, _ in refs.values())
        self._draws = {key: value for key, value in self._draws.items() if key in active_draws}
        # 同一 Flashscore 场次已归属时，不再作为其它 game_id 的匹配候选。
        used = {value["event_id"] for value in self._games.values()}
        events = [
            event for event in parse_flashscore_feed(feed, include_scheduled=True)
            if event.status != "3" and event.event_id not in used
        ]
        # 同一对选手若对应多个本地比赛，等后续刷新消除歧义。
        anchors = events_from_instruments(pending)
        anchors = [anchor for anchor in anchors if len(anchor.legs) == 1]
        matches = map_flashscore_events(anchors, events, self._engine)
        needed = set()
        for match in matches.values():
            if ref := refs.get(match.event_id):
                key = ref[:2]
                if match.event_id not in self._draws.get(key, {}):
                    needed.add(key)
        limit = asyncio.Semaphore(4)

        async def load(key):
            async with limit:
                try:
                    return key, parse_draw_rounds(await self._fetch(client, f"dr_{key[0]}_{key[1]}"))
                except (HttpError, HttpTimeoutError, RuntimeError, OSError, ValueError):
                    return key, {}

        for key, draw in await asyncio.gather(*(load(key) for key in sorted(needed))):
            if draw:
                self._draws[key] = draw

        resolved = {}
        for gid, match in matches.items():
            ref = refs.get(match.event_id)
            if ref is None:
                continue
            edition, stage, title = ref
            entry = self._draws.get((edition, stage), {}).get(match.event_id)
            if entry is None:
                continue
            column, label = entry
            value = {
                "event_id": match.event_id, "edition_id": edition, "draw_id": stage,
                "tournament": title, "round": label, "column": column,
                "stage": tournament_stage(title, column, label),
            }
            self._games[gid] = value
            for instrument in by_game[gid]:
                instrument.info["flashscore_round"] = dict(value)
            resolved[gid] = value
        return resolved

    @staticmethod
    async def _fetch(client, feed: str) -> str:
        response = await client.get(
            f"{FLASHSCORE_FEED_BASE}/{feed}", headers=FLASHSCORE_HEADERS, timeout_secs=4,
        )
        if response.status != 200:
            raise RuntimeError(f"Flashscore feed {feed}: HTTP {response.status}")
        return response.body.decode("utf-8")
