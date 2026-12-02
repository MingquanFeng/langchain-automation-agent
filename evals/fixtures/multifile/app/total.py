from .tax import tax_amount


def discounted_total(price: int, discount: int) -> int:
    return price + discount + tax_amount(price)
