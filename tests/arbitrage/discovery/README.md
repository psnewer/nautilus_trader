# discovery 测试

覆盖**市场发现**capability,涵盖:
- Step 1 InstrumentProvider(PM 用上游 + OE/SE 自写)—— `refactor.md §5.1` / `architectures/sharpexch/architecture.md`
- Step 2 周期发现已迁回 DataClient 原生 `_update_instruments`—— `refactor.md §5.2.3/#59`
- 锁定决定: Q1 (InstrumentId 命名) / Q3 (refresh_interval mutable) / Q4 (单 venue 失败) / Q6 (NT 持久化) / Q8 (调度归 Refresher) / Q9 (异构 instrument 归一)

> **#59(slice A)架构反转**:`InstrumentRefresher` Actor 与 `InstrumentsRefreshed` 事件已退役删除。周期发现迁回 **DataClient 原生 `_update_instruments`**(PM 上游已自带,arb factory 补 `load_all=True`;OE/SE 自写 DataClient 各自维护 `_send_all_instruments_to_data_engine` + `_update_instruments` task;PMSPORTS data-only client 同形首抓 + 周期重抓)。Matching 不再订 discovery 事件,而是 timer 读 cache。旧 refresher 相关 skipped 测试/README 条目不再作为当前验收。
> **2026-06-29 overnight 修;2026-07-10 SE 对齐**:PM/OE/SE DataClient 的 `_update_instruments` 每轮单独吞普通异常并继续下一轮,避免一次断网 / DNS / Playwright `goto` / SE context CSRF 暂未就绪杀死整个 60min 周期 discovery task。验收落在 PM/OE/SE adapter 测试: `test_update_instruments_continues_after_provider_error` / `test_connect_initial_load_failure_still_starts_periodic_retry`。
> **2026-07-02 venue/data-source keyed context**:PM/OE/SE Data factory 只从 `ArbContext` keyed map 读取 discovery/session/alias 相关配置并回写 `instrument_provider_by_venue`;PMSPORTS factory 只读取 `target_competitions_by_data_source["PMSPORTS"]` / `competition_to_sport_by_data_source["PMSPORTS"]`;专属 `pm_*` / `oe_*` / `se_*` ArbContext 字段已删除。验收落在 PM/OE/SE adapter factory 测试。

> **2026-09-24 sport 全量 discovery + competition 分组**：OE/SE 单个 `SportFilter`
> 的 `competitions` 为空时发现该 sport 全部 Match Odds；各 sport 使用自己的过滤列表，不再
> 全局扁平混用。`competition_group_by_sport` 命中时优先覆盖精确 alias，使
> PM/PMSPORTS/OE/SE 的 `info.competition` 进入同一 matching 分组；缺省为空保持旧行为。
> **2026-08-26 source single-flight(#362)**:PM/OE/SE DataClient 的订单簿出口按 `(venue,source_market_id)` 最多保留一个 DataEngine 在途帧；completion 前只合并最新完整快照，断线 CLEAR 作为 barrier。该变化不涉及 Provider 或周期 discovery 行为；DataClient 详细验收分别落在 PM/OE/SE adapter README，共享状态机见 `tests/unit_tests/live/test_market_frame.py`。
> **2026-08-26 空 runner 清盘(#363)**:OE/SE 完整 runner 快照双边无档时输出单独 CLEAR，不再跳过并遗留 DataEngine 旧盘口；Provider 与周期 discovery 行为不变，验收归 OE/SE adapter README。

**落地状态(2026-07-08)**:发现路径以 adapter DataClient + Provider 测试为准:
- ✅ `test_orbitexch_provider.py`(1.4.a-f:三方向/两方向腿构造、matching info、InstrumentId 含 market+selection、load_all_async 接 mock scraper、空返回不抛)
  - sport 级 competition group 优先于精确 alias；OE/SE factory 不再注入跨 sport 全局 competition filter。
- ✅ `test_orbitexch_discovery_scraper.py`(1.4.i:discovery 独立浏览器注入 document visibility + IntersectionObserver spoof,避免 OE competition 页懒加载只发现首屏 20 场)
- ✅ SE discovery/provider/data 相关测试在 `tests/arbitrage/adapters/sharpexch/` 下维护,覆盖 `sport/details` 分页、Provider、discovery 不登录且等待共享 BrowserContext `CSRF-TOKEN` 后用整轮临时 page-native fetch、price frame 路由与 DataClient 生命周期。
- ⬜ PM Provider 冷启动 / 字段完整度 / API 失败保 cache 需 Gamma/CLOB live smoke 验;不保留 skipped pytest 空壳。
- ⬜ DataClient 原生发现 → cache → matching timer → MatchedPair 的全节点路径仍归上层 e2e/live smoke 验;不再以 Refresher/msgbus 事件作为验收对象。

**2026-08-16 两侧最小 share 修正;2026-06-30 fx 口径校准**:PM 实盘 SELL 拒单证明最小 share 约束两侧，Provider 产物为 `BinaryOption.min_quantity=5`；OE 最小值是 stake 7 GBP,adapter 外部 OE quantity 是 USD stake,Provider 产物 `BettingInstrument.min_notional=Money(7 * arbitrage.fx, USD)`。Risk 组件不维护 venue 常量。

**OE discovery 当前状态**:NT 路径已迁移到 `OrbitExchDiscoveryClient` + `sport/details` API;旧 `OrbitExchScraper` 仅供旧 services 栈使用。OE discovery fetcher 不开 `oe-discovery` 页、不登录、不持锁,等共享 BrowserContext `CSRF-TOKEN`(exec 登录写入)后用 context request 调 `sport/details`;首轮失败 warning 不杀 DataClient(`test_data_factory_provider_wiring.py` 覆盖 fetcher 不开页不登录,`test_data_client_step2.py` 覆盖首轮失败仍启动周期重试)。SE 保持相同的登录边界,但其 discovery IO 已因 Cloudflare/TLS 差异改为整轮临时 page-native fetch。OE `start_ts` 已由 `marketStartTime` / `event.openDate` 解析并用于 NT instrument 时间字段,不写入 `instrument.info`。PM matching info 已由 `ArbPolymarketInstrumentProvider` 经 Gamma `/sports` + `/events/keyset?series_id=...` 写入,不再是旧 enricher seam 待办。

**#35(2026-05-24)Step 2 + PM enricher**:OE DataClient 整体重写 + PM ArbProvider seam(详见 data architecture.md §3)。

**#68(2026-06-07)OE DataClient competition 页订阅模型**:OE OBD 订阅从单 `inplay/highlights` 页改为每 competition 一页;同一 `MatchedPair` 会同时订阅 home/away 两腿,因此 `_ensure_competition_page` 用 `_comp_pages_lock` 防止并发双开同一 competition 页。`tests/arbitrage/adapters/orbitexch/test_data_client_step2.py` 覆盖顺序订阅去重 + 并发订阅去重,并断言 routed price frame / `OrderBookDeltas` publish 计数。live smoke 复验:同一 `2_12803182` competition 只 open 一次,两腿均 subscribed,且出现 `OE price frame routed` + `OE OrderBookDeltas published`;PM proxy 透传修复后已验证双边 OBD 触发 StrategyEvaluator 重评。

**2026-06-07 PM WS base URL 修复**:上游 `PolymarketWebSocketClient` 要求 `base_url_ws=.../ws/`,内部自行拼 `market` / `user`;旧配置沿用 `.../ws/market` 会导致 DataClient / ExecClient 目标变成 `.../ws/marketmarket` / `.../ws/marketuser`。dispatcher 已兼容旧 full endpoint 并统一归一化为 base URL;对应配置测试见 `tests/arbitrage/config/test_dispatcher.py`。

**2026-06-10 PM CLOB V2 SDK 迁移(#97)**:PM factory 统一构造 `py_clob_client_v2.ClobClient`,并注入 DataClient / ExecClient / Provider。discovery/data 侧的验收重点是“启动路径不再导入 V1 `py_clob_client`、Provider/DataClient 可用同一个 V2 client 构造”;提交/查询/撤单 surface 由 PM adapter README `pm-adapter-5.1b` 和 `tests/arbitrage/execution/test_polymarket_client.py::test_polymarket_execution_uses_py_clob_client_v2_surface` 锁定。

**2026-06-10 PM CLOB REST 路由约束(#98;2026-07-23 连接重试补充)**:同一个 `py_clob_client_v2.ClobClient` 现在由 factory 显式配置 `venues.polymarket.proxy_url` 到 CLOB REST transport;共享 `HTTPTransport(retries=1)` 只对 `ConnectError` / `ConnectTimeout` 重试一次。Provider/Discovery 的行为语义不变,只要求发现侧 CLOB 读取与 PM WS/Exec REST 使用同一路由。geoblock 仅作为 PM Execution 真下单 preflight,不阻断 discovery 只读市场发现。验收见 PM adapter README `pm-adapter-2.3b` / `5.1c`。

**2026-07-02 PMSPORTS event anchor(#127,已落地 provider slice)**:`PMSPORTS` 执行公开 Gamma discovery,
产出 `.PMSPORTS` non-tradable synthetic event instruments,供 matching 做 event anchor。PM discovery
保留并继续产出可交易 `.POLYMARKET`;PMSPORTS discovery 不产出可交易腿,也不接 Risk/Execution。详细设计见
`docs/arbitrage/architectures/_cross-cutting/sports-event-anchor.md`。

**2026-07-24 PMSPORTS WS IO(#273)**:仅替换同一 data-only client 的 Sports WS 传输为 NT
pyo3 `WebSocketClient`，并复用 PM 显式代理；Gamma discovery、synthetic anchor 生成及周期刷新
语义不变。验收见 PM adapter README `pm-adapter-sports.state.7`。

## 文件分布

| 文件 | 范围 |
|---|---|
| `../adapters/polymarket/test_arb_provider.py` | PM sports moneyline provider 解析 + matching info 写入 |
| `test_orbitexch_provider.py` | OE Provider 行为(自写,含 Q9 info dict 字段) |
| `../adapters/sharpexch/test_discovery_client.py` / `test_provider.py` | SE 第一阶段 discovery parser + Provider 行为(含 Q9 info dict 字段) |
| `../adapters/sharpexch/test_message_parser.py` / `test_data.py` | SE 第一阶段 price frame parser + runner → `OrderBookDeltas` 纯映射 |

---

## 用例

### discovery-1.1: PM Provider 冷启动加载

**前置**: NT TradingNode 启动,`PolymarketInstrumentProviderConfig` 配置好 PM API key/sport 过滤

**输入**: 调 `provider.load_all_async()`(模拟一次启动加载)

**步骤**:
1. Provider 调 PM Gamma API + CLOB API 拉取活跃市场
2. 把每个 outcome 转成 `BinaryOption` 实例
3. 调 `provider.add(instrument)` 入 Cache

**期望**:
- `cache.instruments(venue=POLYMARKET)` 返回非空列表
- 每个 instrument 是 `BinaryOption` 实例(不是 BettingInstrument)
- InstrumentId 格式严格匹配 `{condition_id}-{token_id}.POLYMARKET`(用 `get_polymarket_instrument_id` helper 验证可逆)

**验收标准**: instrument 列表非空 AND 任取一个 instrument 调 `get_polymarket_condition_id(inst.id)` / `get_polymarket_token_id(inst.id)` 能正确反解。该用例需要真实 Gamma/CLOB 网络与凭证,归 live smoke;不保留 skipped pytest 空壳。

---

### discovery-1.2: PM Provider 字段完整度

**前置**: discovery-1.1 通过

**输入**: 取一个 `BinaryOption` instrument

**期望**: 以下字段非空且符合预期类型
- `price_increment` (Price)
- `size_increment` (Quantity)
- `min_quantity` / `max_quantity`
- `taker_fee` / `maker_fee`(从 Gamma API fee schedule 富化得到)
- `info` dict(用于 §6.4 异构归一,见 Q9 章节)

**验收标准**: 所有 matching 字段非空 AND fee_schedule 富化生效(taker_fee 不为 0)；`min_quantity` 应等于 PM `minimum_order_size`(当前默认 5 shares)，由 `tests/arbitrage/adapters/polymarket/test_parsing_min_size.py::test_parse_polymarket_instrument_sets_two_sided_share_minimum` 锁定。

---

### discovery-1.3: PM Provider API 失败处理

**前置**: 模拟 PM Gamma API 返回 5xx 或超时

**输入**: 调 `load_all_async()`

**期望**:
- 不抛异常(失败被 catch)
- 已加载的 instruments 不被清空
- 日志记录失败
- `cache.instruments(venue=POLYMARKET)` 返回上次成功的快照

**验收标准**: API 异常不污染 Cache 状态

### discovery-1.4.i:OE competition 页懒加载禁用

**前置**:`OrbitExchScraper` 使用独立 Playwright browser 做 discovery,不复用 Data/Exec 登录浏览器。

**输入**: 调 `_setup_stealth()` 初始化 browser context。

**步骤**:
1. 向 context 注入反检测脚本。
2. 同时注入可见性欺骗:固定 `document.hidden=false`、`visibilityState="visible"`、`document.hasFocus()=true`。
3. 拦截 `IntersectionObserver`,让被观察元素立即以 `isIntersecting=true` / `intersectionRatio=1.0` 回调。

**期望**:
- OE competition 页不再只渲染首屏约 20 个 `role="row"`。
- `extract_matches()` 仍沿用原 selector,不新增滚动/分页采集逻辑。

**验收标准**:`test_orbitexch_discovery_scraper.py::test_setup_stealth_installs_visibility_spoof_for_lazy_loaded_rows` 通过;live probe 对 Wimbledon competition 直达页从 20 rows/events 提升到 96 rows/events。

### discovery-1.4.oe:OE 赛事索引发现

**前置/输入**：注入索引和盘口响应，索引包含赛事、重复 ID 和分组标签；配置一项精确赛事筛选。
**步骤/验收**：执行 `discover_events`，确认先发赛事索引 GET，再按赛事 ID POST 盘口，不请求 sport 总盘口列表；
验证独立 sport 筛选、赛事级分页与重复页停机、盘口去重，以及单赛事失败时保留其他结果。
实测仅运行发现组件，核对 GET/POST 路径及返回的赛事和盘口数量，不运行交易节点。
2026-12-16 只读实测：1 次索引 GET、14 次赛事级 POST、0 次 sport 总盘口 POST，解析出 56 个盘口。

### discovery-1.4.se:SE API discovery + Provider

**前置**:SE `POST /customer/api/sport/details?page={n}&size=20` fixture。

**输入**:`events_from_sport_details(payload)` + `SharpExchInstrumentProvider._build_legs(event)`。

**期望**:
- `sport_details_request` 为 Tennis/Wimbledon 构造 `POST /customer/api/sport/details?page=0&size=20`,body `id="2"`。
- `SharpExchDiscoveryClient` 默认不联网;只有显式注入 `sport_details_provider` / `json_fetcher` 时才拉取 payload。
- `json_fetcher` 路径分页请求,直到短页、空页、下一页无新 `marketId`,或 100 页保护上限。
- `SharpExchLiveDataClientFactory` 在 discovery config 存在时注入 browser `json_fetcher_session`;该 session 不登录、不持登录锁,等待共享 BrowserContext 中的 `CSRF-TOKEN` 后创建一张临时 `se-discovery` page,首次导航同源 `sport/details` API URL 建立稳定 origin并等待 Cloudflare 自动结束,不加载 customer SPA。整个 discovery round 的 sport/page POST 分页复用该 page 的原生 fetch,每次请求重读 CSRF,结束或异常均关闭。
- 只保留 `Match Odds` market,按目标 competition 过滤。
- 2 runner 映射 `home/away`;3 runner 映射 `home/draw/away`。
- Provider 产 `BettingInstrument`,venue 为 `SHARPEXCH`,info 含 matching key。
- `min_notional = Money(12, USD)` 作为 SE 第一阶段默认最小 stake。

**验收标准**:`tests/arbitrage/adapters/sharpexch/test_discovery_client.py`、`test_provider.py`、`test_factories.py` 通过;2026-07-01 zero-order probe 实测 `sport/details` 分页返回 242 个 Tennis events,其中 `Men's Wimbledon 2026` 为 64 个。

### discovery-pmsports-anchor.1:PMSPORTS synthetic event instruments(已落地,#127)

**前置**:`data_sources.sports_status.enabled=true`;常规配置可不写 `data_sources` 段,目标
competitions 默认继承 `discovery.polymarket.sports`;dispatcher 写入
`target_competitions_by_data_source["PMSPORTS"]`;只有 PMSPORTS 目标需要和 PM
tradable discovery 分离时,才显式配置 `data_sources.sports_status.sports`。

**输入**:PMSPORTS discovery 拉公开 Gamma `/sports` + `/events/keyset?series_id=...`。

**期望**:
- 每场比赛产出一个 `{game_id}.PMSPORTS` synthetic instrument。
- `instrument.info` 含 `sport/competition/home_team/away_team/game_id`。
- `instrument.info["tradable"] is False` 且 `instrument.info["anchor"] is True`。
- 不产出 `.POLYMARKET` instrument,不写 PM token/order book/min order 字段。

**验收**:
- `tests/arbitrage/adapters/polymarket/test_sports.py::test_sports_provider_builds_non_tradable_anchor_instrument`。
- Cache 可读到 `venue=PMSPORTS` instruments(待 live smoke)。
- Strategy / Risk / Execution 相关测试确认 `.PMSPORTS` 不进入套利流(后续端到端补充)。

---

### discovery-7B.1(slice 7B,#53/#57):PM moneyline provider 写 matching info

**前置**:`ArbPolymarketInstrumentProvider.load_all_async` 走 Gamma `/sports` 取 series/order，再走 `/events/keyset?series_id=...` 游标分页拉内嵌 teams + markets;`_load_moneyline_market` 创建每个 PM token 后补 matching info。

**输入**: PM Gamma event + moneyline market(含 `teams`/`ticker`/`markets[].sportsMarketType=moneyline` / `clobTokenIds` / `outcomes`)。

**期望**:
- `info["sport"]` 来自 `competition_to_sport_by_data_source["PMSPORTS"]`
- `info["competition"]` 使用 PM venue competition alias 标准化后的名字
- `info["competition_raw"]` 保留 Gamma `/sports[].sport` 原值（如 `atp/wta`），即使
  `competition_group_by_sport` 把 matching 分组归并为 `Tennis` 也不丢失
- `home_team` / `away_team` 优先来自 `event["teams"]`,缺失时 fallback title 解析
- `selection_role` 按 moneyline slug + competition ordering + team abbreviation 解析为 `home/draw/away`
- `game_id` 等于 Gamma event `gameId`;`start_ts` 不写入 matching info。

**验收**:`tests/arbitrage/adapters/polymarket/test_arb_provider.py` 覆盖 teams/title 解析、role 解析、`competition_raw` 透传和 `_load_moneyline_market` 写入完整 matching info;完整 Gamma HTTP 路径仍归 live smoke。

### discovery-7B.2(slice 7B,#57):PM series-based discovery 路径

**前置**: `ArbContext.target_competitions_by_data_source["PMSPORTS"] = ["atp"]`(launcher 经 dispatcher 从 `data_sources.sports_status.sports` 或继承的 `cfg.discovery.polymarket.sports[].competitions` 派生)

**输入**: 启动 PM Provider,`ArbPolymarketInstrumentProvider.load_all_async` 原生执行。

**期望**:
- 先调 Gamma `/sports`,按目标 competition 找到 series id 与 ordering。
- 再调 `/events/keyset?series_id={id}&closed=false&active=true&limit=20`，沿
  `next_cursor → after_cursor` 拉完该 series 内嵌 teams + markets；PM/PMSPORTS 共用 helper。
- 任意一页失败或 schema/cursor 非法时，本轮该 series 整体失败，不向 Provider 返回部分 events。
- 只取 `sportsMarketType=moneyline` 主市场生成 PM 可交易 legs;不再走上游 `event_slug_builder` 或全量 `_load_all_using_gamma_markets`。

**验收**:`test_gamma_keyset.py` 锁定分页/失败边界；`_load_moneyline_market` 离线测试锁定
info 写入；完整 Gamma HTTP 路径仍由 live smoke 验。

---

### discovery-2.A.1(slice 8A,#47,#59修订):Provider 回写 ArbContext

**前置**: `node.build()` 已运行,data factory 在 `create` 内回写 `ArbContext.{pm,oe,se}_instrument_provider = provider`

**输入**: launcher `add_actors(node, cfg, pair_registry=...)` 在 build 后调用

**期望**:
- PM `ArbPolymarketLiveDataClientFactory.create` 完成后,`ctx.instrument_provider_by_venue["POLYMARKET"] is provider`(same instance)
- OE `OrbitExchLiveDataClientFactory.create` 完成后,`ctx.instrument_provider_by_venue["ORBITEXCH"] is provider`
- SE `SharpExchLiveDataClientFactory.create` 完成后,`ctx.instrument_provider_by_venue["SHARPEXCH"] is provider`
- launcher `add_actors` 不再构造 InstrumentRefresher;发现周期由各 DataClient 原生 `_update_instruments` 负责。Provider 回写仅作为共享对象/测试/后续 adapter 迁移入口。

**provider 缺失场景**: Data factory 未跑 / discovery 禁用时 provider map 可为空,launcher 不依赖 provider map 决定 actor 数。
**SE 状态**: `SharpExchLiveDataClientFactory` 已回写 keyed provider,并在 discovery config 存在时注入 browser 分页 `json_fetcher`;launcher 仅在 `venues.sharpexch.enabled=true` 时 opt-in 注册 SE factory。

**测试**:provider keyed 回写由 PM/OE/SE adapter factory 测试覆盖;`tests/arbitrage/launchers/test_arb_node.py` 覆盖 add_actors 只装 Matching + Strategy,Web 开启时额外装 WebGateway。

---

### discovery-1.4.g/h(slice 7A,#46):OE Provider aliases 注入

**前置**: `OrbitExchInstrumentProvider(scraper, sport_aliases={...}, competition_aliases={...})` 构造

**输入**: scraper 返一个 MatchEvent(`sport="soccer"`, `competition="Men's Wimbledon 2026"`)

**期望**:
- `info["sport"]` = `sport_aliases.get("soccer", "soccer")` (alias 命中则规范名,否则原值透传)
- `info["competition"]` = `competition_aliases.get("Men's Wimbledon 2026", ...)`
- 无 aliases 参 / 默认 `None` → 原值透传(向后兼容)

**测试**: `test_orbitexch_provider.py` 4 新增(sport alias 命中 / competition alias 命中 / miss 透传 / 无参默认)

---

### discovery-1.4: OE Provider 冷启动加载

**前置**: NT TradingNode 启动 + `PlaywrightBrowserManager` 启动 + 登录态 cookie 已持久化

**输入**: 调 `provider.load_all_async()`

**步骤**:
1. Provider 通过 `browser_manager.create_page("discovery")` 拿专属 page
2. 通过 Playwright 抓取 OE 赛事列表页
3. 解析后,每个 selection 转成 `BettingInstrument`
4. 调 `provider.add(instrument)` 入 Cache

**期望**:
- `cache.instruments(venue=ORBITEXCH)` 返回非空 `BettingInstrument` 列表
- InstrumentId 格式严格匹配 `{market_id}-{selection_id}.ORBITEXCH`
- 配套 helper `get_orbitexch_market_id(inst.id)` / `get_orbitexch_selection_id(inst.id)` 可逆解析
- 默认 `fx=1` 时 `min_notional=7 USD`;非默认 fx 时为 `Money(7 * fx, USD)`(例如 `fx=1.3` → `9.1 USD`),表达 OE 最小 stake 的 USD 口径门控。由 `test_build_legs_sets_orbitexch_min_stake` / `test_build_legs_sets_orbitexch_min_stake_with_fx` 锁定

### discovery-pm-minimum.2 PM 两侧最小 share

- PM `minimum_order_size` 映射为通用 `BinaryOption.min_quantity`。`BinaryOption.min_notional` 保持 None。
- PM parsing 写入 `info.order_size_increment=0.01` 作为两侧下单网格；SELL 使用 `ROUND_DOWN`，BUY 使用 `ROUND_HALF_UP`，Position/fill 仍保留 `size_precision=6` 真值。
- 验收：`tests/arbitrage/adapters/polymarket/test_parsing_min_size.py`。

**验收标准**: instrument 列表非空 AND helper 可逆 AND page name 是 `"discovery"`(不是 `"data"` / `"execution"`)

---

### discovery-1.5: OE Provider info dict 必含 matching key (Q9)

**前置**: discovery-1.4 通过

**输入**: 取一个 OE `BettingInstrument`

**期望**: `instrument.info` dict 必须包含以下 key(全部非空):
- `info["sport"]` (str) —— 运动类型
- `info["competition"]` (str) —— 联赛名
- `info["home_team"]` (str)
- `info["away_team"]` (str)
- `info["selection_role"]` (str: "home" / "draw" / "away")
- `info["binary_market_id"]`：2-way 两个 selection 共用 source market ID；3-way 每个
  selection 的 yes/no 两腿共用 `{source_market_id}:{selection_id}`

**验收标准**: matching key 全部存在且类型正确(`MarketMatchingActor` 跨 venue 归一依赖此)。`start_ts` 是 discovery event / NT instrument 时间字段,不属于 matching info。

**对应章节**: `refactor.md §6.4`

---

### discovery-1.6: OE Provider 与 PM Provider 共享匹配字段

**前置**: discovery-1.1 / 1.4 都通过

**输入**: 任取 PM `BinaryOption` 与 OE `BettingInstrument`

**期望**: 两者的 `info` dict 都含 `sport` / `competition` / `home_team` / `away_team` / `selection_role` key,语义一致(MatchEngine 不需要 isinstance 区分类型即可读)

**验收标准**: 取 matching key 不抛 KeyError;PM/OE/SE `selection_role` 均使用 {"home", "draw", "away"} 语义集合(二元盘不含 draw)。

---

### discovery-1.7: OE Provider 浏览器抓取失败处理

**前置**: 模拟 Playwright page 加载超时 / 元素找不到

**输入**: 调 `load_all_async()`

**期望**:
- 不抛异常
- Cache 不被清空
- 日志记录失败
- 不调 `manager.close()`(失败时不能关 browser,Provider 不拥有 manager 生命周期)

**验收标准**: 失败不污染 Cache 也不破坏 BrowserManager 状态

---

### discovery-2.x: DataClient 原生周期发现

**前置**: 对应 venue/data source enabled,DataClient 已构造 Provider 并接入 DataEngine。

**输入**: DataClient `_connect` 首抓,以及后续 `_update_instruments` 周期任务。

**期望**:
- 首抓和周期重抓都调用 Provider 加载当前 instruments。
- 成功结果经 `_handle_data` 进入 DataEngine/cache,并触发 NT 原生 `on_instrument`。
- 单轮普通异常只记录 warning,下一轮继续;`CancelledError` 仅在组件 stop 时退出。
- MatchingActor 不订 discovery 事件,由 timer 读 cache。

**验收标准**: PM/OE/SE/PMSPORTS 各 adapter 的 DataClient/Provider 测试分别覆盖;全节点链路由 matching/e2e smoke 验证。

## #228:3-way 每 selection 产 yes/no 两腿(2026-07-15)

- `test_orbitexch_provider.py::test_build_legs_three_way`:OE 3-way = 6 条腿((home/draw/away)×(yes/no));合成 no 使用负 selection + null handicap 的非 composite identity，真实 selection 存 `venue_selection_id`，并携带 `claim=no/quote_claim=no/exec_instrument_id`。
- `test_build_legs_two_way_drops_missing_draw`:2-way 只产真实 home/away 两腿，但 claim 统一为 yes/no，且无执行重定向。

### discovery-1.8：源市场与二元市场身份分离(#358)

**前置/输入**：分别构造 OE/SE 2-way 和 3-way Provider event。
**步骤**：检查每条 instrument 的真实 `market_id`、`selection_id` 与
`info.binary_market_id`。
**期望**：2-way 归为一个二元市场；3-way 归为 home/draw/away 三个二元市场，每组
恰含同 selection 的 yes/no；真实 venue market/selection 不被改写。
**验收**：`test_orbitexch_provider.py::{test_build_legs_three_way,test_build_legs_two_way_drops_missing_draw}`、
`tests/arbitrage/adapters/sharpexch/test_provider.py::test_build_legs_three_way_exposes_yes_and_no_legs`
及 `tests/arbitrage/matching/test_actor.py::test_market_book_subscriptions_group_two_way_and_three_way_by_binary_market`。

### discovery-2.1：行情 WS 断线时订阅盘口失效(#359/#360)

**前置**：DataClient 已按 market 订阅并建立 source/page 或 WS-shard routing。**输入**：OE/SE
prices WS `close` / liveness timeout，或 PM native WS 从 `Active` 进入 `Reconnect`。**步骤**：
OE/SE 以 page routing、PM 以断线 `client_id` 的 token routing 确定失效范围，在 reload/重连
恢复前通过 DataEngine market-frame 管道清空对应逻辑市场成员。**期望**：Cache 不保留断线
源的旧赔率，健康 page/WS 分片不受影响；主动 shutdown 不误清。**验收**：OE/SE adapter
README #359、PM adapter `pm-adapter-data.disconnect-clear` 及对应 DataClient 测试。

### discovery-2.2：DataClient 行情热路径订阅判断（#366）

**前置**：PM/OE/SE market 订阅已由 DataEngine 下发。**输入**：连续 runner/delta 行情及断线
CLEAR。**期望**：adapter 自有 `binary_market_id → members` 与首订/最终退订同生命周期；行情
处理只做 O(1) membership 查询，不复制或排序 NT 的完整 custom subscription 集合。
**验收**：三家 adapter README #366 及对应 DataClient tests。

### discovery-2.3：OE 开页前完成 phase 路由（#410）

**前置**：OE competition 页已打开，但其中一个 pair 尚未完成 Matching；或 source market 首次订阅时
正在开页。**输入**：prices WS 先送达带 `marketDefinition.inPlay=false` 的完整首帧，随后订阅才携带
`game_id`。**期望**：未路由帧的明确 phase 证据被有界暂存并在订阅时回放；订阅开页前全部 routing
也已就绪，因此建立 PRE；runner routing 已存在但 `game_id` 尚未建立时仍须暂存。真正缺少 `inPlay`
的帧仍不更新 phase。**验收**：OE adapter README #365 及
`test_data_client_step2.py::{test_market_subscription_replays_unrouted_initial_inplay_observation,test_market_subscription_routes_initial_inplay_frame_after_state_is_ready,test_on_price_frame_missing_inplay_does_not_create_phase}`。

### discovery-2.4：新增 candidate 的 OE 页面赔率准备（#505）

**前置**：Matching 完整扫描相对上一轮新增一个包含 OE 腿的待校验 pair candidate。
**步骤**：校验订阅先注册 source/binary market routing；OE DataClient 对无页执行原 eager open，
对本轮前已经存在的页按 competition 去重 reload，本轮刚 open 的页不重复刷新。
**期望**：open/reload 后的新 market OBD 才解除 Matching 的 fresh-market 等待；该动作不由
周期 discovery 触发。**验收**：matching README `matching-prob-validation.5` 与 OE adapter
README `data-2.page.{9,10}`。

### discovery-paper.1：paper 模式不改变发现/行情路由

**输入**：`execution.mode=paper`。**期望**：PM/PMSPORTS/OE/SE DataClient 与 OE/SE
ExecClient 仍按原配置注册，PM DataClient 的 CLOB HTTP/market WS 不指向 localhost；配置 PM proxy 时，SDK
共享 HTTP client 仍以该 proxy 访问公网，仅 loopback URL 使用直连 mount。
**验收**：`tests/arbitrage/launchers/test_arb_node.py::
test_paper_mode_keeps_live_data_and_routes_only_pm_execution_locally` 和
`tests/arbitrage/execution/test_polymarket_client.py::
test_polymarket_factory_configures_v2_http_proxy`。
## Polymarket Protocol V2 资产发现（#514）

前置为 Gamma 同时返回 `clobTokenIds` 与 `positionIds`。分别输入 `version=v1` 和 `version=v2`，执行归一化并按 outcome 构造 instrument ID。期望使用市场版本对应的资产 ID，V2 数据缺项或非法时跳过。测试入口见 `tests/arbitrage/execution/test_polymarket_client.py` 的 `test_pm_limit_order_signs_and_indexes_correct_market_domain` 和 `test_pm_v2_gamma_does_not_fall_back_to_ctf_token`。

**discovery-flashscore-round**。给 PM Provider 两场同届网球比赛，Flashscore 赛程提供赛前 ID 和同一签表引用。发现刷新后核对签表只请求一次，两场分别按 AA/RI/RN 写入正确列号，下一次发现沿用缓存。另用只配置 ITF 的网球输入确认触发轮次补充，用非网球输入确认无需请求。分别覆盖资格赛两列、128 签正赛前三列、Next Gen 淘汰赛和请求失败；失败时仍发布已发现的 PM instrument。

**discovery-flashscore-tour-finals**。分别输入 ATP Finals、WTA Finals 和 Next Gen Finals 的淘汰签表。确认第一列的半决赛写入 `main_later`，第二列的决赛写入 `final`。仅订阅 WTA 时也确认 Provider 调用轮次补充并写入对应 instrument。小组赛 ID 缺席于淘汰签表时保留轮次缺失。

**discovery-flashscore-semi-finals**。以同一 `Semi-finals` 轮次分别构造第一列的普通正赛，以及第一列和第二列的资格赛。确认普通正赛写入 `main_later`，资格赛两列依次写入 `qualifying_first` 和 `qualifying_later`。
## D-ITF-01 赛事路由回归

输入 Gamma 的 ITF 赛事及同一 `slug` 的原始 PMS 比分帧，两者都有赛事 `id` 且缺 `gameId`。
执行 PM 和 PMSPORTS 发现，再解析比分帧。验收时两个 provider 与比分帧应得到同一个路由键，
且数值相同的原生 `gameId` 路由到另一场。用现有原生 `gameId` 样本复核映射优先级。
