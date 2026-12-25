"""NT 策略实例接收评估，通过现有执行计划与原生回调处理本实例的订单。"""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from nautilus_trader.adapters.polymarket.sports import SportsGameStateStore
from nautilus_trader.model.enums import OrderStatus
from nautilus_trader.model.events import OrderCanceled
from nautilus_trader.model.events import OrderExpired
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import StrategyId
from nautilus_trader.trading.config import StrategyConfig
from nautilus_trader.trading.strategy import Strategy
from src.arbitrage.common.opportunity import CancelOpportunityMeta
from src.arbitrage.common.opportunity import OpportunityMeta
from src.arbitrage.common.opportunity import cancel_params_from_meta
from src.arbitrage.common.opportunity import meta_from_order
from src.arbitrage.common.opportunity import new_opportunity_id
from src.arbitrage.common.opportunity import order_score_tags
from src.arbitrage.common.opportunity import tags_from_meta
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.positions import pair_positions_digest
from src.arbitrage.common.sports_phase import SportsPhaseStore
from src.arbitrage.strategy.condition import EvalContext
from src.arbitrage.strategy.condition import evaluate_tree_to_plan
from src.arbitrage.strategy.consecutive_triggers import ConsecutiveTriggerStore
from src.arbitrage.strategy.execution_plan import dispatch_execution_plan
from src.arbitrage.strategy.in_game_positions import InGamePositionRuntimeStore
from src.arbitrage.strategy.registry import StrategyRegistry
from src.arbitrage.strategy.registry import Strategy as StrategyDefinition
from src.arbitrage.strategy.router import EvaluationRequest
from src.arbitrage.strategy.router import StrategyRouter


def make_submitter(*, cache, order_factory, submit_order, log, score_snapshot=None):
    """把 Action spec 转成 NT Order，再经 `Strategy.submit_order` 提交。

    `spec` schema:`{instrument_id, side: "BUY"|"SELL", qty: float, price: float, ...}`

    `score_snapshot(pair_id)` 可选；生产路径在构造 Order 前读取最后已知 Sports 比分帧。
    该观测 metadata 缺失或读取失败时写空 tag，不改变订单提交。

    流程:`spec` → 经 `cache.instrument(iid).{size_precision,price_precision}` 构 NT `LimitOrder`
    → `Strategy.submit_order` 发布 initialized event、写 Cache、检查重复 ID并路由 RiskEngine
    → Risk pass 后再进 Execution opportunity barrier / venue ExecClient。

    `cache.instrument(iid)` 返 None(冷启动 / 未订阅)→ 跳过 + warning,不 raise。
    """
    from decimal import ROUND_DOWN
    from decimal import ROUND_HALF_UP
    from decimal import Decimal

    from nautilus_trader.core.uuid import UUID4
    from nautilus_trader.model.enums import OrderSide
    from nautilus_trader.model.enums import TimeInForce
    from nautilus_trader.model.identifiers import ClientOrderId
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.model.identifiers import PositionId
    from nautilus_trader.model.objects import Price
    from nautilus_trader.model.objects import Quantity

    async def submit(spec: dict) -> None:
        raw_iid = spec["instrument_id"]
        iid = raw_iid if isinstance(raw_iid, InstrumentId) else InstrumentId.from_str(str(raw_iid))
        inst = cache.instrument(iid)
        if inst is None:
            log.warning(f"submit: instrument {iid} not in cache; skip")
            return
        side_str = spec.get("side", "BUY").upper()
        order_side = OrderSide.BUY if side_str == "BUY" else OrderSide.SELL
        tags = [f"arb:intent={spec.get('intent', 'arbitrage')}"]
        if spec.get("origin") is not None:
            tags.append(f"arb:origin={spec['origin']}")
        if spec.get("magic") is not None:
            tags.append(f"arb:magic={spec['magic']}")
        if all(k in spec for k in ("opportunity_id", "pair_id", "leg_key", "expected_legs")):
            tags = tags_from_meta(OpportunityMeta(
                opportunity_id=str(spec["opportunity_id"]),
                pair_id=str(spec["pair_id"]),
                leg_key=str(spec["leg_key"]),
                expected_legs=tuple(str(v) for v in spec["expected_legs"]),
                positions_digest=spec.get("positions_digest"),
                intent=str(spec.get("intent", "arbitrage")),
                origin=spec.get("origin"),
                venue_required_balance=spec.get("venue_required_balance"),
                enable_timeout=spec.get("enable_timeout"),
                market=spec.get("market"),
                magic=spec.get("magic"),
                wait_for_legs=spec.get("wait_for_legs", True),
            ))
        tags.extend(_score_tags(score_snapshot, spec, log))
        # PM 下单量统一保留到 order_size_increment 网格：SELL 向下取整保证不超卖，
        # BUY 正常四舍五入。持仓仍保留 token 真值(1e-6)。
        # OE/SE 无此键，不受影响。
        qty_value = float(spec["qty"])
        grid = (getattr(inst, "info", None) or {}).get("order_size_increment")
        if grid:
            g = Decimal(str(grid))
            rounding = ROUND_DOWN if order_side == OrderSide.SELL else ROUND_HALF_UP
            qty_value = float((Decimal(str(qty_value)) / g).to_integral_value(rounding=rounding) * g)
            if qty_value <= 0:
                log.warning(f"submit: {iid} qty {spec['qty']} rounds to zero on order grid {grid}; skip")
                return
        time_in_force = {
            "GTC": TimeInForce.GTC,
            "IOC": TimeInForce.IOC,
        }.get(str(spec.get("time_in_force", "GTC")).upper())
        if time_in_force is None:
            raise ValueError(f"unsupported time_in_force: {spec.get('time_in_force')!r}")
        order = order_factory.limit(
            instrument_id=iid,
            order_side=order_side,
            quantity=Quantity(qty_value, precision=inst.size_precision),
            price=Price(float(spec["price"]), precision=inst.price_precision),
            time_in_force=time_in_force,
            post_only=bool(spec.get("post_only", False)),
            tags=tags,
            client_order_id=ClientOrderId(f"ARB-{UUID4().value[:8]}"),
        )
        raw_position_id = spec.get("position_id")
        if raw_position_id is None:
            submit_order(order)
        else:
            position_id = (
                raw_position_id
                if isinstance(raw_position_id, PositionId)
                else PositionId(str(raw_position_id))
            )
            submit_order(order, position_id=position_id)

    return submit


def _score_tags(score_snapshot, spec: dict, log) -> list[str]:
    if score_snapshot is None:
        return []
    score = ""
    score_ts_ns = None
    try:
        pair_id = str(spec.get("pair_id") or "")
        snapshot = score_snapshot(pair_id) if pair_id else None
        if snapshot is not None:
            score, score_ts_ns = snapshot
    except Exception as exc:
        # 观测 metadata 不得阻断真钱订单。
        log.warning(f"submit: order score snapshot unavailable: {exc!r}")
    return order_score_tags(score, score_ts_ns)


class StrategyEvaluatorConfig(StrategyConfig, frozen=True, kw_only=True):
    """原生策略实例的配置。"""

    # NT `Strategy.__init__` 的实际实现要求这里是 str（上游注解仍写 StrategyId）。
    strategy_id: StrategyId | None = "ARB-EVAL"
    order_id_tag: str | None = "001"
    log_evaluations: bool = False


@dataclass(slots=True)
class _RuntimeDeps:
    """非 msgspec config 可放对象的字段(launcher 经 ArbContext 注入)。"""

    pair_registry: PairRegistry
    strategy_registry: StrategyRegistry
    portfolio: object                      # ArbitragePortfolio
    is_pair_executing: Callable[[str], bool]  # §7.5(#316):本 pair 执行在飞 → 跳过本 pair 评估
    loop: object                            # 单测兜底 loop;生产调度使用 NT register_executor 注入的 ActorExecutor loop
    router: StrategyRouter
    pair_inflight: object = None            # PairInFlightGate(§7);None → 不串行(测试/降级)
    definition: StrategyDefinition | None = None


class StrategyEvaluator(Strategy):
    def __init__(self, config: StrategyEvaluatorConfig, deps: _RuntimeDeps) -> None:
        super().__init__(config=config)
        self._pair_registry = deps.pair_registry
        self._strategy_registry = deps.strategy_registry
        self._portfolio = deps.portfolio
        self._is_pair_executing = deps.is_pair_executing
        self._router = deps.router
        self._definition = deps.definition
        self._test_loop = deps.loop
        self._registered_task_loop = None
        self._log_evaluations = config.log_evaluations
        self._pair_inflight = deps.pair_inflight  # §7:per-pair **评估**串行闸(#261:不进执行段)
        self._sports_store = None                 # #250:SportsGameStateStore(lazy,注册后经 self.cache 建)
        self._phase_store = None
        self._consecutive_trigger_store = ConsecutiveTriggerStore()
        self._in_game_position_store = InGamePositionRuntimeStore()
        self._eval_tasks_by_pair: dict[str, int] = {}
        self._order_filled_tasks_by_pair: dict[str, int] = {}
        self._order_filled_triggered: dict[str, set[str]] = {}

    def register_executor(self, loop, executor) -> None:
        super().register_executor(loop, executor)
        self._registered_task_loop = loop

    @property
    def evaluation_endpoint(self) -> str:
        return f"arbitrage.evaluate.{self.id}"

    def on_start(self) -> None:
        self._msgbus.register(endpoint=self.evaluation_endpoint, handler=self._dispatch_eval)

    def on_stop(self) -> None:
        self._msgbus.deregister(endpoint=self.evaluation_endpoint, handler=self._dispatch_eval)

    def has_pending_tasks(self, pair_id: str) -> bool:
        return bool(self._eval_tasks_by_pair.get(pair_id) or self._order_filled_tasks_by_pair.get(pair_id))

    def clear_pair_runtime(self, pair_id: str) -> None:
        self._order_filled_triggered.pop(pair_id, None)
        self._consecutive_trigger_store.delete_pair(pair_id)
        self._in_game_position_store.delete_pair(pair_id)

    def on_order_event(self, event) -> None:
        if not self._strategy_registry.has_decisions:
            return
        pair_id = self._pair_registry.get(event.instrument_id)
        game_id = self._pair_registry.game_id_for_pair(pair_id)
        if game_id is not None and (order := self.cache.order(event.client_order_id)) is not None:
            self._router.order_changed(game_id, order)

    def on_position_event(self, event) -> None:
        pair_id = self._pair_registry.get(event.instrument_id)
        game_id = self._pair_registry.game_id_for_pair(pair_id)
        if game_id is not None:
            self._router.position_changed(game_id)

    def on_order_filled(self, event: OrderFilled) -> None:
        """完整成交进入可配置终态树；部分成交等待后续终态。"""
        if self._router.paper is not None:
            try:
                self._router.paper.live_fill(self._definition, event, self.cache)
            except Exception as exc:
                self._log.error(f"Paper comparison fill failed: order={event.client_order_id} error={exc!r}")
        order = self.cache.order(event.client_order_id)
        if order is None or order.status != OrderStatus.FILLED:
            return
        self._dispatch_order_filled_tree(order, event)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """部分成交后撤单时，以最终累计成交仓位触发成交终态树。"""
        self._dispatch_partially_filled_terminal(event)

    def on_order_expired(self, event: OrderExpired) -> None:
        """部分成交后过期与撤单使用同一终态语义。"""
        self._dispatch_partially_filled_terminal(event)

    def _dispatch_partially_filled_terminal(self, event) -> None:
        order = self.cache.order(event.client_order_id)
        if order is None or self._filled_qty(order) <= 0:
            return
        self._dispatch_order_filled_tree(order, event)

    @staticmethod
    def _filled_qty(order) -> float:
        value = getattr(order, "filled_qty", None)
        if value is None:
            return 0.0
        converter = getattr(value, "as_double", None)
        try:
            return float(converter() if callable(converter) else value)
        except (TypeError, ValueError):
            return 0.0

    def _dispatch_order_filled_tree(self, order, event) -> bool:
        """直接调度订单成交终态树，不使用行情评估的 pair 门控或执行让路。"""
        order_key = str(order.client_order_id)
        meta = meta_from_order(order)
        pair_id = meta.pair_id if meta is not None else self._pair_registry.get(order.instrument_id)
        if pair_id is None:
            return False
        triggered = self._order_filled_triggered.get(pair_id)
        if triggered is not None and order_key in triggered:
            return False
        sport, competition = self._router._pair_scope(pair_id)
        request = self._router.make_request(
            pair_id, sport, competition, type(event).__name__, definition=self._definition,
        )
        if request is None or request.strategy.order_filled_tree is None:
            return False
        coro = self._evaluate_order_filled_tree(request, order, event)
        try:
            task = self._create_task(coro)
        except Exception:
            coro.close()
            raise
        self._order_filled_triggered.setdefault(pair_id, set()).add(order_key)
        self._order_filled_tasks_by_pair[pair_id] = (
            self._order_filled_tasks_by_pair.get(pair_id, 0) + 1
        )
        task.add_done_callback(partial(self._on_order_filled_eval_done, pair_id))
        return True

    def _dispatch_eval(self, request: EvaluationRequest) -> None:
        if not self.is_running:
            return
        pair_id = request.pair_id
        event_name = request.event_name
        # §6.10 §7:per-pair 串行 —— 同步 acquire(`create_task` 前,首个 await 前)。
        # 同 pair 已在飞(评估中/执行中)→ 直接放弃,不派发评估。单 loop 串行保证同突发后到的评估立刻看到。
        use_pair_gate = event_name != "SportsGameUpdate" and self._pair_inflight is not None
        if use_pair_gate and not self._pair_inflight.try_enter(pair_id):
            if self._log_evaluations:
                self._log.info(
                    f"Strategy evaluate skipped: pair_id={pair_id}, reason=pair_in_flight, "
                    f"request_id={request.request_id}",
                )
            return
        # acquire 与 release 同层对称 —— 闸在此置位,由本次 task 的 done-callback 唯一释放。
        # #261/#484:闸只管同 pair 非 score 评估；全局 ≤1 执行由 barrier 判定。
        coro = self._evaluate_and_fire(request)
        try:
            task = self._create_task(coro)
        except Exception:
            # 排程失败 → 协程**从未被排程**,一定不会跑、不会下单 → 此处释放闸是安全的。
            # (对比:若协程已排程仅回调挂不上,释放才会造成"闸放了但还在下单",故不在别处这么做。)
            coro.close()
            if use_pair_gate:
                self._pair_inflight.release(pair_id)
            raise                                     # 不吞:排程失败是真故障,要响亮暴露
        self._eval_tasks_by_pair[pair_id] = self._eval_tasks_by_pair.get(pair_id, 0) + 1
        task.add_done_callback(partial(self._on_eval_done, pair_id, release_pair_gate=use_pair_gate))

    def _on_eval_done(self, pair_id: str, task, *, release_pair_gate: bool = True) -> None:
        """取得 pair 闸的评估 task 的唯一释放出口。

        对取得闸的任务，正常返回 / 抛异常 / 被取消都释放；score 未取得闸，因此不释放。
        没有"已 fire 就交给执行"的例外 —— 那条例外正是 #260 泄漏的根源
        (跨组件交接需要判据,判据会漏)。全局 ≤1 执行由 barrier 用派生态另行保证。
        """
        if not task.cancelled() and (exc := task.exception()) is not None:
            # fire-and-forget task 的异常否则会被静默吞掉(只在 GC 时冒一条无上下文的 asyncio 警告)。
            # NT `Logger.error` 不吃 `exc_info`,故手工展开 traceback —— 异常可能来自 action 链任意
            # 深处(见 `web/actor.py:_on_serve_done` 的 `{exc!r}`:那里失败点唯一,这里需要栈定位)。
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self._log.error(f"Strategy evaluate failed: pair_id={pair_id}\n{tb}")
        if release_pair_gate and self._pair_inflight is not None:
            self._pair_inflight.release(pair_id)
        remaining = self._eval_tasks_by_pair.get(pair_id, 0) - 1
        if remaining > 0:
            self._eval_tasks_by_pair[pair_id] = remaining
        else:
            self._eval_tasks_by_pair.pop(pair_id, None)
        self._router._cleanup_pair_price_if_ready(pair_id)

    def _on_order_filled_eval_done(self, pair_id: str, task) -> None:
        """成交终态树 task 收口；只记录异常和维护生命周期，不释放行情 pair 闸。"""
        if not task.cancelled() and (exc := task.exception()) is not None:
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            self._log.error(f"Order-filled tree evaluate failed: pair_id={pair_id}\n{tb}")
        remaining = self._order_filled_tasks_by_pair.get(pair_id, 0) - 1
        if remaining > 0:
            self._order_filled_tasks_by_pair[pair_id] = remaining
        else:
            self._order_filled_tasks_by_pair.pop(pair_id, None)
            self._router._cleanup_pair_price_if_ready(pair_id)

    async def _evaluate_and_fire(self, request: EvaluationRequest) -> None:
        """本方法不碰 pair 闸；取得/释放均由 `_dispatch_eval` 与回调配对。"""
        pair_id = request.pair_id
        strategy = self._definition or request.strategy
        # §7.5(#316):本 pair 执行在飞 → 直接让路(策略前置 pre-check 放弃本 pair 机会;
        # 跨 pair 不再互相饿死,recovery 树不被无关 pair 的执行活动挡住)。
        if self._is_pair_executing(pair_id):
            if self._log_evaluations:
                self._log.info(f"Strategy evaluate skipped: pair_id={pair_id}, reason=pair_executing")
            return
        instrument_ids = self._pair_registry.instrument_ids_for_pair(pair_id)
        positions_digest = pair_positions_digest(self.cache, instrument_ids)  # #317:仅 position
        sports_store = self._get_sports_store()
        phase_store = self._get_phase_store()
        # 套利树 / 补偿树必须各自持有独立 scratch:Check 会把 legs 写入 scratch 给同树 Action 消费,
        # 若两树共用 ctx,补偿树单腿会覆盖套利树双腿。
        submitter = self._make_submitter(request)
        base_ctx = {
            "pair_id": pair_id,
            "cache": self.cache,
            "pair_registry": self._pair_registry,
            "sports_store": sports_store,
            "phase_store": phase_store,
            "consecutive_trigger_store": self._consecutive_trigger_store,
            "in_game_position_store": self._in_game_position_store,
            "positions_digest": positions_digest,
            "submitter": submitter,
            "pair_order_canceler": (
                self._make_pair_order_canceler(request) if request.handover else self._make_pair_order_canceler()
            ),
            "portfolio": self._portfolio,
            "strategy_defaults": self._strategy_defaults(),
            "event_name": request.event_name,
            "ts_now_ns": self.clock.timestamp_ns(),
            "trend_observations": [] if self._log_evaluations else None,
        }
        arb_ctx = EvalContext(**base_ctx, tree_kind="arbitrage")
        comp_ctx = EvalContext(**base_ctx, tree_kind="compensation")
        # 两树并行求值到最终计划；各树 scratch 独立，树内无计划叶会继续兄弟分支。
        arb_res, comp_res = await asyncio.gather(
            self._aevaluate(strategy.arbitrage_tree, arb_ctx),
            self._aevaluate(strategy.compensation_tree, comp_ctx),
        )
        # 两树只生成执行计划；补偿计划优先。
        arb_plan = arb_ctx.scratch.get("execution_plan")
        comp_plan = comp_ctx.scratch.get("execution_plan")
        plan = comp_plan or arb_plan
        source = "compensation" if comp_plan is not None else "arbitrage"
        if self._log_evaluations:
            arb_actions_str = [type(a).__name__ for a in arb_res.pending_actions] if arb_res.pending_actions else None
            comp_actions_str = [type(a).__name__ for a in comp_res.pending_actions] if comp_res.pending_actions else None
            trend = base_ctx["trend_observations"]
            trend_summary = f", trend={trend}" if trend else ""
            self._log.info(
                f"Strategy evaluate result: pair_id={pair_id}, arb_hit={arb_res.hit}, "
                f"arb_actions={arb_actions_str}, "
                f"comp_hit={comp_res.hit}, "
                f"comp_actions={comp_actions_str}, "
                f"plan={plan.kind if plan is not None else 'none'}, "
                f"source={source if plan is not None else 'none'}, "
                f"request_id={request.request_id}{trend_summary}",
            )
        if plan is None:
            return
        await self._dispatch_plan(request, plan, submitter, base_ctx["pair_order_canceler"], source)

    async def _evaluate_order_filled_tree(self, request: EvaluationRequest, order, event) -> None:
        """基于已写入 Cache 的订单/仓位终态执行独立树，并沿用标准执行计划出口。"""
        pair_id = request.pair_id
        instrument_ids = self._pair_registry.instrument_ids_for_pair(pair_id)
        submitter = self._make_submitter(request)
        pair_order_canceler = self._make_pair_order_canceler()
        ctx = EvalContext(
            pair_id=pair_id,
            cache=self.cache,
            pair_registry=self._pair_registry,
            sports_store=self._get_sports_store(),
            phase_store=self._get_phase_store(),
            consecutive_trigger_store=self._consecutive_trigger_store,
            in_game_position_store=self._in_game_position_store,
            positions_digest=pair_positions_digest(self.cache, instrument_ids),
            submitter=submitter,
            pair_order_canceler=pair_order_canceler,
            portfolio=self._portfolio,
            strategy_defaults=self._strategy_defaults(),
            event_name=type(event).__name__,
            trigger_event=event,
            trigger_order=order,
            ts_now_ns=self.clock.timestamp_ns(),
        )
        await self._aevaluate(request.strategy.order_filled_tree, ctx)
        plan = ctx.scratch.get("execution_plan")
        if plan is None:
            return
        await self._dispatch_plan(request, plan, submitter, pair_order_canceler, "order_filled")

    async def _dispatch_plan(self, request, plan, submitter, pair_order_canceler, source) -> None:
        if self._definition is not None:
            from nautilus_trader.model.identifiers import PositionId

            for prepared in plan.orders:
                raw_id = prepared.spec.get("position_id")
                if raw_id is None:
                    continue
                position = self.cache.position(PositionId(str(raw_id)))
                if position is None or (
                    position.strategy_id != self.id and (
                        not request.handover or self._router.evaluator_for_owner(position.strategy_id) is None
                    )
                ):
                    self._log.warning(f"Execution plan skipped: position {raw_id} is outside {self.id}")
                    return
        if not self._router.begin_plan(request):
            return
        try:
            await dispatch_execution_plan(
                plan,
                submitter=submitter,
                pair_order_canceler=pair_order_canceler,
                log=self._log,
                source=source,
            )
        finally:
            self._router.finish_plan(request)

    def _get_sports_store(self):
        """#250:lazy 建 SportsGameStateStore，供状态查询读取 PMS Cache。"""
        if self._sports_store is None:
            try:
                self._sports_store = SportsGameStateStore(self.cache)
            except Exception:  # noqa: BLE001 — 未注册 harness 无 cache
                return None
        return self._sports_store

    def _get_phase_store(self):
        if self._phase_store is None:
            try:
                self._phase_store = SportsPhaseStore(self.cache)
            except Exception as e:  # noqa: BLE001
                self._log.warning(f"SportsPhaseStore unavailable: {e!r}")
        return self._phase_store

    def _create_task(self, coro):
        """把 coroutine 投递到 NT kernel 为组件注册的运行 loop。

        loop 身份由 NT 保证:`kernel.py:1016` 在 `start_async()`(已跑在 kernel loop 上)内调
        `_register_executor()` → `register_executor(self._loop, ...)`,故 `_registered_task_loop`
        就是真正运行中的那个 loop。`_test_loop` 只用于未注册 executor 的单测 harness。

        **#260:删除了 `call_soon_threadsafe` 兜底分支。** 它防的是"当前不在该 loop 上"(与 f017b78ee0
        那次"loop 身份取错 → 协程静默不跑"是两个不同问题,旧 docstring 把二者混写)。该分支返回
        `Handle` 而非 Task,挂不了 done-callback,会让闸的释放静默失效;且它把"协程会不会跑"变成
        模糊态。按 #105 ② 同款纪律(无兜底猜测):不预防未证实的情况,真发生就让它响亮抛
        `RuntimeError: Non-thread-safe operation ...`,届时按实际成因解决。
        """
        loop = self._registered_executor_loop()
        if loop is None:
            return self._test_loop.create_task(coro)
        return loop.create_task(coro)

    def _registered_executor_loop(self):
        return self._registered_task_loop

    async def _aevaluate(self, tree, ctx):
        """求值到最终计划；无计划叶回滚 scratch 后继续兄弟分支。"""
        return await evaluate_tree_to_plan(tree, ctx)

    def _strategy_defaults(self) -> dict:
        params = self._router.arbitrage_params
        return {
            "share": params.share,
            "max_leg_share": params.max_leg_share,
        }

    def _make_submitter(self, request: EvaluationRequest | None = None):
        """返 async callable:统一 execution-plan dispatcher 用它提交订单。

        thin wrapper 经 module-level `make_submitter(...)`,最终调用 NT 原生 `Strategy.submit_order`。
        """
        def submit_order(order, **kwargs):
            if request is None or request.snapshot is None:
                self.submit_order(order, **kwargs)
                return
            owner = self
            if request.handover and (position_id := kwargs.get("position_id")) is not None:
                position = self.cache.position(position_id)
                if position is None:
                    return
                owner = self._router.evaluator_for_owner(position.strategy_id)
                if owner is None:
                    return
                if owner is not self:
                    order = owner.order_factory.limit(
                        instrument_id=order.instrument_id, order_side=order.side,
                        quantity=order.quantity, price=order.price, time_in_force=order.time_in_force,
                        post_only=order.is_post_only, tags=order.tags, client_order_id=order.client_order_id,
                    )
            self._router.track_submission(request, order.client_order_id)
            try:
                owner.submit_order(order, **kwargs)
            finally:
                if self.cache.order(order.client_order_id) is None:
                    self._router.submission_failed(request, order.client_order_id)

        return make_submitter(
            cache=self.cache,
            order_factory=self.order_factory,
            submit_order=submit_order,
            log=self._log,
            score_snapshot=self._order_score_snapshot,
        )

    def _order_score_snapshot(self, pair_id: str) -> tuple[str, int | None] | None:
        """读取创建订单前该 pair 最后已知的 Sports 比分帧。"""
        game_id = self._pair_registry.game_id_for_pair(pair_id)
        store = self._get_sports_store()
        if game_id is None or store is None:
            return None
        state = store.get(game_id)
        if state is None:
            return None
        score = str(getattr(state, "score", "") or "").strip()
        if not score:
            return None
        raw_ts = getattr(state, "ts_event", None)
        return score, int(raw_ts) if raw_ts is not None else None

    def _make_pair_order_canceler(self, request=None):
        """返同步 callable：重读 pair open orders，并作为同组 NT CancelOrder 送入 barrier。"""
        def cancel(pair_id: str, client_order_ids: tuple[str, ...] = ()) -> int:
            targets = set(client_order_ids)
            seen = set()
            orders = []
            for raw_instrument_id in sorted(
                self._pair_registry.instrument_ids_for_pair(pair_id),
                key=str,
            ):
                instrument_id = (
                    raw_instrument_id
                    if isinstance(raw_instrument_id, InstrumentId)
                    else InstrumentId.from_str(str(raw_instrument_id))
                )
                for order in self.cache.orders_open(instrument_id=instrument_id) or ():
                    owner = self
                    if getattr(self, "_definition", None) is not None and order.strategy_id != self.id:
                        if request is None or not request.handover:
                            continue
                        owner = self._router.evaluator_for_owner(order.strategy_id)
                        if owner is None:
                            continue
                    client_order_id = str(getattr(order, "client_order_id", "") or "")
                    if targets and client_order_id not in targets:
                        continue
                    key = client_order_id or str(id(order))
                    if key in seen:
                        continue
                    seen.add(key)
                    orders.append((order, owner))
            expected = tuple(
                str(getattr(order, "client_order_id", "") or "")
                for order, _ in orders
            )
            opportunity_id = new_opportunity_id()
            for order, owner in orders:
                cancel_key = str(getattr(order, "client_order_id", "") or "")
                owner.cancel_order(
                    order,
                    params=cancel_params_from_meta(
                        CancelOpportunityMeta(
                            opportunity_id=opportunity_id,
                            pair_id=pair_id,
                            cancel_key=cancel_key,
                            expected_cancels=expected,
                        ),
                    ),
                )
            return len(orders)

        return cancel
