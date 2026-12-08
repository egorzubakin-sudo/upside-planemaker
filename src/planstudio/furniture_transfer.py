"""Propose furniture reuse only after a rigid, feature-by-feature geometry check."""
from hashlib import sha256
import json
import math

from shapely import Point, Polygon
from shapely.affinity import affine_transform

from .annotations import approved, number, point
from .furniture import CONSTRAINTS, load_bound_spec, read_constraints, read_lot, resolve_placements


def transfer(spec_path, lot_path, library_path, target_path, registration_path):
    spec, source_manifest, library = load_bound_spec(spec_path, lot_path, library_path)
    source = read_lot(source_manifest)
    target_bytes = target_path.read_bytes()
    target = read_lot(json.loads(target_bytes))
    if source.wall != target.wall:
        raise ValueError("Both lots must use the same wall inclusion rule")
    registration_bytes = registration_path.read_bytes()
    registration = json.loads(registration_bytes)
    approved(registration, "Transfer registration")
    if (registration.get("version") != 1
            or registration.get("source_lot_manifest_sha256") != spec["lot_manifest_sha256"]
            or registration.get("target_lot_manifest_sha256") != sha256(target_bytes).hexdigest()):
        raise ValueError("Registration does not match the confirmed source and target lot revisions")
    if any(set(registration.get(field, [])) != CONSTRAINTS for field in
           ("source_reviewed_categories", "target_reviewed_categories")):
        raise ValueError("Review entrance, glazing, column and engineering categories on both lots")
    tolerance = number(registration["tolerance_mm"], "Transfer tolerance")
    if tolerance <= 0:
        raise ValueError("Transfer tolerance must be positive in mm")
    source_shape, target_shape = Polygon(source.polygon), Polygon(target.polygon)
    s0, s1 = map(point, registration["source_anchors"])
    t0, t1 = map(point, registration["target_anchors"])
    if not all(shape.covers(Point(anchor)) for shape, anchors in
               ((source_shape, (s0, s1)), (target_shape, (t0, t1))) for anchor in anchors):
        raise ValueError("Registration anchors must lie within their confirmed lots")
    source_span = math.dist(s0, s1) * source.mm_per_pt
    target_span = math.dist(t0, t1) * target.mm_per_pt
    if min(source_span, target_span) < 10 * tolerance or abs(source_span - target_span) > tolerance:
        raise ValueError("Anchor distances do not establish a rigid transfer")
    angle = math.atan2(t1[1] - t0[1], t1[0] - t0[0]) - math.atan2(s1[1] - s0[1], s1[0] - s0[0])
    ratio = source.mm_per_pt / target.mm_per_pt
    a, d = math.cos(angle) * ratio, math.sin(angle) * ratio
    b, e = -d, a
    matrix = (a, b, d, e, t0[0] - a * s0[0] - b * s0[1], t0[1] - d * s0[0] - e * s0[1])
    epsilon = tolerance / target.mm_per_pt

    def matches(shape, expected):
        actual = affine_transform(shape, matrix)
        return actual.buffer(epsilon).covers(expected) and expected.buffer(epsilon).covers(actual)

    if not matches(source_shape, target_shape):
        raise ValueError("Lot boundaries do not match at the measured scale and registration")
    from_features = read_constraints(spec)
    to_features = read_constraints({"constraints": registration["target_constraints"]})
    if from_features.keys() != to_features.keys() or any(
        kind != to_features[key][0] or not matches(area, to_features[key][1])
        for key, (kind, area) in from_features.items()
    ):
        raise ValueError("Confirmed constraints do not match by ID, category and geometry")
    placements = []
    for item in resolve_placements(spec, source, library).values():
        transformed = affine_transform(Point(item["at"]), matrix)
        placements.append({
            "id": item["id"], "block": item["block"], "at": [transformed.x, transformed.y],
            "rotation_deg": (item["rotation_deg"] - math.degrees(angle)) % 360,
        })
    return {
        "version": 1, "variant": spec["variant"], "library_sha256": spec["library_sha256"],
        "lot_manifest_sha256": sha256(target_bytes).hexdigest(),
        "placements": placements, "constraints": registration["target_constraints"],
        "transfer": {"source_lot_manifest_sha256": spec["lot_manifest_sha256"],
                     "registration_sha256": sha256(registration_bytes).hexdigest(),
                     "tolerance_mm": tolerance, "confirmed": False},
    }
