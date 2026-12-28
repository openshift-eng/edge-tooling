"""Run with: python3 plugins/microshift-ci/scripts/tests/test_pcp_charts.py."""

import subprocess
import unittest
from pathlib import Path

TEST_JS = Path(__file__).with_name("test_pcp_charts.js")


class PcpChartsTests(unittest.TestCase):
    def test_memory_chart_with_vendored_chartjs(self):
        result = subprocess.run(["node", str(TEST_JS)], capture_output=True, text=True,
                                check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS pcp memory chart", result.stdout)
        print(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
