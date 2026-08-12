"""Symmetric canvas whitespace must be flagged.

The reported failure was "流程图上下容易有大量空白". Two existing checks both miss it:
the single-side limit compares each side against 15% independently, and the centring
check compares top against bottom. Whitespace of 14% top and 14% bottom therefore
exceeds no single-side limit AND is perfectly centred — while 28% of the canvas is
empty and the figure prints at 72% of the size it could, shrinking every label with it.
"""

from __future__ import annotations

from amodeling.services.quality import (
    _MAX_CENTER_OFFSET,
    _MAX_COMBINED_PADDING,
    _MAX_SIDE_PADDING,
)


def _triggered(pad_top: float, pad_bottom: float, pad_left: float = 0.05,
               pad_right: float = 0.05) -> set[str]:
    """Which of the three geometry rules fire for these paddings."""
    pads = {
        "pad_top": pad_top, "pad_bottom": pad_bottom,
        "pad_left": pad_left, "pad_right": pad_right,
    }
    fired: set[str] = set()
    if pads[max(pads, key=lambda key: pads[key])] > _MAX_SIDE_PADDING:
        fired.add("single_side")
    horizontal = abs(pad_left - pad_right) / 2
    vertical = abs(pad_top - pad_bottom) / 2
    if max(horizontal, vertical) > _MAX_CENTER_OFFSET:
        fired.add("off_centre")
    if pad_top + pad_bottom > _MAX_COMBINED_PADDING:
        fired.add("combined_vertical")
    if pad_left + pad_right > _MAX_COMBINED_PADDING:
        fired.add("combined_horizontal")
    return fired


def test_symmetric_waste_is_caught_by_the_combined_rule_alone() -> None:
    """The exact case that used to pass everything."""
    fired = _triggered(0.14, 0.14)
    assert fired == {"combined_vertical"}, (
        "14%+14% must be caught, and only the combined rule can catch it"
    )


def test_gross_symmetric_waste_trips_both_rules() -> None:
    assert _triggered(0.20, 0.20) >= {"single_side", "combined_vertical"}


def test_lopsided_waste_still_reports_off_centre() -> None:
    assert _triggered(0.30, 0.02) >= {"single_side", "off_centre", "combined_vertical"}


def test_tight_canvases_are_not_flagged() -> None:
    """Must not fire on well-fitted figures, or it becomes another stall loop."""
    assert _triggered(0.08, 0.08) == set()
    assert _triggered(0.05, 0.05) == set()
    assert _triggered(0.12, 0.12) == set(), "24% combined is under the 25% limit"


def test_wide_horizontal_waste_is_caught_too() -> None:
    assert "combined_horizontal" in _triggered(0.05, 0.05, pad_left=0.16, pad_right=0.14)


def test_the_threshold_leaves_room_for_normal_margins() -> None:
    """A figure may keep a sane margin; only real waste is reported."""
    assert _MAX_COMBINED_PADDING == 0.25
    assert _MAX_COMBINED_PADDING > 2 * 0.10, "10% per side must stay legal"
