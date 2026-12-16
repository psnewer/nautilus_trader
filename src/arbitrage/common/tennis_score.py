"""按 OE 原始赛事名识别网球计分规则。"""

from nautilus_trader.model.identifiers import InstrumentId
from src.arbitrage.common.venues import ORBITEXCH
from src.arbitrage.common.venues import venue_id_from_instrument_id


STANDARD_SET_GAMES = 6
SHORT_SET_GAMES = 4


def tennis_set_games(cache, pair_registry, pair_id: str) -> int:
    """按 OE 赛事名称返回每盘的目标局数。"""
    if cache is not None and pair_registry is not None:
        for value in pair_registry.instrument_ids_for_pair(pair_id):
            if venue_id_from_instrument_id(value) != ORBITEXCH:
                continue
            instrument_id = (
                value if isinstance(value, InstrumentId) else InstrumentId.from_str(str(value))
            )
            instrument = cache.instrument(instrument_id)
            competition = str(getattr(instrument, "competition_name", "") or "")
            if "next" in competition.casefold():
                return SHORT_SET_GAMES
    return STANDARD_SET_GAMES


def tennis_tiebreak_at(set_games: int) -> int:
    """返回双方各赢几局时进入抢七。"""
    return SHORT_SET_GAMES - 1 if set_games == SHORT_SET_GAMES else STANDARD_SET_GAMES


def home_net_breaks(home: int, away: int, set_games: int, *, home_serves_first: bool) -> int:
    """计算一盘主方相对客方的净破发，排除抢七决定局。"""
    tiebreak = tennis_tiebreak_at(set_games)
    home_won_tiebreak = home == tiebreak + 1 and away == tiebreak
    away_won_tiebreak = away == tiebreak + 1 and home == tiebreak
    regular_games = home + away - int(home_won_tiebreak or away_won_tiebreak)
    home_service_games = (regular_games + int(home_serves_first)) // 2
    return home - int(home_won_tiebreak) - home_service_games


def tennis_set_complete(left: int, right: int, set_games: int) -> bool:
    """按局分判断一盘是否结束。"""
    high, low = max(left, right), min(left, right)
    if set_games == SHORT_SET_GAMES:
        return high == SHORT_SET_GAMES and low < SHORT_SET_GAMES
    return (high >= 6 and high - low >= 2) or (high == 7 and low in {5, 6})
