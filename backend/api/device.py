"""Pure-USB device discovery, connection, and AMFI endpoints for WalkSim-iOS.

Enforces:
- Windows administrator privilege check before establishing a USB device
  session (required for iOS 17+ CoreDeviceTunnelProxy channels).
- ZERO background watchdogs and ZERO automatic reconnection when USB is
  unplugged.
"""

from __future__ import annotations

import asyncio
import logging
import re as _re
import sys
from pathlib import Path as _Path

from fastapi import APIRouter, HTTPException

from models.schemas import DeviceInfo
from services import privileges

router = APIRouter(prefix="/api/device", tags=["device"])

logger = logging.getLogger("walksim.device")

# Single-device safety focus (keep cap = 1 active session)
MAX_DEVICES = 1

ADMIN_REQUIRED_MESSAGE = (
    "建立 USB 裝置通道（iOS 17 以上）需要系統管理員權限，請關閉本程式並重新執行 start.bat（於 UAC 視窗點選「是」，或按右鍵選擇「以系統管理員身分執行」）。"
)


def _dm():
    from main import app_state
    return app_state.device_manager


def _require_admin_for_usb() -> None:
    """Block USB device connection on Windows when not running as administrator."""
    if sys.platform == "win32" and not privileges.is_admin():
        raise HTTPException(
            status_code=403,
            detail={
                "code": "admin_required",
                "message": ADMIN_REQUIRED_MESSAGE,
            },
        )


# ── USB Device discovery ─────────────────────────────────


@router.get("/list", response_model=list[DeviceInfo])
async def list_devices() -> list[DeviceInfo]:
    """List iOS devices physically connected over USB."""
    dm = _dm()
    return await dm.discover_devices()


# ── AMFI Developer Mode helper ───────────────────────────


@router.post("/{udid}/amfi/reveal-developer-mode")
async def amfi_reveal_developer_mode(udid: str):
    """Reveal iOS 16+ 'Developer Mode' toggle in Settings -> Privacy & Security."""
    dm = _dm()
    conn = dm._connections.get(udid)
    if conn is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "device_not_connected", "message": "USB 裝置未連線，請先連線再試。"},
        )

    try:
        major = int((conn.ios_version or "0.0").split(".")[0])
    except Exception:
        major = 0
    if major < 16:
        raise HTTPException(
            status_code=400,
            detail={"code": "ios_too_old", "message": f"iOS {conn.ios_version} 沒有開發者模式，不需要此操作。"},
        )

    try:
        from pymobiledevice3.services.amfi import AmfiService
    except ImportError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "amfi_not_available", "message": f"AMFI 服務載入失敗：{exc}"},
        )

    amfi_lockdown = getattr(conn, "usbmux_lockdown", None) or conn.lockdown
    if amfi_lockdown is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "amfi_needs_usb", "message": "AMFI 需要使用 USB 連線，請插入 USB 後再試。"},
        )

    try:
        await AmfiService(amfi_lockdown).reveal_developer_mode_option_in_ui()
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "amfi_reveal_failed", "message": f"AMFI 喚醒開發者模式失敗：{exc.__class__.__name__}: {exc}"},
        )

    return {"status": "ok"}


# ── USB Connect / Disconnect / Info ──────────────────────


@router.post("/{udid}/connect")
async def connect_device(udid: str):
    """Connect to an iOS device over USB (manual action; requires Windows admin)."""
    from main import app_state
    from core.device_manager import UnsupportedIosVersionError

    _require_admin_for_usb()

    dm = _dm()
    if udid not in dm._connections and len(dm._connections) >= MAX_DEVICES:
        raise HTTPException(
            status_code=409,
            detail={"code": "max_devices_reached", "message": "已連線一台 USB 裝置，請先中斷連線再切換。"},
        )
    try:
        await dm.connect(udid)
        await app_state.ensure_engine_for_device(udid)
        info = None
        try:
            devs = await dm.discover_devices()
            info = next((d for d in devs if d.udid == udid), None)
        except Exception:
            pass
        try:
            from api.websocket import broadcast
            await broadcast("device_connected", {
                "udid": udid,
                "name": info.name if info else "",
                "ios_version": info.ios_version if info else "",
                "connection_type": "USB",
            })
            await broadcast("status", app_state.get_status_dict())
        except Exception:
            pass
        return {
            "status": "connected",
            "udid": udid,
            "name": info.name if info else "",
            "ios_version": info.ios_version if info else "",
            "connection_type": "USB",
        }
    except UnsupportedIosVersionError as e:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "ios_unsupported",
                "message": (
                    f"偵測到 iOS {e.version}，WalkSim-iOS 僅支援 "
                    f"iOS {UnsupportedIosVersionError.MIN_VERSION} 以上。"
                ),
                "ios_version": e.version,
                "min_version": UnsupportedIosVersionError.MIN_VERSION,
            },
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{udid}/connect")
async def disconnect_device(udid: str):
    """Disconnect a USB device and immediately stop any active walking session."""
    from main import app_state

    await app_state.handle_device_disconnected(
        udid,
        reason="user",
        message="使用者已手動中斷 USB 裝置連線。",
        clear_location=False,
    )
    return {"status": "disconnected", "udid": udid}


@router.get("/{udid}/info", response_model=DeviceInfo | None)
async def device_info(udid: str):
    dm = _dm()
    devices = await dm.discover_devices()
    for d in devices:
        if d.udid == udid:
            return d
    raise HTTPException(status_code=404, detail="Device not found")


# ── Paired USB devices ───────────────────────────────────

_UDID_RE = _re.compile(r"^(?:[0-9A-Fa-f]{8}-[0-9A-Fa-f]{16}|[0-9A-Fa-f]{40})$")


def _pair_record_dirs() -> tuple[_Path, _Path]:
    from pymobiledevice3.common import get_home_folder
    from pymobiledevice3.osu.os_utils import get_os_utils
    return get_home_folder(), _Path(get_os_utils().pair_record_path)


def _collect_pair_records() -> dict[str, dict]:
    home, apple = _pair_record_dirs()
    out: dict[str, dict] = {}

    def _add(udid: str, path: _Path) -> None:
        if not _UDID_RE.match(udid):
            return
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        entry = out.setdefault(udid, {"usb": [], "mtime": 0.0})
        entry["usb"].append(path)
        entry["mtime"] = max(entry["mtime"], mtime)

    for folder in (home, apple):
        try:
            for p in folder.glob("*.plist"):
                if not p.name.startswith("remote_"):
                    _add(p.stem, p)
        except OSError:
            logger.debug("Could not list USB pair records in %s", folder, exc_info=True)
    return out


@router.get("/paired")
async def list_paired_devices():
    from core.device_manager import _load_device_name_cache

    names = _load_device_name_cache()
    dm = _dm()
    records = _collect_pair_records()
    result = []
    for udid, entry in records.items():
        conn = dm._connections.get(udid)
        result.append({
            "udid": udid,
            "name": names.get(udid) or (getattr(conn, "name", None) if conn else None),
            "usb": bool(entry["usb"]),
            "connected": conn is not None,
            "last_used": int(entry["mtime"] * 1000),
        })
    result.sort(key=lambda d: d["last_used"], reverse=True)
    return {"devices": result}


@router.delete("/paired/{udid}")
async def unpair_device(udid: str):
    if not _UDID_RE.match(udid):
        raise HTTPException(status_code=400, detail={"code": "bad_udid", "message": "UDID 格式不正確"})

    dm = _dm()
    if udid in dm._connections:
        try:
            await disconnect_device(udid)
        except Exception:
            logger.exception("Unpair: disconnect failed for %s", udid)

    device_side = False
    try:
        from pymobiledevice3.usbmux import list_devices as _usbmux_list
        from pymobiledevice3.lockdown import create_using_usbmux
        usb_visible = any(
            d.serial == udid and getattr(d, "is_usb", True)
            for d in await asyncio.wait_for(_usbmux_list(), timeout=5)
        )
        if usb_visible:
            lockdown = await asyncio.wait_for(
                create_using_usbmux(serial=udid, autopair=False), timeout=10,
            )
            try:
                if lockdown.paired:
                    await asyncio.wait_for(lockdown.unpair(), timeout=10)
                    device_side = True
            finally:
                try:
                    await lockdown.close()
                except Exception:
                    pass
    except Exception:
        logger.info("Unpair: device-side unpair skipped for %s", udid, exc_info=True)

    try:
        from pymobiledevice3 import usbmux
        from pymobiledevice3.usbmux import PlistMuxConnection
        mux = await asyncio.wait_for(usbmux.create_mux(), timeout=5)
        try:
            if isinstance(mux, PlistMuxConnection):
                await mux.delete_pair_record(udid)
        finally:
            await mux.close()
    except Exception:
        logger.debug("Unpair: usbmux DeletePairRecord failed for %s", udid, exc_info=True)

    removed: list[str] = []
    failed: list[str] = []
    entry = _collect_pair_records().get(udid, {"usb": []})
    for p in entry["usb"]:
        try:
            p.unlink()
            removed.append(str(p))
        except FileNotFoundError:
            pass
        except OSError:
            failed.append(str(p))

    if failed:
        raise HTTPException(
            status_code=500,
            detail={"code": "unpair_files_locked", "message": "部分配對資料無法刪除", "files": failed},
        )
    return {"status": "unpaired", "udid": udid, "device_side": device_side}
