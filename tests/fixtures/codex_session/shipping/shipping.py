def shipping_fee(subtotal_cents: int) -> int:
    return 0 if subtotal_cents > 5000 else 499
