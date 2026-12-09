"""Transaction codes reserved for folio settlement difference clearing."""

SETTLEMENT_CHARGE_TYPES = {"9400": "Exchange Difference", "9410": "Payment Difference"}


def is_settlement_charge(row):
	code = row.get("transaction_code")
	return row.get("auto_posted") and code in SETTLEMENT_CHARGE_TYPES and row.charge_type == SETTLEMENT_CHARGE_TYPES[code]
