"""The geometry check the GUI suites share: a dialog placed on its
window's center (#1014) agrees with that center within a pixel on each
axis.

``center_on_parent`` places the dialog from its ``frameGeometry()``
and the suites read its ``geometry()``, and ``QRect.center()`` halves a
half pixel down. On the macOS runner the two centers agreed in one run
and differed by a pixel in the next, on the same tree (#1244). The
one-pixel tolerance holds the rule — the dialog sits on its window,
never at a manager's corner — across that rounding.
"""


def assert_centered_on(center, window_center) -> None:
    """``center`` is ``window_center`` within a pixel on each axis
    (#1244)."""
    dx = abs(center.x() - window_center.x())
    dy = abs(center.y() - window_center.y())
    assert dx <= 1 and dy <= 1, (center, window_center)
