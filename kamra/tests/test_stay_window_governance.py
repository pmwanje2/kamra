"""K-S2: Stay-window audited sign-off and ERPNext credit-note evidence (K2-11..K2-15).

Covers Finance/Hotel Admin sign-off on audited nights, Front Desk / agent / wrong-PIN /
missing-reason refusals, manager_resign policy-off waiver logging, and ERPNext credit-note
evidence for closed/invoiced folios.
"""

from __future__ import annotations

from unittest.mock import patch

import frappe
from frappe.utils import flt

from kamra import api, ledger, night_audit, room_statistics
from kamra import folio as folio_mod
from kamra.ledger import ensure_default_transaction_codes
from kamra.settings import clear_cache, write_kv
from kamra.tests.audit_fixtures import (
	TODAY,
	AuditTestCase,
	d,
	ensure_user,
	guest_folio,
	make_guest,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)
from kamra.tests.test_fiscal_folio import OwnedSalesInvoiceFixture

PROP = "UT Marina Governance Hotel"
DESK = "ks2-desk@harbourview.test"
FINANCE = "ks2-finance@harbourview.test"
ADMIN_USER = "ks2-admin@harbourview.test"
AGENT = "ks2-agent@harbourview.test"

_MODULES = (
	"kamra.folio",
	"kamra.business_date",
	"kamra.ledger",
	"kamra.checkout",
)


class _CreditNoteSalesInvoiceFixture(OwnedSalesInvoiceFixture):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# Mirror production ERPNext read permissions for Finance and Hotel Admin
		dt = frappe.get_doc("DocType", "Sales Invoice")
		existing = {p.role for p in dt.permissions}
		added = False
		for role in ("Finance", "Hotel Admin"):
			if role not in existing:
				dt.append("permissions", {"role": role, "read": 1})
				added = True
		if added:
			dt.save(ignore_permissions=True)
			frappe.clear_cache(doctype="Sales Invoice")


class TestStayWindowGovernance(_CreditNoteSalesInvoiceFixture, AuditTestCase):
	properties = (PROP,)

	def setUp(self):
		super().setUp()
		self.at(TODAY, *_MODULES)
		self._stack.enter_context(
			patch("kamra.kamra.doctype.reservation.reservation.today", return_value=TODAY)
		)
		ensure_default_transaction_codes()
		make_property(
			PROP,
			country="Uganda",
			currency="UGX",
			business_date=TODAY,
			company="Marina Governance Ltd",
			gst_mode="Fixed",
			gst_rate_low=0,
			gst_rate_high=0,
			rates_include_tax=0,
			room_levy_per_night=0,
			room_levy_percent=0,
			require_cashier_pin=0,
		)
		self.addCleanup(clear_cache, PROP)
		write_kv(PROP, "use_cashier_tills", 0)
		write_kv(PROP, "approval_pin_manager_resign", 1)
		clear_cache(PROP)
		self.rt = make_room_type(PROP, "STD", base_price=400000, adults_capacity=2)
		self.room = make_room(PROP, self.rt, "401")
		self.room2 = make_room(PROP, self.rt, "402")

		for user, role in (
			(DESK, "Front Desk"),
			(FINANCE, "Finance"),
			(ADMIN_USER, "Hotel Admin"),
			(AGENT, "Kamra Agent"),
		):
			ensure_user(user, [role])
			frappe.db.delete("Cashier PIN", {"name": user})
			frappe.get_doc({"doctype": "Cashier PIN", "user": user, "pin": "4321"}).insert(ignore_permissions=True)

	def _set_business_date(self, day: str):
		frappe.db.set_value("Property", PROP, "business_date", day)
		frappe.clear_document_cache("Property", PROP)
		self.at(day, *_MODULES)
		self._stack.enter_context(
			patch("kamra.kamra.doctype.reservation.reservation.today", return_value=day)
		)

	def _as_user(self, user: str, fn, *args, **kwargs):
		prev = frappe.session.user
		frappe.set_user(user)  # nosemgrep: frappe-setuser -- test helper switching user context
		try:
			return fn(*args, **kwargs)
		finally:
			frappe.set_user(prev)  # nosemgrep: frappe-setuser -- test helper switching user context

	def _make_audited_stay(self):
		self._set_business_date(d(-3))
		res = make_reservation(
			PROP, self.rt, d(-3), TODAY, status="Checked In", room=self.room,
			guest=make_guest("Tariq", last_name="Al-Mansoor"),
		)
		for offset in (-3, -2, -1):
			self._set_business_date(d(offset))
			folio_mod.post_room_night(res, d(offset))
		self._set_business_date(TODAY)
		res.reload()
		return res, guest_folio(res.name)

	# K2-11
	def test_k2_11_audited_night_finance_signoff_reverses_today_keeps_closed_day_room(self):
		res, f_name = self._make_audited_stay()
		bn = self._as_user(DESK, api.amend_stay_preview, res.name, d(-3), d(-1))["billed_nights"]
		self.assertEqual([n["date"] for n in bn["nights"]], [d(-1)])
		self.assertEqual(bn["nights"][0]["state"], "audited")
		self.assertTrue(bn["requires"]["supervisor"])

		out = self._as_user(
			DESK,
			api.amend_stay,
			res.name,
			d(-3),
			d(-1),
			confirm_price=1,
			confirm_reversal=bn["token"],
			reversal_supervisor_user=FINANCE,
			reversal_supervisor_pin="4321",
			reversal_reason="Guest departed a day early per manager log",
		)
		self.assertEqual(out["reversed_nights"], [d(-1)])
		self.assertEqual(out["reversed_credit"], 400000)

		doc = frappe.get_doc("Folio", f_name)
		rev = next(c for c in doc.charges if c.reversal_of and str(c.stay_date) == d(-1))
		self.assertEqual(str(rev.posting_date), TODAY)
		self.assertEqual(flt(doc.grand_total), 800000.0)

		# Closed day d(-1) still counts the room sold under STANDS_ON_ITS_DATE
		stats = room_statistics.posted_rooms(PROP, d(-1), d(-1))
		self.assertGreaterEqual(stats["rooms_sold"], 1)

		log = frappe.db.get_value(
			"Agent Action Log",
			{"action_type": "stay_charges_reversed", "reference_name": res.name},
			["approver", "rationale"],
			as_dict=True,
			order_by="creation desc",
		)
		self.assertEqual(log.approver, FINANCE)

	# K2-12
	def test_k2_12_audited_night_refused_for_desk_agent_wrong_pin_and_blank_reason(self):
		res, _ = self._make_audited_stay()
		bn = self._as_user(DESK, api.amend_stay_preview, res.name, d(-3), d(-1))["billed_nights"]

		# 1. Front Desk self-approving with Front Desk PIN -> refused
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
			self._as_user(
				DESK, api.amend_stay, res.name, d(-3), d(-1),
				confirm_price=1, confirm_reversal=bn["token"],
				reversal_supervisor_user=DESK, reversal_supervisor_pin="4321",
				reversal_reason="Desk attempt",
			)

		# 2. Agent origin (even with valid Finance credentials) -> refused, recoverable=False
		with patch("kamra.approval_policy.is_agent_origin", return_value=True):
			with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
				self._as_user(
					AGENT, api.amend_stay, res.name, d(-3), d(-1),
					confirm_price=1, confirm_reversal=bn["token"],
					reversal_supervisor_user=FINANCE, reversal_supervisor_pin="4321",
					reversal_reason="Agent attempt",
				)
			self.assertFalse((frappe.local.response.get("refusal") or {}).get("recoverable"))

		# 3. Wrong Finance PIN -> refused
		with self.assertRaises((frappe.ValidationError, frappe.PermissionError)):
			self._as_user(
				DESK, api.amend_stay, res.name, d(-3), d(-1),
				confirm_price=1, confirm_reversal=bn["token"],
				reversal_supervisor_user=FINANCE, reversal_supervisor_pin="9999",
				reversal_reason="Wrong PIN",
			)

		# 4. Blank reason -> refused
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
			self._as_user(
				DESK, api.amend_stay, res.name, d(-3), d(-1),
				confirm_price=1, confirm_reversal=bn["token"],
				reversal_supervisor_user=FINANCE, reversal_supervisor_pin="4321",
				reversal_reason="   ",
			)

		res.reload()
		self.assertEqual(str(res.check_out_date), TODAY)

	# K2-13
	def test_k2_13_manager_resign_policy_off_records_waiver_for_finance_or_admin(self):
		res, _ = self._make_audited_stay()
		write_kv(PROP, "approval_pin_manager_resign", 0)
		clear_cache(PROP)

		bn = self._as_user(FINANCE, api.amend_stay_preview, res.name, d(-3), d(-1))["billed_nights"]

		# Front Desk STILL cannot waive Finance role even when manager_resign policy is off
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-002"):
			self._as_user(
				DESK, api.amend_stay, res.name, d(-3), d(-1),
				confirm_price=1, confirm_reversal=bn["token"],
				reversal_reason="Desk cannot waive",
			)

		# Finance signs off without PIN -> succeeds & logs approval_waived_by_policy
		self._as_user(
			FINANCE, api.amend_stay, res.name, d(-3), d(-1),
			confirm_price=1, confirm_reversal=bn["token"],
			reversal_reason="Verified early departure",
		)
		waiver = frappe.db.get_value(
			"Agent Action Log",
			{"action_type": "approval_waived_by_policy", "reference_name": res.name},
			["approver", "before_snapshot"],
			as_dict=True,
			order_by="creation desc",
		)
		self.assertIsNotNone(waiver)
		self.assertEqual(waiver.approver, FINANCE)
		self.assertIn("manager_resign", waiver.before_snapshot or "")

	def _make_closed_erp_invoiced_stay(self, *, room: str | None = None):
		res = make_reservation(
			PROP, self.rt, TODAY, d(3), status="Checked In", room=room or self.room2,
			guest=make_guest("Claire", last_name="Diallo"),
		)
		ledger.force_advance_bill(res.name, nights="entire")
		f_name = guest_folio(res.name)
		sinv = "ACC-SINV-KS2-" + frappe.generate_hash(length=6)
		self.link_sales_invoice(f_name, sinv)
		frappe.db.set_value("Folio", f_name, "status", "Closed")
		return res, f_name, sinv

	def _insert_credit_note(self, sinv: str, folio_name: str, amount: float, *, docstatus: int = 1, self_update: int = 0) -> str:
		cn_name = "ACC-CN-KS2-" + frappe.generate_hash(length=6)
		frappe.get_doc({
			"doctype": "Sales Invoice",
			"name": cn_name,
			"docstatus": docstatus,
			"is_return": 1,
			"return_against": sinv,
			"kamra_ref": folio_name,
			"company": "Marina Governance Ltd",
			"currency": "UGX",
			"grand_total": -abs(amount),
			"update_outstanding_for_self": self_update,
		}).db_insert()
		return cn_name

	# K2-14
	def test_k2_14_erp_credit_note_covers_night_finance_signs_closed_folio_untouched_and_logged(self):
		res, f_name, sinv = self._make_closed_erp_invoiced_stay()
		cn = self._insert_credit_note(sinv, f_name, 400000, docstatus=1)
		charges_before = len(frappe.get_doc("Folio", f_name).charges)

		bn = self._as_user(FINANCE, api.amend_stay_preview, res.name, TODAY, d(2))["billed_nights"]
		self.assertIsNotNone(bn)
		self.assertEqual(bn["blocked"], [])
		self.assertTrue(bn["requires"]["supervisor"])
		self.assertIn(cn, bn["by_folio"][0].get("credit_notes") or [])

		self._as_user(
			FINANCE,
			api.amend_stay,
			res.name,
			TODAY,
			d(2),
			confirm_price=1,
			confirm_reversal=bn["token"],
			reversal_supervisor_user=FINANCE,
			reversal_supervisor_pin="4321",
			reversal_reason="Credit note issued in ERPNext for unused night",
		)
		res.reload()
		self.assertEqual(str(res.check_out_date), d(2))
		# Closed folio completely untouched
		self.assertEqual(len(frappe.get_doc("Folio", f_name).charges), charges_before)
		self.assertEqual(frappe.db.get_value("Folio", f_name, "status"), "Closed")

		log = frappe.db.get_value(
			"Agent Action Log",
			{"action_type": "stay_charges_reversed", "reference_name": res.name},
			["approver", "rationale", "after_snapshot"],
			as_dict=True,
			order_by="creation desc",
		)
		self.assertIsNotNone(log)
		self.assertEqual(log.approver, FINANCE)
		self.assertIn(cn, log.rationale or "")
		self.assertIn(cn, log.after_snapshot or "")

	# K2-15
	def test_k2_15_draft_too_small_or_cancelled_credit_note_still_refused(self):
		for idx, (label, docstatus, amount, self_update) in enumerate((
			("draft", 0, 400000, 0),
			("too_small", 1, 399999, 0),
			("cancelled", 2, 400000, 0),
			("self_updating", 1, 400000, 1),
		), start=1):
			with self.subTest(case=label):
				sub_room = make_room(PROP, self.rt, f"41{idx}")
				res, f_name, sinv = self._make_closed_erp_invoiced_stay(room=sub_room)
				self._insert_credit_note(sinv, f_name, amount, docstatus=docstatus, self_update=self_update)
				bn = self._as_user(FINANCE, api.amend_stay_preview, res.name, TODAY, d(2))["billed_nights"]
				self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in bn["blocked"]))
				with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-003"):
					self._as_user(
						FINANCE,
						api.amend_stay,
						res.name,
						TODAY,
						d(2),
						confirm_price=1,
						confirm_reversal=bn["token"],
						reversal_supervisor_user=FINANCE,
						reversal_supervisor_pin="4321",
						reversal_reason=f"Attempt with {label} credit note",
					)
				res.reload()
				self.assertEqual(str(res.check_out_date), d(3))

	# R1 P1-2: Shared closed Group Master folio — one credit note cannot settle two stays
	def test_r1_p1_2_shared_closed_master_folio_credit_note_cannot_settle_two_stays(self):
		out = api.create_group_with_rooming_list(
			PROP,
			"UT Closed Master CN Group",
			TODAY,
			d(3),
			[{"room_type": self.rt, "rooms_blocked": 2}],
			[
				{"room_type": self.rt, "guest_name": "Master CN Guest One"},
				{"room_type": self.rt, "guest_name": "Master CN Guest Two"},
			],
		)
		gb_name = out["group_booking"]
		r1, r2 = out["created"][:2]
		rm1 = make_room(PROP, self.rt, "421")
		rm2 = make_room(PROP, self.rt, "422")
		frappe.db.set_value("Reservation", r1, "room", rm1)
		frappe.db.set_value("Reservation", r2, "room", rm2)

		master = folio_mod.open_group_folio(gb_name)
		for rname in (r1, r2):
			frappe.get_doc({
				"doctype": "Routing Instruction",
				"property": PROP,
				"reservation": rname,
				"target_type": "Group Master",
				"codes": [{"charge_type": "Room"}],
			}).insert(ignore_permissions=True)
		ledger.force_advance_bill(r1, nights="entire")
		ledger.force_advance_bill(r2, nights="entire")

		sinv = "ACC-SINV-MSTR-" + frappe.generate_hash(length=6)
		self.link_sales_invoice(master, sinv)
		frappe.db.set_value("Folio", master, "status", "Closed")

		# Issue ONE UGX 400,000 credit note on the shared master folio
		self._insert_credit_note(sinv, master, 400000, docstatus=1)

		# Stay 1 shortens by 1 night (400k) -> covered by the single 400k credit note -> succeeds
		bn1 = self._as_user(FINANCE, api.amend_stay_preview, r1, TODAY, d(2))["billed_nights"]
		self.assertEqual(bn1["blocked"], [])
		self._as_user(
			FINANCE,
			api.amend_stay,
			r1,
			TODAY,
			d(2),
			confirm_price=1,
			confirm_reversal=bn1["token"],
			reversal_supervisor_user=FINANCE,
			reversal_supervisor_pin="4321",
			reversal_reason="Room 1 shortened against first credit note",
		)
		self.assertEqual(str(frappe.db.get_value("Reservation", r1, "check_out_date")), d(2))

		# Stay 2 tries to shorten by 1 night (400k) against the SAME 400k credit note -> REFUSED KMR-STAY-003!
		bn2 = self._as_user(FINANCE, api.amend_stay_preview, r2, TODAY, d(2))["billed_nights"]
		self.assertTrue(any(b["code"] == "KMR-STAY-003" for b in bn2["blocked"]))
		with self.assertRaisesRegex(frappe.ValidationError, "KMR-STAY-003"):
			self._as_user(
				FINANCE,
				api.amend_stay,
				r2,
				TODAY,
				d(2),
				confirm_price=1,
				confirm_reversal=bn2["token"],
				reversal_supervisor_user=FINANCE,
				reversal_supervisor_pin="4321",
				reversal_reason="Room 2 attempt reusing room 1 credit note",
			)
		self.assertEqual(str(frappe.db.get_value("Reservation", r2, "check_out_date")), d(3))

		# Issue a SECOND UGX 400,000 credit note (total 800,000) -> Stay 2 now succeeds!
		self._insert_credit_note(sinv, master, 400000, docstatus=1)
		bn2_ok = self._as_user(FINANCE, api.amend_stay_preview, r2, TODAY, d(2))["billed_nights"]
		self.assertEqual(bn2_ok["blocked"], [])
		self._as_user(
			FINANCE,
			api.amend_stay,
			r2,
			TODAY,
			d(2),
			confirm_price=1,
			confirm_reversal=bn2_ok["token"],
			reversal_supervisor_user=FINANCE,
			reversal_supervisor_pin="4321",
			reversal_reason="Room 2 shortened after second credit note issued",
		)
		self.assertEqual(str(frappe.db.get_value("Reservation", r2, "check_out_date")), d(2))

	# R1 P1-1: Finance running night_audit.auto_extend_departures must not be blocked by amend_stay's Finance gate
	def test_r1_p1_1_finance_auto_extend_departures_succeeds(self):
		write_kv(PROP, "na_auto_extend", 1)
		clear_cache(PROP)
		rm = make_room(PROP, self.rt, "425")
		res = make_reservation(
			PROP, self.rt, d(-1), TODAY, status="Checked In", room=rm,
			guest=make_guest("Auto", last_name="Extend"),
		)
		out = self._as_user(FINANCE, night_audit.auto_extend_departures, PROP, TODAY)
		row = next(item for item in out if item["reservation"] == res.name)
		self.assertTrue(row["extended"], row)
		res.reload()
		self.assertEqual(str(res.check_out_date), d(1))

	# R2 P1 + R3 P1-1 / P2-1: Isolated bench tests for Cancelled & No Show sibling stays on a shared closed master folio
	def _assert_inactive_sibling_blocks_credit_note_reuse(self, mode: str, room_prefix: str):
		from kamra import no_show

		# Create dedicated rooms BEFORE group creation so inventory check always has 2 free rooms.
		rm1 = make_room(PROP, self.rt, f"{room_prefix}1")
		rm2 = make_room(PROP, self.rt, f"{room_prefix}2")
		out = api.create_group_with_rooming_list(
			PROP,
			f"UT R2 P1 {mode}",
			TODAY,
			d(3),
			[{"room_type": self.rt, "rooms_blocked": 2}],
			[
				{"room_type": self.rt, "guest_name": f"R2P1 {mode} One"},
				{"room_type": self.rt, "guest_name": f"R2P1 {mode} Two"},
			],
		)
		gb_name = out["group_booking"]
		r1, r2 = out["created"][:2]
		frappe.db.set_value("Reservation", r1, "room", rm1)
		frappe.db.set_value("Reservation", r2, "room", rm2)

		master = folio_mod.open_group_folio(gb_name)
		for rname in (r1, r2):
			frappe.get_doc({
				"doctype": "Routing Instruction",
				"property": PROP,
				"reservation": rname,
				"target_type": "Group Master",
				"codes": [{"charge_type": "Room"}],
			}).insert(ignore_permissions=True)
		ledger.force_advance_bill(r1, nights="entire")
		ledger.force_advance_bill(r2, nights="entire")

		if mode == "cancelled":
			api.cancel_reservation(r1, reason="Guest cancelled", waive_fee=1)
		else:
			res1_doc = frappe.get_doc("Reservation", r1)
			pol = no_show.policy(res1_doc.property)
			folio_mod.apply_no_show(res1_doc, pol, no_show.fee_decision(res1_doc, pol), TODAY)

		sinv = f"ACC-SINV-R2P1-{room_prefix}-" + frappe.generate_hash(length=5)
		self.link_sales_invoice(master, sinv)
		frappe.db.set_value("Folio", master, "status", "Closed")

		# Before any credit note, Finance is told the full 1,600,000 shortfall (1.2M sibling + 400k room 2)
		bn_none = self._as_user(FINANCE, api.amend_stay_preview, r2, TODAY, d(2))["billed_nights"]
		blk_none = next(b for b in bn_none["blocked"] if b["code"] == "KMR-STAY-003")
		self.assertEqual(blk_none.get("credit_shortfall"), 1600000)
		with self.assertRaisesRegex(frappe.ValidationError, "1,600,000"):
			self._as_user(
				FINANCE,
				api.amend_stay,
				r2,
				TODAY,
				d(2),
				confirm_price=1,
				confirm_reversal=bn_none["token"],
				reversal_supervisor_user=FINANCE,
				reversal_supervisor_pin="4321",
				reversal_reason=f"Attempt before any credit note ({mode})",
			)

		# Credit note of 1,200,000 covers ONLY room 1's 3 standing nights -> remaining shortfall is 400,000
		self._insert_credit_note(sinv, master, 1200000, docstatus=1)

		bn_blocked = self._as_user(FINANCE, api.amend_stay_preview, r2, TODAY, d(2))["billed_nights"]
		blk_part = next(b for b in bn_blocked["blocked"] if b["code"] == "KMR-STAY-003")
		self.assertEqual(blk_part.get("credit_shortfall"), 400000)
		with self.assertRaisesRegex(frappe.ValidationError, "400,000"):
			self._as_user(
				FINANCE,
				api.amend_stay,
				r2,
				TODAY,
				d(2),
				confirm_price=1,
				confirm_reversal=bn_blocked["token"],
				reversal_supervisor_user=FINANCE,
				reversal_supervisor_pin="4321",
				reversal_reason=f"Attempt reusing {mode} sibling credit note",
			)
		self.assertEqual(str(frappe.db.get_value("Reservation", r2, "check_out_date")), d(3))

		# Issue additional 400,000 credit note (total 1,600,000) -> room 2 shortening now succeeds!
		self._insert_credit_note(sinv, master, 400000, docstatus=1)
		bn_ok = self._as_user(FINANCE, api.amend_stay_preview, r2, TODAY, d(2))["billed_nights"]
		self.assertEqual(bn_ok["blocked"], [])
		self._as_user(
			FINANCE,
			api.amend_stay,
			r2,
			TODAY,
			d(2),
			confirm_price=1,
			confirm_reversal=bn_ok["token"],
			reversal_supervisor_user=FINANCE,
			reversal_supervisor_pin="4321",
			reversal_reason=f"Room 2 shortened after second credit note ({mode})",
		)
		self.assertEqual(str(frappe.db.get_value("Reservation", r2, "check_out_date")), d(2))

	def test_r2_p1_cancelled_sibling_on_shared_master_folio_blocks_credit_note_reuse(self):
		self._assert_inactive_sibling_blocks_credit_note_reuse("cancelled", "431")

	def test_r2_p1_no_show_sibling_on_shared_master_folio_blocks_credit_note_reuse(self):
		self._assert_inactive_sibling_blocks_credit_note_reuse("no_show", "432")

	# R1 P3-2: Pure Finance calling amend_stay cannot extend or shift dates outside the existing window
	def test_r1_p3_2_finance_amend_stay_rejects_extensions_and_shifts(self):
		res, _ = self._make_audited_stay()
		# Pure extension -> PermissionError
		with self.assertRaises(frappe.PermissionError):
			self._as_user(FINANCE, api.amend_stay, res.name, d(-3), d(1), confirm_price=1)
		# Shift dropping an audited night while extending check-out past TODAY -> PermissionError
		with self.assertRaises(frappe.PermissionError):
			self._as_user(FINANCE, api.amend_stay, res.name, d(-1), d(2), confirm_price=1)
		res.reload()
		self.assertEqual(str(res.check_in_date), d(-3))
		self.assertEqual(str(res.check_out_date), TODAY)
