import hashlib
import json

import frappe

from kamra import night_audit
from kamra.tests.audit_fixtures import (
	PROP_A,
	TODAY,
	AuditTestCase,
	d,
	make_property,
	make_reservation,
	make_room,
	make_room_type,
)


class TestPackRevisions(AuditTestCase):
	def setUp(self):
		super().setUp()
		make_property(PROP_A, business_date=d(1), rates_include_tax=1)

	def build(self):
		return night_audit.build_pack(PROP_A, TODAY, checks=[], acknowledgements=[], summary={},
		                              held_late=[], no_shows=[])

	def run_with_pack(self, pack):
		return frappe.get_doc({"doctype": "Night Audit Run", "property": PROP_A, "business_date": TODAY,
		                       "status": "Completed", "report_pack": json.dumps(pack, indent=2)}
		                      ).insert(ignore_permissions=True)

	def test_initial_revision(self):
		pack = self.build()
		self.assertEqual((pack["version"], pack["revision"], pack["revision_history"]), (3, 1, []))
		for key in ("supersedes_sha256", "prior_revision_file", "rebuilt_at", "rebuilt_by", "rebuild_reason"):
			self.assertIsNone(pack[key])
		self.assertIn("release", pack)

	def test_previous_formats_read_without_write(self):
		run = self.run_with_pack({})
		for version in (1, 2):
			raw = json.dumps({"version": version, "currency": "INR", "currency_symbol": "Rs"})
			run.db_set("report_pack", raw)
			self.assertEqual(night_audit.night_audit_pack(run.name)["pack"], json.loads(raw))
			self.assertEqual(run.get_db_value("report_pack"), raw)

	def test_reason_required(self):
		run = self.run_with_pack({"version": 2})
		for kwargs in ({}, {"rebuild_reason": "  "}):
			with self.subTest(kwargs=kwargs), self.assertRaisesRegex(frappe.ValidationError, "(?i)reason"):
				night_audit.rebuild_audit_pack(run.name, **kwargs)
			self.assertEqual(run.get_db_value("report_pack"), run.report_pack)

	def test_private_revision_chain(self):
		run = self.run_with_pack({"version": 2, "notes": "original"})
		history = []
		for revision in (2, 3):
			raw = run.get_db_value("report_pack").encode()
			digest = hashlib.sha256(raw).hexdigest()
			pack = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Correct postings")["pack"]
			self.assertEqual((pack["version"], pack["revision"], pack["supersedes_sha256"]), (3, revision, digest))
			file = frappe.get_doc("File", {"file_url": pack["prior_revision_file"], "attached_to_name": run.name})
			self.assertEqual((file.is_private, file.attached_to_doctype), (1, "Night Audit Run"))
			content = file.get_content()
			self.assertEqual(content.encode() if isinstance(content, str) else content, raw)
			history.append({"revision": revision - 1, "sha256": digest, "file_url": file.file_url})
			self.assertEqual(pack["revision_history"], history)
			self.assertEqual(pack["rebuild_reason"], "Correct postings")
			self.assertEqual(pack["rebuilt_by"], frappe.session.user)
			self.assertTrue(pack["rebuilt_at"])

	def test_live_sections_survive_rebuild(self):
		live = {key: {"at_close": key} for key in
		        ("high_balance", "credit_limit", "overdue_ar", "city_ledger", "no_show_credits")}
		run = self.run_with_pack({**live, "room_status": {"out_of_service": 13}, "statistics": {"obsolete": 1}})
		pack = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Reconcile ledger")["pack"]
		self.assertEqual({key: pack[key] for key in live}, live)
		self.assertEqual(pack["room_status"]["out_of_service"], 13)
		self.assertNotIn("obsolete", pack["statistics"])
		self.assertEqual(pack["carried_over_from_revision"], 1)

	def room_106(self):
		rt = make_room_type(PROP_A)
		room = make_room(PROP_A, rt, "106")
		stay = make_reservation(PROP_A, rt, TODAY, d(3), room=room)
		folio = frappe.get_doc({"doctype": "Folio", "property": PROP_A, "reservation": stay.name,
		                        "folio_type": "Guest"}).insert(ignore_permissions=True)
		return folio, room

	def charge(self, folio, kind, posting, service, amount, code):
		row = folio.append("charges", {"charge_type": kind, "posting_date": posting, "stay_date": service,
		                               "transaction_code": code, "amount": amount, "total": amount, "gst_amount": 0})
		row.db_insert()
		return row

	def test_three_nights_split_by_service_and_posting(self):
		folio, room = self.room_106()
		for offset in (0, 1, 2):
			self.charge(folio, "Room", TODAY, d(offset), 100, "1000")
		pack = self.build()
		self.assertEqual([(r["room"], r["room_id"], str(r["stay_date"])) for r in pack["room_charges"]], [("106", room, TODAY)])
		ahead = pack["billed_ahead_room_charges"]
		self.assertEqual([(r["room"], r["room_id"], str(r["stay_date"])) for r in ahead], [("106", room, d(1)), ("106", room, d(2))])
		self.assertEqual(sum(r["total"] for r in pack["room_charges"] + ahead), 300)

	def test_prebilled_and_voided_service_nights(self):
		folio, _ = self.room_106()
		self.charge(folio, "Room", d(-1), TODAY, 50, "1000")
		original = self.charge(folio, "Room", TODAY, TODAY, 100, "1000")
		void = self.charge(folio, "Room", TODAY, TODAY, -100, "1000")
		void.db_set("reversal_of", original.name)
		pack = self.build()
		self.assertEqual([r["total"] for r in pack["room_charges"]], [50])
		self.assertEqual(pack["billed_ahead_room_charges"], [])

	def test_vat_warning(self):
		folio, _ = self.room_106()
		self.charge(folio, "Room", TODAY, None, 100, "1000")

		warnings = {w["code"]: w for w in self.build()["warnings"]}
		self.assertEqual(warnings["no_room_vat"]["message"], "No VAT set on room charges")


	def test_unallocated_allowance_warning(self):
		folio, _ = self.room_106()
		self.charge(folio, "Allowance", d(-1), None, -5, "9100")
		self.charge(folio, "Allowance", TODAY, None, -6, "9100")
		warnings = {w["code"]: w for w in self.build()["warnings"]}
		self.assertEqual(warnings["unallocated_9100"]["mtd_count"], 2)
		self.assertEqual(warnings["unallocated_9100"]["day_count"], 1)

	def test_missing_supply_history_warning(self):
		warnings = {w["code"]: w for w in self.build()["warnings"]}
		self.assertIn("ooo_history_incomplete", warnings)

	def test_later_void_leaves_billed_ahead_snapshot_intact(self):
		from kamra.audit_pack_details import room_charges

		folio, _ = self.room_106()
		original = self.charge(folio, "Room", TODAY, d(2), 100, "1000")
		before = room_charges(PROP_A, TODAY, billed_ahead=True)
		void = self.charge(folio, "Room", d(1), None, -100, "1000")
		void.db_set("reversal_of", original.name)
		self.assertEqual([r.total for r in before], [100])
		self.assertEqual(room_charges(PROP_A, TODAY, billed_ahead=True), before)
		self.assertEqual(room_charges(PROP_A, d(2)), [])

	def test_later_correction_leaves_served_snapshot_intact(self):
		from kamra.audit_pack_details import room_charges

		folio, _ = self.room_106()
		original = self.charge(folio, "Room", TODAY, TODAY, 100, "1000")
		before = room_charges(PROP_A, TODAY)
		for amount in (-100, 80):
			correction = self.charge(folio, "Room", d(1), TODAY, amount, "1000")
			correction.db_set("corrects_row", original.name)
		self.assertEqual([r.billed_today for r in before], [100])
		self.assertEqual(room_charges(PROP_A, TODAY), before)

	def test_mcp_rebuild_schema_and_runtime_reason(self):
		from kamra.mcp_tools import BY_NAME, input_schema, prepare_arguments, resolve_endpoint

		spec = BY_NAME["rebuild_audit_pack"]
		run = self.run_with_pack({"version": 2})
		args = {"audit": run.name, "rebuild_reason": "Verify the closed ledger"}
		schema = input_schema(spec)
		self.assertEqual(schema["required"], ["audit"])
		self.assertEqual(schema["properties"]["rebuild_reason"]["type"], "string")
		endpoint = resolve_endpoint(spec.dotted)
		for invalid in ({}, {"rebuild_reason": ""}, {"rebuild_reason": "  "}):
			with self.subTest(invalid=invalid), self.assertRaisesRegex(frappe.ValidationError, "(?i)reason"):
				endpoint(**prepare_arguments(spec, {"audit": run.name, **invalid}, PROP_A))
		self.assertEqual(run.get_db_value("report_pack"), run.report_pack)
		prepared = prepare_arguments(spec, args, PROP_A)
		self.assertEqual(prepared, args)
		self.assertEqual(endpoint(**prepared)["pack"]["rebuild_reason"], args["rebuild_reason"])

	def test_eval_recovery_rebuilds_with_recorded_reason(self):
		from unittest.mock import patch

		from kamra.scripts import eval_harness

		with patch.object(eval_harness, "P", PROP_A), patch.object(eval_harness, "RESULTS", []) as results:
			eval_harness.t211()
			self.assertTrue(results[-1][1], results[-1][2])
		raw = frappe.db.get_value("Night Audit Run", {"property": PROP_A}, "report_pack")
		self.assertTrue(json.loads(raw)["rebuild_reason"].strip())

	def test_only_effective_block_history_covers_closed_day(self):
		from kamra.audit_pack_details import pack_warnings

		room = make_room(PROP_A, make_room_type(PROP_A), "106")
		frappe.db.set_value("Room", room, "inventory_from_date", d(-3))
		block = frappe.get_doc({"doctype": "Room Block", "property": PROP_A, "room": room,
		                        "reason": "Maintenance", "from_date": d(-3), "to_date": d(4),
		                        "block_status": "Released"})
		block.db_insert()
		for business_day, timestamp_day, expected in ((d(-1), d(1), True), (None, TODAY, True),
		                                            (None, d(1), False), (d(1), d(-1), False)):
			with self.subTest(business_day=business_day, timestamp_day=timestamp_day):
				block.db_set({"released_business_date": business_day, "released_on": timestamp_day + " 02:00:00"})
				codes = {w["code"] for w in pack_warnings(PROP_A, TODAY, {}, False)}
				self.assertEqual("ooo_history_incomplete" in codes, expected)

	def test_rebuild_keeps_failed_close_time_checks(self):
		failed = {key: key + " unavailable at close" for key in
		          ("city_ledger", "credit_limit", "high_balance", "no_show_credits", "overdue_ar", "room_status")}
		run = self.run_with_pack({"errors": {**failed, "room_charges": "stale historical error"}})
		for _ in range(2):
			pack = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Refresh postings")["pack"]
			self.assertEqual({key: pack.get("errors", {}).get(key) for key in failed}, failed)
			self.assertNotIn("city_ledger", pack)
			self.assertNotIn("room_charges", pack["errors"])

	def test_recovered_room_status_clears_transient_rebuild_error(self):
		from unittest.mock import patch

		run = self.run_with_pack({"room_status": {"out_of_service": 2}})
		with patch("kamra.audit_pack_details.room_status", side_effect=RuntimeError("Temporary read failure")):
			first = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Refresh postings")["pack"]
		self.assertEqual(first["errors"]["room_status"], "Temporary read failure")
		self.assertEqual(first["room_status"], {"out_of_service": 2})

		recovered = night_audit.rebuild_audit_pack(run.name, rebuild_reason="Retry room status")["pack"]
		self.assertIn("sellable", recovered["room_status"])
		self.assertEqual(recovered["room_status"]["out_of_service"], 2)
		self.assertNotIn("room_status", recovered.get("errors", {}))
		self.assertNotIn("room_status.out_of_service", recovered.get("errors", {}))
