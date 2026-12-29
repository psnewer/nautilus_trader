"""
ArbPolymarketExecutionClient —— PM 执行客户端薄子类(Q18c 宿主层)。

详细设计:`docs/arbitrage/architectures/execution/architecture.md §3.1 / §4.3 / §4.6`。

= 上游 `PolymarketExecutionClient`(订单 IO / 账户状态 / reports,直接复用)
  + `ArbExecutionSessionMixin`(session / 超时 / execution.* 同步)
  + `PolymarketSettlement`(#110:merge/redeem,由 **NT 连续 position 对账** 在返回仓位报告前触发;
    **无 HealthCheckLoop** —— PM 健康检查已退役,对齐 OE #109)。

**位置(refactor.md #33 校准)**:本类是 PM venue-coupled 代码 → 住 PM adapter 目录(P9 唯一
例外:venue 适配器放 `nautilus_trader/adapters/<venue>/`)。**与上游 `execution.py` 同目录但不
同文件**(`arb_execution.py`)避免 upstream merge 冲突;import 上游类直接子类化。

**验证边界**:真 `ClobClient`/`ws_auth`/Data API 仍靠实盘;离线覆盖纯映射
`pm_raw_position_to_settlement` 以及 reports override 的 liveness / settlement 两阶段接线。
"""

from __future__ import annotations

import asyncio

import msgspec
from py_clob_client_v2 import MarketOrderArgs
from py_clob_client_v2 import PartialCreateOrderOptions
from py_clob_client_v2.clob_types import OrderType as PolyOrderType

from nautilus_trader.adapters.polymarket.common.constants import POLYMARKET
from nautilus_trader.adapters.polymarket.common.symbol import get_polymarket_condition_id
from nautilus_trader.adapters.polymarket.common.symbol import get_polymarket_instrument_id
from nautilus_trader.adapters.polymarket.common.symbol import get_polymarket_token_id
from nautilus_trader.adapters.polymarket.execution import PolymarketExecutionClient
from nautilus_trader.adapters.polymarket.execution import polymarket_order_asset
from nautilus_trader.adapters.polymarket.execution import sign_polymarket_order
from nautilus_trader.adapters.polymarket.redemption_receipt import fetch_confirmed_payouts
from nautilus_trader.adapters.polymarket.settlement import PolymarketSettlement
from nautilus_trader.adapters.polymarket.settlement import SettlementPosition
from nautilus_trader.adapters.polymarket.settlement import SettlementResult
from nautilus_trader.core.nautilus_pyo3 import HttpResponse
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.messages import CancelOrder
from nautilus_trader.execution.messages import GenerateOrderStatusReport
from nautilus_trader.execution.messages import QueryOrder
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.enums import OrderSide
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.enums import TimeInForce
from nautilus_trader.model.enums import order_side_to_str
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.objects import Quantity
from src.arbitrage.common.opportunity import meta_from_order
from src.arbitrage.common.opportunity import order_requests_market
from src.arbitrage.common.opportunity import order_score
from src.arbitrage.common.realized_pnl import RealizedPnlLedger
from src.arbitrage.common.venue_liveness import VenueExecutionLiveness
from src.arbitrage.execution.reconciliation import attach_reconciliation_snapshot
from src.arbitrage.execution.session import ArbExecutionSessionMixin
from src.arbitrage.execution.session import cancel_session_started
from src.arbitrage.matching.events import MatchedPair
from src.arbitrage.matching.events import MatchOutcome
from src.arbitrage.matching.events import PairEvicted
from src.arbitrage.matching.events import TOPIC_MATCH_OUTCOME


def _optional_float(value) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _paper_order_metadata(order, instrument) -> dict[str, object]:
    meta = meta_from_order(order)
    info = getattr(instrument, "info", None) or {}
    return {
        "client_order_id": str(order.client_order_id),
        "pair_id": meta.pair_id if meta is not None else None,
        "opportunity_id": meta.opportunity_id if meta is not None else None,
        "leg_key": meta.leg_key if meta is not None else None,
        "intent": meta.intent if meta is not None else None,
        "origin": meta.origin if meta is not None else None,
        "instrument_id": str(order.instrument_id),
        "outcome": str(getattr(instrument, "outcome", "") or ""),
        "selection_role": str(info.get("claim") or info.get("selection_role") or ""),
        "strategy_id": str(order.strategy_id),
        "order_score": order_score(order),
        "ts_submitted_ns": int(getattr(order, "ts_submitted", 0) or 0),
    }


def _realized_by_instrument(rows: list[dict]) -> dict[str, float]:
    result: dict[str, float] = {}
    for row in rows:
        condition_id = str(row.get("condition_id", "") or "")
        asset_id = str(row.get("token_id", "") or "")
        if not condition_id or not asset_id:
            continue
        instrument_id = f"{condition_id}-{asset_id}.POLYMARKET"
        realized_pnl = _optional_float(row.get("realized_pnl", 0.0))
        if realized_pnl is None:
            continue
        result[instrument_id] = result.get(instrument_id, 0.0) + realized_pnl
    return result


def _native_realized_for_instrument(cache, instrument_id: str, account_id) -> float:
    total = 0.0
    for position in cache.positions(
        instrument_id=InstrumentId.from_str(instrument_id),
        account_id=account_id,
    ):
        pnl = getattr(position, "realized_pnl", None)
        if pnl is None:
            continue
        total += pnl.as_double() if hasattr(pnl, "as_double") else float(pnl)
    return total


def pm_raw_position_to_settlement(item: dict) -> SettlementPosition:
    """#110:PM Data API v2 positions **原始 dict** → settlement 视图(纯映射,可单测)。"""
    return SettlementPosition(
        condition_id=str(item.get("condition_id", "") or ""),
        size=float(item.get("current_size", 0) or 0),
        neg_risk=bool(item.get("negative_risk", False)),
        redeemable=bool(item.get("redeemable", False)),
    )


class ArbPolymarketExecutionClient(ArbExecutionSessionMixin, PolymarketExecutionClient):
    def __init__(
        self,
        loop,
        http_client,
        msgbus,
        cache,
        clock,
        instrument_provider,
        ws_auth,
        config,
        name=None,
        *,
        venue_liveness: VenueExecutionLiveness,
        settlement: PolymarketSettlement | None = None,
        realized_pnl_ledger: RealizedPnlLedger | None = None,
        session_timeout_secs: float = 30.0,
    ) -> None:
        super().__init__(
            loop, http_client, msgbus, cache, clock,
            instrument_provider, ws_auth, config, name,
        )
        self._init_arb_session(
            session_timeout_secs=session_timeout_secs,
        )
        self._venue_liveness = venue_liveness
        self._settlement = settlement
        self._realized_pnl_ledger = realized_pnl_ledger
        # #110/#283/#285/#383:merge/redeem 由 NT 连续 position 对账驱动；任一结算尝试后
        # 同轮重拉 positions，避免交易结果不确定时向 NT 返回结算前的旧仓位。
        self._settlement_inflight = False
        self._auto_redeem_inflight: set[str] = set()
        # #424(user WS prewarm):matching 概率校验通过即 publish `MatchedPair`;exec client
        # 据此把本 venue 腿的 condition_id 提前订上 user 频道,消除首单在 `_maintain_active_market`
        # 的冷启(exec `_connect` 快照与 data client 填 cache 是竞态,盘中新 pair 更是必冷启)。
        # 镜像 strategy actor 对 MatchedPair 做 OBD/sports 预订的对称件。WS `subscribe`
        # 使用引用计数，因此这里按
        # pair 级引用决定 condition 并集；只在首个 pair 出现时订阅，最后一个
        # pair eviction 时退订，避免相同 PM market 被多个 pair 共享时提前释放。
        self._user_conditions_by_pair: dict[str, set[str]] = {}
        self._active_user_conditions: set[str] = set()
        self._user_subscription_lock = asyncio.Lock()
        self._msgbus.subscribe(
            topic=f"data.{MatchedPair.__name__}*",
            handler=self._on_matched_pair,
        )
        self._msgbus.subscribe(
            topic=f"data.{PairEvicted.__name__}*",
            handler=self._on_pair_evicted,
        )
        self._msgbus.subscribe(topic=TOPIC_MATCH_OUTCOME, handler=self._on_match_outcome)

    def _on_match_outcome(self, outcome: MatchOutcome) -> None:
        ledger = self._realized_pnl_ledger
        if ledger is None or outcome.winner not in {"home", "away"}:
            return
        pending = {}
        for position in self._cache.positions_open(venue=self.venue, account_id=self.account_id):
            instrument = self._cache.instrument(position.instrument_id)
            info = getattr(instrument, "info", None) or {}
            if str(info.get("game_id")) != str(outcome.game_id):
                continue
            role = info.get("selection_role")
            if role not in {"home", "away", "draw"}:
                continue
            wins = role == outcome.winner
            if info.get("claim") == "no" and str(instrument.outcome).lower() == "no":
                wins = not wins
            instrument_id = str(position.instrument_id)
            pnl = position.calculate_pnl(position.avg_px_open, float(wins), position.quantity)
            pending[instrument_id] = pending.get(instrument_id, 0.0) + pnl.as_double()
        for instrument_id, pnl in pending.items():
            ledger.record_pending_settlement(
                self.account_id, instrument_id,
                native_realized=_native_realized_for_instrument(self._cache, instrument_id, self.account_id),
                settlement_pnl=pnl,
            )
            self._log.info(
                f"PM match outcome realized: game={outcome.game_id} instrument={instrument_id} "
                f"winner={outcome.winner} settlement_pnl={pnl:.6f}",
            )

    async def _connect(self) -> None:
        version = await asyncio.to_thread(self._http_client.prewarm_version)
        self._log.info(f"PM CLOB version cache prewarmed version={version}")
        await super()._connect()

    def _initial_user_subscription_condition_ids(self) -> tuple[str, ...]:
        """套利客户端由 MatchedPair/PairEvicted 成对管理预热订阅。"""
        return ()

    async def _maintain_active_market(self, instrument_id: InstrumentId) -> None:
        """已预热的 condition 不在每次下单时重复增加 WS 引用计数。"""
        condition_id = get_polymarket_condition_id(instrument_id)
        async with self._user_subscription_lock:
            if condition_id in self._active_user_conditions:
                return
            await self._ws_client.subscribe(condition_id)
            self._active_user_conditions.add(condition_id)

    def _on_matched_pair(self, mp: MatchedPair) -> None:
        """注册即预热:对本 venue 新出现的 condition_id 提前订 user 频道(事件驱动,去重)。"""
        pair_id = str(getattr(mp, "pair_id", "") or "")
        if not pair_id:
            return
        conditions: set[str] = set()
        for instrument_id in getattr(mp, "tradable_instrument_ids", None) or ():
            text = str(instrument_id)
            if not text.endswith(f".{POLYMARKET}"):
                continue
            try:
                condition_id = get_polymarket_condition_id(InstrumentId.from_str(text))
            except ValueError:
                continue
            conditions.add(condition_id)
        if self._user_conditions_by_pair.get(pair_id) == conditions:
            return
        self._user_conditions_by_pair[pair_id] = conditions
        self.create_task(self._reconcile_user_subscriptions(pair_id))

    def _on_pair_evicted(self, event: PairEvicted) -> None:
        pair_id = str(getattr(event, "pair_id", "") or "")
        if not pair_id or self._user_conditions_by_pair.pop(pair_id, None) is None:
            return
        self.create_task(self._reconcile_user_subscriptions(pair_id))

    async def _reconcile_user_subscriptions(self, pair_id: str = "") -> None:
        """使 user WS 实际订阅等于当前全部注册 pair 需求的 condition 并集。"""
        async with self._user_subscription_lock:
            desired = (
                set().union(*self._user_conditions_by_pair.values())
                if self._user_conditions_by_pair
                else set()
            )
            for condition_id in sorted(self._active_user_conditions - desired):
                try:
                    await self._ws_client.unsubscribe(condition_id)
                except Exception as e:
                    self._log.warning(
                        f"PM user WS prewarm unsubscribe failed condition_id={condition_id}: {e!r}",
                    )
                finally:
                    self._active_user_conditions.discard(condition_id)
            for condition_id in sorted(desired - self._active_user_conditions):
                try:
                    await self._ws_client.subscribe(condition_id)
                except Exception as e:  # 失败不重试，下单时懒订仍是冷启兜底
                    self._log.warning(
                        f"PM user WS prewarm subscribe failed condition_id={condition_id}: {e!r}; "
                        "falling back to on-submit subscription",
                    )
                    # WS client 在建连前已增加引用计数；立即回滚，
                    # 避免下单重试再叠加一个无主引用。
                    try:
                        await self._ws_client.unsubscribe(condition_id)
                    except Exception as unsubscribe_error:
                        self._log.warning(
                            "PM user WS failed prewarm rollback failed "
                            f"condition_id={condition_id}: {unsubscribe_error!r}",
                        )
                else:
                    self._active_user_conditions.add(condition_id)
                    self._log.info(
                        f"PM user WS prewarmed condition_id={condition_id} pair_id={pair_id}",
                    )

    def _should_book_early_fill(self, venue_order_id) -> bool:
        # 套利主单 `enable_timeout=false`(tracking ends on ack):这类单常被 spread_cancel_recovery
        # 立刻撤,若等 CONFIRMED 才记账,cancel/match race 会丢掉真实成交(MATCHED 到 → leaves
        # 被 cancel 确认置 CANCELED → CONFIRMED 到时被 is_closed 拦)。改在 MATCHED 就记账:此刻单
        # 多半仍 open,走正常 OrderFilled → PARTIALLY_FILLED,随后真实 cancel 确认把它收成 CANCELED
        # (带真实 filled_qty)。后续 MINED/CONFIRMED 由 per-fill 去重挡掉,不会重复记。
        client_order_id = self._cache.client_order_id(venue_order_id)
        order = self._cache.order(client_order_id) if client_order_id is not None else None
        if order is None:
            return False
        meta = meta_from_order(order)
        return meta is not None and meta.enable_timeout is False

    async def _cancel_order(self, command: CancelOrder, *, session_started: bool = False) -> None:
        session_started = session_started or cancel_session_started(command)
        await super()._cancel_order(command, session_started=session_started)

    async def _post_signed_order(
        self,
        order,
        signed_order,
        order_type_override=None,
        base_quantity: Quantity | None = None,
    ) -> None:
        await super()._post_signed_order(
            order,
            signed_order,
            order_type_override=order_type_override,
            base_quantity=base_quantity,
        )
        if self._config.paper_mode:
            await self._persist_paper_order_metadata(order)

    async def _post_signed_orders_batch(self, orders, signed_orders_args) -> None:
        await super()._post_signed_orders_batch(orders, signed_orders_args)
        if self._config.paper_mode:
            await asyncio.gather(*(self._persist_paper_order_metadata(order) for order in orders))

    async def _persist_paper_order_metadata(self, order) -> None:
        venue_order_id = self._cache.venue_order_id(order.client_order_id)
        if venue_order_id is None:
            return
        instrument = self._cache.instrument(order.instrument_id)
        payload = _paper_order_metadata(order, instrument)
        payload["order_id"] = venue_order_id.value
        url = f"{self._config.base_url_http.rstrip('/')}/paper/order-metadata"
        try:
            response: HttpResponse = await self._http_client_async.post(
                url=url,
                headers={"Content-Type": "application/json"},
                body=msgspec.json.encode(payload),
            )
            if response.status >= 400:
                self._log.warning(
                    "Paper order metadata update failed "
                    f"client_order_id={order.client_order_id} HTTP {response.status}",
                )
        except Exception as exc:
            # 审计字段失败不能改变已经由 paper 服务接受的订单终态。
            self._log.warning(
                "Paper order metadata update failed "
                f"client_order_id={order.client_order_id}: {exc!r}",
            )

    async def _submit_limit_order(self, command, instrument) -> None:
        """在最终 PM 出站边界转换官方市价单或 IOC 限价单。"""
        order = command.order
        requests_market = order_requests_market(order)
        is_ioc = getattr(order, "time_in_force", None) == TimeInForce.IOC
        if not requests_market and not is_ioc:
            await super()._submit_limit_order(command, instrument)
            return

        amount = (
            float(order.quantity) * float(order.price)
            if order.side == OrderSide.BUY
            else float(order.quantity)
        )
        poly_order_type = PolyOrderType.FAK if is_ioc else PolyOrderType.FOK
        # PM 将 FAK BUY 视为 market buy，makerAmount（USDC）只允许两位小数。
        # 使用官方 market-order builder 让 amount 按分向下量化，同时显式保留 IOC
        # 的策略限价；普通 market=true 仍沿用动态 BUY 价/最低 SELL 价的 FOK 语义。
        price = (
            float(order.price)
            if is_ioc
            else (0.01 if order.side == OrderSide.SELL else 0)
        )
        order_args = MarketOrderArgs(
            **polymarket_order_asset(order.instrument_id, instrument),
            amount=amount,
            side=order_side_to_str(order.side),
            price=price,
            order_type=poly_order_type,
        )
        neg_risk = self._get_neg_risk_for_instrument(instrument)
        if is_ioc:
            signed_order = await sign_polymarket_order(
                self._http_client.create_ioc_order,
                order_args,
                instrument,
                neg_risk=neg_risk,
            )
        else:
            options = PartialCreateOrderOptions(neg_risk=neg_risk)
            signed_order = await sign_polymarket_order(
                self._http_client.create_market_order,
                order_args,
                instrument,
                options=options,
            )

        self._register_signed_order_id(
            order, signed_order, neg_risk=neg_risk, position_backed=bool(order_args.position_id),
        )
        self.generate_order_submitted(
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            ts_event=self._clock.timestamp_ns(),
        )

        base_quantity = None
        if order.side == OrderSide.BUY:
            taker_amount = int(signed_order.takerAmount)
            base_quantity = Quantity(taker_amount / 1e6, instrument.size_precision)

        await self._post_signed_order(
            order,
            signed_order,
            order_type_override=poly_order_type,
            base_quantity=base_quantity,
        )

    async def _submit_order(self, command) -> None:
        # #261:session 已由 mixin 的同步 `submit_order` 建立(派生态不能有空窗),此处不再建。
        try:
            await super()._submit_order(command)
        except Exception as e:
            order = command.order
            venue_order_id = self._cache.venue_order_id(order.client_order_id)
            if venue_order_id is not None:
                self._log.warning(
                    "Polymarket submit result unknown; retaining SUBMITTED order for NT inflight query "
                    f"client_order_id={order.client_order_id}, venue_order_id={venue_order_id}: {e!r}",
                )
                return
            self._log.error(
                f"Polymarket submit failed before venue acknowledgement "
                f"client_order_id={order.client_order_id}: {e!r}",
            )
            self.generate_order_denied(
                strategy_id=order.strategy_id,
                instrument_id=order.instrument_id,
                client_order_id=order.client_order_id,
                reason=f"PM submit exception before venue acknowledgement: {e!r}",
                ts_event=self._clock.timestamp_ns(),
            )
            self._end_session(order.client_order_id)

    def _handle_ambiguous_submit_failure(self, order, reason: str | None) -> None:
        venue_order_id = self._cache.venue_order_id(order.client_order_id)
        self._log.warning(
            "Polymarket submit result unknown; retaining SUBMITTED order for NT inflight query "
            f"client_order_id={order.client_order_id}, venue_order_id={venue_order_id}, reason={reason!r}",
        )

    def _reserve_available_balance_for_accepted_order(self, event, sess: dict) -> None:
        """PM 关闭 accepted 预扣(#254):taker 单 accepted(MATCHED/MINED/CONFIRMED 任一
        先到达即 ack,见 execution.py `_handle_user_trade_in_ws_trade_msg`)后数秒内即由
        NT fill 增量记账扣减;预扣 + fill 增量会在下一轮 reconcile(~5min)覆盖前双扣可用
        余额,压住小账户的后续机会。OE/SE 保留预扣(挂单驻留时间长,且 venue 高频真值帧/
        响应很快覆盖本地估算)。"""

    async def _query_order(self, command: QueryOrder) -> None:
        """PM 卡在飞只查询一次；订单更新仍走 NT 通用 report 管道。"""
        # in-flight 查询暂不参与 venue liveness；保留调用位置供以后按需恢复。
        # self._venue_liveness.mark_order_dead(POLYMARKET)
        report_command = GenerateOrderStatusReport(
            instrument_id=command.instrument_id,
            client_order_id=command.client_order_id,
            venue_order_id=command.venue_order_id,
            command_id=UUID4(),
            ts_init=self._clock.timestamp_ns(),
        )
        report = await self.generate_order_status_report(report_command, retry=False)
        if report is None:
            self._log.warning("PM in-flight order query returned no valid OrderStatusReport")
            return

        # MessageBus.send 同步调用 ExecEngine endpoint；返回后订单已走完通用 reconcile。
        self._send_order_status_report(report)
        # self._venue_liveness.mark_order_alive(POLYMARKET)

    async def _cancel_residual_one(self, order) -> None:
        """#105:撤一条残单 —— 构 `CancelOrder` 走 `_cancel_order`。循环 + exec_count 跟踪由 base
        `_cancel_residual_orders`/`_tracked_residual_cancel` 统一(撤单纳入 exec_count,exec_count→0 才清 in-flight)。
        `session_started=True`:cancel session 已由 base 同步预开,`_cancel_order` 不得再 begin(否则自撞、
        撤单在 begin 守卫处 return 而永不触达 venue);对齐 OE/SE `_cancel_one(session_started=True)`。"""
        cmd = CancelOrder(
            trader_id=self.trader_id,
            strategy_id=order.strategy_id,
            instrument_id=order.instrument_id,
            client_order_id=order.client_order_id,
            venue_order_id=order.venue_order_id,
            command_id=UUID4(),
            ts_init=self._clock.timestamp_ns(),
        )
        await self._cancel_order(cmd, session_started=True)

    async def _run_settlement(self, raw_positions: list) -> SettlementResult:
        """执行 merge/redeem；tx 失败仅记入结果，`finally` 清 single-flight 守卫。"""
        try:
            versions: dict[str, str | None] = {}
            ctf_positions = []
            for row in raw_positions:
                condition_id = str(row.get("condition_id") or "")
                if not condition_id:
                    continue
                if condition_id not in versions:
                    versions[condition_id] = await self._settlement_market_version(
                        condition_id, str(row.get("token_id") or ""),
                    )
                if versions[condition_id] == "v1":
                    ctf_positions.append(pm_raw_position_to_settlement(row))
            return await self._settlement.run(ctf_positions)
        finally:
            self._settlement_inflight = False

    async def _settlement_market_version(self, condition_id: str, asset_id: str) -> str | None:
        """旧 CTF 合约仅处理版本明确为 V1 的持仓。"""
        if asset_id:
            instrument = self._cache.instrument(get_polymarket_instrument_id(condition_id, asset_id))
            version = (getattr(instrument, "info", None) or {}).get("version")
            if version in ("v1", "v2"):
                return version
        try:
            market = await asyncio.to_thread(self._http_client.get_clob_market_info, condition_id)
            return market.get("v")
        except Exception as exc:
            self._log.warning(f"PM settlement market version unavailable: {condition_id} {exc!r}")
            return None

    async def _sync_collateral_balance_allowance_after_settlement(self) -> None:
        """merge/redeem 成功后同步 CLOB 余额缓存,不主动刷新 NT AccountState。"""
        from py_clob_client_v2 import AssetType
        from py_clob_client_v2 import BalanceAllowanceParams

        params = BalanceAllowanceParams(
            asset_type=AssetType.COLLATERAL,
            signature_type=self._config.signature_type,
        )
        try:
            await asyncio.to_thread(self._http_client.update_balance_allowance, params)
        except Exception as exc:  # noqa: BLE001 — 下个 settlement/账户刷新周期可重试,不影响 liveness
            log = getattr(self, "_log", None)
            if log is not None:
                log.warning(
                    f"PM settlement succeeded but balance allowance sync failed: {exc!r}",
                )

    async def generate_order_status_reports(self, command):
        snapshot = self._capture_reconciliation_state_snapshot(kind="order")
        try:
            reports = await super().generate_order_status_reports(command)
        except Exception as e:
            # #259:回归 NT 原生语义 —— **重新抛出**(修订 #122 的"返空不 raise")。
            # NT 判定"venue 查询失败"的唯一通道是异常(`live/execution_engine.py:876`
            # `isinstance(reports_or_exception, Exception)` → `failed_venues`);返 [] 会被读成
            # "查询成功、venue 无挂单/无持仓",连续对账据此拿真实状态去对齐空报告。
            # `mark_*_dead` 只写我们自己的 VenueExecutionLiveness,NT 看不见,不能替代异常。
            if self._log is not None:
                self._log.warning(f"PM order reports query failed (raise): {e!r}")
            raise
        return self._guard_reconciliation_reports("order", reports, snapshot)

    async def generate_order_status_report(self, command, *, retry: bool = True):
        # #319:单数=NT inflight-check / QueryOrder 解析专用路径,**不附 snapshot**、豁免 staleness 闸。
        # 该路径的天职是拿 venue 真实态解析 INFLIGHT 单,往返期间状态在变本是常态;附 snapshot 会把
        # 「订单存活」的解析报告判 stale 丢掉 → 单子悬到超时被误置 REJECTED。回归由 NT 状态机兜底。
        if not retry:
            try:
                report = await super().generate_order_status_report(command, retry=False)
            except Exception as e:
                # #259:查询失败抛出；liveness 由调用方按查询结果统一维护。
                # 注意区分:**查询失败**(抛)与 **venue 查无此单**(返 None,NT 契约合法值)是两回事。
                if self._log is not None:
                    self._log.warning(f"PM one-shot order query failed (raise): {e!r}")
                raise
            return report

        try:
            report = await super().generate_order_status_report(command)
        except Exception as e:
            if self._log is not None:
                self._log.warning(f"PM order report query failed (raise): {e!r}")
            raise
        return report

    async def generate_position_status_reports(self, command):
        snapshot = self._capture_reconciliation_state_snapshot(kind="position")
        try:
            # 单次拉 v2 positions，上游 stash raw。
            reports = await super().generate_position_status_reports(command)
        except Exception as e:
            # #259:回归 NT 原生语义 —— **重新抛出**(修订 #122)。返 [] 会让
            # `_query_position_status_reports` 把 PM 当成"查询成功、无持仓",于是
            # `_did_position_status_query_fail` 恒 False、跳过保护失效,连续对账拿
            # `_create_flat_position_report`(qty=0)当目标,合成 SELL 抹掉真实持仓的账面记录。
            if self._log is not None:
                self._log.warning(f"PM position reports query failed (raise): {e!r}")
            raise
        raw = list(getattr(self, "_last_raw_positions", []))
        settlement_refreshed = False
        if self._settlement is not None and not self._settlement_inflight:
            self._settlement_inflight = True
            result = await self._run_settlement(raw)
            if result.merges or result.redeems:
                try:
                    reports = await super().generate_position_status_reports(command)
                except Exception as e:
                    if self._log is not None:
                        self._log.warning(
                            f"PM post-settlement position reports query failed (raise): {e!r}",
                        )
                    raise
                raw = list(getattr(self, "_last_raw_positions", []))
                settlement_refreshed = True

        realized_snapshot = await self._load_realized_pnl_snapshot(raw)
        # 低噪声验收/运维锚点:每次连续对账一条(生产约 5 分钟一条),确认 override 跑过 + 结算结果。
        # 守卫 `_log`:离线单测经 `__new__` 绕过 NT init,`_log` 未初始化为 None;生产恒已注入。
        if self._log is not None:
            self._log.info(
                f"PM position reconcile OK: {len(reports)} report(s), "
                f"settlement {'refreshed' if settlement_refreshed else 'checked'} "
                f"({len(raw)} raw positions)",
            )
        return self._guard_reconciliation_reports(
            "position",
            reports,
            snapshot,
            payload=realized_snapshot,
        )

    def _on_auto_redeem(self, condition_id: str, tx_hash: str) -> None:
        if condition_id not in self._auto_redeem_inflight:
            self._auto_redeem_inflight.add(condition_id)
            self.create_task(self._reconcile_auto_redeem(condition_id, tx_hash))

    async def _reconcile_auto_redeem(self, condition_id: str, tx_hash: str = "") -> None:
        try:
            instruments = {
                position.instrument_id
                for position in self._cache.positions_open(venue=self.venue, account_id=self.account_id)
                if get_polymarket_condition_id(position.instrument_id) == condition_id
            }
            if not instruments:
                return
            snapshot = self._capture_reconciliation_state_snapshot(kind="position")
            if tx_hash and await self._apply_confirmed_redemption(tx_hash, instruments, snapshot):
                return
            raw = await self._fetch_user_positions(filter_amount=None)
            # 不因通知本身推断归零；API 尚有余额的 token 留给周期对账。
            nonflat = {
                get_polymarket_instrument_id(condition_id, str(row["token_id"]))
                for row in raw
                if row.get("condition_id") == condition_id and float(row["current_size"]) != 0
            }
            flat = instruments - nonflat
            if not flat:
                return
            realized = await self._load_realized_pnl_snapshot(raw)
            if not snapshot.is_current_for_instruments(self, instruments):
                return
            applied = set()
            for instrument_id in sorted(flat, key=str):
                if self._send_redeemed_flat(instrument_id):
                    applied.add(str(instrument_id))
            if applied:
                # CLOSED 数据可能还未同步，不把缺失的 realized 误写成零。
                if realized is not None:
                    self._commit_realized_pnl_snapshot(realized, applied & realized.keys())
                await self._refresh_account_state_after_position_reconcile()
        finally:
            self._auto_redeem_inflight.discard(condition_id)

    async def _apply_confirmed_redemption(self, tx_hash, instruments, snapshot) -> bool:
        """只有回执覆盖全部相关本地 LONG，且数量吻合，才跳过查仓。"""
        try:
            by_token = {int(get_polymarket_token_id(i)): i for i in instruments}
            payouts = await fetch_confirmed_payouts(
                self._http_client_async, tx_hash, self._user_address, set(by_token),
            )
        except Exception as exc:
            self._log.warning(f"PM redemption receipt unavailable: {type(exc).__name__}")
            return False
        if set(payouts) != set(by_token) or not snapshot.is_current_for_instruments(self, instruments):
            return False

        for token, instrument_id in by_token.items():
            positions = self._cache.positions_open(instrument_id=instrument_id, account_id=self.account_id)
            qty, _ = payouts[token]
            if len(positions) != 1 or positions[0].signed_decimal_qty() != qty:
                return False

        applied = []
        for token, instrument_id in sorted(by_token.items()):
            _, price = payouts[token]
            if self._send_redeemed_flat(instrument_id, settlement_price=price):
                applied.append(instrument_id)
                self._log.info(f"PM redemption applied from receipt: {instrument_id} price={price}")
        if applied:
            await self._refresh_account_state_after_position_reconcile()
        return len(applied) == len(instruments)

    def _send_redeemed_flat(self, instrument_id, *, settlement_price=None) -> bool:
        now = self._clock.timestamp_ns()
        report = PositionStatusReport(
            account_id=self.account_id,
            instrument_id=instrument_id,
            position_side=PositionSide.FLAT,
            quantity=Quantity.from_int(0),
            report_id=UUID4(),
            ts_last=now,
            ts_init=now,
        )
        if settlement_price is not None:
            report._settlement_price = settlement_price
        # 同批前一条报告会改变 pair 摘要；每次同步提交前重新捕获。
        current = self._capture_reconciliation_state_snapshot(kind="position")
        self._send_position_status_report(attach_reconciliation_snapshot(report, current))
        return not self._cache.positions_open(instrument_id=instrument_id, account_id=self.account_id)

    async def _reconcile_position_now(self, instrument_id: InstrumentId) -> None:
        """迟到成交的定向仓位修复完成后，再用 PM 权威余额覆盖 inferred fill。"""
        await super()._reconcile_position_now(instrument_id)
        await self._refresh_account_state_after_position_reconcile()

    def apply_reconciliation_batch(self, kind: str, batch, applied_instruments=None) -> None:
        if kind == "position":
            self._commit_realized_pnl_snapshot(batch.payload, applied_instruments)

    async def _load_realized_pnl_snapshot(
        self,
        current_positions: list[dict],
    ) -> dict[str, float] | None:
        """拉取权威 realized 候选；最终状态校验前不得修改共享账本。"""
        ledger = getattr(self, "_realized_pnl_ledger", None)
        if ledger is None:
            return None
        try:
            closed_positions = await self._fetch_closed_positions()
        except Exception as exc:  # 保留上一份完整基线，不污染 position reconcile
            self._log.warning(f"PM realized PnL reconcile skipped: closed positions query failed: {exc!r}")
            return None

        # Data API v2 OPEN/CLOSED 视图的 `realized_pnl` 都是 per-asset 累计快照，
        # 不是可相加的交易流水。同一 asset 可能同时出现在 OPEN 与 CLOSED，必须
        # 按 instrument 去重；OPEN 表达仍在场 asset 的当前快照，故覆盖 CLOSED 重叠项。
        closed_realized = _realized_by_instrument(closed_positions)
        closed_realized.update(_realized_by_instrument(current_positions))
        return closed_realized

    def _commit_realized_pnl_snapshot(self, external: dict[str, float] | None, applied_instruments=None) -> None:
        ledger = getattr(self, "_realized_pnl_ledger", None)
        if ledger is None or external is None:
            return
        # #318:per-pair 选择性 —— 只更新通过校验的 instrument 的 offset;native 需覆盖 external 与被选集合。
        only = None if applied_instruments is None else {str(i) for i in applied_instruments}
        instruments = set(external) if only is None else (set(external) | only)
        native = {
            instrument_id: _native_realized_for_instrument(
                self._cache,
                instrument_id,
                self.account_id,
            )
            for instrument_id in instruments
        }
        ledger.replace_instrument_snapshot(
            self.account_id,
            external_realized=external,
            native_realized=native,
            only_instruments=only,
            open_instruments={
                str(position.instrument_id)
                for position in self._cache.positions_open(venue=self.venue, account_id=self.account_id)
            } if ledger.has_pending_settlements(self.account_id) else (),
        )

    async def _fetch_closed_positions(self, *, limit: int = 50) -> list[dict]:
        return await self._fetch_user_positions(
            limit=limit,
            filter_amount=None,
            status="CLOSED",
            sort_by="TIMESTAMP",
        )

    async def generate_fill_reports(self, command) -> list:
        """#279:reconcile 不拉 trades API —— 恒返回 `[]`,对齐 OE/SE。

        PM 的 position 对账走 NT 原生 NET(`_reconcile_position_report_netting`:凭 v2 positions
        权威净仓 + `avg_px_open` 合成 inferred fill,不需要真 fill),因此 reconcile 完全不必碰
        trades API。上游会拉真 trades,但那会:① 启动时超时抛异常连坐掀翻整个 ExecutionMassStatus
        组装(丢弃已到手的权威 position);② 连续对账把持仓拖进"真 fill 挂历史母单(未 cache)→
        FillReport 早于 OrderStatusReport → 挂不上"的脆弱路径。返 `[]` 两头都避开,与 OE/SE
        `execution.py::generate_fill_reports` 同构。

        **live 成交不受影响**:PM 实时持仓由 USER WS trade(`_handle_user_trade_in_ws_trade_msg`
        → `generate_order_filled`)累加,与本方法无关;本方法仅供 reconcile / 从 fill 反建未知订单,
        后者正是要砍掉的脆弱源。详见 execution architecture §4.3bis (5d) / refactor #279。
        """
        return []

    async def _refresh_account_state_after_position_reconcile(self) -> None:
        """PM position reconciliation 应用后刷新账户可用余额。

        余额刷新失败不改变 position liveness:position reports 已成功,余额下轮再试。
        """
        try:
            await self._update_account_state()
        except Exception as e:  # noqa: BLE001 — 余额刷新不能让 position reconcile 失败
            log = getattr(self, "_log", None)
            if log is not None:
                log.warning(f"PM balance refresh after position reconcile failed: {e!r}")
