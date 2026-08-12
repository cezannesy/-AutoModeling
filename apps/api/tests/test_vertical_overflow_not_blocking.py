"""A reported Overfull \\vbox must not block delivery on its own.

Live stall: 6 consecutive repair rounds on "发现 1 处纵向溢出，最大 253.45pt", with the
same finding every round. The ground-truth ink test on the same PDF found nothing near
any edge and a manual compile showed no overflow — so the writer kept deleting sound
content chasing a measurement with no visual counterpart.

The number TeX prints is by how much a box exceeded its target height when assembled,
not where the ink lands. Floats placed with [H], tall tabulars inside minipages and
\\vbox constructions in the document class routinely report a large overfull vbox and
still typeset well inside the paper. _pdf_boundary_findings measures actual ink against
the mediabox and is the authority for clipping.
"""

from __future__ import annotations

from amodeling.services.deterministic import _layout_findings, _vertical_overflow_pt

_VBOX = r"Overfull \vbox (253.45pt too high) has occurred while \output is active"


def test_vertical_overflow_alone_does_not_block() -> None:
    assert _layout_findings(_VBOX) == []


def test_the_magnitude_is_still_measured() -> None:
    """Not blocking is not the same as not knowing; the value is reported."""
    assert _vertical_overflow_pt(_VBOX) == 253.45
    assert _vertical_overflow_pt("nothing to report") == 0.0
    assert _vertical_overflow_pt(
        r"Overfull \vbox (5.0pt too high)" "\n" r"Overfull \vbox (91.25pt too high)"
    ) == 91.25


def test_horizontal_overflow_still_blocks_above_the_threshold() -> None:
    findings = _layout_findings(r"Overfull \hbox (95.0pt too wide) in paragraph at lines 20--22")
    assert len(findings) == 1
    assert "横向溢出" in findings[0]


def test_small_horizontal_overflow_stays_unblocked() -> None:
    """A competition page has ~70pt of physical margin to absorb this."""
    assert _layout_findings(r"Overfull \hbox (12.5pt too wide) in paragraph at lines 10--12") == []


def test_undefined_references_still_block() -> None:
    """The other blocking signals must be unaffected by this change."""
    findings = _layout_findings("LaTeX Warning: Reference `fig:x' on page 3 undefined on input line 7.")
    assert findings and any("引用" in item for item in findings)
