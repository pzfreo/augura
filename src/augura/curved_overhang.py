"""How much of a curved face is an overhang.

A plane has one normal; a curved face has a different one at every point, so a
single sample cannot stand for it. This integrates, over the trimmed face, the
area whose exact surface normal is past the support limit. Points, normals and
area elements come from the BREP surface itself, never from a tessellation.

The area is taken in the surface's own (u, v) parameters, along lines of constant
v clipped to the face's outline. The sampling follows the surface: a spline is
sampled within each of its spans, a circular direction every ``_TURN_STEP``. Where
the limit falls between two samples on a line it is located on the surface, and
the strips between lines are split until the area settles. A patch narrower than
about 2 degrees of a round face can still fall between the lines.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from build123d.topology import downcast

from augura._occt import occt

# Sampling step where a parameter is an angle, in radians.
_TURN_STEP = math.pi / 16
# Samples along a direction whose shape is not known to be round, straight or a spline.
_STEPS = 32
# Fewest steps along a line, and fewest strips across a face's straight direction.
_MIN_STEPS = 4
# Halvings used to locate the limit between two samples.
_HALVINGS = 12
# A strip is split in three until that changes its area by less than this share of
# the face, at most ``_SPLITS`` times over.
_SETTLED = 2e-5
_SPLITS = 8
# The same for how far a strip may differ from what the lines along its two edges
# say. Looser, as those are the cruder estimate.
_EDGES_AGREE = 1e-4
# Straight pieces per curved trim edge (a straight one needs just one).
_EDGE_PIECES = 64
# A face whose unit normals all agree this closely (about 0.006 deg) is flat,
# whatever its surface type: STEP files do store planes as splines.
_FLAT_NORMAL_TOL = 1e-4
# The integration also yields the face's whole area. If that is out by more than this
# share, the outline or the sampling is not to be trusted.
_AREA_TOL = 0.01

Point3 = tuple[float, float, float]
Uv = tuple[float, float]


@dataclass(frozen=True)
class CurvedOverhang:
    """The part of a curved face past the support limit."""

    area: float
    """Area past the limit, mm2."""
    location: Point3
    """Centroid of that area."""
    measured: bool = True
    """False if the face could not be measured, so that all of it is counted."""


@dataclass(frozen=True)
class _Sample:
    normal: Point3
    # Area element, then the area element times x, y and z.
    moments: tuple[float, float, float, float]


def _outline(face: Any) -> tuple[list[tuple[Uv, Uv]], list[float]]:
    """The face's trim edges as directed (u, v) segments, interior on the left, and
    the lowest and highest v of every edge, sorted."""
    top_abs = occt("TopAbs")
    orientation = top_abs.TopAbs_Orientation
    # The parameter curves are defined for the face as if it were FORWARD.
    forward = downcast(face.wrapped.Oriented(orientation.TopAbs_FORWARD))
    segments: list[tuple[Uv, Uv]] = []
    bounds: set[float] = set()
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
        bounds.update((min(v for _, v in points), max(v for _, v in points)))
        if edge.Orientation() == orientation.TopAbs_REVERSED:
            points.reverse()
        segments.extend(pairwise(points))
    return segments, sorted(bounds)


def _crossings(segments: list[tuple[Uv, Uv]], v: float) -> list[tuple[float, int]]:
    """Where the outline crosses the line of constant ``v``: (u, +1 up or -1 down)."""
    found: list[tuple[float, int]] = []
    for (ua, va), (ub, vb) in segments:
        if (va <= v) != (vb <= v):
            found.append((ua + (ub - ua) * (v - va) / (vb - va), 1 if vb > va else -1))
    return sorted(found)


@dataclass(frozen=True)
class _Direction:
    """How finely one parameter direction of a surface has to be sampled."""

    step: float = math.inf
    """Longest step."""
    knots: list[float] = field(default_factory=list)
    """Where one spline span ends and the next begins."""
    per_span: int = _MIN_STEPS
    """Fewest steps in a span."""

    def divide(self, low: float, high: float) -> list[float]:
        """Sample positions from ``low`` to ``high``, both included."""
        positions = [low]
        for a, b in pairwise([low, *(k for k in self.knots if low < k < high), high]):
            count = max(self.per_span, math.ceil((b - a) / self.step))
            positions.extend(a + (b - a) * i / count for i in range(1, count))
            positions.append(b)
        return positions


_STRAIGHT = _Direction()
_ROUND = _Direction(step=_TURN_STEP)
_UNKNOWN = _Direction(per_span=_STEPS)


def _spline(knots: list[float], degree: int, periodic: bool) -> _Direction:
    if periodic:  # The outline may lie a period away from the knots.
        period = knots[-1] - knots[0]
        knots = sorted({k + shift for k in knots for shift in (-period, 0.0, period)})
    # Twice the degree sees every rise and fall one span can have.
    return _Direction(knots=knots, per_span=max(_MIN_STEPS, 2 * degree))


def _curve_direction(curve: Any) -> _Direction:
    """Sampling along the profile of an extruded or revolved surface."""
    kinds = occt("GeomAbs").GeomAbs_CurveType
    kind = curve.GetType()
    if kind == kinds.GeomAbs_Line:
        return _STRAIGHT
    if kind in (kinds.GeomAbs_Circle, kinds.GeomAbs_Ellipse):
        return _ROUND
    if kind == kinds.GeomAbs_BSplineCurve:
        spline = curve.BSpline()
        knots = [spline.Knot(i) for i in range(1, spline.NbKnots() + 1)]
        return _spline(knots, spline.Degree(), spline.IsPeriodic())
    return _UNKNOWN


def _directions(surface: Any) -> tuple[_Direction, _Direction]:
    """Sampling along u and along v."""
    kinds = occt("GeomAbs").GeomAbs_SurfaceType
    kind = surface.GetType()
    if kind in (kinds.GeomAbs_Cylinder, kinds.GeomAbs_Cone):
        return _ROUND, _STRAIGHT
    if kind in (kinds.GeomAbs_Sphere, kinds.GeomAbs_Torus):
        return _ROUND, _ROUND
    if kind == kinds.GeomAbs_SurfaceOfExtrusion:
        return _curve_direction(surface.BasisCurve()), _STRAIGHT
    if kind == kinds.GeomAbs_SurfaceOfRevolution:
        return _ROUND, _curve_direction(surface.BasisCurve())
    if kind == kinds.GeomAbs_OffsetSurface:
        return _directions(surface.BasisSurface())
    if kind == kinds.GeomAbs_BSplineSurface:
        spline = surface.BSpline()
        us = [spline.UKnot(i) for i in range(1, spline.NbUKnots() + 1)]
        vs = [spline.VKnot(i) for i in range(1, spline.NbVKnots() + 1)]
        return (
            _spline(us, spline.UDegree(), spline.IsUPeriodic()),
            _spline(vs, spline.VDegree(), spline.IsVPeriodic()),
        )
    return _UNKNOWN, _UNKNOWN


def _turning_point(a: Uv, b: Uv, c: Uv) -> Uv | None:
    """Where, and how high, a curve through three (u, value) points turns between them."""
    if not a[0] < b[0] < c[0]:
        return None
    left, right = (b[1] - a[1]) / (b[0] - a[0]), (c[1] - b[1]) / (c[0] - b[0])
    if left * right >= 0.0 and abs(right - left) < 1e-12:
        return None
    bend = (right - left) / (c[0] - a[0])
    slope = left + bend * (b[0] - a[0])  # at b
    u = b[0] - slope / (2 * bend) if bend else math.inf
    if not a[0] < u < c[0]:
        return None
    return u, b[1] - slope * slope / (4 * bend)


# Integrals along a line, or over a strip: the whole area, then the area past the
# limit and its moments in x, y and z.
_Sums = tuple[float, float, float, float, float]
_NOTHING: _Sums = (0.0, 0.0, 0.0, 0.0, 0.0)


class _Measurement:
    """One face being measured against one limit."""

    def __init__(self, face: Any, max_nz: float) -> None:
        self._max_nz = max_nz
        self._area = face.area
        self._segments, self._bounds = _outline(face)
        self._face = occt("BRepGProp").BRepGProp_Face(face.wrapped)
        self._point = occt("gp").gp_Pnt()
        self._vector = occt("gp").gp_Vec()
        self._along_u, self._along_v = _directions(
            occt("BRepAdaptor").BRepAdaptor_Surface(face.wrapped, False)
        )
        self.normal_min = [math.inf] * 3
        self.normal_max = [-math.inf] * 3

    def _sample(self, u: float, v: float) -> _Sample:
        # The normal's length is the area element |dS/du x dS/dv|.
        self._face.Normal(u, v, self._point, self._vector)
        p, n = self._point, self._vector
        size = n.Magnitude()
        if size <= 0.0:  # A pole or a collapsed edge has no normal.
            return _Sample((0.0, 0.0, 0.0), (0.0, 0.0, 0.0, 0.0))
        normal = (n.X() / size, n.Y() / size, n.Z() / size)
        for k in range(3):
            self.normal_min[k] = min(self.normal_min[k], normal[k])
            self.normal_max[k] = max(self.normal_max[k], normal[k])
        return _Sample(normal, (size, size * p.X(), size * p.Y(), size * p.Z()))

    def _is_past(self, sample: _Sample) -> bool:
        return sample.normal[2] < self._max_nz

    def _line_samples(self, start: float, end: float, v: float) -> list[tuple[float, _Sample]]:
        line = [(u, self._sample(u, v)) for u in self._along_u.divide(start, end)]
        # The normal can dip past the limit and back between two samples.
        extra: dict[float, _Sample] = {}
        for (ua, a), (ub, b), (uc, c) in zip(line, line[1:], line[2:], strict=False):
            side = self._is_past(b)
            if self._is_past(a) != side or self._is_past(c) != side:
                continue
            turn = _turning_point((ua, a.normal[2]), (ub, b.normal[2]), (uc, c.normal[2]))
            if turn is not None and (turn[1] < self._max_nz) != side:
                extra[turn[0]] = self._sample(turn[0], v)
        return sorted([*line, *extra.items()], key=lambda item: item[0]) if extra else line

    def _past_limit(
        self, v: float, a: tuple[float, _Sample], b: tuple[float, _Sample]
    ) -> tuple[float, float]:
        """The stretch between two neighbouring samples that is past the limit."""
        if self._is_past(a[1]) == self._is_past(b[1]):
            return (a[0], b[0]) if self._is_past(a[1]) else (a[0], a[0])
        past, clear = (a[0], b[0]) if self._is_past(a[1]) else (b[0], a[0])
        for _ in range(_HALVINGS):
            mid = (past + clear) / 2
            if self._is_past(self._sample(mid, v)):
                past = mid
            else:
                clear = mid
        cut = (past + clear) / 2
        return (a[0], cut) if self._is_past(a[1]) else (cut, b[0])

    def _line(self, v: float) -> _Sums:
        """The integrals along the line of constant ``v``."""
        crossings = _crossings(self._segments, v)
        # A line through a gap between two trim curves has an open end: leave it out.
        if not crossings or sum(sign for _, sign in crossings) != 0:
            return _NOTHING
        start, end = crossings[0][0], crossings[-1][0]
        if start >= end:
            return _NOTHING
        sums = [0.0] * 5
        for a, b in pairwise(self._line_samples(start, end, v)):
            if a[0] >= b[0]:
                continue
            limit = self._past_limit(v, a, b)
            # Clip to the stretches of the line inside the outline: a point is inside
            # when the crossings to its right add up to one.
            cuts = [a[0], *(u for u, _ in crossings if a[0] < u < b[0]), b[0]]
            for low, high in pairwise(cuts):
                inside = sum(sign for u, sign in crossings if u > (low + high) / 2)
                if not inside:
                    continue
                for past, lo, hi in ((0, low, high), (1, max(low, limit[0]), min(high, limit[1]))):
                    if hi <= lo:
                        continue
                    at = ((lo + hi) / 2 - a[0]) / (b[0] - a[0])
                    for k in range(4) if past else (0,):
                        ma, mb = a[1].moments[k], b[1].moments[k]
                        sums[past + k] += inside * (hi - lo) * (ma + (mb - ma) * at)
        return (sums[0], sums[1], sums[2], sums[3], sums[4])

    def _strip(self, low: float, high: float, lines: tuple[_Sums, ...], splits: int) -> _Sums:
        """The integrals from v = ``low`` to ``high``, given those along the lines at its
        lower edge, middle and upper edge."""
        width = high - low
        third = width / 3
        bottom, middle, top = lines
        inner = (self._line(low + third / 2), middle, self._line(high - third / 2))
        fine = [third * sum(line[k] for line in inner) for k in range(5)]
        settled = all(
            abs(fine[k] - width * middle[k]) <= _SETTLED * self._area
            and abs(fine[k] - width * (bottom[k] + top[k]) / 2) <= _EDGES_AGREE * self._area
            for k in range(2)
        )
        if splits and not settled:
            edges = (bottom, self._line(low + third), self._line(high - third), top)
            thirds = [
                self._strip(
                    low + i * third,
                    low + (i + 1) * third,
                    (edges[i], inner[i], edges[i + 1]),
                    splits - 1,
                )
                for i in range(3)
            ]
            fine = [sum(part[k] for part in thirds) for k in range(5)]
        return (fine[0], fine[1], fine[2], fine[3], fine[4])

    def integrate(self) -> _Sums:
        sums = [0.0] * 5
        if not self._bounds or self._bounds[0] == self._bounds[-1]:
            return _NOTHING
        positions = self._along_v.divide(self._bounds[0], self._bounds[-1])
        # No strip straddles the end of a trim edge, where the outline can jump, and
        # its edge lines lie just inside it.
        for low, high in pairwise(sorted({*positions, *self._bounds})):
            inset = (high - low) * 1e-6
            at = (low + inset, (low + high) / 2, high - inset)
            strip = self._strip(low, high, tuple(self._line(v) for v in at), _SPLITS)
            for k in range(5):
                sums[k] += strip[k]
        return (sums[0], sums[1], sums[2], sums[3], sums[4])


def measure_curved_overhang(face: Any, max_nz: float) -> CurvedOverhang | None:
    """Measure where ``face``'s normal Z is below ``max_nz``.

    Returns ``None`` for a flat face, whose one normal says it all. A face that cannot
    be measured counts in full unless every normal seen on it is within the limit.
    """
    measurement = _Measurement(face, max_nz)
    whole, past, *moments = measurement.integrate()
    low, high = measurement.normal_min, measurement.normal_max
    sampled = low[2] <= high[2]
    if sampled and all(b - a < _FLAT_NORMAL_TOL for a, b in zip(low, high, strict=True)):
        return None
    # abs(): the integrals are negative if the outline runs the other way round.
    if abs(abs(whole) - face.area) > _AREA_TOL * face.area:
        if sampled and low[2] >= max_nz:
            return CurvedOverhang(0.0, (0.0, 0.0, 0.0), measured=False)
        center = face.center()
        return CurvedOverhang(face.area, (center.X, center.Y, center.Z), measured=False)
    area = face.area * past / whole
    if area <= 0.0:
        return CurvedOverhang(0.0, (0.0, 0.0, 0.0))
    return CurvedOverhang(area, (moments[0] / past, moments[1] / past, moments[2] / past))
