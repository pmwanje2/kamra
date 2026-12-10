"""Transactional outlet redemption contract on a checked-in stay."""

import json
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days

from kamra import packages
from kamra.authz import act_as
from kamra.ledger import ensure_default_transaction_codes
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	charges,
	ensure_user,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestOutletRedemption(AuditTestCase):
	properties = ("UT Outlet Redemption",)

	def setUp(self):
		super().setUp()
		self.at(TODAY)
		prop = make_property(self.properties[0], business_date=TODAY)
		rt = make_room_type(prop, "DLX")
		room = make_room(prop, rt, "101")
		ensure_default_transaction_codes()
		self.res = make_reservation(prop, rt, TODAY, add_days(TODAY, 2), status="Checked In", room=room)
		self.row = frappe.get_doc({
			"doctype": "Reservation Package Allowance", "reservation": self.res.name,
			"property": prop, "element_name": "Lunch", "business_date": TODAY,
			"transaction_code": "1400", "allocated_amount": 10, "status": "Open",
		}).insert(ignore_permissions=True)
		self.ref = f"sale/{self.res.name}"

	def lines(self, amount):
		return [{"row": self.row.name, "amount": amount}]

	def apply(self, amount=10):
		return packages.apply_outlet_redemption(self.res.name, json.dumps(self.lines(amount)), self.ref, TODAY, "Cafe")

	def reverse(self, amount=None):
		if amount is None:
			return packages.reverse_outlet_redemption(self.ref)
		return packages.reverse_outlet_redemption(self.ref, self.lines(amount), return_ref=f"return-{amount}")

	def entries(self):
		return frappe.get_all("Folio Ledger Entry", filters={"source_name": self.row.name, "ledger": "Package"},
			fields=["transaction_code", "debit", "credit"], as_list=True)

	def test_apply_writes_package_ledger_debit(self):
		self.apply(9.995)
		self.row.reload()
		self.assertEqual((self.row.consumed_amount, self.row.remaining_amount, self.row.status), (10, 0, "Consumed"))
		self.assertIn(("1400", 10, 0), self.entries())

	def test_apply_idempotent_per_source_ref(self):
		first = self.apply()
		entries = self.entries()
		self.assertEqual(first, self.apply())
		self.assertEqual(entries, self.entries())

	def test_conflicting_replay(self):
		self.apply(5)
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)conflict"):
			self.apply(6)
		self.assertEqual(self.row.reload().consumed_amount, 5)

	def test_reverse_open_row_credits_back(self):
		self.apply()
		first = self.reverse()
		self.row.reload()
		self.assertEqual((self.row.consumed_amount, self.row.remaining_amount, self.row.status), (0, 10, "Open"))
		entries = self.entries()
		self.assertEqual(entries.count(("1400", 0, 10)), 2)  # opening balance and refund
		self.assertEqual(first, self.reverse())
		self.assertEqual(entries, self.entries())

	def test_reverse_settled_row_moves_to_breakage(self):
		self.apply(7)
		packages.settle_package_breakage(self.res.name, TODAY)
		self.reverse(4)
		self.row.reload()
		self.assertEqual((self.row.status, self.row.breakage_amount, self.row.remaining_amount), ("Settled", 7, 0))
		self.assertIn(("1410", 4, 0), self.entries())
		self.assertIn(("1400", 0, 4), self.entries())

	def test_partial_returns_are_capped_and_replayable(self):
		self.apply(7)
		self.assertEqual(self.reverse(2), self.reverse(2))
		self.assertEqual(self.row.reload().consumed_amount, 5)
		self.reverse(8)
		self.assertEqual(self.row.reload().remaining_amount, 10)
		entries = self.entries()
		self.reverse()
		self.assertEqual(self.entries(), entries)

	def cashier(self, prop=None, role="URY Cashier"):
		user = ensure_user("ut.redemption.cashier@test.local", [role])
		if prop:
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": user,
					"allow": "Property",
					"for_value": prop,
				}
			).insert(ignore_permissions=True)
			frappe.clear_cache(user=user)
		return user

	@contextmanager
	def outlet_profiles(self, user, *, assigned_to="Cafe", child_exists=True, **flags):
		"""Supply the optional ERPNext tables only. Roles, User Permissions and sales use Bench."""
		from kamra.tests.test_p53_doa_floor_pin import _FakeFrappe

		child = "POS Profile User"
		row = frappe._dict(
			user=user,
			parent=assigned_to,
			parenttype="POS Profile",
			parentfield="applicable_for_users",
			**flags,
		)
		profiles = [
			{
				"name": name,
				"custom_property": self.res.property,
				"disabled": 0,
				"applicable_for_users": [row] if name == assigned_to else [],
			}
			for name in ("Cafe", "Bar")
		]
		tables = {"POS Profile": profiles}
		if child_exists:
			tables[child] = [row]
		site = _FakeFrappe(
			tables=tables,
			meta_fields={
				"POS Profile": {"disabled", "custom_property", "applicable_for_users"},
				child: set(row),
			},
		)
		meta = site.get_meta("POS Profile")
		meta.get_field = (
			lambda field: SimpleNamespace(options=child, fieldtype="Table")
			if field == "applicable_for_users"
			else None
		)

		def profile_doc(*args, **kwargs):
			if not child_exists:
				raise frappe.db.ProgrammingError(1146, "Table 'tabPOS Profile User' doesn't exist")
			return site.get_doc(*args, **kwargs)

		def route(real, optional):
			def read(*args, **kwargs):
				if args and isinstance(args[0], str) and args[0] in ("POS Profile", child):
					return optional(*args, **kwargs)
				return real(*args, **kwargs)

			return read

		with ExitStack() as stack:
			for owner, method, reader in (
				(frappe.db, "table_exists", site.db.table_exists),
				(frappe.db, "exists", site.db.exists),
				(frappe.db, "get_value", site.db.get_value),
				(frappe, "get_meta", lambda dt: meta if dt == "POS Profile" else site.get_meta(dt)),
				(frappe, "get_all", site.get_all),
				(frappe, "get_doc", profile_doc),
			):
				stack.enter_context(patch.object(owner, method, route(getattr(owner, method), reader)))
			yield

	def test_assigned_cashier_can_apply(self):
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user), act_as(user):
			self.apply(4)
		self.assertEqual(self.row.reload().consumed_amount, 4)

	def test_assigned_cashier_can_reverse(self):
		self.apply(4)
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user), act_as(user):
			self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 0)

	def test_empty_outlet_denies_cashier_assigned_elsewhere_at_same_property(self):
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user, assigned_to="Bar"):
			self.assert_denied_both(user)

	def test_property_permission_alone_cannot_authorize_free_text_outlet(self):
		self.assert_denied_both(self.cashier(self.res.property))

	def test_cashier_cannot_reverse_legacy_sale_without_recorded_outlet(self):
		self.legacy(4)
		self.assertFalse(frappe.db.get_value("Outlet Package Redemption", {"source_ref": self.ref}, "outlet"))
		with act_as(self.cashier(self.res.property)), self.assertRaises(frappe.PermissionError):
			self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 4)

	def test_disabled_outlet_assignment_denied(self):
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user, disabled=1):
			self.assert_denied_both(user)

	def test_explicitly_non_enabled_outlet_assignment_denied(self):
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user, enabled=0):
			self.assert_denied_both(user)

	def test_missing_profile_child_table_denied(self):
		user = self.cashier(self.res.property)
		with self.outlet_profiles(user, child_exists=False):
			self.assert_denied_both(user)

	def test_unknown_and_foreign_reversal_denials_are_identical(self):
		self.apply(4)
		errors = []
		messages = []
		with act_as(self.cashier(make_property("UT Redemption Other Property"))):
			for ref in (self.ref, self.ref + "-unknown"):
				frappe.clear_messages()
				with self.assertRaises((frappe.PermissionError, frappe.ValidationError)) as caught:
					packages.reverse_outlet_redemption(ref)
				errors.append((type(caught.exception), str(caught.exception)))
				messages.extend(frappe.get_message_log())
		self.assertEqual(errors[0], errors[1])
		self.assertIs(errors[0][0], frappe.PermissionError)
		self.assertNotIn(self.res.property, errors[0][1])
		self.assertNotIn(self.res.property, str(messages))
		self.assertEqual(self.row.reload().consumed_amount, 4)

	def assert_denied_both(self, user):
		self.apply(4)
		with act_as(user):
			with self.assertRaises(frappe.PermissionError):
				self.apply(4)
			with self.assertRaises(frappe.PermissionError):
				self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 4)

	def test_unassigned_cashier_denied(self):
		self.assert_denied_both(self.cashier())

	def test_other_property_cashier_denied(self):
		self.assert_denied_both(self.cashier(make_property("UT Redemption Other Property")))

	def test_unprivileged_property_user_denied(self):
		self.assert_denied_both(self.cashier(self.res.property, role="Housekeeping"))

	def test_requires_pos_integrator_and_outlet_lane(self):
		for fn in (packages.apply_outlet_redemption, packages.reverse_outlet_redemption):
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[fn], ["POST"])
			self.assertTrue({"POS Integrator", "Hotel Admin", "Kamra Agent", "Front Desk"} <= fn._kamra_roles)
		with patch("frappe.get_roles", return_value=["Housekeeping"]):
			with self.assertRaises(frappe.PermissionError):
				self.apply()
			with self.assertRaises(frappe.PermissionError):
				self.reverse()

	def test_no_overage_posting(self):
		before = charges(self.res.name)
		with self.assertRaises(frappe.ValidationError):
			self.apply(11)
		self.assertEqual(before, charges(self.res.name))
		self.assertEqual(self.row.reload().consumed_amount, 0)
		self.assertFalse(self.entries())

	def test_reversing_an_expired_consumed_row_preserves_the_closed_window(self):
		self.apply()
		frappe.db.set_value("Property", self.res.property, "business_date", add_days(TODAY, 2))
		self.reverse(3)
		self.row.reload()
		self.assertEqual((self.row.status, self.row.remaining_amount, self.row.breakage_amount), ("Settled", 0, 3))
		self.assertIn(("1410", 3, 0), self.entries())

	def test_restricted_property_cannot_apply_or_reverse(self):
		self.apply(1)
		with patch("kamra.authz.restricted_properties", return_value={"Another Property"}):
			with self.assertRaises(frappe.PermissionError):
				self.apply(1)
			with self.assertRaises(frappe.PermissionError):
				self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 1)

	def legacy(self, amount):
		return packages.consume_package_allowance(self.res.name, transaction_code="1400",
			amount=amount, business_date=TODAY, source_ref=self.ref)

	def test_explicit_then_legacy(self):
		self.apply(3)
		self.legacy(3)
		self.assertEqual(self.row.reload().consumed_amount, 3)
		self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 0)

	def test_legacy_then_explicit(self):
		self.legacy(3)
		self.apply(3)
		self.assertEqual(self.row.reload().consumed_amount, 3)
		self.reverse()
		self.assertEqual(self.row.reload().consumed_amount, 0)

	def test_equal_partial_returns_and_conflicting_replay(self):
		self.apply()
		for ref in ("A", "A", "B", "B"):
			packages.reverse_outlet_redemption(self.ref, self.lines(2), return_ref=ref)
		self.assertEqual(self.row.reload().consumed_amount, 6)
		with self.assertRaisesRegex(frappe.ValidationError, "(?i)conflict"):
			packages.reverse_outlet_redemption(self.ref, self.lines(4), return_ref="A")
		self.reverse(10)
		self.assertEqual(self.row.reload().consumed_amount, 0)

	def test_open_allowances_spent_in_expiry_order(self):
		early = frappe.copy_doc(self.row)
		early.valid_until = TODAY
		early.insert(ignore_permissions=True)
		with self.assertRaises(frappe.ValidationError):
			self.apply(3)
		self.assertEqual(self.row.reload().consumed_amount, 0)
		self.assertEqual(early.reload().consumed_amount, 0)

	def test_whole_ugx(self):
		make_property(self.res.property, currency="UGX", business_date=TODAY)
		self.apply(3.5)
		self.assertEqual(self.row.reload().consumed_amount, 4)
		self.reverse(1.5)
		self.assertEqual(self.row.reload().consumed_amount, 2)

	def test_unknown_sale_rejected(self):
		with self.assertRaisesRegex(frappe.ValidationError, "Unknown redemption"):
			self.reverse()

	def test_unrelated_row_rejected(self):
		self.apply()
		with self.assertRaisesRegex(frappe.ValidationError, "original redemption"):
			packages.reverse_outlet_redemption(self.ref, [{"row": "unrelated", "amount": 1}])


class TestOpeningCredit(IntegrationTestCase):
	def test_two_sessions_see_one_opening_credit(self):
		mode = frappe.db.sql("SELECT @@SESSION.innodb_snapshot_isolation")[0][0]
		self.addCleanup(frappe.db.sql, "SET SESSION innodb_snapshot_isolation=%s", (mode,))
		for snapshot_isolation in (1, 0):
			with self.subTest(snapshot_isolation=snapshot_isolation):
				frappe.db.sql("SET SESSION innodb_snapshot_isolation=%s", (snapshot_isolation,))
				self._spend_from_stale_snapshot(snapshot_isolation)

	def _spend_from_stale_snapshot(self, snapshot_isolation):
		from kamra.tests.test_advance_3dp_precision_r12 import receipt_fixture
		from kamra.tests.test_invoice_corrections import _second_connection

		with receipt_fixture("USD") as (room, _, _other):
			prop, rt = frappe.db.get_value("Room", room, ["property", "room_type"])
			frappe.db.set_value("Property", prop, "business_date", TODAY)
			ensure_default_transaction_codes()
			res = make_reservation(prop, rt, TODAY, add_days(TODAY, 2), status="Checked In", room=room)
			row = frappe.get_doc({
				"doctype": "Reservation Package Allowance", "reservation": res.name, "property": prop,
				"element_name": "Lunch", "business_date": TODAY, "transaction_code": "1400",
				"allocated_amount": 10, "status": "Open",
			}).insert()
			frappe.db.commit()  # nosemgrep: frappe-manual-commit -- publish two-session fixture
			self.assertEqual(frappe.db.sql("SELECT @@SESSION.tx_isolation, @@SESSION.innodb_snapshot_isolation")[0],
			                 ("REPEATABLE-READ", snapshot_isolation))
			filters = {"ledger": "Package", "source_name": row.name}
			self.assertFalse(frappe.db.exists("Folio Ledger Entry", filters))
			lines = [{"row": row.name, "amount": 3}]
			first = _second_connection()
			try:
				with patch.object(frappe.local, "db", first):
					first.sql("SET SESSION innodb_snapshot_isolation=%s", (snapshot_isolation,))
					packages.apply_outlet_redemption(res.name, lines, res.name + "-1", TODAY, "Cafe")
					first.commit()
			finally:
				first.close()
			second_sale = (res.name, lines, res.name + "-2", TODAY, "Cafe")
			if snapshot_isolation:
				with self.assertRaises(frappe.QueryDeadlockError) as conflict:
					packages.apply_outlet_redemption(*second_sale)
				self.assertEqual(conflict.exception.__cause__.args[0], 1020)
				# The caller owns the transaction. Retry the identical sale in a fresh request.
				frappe.db.rollback()
			posted = packages.apply_outlet_redemption(*second_sale)
			self.assertEqual(packages.apply_outlet_redemption(*second_sale), posted)
			entries = frappe.db.sql("""SELECT credit, debit FROM `tabFolio Ledger Entry`
				WHERE ledger='Package' AND source_name=%s FOR UPDATE""", row.name)
			self.assertEqual(sorted(entries), [(0, 3), (0, 3), (10, 0)])
