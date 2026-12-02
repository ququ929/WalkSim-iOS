"""Windows Apple USB driver / Apple Mobile Device Service detection for WalkSim-iOS.

Exit codes when invoked as a script (used by ``setup.bat``):
- ``0`` (``STATUS_READY``): ``127.0.0.1:27015`` (Apple usbmuxd) is listening and reachable.
- ``2`` (``STATUS_INSTALLED_STOPPED``): Apple driver / iTunes / Apple Devices appears installed,
  but ``127.0.0.1:27015`` is not currently reachable.
- ``1`` (``STATUS_NOT_INSTALLED``): Neither usbmuxd nor Apple driver installation was detected.
"""

from __future__ import annotations

import os
import socket
import sys

STATUS_READY = 0
STATUS_NOT_INSTALLED = 1
STATUS_INSTALLED_STOPPED = 2

USBMUXD_HOST = "127.0.0.1"
USBMUXD_PORT = 27015

_SERVICE_REG_PATH = r"SYSTEM\CurrentControlSet\Services\Apple Mobile Device Service"
_STORE_PACKAGES_REG_PATH = (
    r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
    r"\AppModel\Repository\Packages"
)
_STORE_PACKAGE_PREFIXES = ("AppleInc.AppleDevices", "AppleInc.iTunes")


def is_usbmuxd_reachable(
    host: str = USBMUXD_HOST,
    port: int = USBMUXD_PORT,
    timeout: float = 0.5,
) -> bool:
    """Return True if Apple Mobile Device Service (usbmuxd) accepts TCP connections."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def is_apple_driver_installed() -> bool:
    """Return True if Apple Mobile Device Support / iTunes / Apple Devices is installed on Windows."""
    if sys.platform != "win32":
        return False

    for env_key in ("CommonProgramFiles", "CommonProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base and os.path.isdir(os.path.join(base, "Apple", "Mobile Device Support")):
            return True

    try:
        import winreg
    except ImportError:
        return False

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SERVICE_REG_PATH):
            return True
    except OSError:
        pass

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _STORE_PACKAGES_REG_PATH) as pkg_key:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(pkg_key, idx)
                except OSError:
                    break
                if name.startswith(_STORE_PACKAGE_PREFIXES):
                    return True
                idx += 1
    except OSError:
        pass

    return False


def check_apple_driver_status() -> int:
    """Return ``STATUS_READY`` (0), ``STATUS_INSTALLED_STOPPED`` (2), or ``STATUS_NOT_INSTALLED`` (1)."""
    if is_usbmuxd_reachable():
        return STATUS_READY
    if is_apple_driver_installed():
        return STATUS_INSTALLED_STOPPED
    return STATUS_NOT_INSTALLED


if __name__ == "__main__":
    raise SystemExit(check_apple_driver_status())
