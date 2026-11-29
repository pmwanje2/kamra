# Copyright (c) 2026, Kamra and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ExchangeTransaction(Document):
	def get_formatted(self, fieldname, *args, **kwargs):
		if fieldname in ("local_amount", "service_tax", "net_local"):
			from kamra.ledger import (
				_booked_exchange_amounts,
				_fmt_currency,
				currency_precision,
				home_currency,
			)

			amount = self.get(fieldname)
			if fieldname == "net_local" and not amount and not self.net_rate:
				amount = _booked_exchange_amounts(self.property, [self.name]).get(self.name)
				if amount is None:
					return "—"
			return f"{home_currency(self.property)} {_fmt_currency(amount, currency_precision(self.property))}"
		return super().get_formatted(fieldname, *args, **kwargs)
