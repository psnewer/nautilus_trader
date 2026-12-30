"""按赛事阶段维护 enjure 的轮次状态。"""

from decimal import Decimal


STAGE_DEFAULT_INDEX = {
    "qualifying_first": 0,
    "qualifying_later": 0,
    "main_first_two": 1,
    "main_later": 2,
    "final": 1,
    "other": 0,
}


def stage_defaults(params):
    strategy_ids = params["strategy_ids"]
    return {stage: strategy_ids[index] for stage, index in STAGE_DEFAULT_INDEX.items()}


def initialize(params, _strategy_ids):
    if set(params) != {"strategy_ids", "share"}:
        raise ValueError("stage enjure requires share and strategy_ids")
    if len(params["strategy_ids"]) != 3:
        raise ValueError("stage enjure requires exactly three ordered strategy_ids")
    share = params["share"]
    if type(share) not in (int, float) or not Decimal(str(share)).is_finite() or share <= 0:
        raise ValueError("enjure share must be a positive finite number")
    return {}


def decide(result, current, data, params, stats):
    stage = normalize_stage(result.tournament_stage)
    if stage in ("main_later", "other"):
        return current, {"rule": "stage_default"}
    pre, post, start = params["strategy_ids"]
    if not all(sid in stats for sid in (pre, post, start)):
        return current, {"mode": data.get("mode"), "rule": "stage_incomplete"}

    share = Decimal(str(params["share"]))
    profit = {sid: stats[sid].since_switch_profit for sid in (pre, post, start)}
    mode = data.get("mode")
    if stage in ("qualifying_first", "qualifying_later"):
        candidates = (pre, start) if stage == "qualifying_first" else (pre, post, start)
        if mode == "recovery":
            if profit[current] > share:
                return pre, {"rule": "qualifying_restart", "reset_round": True}
            return current, {"mode": mode, "rule": "qualifying_recovery"}
        if mode == "waiting" or profit[pre] > share:
            lowest = min(candidates, key=profit.__getitem__)
            if profit[lowest] < 0:
                return lowest, {"mode": "recovery", "rule": "qualifying_take_loss"}
            return pre, {"mode": "waiting", "rule": "qualifying_wait"}
        return pre, {"rule": "qualifying_default"}

    if stage == "main_first_two":
        if current == post and profit[post] > 2 * share:
            return start, {"rule": "main_start"}
        if current == start:
            if profit[start] > 8 * share:
                return post, {"rule": "main_forced_restart", "reset_round": True}
            if profit[start] > 2 * share and profit[post] < 2 * share:
                return post, {"rule": "main_restart", "reset_round": True}
        return current, {"rule": "main_hold"}

    if current == post:
        lowest = min((pre, start), key=profit.__getitem__)
        if profit[post] > share and profit[lowest] < 0:
            mode = "recovery" if profit[lowest] < -share else None
            return lowest, {"mode": mode, "rule": "final_take_loss"}
        return post, {"rule": "final_default"}
    if mode == "recovery" or profit[current] < -share:
        if profit[current] > 0:
            return post, {"rule": "final_recovered", "reset_round": True}
        return current, {"mode": "recovery", "rule": "final_recovery"}
    if profit[post] < share:
        return post, {"rule": "final_restart", "reset_round": True}
    return current, {"rule": "final_hold"}


def normalize_stage(stage):
    return stage if stage in STAGE_DEFAULT_INDEX else "other"
