# Paper Execution 详细设计

> **定位**：本文是 Polymarket 本地 paper 交易机制的设计真理源。
> 选型理由和历史只记在 `docs/arbitrage/refactor.md`，配置字段只记在
> `architectures/_cross-cutting/configuration.md`。

## 1. 目标与边界

Paper 模式不绕过 NautilusTrader 执行链，也不把伪造持仓写进 NT Cache。
它用本地服务替换 **Polymarket 私有执行服务端**，让现有
`PolymarketExecutionClient` 继续负责签名、提交、USER WS 回执、账户状态、
Risk、Portfolio 和周期 reconcile。

| 路径 | paper 模式的数据源 |
|---|---|
| PM discovery / Gamma | 真实公开服务 |
| PM market WS / OBD | 真实公开服务 |
| PMSPORTS / OE / SE data | 原配置的真实数据源 |
| PM order/cancel/open-orders/trades/balance/positions | 本地 paper 服务 |
| PM USER WS | 本地 paper 服务 |
| merge/redeem/claim | 强制关闭 |
| OE/SE execution client | 按原配置注册；paper 不改变其它 venue 的运行行为 |

本地服务只允许绑定 `127.0.0.1` 或 `localhost`；它不校验 API 签名，
因此不能暴露到局域网或公网。

## 2. 组件与数据流

```mermaid
flowchart LR
  PMDATA["PM 真实 market WS / Gamma"] --> NODE["arb_node\nData + Strategy + Risk"]
  PMDATA -->|按存在的 LIVE token 动态订阅| PAPER["localhost paper service"]
  NODE -->|signed order HTTP| PAPER["localhost paper service"]
  PAPER -->|USER WS order/trade| NODE
  NODE -->|open order / position reconcile| PAPER
  PAPER --> DB[(SQLite)]
  PAPER -->|metadata 白名单公开查询| PMCLOB["PM 公开 CLOB"]
```

- `launchers/polymarket_paper_server.py`：独立进程入口，先于 arb node 启动。
- `PolymarketPaperExchange`：HTTP/USER WS 协议、订单状态机和 Market WS 逐帧撮合。
- `PaperStore`：SQLite 权威账本，持久化订单、成交、现金和仓位。
- 原 `ArbPolymarketExecutionClient`：连到本地 HTTP/USER WS，其余生命周期不变。

PM SDK 使用进程级共享 HTTP client，DataClient 与 ExecClient 不能各自设置一套
transport。Paper 节点保留 `venues.polymarket.proxy_url` 作为共享 client 的默认真实 PM
出口，同时给 `http://127.0.0.1` 和 `http://localhost` 安装强制直连 transport；ExecClient
自己的 USER WS 与 Data API 也对 localhost 直连。这样真实 discovery/OBD/CLOB 读取仍按
配置走代理，本地私有执行不会误发往代理。Paper 服务访问真实 Market WS 和公开 metadata
时也显式复用同一个 PM proxy；未配置时直连，任何一层都不读取环境代理。

Paper 服务作为唯一执行真值，所以 NT 周期 reconcile 保持开启。
重启 arb node 后，open-order 和 position report 会从 SQLite 恢复到 NT；不会与
本地 Cache 造假发生双真值冲突。

## 3. 协议面

### 3.1 私有执行端点

服务实现现有 `py_clob_client_v2` / adapter 会访问的子集：

- `POST /order`, `POST /orders`；
- `DELETE /order`, `/orders`, `/cancel-all`, `/cancel-market-orders`；
- `GET /data/order/{id}`, `/data/orders`, `/data/trades`；
- `GET /balance-allowance`, `/v2/positions`；后者按生产 Data API v2 返回
  `{data,pagination}`，接受 `status=OPEN|CLOSED` 与 `cursor`，paper 当前 CLOSED 视图为空；
- `POST /paper/order-metadata`（仅本地审计 metadata 回写）；
- `GET /ws/user` WebSocket。

本地订单 ID 是对完整 POST payload 的确定性 hash，重试同一 payload 是幂等的。
真实模式会在 POST 前索引 CLOB order hash；paper 模式必须等 POST 回执的
本地 ID 再建立 `client_order_id ↔ venue_order_id` 映射，避免两种 ID 冲突。

USER WS 发送 adapter 已有 schema 能解码的 `order` PLACEMENT/CANCELLATION 和
`trade` CONFIRMED 消息。HTTP 回执先于延迟的 WS 事件；即使 WS 抢先，
现有 ack waiter 也会等待 HTTP 建立 ID 映射。

真实 PM USER channel 可以在无订单/成交时长期没有业务消息；本地 paper USER WS 的 ping/pong
只证明本地连接存活。因此 paper ExecClient 禁用“业务消息静默 300 秒即重连”的 idle timeout，
仍保留底层 WebSocket 断线/错误后的正常重连。Live 模式继续使用原 300 秒判据。

签名后的 PM 请求本身不携带 NT Order tags。Paper ExecClient 在订单 HTTP 成功并取得
venue order ID 后，向本地 metadata 端点回写 `client_order_id/pair_id/opportunity_id/leg_key`、
`origin/intent`、instrument/outcome/selection role、下单比分及提交时间。该回写失败只告警，
不得把已经接受的订单改判为失败。SQLite 启动时以可空列原地迁移旧库；旧订单没有正面证据的
字段保持空，不能猜测。

### 3.2 只读公开代理

构单 SDK 会相对 `base_url_http` 查询 version/tick/fee/neg-risk/market metadata。
因为 paper 模式把该 base URL 指向 localhost，本地服务只白名单代理：

`/version`, `/time`, `/tick-size`, `/neg-risk`, `/fee-rate`,
`/markets-by-token/`, `/clob-markets/`, `/book`。

任何非白名单 GET 返回 404；任何私有写请求都没有转发真实 PM 的路径。
这些公开白名单请求按 `venues.polymarket.proxy_url` 访问真实 PM；matcher 的 Market WS 也
使用同一 proxy，避免 paper 服务与节点公开行情因出口不同而出现可达性差异。

## 4. 撮合与账本语义

V1 模型由真实 PM Market WS 的每个有效业务帧驱动，不复制 L2 队列：

- 新 token 下单前动态订阅并等待初始 book，避免用未知盘口接单；最后一张 LIVE 订单终止后退订；
- 从初始 `book` 建立 token 级 bid/ask 全量价位表，后续 `price_change` 按
  `side/price/size` 增量更新并重算 best quote；`best_bid/best_ask` 是可选便利字段，
  缺失时不得丢弃业务帧，删除最优档后必须自然露出下一档；
- 从开始等待初始 book 到订单写入 SQLite 的 placement 临界窗口，对 token 的订阅持有
  引用计数；初始 book 触发撮合时即使账本尚无 LIVE 订单也不得退订。并发 placement 全部
  结束且确实没有 LIVE 订单后才可退订；
- 同一 binary market 的消息可能顺带携带未订阅的对手 token 盘口。该偶得盘口不代表
  对手 token 已订阅；若之后要在该 token 下单，必须清掉偶得快照、显式订阅并等待新的
  初始 book；
- BUY 在 `best ask <= limit`、SELL 在 `best bid >= limit` 时全量成交；
- 提交当下已交叉记为 taker，成交价取当时真实对手 best quote；
- 已驻留订单被后续任一帧触及时记为 maker，成交价固定为该订单自己的 limit；即使下一帧
  立刻回撤，前一帧已经产生的成交也不会被漏掉或撤销；
- `bid <= 0`、`ask <= 0` 或 `bid >= ask` 的双边异常帧不更新撮合盘口；
- FAK/FOK/IOC 未立即交叉则撤单；
- post-only 提交时若交叉则拒绝；
- V1 不模拟排队位置、可见深度消耗或部分成交。

撮合路径不轮询 REST `/book`。该端点仍在只读公开白名单中，只为了兼容现有 SDK 的公开
查询；它不是 paper matcher 的行情源。

接单前预留未成交 BUY 的限价名义额和未成交 SELL 的仓位数量，
超出本地现金/仓位则拒绝。成交与订单终态、现金、成本和仓位在同一
SQLite 事务内更新。当前 paper 成交回执费率为 0；NT 仍会按 instrument
的费率语义处理收到的 fill。

市场元数据/盘口查询发生在异步网络等待中，随后必须在进程内 placement lock 下重新检查
幂等 ID 与可用现金/仓位并立即写入订单。锁内不做网络 I/O，保证并发 submit 不会同时看到
同一笔可用额并超额预占。

## 5. 启动、停止与重置

运行时依赖随 `polymarket` extra 安装：`py-clob-client-v2` 负责原有构单/签名，
`aiohttp` 负责 localhost HTTP/USER WS 服务；SQLite 使用 Python 标准库，无独立服务或
数据库包。已有全量开发环境无需额外手工安装，新环境应先同步 `polymarket` extra。

1. 在 `arb_config.json` 设 `execution.mode="paper"`。
2. 启动本地服务：
   `.venv/bin/python launchers/polymarket_paper_server.py --config arb_config.json`。
3. 确认服务已启动后，另一进程启动
   `.venv/bin/python launchers/arb_node.py --config arb_config.json`。

SQLite 文件默认是可恢复账本；`starting_balance` 只在新数据库第一次创建时生效。
`execution.paper.reset=false`（默认）时，服务重启继续使用原账本。设为 `true` 时，paper
server 每次启动、建立 SQLite 连接前删除 `database_path` 及其 `-wal/-shm`，随后以
`starting_balance` 创建空账本；该模式用于让一次运行与一次审计数据严格对齐。启动前必须
先停止旧 paper server，避免两个进程分别持有被删除前后的账本。该开关只影响 paper
本地账本，不改变真实 PM 行情、OE/SE execution 或 arb node。

回溯分析使用 `scripts/arbitrage_audit/export_paper_execution.py`，输出“订单明细”、
“Pair汇总”、“类型汇总”和“说明”四个 sheet；订单类型统一展示为 `origin/intent`。
旧版账本可先用 `enrich_paper_execution_from_log.py` 从 NT `OrderInitialized` 与 execution
session 映射回填，不匹配的字段仍留空。导出读取 SQLite 一致性快照，不把 Excel 作为账本真值。
如需撤单现场，先由 `audit_nohup_orders.py` 生成日志审计 JSON，再以 `--audit-json` 传给导出器；
导出器按 `client_order_id` 合并 `OrderCanceled` 前最近一次策略可见盘口和最近一条比分。
日志没有比分或盘口时字段保持为空，不用撤单后的状态倒推。
同一审计 JSON 也提供首次 `OrderFilled` 前最近一条比分和盘号；未成交订单对应字段为空。

## 6. 安全不变量

- 运行模式与启用条件见 [配置 §3.1](../_cross-cutting/configuration.md#31-execution-mode)。
- paper host 只允许 localhost，端口/初始余额 fail-fast 校验。
- `paper.reset` 默认关闭；显式开启时每次 paper server 启动都会永久清空旧本地账本。
- paper node 保留全部 enabled venue 的 ExecutionClient 与 DataClient，只替换 PM 私有执行端点。
- paper 跳过 geoblock 检查，但仅因私有执行目标是 localhost；公开数据路径不变。
- paper 无条件禁用 `PolymarketSettlement`，即使 cleanup 和真实链上凭证都存在。
- 原 action 级 `place_bets.simulation` 已删除。Strategy 始终产生真实 NT
  `ExecutionPlan`；是 launcher/execution 模式决定进本地服务还是真实 venue。

## 7. 验收边界

离线用例覆盖：真实 `py_clob_client_v2.ClobClient` 的 submit/open-orders/cancel/order/trades
协议往返、
可成交单的账本/USER WS/REST trade schema、驻留单由 WS 后续瞬时交叉且按自身限价成交、
初始 book 到订单落账期间不误退订、缺少可选 best quote 的逐档增量仍能触发成交、删除最优档
后正确切换下一档、偶得对手 token 盘口不冒充有效订阅、
FAK 未成交撤单、资金与仓位预留、并发预占、重试幂等、paper 路由、共享 PM proxy 下的
localhost 直连、异常交叉帧丢弃、paper USER WS 无业务消息不触发 idle 重连、其它 venue
execution 保持注册、settlement 强制关闭。

还需在不发真单的 paper 运行中验收专属日志链：HTTP submit → USER WS →
`PAPER_MARKET_WS` / `PAPER_MATCH` → `OrderAccepted/OrderFilled` → Cache/Portfolio → 周期
reconcile。仅有这条路径实际执行后，
才能声称完整 paper node 可用。

## 8. 实盘与模拟并跑

`live|paper` 由同一运行节点启动。公共路由在价格预处理后为并跑模拟读取同帧盘口、比分和价格状态。盘口触发策略评估的门槛仍沿用路由设置，驻留模拟单也消费未触发策略评估的盘口帧。实盘按 [Strategy §3.3.1](../strategy/architecture.md#331-动态策略绑定2026-12-12已实现) 路由。

- 每个候选策略有独立的进程内 SQLite 模拟资金账本，余额跨当前运行的比赛共享。模拟订单和持仓只由进程内撮合更新。策略侧复用订单取整、概率与单场盈亏门控。模拟执行支持 PM 订单，包含其他 venue 执行腿的计划会整组跳过。OE/SE 报价仍可作为策略输入。
- `runtime_prior=false` 时所有候选都自己模拟。`true` 时，当前实盘策略按 pair 和策略检查模拟挂单及仓位。只要还有一项，该场该策略继续完整模拟，期间的实盘成交不进入对照账本。两项都清空后，后续实盘成交可进入对照，下一轮评估采用实盘来源。此前跳过的实盘成交不回补。换下实盘后，该策略恢复独立模拟。账户资金、订单、仓位各自留在原账户。
- 模拟成交沿用 §4 的触价规则，taker 手续费使用 instrument 的费率和 PM 成交费公式。实盘成交按订单和成交 ID 去重，使用回报中的手续费。
- 可信终场与胜方齐备后，按 PM 方向兑付模拟仓位、释放挂单预留并记录 `Paper comparison result`。每场每策略包含 `paper_pnl`、`live_pnl` 和 `total_pnl`。实盘列统计本进程收到的 PM 成交。卖出超过已记录的份数时，将该场实盘列与合计留空。提前清理时撤掉模拟挂单，未结算仓位保留至收到结果或进程结束。
- 进程重启时模拟账户按初始余额创建。独立 paper 服务的 `host`、`port`、`database_path` 和 `reset` 用于该服务自身。并跑结果从运行日志读取。

### 8.1 并跑统计与动态选策（2026-12-17，已实现）

- 每场从所有匹配 binding 收集候选，按 `strategy_id` 去重。同一策略共用一个模拟账户，同一市场的同帧只评估一次。仅通过 `switch_strategy` 引用的接管策略不加入模拟候选。
- Router 收到 Matching 的 `MatchOutcome` 后保存 PM 赛事分类，交给 Paper。Paper 按 `game_id` 串行处理该场各市场的行情、成交和终场任务。终场汇齐各市场后才发布统计。同一场只入账一次，多个终场事件按接收顺序提交统计及触发选策。Matching 可以在发布结果后继续 eviction。
- Paper 按策略合并同场各市场的含费净利润，再更新全局累计利润和胜负场。正值为胜，负值为负，零利润不计胜负。无法完整核算的候选跳过该场。利润按六位小数入账。`runtime_prior` 继续按 §8 的成交来源规则确定是否纳入实盘成交。
- Paper 同时为各动态 binding 计算换策后的累计利润和胜负场。换策成功时推进对应 binding 的轮次并清零这两项。有模拟挂单或持仓的比赛留在原轮次。仅在 `runtime_prior=true` 时，实盘在途订单、挂单或持仓也会延后该场进入新轮次。相关订单和仓位清空后，从下一次调度且轮次检查通过的评估进入最新轮次，并以此前累计净现金流为基线。终场只把当前轮次的增量计入该 binding 的轮次统计。
- Paper 将只读快照交给 Router。各 decision 共用策略总累计，并通过自身 scope 读取轮次视图。快照也提供 `match_profit`，即本场候选费后利润，明确无成交且核算完整时为零，无法核算或没有候选结算记录时为 `None`。Router 交回实际换策的 scope。统计随 Paper 的进程内生命周期保留，终场回收该场的临时轮次与结算状态，场次去重记录保留到进程退出。
- 按阶段的 `enjure` 以 binding 和赛事阶段共同索引独立轮次。Paper 先入账，再按 decision 的重开信号推进该阶段轮次。选择候选策略时继续累计原轮次。结果审计包含 `tournament_stage` 与 `reset_round`。离线回放从 Discovery 日志按时间读取已确认的阶段，旧日志中的缺失阶段归「其它」。

- 启用 [按场选策](../strategy/architecture.md#331-动态策略绑定2026-12-12已实现) 的首轮信号版时，Router 将首次赛中评估交给该场现有队列，忙时也入队一次。Paper 在各候选的正常评估中读取策略树的买单计划，再一次回传所有候选的信号。记录计划时尚未执行该计划的模拟风控和撮合。Router 复用回传的计划特征完成选策；本帧在 Paper 中只评估一次。离线回放同样从这一帧的候选策略树读取计划特征。

**审计与离线回放**

- 在线 Paper 写出接单、撤单、成交、市场费率及逐市场结算记录。`Paper decision input:` 记录结算后的候选统计、当前轮次及该场进入轮次时的现金流基线。`Paper decision result:` 记录本轮决策前后的策略 ID 和 `enjure` 命中的规则，即使策略保留也记录。Router 的评估日志另含当时实际路由到的策略及接管状态。
- `replay_strategy_log.py --export-logged-paper-audit <输出.jsonl>` 按原日志顺序提取在线记录。用不同配置重新模拟时，按历史事件运行各候选，终场按胜负及含费现金流入账，复用在线 Paper 的轮次统计，再用快照调用 decision。可用 `--decision-audit <输出.json>` 保存候选订单、结算和决策记录。
- 离线候选回放支持 `runtime_prior=false`，沿用逐市场独立余额，以日志盘口、公开成交与比分近似撮合。线上各策略跨场共用账户余额，因此离线无法复现跨场资金占用。依次从市场日志、pair catalog 的 `taker_fee_rate`、显式 `--assume-pm-taker-fee` 取 PM 费率。即时成交缺少费率或日志中费率变化时停止。接管仅作用于所选策略的回放账本，独立候选仍按各自策略模拟，参见 [策略接管](../strategy/architecture.md#配置-switch_strategy-时的换策)。订单成交终态树暂不支持。
- 离线提交先取得模拟接单结果并登记订单 ID，再按提交顺序应用本批已接单的后处理，最后同步策略缓存。即时成交由提交时的盘口决定。未成交的 IOC/FAK/FOK 在推进历史帧前撤销，GTC 挂单由后续行情驱动。批内后续订单被拒时仍完成前面已接单的后处理。策略缓存按订单接单、成交、撤销的变更更新，只有成交时重读仓位。
- 网球回放的二元报价以 `yes/home`、`no/away` 构建 instrument，使 `serve_gate` 能用日志重建的首局发球方和比分判断当前发球方。比赛目录的赛事名随 instrument 供计分规则读取，PM 分类继续用于 binding。

### 8.2 公开成交触发模拟挂单（2026-12-18，已实现）

并跑 Paper 随配对订阅 PM token 的原生 `TradeTick`，同 token 只订一次，最后一个引用移除时退订。行情接收端的限流见 [Data 架构](../data/architecture.md#pm-公开成交帧限流)。成交帧只驱动模拟驻留单撮合与已有成交回调。

Paper 消费 DataClient 已生成两腿视图的内部成交帧，按订单的 `InstrumentId` 取对应成交视图。

- 盘口与命中挂单的成交按送达 Paper 的顺序进入同一场次队列。场次忙时盘口仍可跳过；公开成交先检查当时已生效的挂单，命中则照常排队。同一模拟订单已有待执行撮合时，保留最早命中的一帧。
- 挂单生效后的同 token 主动 SELL 在成交价 ≤ BUY 限价时触发，主动 BUY 在成交价 ≥ SELL 限价时触发。互补视图由 DataClient 生成，例如主动 BUY NO @ 0.60 可以触及 BUY YES @ 0.40。PM 事件时间早于挂单所在毫秒，或本地接收时间不晚于挂单生效时间的帧均跳过。队列执行时检查原订单仍有效，绑定仓位的订单还检查原仓位仍存在。卖单数量已在接单时预留。触价条件只在入队时检查，执行时按挂单限价记 maker 成交。
- 先处理成交则后续撤单自然跳过已成交订单。先处理撤单则后到的成交只匹配仍有效的挂单。提交时的即时撮合、post-only 和 IOC 继续按盘口执行。独立 Paper 服务和只有盘口的旧日志回放沿用 §4 的原有规则。
- 并跑 Paper 在成交帧通过订阅和终场检查后写出 `Paper trade frame:` JSON 日志。场次正忙或在线没有可撮合挂单时也记录，供不同配置的离线回放使用。字段包含 pair、到达 Paper 的时刻、交易所事件时间、本地接收时间，以及每腿的 InstrumentId、outcome、价格和主动方向。DataClient 的发布前过滤与合并见 [Data 架构](../data/architecture.md#pm-公开成交帧限流)。
- `paper.market()` 接受仅用于撮合的盘口时，`Paper market frame:` 记录 pair、到达时刻与 PM 各腿的 outcome、买一和卖一。连续相同的快照只记一次，遇到策略评估后重新建立去重基准，避免评估帧更新过盘口后漏记回到先前报价的帧。
- 模拟下单直接用原始整数 maker / taker 金额的比值计算限价，份数再按百万单位换算，避免恰好触及限价时因两次单位换算产生浮点误差。
- 离线回放将这些盘口、公开成交、评估、比分和阶段帧按时间归并。同一时刻的两类 Paper 帧按源日志顺序处理。纯撮合盘口只更新模拟撮合盘口并尝试成交，公开成交沿用在线 Paper 的方向、时序与限价判断。回放表记录两类 Paper 帧的读取数量。

并行 Paper 和离线回放按 place_bets.wait_for_legs 决定是否按单腿执行模拟风控。


### 8.3 NT 离线执行（2026-12-28，已实现）

标准离线入口可显式指定 `--nt-execution`，由现有回放驱动比分、价格预处理和策略树，使用 NT `SimulatedExchange` 执行该场 PM 订单。每个市场独立余额。NT 成交和仓位在推进下一帧前同步到策略查询及审计视图。历史盘口缺数量时使用足量的 L1 模拟报价，缺失报价侧用零数量表示。公开成交由 §8.2 的方向、限价和原事件时间逐单判定，经 NT `OrderMatchingEngine.apply_fills` 按挂单限价记 maker 成交。这样保留本地处理顺序，并防止晚到成交撮合在该成交之后才生效的订单。动态离线回放也可启用。每个市场的各候选及实际路由各用独立的 NT 模拟账户。收到当场确认赛果后，先从候选的 NT 兑付成交取回款，再由 §8.1 发布轮次统计和更新选策。动态离线支持 `runtime_prior=false`。在线 Paper 的原生后端见 §8.4。

`PolymarketBacktestFee` 从合约读取 PM taker 费率并复用 PM 费用公式。确认赛果后停止评估，使用 `InstrumentClose` 和每腿 0/1 价格兑付，到期兑付免交易费。回放 JSON 继续保留兑付前的余额和仓位，原生兑付金额另记 `settlement_payout`。缺少确认结果时该值为空。


### 8.4 在线 Paper 的 NT 后端（2026-12-28，离线验证）

`execution.mode: "live|paper"` 时可用 `execution.paper.native_execution: true` 选择 NT 模拟后端。默认仍使用项目的 Paper 模拟交易所。每个候选策略拥有私有的 NT 模拟账户、Cache 和 Portfolio。同一候选的所有比赛共享其余额。并跑层继续负责逐场队列、策略评估、轮次统计及 `runtime_prior` 接替。

盘口使用 L1。公开成交仍按 §8.2 逐单准入，NT 按订单限价入账。提交前检查本候选的余额和已挂单资金预留，卖单检查对应 token 的持仓与预留。终场按确认赛果写入每腿兑付价格，再让 NT 撤销挂单和免手续费兑付。匹配引擎与原生缓存的历史订单保留到模拟账户关闭。
