# matching 测试

覆盖**市场匹配**capability(Step 3)。

对应章节: `refactor.md §5.3, §6.4`;详细设计 `architectures/matching/architecture.md`;**#34** 修正 pair_id 来源

**落地状态(2026-07-02)**:`src/arbitrage/matching/{events,normalizer,engine,actor}.py` + `src/arbitrage/common/pair_registry.py` 全落:
- ✅ `test_pair_registry.py`(9:register/get/unregister/同 pair 覆盖/隔离/pair→legs 反查 + #127 anchor ids 分槽登记/覆盖)
- ✅ `test_matched_pair_event.py`(8:Data 子类、anchor/tradable/venue 字段、keyed venue map 主通路、dict roundtrip、旧 pm/oe payload 不回填主字段、旧 payload 即使带后缀也不推断主字段、Arrow map roundtrip、`PairEvicted` roundtrip)
- ✅ `test_normalizer.py`(7:`normalize_team_name` + `events_from_instruments` 反推/分组/Venue Registry 后缀解析/info 缺失跳过/venue 缺失跳过且不读 `info["venue"]` 兜底/group_key)
- ✅ `test_engine.py`(9:同组队名匹/跨 competition 隔/相似度近似匹/全候选最高 confidence 优先贪心/confidence denominator/`competition_max_matches`/零 confidence 过滤/空输入)
- ✅ `test_actor.py`(16:timer 驱动 + cache-非空 latch —— PM 单边 cache 空不配 / 未显式配置 anchor/tradable venue 时不做 PM/OE 兜底 / 显式 PM tradable anchor 下 PM↔OE 双边都有→匹配+register+publish / `_on_alert` 触发匹配+重排 / 不同 competition 不配 / **SE opt-in 多 tradable venue**:OE 缺失但 SE 存在时 PM↔SE 可匹配、OE+SE 同场在显式 PM tradable anchor 路径产两个不同 pair_id / **#127 `anchor_venue`+`tradable_venues` 配置覆盖显式 PM tradable anchor** / **#127 PMSPORTS non-tradable anchor 聚合 PM+OE 可交易腿到同一 pair** / **Matching 概率校验门控**:通过后 register+publish、venue ask 和不干净时 pending、best sum 过低时 failed sticky、ended 清 pending 订阅 / **#127 PMSPORTS anchor ended eviction** / **#60 `test_sports_ended_evicts_pair`**(`SportsGameUpdate.ended` 经 gameId 查 pair set → unregister + 不再 re-match)/ **#60 `test_sports_update_non_ended_ignored`**(live 不触发))
  > **#59→#60 演进**:旧 `on_data(InstrumentsRefreshed)`+2×window gate(#52)退役 → matching 自 clock timer 读 cache(#59,refresher 退役);eviction 从 #59 的 expiration 扫描换成 **#60 sports `ended` 事件驱动**(用户判 gamma expiration 不准)。`PairRegistry` key 归一 str(#58),#116 增 `instrument_ids_for_pair` 供 Portfolio 读取完整 outcome 集合。
- ⬜ 全链路 wiring(DataClient 原生发现 → cache → matching timer → MatchedPair)经 /live-test 验:**#59 smoke10 已验**(PM Loaded 114 + MatchedPair mensik-zverev,refresher 未参与)

**抓出的 bug(已修)**:
1. `_both_recent` gate 用 `.get(v, 0)` 在 TestClock t=0 时假阳性放行 → 改为"两 venue 都必须有过 refresh 事件"。
2. NT Actor 属性是 `self.cache` / `self.clock`(public readonly cdef),不是 `self._cache` / `self._clock`。

## 锁定决定

- **Q9**: PM `BinaryOption` + OE/SE `BettingInstrument` 异构,通过 `instrument.info` dict matching key 归一(`sport` / `competition` / `home_team` / `away_team` / `selection_role`);`start_ts` 不参与 matching。
  - `competition_group_by_sport` 由 Provider 在 discovery 边界应用；Matching 仍只验证
    `(sport, competition)` 完全相等，不读取或重复应用 alias 配置。
- **venue 解析**:`events_from_instruments` 先经 `venue_id_from_instrument_id()` 解析真实 venue id,再兼容测试 fixture 的 `instrument.id.venue`;不从 `instrument.info["venue"]` 兜底,缺 venue 直接跳过。
- **触发**: #59 后由 NT clock timer 周期读 cache,不再订 `InstrumentsRefreshed`
- **tradable venues**:dispatcher 当前输出 PMSPORTS anchor + `tradable_venues=enabled_tradable_venue_ids(cfg)`;`MarketMatchingConfig` 旧 `pm_venue` / `external_venues` / `oe_venue` 输入字段已删除。
- **MatchedPair 主字段**:`venue_instrument_ids` / `tradable_instrument_ids` 是唯一主通路;事件层不再携带 `pm_instrument_ids` / `oe_instrument_ids`,也不会由旧字段或 instrument id 后缀反推主字段。Strategy 等下游只读 `tradable_instrument_ids`,Web 展示分组只读 `venue_instrument_ids`,不再自行 fallback 到 PM/OE 字段。
- **PMSPORTS event anchor(#127)**:`MarketMatchingConfig.anchor_venue/tradable_venues`、`PairRegistry.anchor_instrument_ids` 分槽、`.PMSPORTS` non-tradable synthetic event instruments、PMSPORTS anchor 聚合 PM/OE 可交易腿、以及 `MatchedPair` 的 `anchor_instrument_ids` / `tradable_instrument_ids` / `venue_instrument_ids` 明确 schema 已落地离线测。后续仍需 live smoke 与 Risk 跳过 anchor 的端到端验证。详细设计见 `docs/arbitrage/architectures/_cross-cutting/sports-event-anchor.md`。
- **近期窗口**: `2 × refresh_interval`(Q5) 已退役;cache 非空 latch 取代
- **算法**:`EventNormalizer` + `MatchEngine` 保留迁移前的领域匹配语义；NT 路径字段命名已泛化为 anchor/tradable(`MatchResult.anchor_event/tradable_event`)。`home_confidence` / `away_confidence` = `get_similar` 命中 token 数 / 两侧较长 token 数,`total_confidence = home_confidence + away_confidence`。组内匹配计算所有 anchor×tradable 候选后按 `(total_confidence,total_matched_chars)` 降序贪心分配。
- **概率校验门控**:matching candidate 先进入 MatchingActor 内部 `_pair_validations`;通过前不写 `PairRegistry`,不 publish `MatchedPair`。校验读各腿 best ask:每个 venue 的互斥腿 ask 和必须 `<= 1.05`,再按 outcome 取跨 venue 最小 ask 概率求和,若 `>= 0.95` 才发布;否则 failed sticky。PASS 后按“整组全部 register → 同步 publish → Strategy 接管后统一 unsubscribe”交接 managed feed；二元与 3-way 测试均断言 publish 发生时尚未退订且整组 registry 已完整。

## 文件分布

| 文件 | 范围 |
|---|---|
| `test_normalizer.py` | 名称归一化算法 + instrument → `NormalizedEvent` 反推 |
| `test_engine.py` | 匹配算法(输入为 `NormalizedEvent` 列表,输出 anchor/tradable `MatchResult`) |
| `test_actor.py` | Actor timer 触发、cache latch、PairRegistry 注册、PMSPORTS anchor 聚合、ended eviction |

## matching-flashscore-event:#495/#501/#502/#507/#508

- `test_parser_reads_abbreviated_names_stable_event_id_and_score`：从 Flashscore 分隔文本读取 `AA`
  event ID、`AE/AF` 简写姓名、各盘局分与 `WC` 当前发球方。
- `test_parser_keeps_live_and_confirmed_terminal_events`：输入进行中、正常完赛、退赛、弃权、中断、暂停和缺少细分状态的记录，验证解析器仅接收进行中及确认的终场阶段。
- `test_parser_keeps_doubles_abbreviations_without_player_profile_requests`：双打直接保留 feed 的 `/`
  组合简写，不请求逐球员 profile。
- `test_mapping_reuses_same_direction_team_similarity_for_abbreviations`：复用 `MatchEngine` 后，既有
  PM/OE 队名相似匹配可把 Flashscore 简写姓名映射到 PMSPORTS anchor。
- `test_mapping_does_not_try_home_away_swap`：仅允许同向主客队，不因反向队名建立 event ID
  映射。
- `test_first_serve_is_inferred_from_current_server_and_completed_game_parity`：根据 `WC` 与各盘已打局数奇偶反推
  `first_serve`。
- `test_first_serve_is_not_inferred_during_active_tiebreak`：当前盘 `6-6` 抢七进行中不把逐分
  `WC` 当作整局发球方；抢七结束后恢复奇偶反推。
- `test_flashscore_mapping_refresh_writes_verified_first_serve_to_sports_store`：实际 Actor refresh
  路径取得 event ID 后，只有外部比分与 Store 当前比分最多相差一局才写入首局发球方；`AB=2`
  在已有 sports 订阅时同时把统一 phase 推进为 IN_PLAY，并在 `first_serve` 写入后按既有
  phase/score 两通道各通知一次；无订阅赛事不存不推。
  增加已匹配 OE 短盘赛事的 `3-3`、`4-3` 和 `2-1` 输入，验收前两种快照跳过首局发球方写入，
  常规局仍正常推断，阶段通知正常发布。
- `test_flashscore_finished_event_evicts_pair_without_saved_event_id`：在已有和暂无 PMS 比分两种条件下，先刷新空 feed 和 `AB=3, AC=36` 中断记录，确认无阶段变化或清理。再输入已确认的终场记录，验证成功映射到 `game_id`、推进 POST、发布 phase/score 通知以及触发 eviction，并核对已有 PMS 比分历史。
- `test_flashscore_timer_callback_submits_refresh_to_injected_loop`：在调用线程没有 running loop 的
  条件下走真实 `_on_alert` 路径，确认 Flashscore refresh 被提交到注入的 kernel loop 并实际进入。
| `test_matched_pair_event.py` | `MatchedPair` schema / keyed map / Arrow roundtrip / 旧 PM/OE 字段拒绝回填 |
| `test_pair_registry.py` | pair→legs / anchor 分槽 / refresh interval 热改 |

早期 `test_event_normalizer.py` / `test_match_engine.py` / `test_heterogeneous_normalization.py` skipped 摘要文件已删除;真实验收集中在上表可执行测试。

## 用例(摘要)

### matching-game-result：比赛结果通知（离线验收）

`test_actor.py` 复用真实 Flashscore 解析器及 NT MessageBus，覆盖中断、先终场后补胜方、结果先于清理及重复快照。

| 编号 | 前置和输入 | 步骤 | 验收 |
|---|---|---|---|
| result-1 | 同一赛事映射到多个 pair，Flashscore 退赛记录带有效 `AZ` | 轮询并重复送入该记录 | 按映射方向识别胜方，只发布一次带全部 scope 信息的比赛结果 |
| result-2 | 已映射赛事收到 PMS 终场，随后 Flashscore 才给出胜方 | 先处理终场，再执行数轮 Flashscore 刷新，最后输入有效胜方 | 收到终场即写 POST，继续追踪并保留 pair 与订阅。胜方到达后独立结果 topic 只发布一次，结果回调返回后才 eviction。下单条件由策略处理 |
| result-3 | 只有赛中比分、只有终场证据，或雨中断记录带比分 | 依次送入记录 | 三种输入均不发布比赛结果 |

### matching-1.x: EventNormalizer 单 venue 归一化

当前用例直接覆盖 `src/arbitrage/matching/normalizer.py` 与 `engine.py`；迁移前 services 测试已删除。

### matching-2.x: MatchEngine 跨 venue 配对

输入: anchor `NormalizedEvent` 列表 + tradable `NormalizedEvent` 列表
期望: 匹配引擎输出 `MatchResult` 列表,主字段为 `anchor_event` / `tradable_event`
验收: `test_engine.py` 覆盖同名匹配 / 跨 competition 不配 / 模糊匹配 / 全候选最高 confidence 优先贪心 / confidence denominator / cap / 零 confidence 过滤 / 空输入 / anchor/tradable 字段。

### matching-3.1: MarketMatchingActor timer 读 cache 触发匹配

前置: Actor 启动,cache 已有 anchor venue 与至少一个 tradable venue 的可归一 instruments。
输入: 触发 `_maybe_match` / actor timer。
期望: Actor 从 cache 读取当前 instrument 快照,经 normalizer + match engine 生成并 publish `MatchedPair`。
验收:`test_timer_tick_matches_when_anchor_and_tradable_cache_present` 等 `test_actor.py` 用例覆盖;不再依赖 `InstrumentsRefreshed`。

### matching-3.2: MarketMatchingActor PM 单边失败时不触发

前置: Actor 启动,cache 只有 PM instruments,没有任何 tradable counterparty venue instruments
输入: 触发 `_maybe_match`
期望: `_do_match` 从未被调用
验收: 没有 `MatchedPair` 被 publish,即使 PM 数据完整

### matching-3.se.1: SE tradable venue 可单独匹配

前置:`MarketMatchingConfig(tradable_venues=("ORBITEXCH","SHARPEXCH"))`,cache 有 PM+SE 同场 instruments,OE 缺失。
输入:触发 `_maybe_match`
期望:发布一个 PM↔SE `MatchedPair`;`pair_id` 追加 `|SHARPEXCH`;`venue_instrument_ids["SHARPEXCH"]` 承载 SE legs,事件层不携带 `oe_instrument_ids`。
验收:`test_sharpexch_tradable_venue_matches_without_orbitexch`。

### matching-3.se.2: 显式 PM tradable anchor 下 OE 与 SE 同场产不同 pair_id

前置:`tradable_venues=("ORBITEXCH","SHARPEXCH")`,cache 有 PM+OE+SE 同场 instruments。
输入:触发 `_maybe_match`
期望:发布 PM↔OE 与 PM↔SE 两个 pair;两个显式 PM-anchor pair 都带 venue 后缀(`|ORBITEXCH` / `|SHARPEXCH`);同一 `game_id` 映射到 pair_id set,ended 时可一起清理。
验收:`test_multiple_tradable_venues_emit_distinct_pairs_for_same_pm_game`。

> 当前默认 dispatcher 已切到 PMSPORTS non-tradable anchor + tradable venues 聚合路径;本用例覆盖显式 `anchor_venue="POLYMARKET"` 的可配置路径,不是旧字段兜底。PMSPORTS anchor 下同一比赛只发布一个聚合 `MatchedPair`,真实 venue 归属看 `venue_instrument_ids`。

### matching-pmsports-anchor.0:anchor/tradable 配置与 registry 分槽(已落地,#127 slice A)

**前置**:`MarketMatchingConfig(anchor_venue="POLYMARKET", tradable_venues=("ORBITEXCH",))`;PairRegistry 可接收 `anchor_instrument_ids`。这是显式 PM tradable anchor 用例,不是当前 dispatcher 默认路径。

**输入**:触发 `MarketMatchingActor._maybe_match()`;另以纯 registry 注册 `anchor_instrument_ids=["777.PMSPORTS"]`。

**期望**:
- 新字段能表达显式 PM tradable anchor + OE tradable:`venue_instrument_ids` 按 venue 分组,`tradable_instrument_ids` 为可交易腿全集,且不改变 `MatchedPair` 旧展示字段输出。
- anchor id 可通过 `get()` 反查 pair,但 `instrument_ids_for_pair()` 默认不返回 anchor id。

**验收**:
- `test_anchor_and_tradable_venue_fields_preserve_current_pm_anchor_behavior`。
- `test_anchor_ids_are_registered_but_not_returned_as_tradable_legs_by_default`。
- `test_register_same_pair_drops_stale_anchor_ids`。

### matching-pmsports-anchor.1:PMSPORTS anchor 可匹配 tradable venues(已落地,#127)

**前置**:Cache 含一条 `{game_id}.PMSPORTS` synthetic event instrument,以及同场 OE/SE 或 PM/OE tradable instruments。

**输入**:触发 `MarketMatchingActor._maybe_match()`。

**期望**:
- Matching 以 `.PMSPORTS` event 为 anchor。
- PM/OE/SE 均作为 tradable venue 匹配到该 anchor。
- Matching 聚合同一 anchor event 下的 tradable venues,发布一个带 anchor/tradable/venue 分组字段的兼容 `MatchedPair`。
- 聚合路径的 `pair_id` 使用基础格式,不追加某个 tradable venue suffix,也不借用 OE 作为哨兵。
- `PairRegistry` 区分 `anchor_instrument_ids` 与默认可交易 `instrument_ids_for_pair()`。

**验收**:
- `test_pmsports_anchor_aggregates_enabled_tradable_venues_into_one_pair`。
- PairRegistry 默认反查给 Strategy/Risk 的 instrument ids 不包含 `.PMSPORTS`。

### matching-pmsports-anchor.2:PMSPORTS 不进入套利订阅/快照(已落地,#127;submit 路径待 smoke)

**前置**:`MatchedPair` 含 `.PMSPORTS` anchor id + 至少两个 tradable venue ids。

**输入**:StrategyEvaluator 收到该 MatchedPair。

**期望**:
- 只对 tradable instrument ids 调 `subscribe_order_book_deltas`。
- `build_snapshot(pair_id)` 只包含 tradable instruments。
- `.PMSPORTS` 不会经订阅/快照进入套利评估输入;最终 submit spec 仍需端到端 smoke 验证。

**验收**:
- `test_matched_pair_obd_subscription_uses_tradable_ids_not_anchor_ids`。
- `test_snapshot_uses_tradable_pair_ids_not_anchor_ids`。

### matching-pmsports-anchor.3:Sports ended 清理 PMSPORTS anchor pair(已落地,#127)

**前置**:Matching 已基于 `{game_id}.PMSPORTS` 注册 pair。

**输入**:收到 `SportsGameUpdate(game_id=..., ended=True)`。

**期望**:
- PairRegistry unregister 该 pair。
- `_ended_games` 记录该 `game_id`,后续不会重新 match。
- 清理同时覆盖 anchor/tradable 映射。

**验收**:`test_pmsports_anchor_ended_evicts_aggregated_pair`。

### matching-prob-validation.1:概率校验通过后才注册和发布(已落地)

**前置**:`MarketMatchingConfig(probability_validation_enabled=True)`,cache 含 PMSPORTS anchor + PM/OE tradable legs,且每条 tradable leg 已有 order book best ask。

**输入**:触发 `MarketMatchingActor._maybe_match()`。

**步骤**:
1. Matching 先生成 candidate。
2. MatchingActor 按 candidate 的 `binary_market_id` 临时订阅 `MarketOrderBookDeltas`。
3. 概率校验读取 best ask;每个 venue 的互斥腿 ask 和 `<= 1.05`,跨 venue 各 outcome 最优 ask 概率和 `>= 0.95`。

**期望**:
- `PairRegistry.register()` 被调用。
- publish 一个 `MatchedPair`。
- `_pair_validations[pair_id].status == "PASSED"`。
- Matching 自己的临时 OBD 订阅被取消。

**验收**:`test_probability_validation_passes_then_registers_and_publishes`。

### matching-prob-validation.2:venue ask 和不干净时保持 pending(已落地)

**前置**:同一 candidate 的某个 venue 互斥腿 ask 概率和 `> 1.05`。

**输入**:触发 `_maybe_match()`。

**期望**:
- 不 register、不 publish。
- `_pair_validations[pair_id].status == "PENDING"`。
- 临时 OBD 订阅保留,等待后续 OBD。
- 同 `pair_id` 再次进入 matching candidate 时直接跳过,不重复订阅。

**验收**:`test_probability_validation_waits_when_venue_sum_not_clean`。

### matching-prob-validation.3:best sum 过低时 failed sticky(已落地)

**前置**:所有 venue ask 和都 `<= 1.05`,但按 outcome 取跨 venue最小 ask 概率后的 best sum `< 0.95`。

**输入**:触发 `_maybe_match()`。

**期望**:
- 不 register、不 publish。
- `_pair_validations[pair_id].status == "FAILED"`。
- 临时 OBD 订阅被取消。
- 同 `pair_id` 后续 candidate 直接跳过,不重新订阅、不重新校验。

**验收**:`test_probability_validation_failed_is_sticky_and_not_published`。

### matching-prob-validation.4:ended 清理 validation 状态和临时订阅(已落地)

**前置**:某 `game_id` 对应 pair 处于 `PENDING`。

**输入**:收到 `SportsGameUpdate(game_id=..., ended=True)`。

**期望**:
- PairRegistry unregister 该 pair。
- `_pair_validations` 删除该 pair。
- `_validation_pairs_by_instrument` 删除该 pair 的反向索引。
- 未取消的临时 OBD 订阅全部取消。

**验收**:`test_probability_validation_ended_game_clears_state_and_subscription`。

### matching-prob-validation.5:新增 candidate 驱动 OE 页面准备(已落地)

**前置**：完整 matching scan 产出包含 OE 腿、且需要新建 PENDING 概率校验的 pair candidate。

**步骤**：以 `pair_id + 各 venue 的完整 instrument 组成` 比较本轮与上一轮完整 candidate 集合；先下发
全部校验订阅，再为新增项发布一次 market-book refresh command。OE market 新帧到达前，即使
Cache 已有 best ask 也不得通过校验。

**期望/验收**：首次新增刷新一次；连续两轮相同集合不重复；candidate 消失后重现再次刷新；
`test_new_candidate_refreshes_once_and_reappearance_refreshes_again` 覆盖集合差分，
`test_probability_validation_passes_then_registers_and_publishes` 覆盖等待 fresh OE market；
`test_probability_validation_subscription_failure_rolls_back_for_retry` 覆盖订阅失败后成功重建
PENDING 时仍执行页面准备。

### matching-3.3: 异构 instrument 归一(Q9 关键)

前置: Cache 含 PM `BinaryOption` 列表 + OE `BettingInstrument` 列表
步骤:
1. Actor 触发 `_do_match`
2. 内部调 MatchEngine
3. MatchEngine 读 `instrument.info`,不 isinstance 检查具体类型
期望: 没有 `isinstance(inst, BinaryOption)` / `isinstance(inst, BettingInstrument)` 的代码路径

验收(代码扫描): `MatchEngine` / `EventNormalizer` 中不出现具体类型 import,只 import `Instrument` 抽象类(供类型注解)

## 控制台命令 consumer(#119)
- `command.arb.refresh_interval`:`MarketMatchingActor.on_start` 内 subscribe → 热改 `_refresh_interval_secs`。用例 `test_pair_registry.py::test_refresh_interval_command_hot_updates` / `test_refresh_interval_command_rejects_nonpositive`。契约见 web §8.3。

## #228:3-way 拆多 market 多 pair_id(2026-07-15)

- `test_actor.py::test_three_way_pm_anchor_splits_into_role_pairs`:PM-anchor 路径 3-way 拆 3 个 role pair(role 后缀在 venue 后缀之前),每 pair `outcomes=["yes","no"]`、每 venue 每 outcome 恰好一条腿、event_key 正确。
- `test_actor.py::test_three_way_pmsports_anchor_splits_and_duplicates_anchor`:PMSPORTS 聚合路径拆 3 个无 venue 后缀 pair;每场唯一合成锚在各 pair `anchor_instrument_ids` 重复登记(`PairRegistry._by_anchor` 多值);`game_to_pair[gid]` 覆盖 3 个 pair。
- `test_actor.py::test_three_way_validation_publishes_only_after_all_roles_pass`:home/draw/away 全部 PASS 后才统一注册发布;任一 `_finalize_pair` 执行时整组状态已全为 PASSED。
- 当前交接时序:整组 role pair 通过后先统一 register/publish，Strategy 加入同一
  market 订阅后，Matching 再释放自己的 market 引用，避免 managed book 中断。
- `test_actor.py::test_three_way_validation_fail_never_publishes_event_siblings`:门控 pair 级 + FAIL 连坐双向——早到 pair 即使先 PASS 也不发布;任一 sibling FAIL 后整组 sticky FAILED,不存在先发布后反注册的真钱窗口;decimal no 腿 ask 概率经 claim 感知换算(1−1/lay)。

## #233:binary pair outcome 统一

- 2-way 与拆分后的 3-way role pair 均声明 `outcomes=[yes,no]`。
- matching 概率校验按逻辑 `claim` 分组，但 decimal 概率换算读 `quote_claim`；真实 NO runner 不取补集，合成 NO 才取 `1−1/lay`。
- 2-way 存量用例全部不变(pair_id 零迁移回归锚)。

## #235:3-way role venue 门槛路径对齐

- `test_actor.py::test_three_way_tradable_anchor_skips_event_when_role_has_only_one_venue`:PM-anchor
  路径中任一 role 少于两个 tradable venue 时整组不发布。
- 与 PMSPORTS-anchor 路径使用相同“每 role 至少两个 tradable venue”门槛；不恢复 role 独立发布。

## #250/#322:PMSPORTS per-(game,channel) 订阅(已落地,`test_actor.py` / `test_pair_registry.py`)

> #322:matching 只需 `ended` → 订 **`phase` 通道**(`sports_data_type(gid, SPORTS_CHANNEL_PHASE)`);
> 下列"per-game topic"均指该场 `phase` 通道 topic。比分/钟表帧不再唤醒 eviction 检查。见 data §3.4.2。

### matching-3.sports.1:per-game topic 隔离

**用例**:`test_unsubscribed_game_topic_does_not_reach_matching`。
**期望/验收**:未订阅比赛的发布不触发 eviction(每场独立 topic,handler 只挂已订场次)。

### matching-3.sports.2:per-game 订阅驱动 eviction + 退订

**用例**:`test_per_game_subscription_drives_eviction_and_unsubscribe`。
**期望/验收**:per-game topic 发布经 NT 路由到达 Matching → eviction 全部关联 pair,
并退订本场 sports(与 strategy 侧退订汇合归零后,client 回收 Store 条目)。

### matching-3.sports.2b:eviction 发布 pair 清理事件(#432)

**用例**:`test_pmsports_anchor_ended_evicts_aggregated_pair` / `test_pair_evicted_dict_roundtrip`。
**期望/验收**:已注册 pair 被 sports ended 或概率校验 FAIL 连坐移除后，
Matching 在 `PairRegistry.unregister_pair` 之后发布可序列化的
`PairEvicted(pair_id, reason)`；从未注册的 PENDING pair 不发该事件。

### matching-3.sports.3:PairRegistry game_id 双向反查

**用例**:`test_pair_ids_for_game_multi_value_and_unregister` /
`test_pair_ids_for_game_reregister_moves_mapping`(`test_pair_registry.py`)。
**期望/验收**:game→pairs 多值反查与 pair→game 反查(`game_id_for_pair`)一致;
unregister/re-register 时映射同步清理。

### matching-3.sports.4:candidate 产生时订阅,evict 后不重订(#252)

**用例**:`test_candidate_scan_subscribes_games_and_skips_ended`。
**期望/验收**:candidate 产生的场次被幂等订阅;`ended`/evict 后从订阅集合移除,
后续扫描跳过(anchor 实体仍留 cache)。

### matching-3.sports.5:纯 anchor 不订阅(#252)

**用例**:`test_anchor_without_tradable_counterpart_not_subscribed`。
**期望/验收**:无 tradable 对手的 anchor 配不出 candidate → 不订阅(gamma closed=false
延迟的死比赛零状态,不再产生死订阅)。

### matching-3.sports.6:差集清理(#252)

**用例**:`test_reconcile_evicts_pending_keeps_passed_and_failed_marker`。
**期望/验收**:已订阅 − 本 tick candidate:PENDING 清校验态(退校验 books)+ 释放订阅;
PASSED 不动(eviction 纯 ended 驱动);FAILED 保留 sticky 连坐标记、仅释放订阅。

## matching-prob-validation.market-batch:#357/#358 二元 market OBD 校验去中间态

**前置**:同一二元 market 内有多个 instrument，多个 pending validation 可共享该订阅。
**输入**:一个 `MarketOrderBookDeltas` 批次。
**步骤/期望**:Matching 对该 market 只建一条 custom-data 订阅；DataEngine 更新完
批次后，每个关联 pair 只校验一次。订阅失败必须回滚 actor 引用状态；
PASSED 交接期间 Strategy 订阅先建立，Matching 退订后 feed/book 不归零。
**验收**:`test_probability_validation_passes_then_registers_and_publishes`、
`test_probability_validation_waits_when_venue_sum_not_clean`、
`test_probability_validation_subscription_failure_rolls_back_for_retry` 及 market 订阅数断言。

**3-way 身份验收**：同一个 OE/SE source market 的六条投影腿必须拆为三个二元订阅，
且 helper 不从 Cache 扩入调用方未传入的其它 selection；2-way 仍只有一个订阅。
验收：`test_market_book_subscriptions_group_two_way_and_three_way_by_binary_market`。

## matching-phase-route:#365 market 订阅携带 game_id

**前置**：candidate 已由 PMSPORTS anchor 取得 `game_id`。**步骤**：Matching 为概率校验建立
market OBD 首订。**期望**：订阅 params 携带同一 `game_id`，但订阅 key 仍为
`(venue,binary_market_id)`；2-way/3-way 分组不变。**验收**：
`test_market_book_subscriptions_group_two_way_and_three_way_by_binary_market`。

**matching-flashscore-scheduled**。输入 AB=1、AC=1 的赛程记录，默认 phase/比分解析跳过，Discovery 显式启用赛程解析时允许读取比赛 ID 与双方姓名。

**matching-result-tournament-stage**。发布已有 PM 轮次元数据的场次结果，检查 Router 在同步接收结果时取得阶段并随胜方交给 Paper。缺少轮次时字段为空，见 strategy 的按阶段选策验收。

**matching-flashscore-oe**。使用 Charlotte 的真实 PMS、OE 与 Flashscore 名字和签表 ID。核验 OE 名字补齐阶段且发布 MatchedPair 时即可读到。另测较低有效候选和最高分歧义。
