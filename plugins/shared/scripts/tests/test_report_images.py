"""Report probes for the Image Health tab's summary matrix.

Run with: python3 plugins/shared/scripts/tests/test_report_images.py
create-report.py structures raw catalog image data with build_images_tab_data,
and the Node harness in test_report_filter.js runs the embedded renderer with a
dependency-free DOM. The tab shows a release-by-repository matrix of the latest
image freshness grades using the same colored letter badges as the per-release
detail tables, with explicit states for missing grades and missing repositories.
"""

import importlib.util
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("report_images", SCRIPTS / "create-report.py")
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
STAMP = datetime(2026, 10, 19, tzinfo=timezone.utc)

MICROSHIFT = "registry.example/microshift/microshift"
GREENBOOT = "registry.example/microshift/greenboot"


def image(tags, grade, arch="x86_64"):
    """One catalog image as filter_images.py writes it."""
    return {"_id": f"id-{tags[0]}-{arch}", "tags": tags, "architecture": arch,
            "freshness_grade": grade, "creation_date": "2026-01-01T00:00:00Z",
            "last_update_date": "2026-01-02T00:00:00Z"}


def images_data():
    """Two repositories across three releases; greenboot has no 4.19 images.

    Grades are chosen so every cell kind appears: A/B/D/F grades, a repository
    without a grade (N/A) and a repository missing from a release.
    """
    return {
        MICROSHIFT: {"catalog_id": "abc123", "releases": {
            "4.20": [image(["v4.20.5"], "A"), image(["v4.20.5"], "B", "arm64"),
                     {**image(["v4.20.5"], "F"), "_id": "worse-amd64"},
                     image(["v4.20.4"], "C", "arm64")],
            "main": [image(["4.19.0-main"], "F")],
        }},
        GREENBOOT: {"catalog_id": "", "releases": {
            "4.20": [image(["v4.20.3"], None)],
            "main": [image(["4.19.0-main"], "B")],
        }},
        "registry.example/old-namespace/microshift": {"releases": {
            "4.19": [image(["v4.19.9"], "D")],
        }},
    }


@unittest.skipUnless(shutil.which("node"), "node is required")
class ImageHealthSummaryTests(unittest.TestCase):
    def test_latest_grades_matrix(self):
        releases = ["4.19", "4.20", "main"]
        tab_data = REPORT.build_images_tab_data(images_data(), releases)
        latest = tab_data["releases"]["4.20"]["repos"][0]["versions"][0]
        self.assertEqual(latest["freshness_grade"], "F")

        with tempfile.TemporaryDirectory() as temporary:
            renderer = Path(temporary) / "renderer.js"
            renderer.write_text(REPORT.JS)
            html = Path(temporary) / "report.html"
            html.write_text(REPORT.generate_html(
                "Probe", {}, [], None, None, STAMP, images_tab_data=tab_data,
            ))
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer),
                 "", "", str(html), "--images-tests"],
                capture_output=True, text=True, check=False, timeout=120,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS Image Health summary matrix", result.stdout)
        print(result.stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
