"""Financing fee: the client's option to pay the work on credit.

When a service is financed, the client pays FEE_CLIENT of the work's price on
top. Of that, FEE_COLLABORATOR goes to the collaborator (their receipt grows by
it) and the rest is the business's. All fees are on the work's price, rounded
to whole colones, and computed here only, so the invoice, the receipt and the
profit can't disagree.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

FEE_CLIENT = Decimal("0.15")
FEE_COLLABORATOR = Decimal("0.08")


def _whole(value: Decimal) -> Decimal:
    return value.quantize(Decimal(1), rounding=ROUND_HALF_UP)


def client_fee(price: Decimal, financing: bool) -> Decimal:
    return _whole(Decimal(price) * FEE_CLIENT) if financing else Decimal(0)


def collaborator_fee(price: Decimal, financing: bool, hired: bool) -> Decimal:
    """The collaborator's share exists only when a collaborator was hired;
    without one the whole client fee is the business's."""
    return _whole(Decimal(price) * FEE_COLLABORATOR) if financing and hired else Decimal(0)


def owner_fee(price: Decimal, financing: bool, hired: bool) -> Decimal:
    """What's left of the client's fee after the collaborator's share."""
    return client_fee(price, financing) - collaborator_fee(price, financing, hired)


def client_total(price: Decimal, financing: bool) -> Decimal:
    return Decimal(price) + client_fee(price, financing)


def receipt_amount(
    price: Decimal, collaborator_pay: Decimal, financing: bool, hired: bool
) -> Decimal:
    """What the collaborator is paid: their base pay plus their financing share."""
    return Decimal(collaborator_pay) + collaborator_fee(price, financing, hired)
