from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from planstudio.editor_geometry import project_segment, verify_lot
from planstudio.editor_worker import attach_crm, cleanup_choices


class ReviewWorkflowTests(unittest.TestCase):
    def test_confirmed_boundary_rejects_self_intersection_and_retains_area(self):
        points = [[0, 0], [1, 0], [1, 2], [0, 2]]
        self.assertEqual(verify_lot(points, [0, 0, 5, 5], "axis")["area_pt2"], 2)
        with self.assertRaises(ValueError):
            verify_lot(points[:2] + [points[3], points[2]], [0, 0, 5, 5], "axis")
        self.assertEqual(project_segment((2, 1), (0, 0), (4, 0)), (2, 0))
        self.assertEqual(project_segment((-1, 1), (0, 0), (4, 0)), (0, 0))

    def test_cleanup_suggests_only_known_rules_and_protects_unknown_and_zero(self):
        layers = [{"xref": i, "name": label, "default_on": True}
                  for i, label in enumerate(("СП_Оси", "СП_Оси", "0", " Слой 1"), 8)]
        result = cleanup_choices({"sha256": "source", "layers": layers})
        self.assertEqual(result["hidden_xrefs"], [8, 9])
        self.assertEqual(result["layers"][-1]["category"], "unknown_review")

    def test_crm_binding_does_not_change_geometric_area(self):
        with TemporaryDirectory() as output:
            path = Path(output, "example.xlsx")
            workbook = Workbook()
            workbook.active.title = "CRM"
            workbook.active.append(["Лот", "Коммерческая площадь"])
            workbook.active.append(["X", 12.5])
            workbook.save(path)
            lot = {"id": "test", "confirmed": True, "area_pt2": 14.5}
            result = attach_crm({"path": path, "lot": lot, "sha256": "source", "page": 1,
                                 "sheet": "CRM", "header_row": 1, "key_columns": ["Лот"],
                                 "key_values": ["X"], "fields": ["Коммерческая площадь"]})
            self.assertEqual(lot["area_pt2"], 14.5)
            self.assertEqual(result["crm"]["fields"]["Коммерческая площадь"], 12.5)
