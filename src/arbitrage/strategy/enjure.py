"""按赛事阶段维护 enjure 的轮次状态。"""

from decimal import Decimal


PRE = "atp_pre_rebate"
POST = "atp_post_rebate"
START = "one_with_start"

DEFAULTS = {
    "qualifying_first": PRE,
    "qualifying_later": PRE,
    "main_first_two": POST,
    "main_later": START,
    "final": POST,
    "other": PRE,
}


def initialize(params, _strategy_ids):
    if set(params) != {"strategy_ids", "share"} or set(params["strategy_ids"]) != {PRE, POST, START}:
        raise ValueError("stage enjure requires share and the three ATP strategy_ids")
    share = params["share"]
    if type(share) not in (int, float) or not Decimal(str(share)).is_finite() or share <= 0:
        raise ValueError("enjure share must be a positive finite number")
    return {}


def decide(result, current, data, params, stats):
    stage = normalize_stage(result.tournament_stage)
    if stage in ("main_later", "other"):
        return current, {"rule": "stage_default"}
    if not all(sid in stats for sid in (PRE, POST, START)):
        return current, {"mode": data.get("mode"), "rule": "stage_incomplete"}

    share = Decimal(str(params["share"]))
    profit = {sid: stats[sid].since_switch_profit for sid in (PRE, POST, START)}
    mode = data.get("mode")
    if stage in ("qualifying_first", "qualifying_later"):
        candidates = (PRE, START) if stage == "qualifying_first" else (PRE, POST, START)
        if mode == "recovery":
            if profit[current] > share:
                return PRE, {"rule": "qualifying_restart", "reset_round": True}
            return current, {"mode": mode, "rule": "qualifying_recovery"}
        if mode == "waiting" or profit[PRE] > share:
            lowest = min(candidates, key=profit.__getitem__)
            if profit[lowest] < 0:
                return lowest, {"mode": "recovery", "rule": "qualifying_take_loss"}
            return PRE, {"mode": "waiting", "rule": "qualifying_wait"}
        return PRE, {"rule": "qualifying_default"}

    if stage == "main_first_two":
        if current == POST and profit[POST] > 2 * share:
            return START, {"rule": "main_start"}
        if current == START:
            if profit[START] > 8 * share:
                return POST, {"rule": "main_forced_restart", "reset_round": True}
            if profit[START] > 2 * share and profit[POST] < 2 * share:
                return POST, {"rule": "main_restart", "reset_round": True}
        return current, {"rule": "main_hold"}

    if current == POST:
        lowest = min((PRE, START), key=profit.__getitem__)
        if profit[POST] > share and profit[lowest] < 0:
            mode = "recovery" if profit[lowest] < -share else None
            return lowest, {"mode": mode, "rule": "final_take_loss"}
        return POST, {"rule": "final_default"}
    if mode == "recovery" or profit[current] < -share:
        if profit[current] > 0:
            return POST, {"rule": "final_recovered", "reset_round": True}
        return current, {"mode": "recovery", "rule": "final_recovery"}
    if profit[POST] < share:
        return POST, {"rule": "final_restart", "reset_round": True}
    return current, {"rule": "final_hold"}


def normalize_stage(stage):
    return stage if stage in DEFAULTS else "other"
