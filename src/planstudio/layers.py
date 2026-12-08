"""Apply a versioned, explicit layer profile without touching source geometry."""
from .source import ocgs


def map_layers(source, profile):
    if profile.get("version") != 1 or not isinstance(profile.get("rules"), list):
        raise ValueError("Expected layer mapping version 1 with a rules array")
    cad = source.suffix == ".dxf"
    if cad:
        from .cad import read_dxf

        layers = [{"name": layer.dxf.name, "default_on": not layer.is_off() and not layer.is_frozen()}
                  for layer in read_dxf(source).layers]
    elif source.suffix == ".pdf":
        with source.pdf() as doc:
            layers = ocgs(doc)
    else:
        raise ValueError("Layer mapping supports PDF and DXF; import DWG as DXF first")
    return apply_profile(layers, profile, source.digest, cad=cad)


def apply_profile(layers, profile, digest, *, cad):
    def layer_key(name):
        return name.casefold() if cad else name

    names, ids = {}, {}
    for rule in profile["rules"]:
        if not isinstance(rule, dict) or set(rule) - {"name", "xref", "category", "visibility"}:
            raise ValueError("Invalid layer rule fields")
        category = rule.get("category")
        if not isinstance(category, str) or not category.strip() or rule.get("visibility", "keep") not in {"keep", "hide"}:
            raise ValueError("Each layer rule requires a category and keep/hide visibility")
        if set(rule) & {"name", "xref"} == {"name"} and isinstance(rule["name"], str) and rule["name"]:
            rules, selector = names, layer_key(rule["name"])
        elif set(rule) & {"name", "xref"} == {"xref"} and type(rule["xref"]) is int and rule["xref"] > 0:
            if cad or profile.get("source_sha256") != digest:
                raise ValueError("An xref rule requires the matching PDF source_sha256")
            rules, selector = ids, rule["xref"]
        else:
            raise ValueError("Each layer rule requires exactly one name or positive PDF xref")
        if selector in rules:
            raise ValueError(f"Duplicate layer rule for {selector}")
        rules[selector] = rule

    matched_names, matched_ids, result = set(), set(), []
    for layer in layers:
        key, xref = layer_key(layer["name"]), layer.get("xref")
        if key in names:
            matched_names.add(key)
        if xref in ids:
            matched_ids.add(xref)
        rule = ids.get(xref, names.get(key))
        visibility = rule.get("visibility", "keep") if rule else "keep"
        protected = key == "0" and visibility == "hide"
        result.append({**layer, "category": rule["category"] if rule else "unknown_review",
                       "visibility": "keep" if protected else visibility,
                       "protected_layer_0": protected})
    return {
        "version": 1, "source_sha256": digest, "profile": profile.get("label", "DEMO"),
        "layers": result, "unmatched_names": sorted(names.keys() - matched_names),
        "unmatched_xrefs": sorted(ids.keys() - matched_ids),
        "hidden_xrefs": [layer["xref"] for layer in result
                         if "xref" in layer and layer["visibility"] == "hide"],
    }
