"""需要 DataEngine 完成回执的实时成交帧。"""

from nautilus_trader.core.data import Data
from nautilus_trader.model.data import TradeTick


TRADE_FRAME_PROCESSED = "data.trade_frame.processed"
TRADE_FRAME_READY = "data.trade_frame.ready"


class TradeFrame(Data):
    def __init__(self, tick: TradeTick, complement: TradeTick | None = None) -> None:
        self.tick = tick
        self.ticks = (tick,) if complement is None else (tick, complement)

    @property
    def ts_event(self) -> int:
        return self.tick.ts_event

    @property
    def ts_init(self) -> int:
        return self.tick.ts_init
