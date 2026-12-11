"""Which exchange a market's orders are signed for, and the SDK arguments that
name its outcome.

A market of version "v2" trades on Exchange V3, and the CLOB refuses an order
on it signed for any other exchange. The SDK signs for Exchange V3 when the
outcome is named as a position id, so every order is built by order_args from
its market's version. This module signs nothing and loads no key, so the
console may import it through the farmer.
"""

from py_clob_client_v2.clob_types import OrderArgsV2


def by_position(version):
    """Whether a market of this version, Gamma's `version` or the CLOB's `v`,
    names its outcomes by position id. Only "v2" does."""
    return version == "v2"


def order_args(token_id, by_position, *, price, size, side, expiration):
    """The SDK's arguments for a limit order on this outcome.

    A v2 market's position ids are the token ids its book and positions use,
    so the same id goes out under the name its exchange signs by.
    """
    outcome = {"position_id": token_id} if by_position else {"token_id": token_id}
    return OrderArgsV2(**outcome, price=price, size=size, side=side, expiration=expiration)
