"""Tests for DPI/scaling handling (TR-506)."""

from agent.scaling import (
    ScreenInfo,
    _find_screen,
    logical_to_physical,
    physical_to_logical,
)


def _dual_monitor():
    """Two screens: primary 1920x1080 at 1x, secondary 2560x1440 at 1.5x."""
    return [
        ScreenInfo(0, 0, 0, 1920, 1080, 1.0),
        ScreenInfo(1, 1920, 0, 2560, 1440, 1.5),
    ]


def test_screen_info_to_dict():
    s = ScreenInfo(0, 0, 0, 1920, 1080, 2.0)
    d = s.to_dict()
    assert d["width"] == 1920
    assert d["scale_factor"] == 2.0
    assert d["index"] == 0


def test_find_screen_primary():
    screens = _dual_monitor()
    found = _find_screen(500, 500, screens)
    assert found.index == 0


def test_find_screen_secondary():
    screens = _dual_monitor()
    found = _find_screen(2000, 500, screens)
    assert found.index == 1


def test_find_screen_out_of_bounds_returns_primary():
    screens = _dual_monitor()
    found = _find_screen(9999, 9999, screens)
    assert found.index == 0


def test_logical_to_physical_1x():
    screens = [ScreenInfo(0, 0, 0, 1920, 1080, 1.0)]
    px, py = logical_to_physical(100, 200, screens)
    assert px == 100
    assert py == 200


def test_logical_to_physical_2x():
    screens = [ScreenInfo(0, 0, 0, 1920, 1080, 2.0)]
    px, py = logical_to_physical(100, 200, screens)
    assert px == 200
    assert py == 400


def test_logical_to_physical_1_5x():
    screens = [ScreenInfo(0, 0, 0, 1920, 1080, 1.5)]
    px, py = logical_to_physical(100, 200, screens)
    assert px == 150
    assert py == 300


def test_logical_to_physical_dual_monitor():
    screens = _dual_monitor()
    # Point on second screen (x=2000) with 1.5x scaling
    px, py = logical_to_physical(2020, 100, screens)
    # local_x = 2020 - 1920 = 100, scaled = 150, + offset 1920 = 2070
    assert px == 2070
    assert py == 150


def test_physical_to_logical_2x():
    screens = [ScreenInfo(0, 0, 0, 1920, 1080, 2.0)]
    lx, ly = physical_to_logical(200, 400, screens)
    assert lx == 100
    assert ly == 200


def test_roundtrip_conversion():
    screens = [ScreenInfo(0, 0, 0, 1920, 1080, 1.25)]
    x, y = 100, 200
    px, py = logical_to_physical(x, y, screens)
    lx, ly = physical_to_logical(px, py, screens)
    assert lx == x
    assert ly == y


def test_detect_screens_returns_list():
    from agent.scaling import detect_screens
    screens = detect_screens()
    assert isinstance(screens, list)
    assert len(screens) >= 1
    assert screens[0].width > 0
    assert screens[0].height > 0
