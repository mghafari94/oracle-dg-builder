"""WCAG 2.1 AA contrast of the theme tokens (1.4.3 text 4.5:1, 1.4.11 input borders 3:1)."""
import pytest

from dgb.theme import COLORS


def _lum(h):
    h = h.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4  # noqa: E731
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def ratio(a, b):
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


TEXT = [("text", "bg"), ("text", "card"), ("muted", "bg"), ("muted", "card"), ("muted", "button"),
        ("on_accent", "accent"), ("accent", "card"), ("accent", "bg"), ("text", "rail_sel"),
        ("rail_text", "rail"), ("text", "button"), ("log_text", "log"), ("ok", "card"), ("warn", "card"),
        ("fail", "card"), ("card", "danger")]


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_text_contrast(mode):
    c = COLORS[mode]
    for fg, bg in TEXT:
        assert ratio(c[fg], c[bg]) >= 4.5, (mode, fg, bg, ratio(c[fg], c[bg]))
    for t in ("t1", "t2", "t3", "t4", "t5", "t6"):
        assert ratio("#FFFFFF", c[t]) >= 4.5, (mode, t)


@pytest.mark.parametrize("mode", ["light", "dark"])
def test_input_borders_are_visible(mode):
    c = COLORS[mode]
    assert ratio(c["field"], c["card"]) >= 3 and ratio(c["field"], c["bg"]) >= 3


from dgb.theme import native_style_for, windows_build  # noqa: E402

KEYS = ["Windows", "Fusion", "windowsvista", "windows11", "macos"]


def test_style_follows_the_windows_version():
    assert native_style_for("light", KEYS, "win32", 22631) == "windows11"      # Windows 11
    assert native_style_for("dark", KEYS, "win32", 22631) == "windows11"
    assert native_style_for("light", KEYS, "win32", 19045) == "windowsvista"   # Windows 10
    assert native_style_for("dark", KEYS, "win32", 19045) is None              # no dark mode there -> Fluent
    assert native_style_for("light", KEYS, "win32", 7601) == "windowsvista"    # Windows 7
    assert native_style_for("light", ["Windows", "Fusion"], "win32", 22631) is None  # style not shipped
    assert native_style_for("light", KEYS, "darwin") == "macos"
    assert native_style_for("light", ["Windows", "Fusion"], "linux") is None


def test_windows_build_parsing():
    assert windows_build("10.0.22631") == 22631 and windows_build("6.1.7601") == 7601 and windows_build("") == 0
