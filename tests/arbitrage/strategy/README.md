# strategy 测试

- **strategy-4.framework.match-decision**。用临时 binding 配置逐场选策，输入一场 Paper 结算，再触发下一场首次赛中评估。验收要求模型只读取已结算样本，保持全局启动策略，并在首轮信号回传后锁定本场实际路由。见 `test_match_decision_trains_only_after_settlement_and_leaves_binding_default` 和 `test_first_frame_signal_routes_after_paper_and_locks_selected_strategy`。

- **strategy-4.framework.switch**。有挂单时将动态 binding 从 A 选为 B，后续评估走接管策略。清空前分别保持 B 或再选 C。清空后直接走最新选择，旧的已调度计划仍可开始执行。验收见 `test_switch_strategy_routes_inventory_then_returns_to_latest_selection`。
- **strategy-4.framework.switch-owner**。创建归属 A 的挂单和仓位，让接管策略执行撤单和平仓计划。通过本地消息端点核对撤单命令、平仓订单和仓位 ID 的归属。验收见 `test_switch_strategy_preserves_native_owner_for_close_and_cancel`。

对应章节: `refactor.md §5.4 / Q21`;详细设计 `architectures/strategy/architecture.md`(Q21 锁定 2026-05-24)

**Q21 框架锁定(2026-05-24)**:Strategy 不再是单体决策类,而是 **scope-priority + condition tree + 套利/补救并行** 框架。架构详细设计见 `architectures/strategy/architecture.md`(标准 7 节)；所需策略语义已落到当前 Check / Action，迁移前 services 实现已删除。

**测试结构**:
- 框架层(本 README §"strategy-4.framework.x"):`StateQuery` / `BoolExpr` / `Condition` 树评估 / `StrategyRegistry` / `StrategyEvaluator` —— 无外部执行副作用,可全单测；StateQuery 可向命中分支提交 per-eval scratch
- 实现层(本 README §"strategy-4.{N}.x" 沿用编号):具体策略行为(Q13 全量重算 / 双腿原子 / 补偿撤单 / hook 契约 / 深度缩放 / 概率转换)—— 已挂在新框架的 Check/Action 上落地

## 锁定的关键性约束(2026-05-09 修正后)

- Strategy **只管决策**(机会值不值得做、按什么参数下单、深度缩放算应该下多少)
- Strategy **不引用 Risk** —— 直接 `submit_order(...)`,NT `ExecutionEngine` 自动经过 `ArbitrageRiskEngine` 拦截
- Strategy **拥有深度缩放**(`_adjust_share_by_liquidity` hook,从 `cache.order_book(...)` 读流动性)
- 订单追踪走 NT `Strategy` 自带回调(`on_order_submitted` / `on_order_filled` / `on_order_denied` / `on_order_rejected`)
- 订单生命周期:RiskEngine 拒绝 = `on_order_denied`;venue 拒绝 = `on_order_rejected`

## Q13 新增约束(2026-05-19,关联 `refactor.md §6.8`)

- Strategy **每一轮循环都必须全量重算意图**,不能假设上一轮发的 submit 还在 execution 队列里排队
- 当 execution 入口检测到残留挂单时,**会退化为 cancel-only session 并丢弃 strategy 当次传入的 submit**(strategy 不会收到错误,只是没下成);下一轮 strategy 重新评估行情后自行重发,可能发的是另一个意图
- 这意味着 strategy 端 loop 周期不能太长,否则有"明明该下却等到下一轮才下"的延迟
- execution 内部 **recovery loop 已移除**;补救 / 撤后再下 / 单腿失败时的另一腿补偿撤单,**全部由 strategy 承担**(显式 defer 到 Step 4 设计)
- 现实风险: 短期会出现"裸单飘着没人管"的窗口(Q-F),strategy 设计时必须有兜底

## Strategy Debug 覆盖契约(Q21 + #39 修订)

**老的"单体 Strategy + protected hook + Debug 子类"设计已撤回**(refactor.md #39)。Q21 框架下,
strategy 参数(min_rebate / price / size / share_scaler 等)是具体 `Check`/`Action` 的**构造参数**,
属于 first-class config。要 debug 时,**直接配置一份 debug 版 Strategy 实例**(同 scope,
`Check`/`Action` 用极端参数),走 `StrategyRegistry.register_*` 装载:

```python
prod = Strategy(scope_key="sport:Soccer",
                arbitrage_tree=Condition(..., checktion=AndCheckExpr(RebateCheck(min_rate=0.05)),
                                          action=PMSubmitAction(...)))
dbg  = Strategy(scope_key="sport:Soccer",
                arbitrage_tree=Condition(..., checktion=AndCheckExpr(RebateCheck(min_rate=-10.0)),
                                          action=PMSubmitAction(price_override=0.01, size_scaler=0.001)))
strategy_registry.register_sport("Soccer", dbg if debug_cfg.enabled else prod)
```

无 `DebugArbitrageStrategy` 类,无 `_get_*` hook,无 `EvalContext.debug_overrides`。原因:Q21
拆出 Check/Action 后,参数已是 first-class,**hook 机制冗余**;且 hook 注入会让生产 Check/Action
带 `if ctx.debug_overrides` 分支,违反 P10。

## 预期用例(摘要)

### strategy-dynamic-binding：动态绑定（离线验收）

| 编号 | 前置和输入 | 步骤 | 验收 |
|---|---|---|---|
| binding-1 | 固定绑定、动态绑定及 pair/competition_PM/competition/sport 覆盖 | 加载配置并分别调度行情评估和终场结果 | ATP/WTA 归一化为 Tennis 后仍独立绑定；pair 优先，PM 类别缺失回落，赛果更新对应类别 |
| binding-2 | 同一比赛匹配两条动态绑定，一条 binding 覆盖多个市场 | 发布一个含多个 pair 的已确认结果 | 每条匹配绑定各调用一次并独立更新。下一轮评估读取更新后的活动策略 |
| binding-3 | 函数抛异常或返回未知策略，另一条匹配绑定能成功 | 发布结果并继续调度评估 | 失败绑定保留原策略和私有数据，记录失败。另一条绑定照常提交新状态 |
| binding-4 | 同一 scope 有四场，分别有活动挂单、曾持仓且已平仓、只有未成交的终态订单、从无订单及仓位 | 更新活动策略并调度各场下一轮评估，再未成交撤掉第一场的全部挂单 | 起初前两场沿用原策略，后两场读取新策略。第一场撤完且从未持仓后，下一轮也读取新策略 |
| binding-5 | 两条动态绑定配置同一函数，各自有私有统计 | 清理一场比赛，移除其中一条绑定，再重建 Registry | 场次清理保留两条绑定的统计。移除绑定只释放对应状态。Registry 重建后各绑定从配置初始化 |
| binding-6 | 同一场有旧策略和新策略的评估交错 | 让其中一轮先形成有效挂单，再让另一轮到达提交边界 | 提交边界沿用有效挂单对应的场次策略，不混用两套策略 |
| binding-7 | 动态绑定已生成选策快照 | 连续读取，分别处理只更新统计和实际换策的结果，再移除绑定 | 连续读取和统计更新复用只读快照。换策和移除当场更新快照，旧快照保留原选择 |

### strategy-native-routing：NT 实例路由（离线验收）

`test_evaluator.py` 通过 NT 消息总线派发两份策略，并用原生订单接受、撤销和成交回调验证场次归属。
收到终场比分时仍保留订阅。收到 `PairEvicted` 后验证盘口和两条比分回调按所属 pair 和场次释放。

| 编号 | 前置和输入 | 步骤 | 验收 |
|---|---|---|---|
| native-route-1 | 两个原生策略实例服务同一赛事类别，有挂单的比赛 A 和无挂单且从未持仓的比赛 B | 终场结果切换活动策略，然后分别发 A、B 的行情事件 | A 只进入原实例，B 只进入新实例，且同一轮只发生一次评估 |
| native-route-2 | 原实例已有挂单，binding 已切换 | 让旧单成交并产生仓位事件 | 仓位的 `strategy_id` 与开仓成交一致，订单和仓位回报都交给原实例，场次历史由路由 Actor 更新 |
| native-route-3 | 已匹配的 PRE 场次，首个合格 PM 双边盘口的顶价与上一帧相同，且本轮不派发评估 | 通过同一 market topic 发布盘口，随后切换 binding 并派发下一次评估 | 高优先级回调先写入一次 `first_price`，默认优先级回调按同价跳过评估。新实例从同一 `PairPriceStore` 读到已采价格 |
| native-route-4 | 已采 `first_price`，比分将从赛前进入赛中，随后当前盘打回非零平局 | 写入 Store 后，通过同一场的 score topic 依次发布赛中和打平通知，最后释放订阅 | `priority=5` 先完成 `start_price` 的首次采集与平局刷新，`priority=0` 再派发评估。每轮只有选中实例收到请求，退订时两个回调均解除 |
| native-route-5 | 固定 binding 指向同一套策略配置 | 将相同盘口与比分事件分别输入原入口和拆分后的路由入口 | 触发时点、归一化执行计划和订阅回收一致 |
| native-route-6 | 旧实例已取得某 pair 的盘口评估门控，该 pair 尚无挂单或持仓历史 | 同 scope 切换 binding，再发布该 pair 的盘口事件，待旧评估完成后重试 | 新实例先遵守同一个门控，旧任务完成后下一帧能进入新实例 |
| native-route-7 | 固定策略与相同盘口、配置、挂单及仓位 | 用原入口和拆分后的路由入口走离线提交及撤单 | 核对方向、outcome、价格、数量取整、TIF、post-only、标签、平仓目标和撤单范围。原生 ID 按所属实例生成，风控及 barrier 行为一致 |

### strategy-4.1: ArbitrageStrategy 订阅 MatchedPair → 自动调 subscribe_order_book_deltas
### strategy-4.2: 套利决策算法等价于原 orchestrator 的逻辑
### strategy-4.3: 深度缩放 `_adjust_share_by_liquidity` 从 cache.order_book 读
### strategy-4.4: 流动性太差时返回 None,Strategy 放弃机会(不发订单,不算被风控拒)
### strategy-4.5: 双腿订单原子下单
### strategy-4.6: NT 订单回调 `on_order_submitted` / `on_order_filled` / `on_order_denied` / `on_order_rejected` 全部正常触发
### strategy-4.7: 单腿成交另一腿 denied 时的补偿撤单(关联 `bug_compensating_cancel_missing`)
### strategy-4.8: hook 点契约(默认实现 + 子类可覆盖)

### strategy-4.9: 每轮全量重算,不缓存待下单(Q13)

**前置**: strategy 在循环 N 发出 submit A;execution 因残留挂单走 cancel-only session,丢弃 A
**输入**: 进入循环 N+1
**期望**:
- strategy 重新读 cache.order_book / matched_pair(#108:不再读 `leg_settled`;执行健康由 Risk liveness gate 统一管,strategy 不读)
- 重新计算意图(可能是 B,不是 A)
- 重新调 submit
**验收**: strategy 内部无"上一轮 A 在等"的状态机;每轮独立决策

### strategy-4.10: 残留挂单导致 submit 被丢弃的可观测性(Q13)

**前置**: strategy 发 submit,execution 检测到残留挂单
**输入**: cancel-only session 启动并丢弃 submit
**期望**:
- strategy 端能从 cache / event 知道"上次发的没下成"(具体机制 Step 4 设计时定: 是不触发 `on_order_submitted` / 还是通过 leg_settled / 还是新的事件)
- 不出现"strategy 以为下了实际没下"的盲区
**验收**: 设计阶段必须确定 strategy 的感知途径

### strategy-4.11: execution recovery 已移除 → strategy 端补救路径(Q13,defer)

**延后**: 单腿失败 / 裸单飘着 / 撤后再下等专门 recovery 状态机仍待专项设计;当前主流程靠 residual cancel-only、opportunity barrier、下一轮全量重算和 `mean_rebate_recovery` 覆盖已落地路径。
**关联**: `bug_compensating_cancel_missing`,Q-F 裸单窗口

### strategy-4.12: Strategy 不再调 Portfolio way_rebate 系列接口(2026-06-22)

**前置**: `ArbitragePortfolio` 已 swap 到 `kernel._portfolio`;某 MatchedPair/OBD 事件到达
**输入**: Strategy 评估当前 `mean_rebate`/`mean_rebate_recovery` 树
**期望**:
- `mean_rebate` 主策略只从 live Cache 订单簿计算机会 rate,不读 `portfolio.way_rebate/min_way_rebate`
- `mean_rebate_recovery` 从 live Cache 持仓 + instrument_info + 订单簿计算补齐后的 outcome return rate,不读 Portfolio way_rebate
**验收**:
- `src/arbitrage/strategy/**` 无 `portfolio.way_rebate` / `portfolio.min_way_rebate` 调用
- Strategy 不再构建 `OpportunitySnapshot`,也不维护 strategy 级 `way_rebate`

### strategy-4.14: Strategy 调用 way_rebate 前的 settled pre-check(已失效,2026-06-15)

> ⚠️ **失效**:`leg_settled` 已由 `VenueExecutionLiveness` 取代。Strategy 不再做 settled/liveness pre-check;执行健康由 Risk 统一门控。旧用例保留为历史,不作为现状验收。

**前置**: MatchedPair 事件到达,strategy 准备评估机会
**输入**: strategy 内部按顺序:
1. 从 cache 读 `leg_settled[pair_id]`(具体 cache 访问 API 待 Step 5 实施时定)
2. 判断:
   - entry **不存在**(从未对此 pair 发起过 execution) → **通过 pre-check**,继续调 `portfolio.min_way_rebate`
   - entry 存在 且 **所有方向 true** → **通过 pre-check**,继续
   - entry 存在 且 **任一方向 false** → **放弃机会**,不调 way_rebate,不发订单
**期望**: 满足上述三分支
**验收**:
- strategy 在 way_rebate 之前显式有 pre-check 代码路径
- pre-check 失败时:不调用 portfolio API,不调用 submit_order,early return
- 与 §6.9.3 way_rebate 内部 gate 双重防御(Portfolio 内部 gate 兜底其它调用方如 WebGateway)
**注释**: pre-check 失败的原因(submit 没到 venue / WS 死 / 页面挂)留给健康检查兜底(§6.8.3 / §6.8.4),strategy 只需 abort,不做自救

### strategy-4.14b: Strategy 不读取 VenueExecutionLiveness(2026-06-15)

**前置**: 某 venue 的 `venue_order_alive=false` 或 `venue_position_alive=false`;MatchedPair/OBD 仍触发 Strategy 评估。
**输入**: Strategy 计算机会并生成下单 specs。
**期望**:
- Strategy 不查询 `VenueExecutionLiveness`、不查询 `leg_settled`。
- Strategy 若机会满足自身条件,仍生成带 `arb:opportunity_id` / `arb:pair_id` / `arb:leg_key` / `arb:expected_legs` 的 SubmitOrder。
- 是否拦截由 Risk 的 required venues liveness gate 决定。
**验收**:
- Strategy deps 中无 `leg_settled` / `venue_liveness` 注入。
- 测试可用 fake Risk 接收路径验证 submitter 仍写完整 opportunity metadata。

### strategy-4.13: Strategy 不缓存 Portfolio 持仓收益指标(Q14,2026-06-22 修订)

**前置**: 同 4.12
**输入**: 同一轮 loop 中多次 evaluate
**期望**: Strategy 不缓存 Portfolio 派生收益指标;机会值来自当前 live Cache 订单簿/持仓计算
**验收**: Strategy 代码不持有 `_way_rebate_cache` / `_last_rebate` 等字段,也不从 Portfolio 拉 way_rebate

### ~~strategy-4.15: 健康检查互斥 pre-check~~ —— 已退役(#108,2026-06-16)

> ⚠️ **失效(#108)**:strategy⊥健康检查互斥退役。strategy 不再订 `health_check.*`、无 `_hc_running`、无 pre-check。
> 原因:执行页 reload(撞下单的真正理由)已迁 NT reconciliation;剩余 competition 页 reload 在另一张页、OE 下单
> `page.evaluate` 与焦点无关,不冲突。详见 synchronization §8.6 / refactor #108。以下为迁移前记录。

**前置**: 任一 venue 健康检查 tick 正在跑(strategy 已收到 `health_check.started`,本地 `_health_check_active=true`)
**输入**: 一个满足阈值的套利机会到达,strategy 进入决策流
**期望**:
- submit 前 pre-check 命中 `_health_check_active` → **放弃机会,early return,不 submit**(与 settled pre-check 并列;全局粒度,不分 venue/competition)
- strategy 不发 `execution.started`
- 下一轮(健康检查 `health_check.finished` 后)重新评估行情,若机会仍在则正常 submit
**验收**:
- strategy 订阅 `health_check.*` 维护 `_health_check_active` 镜像;**OE/PM 各发各的消息,strategy 用 ref-count 并成一个全局状态**(count>0 即放弃,容许两 venue 健康检查并存 count=2,§6.10)
- pre-check 在**首个 await 前同步**判定(单 loop 无锁,§6.10)
- 反向:strategy 决定 submit 时发 `execution.started`、terminal/timeout 发 `execution.finished`(供健康检查让路)

### strategy-4.16: 执行在飞时健康检查让路(Q19,反向验证)

**前置**: strategy 已 submit、`execution.started` 已发、execution session 进行中
**输入**: 健康检查 alert 在此期间 fire
**期望**: 健康检查 tick 看到 `_execution_active` 跳过(见 pm-adapter-5.health.5 / oe-adapter 对应用例);执行不被打断,track 到 terminal/timeout
**验收**: 执行全程不被健康检查干扰;`execution.finished` 后健康检查恢复

### strategy-4.17: live state + pair open-order baseline(#266)

**前置**:MatchedPair 已注册可交易 instruments，Strategy 准备评估。
**输入**:Evaluator 开始一次 evaluation。
**期望**:
- 只记录当前 pair open orders 的不可变 digest；
- Check/Action 对 order book、instrument info、position、constraints 均在使用点读 live Cache；
- `PlaceBetsAction` 把同一 digest 写入每条真实腿 spec。
**验收**:`tests/arbitrage/common/test_open_orders.py` 覆盖摘要稳定性与字段/集合变化；
`test_evaluator.py::test_submitter_wired_into_eval_context` 覆盖 evaluator 注入；
`test_action_place_bets.py::test_action_calls_submitter_when_present` 覆盖所有腿透传。

## Slice 9 落地(2026-05-31 #49):mean_rebate 策略 + 框架小改

详设见 `architectures/strategy/architecture.md §3.8`(slice 9 落地段)+ `_cross-cutting/configuration.md §10`(slice 9 ✅)。

**当前框架边界**:
- ✅ `test_bool_expr.py` / `test_json_loader.py`:self_hits 由当前状态 `StateQuery` 与 AND/OR/NOT 组成；命中分支可提交 per-eval scratch，失败/未采用分支回滚
- ✅ `test_evaluator.py`:Evaluator 注入 live cache、PMS `sports_store` 与 position digest（#317:open_orders_digest 已删）
- ✅ `test_eval_context_strategy_defaults_read_arbitrage_params`:每轮从 live `ArbitrageParams` 读取 `share/max_leg_share`；`fx` 不进入 Strategy defaults

**用户域 Check/Action**(slice 9 #49):
- ✅ `test_check_mean_rebate.py`:3-way 套利 > 阈值 → True 写带 `share_if_wins` 的 legs / rate < 阈值 → False 不写 / 缺方向 → False / 2-way 也支持 / 从 NT `InstrumentId.venue` 或兼容字符串提真实 venue / SE 作为 registry decimal odds venue 可触发 / 同概率 tie-break 经 Venue Registry `venue_preference_rank` 稳定排序 / strategy params.share 覆盖 Web 默认 share
- ✅ `test_check_one_side_rebate.py`:binary pair 的 `[yes,no]` 多 venue同 outcome 全部参与笛卡尔积枚举 + target 阈值过滤；`one_side` 缺失/`True` 保持定向剩余预算分配，`False` 时两 outcome 均以 `arbitrage.share` 为 `share_if_wins`（decimal qty 仍按赔率反算）；candidate 枚举保持原样，最终下单由 `candi_select` 只选一个；缺 live state、缺 claim、缺 order book、非正价格、非正 share 及非法 `one_side` 均 fail-fast
- ✅ `test_rate_range_includes_min_rate_and_excludes_max_rate`：用两边 PM ask `0.25` 和 `0.50` 产生 `1.0` 和 `0.5` 两个候选 rate。`min_rate=0.5, max_rate=1.0` 仅保留 `0.5` 的候选。两阈值都设为 `0.5` 时，检查返回 false，且不写入 candidates。
- ✅ `test_max_rate_alone_allows_negative_rate`：两边 PM ask 为 `0.50` 和 `0.75`，仅配置 `max_rate=-0.4` 时，检查通过且仅保留 rate 为 `-0.5` 的候选。
- ✅ `test_check_one_side_recovery.py`:先以 `min_rate` 命中 one-side 盘口，再以当前最大实际 share 为目标生成 mean recovery 缺口腿；`less` 缺失/`False` 保持 `rate >= min_rate`，`True` 使用严格 `rate < min_rate`（等号不命中）；`current_position` 缺失/`False` 时任一 target candidate 达标即可，`True` 时只比较当前最大持仓 outcome 的 candidate，且 rate 仍使用两边当前盘口、不使用开仓价。覆盖两个比较方向、边界、非法参数、`min_repaired_rebate` 与 `force` 双向率门、默认跨 venue 最优价选择，以及内部 one-side candidates 不泄漏到 action scratch
- ✅ `test_check_neg_rebate.py` + `scenarios/one_side_rebate`:one_side_rebate 生成 candidates 后读取当前 Portfolio outcome 净利润/share，以最大 outcome share 为共同分母；按 candidate 的 `target_role` 只保留当前 rebate `<= max_rate` 的方向。覆盖默认阈值 0、等号边界、单方向筛选、全部淘汰后的 scratch 回滚、空仓按 0、非法 target、outcome 不完整、缺 Portfolio/candidates 与经济投影异常
- ✅ `test_check_cross_venue.py`:套利树 checktion 过滤全同 venue 的 `legs`;对 `candidates` 数组删除全同 venue candidate,剩余为空则拒绝;补偿树不使用该 check
- ✅ `test_check_mean_rebate_recovery.py`:已有单边持仓 → 生成缺口 outcome recovery leg 到最大实际 share / 当前率已达标不触发 / 修复后最差 rebate 低于阈值不触发 / 无缺口不触发 / OE/SE 缺口 qty 与实际 share 经 Venue Registry 按 USD stake gross payout 反算(`missing/odds`,不乘 fx)，并保留 `share_if_wins=missing` 供后续 `venue_replace` 重算 PM 数量 / 同概率 tie-break 经 Venue Registry `venue_preference_rank` / typed `InstrumentId` info map 兼容 / 既有持仓 `avg_px_open=0` 时不触发 recovery / `venue_select=True` 时即便 OE 赔率更优也只选 PM 补救腿、缺口 outcome 无 PM 报价则 fail-closed 不补 / **#321 费率分母 = 配置的意向 share**(判别性:同一失衡仓位 `share=1`→触发补救、`share=20`→前置门判已达标不补,证明分母取配置 share 非 max 在场 share;补单目标位仍 max 在场 share=10)/ 配置 share 缺失或 ≤0 时 fail-closed 不补
- ✅ `test_action_place_bets.py`:基础 size/override/spread/fail-closed 行为；PM 互斥仓位和 constraints 从 live Cache 读取，识别到互斥 LONG 后不再要求 SELL 限价与 best bid 交叉（缺 bid/非交叉/spread 后非交叉仍优先减仓，可能形成挂单）；Strategy 始终保留计划价，`market=true` 只写订单 metadata，市价转换留给 Execution adapter 的最终提交边界
- ✅ `test_action_share_limit.py`:单一 `legs` 在 share_limit 内直接缩放 USD 口径 `qty/share_if_wins` / remaining 与 qty 公式按 Venue Registry `odds_model` 分支 / probability venue 用真实 venue查 Portfolio share / candidate 数组逐个缩放并输出 `adjusted_share` / 无 remaining 或缺 `qty/share_if_wins` 的 candidate 被移除 / 单一 legs 缺 `qty/share_if_wins` 时清空 / 未配 max_leg_share 时使用 Web 默认 / strategy params.max_leg_share 覆盖 Web 默认 / 不再用 action share 兜底；`current_order_gate` 使用 `{enable,ignore_start_price}`，默认关闭，开启后任一 pair 非终态订单（含 INITIALIZED/SUBMITTED）默认清空全部输出，终态历史不拦；开启 ignore 后仅忽略已 SUBMITTED 且 `arb:intent=start_game` 的活动订单，不依赖价格或历史 submitted 数量；未提交或其它 intent 活动单仍拦，并覆盖缺 live 状态、旧 spread 字段及非法对象参数；`current_position_gate` 默认关闭，开启后跨 venue 聚合当前持仓 outcome，无仓不筛、单边仓只留同 outcome、双边仓保留两边，并覆盖 candidates 逐腿过滤、空 candidate 淘汰及非法参数。
  `opposite_position={"enable": true}` 验证同 pair 的跨 venue 反向仓位、无仓或零份数不出单、双开仓位门的交集、逐腿删空及通过后按份数缩量。旧布尔配置同样适用。
  开启 `different_game` 后，准备带下单比分的开仓单和现存反向仓位。用同分、比分变化、无比分以及 OE SHORT 仓位执行 `share_limit`，验收仅在存在一笔经济方向相反且下单比分不同的仓位时保留候选腿。
- `strategy-4.share-limit.opposite-position-different-set`：开启 `different_set`，准备候选腿和带下单比分的反向持仓。执行 `share_limit`，比较同盘局分变化、跨盘及缺比分三种输入。验收仅跨盘保留候选腿；与 `position_tp` 同开时须由同一仓位满足两项条件；与 `break_tp` 同开时拦截。
- ✅ `strategy-4.share-limit.opposite-position-tp`：准备带下单比分的开仓单、现存反向仓位和当前比分。以普通保发、净破发增加或回吐、净赢盘增加、抢七小分变化、缺首局发球方和 OE SHORT 执行 `share_limit`。验收 `position_tp=true` 时仅在仓位经济方向的任一净优势增加时保留反向候选，覆盖四局制、跨盘发球顺序以及与 `different_game` 同时开启。
- ✅ `strategy-4.share-limit.opposite-position-break-tp`：设置 `break_tp=2`，用带开仓比分的反向持仓运行 `share_limit`。验收第二盘仅同盘净破发增加时保留候选；保发、跨盘、赢抢七、比分或首发方缺失时拦截；其他盘即使净破发增加也拦截，覆盖四局制及与 `position_tp` 同开。
- ✅ `strategy-4.share-limit.position-tp-reverse`：准备对向持仓及不同的双边净利润，执行 `share_limit`，再经 `candi_select` 和 `place_bets` 检查执行计划。净优势退回时直接拦截候选且跳过利润查询。净优势增加后，验收使用反向情景的正净利润作为预算，按实际下单限价重算份数，覆盖显式和默认 `max_leg_share` 均小于目标份数的情况，覆盖 PM BUY、OE 合成 SELL、两边非负及缺正预算时清空候选、三种候选输入形态。
- ✅ `strategy-4.replay.outcome-exposures`：在模拟账本买入并卖出同一个 token，随后从策略回放 Portfolio 读取双边净利润。验收含已实现盈亏时两边各计入同一笔平仓利润，仅当前仓位的投影为零。用例见 `tests/arbitrage/paper/test_replay_strategy_log.py`。

- **strategy-enjure-stage**。分别配置 ATP 的 `enjure` 与 ITF 的 `itf_enjure`，给各 binding 输入各阶段比赛及结算。分别验证省略旧 share 或保留旧 share 的配置均使用顶层值及阶段规则。ITF 的资格赛首轮、后续轮次、缺失或无法识别的阶段应无实盘策略路由、无 Paper 候选、无决策结算 scope。ATP 缺失阶段归「其它」。验证各阶段初始策略独立，命中某阶段的阈值只改变该阶段的后续选择。
- ✅ `test_action_venue_replace.py`:`legs/candidates/selected_candidate`(candidate 即包了元数据的 legs 数组,三种输入都支持)中的非 PM 腿按同 outcome 替换为 PM 路由腿;逐腿 `share_if_wins` 不变。`tier_ignore=True` 只读取 pair 中 OE instrument 的原始 `competition_name`，Challenger、WTA 125K、普通 WTA、UTR 与 ITF 均判为低级别并清空三种输出，阻止该 pair 下单；归并后的 `info["competition"]` 不参与判级，缺原始 OE 名称或 ATP 非低级别名称沿用旧路径，缺失/`False` 完全兼容旧路径，非法非 boolean fail-fast。tier 拦截优先于 `set_exempt` 且不读 start_price；旧 `tier_convert` pre/post 反转已删除。可选正整数 `set_exempt` 在 Sports state `period=S<N>` 与 N 相等时豁免 `convert/attitude/deviate_convert/random_convert`，非 PM 腿仍默认同方向替换，缺/坏 period 或盘号不等时不豁免。`pm_price` 只控制未反转的非 PM 输入腿：默认/`True` 用 PM 实时 ask，`False` 保留原 order prob。`convert` 仅原生 PM 腿直接反转；再未命中时，`attitude=True` 以原 outcome PM bid 命中 `bid<=start_price`，`deviate_convert=True` 命中 `bid>=1.2×start_price` 且不设上限，动态反转共同要求当前 outcome 有有效 start、完整 PM ask commission 位于 `[0.98,1.02]`。缺当前 outcome start 只跳过动态反转，不要求 pair start 完整，也不拦截原生 PM 保持或非 PM 默认同方向替换。`random_convert=P` 接受 `[0,1]` 有限数字并在既有处理完成后对未命中 `convert` 的最终腿独立抽样：缺失/0 不抽样，1 对未豁免腿必中，样本严格小于 P 才命中；它可以再次反转 `attitude/deviate_convert` 的结果，但原生 PM 腿命中 `convert` 或当前盘命中 `set_exempt` 时不抽样。非法数值 fail-fast，撤单不抽样。任何实际反转始终使用最终 PM token 实时 ask并忽略 `pm_price`；PM `qty=share` 不随价变,合成 decimal NO 执行字段不残留;撤单计划不改写;`venue_replace -> share_limit` 时额度查询落到最终 PM venue/outcome
- ✅ `test_action_venue_replace.py` 首仓价格反转。准备两边实时 PM ask 和 `start_price`，包含排序相反的场景。启用 `first_mayor_reverse` 后验收按 `start_price` 把高价方向切到低价方向，订单仍按目标实时 PM ask 定价。同价、缺 `start_price` 或目标缺实时 ask 时跳过。加入已平仓 Position、已成交订单、零成交撤单和盘号豁免，分别验收历史持仓约束和 `set_exempt`。
- ✅ `test_action_venue_replace.py` 二次入场方向。开启 `second_mayor`，分别使用从未持仓、当前持仓、已平仓 Position 和缓存成交记录。验收空仓且曾持仓时仅保留开赛价较高的买腿，同价或缺价时全部买腿被筛掉，卖腿保留。方向反转后再检查最终方向。
- `venue_replace.pm_gate` 验收：混合候选含原始 PM YES 和非 PM NO。设为 `True` 时输出 PM YES，设为 `False` 时输出替换后的 PM NO，省略时两腿都保留并按常规路径处理。用例覆盖 candidates、裸 legs 全部被过滤、selected candidate 与 legs 同步、撤单请求和非法参数。
- ✅ `fx` 边界收口:Strategy Check/Action params 不再接收无效 `fx`;`fx` 只保留在顶层 `ArbitrageParams` 和 adapter 入站/出站换汇边界。
- ✅ `test_action_candi_select.py`:只在本树 candidate 中做最小下注门控和 max-share 选择；覆盖 `min_quantity/min_notional`、整 candidate 淘汰及 legs-only 包装，不承担树间优先级
- ✅ `test_action_dash_gate.py`:`candi_select` 后按对应 `start_price` 的 50% 严格过滤 BUY 腿；覆盖低于删除、等于保留、SELL 保留、`claim/role` outcome 映射、缺 start price/概率/outcome/state 不误删，以及 candidate 元数据与两份 legs 视图同步
- ✅ `test_action_place_bets.py` +2:提交 intent 优先读本树 `selected_candidate["intent"]`；
  无标记时回退 Action 配置值
- ✅ `test_evaluator.py`(#301):arb/comp 两条 Action 链分别生成 plan；两者都有 plan 时只分发补偿计划且补偿不继承套利 spread；补偿无 plan 时回退套利计划

**OE inplay 写入**:
- ✅ `tests/arbitrage/adapters/orbitexch/test_data_client_inplay_writeback.py`(4):present True/False 写 info / cache 缺 instrument 不 raise / info=None 不 raise

## Slice 10e(#61/#357/#358):binary-market OBD 订阅 + OBD-driven 重评

`StrategyEvaluator` 收 `MatchedPair` → `_ensure_obd_subscribed`:把 `tradable_instrument_ids`
按 `(venue,binary_market_id)` 分组，并订阅 `MarketOrderBookDeltas`。PM CLOB / OE/SE WS
把真实赔率以 source frame 流进 DataEngine；DataEngine 先写完该帧全部 OrderBook，
再逐二元 market 发布。Strategy 先更新 PairPriceStore，再按 pair 去重评估。
- 概率校验已建立 managed books 时，Strategy 只注册自己的 handler，不重建 DataEngine OrderBook；
  Matching 在同步 publish 全组后才统一退订，完整交接契约见 matching architecture §4.2.1。
- ✅ `test_evaluator.py` `test_matched_pair_subscribes_obd_deduped`:MatchedPair → 各 venue market 以
  `managed=False` 订 market OBD，同 pair 再来去重。
- ✅ `test_evaluator.py` `test_matched_pair_without_managed_books_creates_strategy_books`:关闭概率校验时
  事件不携带 managed feed，Strategy 使用 `managed=True` 建 book。
- ✅ `test_evaluator.py` +1 `test_matched_pair_obd_subscription_uses_tradable_ids_not_anchor_ids`:PMSPORTS anchor id 不触发 OBD 订阅。
- ✅ 旧 PM/OE projection 字段已从 `MatchedPair` schema 删除;Strategy 当前只消费 `tradable_instrument_ids`,不再有 projection fallback 分支需要覆盖。

**OBD 触发(2026-07-30 #297):所有 tradable venue 均可驱动评估**(设计见 strategy architecture §2 要点)。PM/OE/SE 的订阅与 book 更新路径不变，OBD 到达后统一按 instrument 路由到 pair。
- ✅ `test_evaluator.py` `test_obd_from_decimal_venue_triggers_eval`:OE/SE(decimal)的 OBD → 评估 fire 1 次。
- ✅ `test_evaluator.py` `test_obd_from_probability_venue_triggers_eval`:PM(probability)的 OBD → 评估 fire 1 次。

**PMSPORTS event anchor 部分落地(#127/#129)**:当 MatchedPair 包含 `.PMSPORTS` anchor ids 时,
`_ensure_obd_subscribed` 已只消费 `tradable_instrument_ids`,跳过 `.PMSPORTS`。Strategy live
state 读取经 `PairRegistry.instrument_ids_for_pair()` 默认只取可交易腿。
`PlaceBetsAction` 已有 fail-closed 兜底:若上游误传 `tradable=false` / `anchor=true` leg,不提交任何 spec。仍需端到端 smoke 验证 `.PMSPORTS` 不进入正常 `ctx.scratch["legs"]`。详细设计见
`docs/arbitrage/architectures/_cross-cutting/sports-event-anchor.md`。

- ✅ `test_matched_pair_obd_subscription_uses_tradable_ids_not_anchor_ids`:anchor id 不进入 market OBD 成员集。
- ✅ `PairRegistry.instrument_ids_for_pair()` 的既有测试保证默认只返回 tradable ids。
- ✅ `test_action_aborts_when_leg_is_non_tradable_anchor`:若上游误传 `tradable=false` / `anchor=true` leg,action 不提交。
- **历史 live smoke15(#61)**:per-iid 旧通路曾验证 PM/OE 均有 OBD；#357 market 通路尚未 live 验证。

## Slice 10e 观测增强(2026-06-07):`log_evaluations` 评估锚点

`StrategyEvaluatorConfig.log_evaluations=True` 时,`StrategyEvaluator` 对 schedule / skip /
result / fire 分支输出 INFO 级低噪声日志,用于 skip=true NT-node smoke 判断 OBD 是否真的触发 strategy evaluate。
默认值仍为 `False`,不改变生产运行行为。

- ✅ `test_evaluator.py` +2:启用 `log_evaluations` 后评估/选择语义不变;无策略 /
  execution_active skip 路径保持 no-op。
- ✅ `test_scheduled_log_includes_pair_top_of_book_values`:scheduled 日志按 instrument id 稳定排序，携带
  该 pair 全部 tradable legs 的 `venue/outcome/best_bid/best_ask`；断言 OBD 触发源与盘口值位于
  同一条日志。这里只记录 top-of-book，不打印整本深度。
- **strategy-evaluation-result-log**：启用 `log_evaluations`，分别输入无计划、提交计划和撤单计划的评估帧。验收为每轮只有一条 `Strategy evaluate result`，原有命中及 Action 字段仍可解析，`plan` 和 `source` 与最终计划一致。评估前跳过仍单独记录原因。
- **strategy-trend-replay**：开启评估日志，输入一帧能更新趋势基准但被 `pair_in_flight` 跳过的盘口，再输入一帧正常评估的盘口。验收为前一帧保留基准更新日志，后一帧的结果包含实读趋势输入。用历史跳帧开关回放时，前一帧仍推进盘口、价格状态和模拟撮合，仅后一帧执行策略树。另覆盖未触发评估的基准更新及没有新格式记录的旧日志。
- ✅ `test_evaluator.py::test_running_loop_task_dispatch_uses_current_loop`:已注册 NT executor 且回调处于同一
  running loop 内时,`StrategyEvaluator` 必须把 evaluate/action task 派发到 `register_executor` 注入的 loop;
  注入 fake loop 只作为未注册 executor 的单测 fallback。验收:触发 `MatchedPair` 后 fake loop 无挂起 task,
  action 在注册 loop 执行 1 次。
- ✅ `test_evaluator.py::test_registered_executor_loop_used_without_running_loop`:NT msgbus 同步回调无 running loop
  时,`StrategyEvaluator` 必须通过注册 loop 的 `call_soon_threadsafe` 投递 task,不能落到 launcher/deps fake
  loop。验收:触发 `MatchedPair` 后 fake loop 无挂起 task,action 在注册 loop 执行 1 次。

## Slice 10d(2026-05-31 #52):msgbus 直订替代 subscribe_data

`StrategyEvaluator.on_start` 改用 `self._msgbus.subscribe(topic=f"data.{MatchedPair.__name__}", handler=self.on_data)` 替代 `subscribe_data(DataType(MatchedPair))`。**原因**:NT `subscribe_data` 强制走 SubscribeData cmd 路由经 DataEngine,需 client_id/instrument_id;MatchedPair 是组件间事件，无 venue/instrument 归属。同时**MVP 不预订 OrderBookDeltas**(原 `subscribe_data(DataType(OrderBookDeltas))` 同样需要 instrument_id),需 OBD-driven 重评时 MatchedPair fire 后 per-iid 调 `subscribe_order_book_deltas(iid)`。**slice 10d live smoke 验:strategy 端 0 ERROR**。

## Slice 10a 落地(2026-05-31 #50):`EvalContext.submitter` + 真出单链路

- ✅ `test_submitter.py`(6):`make_submitter` 经 NT `OrderFactory` 构 LimitOrder 并委托
  `Strategy.submit_order` / SELL 侧 / cache.instrument None → skip 不 raise / 策略 spec 的字符串
  `instrument_id` 在 submitter 边界转 NT `InstrumentId` / `spec["intent"]` 与 opportunity metadata 写入 tags；
  PM 两侧都按 `order_size_increment` 保留两位：SELL 向下取整，BUY 正常四舍五入；OE/SE 不取整。
- ✅ `test_action_place_bets.py`:Action 只生成 execution plan，不直接调用 submitter/canceler；统一 dispatcher 并发提交 specs。另覆盖 leg qty、price/qty override、spread、intent 与 log-only fallback
- ✅ `test_evaluator.py`:evaluator 构造 ctx 时注入 callable submitter；
  `test_submitter_uses_native_strategy_submit_order_path` 锁定原生路径先把 Order 写入 NT Cache，再向
  `RiskEngine.execute` 路由 `SubmitOrder`，且 strategy ID 为 `ARB-EVAL-001`。
- ✅ **#105(2026-06-13)多腿并发提交**:并发 `gather` 已迁到统一
  `dispatch_execution_plan`；同页操作仍由 OE/SE ExecClient 页锁串行兜底，跨 venue 腿并发。
- ✅ NT-node skip smoke(2026-06-08):临时强制 `mean_rebate.min_rate=-10.0` 后,真实 PM/OE 盘口触发 `PlaceBetsAction` → `ExecClient-ORBITEXCH: Submit LimitOrder(...)` → SkipExecution mock fill → portfolio position 更新。该 smoke 只验证安全 submit/mock-fill 链路;`skip_execution=true` 会立即全成,不会留下 open order,因此不验证真实撤单。
- ⚠️ 同次 smoke 暴露 OBD 高频下同一机会会重复 fire/重复 mock submit;需后续以 strategy 执行保护/节流单独处理,不混入 recovery 状态机。

## Opportunity barrier strategy 用例(已落地代码,待 live 验证,2026-06-14)

对应设计:`architectures/_cross-cutting/synchronization.md §8.4bis` + strategy §3.9。

### strategy-4.23: submitter 入口走 RiskEngine
- 前置:已注册 `StrategyEvaluator`;cache 有 instrument;注册测试 RiskEngine endpoint。
- 输入: 调 `submit(spec)`。
- 步骤:检查 NT Cache 与捕获的 `SubmitOrder`。
- 期望:订单先写入 Cache，再由 NT `Strategy.submit_order` 路由 `RiskEngine.execute`，不是直接进 ExecEngine。
- 期望:新订单仍为 `INITIALIZED`，不出现在 `cache.orders_open(instrument_id)`，不污染 barrier baseline。
- 验收: Strategy 下单路径不绕过 `ArbitrageLiveRiskEngine`。
- 状态:✅ `test_evaluator.py::test_submitter_uses_native_strategy_submit_order_path`

### strategy-4.24: 同一次 PlaceBetsAction 给所有真实腿写同一 opportunity metadata
- 前置: `ctx.pair_id="P1"`,scratch 中有 PM/OE 两条真实 legs,submitter 记录 spec。
- 输入: 执行 `PlaceBetsAction.execute(ctx)`。
- 步骤: 检查两次 submit spec。
- 期望: 两条 spec 拥有相同 `opportunity_id` / `pair_id=P1`;各自 `leg_key` 不同;`expected_legs` 包含两条真实腿且包含自己。
- 期望:两条 spec 同时携带本轮相同的 `positions_digest`（#317:open_orders_digest 已删）。
- 验收: 不发送 0 qty 空单;没有真实下单的 outcome 不进入 `expected_legs`。
- 状态:✅ `test_action_place_bets.py::test_action_calls_submitter_when_present`

### strategy-4.25: submitter 将 opportunity metadata 写入 Order.tags
- 前置: spec 带 `opportunity_id/pair_id/leg_key/expected_legs/intent`。
- 输入: 调 `submit(spec)`。
- 步骤: 捕获生成的 `SubmitOrder.order.tags`。
- 期望: tags 包含 `arb:opportunity_id` / `arb:pair_id` / `arb:leg_key` / `arb:expected_legs` / `arb:intent`。
- 验收: Risk deny 时只拿到 order 也能发布结构化 opportunity deny 消息。
- 状态:✅ `test_submitter.py::test_submit_writes_opportunity_metadata_tags`

### strategy-4.31: PlaceBetsAction 可禁用 ACK 后的 timeout tracking
- 前置:`PlaceBetsAction(enable_timeout=false)` 生成多腿 submit spec。
- 期望:每条真实腿都携带 `enable_timeout=false`；缺省 Action 不增加该 spec/tag 字段；
  非 boolean 配置 fail-fast。
- 期望:submitter 将假值编码为 `arb:enable_timeout=false`，metadata 解码后保持假值。
- 期望:该字段只属于 submit metadata；cancel plan/metadata 不携带也不读取它。执行语义见 execution README
  `execution-4.2.5`。
- 验收:✅ `test_action_place_bets.py::test_action_disabled_timeout_is_written_to_every_submit_spec` /
  `test_action_rejects_non_boolean_enable_timeout`，
  `test_submitter.py::test_submit_writes_opportunity_metadata_tags`，
  `tests/arbitrage/common/test_opportunity.py::test_opportunity_meta_round_trips_enable_timeout`。

**Slice 9.5 in-process e2e smoke**(`test_mean_rebate_e2e.py`):
- ✅ 完整 e2e:JSON config → JSON loader → Strategy(Check/Action registry)→ `evaluate_tree` 命中(rate=0.25,3-way 套利) → `PlaceBetsAction.execute` log 3 leg(`would submit: ... qty=5.6250 price=4.0` × 3)

### strategy-4.place-bets.net 对向仓位拆单

- 前置与输入：准备概率市场 BUY 输入腿和对向 LONG 仓位，分别覆盖全量转换、部分转换和无对向仓位。
- 步骤：分别用 `net=true` 和缺省参数生成执行计划。
- 验收：`net=true` 时，输入 `BUY YES 5` 且持有 `NO 5`，生成 `SELL NO 5` 和 `BUY YES 5`。对向仓位不足时按可下单数量减仓，BUY 仍为 5。无可减仓数量时仅生成原 BUY。缺省时对向 SELL 仍抵扣原 BUY 份数。

### strategy-4.29:PlaceBetsAction spread 限价偏移
- **.1**:`spread=0.02` 时最终订单先转成 YES 隐含概率，BUY 概率减 0.02、SELL 概率加
  0.02；`spread=-0.02` 时反向偏移，BUY 概率加 0.02、SELL 概率减 0.02。随后反算为 venue
  价格；PM 价格因此直接加减，OE/SE decimal 赔率按倒数关系变化，qty 不变
- **.2**:PM 越界价格裁剪到 `[tick, 1-tick]`；decimal 越界裁剪到 `[1.01, 1000]`
- **.3**:`spread` 必须为有限值且位于 `(-1,1)`；`<=-1`、`>=1`、NaN、Infinity 配置 fail-fast
- **.4**:PM 互斥库存拆为 SELL+BUY 后再应用 spread，两条子单 qty 保持原 sizing 结果
- **.5**:per-venue `venue_required_balance` 使用 spread 后的最终价格
- **.6**:Action 保留 spread 反算后的计划价格，不重复执行 OE/SE 分段赔率量化；合法档位只由
  Execution adapter 在最终 `placeBets` payload 边界保证
- **.7**:`limit=true` 与 `spread>0` 同时配置时，先按当前计划价与 live 同侧盘口完成 limit
  定价，再对最终 draft 应用 spread

- ✅ 阈值 smoke:rate=0.20 但 min_rate=0.30 → 不命中
- ✅ recovery config smoke:`compensation_tree` 引用 `mean_rebate_recovery` + `place_bets(intent="recovery")` 可经 JSON loader 构建
- ✅ one-side recovery config smoke:launcher 注册 `one_side_recovery`，参数 `min_rate/min_repaired_rebate/force/less/current_position` 可经 registry 构建；传入已删除的 `venue_select` 或旧名 `min_rebate` 会 fail-fast 为配置错误
- ✅ `arb_config.example.json`: `mean_rebate` 默认包含 `compensation_tree` recovery 链
- **不依赖** PM enricher / NT TradingNode / Cache — 验证 framework + JSON 配置 + 3 个用户域 Check/Action 实际打通

### strategy-4.32: PlaceBetsAction 订单级市价意图
- 前置:`PlaceBetsAction(market=true)` 生成多腿 submit spec。
- 期望:每条真实腿都携带 `market=true`，submitter 编码为 `arb:market=true`；Action 保留原
  price/qty，不读取盘口深度、不执行 venue-specific 改价。缺失或 `false` 均按限价提交；
  非 boolean 配置 fail-fast。
- 验收:✅ `test_action_place_bets.py::test_action_market_is_written_to_every_submit_spec` /
  `test_action_rejects_non_boolean_market`，`test_submitter.py::test_submit_writes_opportunity_metadata_tags`，
  `test_mean_rebate_e2e.py::test_place_bets_market_param_loads_from_strategy_json`，
  `tests/arbitrage/common/test_opportunity.py::test_opportunity_meta_round_trips_market`。

### strategy-4.33: PlaceBetsAction 按当前价与盘口同侧价择优挂限价
- 前置:`PlaceBetsAction(limit=true)` 消费已选 legs，Cache OrderBook 使用统一概率空间。
- 输入/ 期望:
  - 普通 BUY 取 `min(当前价, best bid)`，SELL 取 `max(当前价, best ask)`；覆盖当前价与盘口价
    各自更保守的四个方向边界。
  - decimal venue 按 instrument `quote_claim` 把盘口概率反算为原生 odds；未显式给 qty
    时，以该最终限价计算 share 对应数量。
  - PM 互斥库存先用互补参考价与 best bid 判断是否拆单；拆出的 SELL 子单再用
    自身 instrument best ask，BUY 余量单用 target instrument best bid，因此不承诺即时成交。
  - PM 互补 BUY 转为库存 SELL 后，SELL 的 `role/leg_key/expected_legs` 使用实际被卖 instrument
    的 `claim/selection_role`；BUY 余量仍保留原候选 role，避免日志把“卖 NO”误标为“卖 YES”。
  - `limit` 缺失/`false` 保持原计划价；`true` 时先完成盘口择优，随后仍应用配置的 `spread`；
    `price_overrides` 作为当前价参与择优。
  - 缺所需一侧盘口、缺 instrument 或价格非法时，整次 opportunity fail-closed；非 boolean
    配置 fail-fast。
- 验收:✅ `test_action_place_bets.py::test_limit_absent_or_false_keeps_existing_price` /
  `test_limit_true_applies_spread_after_conservative_book_price` /
  `test_limit_true_converts_probability_book_price_for_decimal_venue` /
  `test_limit_true_reprices_inventory_split_orders_from_each_book_side` /
  `test_probability_buy_splits_into_opposite_sell_and_remainder_buy` /
  `test_probability_inventory_sell_uses_actual_opposite_claim_in_metadata` /
  `test_probability_inventory_sell_splits_by_native_position_id` /
  `test_limit_true_aborts_when_required_book_side_is_missing` /
  `test_action_rejects_non_boolean_limit`；✅
  `test_mean_rebate_e2e.py::test_place_bets_limit_param_loads_from_strategy_json`。

### strategy-4.34: PlaceBetsAction 可选 post-only

- 前置：配置 `PlaceBetsAction(post_only=true)`，或省略/显式设为 `false`。
- 期望：`true` 时每条 submit spec 携带 `post_only=true`，submitter 构造 NT
  `LimitOrder.is_post_only=True`；缺失或 `false` 均为非 maker-only 限价单，TIF 由独立参数决定。该参数不改计划价与数量，
  不替代 `limit` 盘口定价；非 boolean 配置 fail-fast。
- 验收：✅ `test_action_place_bets.py::test_action_writes_optional_post_only_to_every_submit_spec` /
  `test_action_rejects_non_boolean_post_only`；✅
  `test_submitter.py::test_submit_sets_nt_post_only_from_spec`；✅
  `test_mean_rebate_e2e.py::test_place_bets_post_only_param_loads_from_strategy_json`。

### strategy-4.35: PlaceBetsAction 可选 IOC 限价单

- 前置：配置 `PlaceBetsAction(time_in_force="IOC", post_only=false)`；订单具有策略计算出的限价。
- 期望：submit spec 携带规范化后的 `IOC`，submitter 构造 NT IOC `LimitOrder`；PM adapter 将其
  映射为 CLOB `FAK`，立即成交限价范围内可用数量并取消余量。参数缺失时保持 GTC；仅接受
  `GTC/IOC`，且 `IOC + post_only=true` fail-fast。
- 验收：✅ `test_action_place_bets.py::test_action_writes_optional_time_in_force_to_every_submit_spec` /
  `test_action_rejects_unsupported_time_in_force` / `test_action_rejects_ioc_post_only_combination`；✅
  `test_submitter.py::test_submit_sets_nt_ioc_from_spec`；✅
  `test_mean_rebate_e2e.py::test_place_bets_time_in_force_param_loads_from_strategy_json`。

## pre_rebate 策略(#326/#341,已落地 · 离线已验证 · live-unvalidated)

设计见 strategy §3.10。

### strategy-4.pre_rebate.1: in_game / pre_game StateQuery 判态
- phase `IN_PLAY` → `in_game` True，`pre_game` False。
- phase `PRE` → `pre_game` True，`in_game` False，即使已到 OE 计划开赛时间。
- phase 缺失或为 `POST` → 两个 query 都是 False，即使已到 OE 计划开赛时间。
- `start_game` 与 `place_bets` 自动 origin 使用同一判据。

### strategy-4.pre_rebate.2: pre_move 追腿能力（当前配置未接入）
- #437 后 `pre_move` 组件仍保留，但 `arb_config.json` 不再引用(非低级别 `pre_game` 套利留空,
  低级别 `pre_game` 改用 `pre_game_order`)；以下仅验证未删除的组件能力。
- 极值 `{up:{yes:0.5,no:0.5}, down:{yes:0.5,no:0.5}}`、现价 `{yes:0.42,no:0.58}`、`move_threshold=0.1` → yes 从高点相对下跌 `(0.5-0.42)/0.5=16%` → PM `BUY yes`；该例同时证明阈值不是绝对概率差 0.1。
- 极值低点 `{yes:0.4,no:0.6}`、现价 `{yes:0.46,no:0.54}`、`move_threshold=0.1` → yes 相对上涨 `(0.46-0.4)/0.4=15%`，概率下行方是 no → PM `BUY no`。
- 同一轮多个信号达阈时取相对变化比例最大者；等于阈值命中。
- `up_price/down_price` 空、PM 盘口缺腿/键不匹配、或当前概率和不在 `[0.98,1.02]` → False；`0.98/1.02` 边界命中，旧窗口内的 `0.97/1.03` 不命中。
- OBD 极值采集仅接受完整 PM 向量且概率和在 `[0.98,1.02]`；新高/新低分别更新 `up_price/down_price`，脏向量不改极值。

### strategy-4.pre_rebate.3: 低级别赛前低 ask 偏移挂单与分类撤单
- 低级别赛事、`pre_game` 为真且 `pre_game_order` 命中 → arb 树出 submit plan；
  `UNKNOWN/IN_PLAY/POST` 均不进入该分支。
- `pre_game_order + pre_game` 补偿分支由
  `exposure_source(source=pre_game_order,position_order=false)` 直接选择普通订单，再执行
  `pre_game_reverse`；针对已有仓位的订单不会进入该反转 Check。
- `pre_game_reverse` 缺 condition 输出 fail-closed，只检查候选普通订单；混合窗口中不会读取或撤销
  position order。
- 非低级别赛事:套利树赛前无子条件(留空),不产生赛前挂单。

### strategy-4.pre_rebate.4: 赛前按率补 vs 开赛强补
- 赛前失衡持仓,`mean_rebate_recovery(min_repaired_rebate)`:补后率 ≥ 阈 → B2 支命中补救;补后率 < 阈 → 不补。
- 赛中同一失衡持仓,`force=true` → **无条件**补到 `target_share`,不看当前/补后率。判别性:同一仓位赛前前置门判"已达标不补",赛中 force 仍补。
- 缺口补平后 force 支不再命中(自终止)。
- **`pnl=false` 排除 realized(#327,防即买即卖)**:同一失衡持仓 + banked 正 realizedPNL(经 `RealizedPnlLedger`/Portfolio)→ `pnl=true`(默认)时补后率被 banked 抬过阈值 → recovery 触发;`pnl=false` 时补后率只按当轮开仓投影 → 低于阈值 → 不触发。判别性证明 realized 已被排除。`target_share`/denom 两种 pnl 下相同。
- `outcome_exposures(pair_id, include_realized_pnl=False)` 返回不含 realized 的开仓投影;`True`(默认)与 Risk profit gates 口径一致(`test_portfolio` 补该 kwarg 用例)。

### strategy-4.pre_rebate.5: 链路与树间取舍
- 两条链均 `[place_bets]`,place_bets 直接消费 `legs`(无 candi_select 也能出 plan)。
- 赛前 B1(arb)与 B2(comp)同轮命中 → comp_plan 优先(先补救)。
- 低于最小下注额的腿 → 由 Risk 兜底拒(无 candi_select 早筛)。

### strategy-4.pre_rebate.6: 赛中 one-side 顺势非落后腿（#370/#375）
- 明确 `IN_PLAY`、跨 venue one-side 机会命中，`one_side=false` 使 yes/no 两腿都先规划为
  `arbitrage.share`；`PRE/UNKNOWN/POST` 均不进入本分支。
- `venue_replace -> share_limit -> trend_gate(up=true) -> score_selection(standing="win|draw") -> current_set_game_selection(standing="win") -> candi_select`：
  三个语义门先逐 candidate 取“趋势 up、比赛级非落后且当前盘局分领先”的腿交集并删除空 candidate，`candi_select`
  再只对幸存腿做最小下注门控与候选选择。验收需证明被趋势或比分删除的低额腿不会误杀同
  candidate 中的合格腿，以及单腿 candidate 可被 `candi_select` 接受。
- 比分平局时双方均属非落后，仍由 trend_gate 选出 up 腿；比分/映射未知、趋势基准缺失，或
  抢七 `6-6` 且默认不比较抢七小分时 fail-closed。
- 同轮补偿树与赛中套利树都命中时，仍由既有 `comp_plan > arb_plan` 规则优先执行补偿。
- **验收**：`arb_config.json` 可经 builtin registry 完整装配；action 单体交集分别由
  `test_action_trend_gate.py` 与 `test_action_score_selection.py` 覆盖，树间优先级沿用
  `test_evaluator.py`。

### strategy-4.pre_rebate.6b: WTA 赛事门与最大 start price 得分腿（2026-10-28）

- `competition(is=["wta"])` 同时读取 pair 中 PM instrument 的 Gamma 原始
  `info["competition_raw"]` 与 OE 原始 `competition_name`；任一来源与数组任一项
  **大小写敏感、完整相等**即命中，两 venue 无优先级。归并后的 `info["competition"]`
  不参与判断；旧 `include`、非数组、空数组或空元素均 fail-fast。该 query 位于套利树最外层，
  因此同时约束赛前与赛中套利；补偿树不受它限制。
- score 事件已有同盘通过 observation，当前比分平局且当前盘 away/no 的去重触发次数唯一最多，start price
  `{yes:0.40,no:0.60}`：真实配置完整 action 链应生成唯一 `N.POLYMARKET` 计划；改为
  `{yes:0.60,no:0.40}` 时，`trigger_count` 虽留下 no 腿，`start_price_gate` 仍须清腿且不生成计划。
- start price 最大值并列时两 outcome 都属于最大集合；`start_price_gate.value` 缺失时保持原最大值规则，
  显式配置后逐 outcome 比较其自身 start price，`>= value`（含等号）即通过，不再要求全 pair 最大；
  非法非有限阈值 fail-fast，缺完整向量或存在 `NaN/±Inf` 时清除下单腿。
  `selected_candidate` 过滤后必须与 `scratch["legs"]` 同步。
- `min_price: true` 输入高低价候选或同价候选时，分别保留最低价及并列最低价；同时配置 `value` 时，
  最低价达到门槛才放行。验收见 `test_min_price_keeps_only_minimum_subject_to_threshold`。
- 验收：`test_query_competition.py`、`test_action_start_price_gate.py`、`test_action_trigger_count.py`，以及
  `scenarios/pre_rebate/test_pre_rebate_scenarios.py::test_wta_score_branch_keeps_most_triggered_outcome_with_max_start_price`。

### strategy-4.pre_rebate.7: 低级别 start_game 最低优先级领先重挂（#413/#420）
- #434 后这些组件能力仍保留，但当前 `arb_config.json` 的低级别顶层分支为空，不再接入本链。
- `start_game` 默认仍只在明确 IN_PLAY 且该 pair 无 SUBMITTED 历史时命中；配置
  `repeat_after_cancel=true` 后，只忽略未成交且终态为 CANCELED 的 `arb:intent=start_game`
  历史。open start_game、部分/全部成交、其它 intent 或其它终态均继续阻断。
- `lower_tier` 只读 OE 原始 `competition_name`，与 venue_replace 共用 Challenger/WTA/UTR/ITF
  口径；归并后的 `info["competition"]` 不参与，缺 OE/raw competition fail-closed。
- `start_price_below(price)` 要求完整 start，严格 `< price`，按唯一最低 outcome 生成一条 PM
  BUY；等号、最低价并列、缺 start/PM/share 均不命中。计划腿使用记录 start，不使用 live ask。
- 分支固定为 arbitrage `sub_conditions` 最后一项且只随既有 OBD 评估；前支 Check 命中不回落，
  phase 不新增评估，补偿计划仍按 `comp_plan > arb_plan` 胜出。
- 实际配置在 start_price 腿后增加 `score_selection(standing="win")`，仅比赛级领先时下单；
  `limit=false, spread=0`，不与当前 best bid 取低，直接挂 start_price。落后撤单后再次领先可重新挂。
- 验收：`test_query_start_game.py`、`test_check_lower_tier.py`、
  `test_check_start_price_below.py`、`test_action_score_selection.py` 及实际 `arb_config.json` 装配。

### strategy-4.pre_rebate.8: current_order_gate 按 start_game intent 忽略挂单（#418）
- `enable=true,ignore_start_price=true` 时，只忽略 `ts_submitted > 0` 且带
  `arb:intent=start_game` 的非终态订单；未 submitted 或其它 intent 活动单拦截。
- gate 使用 `cache.orders()` 而非 `orders_open()`：`INITIALIZED/SUBMITTED` 窗口同样受控；
  `DENIED/REJECTED/CANCELED/EXPIRED/FILLED` 历史订单不阻断。
- 不比较订单价与 `start_price-spread`，不根据 pair 历史 submitted 数量猜测来源；
  验证存在其它历史订单时 start_game 挂单仍放行，以及旧 boolean/`spread` 配置 fail-fast。
- 验收：`test_action_share_limit.py`。

### strategy-4.pre_rebate.10: 顶层赛事等级 condition 分流（#434）
- arbitrage/compensation 两棵树均先以 `lower_tier` 与 `NOT lower_tier` 两个互斥
  `self_hits` 分支分流；低级别分支承载当前 ask 偏移挂单及其补偿逻辑。
- 非低级别套利分支只保留原有 `in_game` 子树，赛前套利留空；补偿分支保留既有
  `in_game` 与 `pre_game` recovery。缺 OE 原始 competition 或无法确认低级别时进入该分支。
- StateQuery 与现有同名 Check 必须复用 Challenger/WTA/UTR/ITF 分类真理源，且可同时注册。
- 验收：`test_check_lower_tier.py` 覆盖两种 predicate 分类一致；
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖同名跨注册表装配；
  实际 `arb_config.json` 须通过 loader 与 strategy registry 完整装配。

### strategy-4.pre_rebate.11: 当前低 ask 偏移挂单与反转（#437）
- first_price `{yes:0.50,no:0.50}`，当前 PM ask `{yes:0.43,no:0.57}`、`offset=0.2`：
  选 yes；其当前 ask 小于等于 first_price，再按当前 `0.43×0.8=0.344` 下单。
- 比较使用偏移前的当前 ask。缺少完整 first_price 或目标 ask 高于其 first_price 均
  fail-closed；目标 ask 等于 first_price 时放行。因此 first_price `no=0.035` 时，当前 no ask
  短时升至 `0.50` 不得生成挂单。
- 缺任一 PM ask 或两边 ask 相等均 fail-closed；pair 有任意 open order 时由
  `share_limit.current_order_gate.enable=true` 拦截新单。
- 当前已提交的 `arb:origin=pre_game` 挂单经济方向为 yes，实时 ask 变成
  `{yes:0.55,no:0.45}` 时，补偿树生成整组定向 cancel plan；库存转换产生的多张 SELL 对手
  token 单须还原成原经济方向。两边相等或订单方向仍较低时不撤。
- 撤单后下一轮重新选届时 ask 较低方向，并按届时的 `ask×0.8` 挂单，不保存反转状态。
- `place_bets(limit=false)` 保持计划价，不设置 `post_only/time_in_force`，提交普通 GTC 限价单；
  `share_limit.current_order_gate.enable=true` 防止旧挂单未撤完时重复提交。
- 验收：`test_check_pre_game_order.py`；实际 `arb_config.json` 经 builtin registry 完整装配。

### strategy-4.pre_rebate.12: 低级别开赛后统一撤赛前挂单
- 仅 `lower_tier` 的 `pre_game_order` 来源分支运行;本 pair 无 open `origin=pre_game` 挂单
  或挂单 origin 不是 pre_game → 不撤。
- 赛中以两个顺序叶运行 `exposure_source(position_order=true|false) → order_cancel`：两叶都按
  `source=pre_game_order` 筛来源；仓位目标单与普通单当前均配置 `ask/0.05/1`。普通单缺/坏下单比分
  按 0 局处理，当前比分累计局数达到 1 即撤；不再读取 start_price 或价格漂移。
- 混合窗口中仓位叶命中时先只撤该子集，普通单留待后续评估；仓位叶未满足撤单条件时会回滚筛选
  scratch，继续评估普通叶。缺筛选结果时统一撤单 Check fail-closed，不退化为撤全部订单。
- 验收：`test_query_exposure_source.py`、`test_check_order_cancel.py`;launcher
  `test_arb_node.py` 覆盖 query/check 注册装配。

### strategy-4.pre_rebate.13: 低级别 pre_game 成交仓分阶段平仓(B1P/B1M)
- `pre_game_position + pre_game` 不看比分：`exposure_source` 先输出 pre_game position-id 子集，
  `position_close` 固定输出该子集的真实 PM LONG
  仓的全量 SELL@bid，随后 `place_bets(limit=true,spread=0.03)` 转到 ask 后应用 spread；
  验收最终价格先按 SELL limit 取当前 ask 与计划价较高者，再按概率口径上移 `0.03`。
- `pre_game_position + in_game` 不再使用 `mean_rebate_recovery/min_repaired_rebate`；同一
  `position_close` 未配置 `min_tp_set/min_sl_set/set_exempt`，因此完全不读取盘数或 in_game 运行时覆盖。
- 同一仓位的两个子分支按 hit → default 排序：hit 先经
  `current_set_game_selection(win|draw)`，命中时把 SELL@bid 腿交给 `place_bets(limit=false)`；
  未命中才回落 default，以 `place_bets(limit=true,spread=0.14)` 挂 SELL ask+spread。
  生产异步求值必须验证 hit 已形成计划时 default 不再执行，落后时则可回落 default。
- 两类平仓单均透传 position_id，并在赛中自动写 `origin=in_game`。
- hit 平仓挂单的撤单分支必须以 `exposure_source(source=in_game_order,magic=in_game_close_pre_game_position_hit)`
  取交集；价格或局数漂移命中后只定向撤该类订单，不能按赛前仓位来源误写成 `pre_game_order`。
- 验收：`test_check_position_close.py` 覆盖无盘数门槛、运行时覆盖隔离、SELL 报价和下单；
  `set_exempt=N` 逐仓位读取 opening order 冻结的 `arb:origin/arb:order_score`，豁免明确在第 N 盘下单的赛中仓位；
  同 pair 其它盘仓位仍产腿；赛前订单以及 opening order/origin/下单比分缺失或非法时不豁免；
  场景测试覆盖 hit 优先及 default 回落；实际 `arb_config.json` 经 builtin registry 完整装配。

### strategy-4.pre_rebate.14: 补偿树订单/仓位来源分流（#438）
- 初始 pre_game/in_game 下单分别写 `arb:origin=pre_game/in_game`；`arb:intent` 继续表达
  `arbitrage/recovery`，不再使用 `intent=pre_game`。
- order source 与 position source 独立匹配；存在 open order 不再阻止 position source 命中。Query 按每张订单 origin 匹配
  `pre_game_order/in_game_order`，并可用 `position_order=true|false` 继续取交集，把目标
  client-order-id 写入 `cancel_candidates`。混合来源不会令两支都失配，缺 origin 的订单不进入子集。
- position source 无论是否同时存在 open order，均逐个 Position 用 `opening_order_id` 从 Cache 取 opening Order；同源 position-id
  写入 `position_candidates`，`position_close` 只消费该子集。opening Order/origin 缺失的仓位不会进入。
- Query/AND/OR/NOT 与整个 condition 节点具有 scratch 事务语义；筛选为空、后续子树全 miss 或未采用
  分支都会回滚候选集合，不污染后续兄弟分支。
- pre_game recovery 单保持 `intent=recovery` 并写 `origin=pre_game`，因此新开/重开的 Position
  仍可沿 opening order 稳定归入 pre_game 来源。
- 验收：`test_query_exposure_source.py`、`test_opportunity.py::test_opportunity_meta_round_trips_origin`、
  `test_submitter.py::test_submit_keeps_origin_separate_from_intent`，以及实际配置 registry 装配。

### strategy-4.pre_rebate.14b: magic 订单类型与同类活动单去重（#470）

- `magic_order_gate(magic=...)` 扫描 pair 全量订单历史；相同 `arb:magic` 的非终态订单（包括尚未
  submitted 的 `INITIALIZED`）存在时清空本分支 legs，使该叶不形成执行计划；不同 magic 与同 magic
  的终态订单不阻塞。
- 可选 `conflicts=[...]` 增加互斥 magic；主 `magic` 无需在列表中重复配置，始终自动加入冲突集合。
  任一附加 magic 的活动订单都拦截，但放行后的新订单仍只写主 `magic`。省略 `conflicts` 保持原逻辑；
  非列表、空字符串或非字符串成员均在配置构造时 fail-fast。
- 放行时 magic 经 scratch → `PlaceBetsAction` submit spec → submitter 固化为 `arb:magic`；不复用或
  改写 `arb:intent/arb:origin`。当前 pre_game position 平仓分支使用
  `magic=pre_game_close_pre_game_position`，避免重复生成同类型平仓单。
- `exposure_source(...,magic=...)` 仅对 order source 生效，与 source/position_order 取交集并只输出
  匹配订单 ID；position source 配 magic fail-fast。
- `exposure_source(...,is=[...])` 对 order/position source 都可用；先按当前 pair 的 PM
  `competition_raw` 或 OE `competition_name` 做大小写敏感、完整相等匹配，任一 venue 命中数组任一项
  才继续筛 exposure。省略 `is` 保持原行为；非数组、空数组、空元素或未知参数 fail-fast；赛事不匹配
  时不覆盖 scratch 中已有的候选集合。
- 验收：`test_action_magic_order_gate.py`、`test_query_exposure_source.py`、`test_action_place_bets.py`、
  `test_submitter.py`、`test_opportunity.py` 与 launcher registry 测试。

### strategy-4.pre_rebate.15: 低级别赛中 one-side 单路径（#439，后简化）
- `lower_tier → in_game` 现只保留一条 one-side 叶子(原 `consecutive_trigger_game_gap` fallback
  第二叶已删除)。叶省略 `self_hits`(空 AND=true),`checktion=one_side_rebate(min_rate=0.08,
  one_side=false)` 复用非低级别 B4 的完整 Action 链。
- 末端 `place_bets(origin="in_game", limit=true, spread=0.07)`:BUY 先取 `min(计划 ask, best_bid)`
  再按 `spread` 概率口径下移挂 maker,不设 TIF(GTC),非 IOC。one-side miss 即本轮不下单。
- 验收：`test_action_place_bets.py` 覆盖 `limit`+`spread` 定价;
  `test_action_current_set_game_selection.py` 覆盖 `max` 等号和超限;launcher
  registry 测试覆盖注册,实际 `arb_config.json` 通过 loader + strategy registry 装配。
  (`consecutive_trigger_game_gap` Check 及其测试已随分支删除;`pm_quote_legs` 仍保留可用。)

## Pair 动态趋势基准 #356

设计见 strategy §3.8.3。实现覆盖：`test_pair_prices.py`、`test_price_trend.py`、
`test_action_trend_gate.py`、`test_evaluator.py`。

### strategy-4.trend.1: trend_price 初始化、兼容与整组替换
- MatchedPair 初始化 `trend_price={}`；旧 Cache schema 缺字段按空字典读取。
- `update_trend` 只接受 outcome 集合完整的同刻向量，成功时整组替换；缺腿不产生混合时点基准。

### strategy-4.trend.2: 跨 venue 最优概率与严格采样区间
- 每个 outcome 从全部 tradable venue 取最低 best-ask 隐含概率；测试中 PM/OE 报价不同，断言存入真实跨 venue 最优值。
- 只有 `1 < Σbest_prob < 1.02` 才更新；和等于 1、等于 1.02 或高于 1.02 均保留旧值。
- 缺任一 outcome 或缺有效报价不更新。首个完整有效向量可直接初始化，不依赖上一帧。

### strategy-4.trend.3: 顶价变化与深度评估过滤
- `_top_ask_changed` 只保存每 instrument 的 `_last_best_ask`：首帧/同价深度帧返回 False，真实变价返回 True。
- 不计算或保存 momentum，也不向 EvalContext 暴露趋势状态。
- `evaluate_on_depth_change=false` 时首帧/纯深度帧不派发；`true` 时所有 OBD 均可派发。
- 热改开关收到非 boolean 时 fail-closed，原值不变。

### strategy-4.trend.4: trend_gate Action
- Action 从 live `PairPriceStore` 读取基准，从 live Cache 重算当前跨 venue 最优概率，不使用评估快照。
- 默认/`up=true` 保留 `current > baseline` 的 outcome；`up=false` 保留 `current < baseline` 的 outcome。
- 相等为 flat；`enable_flat` 缺失/`true` 时，某个 flat outcome 仅在其余所有 outcome 都是同一个
  非 flat 方向时推断为其反面。覆盖二元 flat/down → up/down，以及多 outcome 对手方向一致才推断、
  方向混合或仍含 flat 时不推断。
- `enable_flat=false` 时，完整趋势向量只要有任一 flat 就全删；非 boolean 构造即 `ValueError`。
- `complement` 缺失/`false` 时 outcome 独立比较；`complement=true` 时，在 flat 推断完成后，完整二元
  outcome 同为 up 或同为 down 均全删，其余情况再按 `up` 参数筛腿。
- 基准为空、当前向量不完整或 outcome 不匹配时 fail-closed 全删；无 candidate/legs 输入与撤单 candidate 保持 no-op。
- mean/recovery 只写 `scratch["legs"]`、没有 selected candidate 时，`trend_gate` 直接过滤并回写
  legs-only 输出，不要求为此插入 `candi_select`，也不构造伪 candidate。
- `candidates` 尚未选择时，逐 candidate 过滤腿并保留元数据；全空 candidate 淘汰，撤单 candidate
  原样保留。支持 `trend_gate -> candi_select`，并分别覆盖默认 up 与 `up=false`。
- `up/complement/enable_flat` 非 boolean 构造即 `ValueError`；旧 `trend/steps` 参数已删除。

## strategy-4.39：score_selection 比分方向过滤（#368）

- 已注册 OE 腿原始赛事名包含 `Next` 时（例如 `ATP nExTGen Finals`），给比分门输入 `4-0` 至 `4-3` 及 `3-3`（含括号小分）。
  验收比分筛选计入完整盘、盘间不把终局盘分当当前局分，显式关闭抢七比较时跳过 `3-3`。
  输入下一盘 `0-0` 验收发球方轮换，输入只有普通 `S2` 阶段的 `3-3` 验收抢七撤单及连续触发不记入抢七。
  OE 赛事名为常规 ATP 时，即使 PM 腿赛事名含 `Next Gen`，普通 `3-3` 也不进入抢七。
- 支持 `selected_candidate`、`candidates`、legs-only 三种输入；候选池输入逐 candidate 筛腿、
  淘汰空 candidate、保留元数据和撤单 candidate，不提前选择。
- PairRegistry 返回的字符串 instrument ID 必须先转换为 `InstrumentId` 再查询严格的 NT Cache；
  使用拒绝字符串参数的 Cache stub 验证真实边界，不允许宽松测试替身掩盖类型错误。
- `standing` 缺失时 Action 完全 no-op，不读取比分、不改 selected candidate；显式配置接受
  `win/draw/lose` 的单值或 `|` 组合（如 `win|draw`、`win|lose`、`win|draw|lose`），忽略大小写及
  分隔符两侧空白。
- 状态描述 instrument 对应参赛方：BUY/SELL 使用同一目标腿状态，不因订单方向反转；因此同一
  instrument 的 BUY 和 SELL 会同时被保留或删除。
- 平分时两方 BUY/SELL 都属于 `draw`；多盘比分按已完成盘胜数优先、当前盘次之，覆盖当前盘暂时
  落后但比赛级仍领先，以及抢七括号比分。
- 缺 game_id、Sports Store/比分、坏比分格式、未知订单 side 或无法确定 home/away 的腿
  fail-closed；3-way role pair 的 `claim=no` 不误映射成相反参赛方。
- 无 `selected_candidate/candidates/legs` 输入时 no-op；撤单 candidate 原样保留；`standing` 非字符串、
  含空段或未知值，以及 `tie_break` 非 boolean 时构造失败。
- `tie_break` 缺失/`true` 时忽略括号内抢七小分；`6-6(x-y)` 与裸 `6-6` 都只按常规局分
  `6-6` 判断为 draw。显式 `false` 保持既有语义：抢七阶段无法判定并 fail-closed。
- 覆盖忽略抢七小分、显式关闭后的 fail-closed、裸 `6-6` 和参数类型错误。
- **验收**：`test_action_score_selection.py`；launcher 注册由
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖。

## strategy-4.latest-score：最近得分方筛腿（#482）

- `latest_score` 是无参数 Action；读取 `SportsGameStateStore.score_history`，倒序比较相邻的不同
  比分快照，只保留最近一次可唯一归因的比分增量所属 instrument。BUY/SELL 不改变目标参赛方。
- 当前 `arb_config.json` 将其紧接在 `current_set_game_selection(standing=draw)` 后；因此该入场链
  在当前盘打平时只保留刚刚得分、将比分追平的一方，再进入 `venue_replace`。
- 常规局分增加与抢七括号小分增加均可识别；完成抢七时括号小分消失但常规局分增加，仍按常规局分
  判定。盘间新增 `0-0` 只是结构变化，不覆盖上一位真实得分方。
- 首帧没有前态、比分缺失/格式非法、双方同时增加、比分回退/修正，以及无法映射 home/away 时
  fail-closed。跳帧仅有一方增加时，最后得分方仍可唯一确定；双方都增加时不猜测。
- 沿用 `score_selection` 的 `selected_candidate`、候选池、legs-only、撤单候选与严格 Cache ID 边界。
- **验收**：`test_action_latest_score.py` 覆盖主/客常规局、抢七小分、抢七完成、盘间 `0-0`、
  首帧/双方跳分/回退/坏格式 fail-closed；`test_sports.py` 覆盖历史持久化、去重、兼容读取和回收；
  launcher 注册由 `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖。

## strategy-4.trigger-count：当前盘触发次数最多方向筛腿（#490）

- `trigger_count(history_key, when=None, equal_enable=false)` 只读连续触发 Store 与最新 Sports 比分；只统计当前盘
  `passed=true` observation，同一 outcome 在同一完整比分的重复 OBD 只计一次。省略 `when` 时统计
  当前盘全部历史；`when="current_draw"` 时从 `SportsGameStateStore.score_history` 的完整比分帧中找到
  当前盘最近一次常规局分平局（包括 `0-0`），以该帧时间为严格截止点，只统计更早的数据，
  平局时及之后的数据均略去；即使该平局比分没有触发记录，也不得退回触发历史中的更早平局。
  当前盘没有平局帧、完整比分历史或有效截止时间时 fail-closed。
- `equal_enable` 缺失/`false` 时仅唯一最高 outcome 的现有腿通过，并列 fail-closed；显式 `true` 时
  所有并列最高且最高次数大于 0 的 outcome 都通过，`0:0` 不命中。无通过记录、缺 Store/game/比分或坏比分
  均 fail-closed。没有上游腿时，Action 不读取历史腿，而是为每个命中 outcome 从当前 live Cache 选最低
  隐含概率报价腿，补当前 `share` 后生成当前腿；某个并列命中方向缺当前报价时只跳过该方向，不清空其他
  有报价的命中方向；share 缺失时 fail-closed。历史不被改变；已有腿时支持
  selected candidate、候选池、legs-only 与撤单候选。
- 当前 `arb_config.json` 已删除 score 叶中的 `latest_consecutive_trigger` 与 `latest_score`，由本 Action
  独立完成历史计数和当前报价产腿；它位于 action 链首位，确保后续 `set_selection(draw)` 与
  `current_set_game_selection(draw)` 能实际筛选已生成的腿，随后才进入 `start_price_gate`。
- **验收**：`test_action_trigger_count.py` 覆盖当前盘计数、同比分去重、跨盘/未通过排除、默认并列拦截、
  `equal_enable=true` 并列腿保留/当前报价产腿、单方向缺报价跳过与零计数保护，并覆盖多腿依次通过
  `set_exempt → set_selection → current_set_game_selection → start_price_gate → serve_gate` 的真实筛选链、
  `current_draw` 排除平局时及其后记录、最近平局没有触发记录仍以完整比分历史截止、无平局 fail-closed、
  默认全盘兼容、无上游腿时按当前报价产腿、selected
  candidate 同步、缺比分及非法参数；launcher 注册由
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖。

## strategy-4.set-exempt：指定当前盘拦截下单腿（#493）

- **前置/输入**：Sports state 提供当前 `period`，Action 配置正整数或非空正整数数组 `set`。输入可为
  selected candidate、候选池或裸 legs。
- **步骤/期望**：当前盘号命中 `set` 时清除普通下单腿；候选池中的撤单 candidate
  和独立撤单请求保留。盘号未知时也清除普通下单腿，已确认且未命中配置的盘放行。
- 当前 score 叶在 `trigger_count` 后配置 `set_exempt(set=3)`，因此第三盘会清除本轮刚生成的腿，
  不再进入后续比分、价格和下单 Action；第一、二盘行为不变。
- **验收**：`test_action_set_exempt.py` 覆盖整数和数组的 S/TB 命中、其它/未知盘、三种腿输入、撤单保留和参数校验；
  `test_in_game_set_three_is_blocked_by_set_exempt` 覆盖真实配置第三盘不形成执行计划；launcher 注册测试覆盖 JSON 装配。

## strategy-4.serve-gate：按首局发球方筛选当前发球/接发腿（#496）

- **前置/输入**：Sports 最新状态含经比分校验写入的 `first_serve=home|away` 和当前完整比分；
  pair 必须能把腿唯一映射为 home/away。
- **步骤/期望**：各盘局数总和为偶数时当前发球方等于 `first_serve`，奇数时为对手；
  `serve=true`（默认）只保留发球方，`serve=false` 只保留接发方。BUY/SELL 不改变目标参赛方。
- 当前盘 `6-6` 或存在抢七括号小分时，不把逐分发球方冒充整局发球方，fail-closed 清除普通
  下单腿。比分末段已完盘但赛事未 ended 时，直接按累计局数计算下一盘第一局发球方；赛事明确
  `ended=true`、缺 Store/game/first_serve/合法比分时清腿。撤单 candidate 原样保留。
- **验收**：`test_action_serve_gate.py` 覆盖首局、奇偶轮换、跨盘、抢七完成后的下一盘、
  `serve=false`、三种腿输入、撤单保留和所有未知证据边界；launcher 注册测试覆盖 JSON 装配。

## strategy-4.set-selection：已完成盘胜数筛选

- `set_selection` 是独立 Action；`standing` 接受与 `score_selection` 相同的
  `win/draw/lose` 单值或 `|` 组合，但只统计双方已完成盘胜数，当前未完成盘局分不参与。
- `6-4, 2-3` 判主方盘数领先、客方盘数落后；`6-4, 2-6, 5-0` 判双方盘数打平；首盘进行中
  尚无已完成盘时双方为 `draw`。最新一段已经完盘时立即计入，不等待下一盘 `0-0` 到达。
- 普通执行腿沿用目标 instrument 与 BUY/SELL 无关的筛选语义。`order_cancel` 已写
  `cancel_pair_orders` 时，逐个 `client_order_id` 回查 open Order 的 instrument，仅保留其参赛方
  standing 命中的撤单 ID；全部不命中、比分/订单映射证据缺失时删除撤单请求，本叶不形成计划。
- `current_set_exempt` 缺失/`false` 时完整保持上述行为；显式 `true` 时只对 SELL 平仓对象逐仓位
  豁免：本轮生成的平仓腿以 `position_id` 关联 Position，再读取 opening Order 冻结的
  `arb:origin/arb:order_score`。opening order 明确为赛中且开仓比分与当前比分仍在同一盘时，该腿
  不受 standing 限制；跨盘、赛前及任一证据缺失/非法均不豁免。定向撤单请求不使用本参数，仍
  完全沿用 standing 过滤。
- `different_set: true` 要求 SELL 腿关联的赛中开仓订单来自更早的盘。同盘、赛前或缺少
  开仓证据时筛掉该 SELL 腿。同时配置 `current_set_exempt` 时，跨盘要求优先。
  `different_set` 可单独使用，也可与 `standing` 叠加。BUY 腿和撤单只受已配置的 standing 筛选。
- 两项盘关系参数默认为 false，仅接受布尔值。省略 `standing` 且关闭 `different_set` 时
  跳过筛选。配置 standing 时，缺比分、格式非法、非末段未完成盘或目标参赛方无法映射时筛掉目标。
- **验收**：`test_action_set_selection.py` 覆盖已完成盘统计、忽略当前盘、盘间完成帧、无已完成盘、
  缺失/坏比分、撤单 ID 定向过滤、空结果删除撤单请求、同盘赛中仓位的平仓腿豁免、跨盘与
  缺证据不豁免、跨盘限制和 standing 叠加、默认兼容、缺参数 no-op 与非法参数。launcher 注册由
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖。

## strategy-4.current-set-game-selection：当前盘局分筛选

- `current_set_game_selection` 注册为 Action，沿用 `score_selection` 的 `win|draw|lose` 组合、
  BUY/SELL 无关的目标腿语义和 `selected_candidate`/候选池/legs-only 输入；参数缺失时 no-op。
- `tier_only` 缺失/`None`/`false` 时保持既有筛选；`true` 时复用 OE 原始赛事名的
  Challenger/WTA/UTR/ITF 低级别判定，只筛选确认命中的低级别比赛，非低级别或无法确认
  低级别的比赛直接放通；非法非 boolean 值构造失败。
- `6-4, 2-3` 只按当前盘 `2-3` 判断，主方 BUY 属于 lose、客方 BUY 属于 win；
  不让已完成盘 `6-4` 覆盖当前局数。
- `tie_break` 缺失/`true` 时忽略抢七小分，`6-6(3-4)` 与裸 `6-6` 均按 draw；显式
  `false` 时当前盘一到 `6-6`（含括号小分）即 fail-closed。比分缺失或坏格式同样 fail-closed。
- 当前盘为 `0-0`（包括后续盘刚开始）时尚无局分领先关系，不算 draw；即使配置
  `standing=draw` 或 `win|draw` 也 fail-closed，不产出执行腿。
- 数据源在盘间短暂只提供刚结束比分时（如 `6-7(1-7), 7-5`，下一盘 `0-0` 尚未到达），
  最新一段完整盘不作为当前盘；`6-4`、`7-5`、`7-6` 等均 fail-closed，避免在盘间窗口误平仓。
- `min/max` 均缺失时保持旧逻辑；正整数 `min` 要求当前盘绝对局差 `>= min`，`max` 要求
  `<= max`，边界均放通；两者并存时 `min>max` 构造失败。`standing=lose,min=2` 因而只保留当前盘
  至少落后两局的目标腿。
- 逐 candidate 筛腿、淘汰空 candidate，撤单候选保留；比分/映射无效时 fail-closed，
  非法 standing 或非 boolean `tie_break` 构造失败。
- **验收**：`test_action_current_set_game_selection.py` 与
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types`。

## strategy-4.same-set：仓位初始下单盘筛选

- `same_set(limit=true)` 只处理带 `position_id` 的仓位腿，逐腿沿
  `Position.opening_order_id → Cache.order → arb:order_score` 读取仓位初始订单的下单比分。
- 初始比分与当前 Sports 比分必须处于同一盘：比分段数量相同，且当前盘之前的完整盘比分全部一致；
  同盘内局数可继续推进。已经进入下一盘、position/opening order/任一比分缺失或格式非法均删除该腿。
- Action 一经配置，`limit` 缺失/`None` 即默认启用；显式 `false` no-op，非 boolean fail-fast。
  支持 selected candidate、候选池和 legs-only，撤单候选不受影响。
- 当前低级别 `in_game_position` 止损分支依次执行
  `magic_order_gate(in_game_close_in_game_position_sl) → current_set_game_selection(lose,min=2) →
  same_set → place_bets(limit=true)`。前置 TP sibling 若已形成最终计划，按树顺序
  不再执行该 SL sibling。
- **验收**：`test_action_same_set.py`、`test_action_current_set_game_selection.py` 与 launcher registry 测试。

## strategy-4.40：commission_gate 盘口概率和门控

- 支持互斥的两种配置：旧 `commission` 单阈值，或同时提供有限数
  `min_commission`/`max_commission` 的闭区间。commission 按同一 venue 的 `yes/no` 两个
  outcome 当前 best ask 隐含概率之和计算。`limit` 缺失或为 `False` 时只校验 PM。
  `limit=True` 时，PM、OE、SE 等该 pair 注册的交易 venue 须分别通过同一门槛。
- 单阈值口径下，实际 commission 严格小于阈值时保持输入不变，等于或大于阈值时拦截；
  闭区间口径下，等于上下边界均放通，低于下界或高于上界均拦截。任一受检 venue 缺 outcome
  或有效报价时 fail-closed；上下界缺一、倒置或与旧参数混用均在构造时失败。
- 支持 `selected_candidate`、`candidates`、legs-only 三种输入；阻断已选 candidate 时同步清空
  `selected_candidate["legs"]` 与 `scratch["legs"]`，候选池输入仅保留撤单 candidate。
- 纯撤单输入 no-op，避免行情 commission 门控妨碍风险收尾。
- 当前 `pre_rebate.in_game` 的 `place_bets(limit=false)` 前配置 `[0.98,1.02]` 闭区间门控；
  `limit=true` 的其它路径不受该配置影响。
- **验收**：`test_action_commission_gate.py`；launcher 注册由
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types` 覆盖。
- `limit=True` 验收：传入一张 PM 下单计划，模拟 PM、OE、SE 的盘口。三家均在闭区间内时放通，
  任一 venue 越界或缺报价时阻断。单阈值下 OE 等于阈值时只保留撤单候选。

## strategy-4.41：price_gate 计划腿概率门控

- `price` 必填且有限。逐腿优先读取标准化 `leg.prob`；缺失时按 venue odds model 将
  原生 `leg.price` 转为隐含概率（PM 原样，OE/SE decimal odds 做 claim-aware 换算）。默认拦截
  概率 `< price`；`below=true` 时拦截概率 `> price`；等于阈值放通。概率缺失、非法或不在
  `[0,1]` 时删除该腿。
- 支持裸 `legs`、`selected_candidate`、候选池三种输入；候选元数据与撤单 candidate
  保留，已选 candidate 的 legs 与 scratch legs 同步。
- `pre_rebate` 赛前套利支配置 `price=0.33`，置于 `share_limit` 与 `commission_gate` 之间，比较
  `pre_game_order(offset=0.2)` 已生成的 PM 挂单价格；因此价格 `<0.33` 被过滤，`0.33` 边界放通。
- **验收**：`test_action_price_gate.py` 覆盖 PM probability price、OE decimal yes/no 换算、
  `prob` 优先级、边界、双方向、非法概率和三类输入；
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types`
  覆盖注册；配置验收确认 `pre_game` 支链顺序为
  `share_limit -> price_gate(0.33) -> commission_gate -> place_bets`。

## strategy-4.42：venue_select 执行 venue 过滤

- `pm` 缺失或为 `true` 时只保留 PM 腿；显式为 `false` 时删除 PM 腿并保留其它 venue；
  参数非 boolean 时配置构建 fail-fast。
- 支持裸 `legs`、`selected_candidate`、候选池三种输入；候选元数据和撤单 candidate 保留，
  候选过滤为空时删除该 candidate，已选 candidate 与 scratch legs 同步。
- **验收**：`test_action_venue_select.py` 覆盖默认值、反向过滤、三种输入和参数校验；
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types`
  覆盖 launcher 注册。

## strategy-4.pre_rebate.16：低级别 in_game 订单撤单与仓位平仓补偿

- **订单分支**：补偿树先进入 `in_game`，再在其下以 `exposure_source=in_game_order` 的两个叶分别由
  `exposure_source(position_order=true|false)` 输出目标 client-order-id，再执行 `order_cancel`。构造同 pair 混合
  `origin=pre_game/in_game` 的挂单、下单比分 tag、当前比分与 PM 盘口。
  `mean_rebate` 对象用跨 venue 最优报价组合计算实时平均返水率。省略对象时沿用原撤单逻辑。以 PM/OE 的 YES/NO 共四条报价
  验证仅配 `min_rate`、仅配 `max_rate`、同时配置任一命中与等号不命中。只撤已选活动单，
  缺少可比报价时仍可由局数漂移撤单。
  BUY 使用配置的 `book_side`，SELL 使用另一侧。以订单所属腿在取价侧的有效报价计算漂移。
  混合 BUY/SELL 用例验证两个 `book_side` 配置下都只撤达到漂移阈值的订单。另一 outcome 缺报价
  或两腿概率和超出原 commission 区间时仍按该订单价差撤单；订单腿缺有效报价时只关闭价格信号。
  BUY 用盘口价减订单价，SELL 用订单价减盘口价。用 `SELL @ 0.38271605`、ask `0.40` 和
  阈值 `0.01` 验证 ask 上涨时保留订单。方向性价差或累计常规局数推进任一达到或超过阈值时
  只撤命中的订单，等于阈值即撤。跨盘累计普通局，括号内抢七小分不计；非 in_game 来源忽略，
  可选 `serve_plus` 只调整价格信号：逐张订单以其冻结的 `arb:order_score` 和赛事 `first_serve`
  还原下单时发球方；若为订单目标 outcome 的对手发球，有效阈值为
  `price_drift + serve_plus`，但只限于该订单已绑定仓位：赛中仓位要求订单下单盘号与仓位 opening
  order 的开仓盘号均可确认并且不同；`origin=pre_game` 的仓位没有所属盘，任何比分有效的赛中订单
  均视为跨盘。同盘订单仍使用 `price_drift`。不得使用当前比分替代下单比分；仓位关联缺失、赛中仓位
  开仓比分缺失、订单 PRE、抢七、first_serve/比分/outcome 任一不可确认时回退原阈值。参数缺失完整保持旧行为；显式配置时必须同时
  配置 `price_drift`，且自身有限非负、总阈值 `<1`。
  单个信号缺失时另一信号仍可触发，两者均缺失则 fail-closed。condition 输出 client-order-id
  子集，撤单 Check 只消费该子集；缺输入 fail-closed，混合窗口不会串用另一类订单的阈值。
  另构造 `intent=recovery + origin=in_game + position_id` 的平仓挂单与普通入场挂单：运行时
  TP/SL 分别使用 `min_tp_set` / `min_sl_set` 覆盖优先、配置值兜底，
  当前盘明确小于阈值时只撤平仓挂单；普通入场挂单不受该信号影响。缺 period 时盘数信号
  fail-closed，价格/局数信号仍可独立触发。未配置对应盘数参数时第三条完全关闭，即使运行时 Store
  已有覆盖值也不启用。
  `order_cancel(force=true)` 可不配置上述任一条件，直接撤销 `exposure_source` 选中的活动订单；
  它不读取盘口、commission、比分或盘数，候选为空/已终态仍 fail-closed，且不会扩大成撤整个 pair。
  `order_cancel(tie_break=true)` 同样可单独配置：当前盘比分到 `6-6`（含括号抢七小分）时立即撤销
  候选活动订单，不等待 PMS period 切换；`period=TB<N>` 也独立触发，并与价格、局数及盘数信号保持 OR。
- **仓位分支**：构造可由 `opening_order_id` 归为 `in_game_position` 的 PM LONG Position；
  `exposure_source` 写入目标 position-id，`position_close` 只能消费该子集。
  当前 `period=S<N>` 或抢七阶段 `period=TB<N>` 达该分支的 `min_tp_set` 或 `min_sl_set` 后输出带全量 qty/position_id 的 SELL@bid；
  `score_selection(win|draw)` 忽略订单 side，按 instrument 对应持仓方筛选打平/领先腿；`tie_break`
  默认启用时忽略抢七小分，故 `6-6(x-y)` 与裸 `6-6` 都按常规局分 draw；显式 `false` 保持
  抢七阶段 fail-closed。
  `place_bets(limit=false,intent=recovery,origin=in_game)` 必须保持价格并透传 position_id。
  低于盘数、持仓方落后、缺 period/outcome/position_id 或缺 ask 均不产出平仓计划。
- **动态盘数覆盖（#475/#478）**：运行时门槛保留互不影响的 `min_tp_set` 与 `min_sl_set`；当前只有
  SL 撤单分支由 `advance_min_sl_set` 写 `current_set+offset`（默认 1），TP 撤单分支不再推进门槛。
  `S<N>` / `TB<N>` 均以 N 为当前盘；其它盘号不可判定不写。订单身份由 magic 分支 `exposure_source` 保证,Action 不自判定。
  **时序为撤单决策时写(先写后撤)**,
  已移除 actor `OrderCanceled` 回调里的硬编码写入。两个 Action 验收见
  `test_action_advance_min_set.py`（current_set+offset、offset 可配、盘号未知不写、无 store 不抛、
  非法 offset、TP/SL 相互独立）。仓位 Check 只读取本分支对应覆盖，没有条目才使用配置默认值；比赛 ended /
  `PairEvicted` 清理条目。验证同盘被覆盖值拦截、下一盘放通及默认值兼容。
- **配置验收**：低级别补偿树以 `pre_game/in_game` 为阶段节点，阶段节点下再按精确
  `exposure_source` 分流；不得恢复为 exposure 外层再重复嵌套阶段与 exposure。`in_game_order` 与
  `in_game_position` 均受同一个 `in_game` 父节点约束；
  TP 平仓挂单撤单支使用 `order_cancel(game_drift=0) → set_selection(standing=lose) → place_bets`，
  只撤对应参赛方已赢盘数落后的 TP 挂单，不配置 `min_tp_set`、不执行 `advance_min_tp_set`；SL 撤单支
  仍使用 `min_sl_set=1` 并执行 `advance_min_sl_set`。TP 仓位分支对应 `min_tp_set=1`，SL 仓位分支
  对应 `min_sl_set=1`。
- **验收**：`test_query_exposure_source.py`、`test_check_order_cancel.py`（含 BUY/SELL 对应的取价侧、另一 outcome 缺报价或概率和越界、订单腿缺报价、对手发球阈值加成、己方发球不加成、证据不足回退、缺参兼容、非法参数、其它 OR 信号不受阻、`6-6`/`6-6(x-y)` 立即撤及 `TB<N>` 独立兜底）、`test_action_set_selection.py`、`test_check_position_close.py`、
  `test_pre_rebate_scenarios.py::test_lower_in_game_tp_order_cancel_filters_by_completed_set_standing`、
  `test_in_game_positions.py`、`test_evaluator.py` 的撤单写入/eviction 清理用例、
  `test_opportunity.py::test_order_score_reads_frozen_order_tag`，以及
  `test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types`。

- **非低级别配置验收**：in_game `place_bets` 不再配置 IOC；补偿树使用
  `in_game → exposure_source(source=in_game_order,position_order=false)` 选择赛中普通订单，
  `order_cancel` 配置 `ask/0.01/1`，只启用价格与累计局数两个撤单条件。

## 策略内组合场景

目录约定:`tests/arbitrage/strategy/scenarios/<strategy_name>/`。这里放“单个策略内部”的组合场景测试:
真实 Check/Action 可以串起来跑,但不启动 TradingNode,不进入 Risk/Execution/barrier,也不验证全链路真钱行为。

`scenarios/one_side_rebate/test_one_side_rebate_scenarios.py`:
- ✅ 已有仓位且 one_side 套利树与 mean_rebate_recovery 补偿树同轮命中时,补偿树优先触发；覆盖实盘数值 `NO 5.99@0.33 + YES ask 0.57142857`，补偿腿应为 `YES qty=5.99`。
- ✅ 已有仓位、某腿需要补偿且 one_side 套利未达阈值时,补偿树触发。
- ✅ 已有仓位时,one_side candidates 先经 `ShareLimitModification` 按剩余 share 缩放,再由 `CandiSelectAction` 选择缩放后最大 candidate。

## Slice 5 落地(2026-05-28 #44):Check/Action registry + JSON loader

`src/arbitrage/strategy/check_action_registry.py` + `src/arbitrage/strategy/json_loader.py`(框架层,具体 Check/Action 子类由用户后落)。

- ✅ `test_check_action_registry.py`:StateQuery/Check/Action 的 register + build、未知类型、参数错误和重复注册
- ✅ `test_json_loader.py`:StateQuery/AND/OR/NOT/嵌套、空 self_hits 默认真值、旧 signal 叶子拒绝；Condition/Strategy/Registry 装配与错误路径

## Debug 相关

**无 strategy 层 Debug 子类**(refactor.md #39 撤回 `DebugArbitrageStrategy` 整条)。
Strategy 的 debug 是**配置 vs 配置**(prod Strategy / dbg Strategy 同 scope,
`Check`/`Action` 用不同构造参数),不是**类 vs 类**。

其余 Debug 件(数据流 `Debug{PM,OE}DataClient` / Risk `DebugArbitrageLiveRiskEngine.skip_check_size` /
未来 `SkipExecution{PM,OE}ExecutionClient`)的测试在 `tests/arbitrage/debug/`,**不在本目录**。

---

## strategy-4.framework.x:Q21 新框架层用例(2026-05-24)

### strategy-4.framework.retired-position-mode.1：旧运行时状态类型不可装配(#412)

- 前置：launcher 注册当前内置 StateQuery / Check。
- 输入：state query `head`、state query `reverse`、check `reverse`。
- 步骤：分别经 registry builder 构造。
- 期望：三者均按未知类型 fail-fast；当前 `in_game/pre_game` 仍可正常构造。
- 验收：`test_arb_node.py::test_register_builtin_checks_and_actions_registers_current_types`。

新框架的纯逻辑件,可全单测。落地顺序见 `architectures/strategy/architecture.md §7`。

### strategy-4.framework.expr.{1-9}:BoolExpr (AND/OR/NOT) + StateQuery 求值
- **.1**:`StateQuery.matches(ctx)` 读取当前 `EvalContext`，同一 query 对不同上下文得到对应结果
- **.2**:`AndExpr(a, b)` 全 True 才 True;任一 False → False
- **.3**:`OrExpr(a, b)` 任一 True 即 True
- **.4**:`NotExpr(a)` 取反
- **.5**:嵌套 `AND(a, OR(b, NOT(c)))` 求值正确
- **.6**:空 AND=True，空 OR=False
- **.7**:StateQuery 可在命中时写 `ctx.scratch`；AND 后项失败时回滚前项输出
- **.8**:OR 每个候选分支从同一 scratch 快照开始，只提交首个成功分支输出
- **.9**:NOT 只反转结果，子查询写入永不提交

### strategy-4.framework.cond.{1-13}:Condition 树评估(EvalResult)
- **.1**:self_hits=False → `EvalResult(hit=False, action=None)`
- **.2**:self_hits=True、有 sub_conditions、第一个 sub 命中 → 返该 sub 的 EvalResult(后续不跑)
- **.3**:self_hits=True、有 sub_conditions、全没命中 → `EvalResult(hit=False)`
- **.4**:叶子节点(sub_conditions 空)、checktion AND 全过、actions 非空 → `EvalResult(hit=True, pending_actions=actions)`(不执行 action)
- **.5**:叶子、checktion 空 AND → 默认通过
- **.6**:叶子、actions 为空 → 仍 `hit=True`(`pending_actions=[]` 上层无事可 fire)
- **.7**:checktion OR 按配置顺序短路，只提交首个成功分支的 `scratch`
- **.8**:checktion AND 后项失败，回滚前项已写入的 `scratch`
- **.9**:checktion NOT 只反转结果，不提交子表达式的 `scratch`
- **.10**:父 condition 的 StateQuery 已写 scratch、但所有子 condition 均未命中时，父节点输出整体回滚；兄弟分支看不到污染
- **.11**:运行时 `evaluate_tree_to_plan` 中，第一个叶子 checktion 通过但 Action 链未形成
  `ExecutionPlan` → 回滚该叶 scratch 并继续第二个 sibling；第二叶生成 submit plan 后才返回 hit
- **.12**:叶子生成 cancel_pair plan → 视为最终命中并停止，后续 sibling 不执行
- **.13**:所有叶子的 Action 均未形成计划 → 返回 miss，并恢复进入该 condition 前的 scratch；
  专用跨轮 Store 写入仍遵循各 Action 自身契约，不承诺随 scratch 回滚

### strategy-4.framework.check-expr.{1-5}:CheckExpr JSON
- **.1**:单个 `{"type": ...}` 解析为 Check 叶子
- **.2**:`AND(Check, OR(Check, NOT(Check)))` 可递归解析并正确求值
- **.3**:缺失 / `null` / `{}` 解析为空 AND=True
- **.4**:旧数组格式 fail-fast，不保留第二套配置 schema
- **.5**:未知操作符、错误 value 类型或叶子未知字段抛 `StrategyConfigError`

### strategy-4.framework.reg.{1-4}:StrategyRegistry scope 优先级 + 挂载锁定
- **.1**:只挂 sport → 找该 sport 下任意 pair 都返该策略
- **.2**:挂 sport + comp → comp 内 pair 返 comp 策略;comp 外的 pair 返 sport 策略
- **.3**:挂 sport + comp + 具体 pair → 该 pair 返 pair 策略,**即使没命中也不下放**(Q21-a 挂载存在锁定)
- **.4**:都没挂 → 返 None

### strategy-4.framework.eval.{1-5}:StrategyEvaluator 评估器
- **.1**:`on_data` 收 `OrderBookDeltas` → 查 PairRegistry 拿 pair_id → 查 StrategyRegistry 拿 strategy → 触发 `_evaluate_strategy`
- **.2**:strategy 为 None(无挂载)→ no-op,无 fire
- **.3**:Q19:`_execution_active` True 时 evaluate 跳过(让路)
- **.4**:arb.hit=True + comp.hit=True 时两条 Action 链都在独立 scratch 内生成 plan；
  Evaluator 只分发 compensation plan
- **.4a**(`test_arb_and_comp_evaluation_scratch_is_isolated`):两树 scratch 不共享，禁止跨树
  candidate 注入；补偿计划不得继承套利参数
- **.5**:补偿树没有生成有效 plan 时，同轮可回退并分发套利 plan
- **.6**:同一树首叶 checktion 通过但 Action 无 plan 时，生产 evaluator 继续下一 sibling，
  并实际分发下一叶形成的 submit plan；证明新语义已接入运行路径而非仅存在辅助函数

### strategy-4.framework.order-terminal.{1-5}:订单成交终态触发树

- **.1**：strategy JSON 缺少 `order_filled_tree` 时字段为 `None`、回调 no-op；存在时按普通
  Condition 树完成解析。
- **.2**：`on_order_filled` 只在 Cache Order 已为 `FILLED` 时调度；部分成交不提前触发。
- **.3**：`on_order_canceled` / `on_order_expired` 仅在累计 `filled_qty > 0` 时调度同一棵树，
  零成交终态不触发。
- **.4**：同一 pair 生命周期内，同一订单终态只调度一次（ended 时回收去重集合）；终态树不受行情 `_pair_inflight` 与
  `is_pair_executing` 门控，并可从 EvalContext 读取 `event_name/trigger_event/trigger_order`。
- **.5**：终态树生成的 submit/cancel `ExecutionPlan` 必须经统一 dispatcher，继续进入原生
  Strategy、Risk、grouped barrier 与 ExecutionClient，不允许 Action 旁路执行。

**验收**：`test_json_loader.py::test_strategy_order_filled_tree_is_optional_and_parsed_when_present`；
`test_evaluator.py` 中 `test_order_filled_callback_only_dispatches_full_fill`、
`test_canceled_or_expired_dispatches_only_when_order_has_a_fill`、
`test_order_filled_tree_runs_directly_and_exposes_terminal_context`、
`test_order_filled_tree_plan_uses_unified_dispatch_exit`。

### strategy-4.framework.eval.{15-16}:per-pair 串行闸(§6.10 §7,#84)
- **.15**(`test_same_pair_concurrent_eval_fires_once`):同 pair 两次 `on_data`(drain 前,模拟同突发并发)→ 第一次 `_dispatch_eval` 同步 `try_enter` 成功派发评估,第二次 gate busy → **不派发**(`loop.tasks` 仅 1)→ drain 后只 fire 一次。**#260 起断言 gate 已释放**(该用例的 `_RecordingAction` 不提交任何订单 → 所有权未交出);旧断言是「fire 后仍 in-flight」,那正是泄漏本身 —— action 空转也永久占闸,该 pair 再不被评估。
- **.16**(`test_different_pairs_not_blocked`):不同 pair 各自 `try_enter` 成功 → 各派发各 fire(per-pair 不互相阻塞)。

### strategy-4.framework.eval.gate.{1-4}:pair 闸出口(#260 引入,#261 收窄)
> 设计 = synchronization §7.3(#261 后闸只作用于 strategy；#484 后 score 不取得该闸，取得闸的 task 仍由 `_on_eval_done` 无条件释放)。
> **全局 ≤1 执行不在本组** —— 由 barrier 保证,见 `tests/arbitrage/execution/test_engine_barrier.py`。

- **.gate.1**(`test_gate_released_even_when_actions_submit`):action 提交了单 → 闸**照样释放**。
  #261 取消了「已 fire 则持有」的交接判据(判据会漏,是 #260 泄漏的根源)。
- **.gate.2**(`test_gate_released_when_actions_submit_nothing`):action 零提交(上游清 legs / abort)→ 释放。
- **.gate.3**(`test_gate_released_when_action_raises`):action 抛异常 → task 以 exception 完成 → 释放。
  (`_on_eval_done` 的 error 日志不断言:NT `Logger` 只读 Cython、`init_logging` 每进程仅一次,拦不住。)
- **.gate.4**(`test_gate_released_when_task_scheduling_fails`):`_create_task` 抛 → 协程从未排程 → 释放且异常上抛。
- **.gate.5**(`test_released_gate_allows_reevaluation`):释放后同 pair 下一轮能再评估。

- gate 自身单测见 `tests/arbitrage/common/test_pair_inflight.py`(并发放弃 / 不同 pair 独立 / **无条件释放** / 重复释放幂等 / 未 acquire 就释放安全 / **执行段 API 必须真的消失**的守卫)。**#105 ②:无 max-hold、无 `clear_all`;#261:无 exec 记账**。设计 = synchronization.md §7。

### ~~strategy-4.framework.eval.17:健康检查互斥~~ —— 已删除(#108,2026-06-16)
> 测试 `test_health_check_active_skips_fire` 已删除;strategy⊥健康检查互斥(`_hc_running` + `health_check.*`)退役。详见 synchronization §8.6。

> **已删除(#105 ②,2026-06-15,用户"都撤")**:旧 eval.18/.19(健检 `finished`→`clear_all` 兜底)与 eval.20-22(`try_enter` desync A5 兜底)随 max-hold / clear_all / A5 一并退役。in-flight 出口改由 opportunity barrier 出口 + session `exec_started`↔watchdog 原子保证(synchronization.md §7.3),单测见 `test_session.py`(watchdog 原子 / 出口对称)+ `test_engine_barrier.py`(barrier deny/timeout `release_eval`)。

### strategy-4.framework.open-orders.{1-3}(#266)
- **.1**:evaluate 开跑时对 pair open orders 取稳定 digest
- **.2**:Cache 返回顺序/对象身份变化不改变 digest；订单关键字段或集合变化会改变 digest
- **.3**:行情、持仓、instrument info/constraints 不冻结，Strategy 在使用点读 live Cache

## #228:checks 换 outcome 分组键 + no 腿执行透传(2026-07-15)

- `test_check_mean_rebate.py::test_3way_split_pair_yes_no_arb_triggers_above_threshold` / `test_3way_split_pair_decimal_no_leg_carries_lay_and_exec_redirect`:[yes,no] pair 按 `claim or selection_role` 分组,合法集 = `snap.outcomes`(旧 home/draw/away 三 role 分支退役);decimal no 腿 prob=1−1/lay,选中时 leg 带 `claim/lay_price/exec_instrument_id`。
- `test_check_one_side_rebate.py::test_3way_split_pair_yes_no_generates_candidates`:candidate legs 透传 claim 执行字段。
- `test_action_place_bets.py::test_decimal_no_claim_redirects_to_exec_instrument`:合成 no 腿真单重定向到同 selection 的 yes instrument(SELL@lay,qty=share/lay)。

## #233:canonical outcome + 下单前等价拆单

- 2-way/3-way pair 的经济 outcome 统一为 `yes/no`;真实 decimal NO 仍 BUY/BACK，只有带 `exec_instrument_id` 的合成 NO 转 SELL/LAY。
- `test_action_place_bets.py` 覆盖 PM 目标 BUY 100、有互斥仓位 60 时拆为 SELL 60 + BUY 40；SELL spec 携带该 LONG 的 `position_id`。多个 LONG Position 时按 ID 拆成多条 SELL，各自绑定对应 Position，避免 NT 为减仓另开 SHORT。缺 best bid、价格不交叉或应用 spread 后不交叉仍允许生成可能挂单的 SELL；缺 Position ID 时回退原 BUY。仓位 97 时为保证 BUY 剩余量满足最小 5 调成 SELL 95 + BUY 5；仓位 3 时拆成 SELL 3 + BUY 97；`4.999343` 残仓可完全替代等量 BUY，只生成 SELL；仓位 100 时只 SELL。不按 bid 深度缩量。
- `test_submitter.py::test_submit_passes_inventory_position_id_to_native_strategy_submit` 与 `test_evaluator.py::test_submitter_binds_inventory_sell_to_existing_position_id` 分别验证 submitter 参数和真实 `RiskEngine.execute` 命令/cache 映射均保留既有 Position ID。
- 同 venue 子单共享实际 `expected_legs` 与 `venue_required_balance`；PM SELL 对资金需求贡献 0。
- `test_mean_rebate_e2e.py`:e2e fixture 改为 [yes,no] 拆分 pair(2 腿)。
- mean_rebate_recovery 已按 #230 支持 `[yes,no]` pair,策略内用例覆盖:
  - PM NO LONG 已持仓 → 正确归 no,缺 yes 时生成 BUY yes recovery leg。
  - decimal LAY SHORT 已持仓 → 正确归 no,缺 yes 时生成 BACK/BUY recovery leg。
  - 已有 yes 持仓、no 缺口 → 可选择 PM NO BUY 或 decimal SELL@lay,并透传 `claim/lay_price/exec_instrument_id`。
  - repaired rebate 低于阈值仍拒绝;现有 2-way recovery 行为不回归。

## #234/#346:PM 拆单最小量与 BUY-only 最小金额

- Snapshot 冻结 `min_quantity/min_notional/size_increment`，不泄漏 live Instrument。
- `test_probability_split_keeps_minimum_shares_at_low_price` 验证目标 BUY 100 @ 0.02、互斥 LONG 97 时，拆成 SELL 95 和 BUY 5，BUY 子单金额为 0.10 USD。
- `test_probability_split_falls_back_to_direct_buy_when_reduction_is_below_minimum`:互斥仓位小于 SELL `min_quantity` 时不拆出非法 SELL，保持原 BUY 计划。

## #235:共享候选腿与持仓异常 fail-closed

- mean_rebate、one_side_rebate、mean_rebate_recovery 的行情候选腿统一由
  `checks/quote_legs.py::quote_legs_by_outcome` 构造；现有三组 check 用例共同覆盖 best ask、
  `quote_claim` 概率与 lay 执行字段透传，避免三份构造逻辑漂移。
- PlaceBets 的 `venue_required_balance` 汇总逐单调用 Venue Registry `order_required_balance`。
- ShareLimit 经严格 Portfolio 遇到缺 claim 或 probability SHORT 时清空本轮输出；Recovery 遇到
  probability SHORT 等经济投影不变量错误时停止，不按零敞口继续。直接验收用例为
  `test_single_legs_are_cleared_when_portfolio_invariant_is_broken` 与
  `test_recovery_rejects_probability_short_position`。

## #282:Recovery 使用包含 realized PnL 的 Portfolio 净利润

- `test_recovery_uses_portfolio_net_profit_including_realized_pnl`:已有单边持仓时，Portfolio
  返回的 Data API 对账 SELL/merge realized PnL 会进入当前 rebate 前置门；已达阈值则不再
  产生补单。
- target share 仍只取 open positions，不用 realized PnL 虚增 share。

## PMSPORTS score 消费（#250/#322/#387/#484，已落地，`test_evaluator.py`）

> Strategy 按场只订 `score`：比分或 phase 变化均向该通道发布一次，用于维护开赛价、ended 回收及策略评估；
> 分支消费范围由 `event` Check 决定。见 strategy §3.8.1、data §3.4.2。

### strategy-4.sports.1:MatchedPair 按场只订阅 score

**用例**:`test_matched_pair_subscribes_only_score_channel`。
**期望/验收**:MatchedPair 到达时经 `game_id_for_pair` 反查并只订阅 score 通道；phase topic
不直接进入 Strategy，score topic 每条消息扇出一次评估，且 Strategy 不记录上次路由比分。

### strategy-4.sports.2:score 扇出且绕过 pair-in-flight

**用例**:`test_sports_score_update_triggers_each_registered_pair_once` /
`test_sports_score_update_evaluates_both_trees` /
`test_sports_score_update_bypasses_pair_inflight_gate`。
**期望/验收**:同 game 注册多个 pair 时，score 为每个 pair 创建一次评估；套利与补偿树照常求值；
已有 OBD task 持有 pair 闸时 score 仍执行，且不得释放该闸。

### strategy-4.sports.3:未注册 game no-op

**用例**:`test_sports_update_unregistered_game_is_noop`。
**期望/验收**:不创建评估 task,不报错。

### strategy-4.sports.4:sports store 注入 EvalContext

**用例**:`test_evaluator_injects_sports_store_into_eval_context`(`test_evaluator.py`)。
**期望/验收**:Evaluator 把 Cache-backed `SportsGameStateStore` 注入 `EvalContext`；
状态查询可按需读取，不派生 signal。

### strategy-4.sports.5:SportsGameUpdate 提供状态、生命周期与 score 唤醒

**用例**:`test_sports_score_update_triggers_each_registered_pair_once`。
**期望/验收**:事件到达前状态已写入 Store；Evaluator 不复制 sports 状态，score 仅作为唤醒源，
具体业务 sibling 由 `event` Check 选择。

### strategy-4.sports.6:ended 释放本场全部订阅

**用例**:`test_ended_releases_sports_and_obd_subscriptions`。
**期望/验收**:ended 不触发评估，直接退订本场 sports 与自记的各 pair 腿 OBD；与 matching 侧
退订汇合归零 → NT 收尾 + 内存回收(Store 条目、managed book)。
通过实际 score topic 发布 ended，验证 `priority=5` 与 `priority=0` 两条比分回调均已解除。

### strategy-4.sports.7:PM first/start/extreme price Cache

**用例**:`test_pair_prices.py`、`test_evaluator.py::test_first_price_*`、
`test_extreme_prices_update_without_first_price_and_require_clean_sum`、
`test_start_price_not_captured_without_witnessed_first_price`、
`test_start_price_retries_after_dirty_live_snapshot_until_clean_obd`、
`test_start_price_accepts_clean_sum_boundaries`、
`test_nonzero_current_set_draw_updates_start_price_only_on_score_event`、
`test_nonzero_draw_does_not_update_start_price_from_dirty_pm_vector`、
`test_ended_deletes_pair_prices_after_last_evaluation_finishes`。

**比分预处理时序**：分别在已采赛前价和中途接入两种情况下，把赛中比分写入 Store 并通过实际 score topic 发布非零平局。验收中间优先级的观察回调能读到更新或首次建立的 `start_price`。

**期望/验收**:
- MatchedPair 按 outcomes 幂等初始化独立 `outcomes` 清单及 `first_price={}`、`start_price={}`、`up_price={}`、`down_price={}`、`trend_price={}`；旧 schema 的全 `0.6` start 向量读取时迁移为空；
- 仅 Sports phase 明确 PRE 时，PM OBD 的完整 ask 向量且概率和在 `[0.98,1.02]`
  内才首次写 first price；Store 无记录(UNKNOWN)、明确 IN_PLAY/POST、非 PM OBD 与不干净向量不写；
- 每个 PM OBD 在评估前仅用概率和位于 `[0.98,1.02]` 的干净完整向量更新每个 outcome 的最高 `up_price`/最低 `down_price`；
  不依赖 `first_price`/Sports PRE，非 PM 或不干净向量不更新；旧 Cache schema 缺极值字段按空兼容；
- IN_PLAY phase 仅当该 pair 已在明确 PRE 下采到 `first_price`，且完整 PM ask 向量概率和位于
  闭区间 `[0.98,1.02]` 时首次写 start price；phase 切换瞬间不合格则保持为空，后续正常 OBD
  继续幂等重试直到首次合格。消息在比分历史中形成新记录且变化后当前盘为非零平局时，
  有无赛前见证均用当时合格的完整 PM ask 向量建立或更新 start price；`0-0`、领先比分、
  仅 phase 变化但比分未变的消息、普通 OBD 与脏向量均不覆盖；
  成功首次写入打印 `Start price captured`，非零平局实际改值打印 `Start price updated at draw`；
- ended 调度后的异步评估运行期间记录仍存在，最后一个评估 task 完成后才删除 pair 记录和
  game 索引。

### strategy-4.sports.8 已赢局数门槛 `game_count`

- 前置与输入。从 launcher 注册表加载 `{"type":"game_count","params":{"set":[1,3],"count":3}}`，为两个选手构造 BUY/SELL 候选腿。
- 步骤与期望。第三盘比分为 `6-4, 4-6, 1-3` 时只保留客方腿，客方恰好达到 3 局。第二盘原样放通。抢七只比较局数，缺有效当前盘时拦截下单腿，撤单候选放通。
- 验收。`test_action_game_count.py` 覆盖注册、盘号选择、门槛边界、三种候选输入和参数校验。

### strategy-4.sports.9 当前盘净破发门槛 `break_gate`

- 前置与输入。从 launcher 加载 `{"type":"break_gate"}`，输入两名选手的腿、比分和首发球方。
- 步骤与期望。区分保发领先和净破发领先并筛掉后者。检查跨盘发球顺序、Next 四局制、抢七、盘间和缺发球数据的场景，撤单候选继续通过。
- 验收。`test_action_break_gate.py` 覆盖三种腿输入和上述比分场景。
- 参数验收。设置 `{"type":"break_gate","params":{"break":false}}`，双方各提供一条腿。分别输入主方净破发领先、客方净破发领先、净破发持平的比分，期望仅保留领先方、仅保留领先方、拦截双方。缺首发球方、盘间和撤单候选继续放通。省略参数或设为 `true` 时筛掉净破发领先方。
- 开赛价豁免验收。开启 `start_price_exempt`，令被 `break` 规则筛掉的一方拥有严格较高的 `start_price`，确认该腿与原本通过的腿一起保留。覆盖两种 `break` 值，以及同价、单侧缺价、较高价方未进入候选和豁免关闭的情况。

### strategy-4.sports.10 同盘买单上限 `bid_count`

- 前置与输入。在 `place_bets` 后执行 `{"type":"bid_count"}`。给 pair 写入不同盘、方向、状态或成交量的历史订单。
- 步骤与期望。无持仓且同盘无活动买单和成交时放行第一张 BUY。同盘已有活动买单、买入或卖出成交时拦截后续买入，包括上一盘开仓、本盘平仓。当前存在持仓时也拦截买入。零成交终态单不占额度，实际 SELL 继续放行。
- 验收。`test_action_bid_count.py` 通过实际下单计划生成链路验证原有上限。配置 `start_price_exempt: true`，设置有效且不等的 YES/NO `start_price`，并写入同盘活动买单或当前持仓。分别提交买入两方的计划，只有较高价一方豁免。再改为同价、单侧缺价、参数关闭或缺失，确认仍执行原有上限。混合计划中只有非豁免 BUY 计入待提交买单数，非豁免 BUY 被拦时保留整组拦截语义。

## strategy-4.30:one_side_rebate 近价挂单撤单补偿

- `test_check_spread_cancel_recovery.py`:无挂单或概率差未达阈值不命中；逐张 open order 直接读取
  同一实际 instrument 的 live OrderBook，BUY 与 best bid、SELL 与 best ask 比较，严格概率差
  `< spread` 时写标准 legs + 显式 pair 撤单意图；覆盖 PM 普通 BUY、PM 互斥库存转换产生的
  SELL，以及 decimal SELL 原生赔率差换算为概率差；非法 spread fail-fast。
- `test_action_place_bets.py::test_action_cancel_request_cancels_pair_without_submitting`:
  `PlaceBetsAction` 先生成 cancel plan，统一 dispatcher 才调用 pair canceler，且不调用 submitter。
- `test_action_place_bets.py::test_action_cancels_when_selected_recovery_candidate_carries_request`:
  补偿树选择出的 spread cancel candidate 生成撤单计划而非下单计划。
- `test_evaluator.py::test_pair_order_canceler_reloads_and_cancels_all_pair_open_orders`:
  dispatcher 执行 cancel plan 时重新读取目标 pair 全部 open orders；逐单发 NT CancelOrder，并为所有命令
  写入相同 `opportunity_id/expected_cancels`，由 Execution grouped cancel barrier 收齐后
  跨 venue 统一 release。
- `test_evaluator.py::test_pair_order_canceler_can_target_selected_open_orders`:撤单计划携带
  `client_order_ids` 时只撤指定 open order，grouped cancel 的 `expected_cancels` 也只包含实际目标。
- `test_evaluator.py::test_spread_cancel_recovery_completes_comp_tree_then_wins_dispatch`:同轮两树
  命中时，spread cancel 完整经过补偿树生成 cancel plan；统一分发选择补偿，只执行 grouped cancel。
- `test_mean_rebate_e2e.py::test_spread_cancel_and_mean_recovery_build_as_or_expression`:
  JSON loader 可将 `spread_cancel_recovery OR mean_rebate_recovery` 装配为补偿 CheckExpr。

## strategy-4.35:one_side_rebate 订单价格漂移撤单补偿

- `price_change_recovery` 已退役；配置使用
  `select_orders → order_cancel(book_side=ask,price_drift=0.01)`，先选择该 pair 全部 open order，
  再逐单比较订单价格，BUY 取该 instrument 的当前 ask，SELL 取当前 bid。取价侧的完整 PM
  yes/no 向量用于 commission 门控。
- 漂移 `<0.01` 不撤，`>=0.01`（含浮点容差下的等号）只撤命中的候选订单；缺订单、缺取价侧完整
  PM yes/no、该侧 commission 不在 `[0.98,1.02]` 时 fail-closed。
- 定向撤单链与 `one_side_recovery` 保持原 OR 顺序；撤单仍经补偿 Action 链生成
  `cancel_pair` plan，再由统一 dispatcher 执行，不在 Check 内直接撤单。
- **验收**：`test_check_order_cancel.py::test_condition_select_orders_feeds_order_cancel_for_all_open_orders`
  覆盖无筛选参数时选择全部 open order 并按 ask 漂移定向撤单；launcher/config loader 用例覆盖
  旧 `price_change_recovery` 类型已不再注册且正式配置可装配。

## strategy-4.36:binary-market OBD 单次评估(#357/#358)

**前置**:MatchedPair 的多条腿归属同一 `binary_market_id`。
**输入**:一个含多 instrument 变化的 `MarketOrderBookDeltas`。
**步骤/期望**:Strategy 按 market 而非 instrument 订阅；priority=5 handler 先从完整
Cache 整组更新 first/extreme/trend price，priority=0 `on_data` 再做顶价变化门控，
对每个 pair 最多调度一次。纯深度批次仍受 `evaluate_on_depth_change`控制；
ended 按 market 退订并清 `_last_best_ask`。
**验收**:`test_evaluator.py::test_market_obd_routes_each_pair_once_and_injects_market_event_name` /
`test_market_price_memory_handler_runs_before_strategy_route` 及 market 订阅/退订用例，以及
`test_check_order_cancel.py::test_condition_select_orders_feeds_order_cancel_for_all_open_orders`。

3-way source frame 可同时更新 home/draw/away 三个二元市场，但每个 logical event 仅路由
对应 pair；不把六条投影腿作为一个策略市场。源帧原子性由 DataEngine 单测覆盖，分组由
`matching/test_actor.py::test_market_book_subscriptions_group_two_way_and_three_way_by_binary_market`
覆盖；该路径仍为 live-unvalidated。

## strategy-4.37:source single-flight 下的最新行情评估（#362）

Strategy 的订阅契约仍是 `MarketOrderBookDeltas`，不直接消费源帧 completion。DataClient 在
同一 source frame 在途期间合并中间状态，DataEngine 完整应用下一份最新快照后才发布对应
market OBD；因此 Strategy 可能不观察已被后续状态覆盖的中间行情，但每次被唤醒时仍读取到
完整 Cache，且不会因 DataEngine 队列积压在比赛结束后补跑大量旧评估。DataEngine 的
apply-before-publish 及 single-flight 完成协议由 unit/adapters 测试覆盖，Strategy 的 market
单次路由行为继续由 `strategy-4.36` 验收。

## strategy-4.38：多源 phase 读取（#365）

**前置**：PairRegistry 可由 pair 取得 `game_id`，PMS/OE/SE 任一来源已推进
`SportsPhaseStore`。**期望**：`in_game`、first_price 门控和 start_price 采集读取统一
PRE/IN_PLAY/POST；OE/SE IN_PLAY 可在 PMS 首帧前阻止 first_price，但 phase 变化本身不绕过
价格变化门控。后续正常 OBD 可幂等采 start_price，仍要求 first_price 已存在。
**验收**：`test_query_in_game.py`、`test_evaluator.py` 的 first/start price 用例，以及
`tests/arbitrage/common/test_sports_phase.py`。

### strategy-action-place-bets-log: 实际策略汇总日志

- **前置**:`PlaceBetsAction` 分别消费 mean_rebate legs-only 候选和带
  `strategy=one_side_rebate`、`rate` 的 selected candidate。
- **期望**:汇总日志统一输出 `strategy/rate`；one_side_rebate 不再打印历史字段
  `mean_rebate_rate=None`。逐腿计划 `price/qty` 日志保持不变。
- **验收**:`test_action_place_bets.py::test_action_logs_each_leg`、
  `test_action_place_bets.py::test_action_summary_logs_selected_one_side_rebate_candidate`。

## strategy-4.43：原始腿连续触发历史门与 score 消费（#421/#423/#484）

- `test_action_consecutive_trigger_gate.py`：第一条不同比分触发只记录不放行；同 outcome 第二个不同
  比分放行；`required_hits=1` 时首个有效触发立即通过；同比分重复全部追加但不计数；相反 outcome
  打断最近连续序列；`required_hits>2` 从历史尾部
  跳过同比分重复后累计；不再配置或计算 `limit`/经过局数；`cross_set` 缺失/`None`/`false` 时盘切换
  中断连续序列，`true` 时允许跨盘累计不同比分触发；裸 `6-6`、`6-6(0-0)` 及其他
  `6-6(x-y)` 抢七比分均 fail-closed 且不写历史；缺/坏比分和非 OBD 事件 fail-closed 且不写历史；
  非法配置 fail-fast。
- 每条历史保存不可变的原始腿、候选 id/rate、原始及规范化比分，不因后续 Action 修改 candidate 而漂移。
- 每条有效历史还冻结该次 gate 的 `passed`；后续 Check 可取最近真正通过的 observation，同时未通过的
  原始 observation 仍完整保留，不会被覆盖或删除。
- `test_check_event.py`：省略参数不筛触发源；`obd` 接受两种 OBD 事件名；`score` 只接受
  `SportsGameUpdate`；未知值 fail-fast。
- `test_action_latest_consecutive_trigger.py`：`limit` 缺失/`true` 时只读历史尾部，较新的未通过记录构成打断；
  `limit=false` 时允许打断，倒序取最近一条 `passed=true` observation；命中后只取 `outcome`，
  忽略历史 TriggerLeg/价格/venue/candidate，并从本轮 live Cache 确定性选择唯一当前报价腿；
  历史腿重复或陈旧都不会进入新腿，当前报价缺失 fail-closed；历史对象保持不变；非 boolean
  `limit` fail-fast；`current_set=true` 时只接受与最新 Sports 比分处于同一盘的通过记录，跨盘、
  缺失/非法最新比分均 fail-closed，`limit=false` 也不会回取上一盘记录；非 boolean
  `current_set` fail-fast；生成腿可直接进入既有 `venue_replace` 链并形成完整 PM 腿。
- 实盘拆为 OBD 记录 sibling 与 score 消费 sibling；前者在连续门后结束，后者查询历史后执行比分链。
- `test_evaluator.py::test_ended_deletes_pair_prices_after_last_evaluation_finishes` 同时验证：ended 到达时若有
  在途评估，价格与连续触发历史都延后回收；最后一个 task 完成后该 pair 的全部 history key 一并删除。

## strategy-4.44：PlaceBetsAction 不再分叉模拟执行

**前置**：普通 submit legs 或 cancel-only request。
**步骤/期望**：`PlaceBetsAction` 始终生成完整 `ExecutionPlan`，未知
`simulation` 字段按 action 参数契约 fail-fast。模拟实盘由 `execution.mode=paper`
在 launcher/execution 层切换，不绕过 Risk、barrier、Cache 或 Portfolio。
**验收**：`test_action_place_bets.py` 现有 submit/cancel 计划用例 +
`tests/arbitrage/paper/test_polymarket_paper.py`。

## strategy-4.45：订单创建时比分标签

**前置**：最终执行计划已选中，submit spec 带 `pair_id`；PairRegistry 可选地路由到最新
`SportsGameUpdate`。**步骤/期望**：submitter 在 `order_factory.limit` 前而非 PlaceBets 规划时读取
最新 `score/ts_event`，把它们写成 `arb:order_score` / `arb:order_score_ts_ns`，随后沿 NT 原生路径
产生 `OrderInitialized`。Sports state 缺失或读取异常时两个 tag 均为空，异常记录 warning，但订单仍提交；
不得用 `0-0` 等默认比分兜底，也不得让观测 metadata 进入 Risk/barrier 判断。
**验收**：`test_submitter.py::test_submit_samples_order_score_immediately_before_order_creation`、
`::test_submit_writes_empty_order_score_when_snapshot_fails`、
`::test_submit_writes_empty_order_score_when_snapshot_is_missing`，以及
`test_evaluator.py::test_submitter_tags_latest_sports_score_at_order_creation`。

## scenarios/pre_rebate：本地配置执行计划回归

`scenarios/pre_rebate/test_pre_rebate_scenarios.py` 通过正式配置装载器读取
本地 `arb_config.json` 中的 Tennis binding，并使用 `evaluate_tree_to_plan`
验证最终执行计划。配置缺失时整组跳过。用例只在本地构造状态并求值。

| 场景 | 输入 | 预期执行计划 |
|---|---|---|
| ATP / WTA 赛前入场 | 有 PM 首次报价 | 两类赛事都没有赛前入场计划 |
| ATP 赛中盘口 | 跨 venue 有效报价、局分打平，有或无活动 `start_game` 单 | 记录连续触发。无活动单时生成一张 `atp_place_bid`，有活动单时拦截 |
| WTA 赛中比分 | 当前盘有效触发历史，比分打平，变化开赛价、发接球方或盘号 | 只有开赛价、接发方和盘号都符合的用例生成 PM BUY 计划 |
| 取消赛前普通挂单 | 进入赛中，比分仍是 0-0 | 立即生成指定订单的撤单计划 |
| ATP 撤单 | `atp_place_ask` 比较方向性价差，`atp_place_bid` 比较平均返水率 | 价差到达 0.01 或平均返水率小于 0 时，按对应 magic 定向撤单 |
| WTA 撤单 | 普通单后比赛推进一局，或止盈平仓单价格漂移 | 普通单按局分漂移撤单，止盈撤单只推进 TP 盘数门槛 |
| 赛前处理既有订单或仓位 | 最低 ask 反转、有待提交的同 magic 平仓单 | 反转时撤单。平仓走 ask 加配置 spread，同 magic 活动单阻止重复提交 |
| WTA 止盈平仓 | 切换联赛、盘号和已完成盘胜负 | 按配置筛选比分，订单计划保留原仓位 ID |

旧的低级别赛前入场、赛中分级 maker/直接入场、独立止损和平仓默认分支属于历史配置。
`pre_game_order`、commission、start-game 订单豁免、方向性价差及 TP/SL 状态的通用行为由组件单测验证。

## strategy-paper-decision：结算完成后调用动态选策

**前置**：运行 `live|paper` 并注册支持 Paper 快照的 decision。

**输入与步骤**：向 Router 发送带明确胜方的 `MatchOutcome`，等待 Paper 处理该场已入队的任务。

**期望**：decision 收到已计入本场盈亏的只读统计。Registry 只在策略 ID 改变时返回换策 scope，Paper 据此推进对应轮次。只读旧配置或纯实盘场景继续支持原四参数 decision。

**验收**：Paper 回调用例核对实际选择和轮次，Registry 既有用例核对原接口兼容。

Router 的实盘状态传入随 `runtime_prior` 切换，轮次验收见 [paper-9](../paper/README.md#paper-9共享累计与换策后的统计)。

**strategy-decision-audit**。前置为含 `enjure` 和多个候选的 binding。输入一场足以触发换策的结算及后续行情。分别检查决策记录包含前后策略，后续评估记录包含实际路由策略，确认有固定策略的存量场次仍可被辨识。

**strategy-replay-handover**。前置为动态 binding 配有接管策略 C，另一场由 A 持有仓位或挂单。输入 A→B 的换策结算，再输入持仓场行情。验收为路由到 C，撤单及指定仓位的平仓作用于旧订单，平仓归原策略并应用其风控。同场所有市场清空后再次评估，使用最新选择；若清空前已经选到 D，则直接使用 D。

**strategy-paper-enjure**。前置为配置 decision 且省略 type，候选 A、B、C，初始 A。按场提交含当前轮次统计的 Paper 快照，分别覆盖 A 胜 4 负 1 且其余候选利润非负、A 盈利且多个候选亏损、A 未盈利而 B 胜 1 负 4、仅 A 自身净负 3 场以及无快照。验收依次为强制选最低利润、选最大亏损、切到 B、保持 A、保持 A。另将候选利润设为并列，核对按配置顺序选择；仅改变总累计数据时选择不变。

## strategy-paper-trade：路由公开成交帧

前置：`live|paper` 已配对 PM 市场。
输入与步骤：发送原生 `TradeTick`，随后驱逐比赛。
验收：成交帧交给 Paper 撮合，撤销最后一个绑定引用时退订。普通实盘策略评估仍由其原行情和比分路径派发。

place_bets.wait_for_legs：配置 false，检查生成的每条 spec 和订单标签均携带 false。

- **strategy-replay-request-id**。同场连续派发两次评估，再写第一条请求的忙帧记录，同时输入一组旧格式派发与忙帧。验收要求新格式只标记 ID 对应的请求，旧格式继续按时间关联。见 `test_historical_skip_matches_request_id_and_supports_old_logs`。

**strategy-binding-pacify**。前置为动态 binding 初始选 A，开启 `pacify`。先向 A 派发一场赛中评估和另一场无订单的赛前评估，再将全局选策改到 B。验收为已锁定场次和同 scope 的另一 pair 继续走 A，赛前场次首次赛中评估锁定 B。赛前已有订单或仓位的场次首次赛中评估沿用原归属。赛中锁定后撤单、平仓仍保持归属，最后一个 pair 清理时释放锁。省略和 `false` 沿用原规则，与 `switch_strategy` 同配时装载拒绝。

**strategy-rolling-profit**。前置为初始策略 A、候选 A/B、两场窗口。依次送入缺少 B、B 收益为零和 B 利润领先的赛果，再填入收益相同的赛果。核对缺失场略过、零利润占样本、窗口填满前保持 A、优势等于门槛时保持当前、超过门槛才换 B、换策后下一场继续滚动。无 Paper 快照时保持原策略。
## strategy-pm-group 共享 PM 类别绑定

配置 `competition_PM:itf, atp` 并启用按阶段决策。验证 ATP 和 ITF 同阶段得到同一个策略选择键与 Paper 候选键。
对同时带有两个类别的同一场确认赛果，只触发一次该绑定的结算与决策。另配置独立 `competition_PM:itf` 时，应拒绝加载。

**strategy-flashscore-stage**。Matching 在 PairRegistry 登记赛事阶段后，实际派发与 Paper 候选使用同一 game_id 读取，阶段未到时仍可分派到其它。

**strategy-itf-division**。配置 PM 类别绑定，验证 `itf_m` 和 `itf_w` 可各自匹配，也可与历史 `itf` 一起放进同一选策绑定。
