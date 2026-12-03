"""Keep the optional bridge's integration tests in the site-backed backend job."""
from pathlib import Path
import unittest


class OutletBridgeCITest(unittest.TestCase):
    def test_in_backend_module_loop(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
        loop = next(line for line in workflow.splitlines() if "for m in test_p0_packages" in line)
        self.assertIn("test_outlet_audit_bridge", loop.split())


if __name__ == "__main__":
    unittest.main()
