"""TestRobin Agent — DPI/scaling handling for multi-monitor (TR-506).

Handles coordinate translation between logical (AI-reported) and physical
(screen pixel) coordinates. Critical for SAP GUI which may scale
differently per monitor on Windows with DPI scaling enabled.
"""

import logging
import platform
import sys

from agent.config import SCREEN_HEIGHT, SCREEN_WIDTH

logger = logging.getLogger("testrobin.agent")


class ScreenInfo:
    """Information about a screen/monitor."""

    __slots__ = ("index", "x", "y", "width", "height", "scale_factor")

    def __init__(self, index: int, x: int, y: int, width: int, height: int,
                 scale_factor: float = 1.0):
        self.index = index
        self.x = x          # top-left x in virtual desktop
        self.y = y          # top-left y in virtual desktop
        self.width = width
        self.height = height
        self.scale_factor = scale_factor

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "x": self.x, "y": self.y,
            "width": self.width, "height": self.height,
            "scale_factor": self.scale_factor,
        }


def detect_screens() -> list[ScreenInfo]:
    """Detect all connected monitors and their DPI scaling.

    Returns list of ScreenInfo objects. Falls back to pyautogui.size()
    if platform-specific detection fails.
    """
    system = platform.system()

    if system == "Darwin":
        return _detect_screens_macos()
    elif system == "Windows":
        return _detect_screens_windows()
    else:
        return _detect_screens_fallback()


def _detect_screens_macos() -> list[ScreenInfo]:
    """Detect screens on macOS using pyobjc (Quartz)."""
    try:
        from Quartz import CGDisplayBounds, CGGetActiveDisplayList, CGDisplayScreenSize
        max_displays = 16
        (err, display_ids, count) = CGGetActiveDisplayList(max_displays, None, None)
        if err != 0:
            return _detect_screens_fallback()

        screens = []
        for i, did in enumerate(display_ids[:count]):
            bounds = CGDisplayBounds(did)
            # Retina = 2x scale on macOS
            # CGDisplayScreenSize returns mm — use mode for actual pixels
            scale = _get_macos_scale(did)
            screens.append(ScreenInfo(
                index=i,
                x=int(bounds.origin.x),
                y=int(bounds.origin.y),
                width=int(bounds.size.width),
                height=int(bounds.size.height),
                scale_factor=scale,
            ))
        return screens if screens else _detect_screens_fallback()
    except ImportError:
        return _detect_screens_fallback()


def _get_macos_scale(display_id) -> float:
    """Get Retina scale factor for a macOS display."""
    try:
        from Quartz import CGDisplayPixelsWide, CGDisplayBounds
        bounds = CGDisplayBounds(display_id)
        logical_width = bounds.size.width
        pixel_width = CGDisplayPixelsWide(display_id)
        if logical_width > 0:
            return pixel_width / logical_width
        return 1.0
    except Exception:
        return 1.0


def _detect_screens_windows() -> list[ScreenInfo]:
    """Detect screens on Windows using ctypes."""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        user32.SetProcessDPIAware()

        # Get primary monitor info
        w = user32.GetSystemMetrics(0)  # SM_CXSCREEN
        h = user32.GetSystemMetrics(1)  # SM_CYSCREEN

        # Get DPI for primary monitor
        try:
            dpi = ctypes.windll.shcore.GetDpiForSystem()
            scale = dpi / 96.0
        except Exception:
            scale = 1.0

        screens = [ScreenInfo(index=0, x=0, y=0, width=w, height=h,
                              scale_factor=scale)]

        # Enumerate additional monitors via EnumDisplayMonitors
        # (simplified — full implementation needs callback)
        return screens
    except Exception:
        return _detect_screens_fallback()


def _detect_screens_fallback() -> list[ScreenInfo]:
    """Fallback screen detection using pyautogui."""
    if SCREEN_WIDTH > 0 and SCREEN_HEIGHT > 0:
        return [ScreenInfo(index=0, x=0, y=0, width=SCREEN_WIDTH,
                           height=SCREEN_HEIGHT, scale_factor=1.0)]
    try:
        import pyautogui
        size = pyautogui.size()
        return [ScreenInfo(index=0, x=0, y=0, width=size.width,
                           height=size.height, scale_factor=1.0)]
    except Exception:
        return [ScreenInfo(index=0, x=0, y=0, width=1920, height=1080,
                           scale_factor=1.0)]


def logical_to_physical(x: int, y: int, screens: list[ScreenInfo]) -> tuple[int, int]:
    """Convert logical coordinates to physical screen pixels.

    Finds which screen contains the point and applies its scale factor.
    """
    screen = _find_screen(x, y, screens)
    if not screen:
        return (x, y)

    # Translate to screen-local coordinates, scale, translate back
    local_x = x - screen.x
    local_y = y - screen.y
    phys_x = int(local_x * screen.scale_factor) + screen.x
    phys_y = int(local_y * screen.scale_factor) + screen.y
    return (phys_x, phys_y)


def physical_to_logical(x: int, y: int, screens: list[ScreenInfo]) -> tuple[int, int]:
    """Convert physical pixel coordinates to logical coordinates."""
    screen = _find_screen(x, y, screens)
    if not screen or screen.scale_factor == 0:
        return (x, y)

    local_x = x - screen.x
    local_y = y - screen.y
    log_x = int(local_x / screen.scale_factor) + screen.x
    log_y = int(local_y / screen.scale_factor) + screen.y
    return (log_x, log_y)


def _find_screen(x: int, y: int, screens: list[ScreenInfo]) -> ScreenInfo | None:
    """Find which screen contains the given point."""
    for s in screens:
        if (s.x <= x < s.x + s.width and s.y <= y < s.y + s.height):
            return s
    # If not found, return primary (index 0)
    return screens[0] if screens else None
