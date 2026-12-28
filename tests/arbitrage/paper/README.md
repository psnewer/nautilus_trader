# Paper execution 测试

- **paper-nt-public-trade**。两套执行分别输入先成交后撤单、先撤单后成交，以及更新盘口之后才抵达的有效成交。核对成交量、余额和订单终态。再验证旧成交无法撮合后来生效的订单。见 `test_online_paper_and_nt_trade_cancel_order` 和 `test_nt_trade_does_not_fill_an_order_newer_than_the_trade`。

- **paper-replay-submit**。输入可立即成交的 GTC、后续触价的 GTC，以及未触价的 IOC/FAK/FOK。核对成交时间和价格，并验证后腿因余额不足被拒时，已接单的前腿仍在推进历史帧前撤销。见 `test_replay_completes_submission_before_next_frame`。

- **paper-match-decision**。将首轮评估送入忙碌队列，分别让两个候选生成买单和空计划，验证只回传一次且买单只模拟提交一次。离线回放用两种撮合后端分别验证先结算、后选策及整场路由。验收见 `test_paper_reports_first_frame_plans_with_and_without_buy` 和 `test_match_decision_replay_uses_settled_paper_and_locks_next_match`。

- **paper-parallel-1**。分别使用项目 Paper 和 NT 模拟后端。在同一场上绑定 A/B，分别以两种 `runtime_prior` 运行，切换实盘策略并重复输入一条实盘成交。分别让 B 在已有模拟持仓和仅有模拟挂单时切入实盘，验证清空前只计模拟、清空后只纳入后续实盘成交。同时核对终场释放仓位及含手续费盈亏。验收见 `test_parallel_paper_fans_out_switches_source_and_settles`。

- **paper-nt-replay**。历史盘口触发策略树即时买入，下一帧读取原生成交仓位后挂单，随后由策略树主动撤单。验收项包括成交手续费、撤单时刻和终场兑付金额。见 `test_native_replay_evaluates_strategy_with_fills_and_settlement`。
- **paper-parallel-cash**。给两个候选各 3 USDC。两者应分别在第一场成交或挂单。同一候选在第二场应因余额已用或预留而被拒。见 `test_parallel_candidates_share_cash_across_matches_but_not_strategies`。

详细设计：`docs/arbitrage/architectures/paper/architecture.md`。

- **paper-replay-market**。先买入并挂出 SELL，再输入买一刚好达到限价的 `Paper market frame`。验收要求卖单成交，并保留同一时间公开成交与盘口记录的日志顺序。见 `test_paper_market_log_fills_resting_sell_when_only_bid_changes`。在线端接收相同的最优盘口两次，只写一条纯撮合盘口记录，见 `test_paper_trade_matches_resting_order_before_later_cancel`。

## paper-1：本地账本与回执 schema

**前置**：新 SQLite 账本，固定 best bid/ask。
**输入**：可立即成交的 BUY limit。
**期望**：订单转 MATCHED，现金/仓位/成本在本地更新；PLACEMENT 和
CONFIRMED trade 能被现有 USER WS schema 解码，持久化 trade 能被 REST report
schema 解码。
**验收**：`test_marketable_order_persists_fill_position_balance_and_decodable_ws`。

## paper-2：驻留单、FAK 与预留

**输入**：未交叉 GTC，后续交叉；未交叉 FAK；超过现金/仓位的第二笔单。
**期望**：GTC 由后续 Market WS 帧交叉后立即以 maker 成交，成交价是订单 limit 而非
触发帧 quote；触价后一帧立刻回撤也不漏成交。FAK 自动撤单；未成交名义额与 SELL 数量
均被预留，不得超用；`bid >= ask` 的异常帧不发布也不撮合。下单等待初始 book 时订阅不得
因订单尚未落账而提前释放；`price_change` 缺少可选 `best_bid/best_ask` 时仍按逐档增量重建
best quote，删除最优档后切到下一档；同一市场顺带收到的对手 token 盘口不能冒充其订阅。
**验收**：`test_resting_gtc_fills_only_after_later_price_cross` /
`test_resting_gtc_uses_incremental_book_when_best_prices_are_omitted` /
`test_incremental_book_delete_reveals_next_best_level` /
`test_incidental_opposite_token_book_does_not_count_as_subscription` /
`test_crossed_market_frame_is_not_published_or_matched` /
`test_unmatched_ioc_is_canceled` / `test_open_orders_reserve_balance_and_position`。

## paper-3：重试幂等

**输入**：完全相同 signed payload 提交两次。
**期望**：返回同一本地 order ID，SQLite 只有一条订单。
**验收**：`test_duplicate_submission_is_idempotent`。

## paper-3b：并发预占原子性

**输入**：两笔并发 BUY，单笔可由余额覆盖，两笔合计超过余额。
**期望**：市场查询后的账本临界区重新检查可用额，仅一笔订单进入 LIVE；不得因异步查询
窗口让两笔同时预占成功。
**验收**：`test_concurrent_orders_cannot_overreserve_balance`。

## paper-4：HTTP/WS 协议回路与待补进程级集成

**前置**：启动 localhost paper server，禁止任何真实私有 PM 写路由。
**步骤**：用真实 `py_clob_client_v2` 向本地端点发 submit/cancel/report，用 adapter
连 USER WS，重启 arb node 后观察 reconcile。
**期望**：订单生命周期进 Cache/Portfolio，重启后从 SQLite 恢复，无真实私有
PM/OE/SE 写请求。
**离线验收**：`test_http_and_user_ws_protocol_round_trip` 已覆盖本地 HTTP submit/report、
Data API v2 `/v2/positions` 的 `{data,pagination}` 回执与 USER WS placement/trade 回路；`test_paper_server_launcher_passes_public_pm_proxy`
钉住 launcher 把真实 Market WS URL 与 proxy 传给 paper 服务，
`test_public_market_query_uses_configured_proxy` 钉住公开 PM 请求实际使用该 proxy；
`test_real_clob_sdk_submit_and_reports_round_trip` 使用真实
`py_clob_client_v2.ClobClient` 验证 submit → get_order/get_trades 以及驻留单
get_open_orders → cancel → get_order 协议。
**状态**：独立 server + arb node 进程级运行时验收仍待补；不用离线绿色
替代该路径证据。

## paper-5：订单 metadata、旧库迁移与 Excel 归集

**前置**：已有旧 schema SQLite，或新 paper 订单已由 ExecClient 取得 venue order ID。
**输入**：`pair_id/origin/intent`、下单比分等 NT Order metadata；一笔含成交的 paper 订单；
以及按 `client_order_id` 关联的撤单日志审计 JSON。
**期望**：旧库自动增加可空审计列；metadata 端点按 venue order ID 更新且不改变订单终态；
Excel 包含“订单明细/Pair汇总/类型汇总/说明”，并以 `origin/intent` 标识订单类型；撤单行带
撤单时间、撤单前最近比分及 PM/OE/SE bid/ask；成交行带首次成交前最近比分和盘号，日志
缺失值保持为空。
**验收**：`test_existing_database_is_migrated_and_order_metadata_is_persisted` /
`test_http_and_user_ws_protocol_round_trip` / `test_export_workbook_writes_detail_pair_and_type_sheets` /
`test_export_workbook_merges_cancel_score_and_quotes_from_log_audit`。

## paper-6：按运行重置账本

**前置**：已有包含历史订单、余额及 WAL/SHM sidecar 的 paper SQLite。
**输入**：以 `reset=true` 创建 `PaperStore`。
**期望**：建立连接前清除旧主库与 sidecar；新账本无历史订单，余额等于本次
`starting_balance`。`reset=false` 仍保留原持久化语义。
**验收**：`test_reset_recreates_empty_ledger_with_starting_balance`；launcher 测试钉住配置透传。

## paper-7：历史回放接入单场 profit gate

**前置**：审计回放使用现有 `PolymarketPaperExchange/PaperStore`；某场 BUY 后以更高价格
SELL 全量平仓，paper 当前仓位归零但现金保留已实现收益。
**输入**：`share=5.05`、`match_tp=0.01`，随后产生普通 `arbitrage` 新开仓计划；另测
`intent=recovery` 补救计划。
**期望**：回放从 paper 现金和当前成本还原两个 outcome 的 exposure，并直接调用生产
`ArbitrageLiveRiskEngine._check_profit_gates`；普通新单被 `match_tp` 拒绝，recovery 保留
生产例外。不得因平仓后当前 position 为空而丢失 realized PnL。
**验收**：`test_replay_strategy_log.py::{test_closed_profit_triggers_production_match_tp_gate,
test_recovery_order_keeps_production_profit_gate_exception}`。

## paper-8：历史回放订单固化触发次数比

**前置**：同一场当前盘已有多条 `ConsecutiveTriggerGate passed=True` observation，包含重复
OBD、不同比分和最近平局边界。
**输入**：普通 OBD 套利分支以及 `trigger_count(when="current_draw")` 分支形成 paper 订单。
**期望**：订单形成当刻从回放使用的同一个 `ConsecutiveTriggerStore` 固化 YES:NO；同一
outcome、同一完整比分只计一次。普通 OBD 统计当前盘全部历史；`current_draw` 只统计最近
平局帧之前的 observation，平局时及之后不计；无有效比分或两边均为零时留空。
**验收**：`test_trigger_ratio_uses_live_store_and_current_draw_boundary`。

## paper-9：共享累计与换策后的统计

**前置**：两个动态 binding 共享候选策略。只有一个 binding 换策，同场存在多个市场。

**输入与步骤**：结算触发换策的比赛。下一场带挂单或持仓评估，再清空并评估，最后发布明确胜方的终场事件。

**期望**：候选共用账本，单独配置的接管策略不作为候选。同场多个市场的净利润合并后只判一次胜负。换策绑定只统计清空后新增的盈亏，另一个绑定延续原轮次。重复终场只回调一次。

**轮次验收**：binding 换策后，构造同场实盘仍有在途订单、挂单或仓位，但 Paper 已无挂单和仓位的状态，再派发一次评估。`runtime_prior=false` 时该场进入新轮次，`true` 时继续留在旧轮次。两种设置下，若 Paper 仍有挂单或仓位，该场都留在旧轮次。

**验收**：`test_parallel_paper_fans_out_switches_source_and_settles`、`test_paper_combines_pairs_and_keeps_old_round_until_flat`。

## paper-10：公开成交触发挂单

前置：并跑 Paper 已订阅 PM token，存在有效模拟挂单。
输入与步骤：保留盘口不触价，先送含直接成交视图或上游互补成交视图的内部成交帧，再发撤单。另以相反顺序重复，并覆盖同场忙时、重复触价、旧成交和方向不匹配。
验收：有效触价在忙时也入队，重复触价只保留最早命中，原单仍有效时按限价记一次 maker 成交。前序撤单、成交或绑定仓位消失时跳过，执行时无需重新判断价格或未预留的可卖数量。成交后沿用挂单终态处理。

**paper-10a：公开成交日志回放**。前置为并跑 Paper 已订阅该场。输入只有不触价的盘口和一条会触价的公开成交，在线 Paper 无挂单，离线配置有挂单。保存日志后离线回放，检查读到一帧、按限价记一次 maker 成交，买卖方向与订单时间沿用 paper-10 的约束。删去成交帧再回放，挂单保持未成交，报表的公开成交帧数量为 0。

wait_for_legs=false：构造 BUY 超过概率上限且 SELL 合法的计划，检查 Paper 单独处理 SELL。
**paper-decision-audit**。前置为配置 `runtime_prior=false`、两个以上候选、带费率的日志和已确认赛果。先从在线日志提取订单、结算及决策记录，再用相同输入离线回放。验收时核对候选的成交手续费、逐场盈利、进入轮次时的现金流基线、每次决策的输入与前后策略。追加一条终场作为日志最后一行，核对它也参与决策。缺费率的即时成交应报告缺失。

接管策略只作用于所选策略账本。候选账本隔离验收见 [strategy-replay-handover](../strategy/README.md#strategy-paper-decision结算完成后调用动态选策)。

**paper-replay-pacify**。前置为两场匹配同一动态 binding，配置 `pacify: true`。先在 A 下回放第一场的赛中评估和第二场未下单的赛前评估，再插入触发 A 切到 B 的赛果。验收为首场继续经 A，第二场首次赛中评估锁定 B，独立 Paper 候选账本继续各自模拟。

**paper-decision-match-profit**。前置为三候选绑定，单场分别产生正利润、零利润和无法结算的记录。发布赛果时核对回调和审计中三个候选的 `match_profit` 为对应数值、零和空。改用离线候选账本重复，核对同一发布路径。

## 按赛事阶段选策

**paper-enjure-stage-rounds**。配置阶段 `enjure` 后依次结算正赛第 1、2 轮和缺失阶段的场次。核对切入候选不重置轮次，回主策略后重开轮次，资格赛选择自有负利润并恢复时也能重开轮次。离线回放按轮次日志时间更新阶段。

**paper-replay-serve-role**。用回放盘口构建二元 instrument，写入客方首局发球与第一盘 `1-2`。核对 `serve_gate(serve=false)` 保留作客方的 NO 腿。

**paper-replay-short-set**。输入目录同时提供 PM 分类 `atp` 和 Next Gen 赛事名，核对 OE 行情腿供策略按四局制读比分，PM binding 仍按 `atp` 匹配。
