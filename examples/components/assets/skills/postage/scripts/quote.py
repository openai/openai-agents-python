"""Calculate the standard quote with integer cents and kilograms rounded up."""

import json
import sys
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

weight = Decimal(sys.argv[1])
if not weight.is_finite() or not 0 < weight <= 25:
    raise ValueError("Enter a weight above zero and at most 25 kg.")
rates = json.loads(Path("assets/rates.json").read_text(encoding="utf-8"))
kilograms = int(weight.to_integral_value(rounding=ROUND_CEILING))
cents = rates["base"] + kilograms * rates["per_kg"]
print(f"Shipping quote - USD {cents / 100:.2f} for {kilograms} billable kg")
