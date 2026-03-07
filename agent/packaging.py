"""TestRobin Agent — packaging and auto-update support (TR-508).

PyInstaller build configuration and version checking for auto-updates.
"""

import json
import logging
import platform

import requests

from agent.config import BACKEND_URL

logger = logging.getLogger("testrobin.agent")

# Agent version — increment on each release
AGENT_VERSION = "0.1.0"
AGENT_BUILD = "2026-03-07"


def get_agent_info() -> dict:
    """Get agent version and platform information."""
    return {
        "version": AGENT_VERSION,
        "build": AGENT_BUILD,
        "platform": platform.system(),
        "platform_version": platform.version(),
        "python_version": platform.python_version(),
        "architecture": platform.machine(),
    }


def check_for_update(backend_url: str | None = None) -> dict:
    """Check backend for agent updates.

    Returns dict with 'update_available', 'latest_version', 'download_url'.
    """
    url = (backend_url or BACKEND_URL).replace("ws://", "http://").replace("wss://", "https://")
    # Strip /ws/agent path, use /agent/version endpoint
    base = url.split("/ws")[0] if "/ws" in url else url
    version_url = f"{base}/agent/version"

    try:
        resp = requests.get(version_url, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        latest = data.get("latest_version", AGENT_VERSION)
        return {
            "update_available": latest != AGENT_VERSION,
            "current_version": AGENT_VERSION,
            "latest_version": latest,
            "download_url": data.get("download_url", ""),
            "release_notes": data.get("release_notes", ""),
        }
    except Exception as e:
        logger.debug("Update check failed: %s", e)
        return {
            "update_available": False,
            "current_version": AGENT_VERSION,
            "latest_version": AGENT_VERSION,
            "error": str(e),
        }


# PyInstaller spec template for reference (not executed directly)
PYINSTALLER_SPEC = """
# -*- mode: python ; coding: utf-8 -*-
# TestRobin Agent PyInstaller spec
# Build: pyinstaller agent.spec --clean

a = Analysis(
    ['agent/__main__.py'],
    pathex=['.'],
    binaries=[],
    datas=[],
    hiddenimports=['pyautogui', 'PIL', 'websocket'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='testrobin-agent',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
"""
