from shipping import shipping_fee

assert shipping_fee(4999) == 499
assert shipping_fee(5000) == 0, "Orders of exactly $50 should ship free"
assert shipping_fee(5001) == 0
