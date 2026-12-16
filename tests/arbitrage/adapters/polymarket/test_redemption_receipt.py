from decimal import Decimal

import pytest

from nautilus_trader.adapters.polymarket import redemption_receipt as receipt


def _hex(n):
    return f"0x{n:064x}"


@pytest.mark.parametrize(
    ("status", "owner", "burn", "paid", "expected"),
    [
        ("0x1", 1, 5_050_000, 5_050_000, "1"),
        ("0x1", 1, 5_050_000, 2_525_000, "0.5"),
        ("0x1", 2, 5_050_000, 5_050_000, None),
        ("0x1", 1, 4_000_000, 5_050_000, None),
        ("0x1", 1, 5_050_000, 0, None),
        ("0x0", 1, 5_050_000, 5_050_000, None),
    ],
)
def test_receipt_matches_wallet_token_burn_and_payout(status, owner, burn, paid, expected):
    token = 42
    redeemer = int(receipt._REDEEMER, 16)

    def transfer(operator, source, target, amount):
        return {
            "address": receipt._POSITIONS,
            "topics": [receipt._SINGLE, _hex(operator), _hex(source), _hex(target)],
            "data": _hex(token) + _hex(amount)[2:],
        }

    rows = [
        transfer(redeemer, owner, 3, 5_050_000),
        transfer(3, 3, 0, burn),
        {"address": receipt._REDEEMER, "topics": [receipt._REDEMPTION, _hex(owner), _hex(token)],
         "data": _hex(paid)},
    ]
    result = receipt.confirmed_payouts({"status": status, "logs": rows}, f"0x{1:040x}", {token})
    assert result == ({} if expected is None else {token: (Decimal("5.05"), Decimal(expected))})
