"""Generate review candidates from straight PDF drawing paths."""
from collections import Counter
import math

from PIL import ImageDraw
import pymupdf as pdf
from shapely import LineString, Polygon, STRtree, box as shape_box, polygonize_full, unary_union

from .performance import measure
from .render import image, region, view
from .source import page_at


def rotated_points(page, points):
    return [tuple(pdf.Point(point) * page.rotation_matrix) for point in points]


class ContourGeometry:
    """Reusable drawing paths and display-space bounds for one PDF page."""

    def __init__(self, page, *, indexed=False):
        with measure("contours.extract", page=page.number + 1):
            self.paths = page.get_drawings()
            rotation = page.rotation_matrix
            self.bounds = [tuple(path["rect"] * rotation) for path in self.paths]
        self.index = None
        if indexed:
            with measure("contours.index", count=len(self.paths)):
                self.index = STRtree([shape_box(*values) for values in self.bounds])

    def query(self, rect):
        indices = range(len(self.paths)) if self.index is None else sorted(self.index.query(shape_box(*rect)))
        for index in indices:
            a, b, c, d = self.bounds[index]
            if not (c < rect.x0 or a > rect.x1 or d < rect.y0 or b > rect.y1):
                yield self.paths[index]


def suggest(source, number, hidden, box, layer_xrefs, minimum_area, preview_path=None):
    with view(source, hidden) as doc:
        page = page_at(doc, number)
        return suggest_page(source.digest, page, hidden, box, layer_xrefs, minimum_area, preview_path)


def suggest_page(digest, page, hidden, box, layer_xrefs, minimum_area, preview_path=None, *, geometry=None):
    if not math.isfinite(minimum_area) or minimum_area <= 0:
        raise ValueError("Minimum candidate area must be positive in PDF points squared")
    with measure("contours.suggest", page=page.number + 1):
        rect = region(page, box)
        bounds = shape_box(*rect)
        available = page.parent.get_ocgs()
        if not set(layer_xrefs) <= available.keys() or any(not available[x]["on"] for x in layer_xrefs):
            raise ValueError("Candidate OCG xrefs must exist and be visible")
        names = {available[x]["name"] for x in layer_xrefs}

        polygons, lines = [], []
        skipped = Counter()
        segments = 0

        def add(points, closed):
            nonlocal segments
            points = rotated_points(page, points)
            if len(set(points)) < 2:
                return
            segments += len(points)
            if segments > 40_000:
                raise ValueError("Too many contour segments; select an OCG or smaller region")
            if closed and len(set(points)) >= 3:
                polygon = Polygon(points)
                if polygon.is_valid and bounds.covers(polygon):
                    polygons.append((polygon, "closed_path"))
                else:
                    skipped["invalid_or_outside_ring"] += 1
            elif bounds.covers(line := LineString(points)):
                lines.append(line)
            else:
                skipped["outside_line"] += 1

        # No snapping here: an open gap remains an open gap.
        geometry = geometry if geometry is not None else ContourGeometry(page)
        for path in geometry.query(rect):
            if names and path.get("layer") not in names:
                continue
            items = path["items"]
            if any(item[0] not in {"l", "re", "qu"} for item in items):
                skipped["curved_or_unsupported_path"] += 1
                continue
            runs = []
            for item in items:
                kind = item[0]
                if kind == "l":
                    a, b = item[1:]
                    if runs and runs[-1][-1] == a:
                        runs[-1].append(b)
                    else:
                        runs.append([a, b])
                elif kind == "qu":
                    quad = item[1]
                    add([quad.ul, quad.ur, quad.lr, quad.ll], True)
                else:
                    r = item[1]
                    add([r.tl, r.tr, r.br, r.bl], True)
            for run in runs:
                closes = run[0] == run[-1] or (
                    len(runs) == 1 and len(items) == len(run) - 1 and path.get("closePath"))
                add(run, closes)

        if lines:
            network = unary_union(lines)
            faces, cuts, dangles, invalid = polygonize_full(
                list(network.geoms) if hasattr(network, "geoms") else [network])
            skipped.update(cut_edges=len(cuts.geoms), dangling_edges=len(dangles.geoms),
                           invalid_rings=len(invalid.geoms))
            polygons.extend((face, "connected_linework") for face in faces.geoms)
        seen = set()
        candidates = []
        for polygon, method in polygons:
            if polygon.interiors or polygon.area < minimum_area:
                skipped["holes_or_below_minimum"] += 1
                continue
            canonical = polygon.simplify(0, preserve_topology=True).normalize()
            if canonical.wkb in seen:
                continue
            seen.add(canonical.wkb)
            vertices = list(canonical.exterior.coords)[:-1]
            if len(vertices) > 1024:
                skipped["too_many_vertices"] += 1
                continue
            candidates.append({"vertices": vertices, "area_pt2": polygon.area, "method": method,
                               "confirmed": False, "bounds_pt": list(polygon.bounds)})
        candidates.sort(key=lambda c: (-c["area_pt2"], c["bounds_pt"], c["vertices"]))
        for index, item in enumerate(candidates, 1):
            item["candidate_id"] = f"C{index:04d}"
        if preview_path is not None:
            picture = image(page, rect, 96)
            painter = ImageDraw.Draw(picture)
            scale = 96 / 72
            left, top = math.floor(rect.x0 * scale), math.floor(rect.y0 * scale)
            for item in candidates:
                points = [(x * scale - left, y * scale - top) for x, y in item["vertices"]]
                painter.line([*points, points[0]], fill="#00759b", width=2)
                center = Polygon(points).representative_point()
                label = item["candidate_id"]
                painter.text((center.x, center.y), label, fill="#00455d",
                             stroke_width=2, stroke_fill="white")
            preview_path.parent.mkdir(parents=True, exist_ok=True)
            with preview_path.open("xb") as stream:
                picture.save(stream, format="PNG")
        return {"version": 1, "status": "unconfirmed_candidates", "source_sha256": digest,
                "page_1_based": page.number + 1, "region_pt": list(rect), "hidden_xrefs": list(hidden),
                "candidate_layer_xrefs": list(layer_xrefs), "candidates": candidates, "skipped": dict(skipped),
                "warnings": ["Candidates can describe furniture, voids or partitions. Confirm the commercial boundary.",
                             "Curved paths and rings with holes are excluded. PDF paint clipping is not evaluated."]}
