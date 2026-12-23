"""Siteless checks for CI drop-ins and the shared analytics v1 fixtures."""

import hashlib
import json
import subprocess
import tempfile
import textwrap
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

	def test_outlet_void_and_no_pin_allowances_run_in_ci(self):
		listed = [
			line.partition("#")[0].strip()
			for manifest in (TESTS / "ci_modules.d").glob("*.txt")
			for line in manifest.read_text().splitlines()
		]
		self.assertEqual(listed.count("test_outlet_void_and_no_pin_allowances"), 1)

	def test_workflow(self):
		workflow = (ROOT / ".github/workflows/ci.yml").read_text()
		self.assertIn("apps/kamra/kamra/tests/ci_modules.d/*.txt", workflow)
		self.assertNotRegex(workflow, r"for m in\s+test_")
		self.assertIn("kamra.tests.test_ci_modules_manifest", workflow)

	def test_ci_pins_payments_and_ast_guard_timeout(self):
		workflow = (ROOT / ".github/workflows/ci.yml").read_text()
		self.assertNotRegex(workflow, r"(?m)^\s*bench get-app payments\s*$")
		self.assertIn("bench get-app --branch v16.0.1 payments", workflow)
		self.assertIn("1978965f38b8a1f0ea30c5f5dfd1c37d4888afe3", workflow)

		guard = (ROOT / "frontend/scripts/currency-precision-guard.test.ts").read_text()
		self.assertRegex(
			guard,
			r'it\(\s*"enforces zero hardcoded precision/en-US leaks[\s\S]*?,\s*30_000\s*\)',
		)

	def test_loader_requires_core_before_bench(self):
		workflow = (ROOT / ".github/workflows/ci.yml").read_text()
		step = workflow.split("name: Run the night audit, ledger and scheduled-audit unit tests", 1)[1]
		script = textwrap.dedent(step.split("run: |\n", 1)[1].split("\n      - name:", 1)[0])
		with tempfile.TemporaryDirectory() as work:
			bench = Path(work) / "frappe-bench"
			manifests = bench / "apps/kamra/kamra/tests/ci_modules.d"
			manifests.mkdir(parents=True)
			(manifests / "10-extra.txt").write_text("test_extra\n")
			for content in (None, "", "# comment only\n"):
				with self.subTest(content=content):
					if content is not None:
						(manifests / "00-core.txt").write_text(content)
					result = subprocess.run(
						["bash", "-ec", "bench() { touch bench-called; echo OK; }\n" + script],
						cwd=work,
						capture_output=True,
						text=True,
						check=False,
					)
					self.assertNotEqual(result.returncode, 0)
					self.assertIn("00-core.txt", result.stderr)
					self.assertFalse((bench / "bench-called").exists())

	def test_payload(self):
		raw = (FIXTURES / "period_payload.v1.json").read_bytes()
		self.assertEqual(raw, (ROOT / "frontend/src/test/fixtures/periodPayload.v1.json").read_bytes())
		payload = json.loads(raw)
		supply, rooms = payload["supply"], payload["rooms"]
		self.assertEqual(supply["physical"] - supply["ooo"], supply["sellable"])
		d = rooms["deferral"]
		self.assertEqual(d["opening"] + d["billed_ahead"] - d["released"], d["closing"])
		self.assertEqual(rooms["earned"] + d["closing"] - d["opening"], rooms["billed"])
		department_net = sum(row["net"] for row in payload["departments"])
		self.assertEqual(department_net + sum(payload["allowances"].values()), payload["total_revenue"])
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
