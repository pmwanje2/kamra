"""The governed rate posting tests need the Bench site in CI."""
import unittest
from pathlib import Path


class RateAdjustmentCITest(unittest.TestCase):
	def test_governed_rates_run_in_the_bench_job(self):
		workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
		loop = next(line for line in workflow.splitlines() if "for m in " in line and " test_agreed_rate " in line)
		self.assertIn("test_charged_night_rates_and_pin_raise", loop.split())
