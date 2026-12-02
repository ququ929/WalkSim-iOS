"""Windows administrator privilege detection for WalkSim-iOS."""

from __future__ import annotations

import sys


def is_admin() -> bool:
    """Return True if the current process holds Windows administrator privileges.

    On non-Windows platforms this returns ``False`` (admin enforcement is
    Windows-specific for iOS 17+ USB CoreDeviceTunnelProxy channels).
    """
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False
