"""Inspect flat DXFs or translate confirmed groups into a review-only DXF."""
import argparse
import json
import math
import unicodedata
from collections import Counter
from pathlib import Path

import ezdxf
from ezdxf import bbox

SHAPES = {"LINE", "ARC", "CIRCLE", "SPLINE", "LWPOLYLINE"}
NOTES = {"TEXT", "MTEXT"}


def bounds(e):
    b = bbox.extents([e], fast=True)
    if not b.has_data:
        raise ValueError(f"Empty geometry: {e.dxf.handle}")
    return (b.extmin.x, b.extmin.y, b.extmax.x, b.extmax.y)


def geometry(e, dx=0., dy=0.):
    """Fields for the supported planar primitives, independent of display style."""
    def point(p):
        return (p[0]+dx, p[1]+dy)
    k = e.dxftype()
    if k == "LINE":
        return (*point(e.dxf.start), *point(e.dxf.end))
    if k in {"CIRCLE", "ARC"}:
        arc = (e.dxf.start_angle, e.dxf.end_angle) if k == "ARC" else ()
        return (*point(e.dxf.center), e.dxf.radius, *arc)
    if k == "LWPOLYLINE":
        return (e.closed, e.dxf.const_width,
                *(v for p in e.get_points("xyseb") for v in (*point(p), *p[2:])))
    if k == "SPLINE":
        return (e.dxf.degree, e.dxf.flags, len(e.control_points), len(e.fit_points),
                *e.knots, *e.weights,
                *(v for pts in (e.control_points, e.fit_points) for p in pts for v in point(p)),
                *(v for name in ("start_tangent", "end_tangent") for v in e.dxf.get(name, ())))
    raise ValueError(k)


def inspect(doc):
    m = doc.modelspace()
    print("Model space / INSUNITS =", doc.units, "(4 = mm)")
    print("Layer, entity type, count (NOT part count)")
    for (layer, kind), n in sorted(Counter((e.dxf.layer, e.dxftype()) for e in m).items()):
        print(layer, kind, n)
    for e in m:
        if e.dxftype() in NOTES:
            p = e.dxf.insert
            print(f"Note {e.dxf.handle} @ {p.x:.3f},{p.y:.3f}", repr(e.plain_text()))
    b = bbox.extents([e for e in m if e.dxftype() in SHAPES], fast=True)
    if b.has_data:
        print("Supported geometry / approximate bounds (control points)", b)


def assign(doc, groups):
    if doc.units != 4:
        raise ValueError("Require explicit millimetres (INSUNITS=4).")
    for e in doc.modelspace():
        kind = e.dxftype()
        if kind in NOTES:
            continue
        if kind not in SHAPES:
            raise ValueError(f"Unreviewed entity {kind} #{e.dxf.handle}")
        b = bbox.extents([e], fast=True)
        if not b.has_data or max(abs(b.extmin.z), abs(b.extmax.z)) > 1e-7:
            raise ValueError(f"Missing geometry or nonzero Z: {e.dxf.handle}")
        if ((e.dxf.hasattr("extrusion") and not e.dxf.extrusion.isclose((0, 0, 1))) or
                (e.dxf.hasattr("thickness") and e.dxf.thickness != 0)):
            raise ValueError(f"Unsupported extrusion: {e.dxf.handle}")
        hits = []
        for g in groups:
            x, y, X, Y = g["window"]
            if x <= b.extmin.x and y <= b.extmin.y and X >= b.extmax.x and Y >= b.extmax.y:
                hits.append(g)
            elif x <= b.extmax.x and y <= b.extmax.y and X >= b.extmin.x and Y >= b.extmin.y:
                raise ValueError(f"Window intersects entity #{e.dxf.handle}. Leave clear margins.")
        if len(hits) != 1:
            raise ValueError(f"Entity #{e.dxf.handle} belongs to {len(hits)} groups.")
        hits[0]["items"].append(e)
    for g in groups:
        if not g["items"]:
            raise ValueError("Empty group: " + g["label"])
        b = bbox.extents(g["items"], fast=True)
        g.update(left=b.extmin.x, top=b.extmax.y, w=b.size.x, h=b.size.y)


def label_width(s):
    return sum(1 if unicodedata.east_asian_width(c) in "WFA" else .65 for c in s)


def make_plan(plan, out):
    cfg = json.loads(plan.read_text(encoding="utf-8-sig"))
    if cfg.get("notes_reviewed") is not True:
        raise ValueError("Read original notes before replacing them with group labels.")
    groups = cfg["groups"]
    sources = {}
    for i, g in enumerate(groups, 1):
        g["items"] = []
        g["id"] = f"G{i:02d}"
        if not g["label"].strip() or any(c in g["label"] for c in "\n\r\\{}"):
            raise ValueError("Use plain, single-line labels.")
        if type(g["column"]) is not int or g["column"] < 1:
            raise ValueError("Column must be a positive integer.")
        w = g["window"]
        if len(w) != 4 or not all(math.isfinite(x) for x in w) or w[0] >= w[2] or w[1] >= w[3]:
            raise ValueError("Invalid window.")
        sources.setdefault((plan.parent / g["source"]).resolve(), []).append(g)
    for f, subset in sources.items():
        assign(ezdxf.readfile(f), subset)
    if not groups:
        raise ValueError("No groups.")
    h = float(cfg.get("text_height", 14))
    if not 0 < h < 1000:
        raise ValueError("Invalid text height.")
    d = ezdxf.new("R2010", units=4)
    m = d.modelspace()
    d.styles.new("LABEL", dxfattribs={"font": "msyh.ttc"})
    d.layers.add("REVIEW_TEXT", color=7)
    expected = []

    def note(x, y, text, size, color):
        m.add_text(text, height=size, dxfattribs={"style": "LABEL", "layer": "REVIEW_TEXT",
                                                 "color": color}).set_placement((x, y))

    note(0, 3*h, "板材分组核对图   /   仅供审阅   /   禁止直接上机", 1.3*h, 7)
    note(0, 1.35*h, "单位 mm    图形按原尺寸平移    工艺、数量与加工方向以确认清单为准", .75*h, 8)
    x = 0
    for col in sorted({g["column"] for g in groups}):
        y = 0
        width = 0
        for g in (g for g in groups if g["column"] == col):
            title = g["id"] + "   " + g["label"]
            width = max(width, g["w"], label_width(title)*h*1.65)
            y -= 2*h
            note(x, y, title, h, 5)
            y -= 1.55*h
            dx, dy = x - g["left"], y - g["top"]
            layer = "VIEW_" + g["id"]
            d.layers.add(layer, color=7)
            for org in g["items"]:
                e = org.copy()
                e.translate(dx, dy, 0)
                m.add_foreign_entity(e, copy=False)
                e.dxf.layer = layer
                e.dxf.color = 256
                e.dxf.discard("true_color")
                a, b, c, f = bounds(org)
                expected.append((layer, org.dxftype(), (a+dx, b+dy, c+dx, f+dy), geometry(org, dx, dy)))
            print(g["id"], g["label"], len(g["items"]), "entities", "offset", round(dx,4), round(dy,4))
            y -= g["h"] + 2*h
        x += width + 5*h
    ext = bbox.extents(m, fast=True)
    d.set_modelspace_vport(height=max(1, ext.size.y, ext.size.x/1.5)*1.15, center=ext.center.xy)
    if not out.name.lower().endswith(".review.dxf"):
        raise ValueError("Use a new filename ending in .review.dxf")
    stream = out.open("x", encoding="utf-8")
    try:
        with stream:
            d.write(stream)
        check = ezdxf.readfile(out).modelspace()
        rows = [e for e in check if e.dxftype() not in NOTES]
        if len(rows) != len(expected):
            raise ValueError("Geometry count mismatch.")
        for e, (layer, kind, box, params) in zip(rows, expected):
            if (e.dxf.layer, e.dxftype()) != (layer, kind) or any(
                abs(a-b) > 1e-6 for a,b in zip(bounds(e),box)
            ):
                raise ValueError("Entity order, type, layer or bounds changed.")
            other = geometry(e)
            if len(params) != len(other) or any(
                not math.isclose(a, b, abs_tol=1e-7, rel_tol=1e-14) for a, b in zip(params, other)
            ):
                raise ValueError("Geometry changed during export: " + e.dxf.handle)
        if [e.plain_text() for e in check if e.dxftype() == "TEXT"] != [
            e.plain_text() for e in m if e.dxftype() == "TEXT"
        ]:
            raise ValueError("Label mismatch.")
    except Exception:
        out.unlink()
        raise
    print("Read back", len(rows), "geometry entities. Review only. No toolpath or part validation.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input", type=Path, help="DXF to inspect, or JSON plan for grouped review")
    ap.add_argument("output", type=Path, nargs="?", help="new *.review.dxf for a JSON plan")
    args = ap.parse_args()
    if args.output:
        make_plan(args.input, args.output)
    else:
        inspect(ezdxf.readfile(args.input))

