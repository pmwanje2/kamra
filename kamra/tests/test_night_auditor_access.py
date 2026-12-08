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


from kamra.tests.audit_fixtures import AuditTestCase, PROP_A, TODAY, YESTERDAY, ensure_user, make_property


class TestApprovedClose(AuditTestCase):
	def test_suzanne_executes_only_live_finance_approval(self):
		from unittest.mock import patch
		from kamra import folio, night_audit as na, settings

		self.at(TODAY)
		make_property(PROP_A, business_date=YESTERDAY)
		settings.write_kv(PROP_A, "allow_na_gl_variance_override", "1")
		settings.clear_cache(PROP_A)
		self.addCleanup(settings.clear_cache)
		finance = ensure_user("accounts.k1@test.local", ["Accounts Manager"])
		suzanne = ensure_user("suzanne.k1@test.local", ["Night Auditor"])
		key = "gl_control_tieout"
		note = "Finance reviewed the invoice"
		payload = {"status": "Variance", "controls": [{"status": "Variance"}], "category": "2",
		           "approvable": True, "fingerprint": "0123456789abcdef", "variance_kind": "timing",
		           "reconciling_items": [{"reason": "later_posting_date_unconsolidated"}]}
		with patch.object(na, "_fetch_gl_control_tieout", return_value=payload), patch.object(
			na, "run_checks", side_effect=lambda prop, bd, *args: [na.check_gl_control_tieout(prop, bd)]
		):
			frappe.set_user(suzanne)  # nosemgrep: frappe-setuser -- test executor persona
			with self.assertRaises(frappe.PermissionError):
				na.eod_acknowledge(PROP_A, key, note)
			with self.assertRaises(frappe.PermissionError):
				folio.run_night_audit(PROP_A, mode="manual", acknowledge=[key], note=note)
			frappe.set_user(finance)  # nosemgrep: frappe-setuser -- test approval persona
			na.eod_acknowledge(PROP_A, key, note)
			frappe.set_user(suzanne)  # nosemgrep: frappe-setuser -- test executor persona
			payload["fingerprint"] = "fedcba9876543210"
			with self.assertRaisesRegex(frappe.ValidationError, "HSP-NA-GL-003"):
				folio.run_night_audit(PROP_A, mode="manual", acknowledge=[key], note=note)
			payload["fingerprint"] = "0123456789abcdef"
			result = folio.run_night_audit(PROP_A, mode="manual")
			self.assertEqual(result["acknowledged"], [key])

	def test_alert_delivery_respects_recipient_property_scope(self):
		from unittest.mock import patch
		from kamra import night_audit

		users = [frappe._dict(name=n, email=n) for n in ("allowed", "other", "unrestricted")]
		scopes = {"allowed": {PROP_A}, "other": {"Property B"}, "unrestricted": None}
		with (
			patch.object(frappe, "get_all", side_effect=[[u.name for u in users], users]),
			patch("kamra.authz.restricted_properties", side_effect=scopes.get),
			patch.object(frappe, "get_doc") as notification,
			patch.object(frappe, "sendmail") as mail,
			patch("kamra.notifications.record"),
		):
			night_audit.alert_staff(PROP_A, ("Accounts Manager",), "Test", "Test")
		self.assertEqual({c.args[0]["for_user"] for c in notification.call_args_list}, {"allowed", "unrestricted"})
		self.assertEqual({c.kwargs["recipients"][0] for c in mail.call_args_list}, {"allowed", "unrestricted"})
