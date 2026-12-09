"""Catalog and fallback rules. No site: these do not import Frappe."""

from __future__ import annotations

import csv
import importlib.util
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from kamra.ui_languages import (
	BASE,
	CATALOG_PATH,
	UnknownLanguage,
	clean_requested_disabled,
	enabled_list,
	language_label,
	load_catalog,
	parse_stored_disabled,
	resolve_language,
)

ROOT = Path(__file__).resolve().parents[2]
FORBIDDEN_BRAND = re.compile(
	r"(?<![a-z0-9])(?:Kamra|Frappe|ERPNext|URY|HUF|Tridz|BuildSuite)(?![a-z0-9])|kamrapms\.com|HeyKoala",
	re.I,
)


class UiLanguageLogicTest(unittest.TestCase):
	def test_shipped_catalog_starts_with_english_and_marks_arabic_rtl(self):
		rows = load_catalog()
		codes = [row["code"] for row in rows]
		self.assertEqual(codes[0], BASE)
		self.assertIn("es", codes)
		self.assertIn("pt", codes)
		self.assertIn("ar", codes)
		self.assertIn("de", codes)
		self.assertIn("id", codes)
		self.assertIn("fil", codes)
		self.assertIn("zh-CN", codes)
		self.assertIn("fr", codes)
		self.assertTrue(CATALOG_PATH.is_file())
		arabic = next(row for row in rows if row["code"] == "ar")
		self.assertEqual(arabic["dir"], "rtl")
		french = next(row for row in rows if row["code"] == "fr")
		self.assertEqual(french["dir"], "ltr")
		self.assertEqual(french["nativeLabel"], "Français")
		self.assertEqual(french["englishLabel"], "French")
		self.assertEqual(language_label("es", rows), "Spanish")
		self.assertEqual(language_label("fr", rows), "French")
		self.assertEqual(language_label("nope", rows), "nope")

	def test_credit_guard_labels_in_all_frontend_languages(self):
		keys = (
			"Give the guest a credit", "Credit amount", "Credit balance preview", "Balance now",
			"Balance after", "hotel owes guest", "guest owes hotel", "settled", "increases credit",
			"creates credit", "Send for approval", "Post credit",
			"This would leave the hotel owing the guest {after}. A credit reduces what the guest owes. "
			"To give money back, a supervisor approves this credit and you then refund it.",
		)
		ui = ROOT / "frontend/src/i18n"
		with (ui / "catalog.csv").open(encoding="utf-8-sig", newline="") as file:
			catalog = {row["key"] for row in csv.DictReader(file)}
		obsolete = "You can clear the payment difference at check-out."
		self.assertNotIn("settlement?.clearable", (ROOT / "frontend/src/screens/FolioView.tsx").read_text())
		self.assertNotIn(obsolete, catalog)
		self.assertFalse(set(keys) - catalog)
		for path in (ui / "locales").glob("*.json"):
			messages = json.loads(path.read_text())
			self.assertNotIn(obsolete, messages)
			for key in keys:
				with self.subTest(locale=path.stem, key=key):
					self.assertTrue(messages.get(key))
					self.assertEqual(messages[key].count("{after}"), key.count("{after}"))

	def test_credit_guard_message_in_all_backend_languages(self):
		message = ("This allowance would leave the hotel owing the guest {0}. "
		           "An allowance reduces what the guest owes. To give money back, approve this credit and then refund it.")
		for path in (ROOT / "kamra/translations").glob("*.csv"):
			with self.subTest(locale=path.stem), path.open(newline="") as file:
				self.assertEqual(dict((r[0], r[1]) for r in csv.reader(file))[message].count("{0}"), 1)

	def test_backend_document_labels_cover_every_locale(self):
		for path in (ROOT / "kamra" / "translations").glob("*.csv"):
			with self.subTest(locale=path.stem), path.open(encoding="utf-8", newline="") as handle:
				messages = {row[0]: row[1] for row in csv.reader(handle)}
				for source in ("Booking Confirmation", "Booking Quotation", "Deposit adjustment",
					"Pro forma – estimate only, not a tax invoice. The tax invoice is issued at check-out."):
					self.assertTrue(messages.get(source))
				self.assertIn("{0}", messages["of which {0} ≈"])

	def test_rate_adjustment_messages_and_controls_are_localized(self):
		for path in (ROOT / "kamra/translations").glob("*.csv"):
			with self.subTest(locale=path.stem), path.open(newline="", encoding="utf-8") as file:
				messages = dict((row[0], row[1]) for row in csv.reader(file))
				for key in (
					"KMR-RATE-001: A Revenue Manager / Hotel Admin must approve this raise with their PIN.",
					"Pick a Rate Change reason code for the adjustment.",
					"Room charges change through the stay's rate. Use Change rate (posts the difference today) or, at check-out, Clear difference.",
					"This property does not permit the selected charged-night adjustment.",
					"This raise requires a Revenue Manager or Hotel Admin.",
					"Use Change rate and select a Rate Change reason to post the difference today.",
				):
					self.assertTrue(messages.get(key), key)
		for lang in ("de", "fil", "id"):
			messages = json.loads((ROOT / f"frontend/src/i18n/locales/{lang}.json").read_text())
			for key in ("Approver", "Charged"):
				with self.subTest(locale=lang, key=key):
					self.assertTrue(messages.get(key))

	def test_agreed_rate_preview_labels_include_tax_basis_in_every_locale(self):
		root = ROOT / "frontend/src/i18n"
		for path in (root / "locales").glob("*.json"):
			messages = json.loads(path.read_text())
			for key in ("Night (before tax)", "Total (including tax)"):
				with self.subTest(locale=path.stem, key=key):
					self.assertTrue(messages.get(key))

	def test_backend_catalogues_have_unique_source_keys(self):
		for path in (ROOT / "kamra" / "translations").glob("*.csv"):
			with self.subTest(locale=path.stem), path.open(encoding="utf-8", newline="") as handle:
				keys = [row[0] for row in csv.reader(handle) if row]
				self.assertEqual(len(keys), len(set(keys)))

	def test_backend_french_translations_are_complete_and_white_label_clean(self):
		fr_csv = ROOT / "kamra" / "translations" / "fr.csv"
		self.assertTrue(fr_csv.is_file(), "kamra/translations/fr.csv must exist")
		proc = subprocess.run(
			[sys.executable, str(ROOT / "scripts" / "i18n" / "check_backend_translations.py"), "--lang", "fr"],
			cwd=str(ROOT),
			capture_output=True,
			text=True,
		)
		self.assertEqual(proc.returncode, 0, f"check_backend_translations.py --lang fr failed:\n{proc.stdout}\n{proc.stderr}")

		tag = "[SITEOPS-DOA-REAUTH]"
		with fr_csv.open(encoding="utf-8", newline="") as handle:
			translations = {row[0]: row[1] for row in csv.reader(handle)}
		self.assertTrue(translations[f"{tag} Confirm your identity and try again."].startswith(f"{tag} "))

		leaks = []
		with fr_csv.open(encoding="utf-8", newline="") as handle:
			for lineno, row in enumerate(csv.reader(handle), 1):
				if len(row) >= 2 and FORBIDDEN_BRAND.search(row[1]):
					leaks.append(f"fr.csv:{lineno}: {row[1]}")
		self.assertEqual(leaks, [], f"Vendor leaks in fr.csv: {leaks[:10]}")

	def test_backend_checklist_messages_cover_every_locale(self):
		for locale in (ROOT / "kamra" / "translations").glob("*.csv"):
			with self.subTest(locale=locale.stem), locale.open(encoding="utf-8", newline="") as handle:
				messages = {row[0]: row[1] for row in csv.reader(handle)}
				for message in ("Select a property.", "Unknown property.", "Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed."):
					self.assertTrue(messages.get(message))
				self.assertEqual(re.findall(r"\{[^{}]*\}", messages["Night audit is blocked: {0}"]), ["{0}"])

	def test_night_audit_timing_messages_cover_every_locale(self):
		directory = ROOT / "frontend" / "src" / "i18n"
		with (directory / "catalog.csv").open(encoding="utf-8-sig", newline="") as handle:
			catalog = {row["key"] for row in csv.DictReader(handle)}
		for message in ("Remedy", "Fingerprint", "Explained: consolidated after cutoff", "POS Invoice", "Consolidated Sales Invoice", "Timing variance", "Unexplained variance", "Wait for the POS merge", "Retry the POS merge", "Reconcile the variance before closing.", "Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed."):
			self.assertIn(message, catalog)
			for locale in (directory / "locales").glob("*.json"):
				with self.subTest(locale=locale.stem, message=message):
					self.assertTrue(json.loads(locale.read_text(encoding="utf-8")).get(message))

	def test_french_rate_controls_distinguish_minimum_and_maximum(self):
		with (ROOT / "kamra/translations/fr.csv").open(newline="", encoding="utf-8") as file:
			labels = dict((row[0], row[1]) for row in csv.reader(file))
		self.assertIn("minimale", labels["Minimum Stay Through"])
		self.assertIn("maximale", labels["Maximum Stay Through"])

	def test_chinese_cutoff_message_refers_to_day_close(self):
		key = "Finance or Hotel Admin must approve the GL tie-out override in Step 4 before End of Day can be closed."
		ui = ROOT / "frontend/src/i18n"
		label = json.loads((ui / "locales/zh-CN.json").read_text(encoding="utf-8"))[key]
		self.assertIn("日结", label)
		with (ui / "catalog.csv").open(encoding="utf-8-sig", newline="") as file:
			self.assertEqual(next(row["chinese"] for row in csv.DictReader(file) if row["key"] == key), label)
		with (ROOT / "kamra/translations/zh.csv").open(encoding="utf-8", newline="") as file:
			self.assertEqual(next(row[1] for row in csv.reader(file) if row[0] == key), label)

	def test_chinese_payment_labels_distinguish_advance_and_credit(self):
		labels = json.loads((ROOT / "frontend/src/i18n/locales/zh-CN.json").read_text())
		self.assertNotEqual(labels["Deposit"], labels["Security deposit"])
		self.assertNotEqual(labels["Credit"], "赊账")

	def test_portuguese_advance_is_not_a_security_guarantee(self):
		labels = json.loads((ROOT / "frontend/src/i18n/locales/pt.json").read_text())
		self.assertNotIn("caução", labels["Deposit"].casefold())

	def test_generic_pack_locale_never_hardcodes_en_us(self):
		fake_frappe = ModuleType("frappe")
		sys_lang = {"value": None}
		fake_frappe.db = SimpleNamespace(
			get_value=lambda *args, **kwargs: "$",
			get_single_value=lambda doctype, field: sys_lang["value"] if (doctype, field) == ("System Settings", "language") else None,
		)
		fake_frappe.get_cached_doc = lambda *args, **kwargs: {"gst_rate_low": 0, "gst_rate_high": 0}
		with patch.dict(sys.modules, {"frappe": fake_frappe}):
			spec = importlib.util.spec_from_file_location(
				"generic_pack_under_test", ROOT / "kamra" / "localization" / "generic.py"
			)
			mod = importlib.util.module_from_spec(spec)
			spec.loader.exec_module(mod)

			class PropDoc(dict):
				@property
				def name(self):
					return self.get("name", "PROP-1")

			# 1. Explicit property locale wins
			out_prop = mod.locale(PropDoc(name="P1", currency="EUR", locale="fr-FR"))
			self.assertEqual(out_prop["locale"], "fr-FR")

			# 2. System Settings language used when property locale unset
			sys_lang["value"] = "fr"
			out_sys = mod.locale(PropDoc(name="P1", currency="EUR"))
			self.assertEqual(out_sys["locale"], "fr")

			# 3. Neutral international fallback en-GB when both unset (never en-US)
			sys_lang["value"] = None
			out_default = mod.locale(PropDoc(name="P1", currency="USD"))
			self.assertEqual(out_default["locale"], "en-GB")
			self.assertNotEqual(out_default["locale"], "en-US")

	def test_missing_storage_enables_every_language_including_a_new_one(self):
		known = ["en", "es", "pt", "ar", "id"]
		self.assertEqual(parse_stored_disabled(None, known), [])
		self.assertEqual(parse_stored_disabled("", known), [])
		self.assertEqual(parse_stored_disabled("not-json", known), [])
		self.assertEqual(enabled_list(known, []), known)

	def test_stored_list_drops_english_unknown_and_removed_codes(self):
		known = ["en", "es", "pt", "ar"]
		self.assertEqual(
			parse_stored_disabled(["en", "es", "zz", "", "es"], known),
			["es"],
		)
		self.assertEqual(parse_stored_disabled('["pt", "fil"]', known), ["pt"])

	def test_a_new_language_stays_on_when_it_is_not_in_the_disabled_list(self):
		# id is registered after es was switched off: it is on, es stays off
		self.assertEqual(enabled_list(["en", "es", "pt", "ar", "id"], ["es"]),
		                 ["en", "pt", "ar", "id"])

	def test_save_refuses_an_unknown_code_and_cannot_disable_english(self):
		known = ["en", "es", "pt", "ar"]
		self.assertEqual(clean_requested_disabled(["en", "ar", "ar"], known), ["ar"])
		self.assertEqual(clean_requested_disabled("[]", known), [])
		with self.assertRaises(UnknownLanguage) as caught:
			clean_requested_disabled(["zz"], known)
		self.assertEqual(caught.exception.code, "zz")
		with self.assertRaises(UnknownLanguage):
			clean_requested_disabled({"es": False}, known)

	def test_resolve_falls_back_to_the_property_default_then_english(self):
		enabled = ["en", "pt"]
		self.assertEqual(resolve_language("es", enabled, "pt"), "pt")
		self.assertEqual(resolve_language("es", enabled, "ar"), "en")
		self.assertEqual(resolve_language("pt", enabled, "en"), "pt")
		self.assertEqual(resolve_language(None, enabled), "en")
		self.assertEqual(resolve_language("ES", ["en", "es"]), "es")


if __name__ == "__main__":
	unittest.main()
