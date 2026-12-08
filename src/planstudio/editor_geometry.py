"""Reviewed lot geometry and snapping in display-page coordinates."""
import math

import pymupdf as pdf
from shapely import Polygon

from .contours import rotated_points


def project_segment(point, start, end):
    x, y = start
    dx, dy = end[0] - x, end[1] - y
    length = dx * dx + dy * dy
    if not length:
        return start
    along = max(0, min(1, ((point[0] - x) * dx + (point[1] - y) * dy) / length))
    return x + along * dx, y + along * dy


def snap_point(page, geometry, point, tolerance):
    x, y = point
    choices = [tuple(point)]
    distance = tolerance
    for path in geometry.query(pdf.Rect(x-tolerance, y-tolerance, x+tolerance, y+tolerance)):
        candidates = []
        for item in path["items"]:
            kind = item[0]
            if kind == "l":
                start, end = rotated_points(page, item[1:])
                candidates.append(project_segment(point, start, end))
            elif kind in {"re", "qu"}:
                shape = item[1]
                corners = (shape.tl, shape.tr, shape.br, shape.bl) if kind == "re" else (
                    shape.ul, shape.ur, shape.lr, shape.ll)
                closed = rotated_points(page, corners)
                for start, end in zip(closed, [*closed[1:], closed[0]]):
                    candidates.append(project_segment(point, start, end))
            elif kind == "c":
                candidates.extend(rotated_points(page, (item[1], item[-1])))
        for candidate in candidates:
            length = math.dist(point, candidate)
            if length <= distance:
                choices.append(candidate)
                distance = length
    return choices[-1]


def verify_lot(vertices, rect, wall):
    if wall not in {"inner", "axis", "outer"} or not 3 <= len(vertices) <= 1024:
        raise ValueError("Укажите стеновую границу и минимум три вершины лота.")
    shape = Polygon(vertices)
    x0, y0, x1, y1 = rect
    bounds = Polygon(((x0, y0), (x1, y0), (x1, y1), (x0, y1)))
    if not shape.is_valid or shape.area <= 0 or not bounds.covers(shape):
        raise ValueError("Контур должен быть простым многоугольником внутри листа.")
    return {"vertices": vertices, "area_pt2": shape.area}
