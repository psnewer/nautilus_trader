"""
PairRegistry —— 跨组件共享的 instrument_id → pair_id 映射。

**唯一写者**:`MarketMatchingActor`(匹配成功 → `register(pair_id, [所有可交易腿], anchor_instrument_ids=...)`)。
**读者**:`risk._resolve_pair_id` / `portfolio._resolve_pair_id` / `session._pair_id_for` /
strategy(opportunity scan)。

#34 修正:`info["competition"]` 是**联赛名**(EPL/NFL/...),**不是** pair_id;pair_id 由
matching 算法产出。本注册表是 matching → 下游的桥。

P11 归属:有单一自然归属(matching 唯一写、其它只读)→ 放 matching 主方小节 + 交叉引用,
不单独成横切章节(详细设计 `architectures/matching/architecture.md §3.1`)。

**单进程单 asyncio loop,纯内存,无序列化**(同其他套利共享 registry 模式)。
"""

from __future__ import annotations

from typing import Hashable


class PairRegistry:
    """进程级 instrument→pair 映射。线程不安全(单 loop 串行)。

    默认 API 面向可交易腿。PMSPORTS event-anchor 设计落地时,anchor ids 单独登记,
    供 matching/lifecycle 反查,但不默认暴露给 Strategy/Risk/Portfolio。
    """

    def __init__(self) -> None:
        self._by_instrument: dict[Hashable, str] = {}
        # #228:anchor → pair_ids 多值(PMSPORTS 每场唯一锚在 3-way 拆出的多个 role pair 重复登记)
        self._by_anchor: dict[Hashable, set[str]] = {}
        # #250:game_id → pair_ids 多值(PMSPORTS 实时状态事件按 game_id 扇出全部已注册 pair)
        self._by_game: dict[int, set[str]] = {}
        self._game_by_pair: dict[str, int] = {}
        self._tournament_stages: dict[int, str] = {}

    def set_tournament_stage(self, game_id: int, stage: str) -> None:
        self._tournament_stages[game_id] = stage

    def tournament_stage(self, game_id: int | None) -> str | None:
        return self._tournament_stages.get(game_id)

    def clear_tournament_stage(self, game_id: int) -> None:
        self._tournament_stages.pop(game_id, None)

    # ── matching 写入侧 ──────────────────────────────────────────────
    def register(self, pair_id: str, instrument_ids, *, anchor_instrument_ids=(), game_id=None) -> None:
        """匹配成功后把该 pair 的可交易腿和 anchor instrument_id 映射到同一 pair_id。

        幂等:同 pair_id 再 register 时,新腿集合覆盖旧映射(也清理旧腿——若该腿不再属于
        此 pair)。重匹配场景安全。
        """
        # key 归一到 str:matching 写 `str(leg.id)`,但消费者(risk/portfolio/session)用
        # `InstrumentId` 对象查 → 边界统一 str(InstrumentId) 才能命中(否则 dict 恒 miss)。
        new_set = {str(iid) for iid in instrument_ids}
        # 清掉之前属于该 pair_id 但本轮不再包含的腿(罕见:重匹配后腿集合变化)
        stale = [iid for iid, pid in self._by_instrument.items() if pid == pair_id and iid not in new_set]
        for iid in stale:
            del self._by_instrument[iid]
        # 注册本轮所有腿
        for iid in new_set:
            self._by_instrument[iid] = pair_id

        new_anchor_set = {str(iid) for iid in anchor_instrument_ids}
        for iid, pids in list(self._by_anchor.items()):
            if pair_id in pids and iid not in new_anchor_set:
                pids.discard(pair_id)
                if not pids:
                    del self._by_anchor[iid]
        for iid in new_anchor_set:
            self._by_anchor.setdefault(iid, set()).add(pair_id)

        self._unlink_game(pair_id)
        if game_id is not None:
            gid = int(game_id)
            self._by_game.setdefault(gid, set()).add(pair_id)
            self._game_by_pair[pair_id] = gid

    def unregister_pair(self, pair_id: str) -> None:
        """清除该 pair 所有腿映射(可选,主要给重匹配 / 测试用)。"""
        stale = [iid for iid, pid in self._by_instrument.items() if pid == pair_id]
        for iid in stale:
            del self._by_instrument[iid]
        for iid, pids in list(self._by_anchor.items()):
            pids.discard(pair_id)
            if not pids:
                del self._by_anchor[iid]
        self._unlink_game(pair_id)

    def _unlink_game(self, pair_id: str) -> None:
        gid = self._game_by_pair.pop(pair_id, None)
        if gid is None:
            return
        pids = self._by_game.get(gid)
        if pids is not None:
            pids.discard(pair_id)
            if not pids:
                del self._by_game[gid]

    # ── consumers 读取侧 ─────────────────────────────────────────────
    def get(self, instrument_id: Hashable) -> str | None:
        """返回该 instrument 所属 pair_id;未注册返 None(下游组合指标自然不参与该腿)。

        查询侧同样 `str(instrument_id)` 归一 —— 消费者多传 `InstrumentId` 对象,而 key 以 str 存。
        """
        key = str(instrument_id)
        direct = self._by_instrument.get(key)
        if direct is not None:
            return direct
        anchor_pids = self._by_anchor.get(key)
        if anchor_pids:
            return sorted(anchor_pids)[0]   # 锚可属多 pair(#228),兜底返回确定性一个
        return None

    def all_pair_ids(self) -> set[str]:
        out = set(self._by_instrument.values())
        for pids in self._by_anchor.values():
            out |= pids
        return out

    def instrument_ids_for_pair(self, pair_id: str, *, tradable_only: bool = True) -> set[str]:
        """返回该 pair 当前注册的 instrument_id 字符串。

        默认只返回可交易腿,供 Strategy/Risk/Portfolio 使用。`tradable_only=False`
        才包含 anchor ids,用于 matching/lifecycle 观测或测试。
        """
        ids = {iid for iid, pid in self._by_instrument.items() if pid == pair_id}
        if not tradable_only:
            ids |= self.anchor_ids_for_pair(pair_id)
        return ids

    def anchor_ids_for_pair(self, pair_id: str) -> set[str]:
        """返回该 pair 当前注册的 anchor instrument_id 字符串。"""
        return {iid for iid, pids in self._by_anchor.items() if pair_id in pids}

    def game_id_for_pair(self, pair_id: str) -> int | None:
        """#250:pair → game_id(strategy 在 MatchedPair 到达时反查,发起该场 sports 订阅)。"""
        return self._game_by_pair.get(pair_id)

    def pair_ids_for_game(self, game_id) -> set[str]:
        """#250:按 game_id 反查当前注册的全部 pair(3-way 同场多 pair 扇出;未知 game 返空集)。

        路由键统一 game_id(非 anchor instrument_id):PM-anchor 路径注册的 pair 无 PMSPORTS
        anchor,但腿 instrument 同样携带 `info["game_id"]`,按 game_id 才能全覆盖。
        返回副本,调用方可安全迭代。
        """
        try:
            gid = int(game_id)
        except (TypeError, ValueError):
            return set()
        return set(self._by_game.get(gid, ()))

    def __len__(self) -> int:
        return len(self._by_instrument) + len(self._by_anchor)
