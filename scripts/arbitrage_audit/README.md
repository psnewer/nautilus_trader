# 套利成交审计脚本

这里保存从临时目录迁回的成交审计与 Excel 报表脚本，避免 `/private/tmp` 清理后丢失。

## 文件

- `analyze_arb_fills.py`：从 `nohup.out` / `log.out` 重建成交比分、start price、原生 venue、触发 venue 与 stale window，并包含历史利润/挂单成交性分析入口。
- `convert_trade_report_to_xlsx.py`：把管道分隔的成交报告转换为 Excel。
- `calculate_native_pm_profit.py`：生成原生 PM 腿利润测算页。
- `add_opposite_pm_profit.py`：生成对手 PM 腿利润测算页。
- `scan_final_scores.py`：补充最终比分。
- `append_five_trade_rows_20260924.py`：2026-09-24 五笔成交追加操作的可复现快照。
- `append_harold_mayot_20260926.py`：把 Harold Mayot 54c 订单及“比分门控后 convert 反转”的诊断结论追加到比分报表。
- `audit_nohup_orders.py`：以 `OrderInitialized` 为下单时间锚点，从 `nohup.out` 重建全部订单、下单比分、start price、venue 变化和未成交单最接近限价的 OBD；订单 tag 按 Python 字符串字面量解析，保留 `O'Connell` 等姓名内部撇号。比分通过 `MatchedPair` 对应的 `game_id` 关联，不依赖比分日志中的主客队名称非空，并兼容 pair 使用双打组合简称而 PMS 只输出首位选手的情况；首次成交前无比分且 phase 为 `PRE` 时，成交比分与盘/局均明确写为 `PRE`。PM 仓位对账产生、使用外部订单 ID 的 `Generated inferred OrderFilled`，按 instrument、方向、价格及终态时间关联到最近的有效策略订单。按 prepare 前最新 live Cache 帧（包括因 `pair_in_flight` 跳过 evaluate、但仍已更新 Cache 的行情帧）结合候选 rate 与过滤日志反推 `venue_replace` 前的原生 venue/方向。`start_game` 的 prepare 日志中 `rate=None`，其单腿不经过候选套利腿与 `venue_replace`，因此直接以最终 PM 腿作为规则输入腿。
- `export_live_audit_xlsx.py`：复用既有三表 `live订单明细` 工作簿作为格式模板，把审计 JSON 导出为“汇总 / 订单明细 / 按场归集”，并从同一日志补齐 `origin`、`intent`、`side` 与下单时当前盘去重触发次数比。
- `append_remote_order_detail.py`：把订单审计 JSON 写入独立真实下单明细 sheet，并从下单前的 `ConsecutiveTriggerGate` 历史还原同方向连续触发的前后两个比分；非连续触发订单留空。日志轮转后可用 `--append` 保留旧行，并按 `client_order_id` 去重追加新日志。
- `write_order_audit_sheet.py`：把上述 JSON 写入既有工作簿的“下单汇总/下单明细”页，并移除曾按成交时间错误追加的五行。
- `write_uniform_rule_sheet.py`：把单份 `nohup.out` 中全部已成交/部分成交订单写入“nohup成交_统一规则”页；不按局分过滤，以 `venue_replace` 前方向对应的 PM bid 对比 start price，区分 `start_game`、`convert`、`attitude`、`deviate_convert`、tier pre/post 与 tier ignore；同一比赛重复出现的“未成交-风控拒绝”只保留最早一笔，其他订单状态不去重。历史日志启用 `convert=true` 时须传 `--venue-replace-convert`。缺原始方向时留空并标注无法确认，不再用最终方向兜底。追加模式同时兼容旧 34 列报表和带 pre/post、官方赛果的 38 列总盘。推断赛果时只统计已完成盘，不把日志末尾仍在进行的当前盘计作盘胜负。
- `recalculate_reverse_profit.py`：针对既有低级别赛事样本，分别重算“原始腿取反”和“实际下单方向取反”；价格优先使用下单时目标方向的直接 PM bid，仅在该 bid 缺失时使用 `1 - 对向 ask`，不应用 spread。
- `recalculate_current_rule_directions.py`：按当前 `venue_replace` 优先级重放历史订单方向；原生 venue 优先取审计 JSON，低级别赛事优先取日志中的 OE competition。旧日志缺失时会显式标记从历史 action / position 元数据回退，避免把推断当成事实。
- `rebuild_strategy_profit_workbook.py`：使用事先缓存的 Polymarket 官方 market 元数据重建全量订单的低级别分类与官方结算胜方，并同步重算 tier pre/post 方向、无 spread 利润、spread=0.05 利润及分类汇总。胜方以 market token `winner` 为准，并校验 token outcome 与 pair 选手顺序；官方尚未结算的订单写入方向明细，但暂不纳入利润。总盘排除风控拒绝单，同场只计一笔并按“已成交 > 部分成交 > 其它状态”优先保留。该脚本不主动联网，并在工作簿中写入分类来源与重算口径。
- `unify_simulation_log.py`：解析 `PlaceBets[simulation]`，关联同一 pair 最近的比分、start price、PM/OE OBD 与连续触发原腿，输出原始触发、逐场归并和口径说明三个 sheet。运行时传入日志、工作簿和 `--sheet-suffix`，可用 `--output` 另存；同名的三个 simulation sheet 会重建，其他 sheet 保留。
- `add_simulation_settlement.py`：在 simulation 报表中按“每场首条模拟单”补充胜负、毛利润、手续费与净利润；重复 simulation 触发不重复计单。
- `apply_sim_price_cap.py`：在 simulation 首单结算基础上应用价格上限，分别生成纳入结算和被价格风控排除的明细 sheet。
- `replay_simulation_venue_replace.py`：以 simulation 原始触发为输入，按当前 `VenueReplaceAction` 优先级回放 `convert → attitude → deviate_convert`（不启用 tier 转换），在最终 PM ask 上应用价格上限，并按 pair 选择首个真正合格机会计算胜负和利润。
- `replay_all_venue_replace.py`：合并历史 `draw|win` 标准化信号与后续 simulation 新增场次，统一回放 `convert/attitude/deviate_convert`，在反转后的 PM ask 上应用价格上限，输出全量逐场明细及按动作拆分的胜负、毛利、手续费和净利润；同时保留 `deviate_convert` 无上限及 `1.2≤bid/start≤1.3` 两种口径，并对后者按低级别、非低级别、等级未分类及动作交叉汇总。
- `compare_fixed_replay_reversals.py`：固定既有 `draw_win真实回放` 的每场首个有效信号，不重新选择连续触发机会；从同时间日志帧补齐原腿 venue、双方 PM 报价与最近 start price，在完全相同的256条信号上配对比较“不反转”和 `convert/attitude/deviate_convert(1.2–1.3)`，并分别应用最终 PM ask 上限与手续费。
- `replay_strategy_log.py`：直接解析 `nohup.out` 的 MatchedPair、OBD、gameId 比分、phase 与已校验 first_serve，按日志时间统一回放。比分/phase 先经过生产 `SportsGameDataProcessor` 的订阅通道变化判定并写入 `SportsGameStateStore` / `SportsPhaseStore`，策略评估以日志中的 `Strategy evaluate scheduled` 为真实异步锚点；再用指定 JSON 配置执行生产 `evaluate_tree_to_plan`，无最终 `ExecutionPlan` 的连续触发记录分支会继续查找后续下单分支。可用 `--pair-catalog` 精确限定 ATP/WTA 等集合，并恢复 `first_price`、`start_price` 与严格 `1.0 < sum < 1.02` 的 trend 更新；生产日志已有 `Start price captured/updated at draw` 时按原时间优先复用该完整状态，缺失时才从行情与 phase 重建。由于 scheduled 快照不能完整表达生产 live Cache 的趋势基准，同次生产评估已有 `TrendGate outcome/direction` 日志时优先用其校准方向，缺失或冲突时才回退盘口快照重建；合成 PM instrument 同步生产 `min_quantity` 份数口径，缺市场数据时默认 5 shares。PM 执行计划不另写撮合器，逐场建立现有 `PolymarketPaperExchange` / `PaperStore`，只把 PM bid/ask 行情帧注入 `_on_market_prices`，复用正式 paper 的挂单、触价全成、撤单、余额和仓位语义；paper 现金与当前仓位按生产 Portfolio 公式还原 outcome exposure，并直接调用生产 `ArbitrageLiveRiskEngine._check_profit_gates` 执行 `match_tp/match_sl`（含 recovery 例外），概率门控仍按同一配置重建。每笔套利订单在计划形成时从同一个 `ConsecutiveTriggerStore` 固化当前盘 YES:NO 去重触发次数；实际命中 `trigger_count(when="current_draw")` 时复用完整比分历史的严格平局截止，普通 OBD 分支统计当前盘全部历史，无有效比分或零触发时留空。Excel 只展示 `origin=in_game` 的 BUY/SELL 生命周期。反事实回放默认不复用旧配置执行产生的 `pair_in_flight` 跳帧；与实盘逐帧对照时必须显式传 `--use-historical-pair-in-flight`。日志缺 L2 队列、部分成交与完整 NT 异步命令队列，因此 paper 模拟成交不等于实盘成交。

`replay_strategy_log.py` 的 `--pair-catalog` 可在同一次回放中同时纳入 ATP 与 WTA；每场按 catalog 的原始 `competition` 执行当前配置树，Excel 使用通用赛中订单标题并展示全部已纳入 pair。

动态 binding 启用 `pacify` 时，主路径按首次赛中评估锁定场次归属，并在动态选策审计中记录评估路由。场次锁定规则见 [Strategy §3.3.1](../../docs/arbitrage/architectures/strategy/architecture.md#331-动态策略绑定2026-12-12已实现)。

旧日志中途接入的场次若缺少赛前 `first_price` 和实盘平局价格记录，回放在新的非零平局比分到达时用此前最近的日志盘口重建 `start_price`，并执行相同的赛中阶段与报价完整性校验。

这些脚本源自一次性审计，仍保留当次报告日期、桌面文件名和 `/private/tmp` 输入路径。再次运行前必须先检查文件顶部的路径常量；脚本不包含凭证，也不会主动连接远端或下单。新写的可复用审计脚本应在本回合结束前保存到本目录，`/private/tmp` 仅存日志、缓存和中间产物。
新日志的 `Trend price updated` 提供趋势基准更新，`Paper market frame` 提供纯撮合盘口，`Paper trade frame` 提供公开成交。回放用 `request_id` 关联历史忙帧，旧日志继续按时间关联。按旧版逐腿 `TrendGate` 记录推断 venue 的 Excel 审计依赖历史日志或 DEBUG 明细。
