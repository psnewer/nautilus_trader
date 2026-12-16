"""从 Polygon 回执验证已确认的 V2 自动赎回。"""

import re
from decimal import Decimal

import msgspec


_RPC = "https://polygon-bor-rpc.publicnode.com"
_REDEEMER = "0xa1200000d0002264c9a1698e001292d00e1b00af"
_POSITIONS = "0x006f54f7f9a22e0000cc2ab60031000000ae9fef"
_REDEMPTION = "0xeebddeddf4ae1ee54a48517af27958e7666d69c7ba2e3e7c2b0ff87ef5f4491e"
_SINGLE = "0xc3d58168c5ae7397731d063d5bbf3d657854427343f4c083240f7aacaa2d0f62"
_SCALE = 10**6


def _word(value: str) -> int:
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ValueError("invalid ABI word")
    return int(value, 16)


def _transfer(log: dict, position_id: int) -> tuple[int, int, int, int] | None:
    topics = log["topics"]
    if log["address"].lower() != _POSITIONS or len(topics) != 4 or topics[0] != _SINGLE:
        return None
    data = log["data"]
    if not re.fullmatch(r"0x[0-9a-fA-F]{128}", data) or int(data[:66], 16) != position_id:
        return None
    return (*map(_word, topics[1:]), int(data[66:], 16))


def confirmed_payouts(receipt: dict, wallet: str, position_ids: set[int]) -> dict[int, tuple[Decimal, Decimal]]:
    """返回已证实的 token 赎回数量及兑付价；只接受唯一的转出→烧毁→兑付链。"""
    if receipt.get("status") != "0x1" or not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet):
        return {}
    owner, redeemer = int(wallet, 16), int(_REDEEMER, 16)
    pending = []
    payouts = {}
    for log in receipt["logs"]:
        if log.get("removed"):
            return {}
        topics = log["topics"]
        if log["address"].lower() != _REDEEMER or not topics or topics[0] != _REDEMPTION:
            pending.append(log)
            continue
        segment, pending = pending, []
        if len(topics) != 3 or _word(topics[1]) != owner:
            continue
        token = _word(topics[2])
        if token not in position_ids:
            continue
        if token in payouts:
            return {}
        amount = _word(log["data"])
        transfers = [t for row in segment if (t := _transfer(row, token)) is not None]
        if len(transfers) != 2:
            return {}
        (operator, source, module, qty), (burner, holder, target, burned) = transfers
        if operator != redeemer or source != owner or not module or (burner, holder, target) != (module, module, 0):
            return {}
        # 只走已明确可精确入账的全额或均分兑付；零值和额外精度由旧路径兜底。
        if qty <= 0 or burned != qty or amount <= 0 or amount not in (qty, qty // 2) or (amount != qty and qty % 2):
            return {}
        payouts[token] = (Decimal(qty) / _SCALE, Decimal(amount) / qty)
    return payouts


async def fetch_confirmed_payouts(http_client, tx_hash: str, wallet: str, position_ids: set[int]):
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", tx_hash):
        return {}
    response = await http_client.post(
        url=_RPC,
        headers={"Content-Type": "application/json"},
        body=msgspec.json.encode({
            "jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash],
        }),
        timeout_secs=4,
    )
    if response.status != 200:
        return {}
    receipt = msgspec.json.decode(response.body).get("result") or {}
    if str(receipt.get("transactionHash", "")).lower() != tx_hash.lower():
        return {}
    return confirmed_payouts(receipt, wallet, position_ids)
