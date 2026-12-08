"""Opt-in acceptance checks for local originals, never bundled as fixtures."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from planstudio.render import preview
from planstudio.source import compare_reference, inspect, load


@unittest.skipUnless(os.environ.get("PLANSTUDIO_REAL_PDF") and os.environ.get("PLANSTUDIO_REFERENCE"),
                     "requires the local PDF archive and JSON reference")
class RealPDFTests(unittest.TestCase):
    def test_reference_metrics_and_keep_all_preview(self):
        source = load(os.environ["PLANSTUDIO_REAL_PDF"], os.environ.get("PLANSTUDIO_PDF_MEMBER"))
        reference = json.loads(Path(os.environ["PLANSTUDIO_REFERENCE"]).read_text(encoding="utf-8"))
        comparison = compare_reference(inspect(source, [14, 15]), reference)
        with tempfile.TemporaryDirectory() as output:
            for number in (14, 15):
                result = preview(source, number, [], None, Path(output) / str(number), 72)
                self.assertTrue(result["retained_geometry_matches"])
                self.assertIsNone(result["pixel_difference_bbox"])
        issues = {key: item["status"] for key, item in comparison.items() if item["status"] != "match"}
        self.assertEqual(issues, {}, "Investigate library/version and source differences before acceptance")
