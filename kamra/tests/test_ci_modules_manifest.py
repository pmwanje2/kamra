"""Siteless checks for CI drop-ins and the shared analytics v1 fixtures."""

import hashlib
import json
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parents[1]
FIXTURES = TESTS / "fixtures"


class TestCiModulesManifest(unittest.TestCase):
	def test_modules(self):
		files = sorted((TESTS / "ci_modules.d").glob("*.txt"))
		self.assertTrue(files, "Missing CI module manifests")
		seen = set()
		for manifest in files:
			names = [line.partition("#")[0].strip() for line in manifest.read_text().splitlines()]
			names = [name for name in names if name]
			if manifest.name == "00-core.txt":
				# Fingerprint of the 183 loop entries at deab35511be3, independent of order.
				digest = hashlib.sha256("\n".join(sorted(names)).encode()).hexdigest()
				self.assertEqual(digest, "c70a3aed831cf5fd364a4b8f4d3719be4e1f9d6da69eb5450befa9dbb3cc9b75")
			for name in names:
				self.assertRegex(name, r"^test_[a-zA-Z0-9_]+$")
				self.assertNotIn(name, seen)
				self.assertTrue((TESTS / f"{name}.py").is_file(), name)
				seen.add(name)
		self.assertIn(TESTS / "ci_modules.d/00-core.txt", files)

	def test_workflow(self):
		workflow = (ROOT / ".github/workflows/ci.yml").read_text()
		self.assertIn("apps/kamra/kamra/tests/ci_modules.d/*.txt", workflow)
		self.assertNotRegex(workflow, r"for m in\s+test_")
		self.assertIn("kamra.tests.test_ci_modules_manifest", workflow)

	def test_payload(self):
		raw = (FIXTURES / "period_payload.v1.json").read_bytes()
		self.assertEqual(raw, (ROOT / "frontend/src/test/fixtures/periodPayload.v1.json").read_bytes())
		payload = json.loads(raw)
		supply, rooms = payload["supply"], payload["rooms"]
		self.assertEqual(supply["physical"] - supply["ooo"], supply["sellable"])
		d = rooms["deferral"]
		self.assertEqual(d["opening"] + d["billed_ahead"] - d["released"], d["closing"])
		self.assertEqual(rooms["earned"] + d["closing"] - d["opening"], rooms["billed"])
		for row in payload["departments"] + payload["outlets"]:
			self.assertEqual(row["net"] + row["tax"], row["gross"])
		for row in payload["outlets"]:
			self.assertEqual(sum(t["amount"] for t in row["tenders"]), row["gross"])

	def test_december(self):
		properties = json.loads((FIXTURES / "december_revenue_golden.json").read_text())["properties"]
		self.assertCountEqual(
			[(p["name"], p["currency"]) for p in properties],
			[("Harbour View Inn", "UGX"), ("Alpine Lodge", "USD")],
		)
		for p in properties:
			supply, daily, mtd = p["supply"], p["daily"], p["mtd"]
			self.assertEqual(supply["physical"] - supply["ooo"], supply["sellable"])
			self.assertEqual([r["date"] for r in daily], [f"2026-12-{day:02}" for day in range(1, 10)])
			for row in [*daily, mtd]:
				self.assertEqual(row["billed"] - row["earned"], row["deferral"])
			for field in ("rooms", "billed", "earned", "deferral"):
				self.assertEqual(sum(r[field] for r in daily), mtd[field])
			if p["currency"] == "UGX":
				self.assertEqual(
					[mtd[k] for k in ("billed", "earned", "rooms", "deferral")],
					[5806562, 5406562, 16, 400000],
				)
				payload = json.loads((FIXTURES / "period_payload.v1.json").read_text())
				for field in ("physical", "ooo", "sellable"):
					self.assertEqual(supply[field] * len(daily), payload["supply"][field])
				for field in ("billed", "earned"):
					self.assertEqual(mtd[field], payload["rooms"][field])
				self.assertEqual(mtd["rooms"], payload["rooms"]["sold"])
				self.assertEqual(mtd["deferral"], payload["rooms"]["deferral"]["closing"])
				self.assertEqual(
					[sum(r[k] for r in daily[2:5]) for k in ("billed", "earned", "rooms")],
					[1271000, 1271000, 4],
				)
				outlet = p["outlets"][0]
				self.assertEqual({k: v for k, v in outlet.items() if k != "date"}, payload["outlets"][0])
				self.assertEqual((outlet["date"], outlet["outlet"]), ("2026-12-08", "Main Grill"))
				self.assertEqual(
					[outlet[k] for k in ("net", "tax", "gross", "bills")], [842160, 151590, 993750, 27]
				)
