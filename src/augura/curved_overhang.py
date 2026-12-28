"""How much of a curved face is an overhang.

A plane has one normal; a curved face has a different one at every point, so a
single sample cannot stand for it. This integrates, over the trimmed face, the
area whose exact surface normal is past the support limit. Points, normals and
area elements come from the BREP surface itself, never from a tessellation.

The area inside the face's outline is taken in the surface's own (u, v)
parameters: the outline is cut by about ``_ROWS`` lines of constant v, and each
line is walked in ``_STEPS`` steps between the outline's first and last crossing.
Where the limit falls inside a step it is located on the surface itself.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from build123d.topology import downcast

from augura._occt import occt

_ROWS = 64
_STEPS = 32
# Halvings used to locate the limit inside a step.
_HALVINGS = 12
# Straight pieces per curved trim edge (a straight one needs just one).
_EDGE_PIECES = 64
# A face whose unit normals all agree this closely (about 0.006 deg) is flat,
# whatever its surface type: STEP files do store planes as splines.
_FLAT_NORMAL_TOL = 1e-4

Point3 = tuple[float, float, float]
Uv = tuple[float, float]


@dataclass(frozen=True)
class CurvedOverhang:
    """The part of a curved face past the support limit."""

    area: float
    """Area past the limit, mm2."""
    location: Point3
    """Centroid of that area."""


@dataclass(frozen=True)
class _Sample:
    normal: Point3
    # Area element, then the area element times x, y and z.
    moments: tuple[float, float, float, float]


def _outline(face: Any) -> tuple[list[tuple[Uv, Uv]], list[float]]:
    """The face's trim edges as directed (u, v) segments, interior on the left, and
    the v of every edge end, sorted."""
    top_abs = occt("TopAbs")
    orientation = top_abs.TopAbs_Orientation
    # The parameter curves are defined for the face as if it were FORWARD.
    forward = downcast(face.wrapped.Oriented(orientation.TopAbs_FORWARD))
    segments: list[tuple[Uv, Uv]] = []
    ends: set[float] = set()
    explorer = occt("TopExp").TopExp_Explorer(forward, top_abs.TopAbs_ShapeEnum.TopAbs_EDGE)
    while explorer.More():
        # Not face.edges(): a seam bounds the face twice, once each way.
        edge = downcast(explorer.Current())
        explorer.Next()
        if edge.Orientation() not in (orientation.TopAbs_FORWARD, orientation.TopAbs_REVERSED):
            continue
        curve = occt("BRepAdaptor").BRepAdaptor_Curve2d(edge, forward)
        first, last = curve.FirstParameter(), curve.LastParameter()
        straight = curve.GetType() == occt("GeomAbs").GeomAbs_CurveType.GeomAbs_Line
        pieces = 1 if straight else _EDGE_PIECES
        points: list[Uv] = []
        for i in range(pieces + 1):
            p = curve.Value(first + (last - first) * i / pieces)
            points.append((p.X(), p.Y()))
        ends.update((points[0][1], points[-1][1]))
        if edge.Orientation() == orientation.TopAbs_REVERSED:
            points.reverse()
        segments.extend(pairwise(points))
    return segments, sorted(ends)


def _crossings(segments: list[tuple[Uv, Uv]], v: float) -> list[tuple[float, int]]:
    """Where the outline crosses the line of constant ``v``: (u, +1 up or -1 down)."""
    found: list[tuple[float, int]] = []
    for (ua, va), (ub, vb) in segments:
        if (va <= v) != (vb <= v):
            found.append((ua + (ub - ua) * (v - va) / (vb - va), 1 if vb > va else -1))
    return sorted(found)


class _Surface:
    """Exact points and outward normals of a face's surface."""

    def __init__(self, face: Any) -> None:
        self._face = occt("BRepGProp").BRepGProp_Face(face.wrapped)
        self._point = occt("gp").gp_Pnt()
        self._normal = occt("gp").gp_Vec()

    def sample(self, u: float, v: float) -> _Sample:
        # The normal's length is the area element |dS/du x dS/dv|.
        self._face.Normal(u, v, self._point, self._normal)
        p, size = self._point, self._normal.Magnitude()
        n = self._normal
        normal = (n.X() / size, n.Y() / size, n.Z() / size) if size > 0.0 else (0.0, 0.0, 0.0)
        return _Sample(normal, (size, size * p.X(), size * p.Y(), size * p.Z()))


def _rows(segments: list[tuple[Uv, Uv]], ends: list[float]) -> Iterator[tuple[float, float]]:
    """The lines of constant v to integrate along, each with the width it stands for.

    No line's strip straddles an edge end, where the outline can jump sideways.
    """
    vs = [v for segment in segments for _, v in segment]
    if not vs or min(vs) == max(vs):
        return
    low, high = min(vs), max(vs)
    for bottom, top in pairwise([low, *(v for v in ends if low < v < high), high]):
        count = math.ceil(_ROWS * (top - bottom) / (high - low))
        width = (top - bottom) / count
        for i in range(count):
            yield bottom + (i + 0.5) * width, width


def _past_limit(
    surface: _Surface, v: float, a: tuple[float, float], b: tuple[float, float], max_nz: float
) -> tuple[float, float]:
    """The part of a step where the normal's Z is below ``max_nz``, given (u, Z) at its ends."""
    if (a[1] < max_nz) == (b[1] < max_nz):
        return (a[0], b[0]) if a[1] < max_nz else (a[0], a[0])
    below, above = (a[0], b[0]) if a[1] < max_nz else (b[0], a[0])
    for _ in range(_HALVINGS):
        mid = (below + above) / 2
        if surface.sample(mid, v).normal[2] < max_nz:
            below = mid
        else:
            above = mid
    cut = (below + above) / 2
    return (a[0], cut) if a[1] < max_nz else (cut, b[0])


def measure_curved_overhang(face: Any, max_nz: float) -> CurvedOverhang | None:
    """Measure where ``face``'s normal Z is below ``max_nz``.

    Returns ``None`` for a flat face, whose one normal says it all, and for a face
    whose outline cannot be read, which is left to that test too.
    """
    segments, ends = _outline(face)
    surface = _Surface(face)
    whole = 0.0
    past = [0.0, 0.0, 0.0, 0.0]
    normals: list[Point3] = []
    for v, height in _rows(segments, ends):
        crossings = _crossings(segments, v)
        # A line through a gap between two trim curves has an open end: leave it out.
        if not crossings or sum(sign for _, sign in crossings) != 0:
            continue
        start, step = crossings[0][0], (crossings[-1][0] - crossings[0][0]) / _STEPS
        if step <= 0.0:
            continue
        us = [start + i * step for i in range(_STEPS + 1)]
        samples = [surface.sample(u, v) for u in us]
        normals.extend(s.normal for s in samples)
        for (left, a), (right, b) in pairwise(zip(us, samples, strict=True)):
            limit = _past_limit(surface, v, (left, a.normal[2]), (right, b.normal[2]), max_nz)
            # Clip the step to the stretches of the line inside the outline: a point is
            # inside when the crossings to its right add up to one.
            cuts = [left, *(u for u, _ in crossings if left < u < right), right]
            for lo, hi in pairwise(cuts):
                inside = sum(sign for u, sign in crossings if u > (lo + hi) / 2)
                if not inside:
                    continue
                at = ((lo + hi) / 2 - left) / step
                whole += (
                    inside
                    * height
                    * (hi - lo)
                    * (a.moments[0] + (b.moments[0] - a.moments[0]) * at)
                )
                lo, hi = max(lo, limit[0]), min(hi, limit[1])
                if hi <= lo:
                    continue
                at = ((lo + hi) / 2 - left) / step
                for k in range(4):
                    m = a.moments[k] + (b.moments[k] - a.moments[k]) * at
                    past[k] += inside * height * (hi - lo) * m
    if all(max(axis) - min(axis) < _FLAT_NORMAL_TOL for axis in zip(*normals, strict=True)):
        return None
    if whole == 0.0:
        return None
    # Scaling by the face's exact area takes out most of the integration error, and
    # the ratio is the same whichever way round the outline runs.
    area = face.area * past[0] / whole
    if area <= 0.0:
        return CurvedOverhang(0.0, (0.0, 0.0, 0.0))
    return CurvedOverhang(area, (past[1] / past[0], past[2] / past[0], past[3] / past[0]))
