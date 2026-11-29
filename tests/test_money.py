import pytest

from app import money


@pytest.mark.parametrize(
    ("subtotal", "percent", "expected"),
    [
        (333, 10, 33),      # 33.3 -> floored, never rounded up
        (5, 10, 0),         # sub-cent discount rounds to zero
        (9999, 15, 1499),   # 1499.85 -> 1499
        (1000, 10, 100),
        (0, 10, 0),
        (1234, 100, 1234),  # 100% makes the order free, not negative
        (1234, 0, 0),
    ],
)
def test_percent_discount_is_floored_and_capped(subtotal: int, percent: int, expected: int):
    discount = money.percent_discount(subtotal, percent)
    assert discount == expected
    assert 0 <= subtotal - discount <= subtotal


def test_percent_discount_is_exact_for_large_amounts():
    # A float implementation drifts here; integer arithmetic does not.
    assert money.percent_discount(10**15 + 1, 10) == 10**14


@pytest.mark.parametrize("percent", [-1, 101])
def test_percent_discount_rejects_out_of_range_percent(percent: int):
    with pytest.raises(ValueError):
        money.percent_discount(100, percent)


@pytest.mark.parametrize(("cents", "text"), [(0, "0.00"), (5, "0.05"), (1999, "19.99"),
                                             (100, "1.00"), (123456789, "1234567.89")])
def test_fmt(cents: int, text: str):
    assert money.fmt(cents) == text
