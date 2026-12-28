"""End-to-end overhang tests for curved faces (#66): the area past the limit counts,
not the normal at one point. Expected areas are worked out by hand."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, cast

import pytest
from build123d import (
    Align,
    Box,
    Circle,
    Cone,
    Cylinder,
    Edge,
    Face,
    GeomType,
    Helix,
    Plane,
    Polyline,
    Pos,
    Rot,
    Shape,
    Solid,
    Sphere,
    Spline,
    ThreePointArc,
    Vector,
    Wire,
    export_step,
    extrude,
    fillet,
    import_step,
    make_face,
    sweep,
)

from augura import Severity, analyze, find_overhangs, orientation_scores
from augura._occt import occt
from augura.curved_overhang import _curve_direction, _outline

LOW = (Align.CENTER, Align.CENTER, Align.MIN)


def _bore() -> Shape[Any]:
    """A block with a 30 mm horizontal hole, 30 mm long, through it."""
    return cast(
        Shape[Any],
        Box(50, 30, 50, align=LOW) - Pos(0, 0, 25) * Rot(90, 0, 0) * Cylinder(15, 30),
    )


def _rod() -> Shape[Any]:
    """A 40 mm rod, 40 mm long, lying on the bed."""
    return cast(Shape[Any], Pos(0, 0, 20) * Rot(90, 0, 0) * Cylinder(20, 40))


def _ball() -> Shape[Any]:
    """A 20 mm ball standing on the bed."""
    return cast(Shape[Any], Sphere(10, align=LOW))


BY_HAND = [
    # A quarter of the wall is within 45 deg of straight down.
    pytest.param(_bore, 2 * math.pi * 15 * 30 / 4, id="bore-707"),
    pytest.param(_rod, 2 * math.pi * 20 * 40 / 4, id="rod-1257"),
    # The cap within 45 deg of the bottom.
    pytest.param(_ball, 2 * math.pi * 10**2 * (1 - math.cos(math.pi / 4)), id="ball-184"),
]


@pytest.mark.parametrize(("build", "expected"), BY_HAND)
def test_area_past_the_limit_matches_the_value_by_hand(
    build: Any, expected: float, tmp_path: Path
) -> None:
    (overhang,) = analyze(build()).overhangs
    assert overhang.area == pytest.approx(expected, rel=2e-3)

    # The same through a STEP file, as the command line reads it.
    export_step(build(), tmp_path / "part.step")
    (overhang,) = analyze(import_step(tmp_path / "part.step")).overhangs
    assert overhang.area == pytest.approx(expected, rel=2e-3)


def test_a_bore_is_reported_at_its_roof() -> None:
    (overhang,) = analyze(_bore()).overhangs
    assert overhang.location is not None
    # The centroid of a quarter cylinder's arc is r * sin(45 deg) / (45 deg in radians).
    roof = 25 + 15 * math.sin(math.pi / 4) / (math.pi / 4)
    assert overhang.location == pytest.approx((0, 0, roof), abs=0.05)


@pytest.mark.parametrize(("build", "expected"), BY_HAND)
def test_mirrored_orientations_score_the_same(build: Any, expected: float) -> None:
    pairs: list[list[tuple[float, float, float]]] = [
        [(0, 90, 0), (0, -90, 0)],
        [(0, 0, 0), (180, 0, 0)],
    ]
    for pair in pairs:
        one, other = orientation_scores(build(), candidates=pair)
        assert one.overhang_area == pytest.approx(expected, rel=2e-3)
        assert other.overhang_area == pytest.approx(one.overhang_area, rel=1e-3)


def test_the_support_angle_sets_how_much_of_a_curve_counts() -> None:
    for angle in (20.0, 60.0):
        (overhang,) = analyze(_bore(), support_angle=angle).overhangs
        assert overhang.area == pytest.approx(2 * math.radians(angle) * 15 * 30, rel=2e-3)


@pytest.mark.parametrize("angle", [5.0, 10.0, 30.0, 44.0, 46.0, 50.0, 80.0])
@pytest.mark.parametrize("pose", [(0, 0, 0), (90, 0, 0), (33, 21, 70)])
def test_a_ball_at_any_angle_in_any_pose(angle: float, pose: tuple[float, float, float]) -> None:
    ball = Rot(*pose) * Sphere(10)
    (overhang,) = analyze(ball, support_angle=angle).overhangs
    assert overhang.area == pytest.approx(
        2 * math.pi * 10**2 * (1 - math.cos(math.radians(angle))),
        rel=0.01,
        abs=0.05,  # 0.004% of the ball: the area settles to a share of the face
    )


@pytest.mark.parametrize("foot", [0.5, 1.0, 2.0])
def test_a_ball_with_a_flat_foot_loses_the_foot(foot: float) -> None:
    ball = Sphere(10) - Pos(0, 0, -20 + foot) * Box(40, 40, 20)
    (overhang,) = [f for f in analyze(ball).overhangs if "curved" in f.message]
    # The zone between the foot and 45 deg: 2 * pi * r * its height.
    zone = 2 * math.pi * 10 * (10 * (1 - math.cos(math.pi / 4)) - foot)
    assert overhang.area == pytest.approx(zone, rel=0.01)


@pytest.mark.parametrize("waves", [3, 16])
def test_every_wave_of_a_corrugated_underside_counts(waves: int) -> None:
    # One spline face; a fixed number of samples across it would miss whole waves.
    count = 60 * waves
    xs = [100 * i / count for i in range(count + 1)]
    slope = 1.5
    height = slope * 100 / (2 * math.pi * waves)
    wave = Spline(*[(x, height * math.sin(2 * math.pi * waves * x / 100)) for x in xs])
    rest = Polyline((100, 0), (100, 40), (0, 40), (0, 0))
    slab = Rot(90, 0, 0) * extrude(make_face([wave, rest]), 10)
    n = 20000
    slopes = [slope * math.cos(2 * math.pi * (i + 0.5) / n) for i in range(n)]
    expected = 100 * 10 * sum(math.hypot(1, s) for s in slopes if abs(s) < 1) / n
    curved = [f for f in find_overhangs(slab) if "curved" in f.message]
    assert sum(f.area or 0.0 for f in curved) == pytest.approx(expected, rel=0.01)


def test_every_wave_of_an_offset_profile_counts() -> None:
    # The underside follows a curve stored as an offset of a spline: same waves, own type.
    waves, step = 16, 0.4
    count = 16 * waves
    xs = [6 * waves * i / count for i in range(count + 1)]
    wave = Spline(*[(x, math.sin(2 * math.pi * x / 6)) for x in xs])
    curve = occt("BRepAdaptor").BRepAdaptor_Curve(wave.wrapped).BSpline()
    offset = occt("Geom").Geom_OffsetCurve(curve, -step, occt("gp").gp_Dir(0, 0, 1))
    edge = Edge(occt("BRepBuilderAPI").BRepBuilderAPI_MakeEdge(offset).Edge())
    a, b = edge @ 0, edge @ 1
    slab = Rot(90, 0, 0) * extrude(make_face([edge, Polyline(b, (b.X, 8), (a.X, 8), a)]), 15)
    # Offsetting by d keeps the slope and stretches each length by 1 - d * curvature.
    n = 100000
    expected = 0.0
    for i in range(n):
        t = 2 * math.pi * (i + 0.5) / n
        slope, bend = 2 * math.pi / 6 * math.cos(t), -((2 * math.pi / 6) ** 2) * math.sin(t)
        if abs(slope) < 1:
            length = math.hypot(1, slope)
            expected += length * (1 + step * bend / length**3) * 6 * waves * 15 / n
    curved = [f for f in find_overhangs(slab) if "curved" in f.message]
    assert sum(f.area or 0.0 for f in curved) == pytest.approx(expected, rel=0.01)


def test_a_trim_edge_stored_as_an_offset_is_sampled_like_its_spline() -> None:
    d2, gp, adaptor = occt("Geom2d"), occt("gp"), occt("Geom2dAdaptor").Geom2dAdaptor_Curve
    circle = d2.Geom2d_Circle(gp.gp_Ax2d(gp.gp_Pnt2d(0, 0), gp.gp_Dir2d(1, 0)), 2.0)
    spline = occt("Geom2dConvert").Geom2dConvert.CurveToBSplineCurve_s(circle)
    along = _curve_direction(adaptor(spline))
    assert along.knots
    assert _curve_direction(adaptor(d2.Geom2d_OffsetCurve(spline, 0.5))) == along


def test_every_turn_of_a_coil_counts() -> None:
    # A 16-turn spring lying on its side: one spline face.
    pitch, radius, wire, turns = 3.0, 10.0, 1.0, 16
    path = Helix(pitch, pitch * turns, radius)
    spring = sweep(Plane(origin=path @ 0, z_dir=path % 0) * Circle(wire), path=path)
    # Where the wire climbs, less of its underside faces down past 45 deg.
    turn = math.hypot(2 * math.pi * radius, pitch)
    n = 20000
    climbs = [2 * math.pi * radius / turn * math.cos(2 * math.pi * i / n) for i in range(n)]
    down = [math.sqrt(1 - c * c) for c in climbs]
    limit = math.cos(math.pi / 4)
    share = sum(2 * math.acos(limit / d) for d in down if d > limit) / n
    expected = turns * turn * wire * share
    for score in orientation_scores(spring, candidates=[(90.0, 0.0, 0.0), (-90.0, 0.0, 0.0)]):
        assert score.overhang_area == pytest.approx(expected, rel=0.01)


@pytest.mark.parametrize(("waves", "height", "level"), [(8, 1.0, -6.6), (16, 0.4, -6.8)])
def test_a_wavy_trim_edge_is_followed(waves: int, height: float, level: float) -> None:
    # A lying rod whose underside is cut away along a wave, leaving scraps past 45 deg.
    def cut(y: float) -> float:
        return level + height * math.cos(2 * math.pi * waves * y / 40 + 0.7)

    count = 16 * waves
    wave = Spline(*[(40 * i / count, cut(40 * i / count)) for i in range(count + 1)])
    above = make_face([wave, Polyline(wave @ 1, (40, 20), (0, 20), wave @ 0)])
    rod = Pos(0, 20, 0) * Rot(90, 0, 0) * Cylinder(10, 40)
    part = rod & extrude(Plane.YZ * above, 15, both=True)
    (wall,) = [f for f in part.faces() if f.geom_type == GeomType.CYLINDER]
    n = 100000
    cuts = [math.acos(-cut(40 * (i + 0.5) / n) / 10) for i in range(n)]
    expected = 2 * 10 * 40 * sum(max(0.0, math.pi / 4 - c) for c in cuts) / n
    (overhang,) = find_overhangs(part, faces=[wall])
    assert overhang.area == pytest.approx(expected, abs=0.1)
    assert "could not be measured" not in overhang.message


@pytest.mark.parametrize("edges_read", [0, 3])
def test_a_face_that_cannot_be_measured_is_counted_in_full(
    monkeypatch: pytest.MonkeyPatch, edges_read: int
) -> None:
    # An outline that cannot be read at all, and one with an edge missing.
    def broken(face: Any) -> Any:
        segments, bounds = _outline(face)
        rows = [s for s in segments if s[0][1] != s[1][1]]
        return ([s for s in segments if s is not rows[0]], bounds) if edges_read else ([], [])

    monkeypatch.setattr("augura.curved_overhang._outline", broken)
    (overhang,) = analyze(_rod()).overhangs
    assert overhang.area == pytest.approx(2 * math.pi * 20 * 40)
    assert "could not be measured" in overhang.message


@pytest.mark.parametrize("waves", [(3, 5), (2, 6)])
def test_a_wavy_panel_is_measured_although_its_stored_area_is_out(waves: tuple[int, int]) -> None:
    # build123d's area for these offset faces is 2% and 7% out; the measurement stands.
    def height(x: float, y: float) -> float:
        return math.sin(2 * math.pi * waves[0] * x / 40) * math.cos(2 * math.pi * waves[1] * y / 40)

    points = [
        [Vector(x, y, height(x, y)) for y in (40 * j / 60 for j in range(61))]
        for x in (40 * i / 60 for i in range(61))
    ]
    panel = Solid.thicken(Face.make_surface_from_array_of_points(points), 1.2)
    top = max((f for f in panel.faces() if f.area > 1600), key=lambda f: f.normal_at(f.center()).Z)
    findings = find_overhangs(panel, faces=[top])
    assert sum(f.area or 0.0 for f in findings) < 10
    assert all("could not be measured" not in f.message for f in findings)


def test_only_the_trimmed_part_of_a_curved_face_counts() -> None:
    # Cutting the roof's middle third out of the bore leaves two thirds of the area.
    part = _bore() - Pos(0, 0, 40) * Box(40, 10, 30)
    curved = [f for f in find_overhangs(part) if "curved" in f.message]
    assert sum(f.area or 0.0 for f in curved) == pytest.approx(707 * 2 / 3, rel=5e-3)


def test_a_hole_in_the_roof_of_a_bore_is_deducted() -> None:
    # The drill meets the roof across a curved trim edge. Over |x| <= 4, the roof removed
    # is the integral of 2*sqrt(16 - x^2) * 15/sqrt(225 - x^2), about 50.7 mm2.
    n = 2000
    xs = [-4 + 8 * (i + 0.5) / n for i in range(n)]
    removed = sum(2 * math.sqrt(16 - x * x) * 15 / math.sqrt(225 - x * x) for x in xs) * 8 / n
    part = _bore() - Pos(0, 0, 40) * Cylinder(4, 30)
    (overhang,) = analyze(part).overhangs
    assert overhang.area == pytest.approx(2 * math.pi * 15 * 30 / 4 - removed, rel=3e-3)


def test_vertical_and_45_degree_curved_faces_need_no_support() -> None:
    assert analyze(Cylinder(10, 30)).overhangs == ()
    # Widening upwards at exactly 45 deg: borderline, as for a flat 45 deg face.
    assert analyze(Cone(10, 20, 10)).overhangs == ()
    # Just past it, the whole wall counts.
    (overhang,) = analyze(Cone(10, 20, 9)).overhangs
    assert overhang.area == pytest.approx(math.pi * 30 * math.hypot(10, 9), rel=1e-3)


def test_a_plane_stored_as_a_spline_is_still_a_flat_face() -> None:
    # It keeps the one-normal path, so its message still says it is a flat ceiling.
    ceiling = Face.make_surface_from_array_of_points(
        [[Pos(x, y, 0).position for y in (0, 5, 10)] for x in (0, 5, 10)]
    )
    assert ceiling.geom_type != GeomType.PLANE
    down = ceiling if ceiling.normal_at(ceiling.center()).Z < 0 else -ceiling
    (overhang,) = find_overhangs(Box(1, 1, 1, align=LOW), faces=[Pos(0, 0, 20) * down])
    assert overhang.message.startswith("Flat 100.0 mm2 ceiling")


def _cross_hole(diameter: float) -> Shape[Any]:
    block = Box(30, 20, 30, align=LOW)
    return cast(Shape[Any], block - Pos(0, 0, 15) * Rot(90, 0, 0) * Cylinder(diameter / 2, 20))


@pytest.mark.parametrize("diameter", [3.0, 6.0])
def test_a_small_cross_hole_is_a_bridge(diameter: float) -> None:
    report = analyze(_cross_hole(diameter))
    assert report.overhangs == ()
    (bridge,) = report.bridges
    assert bridge.severity is Severity.INFO
    # The roof's own area and place, as for an overhang.
    assert bridge.area == pytest.approx(math.pi * diameter * 20 / 4, rel=2e-3)
    assert bridge.location is not None and bridge.location[2] > 15
    pair: list[tuple[float, float, float]] = [(0, 0, 0), (180, 0, 0), (0, 90, 0), (0, -90, 0)]
    assert [
        s.overhang_area for s in orientation_scores(_cross_hole(diameter), candidates=pair)
    ] == [0.0] * 4


def test_a_larger_cross_hole_warns() -> None:
    for part in (_cross_hole(8.0), _bore()):
        report = analyze(part)
        assert report.bridges == ()
        assert len(report.overhangs) == 1


def test_max_bridge_moves_the_limit_for_cross_holes() -> None:
    # The chord of a 6 mm hole at 45 deg is 4.24 mm, that of an 8 mm hole 5.66 mm.
    assert analyze(_cross_hole(6.0), max_bridge=4.2).overhangs
    assert analyze(_cross_hole(8.0), max_bridge=5.7).bridges


@pytest.mark.parametrize("tilt", [0.5, 1.5])
def test_only_a_level_hole_is_a_bridge(tilt: float) -> None:
    hole = Pos(0, 0, 15) * Rot(90 + tilt, 0, 0) * Cylinder(1.5, 40)
    report = analyze(Box(30, 20, 30, align=LOW) - hole)
    assert len(report.bridges) == (1 if tilt < 1 else 0)
    assert len(report.overhangs) == (0 if tilt < 1 else 1)


def test_a_blind_hole_is_a_bridge() -> None:
    blind = Box(30, 20, 30, align=LOW) - Pos(0, -10, 15) * Rot(90, 0, 0) * Cylinder(1.5, 20)
    report = analyze(blind)
    assert report.overhangs == ()
    assert len(report.bridges) == 1


@pytest.mark.parametrize(("diameter", "kind"), [(8.0, "overhang"), (6.0, "bridge")])
def test_a_hole_split_at_its_crown_is_judged_by_its_whole_width(diameter: float, kind: str) -> None:
    # STEP files often store a hole as two halves. Half of an 8 mm hole is narrow enough
    # by itself; the hole is not.
    r = diameter / 2
    outer = Wire(Polyline((-15, -15), (15, -15), (15, 15), (-15, 15), close=True).edges())
    halves = [ThreePointArc((0, -r), (side * r, 0), (0, r)) for side in (1, -1)]
    block = Rot(90, 0, 0) * Solid.extrude(Face(outer, [Wire(halves)]), Vector(0, 0, 20))
    assert len(block.faces().filter_by(GeomType.CYLINDER)) == 2
    assert [f.kind for f in find_overhangs(block)] == [kind, kind]


def test_a_small_round_that_arches_over_nothing_still_warns() -> None:
    # A 3 mm rod on the bed bulges down; a cove under a ledge has one wall only.
    rod = Pos(0, 0, 1.5) * Rot(90, 0, 0) * Cylinder(1.5, 20)
    ledge = Pos(0, 0, 10) * Box(5, 20, 20) + Pos(5, 0, 18) * Box(5, 20, 4)
    corner = [e for e in ledge.edges() if e.center() == Vector(2.5, 0, 16)]
    for part in (rod, fillet(corner, 2)):
        report = analyze(part)
        assert report.bridges == ()
        assert [f for f in report.overhangs if "curved" in f.message]


def test_a_roof_that_ends_on_a_hanging_ridge_still_warns() -> None:
    # Every arc is narrow, but together they roof a wide gap with nothing to land on.
    def holes(diameter: float, pitch: float, count: int) -> list[Shape[Any]]:
        first = -pitch * (count - 1) / 2
        cylinder = Rot(90, 0, 0) * Cylinder(diameter / 2, 60)
        return [Pos(first + pitch * i, 0, 15) * cylinder for i in range(count)]

    block = Box(60, 20, 30, align=LOW)
    pocket = Pos(0, 0, 5) * Box(20, 60, 10, align=LOW)
    for part in (
        block - holes(6, 4, 2),
        block - holes(3, 2.5, 6),
        block - pocket - holes(4, 4, 5),  # the ridges end level with the axes
    ):
        report = analyze(part)
        assert report.bridges == ()
        assert report.overhangs


def test_a_hole_that_is_not_closed_all_round_still_warns() -> None:
    def hole(x: float, length: float = 60) -> Any:
        return Pos(x, 0, 15) * Rot(90, 0, 0) * Cylinder(3, length)

    block = Box(20, 40, 30, align=LOW)
    for part in (
        block - hole(9, 30),  # breaks out through a side, over part of its length
        block - hole(0) - Pos(17, 0, 0) * Cylinder(15, 30, align=LOW),  # grazed by a shaft
        block - hole(0) - Pos(5, 0, 14) * Box(10, 10, 2.5, align=LOW),  # a window beside it
        block - hole(0) - Pos(0, 0, 10) * Box(6, 60, 10),  # a round-topped slot
    ):
        report = analyze(part)
        assert report.bridges == ()
        assert report.overhangs


def test_a_hole_through_a_sharp_edge_still_warns() -> None:
    # Only steep edges are left, but they meet at a point and leave a side open.
    hole = Pos(0, 0, 15) * Rot(90, 0, 0) * Cylinder(3, 80)
    half = math.radians(25)
    wedge = make_face(
        Polyline((2, 0), (-28, 30 * math.tan(half)), (-28, -30 * math.tan(half)), (2, 0))
    )
    rhombus = make_face(Polyline((2, 0), (0, 1.1), (-2, 0), (0, -1.1), (2, 0)))
    for outline in (wedge, rhombus):
        report = analyze(extrude(outline, 30) - hole)
        assert report.bridges == ()
        assert report.overhangs


def test_a_hole_through_a_slanted_or_round_side_is_a_bridge() -> None:
    hole = Rot(90, 0, 0) * Cylinder(2, 60)
    post = Pos(0, 0, 15) * Rot(0, 0, 20) * hole
    for part in (
        Box(30, 20, 30, align=LOW) - post,
        Cylinder(8, 30, align=LOW) - Pos(0, 0, 15) * hole,
    ):
        report = analyze(part)
        assert report.overhangs == ()
        assert len(report.bridges) == 1
