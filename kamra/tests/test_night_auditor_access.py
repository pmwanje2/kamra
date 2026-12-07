"""Role and property boundaries for the Night Auditor's desk and till reads."""

import frappe
from frappe.tests import IntegrationTestCase

from kamra import accounting, allocation, api, tape_queue
from kamra.tests.test_property_scope import _guest, _property, _record, _stay


class TestNightAuditorAccess(IntegrationTestCase):
	def test_read_and_pin_roles(self):
		for fn in (api.property_locale, api.cashier_pin_status, api.verify_cashier_pin,
		           api.reservation_detail, api.folio_invoice, api.reservation_folios):
			with self.subTest(endpoint=fn.__name__):
				self.assertIn("Night Auditor", fn._kamra_roles)

	def test_restricted_roles(self):
		for fn in (api.amend_stay, api.amend_stay_preview, api.move_room,
		           api.add_folio_charge, api.add_folio_payments, api.close_folio,
		           api.create_booking, allocation.apply_allocation, tape_queue.quick_assign_room,
		           api.set_housekeeping_status, api.refund_security_deposit, api.refund_folio_payment,
		           accounting.export_invoices, api.guests_with_stats, api.tape_chart,
		           api.availability_calendar):
			with self.subTest(endpoint=fn.__name__):
				self.assertNotIn("Night Auditor", fn._kamra_roles)

	def test_other_property_reads_denied(self):
		home = _property("TEST Auditor H1")
		other = _property("TEST Auditor H2")
		other_guest = _guest("AuditorScope")
		reservation = _stay(other_guest, other)
		home_guest = _guest("AuditorHome")
		home_stay = _stay(home_guest, home)
		home_folio = _record("Folio", home)
		frappe.db.set_value("Folio", home_folio, "guest", home_guest)
		for _ in range(5):
			stay = _stay(home_guest, other)
			frappe.db.set_value("Reservation", stay, "check_in_date", "2099-12-01")
			folio = _record("Folio", other)
			frappe.db.set_value("Folio", folio, "guest", home_guest)
		user = frappe.get_doc({
			"doctype": "User", "email": "night.auditor.scope@test.local",
			"first_name": "Auditor", "send_welcome_email": 0,
			"roles": [{"role": "Night Auditor"}],
		}).insert(ignore_permissions=True)
		frappe.get_doc({
			"doctype": "User Permission", "user": user.name,
			"allow": "Property", "for_value": home,
		}).insert(ignore_permissions=True)
		frappe.clear_cache(user=user.name)
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user(user.name)  # nosemgrep: frappe-setuser -- restricted test persona
		for fn, record in ((api.reservation_detail, reservation), (api.folio_invoice, folio)):
			with self.subTest(endpoint=fn.__name__):
				with self.assertRaisesRegex(frappe.PermissionError, f"don't have access to {other}"):
					fn(record)

		self.assertEqual(api.linked_records("Reservation", home_stay)["guest"], home_guest)
		with self.assertRaisesRegex(frappe.PermissionError, f"don't have access to {other}"):
			api.linked_records("Reservation", reservation)

		with self.subTest(guest=other_guest):
			with self.assertRaisesRegex(frappe.PermissionError, "don't have access to this guest"):
				api.linked_records("Guest", other_guest)
		links = api.linked_records("Guest", home_guest)
		self.assertEqual([r.name for r in links["reservations"]], [home_stay])
		self.assertEqual([f.name for f in links["folios"]], [home_folio])
