# Config 组件详细设计

Config 是跨组件机制，其唯一设计真理源为
[`../_cross-cutting/configuration.md`](../_cross-cutting/configuration.md)。

本文仅作 `architectures/<capability>/architecture.md` 约定路径的导航页，不复制 schema、
dispatcher 或 paper 字段，避免两份详细设计漂移。Paper 执行的服务端协议与撮合语义见
[`../paper/architecture.md`](../paper/architecture.md)。

策略绑定的 `decision` 注册、`pacify` 场次锁定及运行状态见 [Strategy §3.3.1](../strategy/architecture.md#331-动态策略绑定2026-12-12已实现)。
并跑模式与换策字段见 [配置 §3.1](../_cross-cutting/configuration.md#31-execution-mode) 和
[配置 §7.5](../_cross-cutting/configuration.md#75-dispatcher-串起-strategies--bindings)。

配置装配时将顶层 `arbitrage.share` 提供给声明使用该默认值的 decision。分阶段门槛统一使用顶层值。配置 decision 且省略 `decision.type` 时使用默认净胜规则，见[策略选策](../strategy/architecture.md)。
