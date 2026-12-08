from pathlib import Path
import tempfile
import unittest

from planstudio.editor_project import make_lot
from planstudio.editor_variants import furniture_entries, load_furniture_entry, variant_svg
from planstudio.source import load
from test_v04 import furniture_fixture


class EditorVariantTests(unittest.TestCase):
    def test_dimension_and_furniture_overlays_are_independent(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"><path id="base" d="M1 1L20 20"/></svg>'
        lot = make_lot("lot", "Lot", [[0, 0], [100, 0], [100, 100], [0, 100]], wall="axis")
        base, dimensions, first, second = lot["variants"]
        dimensions["annotations"] = {"dimensions": [{"points": [[10, 10], [50, 10]], "confirmed": True}]}
        with tempfile.TemporaryDirectory() as output:
            path = Path(output, "Furniture.dxf")
            furniture_fixture(path)
            source = load(path)
            desk = next(item for item in furniture_entries(source) if item["name"] == "Стол")
            library = load_furniture_entry(source, desk)
            first["placements"] = [{"id": "p1", "block": desk["id"], "at": [95, 95]}]
            second["placements"] = [{"id": "p2", "block": desk["id"], "at": [10, 50]}]
            self.assertEqual(variant_svg(svg, lot, base, None, library), (svg, {}))
            with self.assertRaisesRegex(ValueError, "масштаб"):
                variant_svg(svg, lot, dimensions, None, library)
            sub, review = variant_svg(svg, lot, dimensions, 40, library)
            self.assertIn(b"1600 mm", sub)
            self.assertIn(b'id="base"', sub)
            self.assertEqual(review["annotations"]["dimensions"][0]["length_mm"], 1600)
            first_bytes, first_review = variant_svg(svg, lot, first, 40, library)
            second_bytes, second_review = variant_svg(svg, lot, second, 40, library)
            self.assertIn(b"ILLUSTRATIVE V1", first_bytes)
            self.assertIn(b"ILLUSTRATIVE V2", second_bytes)
            self.assertEqual(first_review["furniture"]["collisions"][0]["kind"], "outside_lot")
            self.assertEqual(second_review["furniture"]["collisions"], [])
