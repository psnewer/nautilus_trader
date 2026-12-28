# 复现历史策略回放时核对实际入口

2026-12-22 的 `one_with_start` 和后续 `enjure` 都是离线回放。聊天记录中创建的 `/private/tmp/pm-enjure-20261222/run.py` 和独立策略的 `run.py` 包装了 `scripts/arbitrage_audit/replay_strategy_log.py`，通过 `MarketCache` 在模拟合约上补全：

- `YES → home`、`NO → away`，供 `serve_gate` 使用首局发球方。
- OE 赛事名，供 Next Gen 四局制判定。
- PM 市场最小下单量，以及由历史报价精度识别的 tick。

2026-12-26 直接走通用模块入口时跳过了这层补全。用原始 `nohup_1208.out` 隔离验证，主客角色留空会漏掉两场旧表订单。补齐后，Anton Shepp vs Carl Overbeck 的 NO 0.67 与 Svyatoslav Gulin vs Leo Borg 的 NO 0.21 均复现。当前通用脚本已接入主客角色和目录赛事名。

复现旧表时，先从工具调用和回放说明确认实际入口、入口附加的元数据、配置快照、输入日志及补录赛果的时间、费率和选策参数。对比历史订单时先挑有成交的场次核对，再逐场比利润和换策时间线。旧入口的市场最小量与 tick 仍要逐项对照。保存新回放时一起留存运行命令、配置快照、比赛目录和审计结果，便于后续复核。
