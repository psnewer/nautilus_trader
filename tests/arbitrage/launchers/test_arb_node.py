"""Slice 6:launcher 骨架(`launchers/arb_node.py`)。

不构造真 NT `TradingNode`(需 asyncio loop / 网络 / 凭证),用 `node_factory=MagicMock`
注入 mock 来验证:① 子函数纯映射;② orchestrator 调用顺序 + 各步参数。
"""

from unittest.mock import MagicMock
from unittest.mock import patch

import msgspec
import pytest
from py_clob_client_v2.exceptions import PolyApiException

import src.arbitrage.bootstrap as bootstrap
from launchers import arb_node
from src.arbitrage.common.pair_registry import PairRegistry
from src.arbitrage.common.venue_liveness import VenueExecutionLiveness
from src.arbitrage.config.schema import ArbConfig
from src.arbitrage.config.schema import ConfigError
from src.arbitrage.debug.config import DebugConfig
from src.arbitrage.strategy.actions.advance_min_set import AdvanceMinSlSetAction
from src.arbitrage.strategy.actions.advance_min_set import AdvanceMinTpSetAction
from src.arbitrage.strategy.actions.commission_gate import CommissionGateAction
from src.arbitrage.strategy.actions.consecutive_trigger_gate import ConsecutiveTriggerGateAction
from src.arbitrage.strategy.actions.current_set_game_selection import CurrentSetGameSelectionAction
from src.arbitrage.strategy.actions.latest_consecutive_trigger import LatestConsecutiveTriggerAction
from src.arbitrage.strategy.actions.latest_score import LatestScoreAction
from src.arbitrage.strategy.actions.magic_order_gate import MagicOrderGateAction
from src.arbitrage.strategy.actions.pm_quote_legs import PmQuoteLegsAction
from src.arbitrage.strategy.actions.price_gate import PriceGateAction
from src.arbitrage.strategy.actions.same_set import SameSetAction
from src.arbitrage.strategy.actions.score_selection import ScoreSelectionAction
from src.arbitrage.strategy.actions.serve_gate import ServeGateAction
from src.arbitrage.strategy.actions.set_exempt import SetExemptAction
from src.arbitrage.strategy.actions.set_selection import SetSelectionAction
from src.arbitrage.strategy.actions.venue_select import VenueSelectAction
from src.arbitrage.strategy.check_action_registry import StrategyConfigError
from src.arbitrage.strategy.check_action_registry import build_action
from src.arbitrage.strategy.check_action_registry import build_check
from src.arbitrage.strategy.check_action_registry import build_state_query
from src.arbitrage.strategy.checks.lower_tier import LowerTierCheck
from src.arbitrage.strategy.checks.event import EventCheck
from src.arbitrage.strategy.checks.one_side_recovery import OneSideRecoveryCheck
from src.arbitrage.strategy.checks.order_cancel import OrderCancelCheck
from src.arbitrage.strategy.checks.position_close import PositionCloseCheck
from src.arbitrage.strategy.checks.pre_game_order import PreGameOrderCheck
from src.arbitrage.strategy.checks.pre_game_reverse import PreGameReverseCheck
from src.arbitrage.strategy.checks.select_orders import SelectOrdersCheck
from src.arbitrage.strategy.checks.start_price_below import StartPriceBelowCheck
from src.arbitrage.strategy.queries.exposure_source import ExposureSourceQuery
from src.arbitrage.strategy.queries.in_game import InGameQuery
from src.arbitrage.strategy.queries.in_game import PreGameQuery
from src.arbitrage.strategy.queries.lower_tier import LowerTierQuery
from src.arbitrage.strategy.queries.start_game import StartGameQuery


def _cfg(**overrides) -> ArbConfig:
    return msgspec.convert(overrides, type=ArbConfig)


@pytest.fixture(autouse=True)
def _reset_ctx():
    bootstrap.reset_arb_context()
    yield
    bootstrap.reset_arb_context()


def test_register_builtin_checks_and_actions_registers_current_types():
    arb_node.register_builtin_checks_and_actions()

    assert isinstance(build_state_query({"type": "in_game"}), InGameQuery)
    assert isinstance(build_state_query({"type": "pre_game"}), PreGameQuery)
    assert isinstance(build_state_query({"type": "lower_tier"}), LowerTierQuery)
    assert isinstance(
        build_state_query({
            "type": "exposure_source",
            "params": {"source": "pre_game_position"},
        }),
        ExposureSourceQuery,
    )
    assert isinstance(build_state_query({"type": "start_game"}), StartGameQuery)
    with pytest.raises(StrategyConfigError, match="unknown state query type: 'head'"):
        build_state_query({"type": "head"})
    with pytest.raises(StrategyConfigError, match="unknown state query type: 'reverse'"):
        build_state_query({"type": "reverse"})
    with pytest.raises(StrategyConfigError, match="unknown check type: 'reverse'"):
        build_check({"type": "reverse", "params": {"rt": 1.0, "retrieve": 0.1}})
    assert isinstance(
        build_check({
            "type": "one_side_recovery",
            "params": {
                "min_rate": 0.1,
                "min_repaired_rebate": -0.05,
                "force": True,
                "less": True,
                "current_position": True,
            },
        }),
        OneSideRecoveryCheck,
    )
    with pytest.raises(StrategyConfigError, match="unknown check type: 'price_change_recovery'"):
        build_check({"type": "price_change_recovery"})
    assert isinstance(build_check({"type": "event", "params": {"event": "score"}}), EventCheck)
    assert isinstance(build_check({"type": "lower_tier"}), LowerTierCheck)
    assert isinstance(build_action({"type": "pm_quote_legs"}), PmQuoteLegsAction)
    assert isinstance(
        build_action({
            "type": "set_selection",
            "params": {"standing": "lose", "current_set_exempt": True},
        }),
        SetSelectionAction,
    )
    assert isinstance(
        build_action({"type": "set_exempt", "params": {"set": 3}}),
        SetExemptAction,
    )
    assert isinstance(
        build_action({"type": "serve_gate", "params": {"serve": False}}),
        ServeGateAction,
    )
    assert isinstance(
        build_action({
            "type": "latest_consecutive_trigger",
            "params": {"history_key": "pre_rebate"},
        }),
        LatestConsecutiveTriggerAction,
    )
    assert isinstance(build_action({"type": "advance_min_tp_set"}), AdvanceMinTpSetAction)
    assert isinstance(build_action({"type": "advance_min_sl_set"}), AdvanceMinSlSetAction)
    assert isinstance(
        build_action({
            "type": "magic_order_gate",
            "params": {
                "magic": "position_close",
                "conflicts": ["other_close"],
            },
        }),
        MagicOrderGateAction,
    )
    assert isinstance(
        build_check({"type": "pre_game_order", "params": {"offset": 0.2}}),
        PreGameOrderCheck,
    )
    assert isinstance(build_check({"type": "pre_game_reverse"}), PreGameReverseCheck)
    assert isinstance(
        build_check({"type": "select_orders", "params": {"origin": "in_game"}}),
        SelectOrdersCheck,
    )
    assert isinstance(
        build_check({
            "type": "order_cancel",
            "params": {
                "book_side": "ask",
                "price_drift": 0.05,
                "game_drift": 1,
                "min_tp_set": 1,
            },
        }),
        OrderCancelCheck,
    )
    assert isinstance(
        build_check({"type": "order_cancel", "params": {"force": True}}),
        OrderCancelCheck,
    )
    assert isinstance(
        build_check({"type": "order_cancel", "params": {"mean_rebate": {"max_rate": 0.01}}}),
        OrderCancelCheck,
    )
    assert isinstance(
        build_check({
            "type": "position_close",
            "params": {"min_sl_set": 3, "origin": "in_game", "set_exempt": 2},
        }),
        PositionCloseCheck,
    )
    assert isinstance(
        build_check({"type": "start_price_below", "params": {"price": 0.4}}),
        StartPriceBelowCheck,
    )
    assert isinstance(
        build_action({
            "type": "consecutive_trigger_gate",
            "params": {
                "history_key": "pre_rebate",
                "required_hits": 2,
                "cross_set": True,
            },
        }),
        ConsecutiveTriggerGateAction,
    )
    assert isinstance(
        build_action({
            "type": "score_selection",
            "params": {"standing": "win|draw", "tie_break": True},
        }),
        ScoreSelectionAction,
    )
    assert isinstance(build_action({"type": "latest_score"}), LatestScoreAction)
    assert isinstance(
        build_action(
            {
                "type": "current_set_game_selection",
                "params": {
                    "standing": "lose",
                    "tie_break": False,
                    "tier_only": True,
                    "min": 2,
                },
            },
        ),
        CurrentSetGameSelectionAction,
    )
    assert isinstance(
        build_action({"type": "same_set", "params": {"limit": True}}),
        SameSetAction,
    )
    assert isinstance(
        build_action({"type": "commission_gate", "params": {"commission": 1.02}}),
        CommissionGateAction,
    )
    assert isinstance(
        build_action({
            "type": "commission_gate",
            "params": {"min_commission": 0.98, "max_commission": 1.02},
        }),
        CommissionGateAction,
    )
    assert isinstance(
        build_action({"type": "price_gate", "params": {"price": 0.40}}),
        PriceGateAction,
    )
    assert isinstance(build_action({"type": "venue_select"}), VenueSelectAction)
    assert isinstance(
        build_action({"type": "venue_select", "params": {"pm": False}}),
        VenueSelectAction,
    )
    with pytest.raises(StrategyConfigError, match="venue_select"):
        build_check({
            "type": "one_side_recovery",
            "params": {"venue_select": True},
        })
    with pytest.raises(StrategyConfigError, match="min_rebate"):
        build_check({
            "type": "one_side_recovery",
            "params": {"min_rebate": 0.1},
        })


# ─── build_trading_node_config(纯映射)─────────────────────────

def test_build_trading_node_config_has_pm_oe_data_exec_clients():
    cfg = _cfg()
    nc = arb_node.build_trading_node_config(cfg)
    assert "POLYMARKET" in nc.data_clients
    assert "ORBITEXCH" in nc.data_clients
    assert "SHARPEXCH" not in nc.data_clients
    assert "POLYMARKET" in nc.exec_clients
    assert "ORBITEXCH" in nc.exec_clients
    assert "SHARPEXCH" not in nc.exec_clients
    assert str(nc.trader_id) == "ARBITRAGE-001"
    assert nc.exec_engine.reconciliation is True
    assert nc.exec_engine.open_check_interval_secs == 300.0  # #111:连续 order 对账恢复 order liveness
    assert nc.exec_engine.position_check_interval_secs == 300.0  # #110:连续 position 对账驱动 PM merge/redeem + position liveness
    assert nc.exec_engine.position_check_threshold_ms == 300_000
    assert nc.exec_engine.inflight_check_interval_ms == 2_000
    assert nc.exec_engine.inflight_check_threshold_ms == 10_000  # #378:异常 ACK 等待 10s 后进入定向查询
    assert nc.exec_engine.inflight_check_retries == 1
    assert nc.exec_engine.reconciliation_startup_delay_secs == 0.0
    assert nc.timeout_connection == 180.0
    assert nc.logging.log_component_levels["RiskEngine"] == "INFO"


def test_position_check_threshold_tracks_position_check_interval():
    cfg = _cfg(execution={"position_check_interval_secs": 45.5})

    nc = arb_node.build_trading_node_config(cfg)

    assert nc.exec_engine.position_check_threshold_ms == 45_500


def test_paper_mode_keeps_live_data_and_routes_only_pm_execution_locally():
    cfg = _cfg(execution={
        "mode": "paper",
        "paper": {"host": "127.0.0.1", "port": 9876},
    }, venues={"polymarket": {"proxy_url": "http://pm-proxy:7890"}})

    nc = arb_node.build_trading_node_config(cfg)

    assert set(nc.exec_clients) == {"POLYMARKET", "ORBITEXCH"}
    assert nc.data_clients["POLYMARKET"].base_url_http == cfg.venues.polymarket.clob_url
    assert nc.exec_clients["POLYMARKET"].base_url_http == "http://127.0.0.1:9876"
    assert nc.exec_clients["POLYMARKET"].base_url_ws == "ws://127.0.0.1:9876/ws/"
    assert nc.exec_clients["POLYMARKET"].base_url_data_api == "http://127.0.0.1:9876"
    assert nc.exec_clients["POLYMARKET"].proxy_url == "http://pm-proxy:7890"
    assert nc.exec_clients["POLYMARKET"].paper_mode is True
    assert nc.exec_engine.reconciliation is True


def test_paper_mode_requires_polymarket_enabled():
    cfg = _cfg(
        execution={"mode": "paper"},
        venues={
            "polymarket": {"enabled": False},
            "orbitexch": {"enabled": True},
            "sharpexch": {"enabled": True},
        },
    )

    with pytest.raises(ConfigError, match="requires venues.polymarket.enabled=true"):
        arb_node.build_trading_node_config(cfg)


def test_parallel_mode_keeps_real_pm_execution_endpoint():
    cfg = _cfg(execution={"mode": "live|paper", "paper": {"runtime_prior": True}})
    nc = arb_node.build_trading_node_config(cfg)
    assert not nc.exec_clients["POLYMARKET"].paper_mode
    assert nc.exec_clients["POLYMARKET"].base_url_http == cfg.venues.polymarket.clob_url
    assert cfg.execution.paper.runtime_prior


def test_rejects_unknown_execution_mode():
    cfg = _cfg(execution={"mode": "shadow"})

    with pytest.raises(ConfigError, match="execution.mode"):
        arb_node.build_trading_node_config(cfg)


@pytest.mark.parametrize(
    ("paper", "message"),
    [
        ({"host": "0.0.0.0"}, "host must be localhost"),
        ({"port": 0}, "port must be between"),
        ({"starting_balance": -1}, "starting_balance must be non-negative"),
    ],
)
def test_paper_mode_rejects_unsafe_or_invalid_server_config(paper, message):
    cfg = _cfg(execution={"mode": "paper", "paper": paper})

    with pytest.raises(ConfigError, match=message):
        arb_node.build_trading_node_config(cfg)


def test_build_trading_node_config_includes_credentials_from_cfg():
    cfg = _cfg(venues={"polymarket": {"clob_api_key": "K", "private_key": "0xpk"}})
    nc = arb_node.build_trading_node_config(cfg)
    assert nc.data_clients["POLYMARKET"].api_key == "K"
    assert nc.data_clients["POLYMARKET"].private_key == "0xpk"


def test_build_trading_node_config_includes_sharpexch_only_when_enabled():
    cfg = _cfg(venues={"sharpexch": {"enabled": True, "username": "se", "password": "pw"}})
    nc = arb_node.build_trading_node_config(cfg)

    assert "SHARPEXCH" in nc.data_clients
    assert "SHARPEXCH" in nc.exec_clients
    assert nc.data_clients["SHARPEXCH"].username == "se"
    assert nc.exec_clients["SHARPEXCH"].password == "pw"


def test_build_trading_node_config_can_disable_orbitexch_with_sharpexch_enabled():
    cfg = _cfg(venues={"orbitexch": {"enabled": False}, "sharpexch": {"enabled": True}})
    nc = arb_node.build_trading_node_config(cfg)

    assert set(nc.data_clients) == {"POLYMARKET", "PMSPORTS", "SHARPEXCH"}
    assert set(nc.exec_clients) == {"POLYMARKET", "SHARPEXCH"}


def test_build_trading_node_config_rejects_without_sports_anchor_provider():
    cfg = _cfg(data_sources={"sports_status": {"enabled": False}})

    with pytest.raises(ConfigError, match="sports_status data source"):
        arb_node.build_trading_node_config(cfg)


def test_build_trading_node_config_rejects_unknown_sports_provider():
    cfg = _cfg(data_sources={"sports_status": {"enabled": True, "provider": "unknown"}})

    with pytest.raises(ConfigError, match="sports_status data source"):
        arb_node.build_trading_node_config(cfg)


def test_build_trading_node_config_allows_oe_se_with_independent_sports_anchor():
    cfg = _cfg(venues={"polymarket": {"enabled": False}, "orbitexch": {"enabled": True}, "sharpexch": {"enabled": True}})
    nc = arb_node.build_trading_node_config(cfg)

    assert set(nc.data_clients) == {"PMSPORTS", "ORBITEXCH", "SHARPEXCH"}
    assert set(nc.exec_clients) == {"ORBITEXCH", "SHARPEXCH"}


def test_build_trading_node_config_requires_at_least_two_enabled_venues():
    cfg = _cfg(venues={"polymarket": {"enabled": True}, "orbitexch": {"enabled": False}, "sharpexch": {"enabled": False}})

    with pytest.raises(ConfigError, match="At least two venues"):
        arb_node.build_trading_node_config(cfg)


def test_build_trading_node_config_rejects_no_enabled_venues():
    cfg = _cfg(venues={"polymarket": {"enabled": False}, "orbitexch": {"enabled": False}, "sharpexch": {"enabled": False}})

    with pytest.raises(ConfigError, match="At least two venues"):
        arb_node.build_trading_node_config(cfg)


# ─── prepare_runtime_state ────────────────────────────────────

def test_prepare_runtime_state_no_debug():
    cfg = _cfg()
    liveness, pair, inflight, dbg = arb_node.prepare_runtime_state(cfg)
    assert isinstance(liveness, VenueExecutionLiveness)
    assert isinstance(pair, PairRegistry)
    from src.arbitrage.common.pair_inflight import PairInFlightGate
    assert isinstance(inflight, PairInFlightGate)   # §6.10 §7:per-pair 闸进程级单例
    assert liveness.order_alive("POLYMARKET") is False
    assert liveness.order_alive("ORBITEXCH") is False
    assert liveness.order_alive("SHARPEXCH") is False
    assert dbg is None


def test_prepare_runtime_state_includes_sharpexch_when_enabled():
    cfg = _cfg(venues={"sharpexch": {"enabled": True}})
    liveness, _, _, _ = arb_node.prepare_runtime_state(cfg)

    liveness.mark_order_alive("SHARPEXCH")
    assert liveness.order_alive("SHARPEXCH") is True


def test_prepare_runtime_state_excludes_orbitexch_when_disabled():
    cfg = _cfg(venues={"orbitexch": {"enabled": False}, "sharpexch": {"enabled": True}})
    liveness, _, _, _ = arb_node.prepare_runtime_state(cfg)

    liveness.mark_order_alive("SHARPEXCH")
    assert liveness.order_alive("SHARPEXCH") is True
    assert liveness.order_alive("ORBITEXCH") is False


def test_prepare_runtime_state_rejects_without_sports_anchor_provider():
    cfg = _cfg(data_sources={"sports_status": {"enabled": False}})

    with pytest.raises(ConfigError, match="sports_status data source"):
        arb_node.prepare_runtime_state(cfg)


def test_prepare_runtime_state_enabled_debug():
    cfg = _cfg(debug={"enabled": True})
    liveness, pair, inflight, dbg = arb_node.prepare_runtime_state(cfg)
    assert isinstance(dbg, DebugConfig)
    assert dbg.enabled is True


def test_make_pm_settlement_skips_when_cleanup_disabled():
    cfg = _cfg(execution={"cleanup_enabled": False})

    assert arb_node._make_pm_settlement(cfg) is None


def test_make_pm_settlement_is_always_disabled_in_paper_mode(monkeypatch):
    cfg = _cfg(
        execution={"mode": "paper", "cleanup_enabled": True},
        venues={"polymarket": {"private_key": "0xpk", "funder": "0xfunder"}},
    )
    contract_ctor = MagicMock()
    monkeypatch.setattr(arb_node, "PolymarketContractService", contract_ctor)

    assert arb_node._make_pm_settlement(cfg) is None
    contract_ctor.assert_not_called()


def test_make_pm_settlement_skips_when_polymarket_disabled(monkeypatch):
    cfg = _cfg(
        venues={
            "polymarket": {"enabled": False, "private_key": "0xpk", "funder": "0xfunder"},
            "orbitexch": {"enabled": True},
            "sharpexch": {"enabled": True},
        },
    )
    contract_ctor = MagicMock()
    monkeypatch.setattr(arb_node, "PolymarketContractService", contract_ctor)

    assert arb_node._make_pm_settlement(cfg) is None
    contract_ctor.assert_not_called()


def test_make_pm_settlement_skips_without_chain_credentials():
    cfg = _cfg()

    assert arb_node._make_pm_settlement(cfg) is None


def test_make_pm_settlement_initializes_contract_and_flags(monkeypatch):
    cfg = _cfg(
        venues={
            "polymarket": {
                "private_key": "0xpk",
                "funder": "0xfunder",
                "builder_api_key": "BK",
                "builder_api_secret": "BS",
                "builder_passphrase": "BP",
                "relayer_url": "https://relayer.example/",
                "polygon_rpc_url": "https://polygon.example/",
            },
        },
        execution={"cleanup_merge_enabled": False, "cleanup_claim_enabled": True},
    )
    created = {}

    class _Contract:
        def __init__(self, config, logger=None):
            created["contract_config"] = config
            created["contract_logger"] = logger

        async def initialize(self):
            created["initialized"] = True
            return True

    class _Settlement:
        def __init__(self, contract, *, merge_enabled, claim_enabled, logger=None):
            created["settlement"] = self
            created["contract"] = contract
            created["merge_enabled"] = merge_enabled
            created["claim_enabled"] = claim_enabled
            created["settlement_logger"] = logger

    monkeypatch.setattr(arb_node, "PolymarketContractService", _Contract)
    monkeypatch.setattr(arb_node, "PolymarketSettlement", _Settlement)

    settlement = arb_node._make_pm_settlement(cfg)

    assert settlement is created["settlement"]
    assert created["initialized"] is True
    assert created["merge_enabled"] is False
    assert created["claim_enabled"] is True
    contract_config = created["contract_config"]
    assert contract_config.polymarket_private_key == "0xpk"
    assert contract_config.polymarket_funder == "0xfunder"
    assert contract_config.polymarket_builder_api_key == "BK"
    assert contract_config.polymarket_relayer_url == "https://relayer.example/"
    assert contract_config.polygon_rpc_url == "https://polygon.example/"


def test_make_pm_settlement_returns_none_when_contract_init_fails(monkeypatch):
    cfg = _cfg(venues={"polymarket": {"private_key": "0xpk", "funder": "0xfunder"}})

    class _Contract:
        def __init__(self, config, logger=None):
            pass

        async def initialize(self):
            return False

    settlement_ctor = MagicMock()
    monkeypatch.setattr(arb_node, "PolymarketContractService", _Contract)
    monkeypatch.setattr(arb_node, "PolymarketSettlement", settlement_ctor)

    assert arb_node._make_pm_settlement(cfg) is None
    settlement_ctor.assert_not_called()


# ─── register_factories(verifies 4 add_*_factory calls)────────

def test_register_factories_registers_pm_oe_data_exec():
    node = MagicMock()
    arb_node.register_factories(node)
    # #60:+ POLYMARKET-SPORTS data client factory(比分 firehose)
    assert node.add_data_client_factory.call_count == 3
    assert node.add_exec_client_factory.call_count == 2

    # venue 字符串校验
    data_venues = [call.args[0] for call in node.add_data_client_factory.call_args_list]
    exec_venues = [call.args[0] for call in node.add_exec_client_factory.call_args_list]
    assert set(data_venues) == {"POLYMARKET", "ORBITEXCH", "PMSPORTS"}
    assert set(exec_venues) == {"POLYMARKET", "ORBITEXCH"}


def test_register_factories_paper_mode_keeps_other_execution_clients():
    node = MagicMock()
    cfg = _cfg(execution={"mode": "paper"})

    arb_node.register_factories(node, cfg)

    data_venues = [call.args[0] for call in node.add_data_client_factory.call_args_list]
    exec_venues = [call.args[0] for call in node.add_exec_client_factory.call_args_list]
    assert set(data_venues) == {"POLYMARKET", "ORBITEXCH", "PMSPORTS"}
    assert set(exec_venues) == {"POLYMARKET", "ORBITEXCH"}


def test_register_factories_registers_sharpexch_when_enabled():
    node = MagicMock()
    cfg = _cfg(venues={"sharpexch": {"enabled": True}})

    arb_node.register_factories(node, cfg)

    data_venues = [call.args[0] for call in node.add_data_client_factory.call_args_list]
    exec_venues = [call.args[0] for call in node.add_exec_client_factory.call_args_list]
    assert set(data_venues) == {"POLYMARKET", "ORBITEXCH", "PMSPORTS", "SHARPEXCH"}
    assert set(exec_venues) == {"POLYMARKET", "ORBITEXCH", "SHARPEXCH"}


def test_register_factories_can_disable_orbitexch_with_sharpexch_enabled():
    node = MagicMock()
    cfg = _cfg(venues={"orbitexch": {"enabled": False}, "sharpexch": {"enabled": True}})

    arb_node.register_factories(node, cfg)

    data_venues = [call.args[0] for call in node.add_data_client_factory.call_args_list]
    exec_venues = [call.args[0] for call in node.add_exec_client_factory.call_args_list]
    assert set(data_venues) == {"POLYMARKET", "PMSPORTS", "SHARPEXCH"}
    assert set(exec_venues) == {"POLYMARKET", "SHARPEXCH"}


def test_register_factories_rejects_without_sports_anchor_provider():
    node = MagicMock()
    cfg = _cfg(data_sources={"sports_status": {"enabled": False}})

    with pytest.raises(ConfigError, match="sports_status data source"):
        arb_node.register_factories(node, cfg)

    node.add_data_client_factory.assert_not_called()
    node.add_exec_client_factory.assert_not_called()


def test_register_factories_allows_oe_se_with_independent_sports_anchor():
    node = MagicMock()
    cfg = _cfg(venues={"polymarket": {"enabled": False}, "orbitexch": {"enabled": True}, "sharpexch": {"enabled": True}})

    arb_node.register_factories(node, cfg)

    data_venues = [call.args[0] for call in node.add_data_client_factory.call_args_list]
    exec_venues = [call.args[0] for call in node.add_exec_client_factory.call_args_list]
    assert set(data_venues) == {"PMSPORTS", "ORBITEXCH", "SHARPEXCH"}
    assert set(exec_venues) == {"ORBITEXCH", "SHARPEXCH"}


# ─── bootstrap_and_build orchestrator(call sequence)───────────

def test_bootstrap_and_build_full_call_sequence():
    """验证 install → TradingNode → prepare_context → factories → build → wire 顺序。

    `wire_arbitrage_runtime` 依赖 portfolio/risk_engine 是 ArbitragePortfolio/ArbitrageLiveRiskEngine
    isinstance 检查 — 用 spec MagicMock 兼容性差,直接 patch wire。
    """
    cfg = _cfg(arbitrage={"share": 50.0, "fx": 1.5})
    fake_node = MagicMock()

    with patch.object(arb_node, "install_arbitrage_engines") as install_mock, \
         patch.object(arb_node, "wire_arbitrage_runtime") as wire_mock:
        node, liveness, pair = arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    assert node is fake_node
    assert isinstance(liveness, VenueExecutionLiveness)
    assert isinstance(pair, PairRegistry)

    install_mock.assert_called_once()
    fake_node.add_data_client_factory.assert_called()
    fake_node.add_exec_client_factory.assert_called()
    fake_node.build.assert_called_once()
    wire_mock.assert_called_once()
    # wire_mock 收到 risk params 与 arbitrage params 两组运行参数
    _, kwargs = wire_mock.call_args
    assert kwargs["arbitrage_params"].share == 50.0
    assert kwargs["arbitrage_params"].fx == 1.5
    assert kwargs["venue_liveness"] is liveness


def test_bootstrap_populates_arb_context():
    """`prepare_arb_context` 是 module-global 状态修改;验证 ArbContext 被填满。"""
    cfg = _cfg(execution={"tracking_timeout_sec": 45.0})
    fake_node = MagicMock()
    settlement = object()

    with patch.object(arb_node, "install_arbitrage_engines"), \
         patch.object(arb_node, "wire_arbitrage_runtime"), \
         patch.object(arb_node, "_make_pm_settlement", return_value=settlement):
        node, liveness, pair = arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    ctx = bootstrap.get_arb_context()
    assert ctx.venue_liveness is liveness
    assert ctx.pair_registry is pair
    assert ctx.session_timeout_secs_by_venue == {
        "POLYMARKET": 45.0,
        "ORBITEXCH": 45.0,
    }
    # #109/#110:PM/OE 健康 interval 死接线均已删(HealthCheckLoop 退役)
    assert not hasattr(ctx, "pm_health_interval_secs")
    assert not hasattr(ctx, "oe_health_interval_secs")
    assert not hasattr(ctx, "pm_positions_fetcher")
    assert ctx.pm_settlement is settlement


def test_bootstrap_populates_sharpexch_context_when_enabled():
    cfg = _cfg(
        venues={"sharpexch": {"enabled": True}},
        discovery={"sharpexch": {"enabled": True, "sports": [{"sport": "Tennis", "competitions": ["Wimbledon"]}]}},
        execution={"tracking_timeout_sec": 45.0},
    )
    fake_node = MagicMock()

    with patch.object(arb_node, "install_arbitrage_engines"), \
         patch.object(arb_node, "wire_arbitrage_runtime"):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    ctx = bootstrap.get_arb_context()
    assert ctx.session_timeout_secs_by_venue == {
        "POLYMARKET": 45.0,
        "ORBITEXCH": 45.0,
        "SHARPEXCH": 45.0,
    }
    assert ctx.discovery_config_by_venue["SHARPEXCH"].sports[0].competitions == ["Wimbledon"]


def test_bootstrap_install_invoked_with_debug_config_when_enabled():
    cfg = _cfg(debug={"enabled": True})
    fake_node = MagicMock()

    with patch.object(arb_node, "install_arbitrage_engines") as install_mock, \
         patch.object(arb_node, "wire_arbitrage_runtime"):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    _, kwargs = install_mock.call_args
    assert isinstance(kwargs["debug_config"], DebugConfig)
    assert kwargs["debug_config"].enabled is True


def test_bootstrap_install_invoked_with_none_when_no_debug():
    cfg = _cfg()
    fake_node = MagicMock()

    with patch.object(arb_node, "install_arbitrage_engines") as install_mock, \
         patch.object(arb_node, "wire_arbitrage_runtime"):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    _, kwargs = install_mock.call_args
    assert kwargs["debug_config"] is None


# ─── main CLI entry ───────────────────────────────────────────

def test_main_parses_config_and_runs(tmp_path, monkeypatch):
    cfg_path = tmp_path / "arb_config.json"
    cfg_path.write_text("{}")

    fake_node = MagicMock()
    monkeypatch.setattr(arb_node, "bootstrap_and_build",
                        lambda cfg, **kw: (fake_node, VenueExecutionLiveness(), PairRegistry()))

    rc = arb_node.main(["--config", str(cfg_path)])
    assert rc == 0
    fake_node.run.assert_called_once()
    fake_node.dispose.assert_called_once()


def test_main_preflight_polymarket_exits_before_build(tmp_path, monkeypatch):
    cfg_path = tmp_path / "arb_config.json"
    cfg_path.write_text("{}")

    preflight = MagicMock()
    build = MagicMock()
    monkeypatch.setattr(arb_node, "preflight_polymarket_trading", preflight)
    monkeypatch.setattr(arb_node, "bootstrap_and_build", build)

    rc = arb_node.main(["--config", str(cfg_path), "--preflight-polymarket"])

    assert rc == 0
    preflight.assert_called_once()
    build.assert_not_called()


def test_main_preflight_polymarket_failure_returns_2(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "arb_config.json"
    cfg_path.write_text("{}")

    def fail(_cfg):
        raise RuntimeError("Polymarket trading is geoblocked")

    monkeypatch.setattr(arb_node, "preflight_polymarket_trading", fail)
    monkeypatch.setattr(arb_node, "bootstrap_and_build", MagicMock())

    rc = arb_node.main(["--config", str(cfg_path), "--preflight-polymarket"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "Polymarket preflight failed" in err
    assert "geoblocked" in err


def test_main_preflight_polymarket_sdk_error_returns_2(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "arb_config.json"
    cfg_path.write_text("{}")

    def fail(_cfg):
        raise PolyApiException(error_msg="Request exception!")

    monkeypatch.setattr(arb_node, "preflight_polymarket_trading", fail)
    monkeypatch.setattr(arb_node, "bootstrap_and_build", MagicMock())

    rc = arb_node.main(["--config", str(cfg_path), "--preflight-polymarket"])

    assert rc == 2
    err = capsys.readouterr().err
    assert "Polymarket preflight failed" in err
    assert "Request exception" in err


def test_preflight_polymarket_trading_uses_exec_proxy(monkeypatch, capsys):
    cfg = _cfg(venues={"polymarket": {"proxy_url": "http://127.0.0.1:7890"}})
    calls = []

    def fake_check(proxy_url):
        calls.append(proxy_url)
        return {"blocked": False, "country": "IE", "region": "", "ip": "203.0.113.42"}

    class _Client:
        def get_server_time(self):
            return 123

        def get_open_orders(self):
            return []

        def get_balance_allowance(self, params):
            return {"balance": "1000000"}

    monkeypatch.setattr(arb_node, "check_polymarket_geoblock", fake_check)
    monkeypatch.setattr(arb_node, "get_polymarket_http_client", lambda **kwargs: _Client())

    arb_node.preflight_polymarket_trading(cfg)

    assert calls == ["http://127.0.0.1:7890"]
    out = capsys.readouterr().out
    assert "Polymarket preflight OK" in out
    assert "open_order_count=0" in out
    assert "balance=1.000000 USDC.e" in out


def test_preflight_polymarket_trading_rejects_zero_balance(monkeypatch):
    cfg = _cfg()
    monkeypatch.setattr(
        arb_node,
        "check_polymarket_geoblock",
        lambda proxy_url: {"blocked": False, "country": "IE", "region": "", "ip": "203.0.113.42"},
    )

    class _Client:
        def get_server_time(self):
            return 123

        def get_open_orders(self):
            return []

        def get_balance_allowance(self, params):
            return {"balance": "0"}

    monkeypatch.setattr(arb_node, "get_polymarket_http_client", lambda **kwargs: _Client())

    with pytest.raises(RuntimeError, match="balance is zero"):
        arb_node.preflight_polymarket_trading(cfg)


def test_main_disposes_even_on_run_exception(tmp_path, monkeypatch):
    cfg_path = tmp_path / "arb_config.json"
    cfg_path.write_text("{}")

    fake_node = MagicMock()
    fake_node.run.side_effect = RuntimeError("boom")
    monkeypatch.setattr(arb_node, "bootstrap_and_build",
                        lambda cfg, **kw: (fake_node, VenueExecutionLiveness(), PairRegistry()))

    with pytest.raises(RuntimeError, match="boom"):
        arb_node.main(["--config", str(cfg_path)])
    fake_node.dispose.assert_called_once()


# ─── slice 8A:add_actors(必须 node.build 后调用)─────────────

def _add_actors_setup(monkeypatch, *, pm_provider=None, oe_provider=None):
    """共享 setup:重置 ArbContext,装 mock providers。"""
    bootstrap.reset_arb_context()
    bootstrap.prepare_arb_context(
        instrument_provider_by_venue={
            "POLYMARKET": pm_provider,
            "ORBITEXCH": oe_provider,
        },
    )


_BOUND_STRATEGIES = {
    "strategies": {"a": {"arbitrage_tree": {}}, "b": {"arbitrage_tree": {}}},
    "bindings": [
        {"scope": "sport:Tennis", "strategy_id": "a"},
        {"scope": "competition:ATP", "strategy_id": "b"},
    ],
}


def test_add_actors_registers_matching_actor_and_evaluator_strategy(monkeypatch):
    """#58(slice A):InstrumentRefresher 退役(发现迁 DataClient 原生 _update_instruments)→
    add_actors 装 MarketMatchingActor + StrategyEvaluator Strategy。"""
    pm_prov, oe_prov = MagicMock(name="pm_prov"), MagicMock(name="oe_prov")
    _add_actors_setup(monkeypatch, pm_provider=pm_prov, oe_provider=oe_prov)
    node = MagicMock()
    node.kernel.portfolio = MagicMock(name="portfolio")

    arb_node.add_actors(node, _cfg(strategy=_BOUND_STRATEGIES), pair_registry=PairRegistry())

    assert node.trader.add_actor.call_count == 2
    assert node.trader.add_strategy.call_count == 2


def test_add_actors_registers_risk_with_native_strategy_id(monkeypatch):
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    section = {**_BOUND_STRATEGIES, "strategies": {
        **_BOUND_STRATEGIES["strategies"],
        "a": {"arbitrage_tree": {}, "risk": {"max_probability": 0.8}},
    }}
    arb_node.add_actors(node, _cfg(strategy=section), pair_registry=PairRegistry())
    evaluator = node.trader.add_strategy.call_args_list[0].args[0]
    node.kernel.risk_engine.register_strategy_risk.assert_called_once_with(
        evaluator.id, {"max_probability": 0.8},
    )


def test_parallel_mode_attaches_paper_to_registered_router(monkeypatch):
    from src.arbitrage.paper.parallel import ParallelPaper

    _add_actors_setup(monkeypatch)
    node = MagicMock()
    cfg = _cfg(strategy=_BOUND_STRATEGIES, execution={"mode": "live|paper"})
    arb_node.add_actors(node, cfg, pair_registry=PairRegistry())
    router = node.trader.add_actor.call_args_list[1].args[0]
    assert isinstance(router.paper, ParallelPaper)
    assert not router.paper.config.runtime_prior
    assert node.trader.add_strategy.call_count == 2


def test_add_actors_injects_trading_node_loop_into_matching_actor(monkeypatch):
    """LiveClock 回调的 async 工作必须提交到 kernel 权威 event loop。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    node_loop = MagicMock(name="kernel_loop")
    node.get_event_loop.return_value = node_loop
    node.kernel.portfolio = MagicMock(name="portfolio")

    arb_node.add_actors(node, _cfg(), pair_registry=PairRegistry())

    matching_actor = node.trader.add_actor.call_args_list[0].args[0]
    assert matching_actor._loop is node_loop


def test_add_actors_skips_web_gateway_when_disabled(monkeypatch):
    """web.enabled=false(默认)→ 1 actor + 1 strategy。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    node.kernel.portfolio = MagicMock(name="portfolio")

    arb_node.add_actors(node, _cfg(), pair_registry=PairRegistry())

    assert node.trader.add_actor.call_count == 2
    node.trader.add_strategy.assert_not_called()


def test_add_actors_wires_web_gateway_when_enabled(monkeypatch):
    """web.enabled=true → 多装 WebGatewayActor(注入 kernel.risk_engine 供控制台读写)。"""
    from src.arbitrage.web.actor import WebGatewayActor

    _add_actors_setup(monkeypatch)
    node = MagicMock()
    risk_sentinel = MagicMock(name="risk_engine_sentinel")
    node.kernel.risk_engine = risk_sentinel

    arb_node.add_actors(node, _cfg(web={"enabled": True}), pair_registry=PairRegistry())

    assert node.trader.add_actor.call_count == 3
    node.trader.add_strategy.assert_not_called()
    web_actor = node.trader.add_actor.call_args_list[-1].args[0]
    assert isinstance(web_actor, WebGatewayActor)
    assert web_actor._risk_engine is risk_sentinel


def test_add_actors_strategy_evaluator_receives_portfolio_from_kernel(monkeypatch):
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    portfolio_sentinel = MagicMock(name="portfolio_sentinel")
    node.kernel.portfolio = portfolio_sentinel

    arb_node.add_actors(node, _cfg(strategy=_BOUND_STRATEGIES), pair_registry=PairRegistry())

    strategy_evaluator = node.trader.add_strategy.call_args.args[0]
    assert strategy_evaluator._portfolio is portfolio_sentinel


def test_make_is_pair_executing_false_when_no_session_for_pair(monkeypatch):
    """§7.5(#316)桥接:所有 exec client 对该 pair `_pair_execution_active=False` → 聚合返 False。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    pm_client = MagicMock(); pm_client._pair_execution_active = lambda pair_id, resolve: False
    oe_client = MagicMock(); oe_client._pair_execution_active = lambda pair_id, resolve: False
    node.kernel.exec_engine._clients = {"PM": pm_client, "OE": oe_client}

    check = arb_node._make_is_pair_executing(node, PairRegistry())
    assert check("ATP|A|B") is False


def test_make_is_pair_executing_true_when_pair_session_in_flight(monkeypatch):
    """§7.5:任一 client 对该 pair `_pair_execution_active=True` → 聚合返 True;跨 pair 不互相挡。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    pm_client = MagicMock(); pm_client._pair_execution_active = lambda pair_id, resolve: False
    oe_client = MagicMock(); oe_client._pair_execution_active = lambda pair_id, resolve: pair_id == "ATP|A|B"
    node.kernel.exec_engine._clients = {"PM": pm_client, "OE": oe_client}

    check = arb_node._make_is_pair_executing(node, PairRegistry())
    assert check("ATP|A|B") is True
    assert check("OTHER|X|Y") is False   # 跨 pair 并发放行


def test_make_is_pair_executing_tolerates_clients_without_method(monkeypatch):
    """非套利子类的 ExecClient(无 mixin)→ getattr 默认 None,不 raise。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    plain_client = object()    # 无 `_pair_execution_active` 方法
    node.kernel.exec_engine._clients = {"PLAIN": plain_client}

    check = arb_node._make_is_pair_executing(node, PairRegistry())
    assert check("ATP|A|B") is False


def test_add_actors_wires_strategy_evaluator_with_real_is_pair_executing(monkeypatch):
    """`add_actors` 装 StrategyEvaluator 时,`_is_pair_executing` 是真聚合 callable,
    跟 exec client 的 `_pair_execution_active` 联动(不是 `lambda pid: False`)。"""
    _add_actors_setup(monkeypatch)
    node = MagicMock()
    node.kernel.portfolio = MagicMock()
    state = {"active": True}
    pm_client = MagicMock(); pm_client._pair_execution_active = lambda pair_id, resolve: state["active"]
    node.kernel.exec_engine._clients = {"PM": pm_client}

    arb_node.add_actors(node, _cfg(strategy=_BOUND_STRATEGIES), pair_registry=PairRegistry())

    strategy_evaluator = node.trader.add_strategy.call_args.args[0]
    assert strategy_evaluator._is_pair_executing("ATP|A|B") is True
    # 切换 client 状态后,callable 再调反映最新
    state["active"] = False
    assert strategy_evaluator._is_pair_executing("ATP|A|B") is False


def test_bootstrap_and_build_invokes_add_actors(monkeypatch):
    """`bootstrap_and_build` 在 wire 后调 `add_actors`。"""
    cfg = _cfg()
    fake_node = MagicMock()
    add_actors_mock = MagicMock()

    with patch.object(arb_node, "install_arbitrage_engines"), \
         patch.object(arb_node, "wire_arbitrage_runtime"), \
         patch.object(arb_node, "add_actors", add_actors_mock):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)

    add_actors_mock.assert_called_once()
    _, kwargs = add_actors_mock.call_args
    assert "pair_registry" in kwargs


# ── 控制台 boot HALTED(#119)──────────────────────────────────────────
from nautilus_trader.model.enums import TradingState as _TradingState


def test_boot_halted_when_web_enabled_and_start_halted():
    fake_node = MagicMock()
    cfg = _cfg(web={"enabled": True, "start_halted": True})
    with patch.object(arb_node, "install_arbitrage_engines"), \
         patch.object(arb_node, "wire_arbitrage_runtime"), \
         patch.object(arb_node, "add_actors"):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)
    fake_node.kernel.risk_engine.set_trading_state.assert_called_once_with(_TradingState.HALTED)


def test_no_boot_halt_when_web_disabled():
    fake_node = MagicMock()
    cfg = _cfg()  # web 默认 disabled
    with patch.object(arb_node, "install_arbitrage_engines"), \
         patch.object(arb_node, "wire_arbitrage_runtime"), \
         patch.object(arb_node, "add_actors"):
        arb_node.bootstrap_and_build(cfg, node_factory=lambda config: fake_node)
    fake_node.kernel.risk_engine.set_trading_state.assert_not_called()
