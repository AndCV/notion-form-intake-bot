from decimal import Decimal

from lib.financing import client_fee, client_total, collaborator_fee, owner_fee, receipt_amount


def test_financed_work_adds_15_percent_to_the_client_and_splits_it_8_and_7():
    """protects: the client pays 15% more; 8% of the price goes to the collaborator and the rest is the business's;
    fails_when: any of the three amounts is off;
    no_claim: rounding is covered separately."""
    price = Decimal(15000)
    assert client_fee(price, True) == 2250
    assert collaborator_fee(price, True) == 1200
    assert owner_fee(price, True) == 1050
    assert client_total(price, True) == 17250


def test_unfinanced_work_has_no_fees():
    """protects: services without financing keep their amounts;
    fails_when: any fee appears when financing is off;
    no_claim: none beyond protects."""
    price = Decimal(15000)
    assert (client_fee(price, False), collaborator_fee(price, False), owner_fee(price, False)) == (0, 0, 0)
    assert client_total(price, False) == price
    assert receipt_amount(price, Decimal(5000), False) == 5000


def test_collaborator_receipt_is_base_pay_plus_their_8_percent():
    """protects: the collaborator's receipt grows by 8% of the price when financed;
    fails_when: the base pay is changed or the share is taken from the pay instead of the price;
    no_claim: none beyond protects."""
    assert receipt_amount(Decimal(15000), Decimal(5000), True) == 6200


def test_fees_round_to_whole_colones():
    """protects: the amounts on documents are whole colones and the owner's share is what is left;
    fails_when: a half colon is dropped or the parts don't add up to the client's fee;
    no_claim: none beyond protects."""
    price = Decimal(1234)
    assert client_fee(price, True) == 185  # 185.1
    assert collaborator_fee(price, True) == 99  # 98.72
    assert owner_fee(price, True) == client_fee(price, True) - collaborator_fee(price, True)
