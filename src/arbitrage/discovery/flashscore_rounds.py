"""发现阶段补齐 Flashscore 签表轮次。"""

from __future__ import annotations

import asyncio
import re

from nautilus_trader.core.nautilus_pyo3 import HttpError
from nautilus_trader.core.nautilus_pyo3 import HttpTimeoutError
from src.arbitrage.matching.flashscore import FLASHSCORE_FEED_BASE
from src.arbitrage.matching.flashscore import FLASHSCORE_HEADERS
from src.arbitrage.matching.flashscore import parse_flashscore_feed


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


class FlashscoreDiscovery:
    """按 Flashscore 比赛 ID 保存日历和签表数据。"""

    def __init__(self) -> None:
        self.events = []
        self._refs = {}
        self._draws = {}

    def update_calendar(self, payload: str) -> None:
        self.events = parse_flashscore_feed(payload, include_scheduled=True)
        self._refs = _draw_refs(payload)
        active_draws = {ref[:2] for ref in self._refs.values()}
        self._draws = {key: value for key, value in self._draws.items() if key in active_draws}

    async def load_rounds(self, client, event_ids) -> None:
        needed = set()
        for event_id in event_ids:
            if ref := self._refs.get(event_id):
                key = ref[:2]
                if event_id not in self._draws.get(key, {}):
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

    def round_for(self, event_id: str) -> dict | None:
        ref = self._refs.get(event_id)
        if ref is None:
            return None
        edition, draw_id, title = ref
        entry = self._draws.get((edition, draw_id), {}).get(event_id)
        if entry is None:
            return None
        column, label = entry
        return {
            "event_id": event_id, "edition_id": edition, "draw_id": draw_id,
            "tournament": title, "round": label, "column": column,
            "stage": tournament_stage(title, column, label),
        }

    @staticmethod
    async def _fetch(client, feed: str) -> str:
        response = await client.get(
            f"{FLASHSCORE_FEED_BASE}/{feed}", headers=FLASHSCORE_HEADERS, timeout_secs=4,
        )
        if response.status != 200:
            raise RuntimeError(f"Flashscore feed {feed}: HTTP {response.status}")
        return response.body.decode("utf-8")
