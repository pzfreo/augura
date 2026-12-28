"""BREP-exact overhang detection.

Classifies every downward-facing face of a solid by its angle from horizontal,
reading exact OpenCASCADE face normals (not tessellated approximations). A face
whose normal points within ``support_angle`` of straight-down is a printability
overhang — *unless* it is resting on the build plate, in which case it is a
bed-contact face and needs no support. A flat face is judged by its one normal;
a curved face by the area of it that is past the limit
(:mod:`augura.curved_overhang`).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from itertools import pairwise
from typing import Any

from build123d import Face, GeomType, Shape, Vector
from build123d.topology import topo_explore_connected_faces

from augura._occt import occt
from augura.curved_overhang import CurvedOverhang, measure_curved_overhang
from augura.footprint import BED_TOL
from augura.report import Finding, Severity

DEFAULT_SUPPORT_ANGLE = 45.0
"""Faces shallower than this many degrees from horizontal need support."""

DEFAULT_MAX_BRIDGE = 5.0
"""A flat (horizontal) downward ceiling whose narrowest span is at or below this
many mm bridges in a few unsupported lines, so it is reported as an informational
``bridge`` rather than a ``overhang`` that needs support."""

# A face counts as resting on the bed when its lowest point sits at the part's
# minimum Z *and* it faces almost straight down.
_BED_NORMAL_TOL = 0.99
# Normals with a Z-component above this are upward or vertical: no overhang.
_DOWNWARD_TOL = 1e-6
# Float slack so a face at exactly the threshold angle is treated as borderline
# (not flagged) rather than tipping on rounding noise.
_ANGLE_TOL = 1e-3
# A downward face within this many degrees of horizontal is a flat ceiling — a
# bridge candidate. Steeper overhangs sag across a gap, so they are never bridged.
_FLAT_TOL = 1.0


def _is_bridgeable(face: Any, shape: Shape[Any], z_plane: float, bed_tol: float) -> bool:
    """True if a flat ceiling is wall-bounded so its bridge lines have anchors.

    Every boundary edge of the ceiling must have a neighbour face that *descends*
    below the ceiling plane — a wall the bridge can start and end on. A pocket or
    slot ceiling is bounded on all sides; the underside of a floating or
    cantilevered mass has neighbours that only rise from its edges, so it is not
    bridgeable and still needs support.
    """
    for edge in face.edges():
        siblings = topo_explore_connected_faces(edge, shape)
        if not any(z_plane - bed_tol > Face(s).bounding_box().min.Z for s in siblings):
            return False
    return True


def _cylinder(face: Any) -> tuple[Vector, Vector, float]:
    """A point on the axis, the axis' direction, and the radius of a cylindrical face."""
    cylinder = occt("BRepAdaptor").BRepAdaptor_Surface(face.wrapped).Cylinder()
    axis = cylinder.Axis()
    return Vector(axis.Location()), Vector(axis.Direction()), float(cylinder.Radius())


def _bore_span(
    face: Any, shape: Shape[Any], curved: CurvedOverhang, support_angle: float, max_bridge: float
) -> float | None:
    """The width a bridge crosses under the roof of a narrow horizontal bore, or None.

    The width is the chord across the axis at the support angle. The bore has to be
    closed all the way round, so that there is a wall on both sides whatever lies beyond
    it: a slot's round top, a groove or a hole with an opening in its side is no bore.
    STEP files often split one into halves, so all its pieces are looked at together.
    """
    if face.geom_type != GeomType.CYLINDER or not curved.measured:
        return None
    origin, axis, radius = _cylinder(face)
    span = 2 * radius * math.sin(math.radians(min(support_angle, 90.0)))
    if span > max_bridge or abs(axis.Z) > math.sin(math.radians(_FLAT_TOL)):
        return None

    def from_axis(point: Vector) -> Vector:
        return point - origin - axis * (point - origin).dot(axis)

    def is_same_bore(other: Any) -> bool:
        if other.geom_type != GeomType.CYLINDER:
            return False
        start, direction, other_radius = _cylinder(other)
        ends = (start, start + direction * radius)
        return abs(other_radius - radius) < BED_TOL and all(
            from_axis(p).length < BED_TOL for p in ends
        )

    if from_axis(Vector(*curved.location)).Z < 0:
        return None  # the underside of a rod
    pieces = [face]
    turned = 0.0
    for piece in pieces:  # grows as the rest of the bore is found
        for edge in piece.edges():
            others = [Face(f) for f in topo_explore_connected_faces(edge, shape)]
            others = [f for f in others if not f.wrapped.IsSame(piece.wrapped)]
            rest = [f for f in others if is_same_bore(f)]
            if rest:
                known = [p.wrapped for p in pieces]
                pieces += [f for f in rest if not any(f.wrapped.IsSame(k) for k in known)]
                continue
            # An edge cut along a seam keeps the mark, but has another face.
            if not others and occt("BRep").BRep_Tool.IsClosed_s(edge.wrapped, piece.wrapped):
                continue
            # Only an end of the bore may be left, and that runs across the axis.
            if any(abs((edge % (i / 16)).dot(axis)) > 0.5 for i in range(17)):
                return None
            arms = [from_axis(edge @ (i / 16)) for i in range(17)]
            turned += sum(a.get_angle(b) for a, b in pairwise(arms))
    # Two ends, each once round: with less the bore is not closed, with more it has a window.
    return span if abs(turned - 720.0) < 1.0 else None


def _curved_finding(curved: CurvedOverhang, span: float | None) -> Finding:
    if span is not None:
        return Finding(
            kind="bridge",
            severity=Severity.INFO,
            message=f"Round {curved.area:.1f} mm2 roof, {span:.1f} mm span"
            " - bridges, no support needed",
            area=curved.area,
            location=curved.location,
        )
    if curved.measured:
        message = (
            f"{curved.area:.1f} mm2 of a {curved.face_area:.1f} mm2 curved face is past the"
            " support angle and needs support"
        )
    else:
        message = (
            f"Curved face could not be measured, so all {curved.face_area:.1f} mm2 of it is"
            " counted as needing support - check it by eye"
        )
    return Finding(
        kind="overhang",
        severity=Severity.WARNING,
        message=message,
        area=curved.area,
        location=curved.location,
    )


def find_overhangs(
    shape: Shape[Any],
    *,
    support_angle: float = DEFAULT_SUPPORT_ANGLE,
    faces: Iterable[Any] | None = None,
    bed_tol: float = BED_TOL,
    max_bridge: float = DEFAULT_MAX_BRIDGE,
) -> list[Finding]:
    """Return one ``Finding`` per downward face that affects printability.

    Assumes the part is oriented for printing with +Z up and resting at its own
    minimum Z (the build plate). Bed-contact faces are excluded.

    Most findings are ``overhang`` (``WARNING``) faces that need support. A flat
    (horizontal) ceiling is instead reported as a ``bridge`` (``INFO``) — FDM
    bridges it in a few unsupported lines, so it needs no support — when both:
    its narrowest span (the smaller in-plane bounding-box extent) is at or below
    ``max_bridge``, *and* it is wall-bounded so the bridge lines have anchors (see
    :func:`_is_bridgeable`). The underside of a floating or cantilevered mass is
    never a bridge, however narrow, because it has no walls to bridge between.

    A curved face is an ``overhang`` when any of it is past ``support_angle``; its
    ``area`` is only the part past the limit, and ``location`` that part's centroid.
    Where it merely touches the build plate, along a line or at a point, nothing is
    deducted. A curved face that cannot be measured is counted in full, and says so.
    The roof of a horizontal bore is a ``bridge`` too, when the chord across it at
    ``support_angle`` is at or below ``max_bridge`` (see :func:`_bore_span`).

    Pass ``faces`` to avoid re-iterating ``shape.faces()`` when the caller
    already holds the list.
    """
    max_nz = -max(_DOWNWARD_TOL, math.cos(math.radians(support_angle - _ANGLE_TOL)))
    z_min = shape.bounding_box().min.Z
    findings: list[Finding] = []

    for face in faces if faces is not None else shape.faces():
        curved = None if face.geom_type == GeomType.PLANE else measure_curved_overhang(face, max_nz)
        if curved is not None:
            fbb = face.bounding_box()
            on_bed = abs(fbb.min.Z - z_min) < bed_tol and abs(fbb.max.Z - z_min) < bed_tol
            if curved.area > 0.0 and not on_bed:
                span = _bore_span(face, shape, curved, support_angle, max_bridge)
                findings.append(_curved_finding(curved, span))
            continue

        normal = face.normal_at(face.center())
        nz = normal.Z

        # Upward or vertical faces never need support.
        if nz >= -_DOWNWARD_TOL:
            continue

        # A downward face flush with the build plate is bed contact, not overhang.
        on_bed = abs(face.bounding_box().min.Z - z_min) < bed_tol and nz < -_BED_NORMAL_TOL
        if on_bed:
            continue

        # Angle of the downward normal from straight-down == overhang angle from
        # horizontal. 0deg is a flat ceiling (worst case); 90deg is vertical.
        beta = math.degrees(math.acos(min(1.0, -nz)))
        if beta >= support_angle - _ANGLE_TOL:
            continue

        center = face.center()
        area = face.area
        location = (center.X, center.Y, center.Z)

        # A flat, wall-bounded ceiling short enough to bridge needs no support —
        # report it as an informational bridge, not an overhang warning.
        if beta < _FLAT_TOL:
            fbb = face.bounding_box()
            span = min(fbb.size.X, fbb.size.Y)
            if span <= max_bridge and _is_bridgeable(face, shape, fbb.min.Z, bed_tol):
                findings.append(
                    Finding(
                        kind="bridge",
                        severity=Severity.INFO,
                        message=f"Flat {area:.1f} mm2 ceiling, {span:.1f} mm span"
                        " - bridges, no support needed",
                        area=area,
                        location=location,
                    )
                )
                continue
            message = (
                f"Flat {area:.1f} mm2 ceiling at {beta:.1f} deg, {span:.1f} mm span needs support"
            )
        else:
            message = (
                f"Downward face at {beta:.1f} deg from horizontal ({area:.1f} mm2) needs support"
            )

        findings.append(
            Finding(
                kind="overhang",
                severity=Severity.WARNING,
                message=message,
                area=area,
                location=location,
            )
        )

    return findings
