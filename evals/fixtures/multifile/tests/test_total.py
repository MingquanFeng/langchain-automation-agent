import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.tax import tax_amount
from app.total import discounted_total


def test_tax_is_ten_percent():
    assert tax_amount(100) == 10


def test_discount_is_subtracted_before_tax_is_added():
    assert discounted_total(100, 15) == 95
