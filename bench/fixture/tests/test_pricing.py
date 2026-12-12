from inventory.pricing import apply_discount, round_money


def test_discount():
    assert apply_discount(200.0, 10) == 180.0


def test_round_half_up():
    assert round_money(2.675) == 2.68
