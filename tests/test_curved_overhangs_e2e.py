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
    Cone,
    Cylinder,
    Face,
    GeomType,
    Pos,
    Rot,
    Shape,
    Sphere,
    export_step,
    import_step,
)

from augura import analyze, find_overhangs, orientation_scores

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
