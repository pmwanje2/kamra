# Copyright (c) 2026, Kamra and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ExchangeRate(Document):
	def validate(self):
		from kamra.ledger import validate_exchange_terms

		validate_exchange_terms(self.service_tax_pct, self.max_exchange)
