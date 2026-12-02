"""WalkSim-iOS USB Device Manager.

Handles pure-USB iOS device detection, connection lifecycle, iOS 17+ USB
CoreDeviceTunnelProxy establishment, and location service creation.
Wraps ``pymobiledevice3`` internals so the rest of the application never
touches low-level device APIs directly.

Pure-USB architecture:
- Discovers and connects exclusively to USB-attached iOS devices via usbmuxd.
- For iOS 17+, establishes a USB TCP tunnel via ``CoreDeviceTunnelProxy`` and
  opens ``RemoteServiceDiscoveryService`` (RSD) over it to access DVT services
  (requires Windows administrator privileges).
- For iOS 16.x, uses plain usbmux lockdown + ``LegacyLocationService``.
- Zero background auto-reconnect: any USB disconnect immediately halts walking.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Dict, Optional

from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.remote.remote_service_discovery import RemoteServiceDiscoveryService
from pymobiledevice3.remote.tunnel_service import CoreDeviceTunnelProxy
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.usbmux import list_devices

from config import DEVICE_NAMES_FILE
from models.schemas import DeviceInfo
from services.json_safe import safe_load_json, safe_write_json
from services.location_service import (
    DvtLocationService,
    LegacyLocationService,
    LocationService,
)

logger = logging.getLogger(__name__)


class UnsupportedIosVersionError(RuntimeError):
    """Raised when a connecting device's iOS version is below the minimum
    supported by WalkSim-iOS (currently 16.0)."""

    MIN_VERSION = "16.0"

    def __init__(self, version: str) -> None:
        self.version = version
        super().__init__(f"iOS {version} is not supported (requires {self.MIN_VERSION}+)")


def _parse_ios_version(version_string: str) -> tuple[int, ...]:
    """Convert an iOS version string like '17.4.1' into a comparable tuple."""
    try:
        return tuple(int(p) for p in version_string.split("."))
    except (ValueError, AttributeError):
        logger.warning("Unable to parse iOS version '%s', assuming 0.0", version_string)
        return (0, 0)


def _load_device_name_cache() -> Dict[str, str]:
    """Load the persisted UDID -> DeviceName map. Returns empty dict on any failure."""
    raw = safe_load_json(DEVICE_NAMES_FILE)
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items() if isinstance(v, str) and v}


def _remember_device_name(udid: str, name: str) -> None:
    """Persist a user-assigned DeviceName for *udid*."""
    if not udid or not name:
        return
    if name in ("iPhone", "iPad", "iPod touch", "Unknown"):
        return
    cache = _load_device_name_cache()
    if cache.get(udid) == name:
        return
    cache[udid] = name
    safe_write_json(DEVICE_NAMES_FILE, cache)


def _is_usb_entry(raw_device) -> bool:
    """Return True if a usbmuxd device entry represents a physical USB cable."""
    conn_type = getattr(raw_device, "connection_type", None)
    if conn_type is not None:
        return str(conn_type).upper() == "USB"
    return bool(getattr(raw_device, "is_usb", True))


@dataclass
class _ActiveConnection:
    """Internal bookkeeping for a single USB-connected iOS device."""

    udid: str
    lockdown: object  # LockdownClient or RemoteServiceDiscoveryService
    ios_version: str
    connection_type: str = "USB"
    name: str = "iPhone"
    dvt_provider: Optional[DvtProvider] = None
    tunnel_proxy: Optional[CoreDeviceTunnelProxy] = None
    tunnel_context: object = None  # async context manager for the USB tunnel
    rsd: Optional[RemoteServiceDiscoveryService] = None
    location_service: Optional[LocationService] = None
    usbmux_lockdown: object = None  # Original usbmux lockdown client (fallback & AMFI)


class DeviceManager:
    """Manages the full lifecycle of pure-USB iOS device connections."""

    def __init__(self) -> None:
        self._connections: Dict[str, _ActiveConnection] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Discovery (USB only)
    # ------------------------------------------------------------------

    async def discover_devices(self) -> list[DeviceInfo]:
        """Scan for iOS devices physically connected over USB (usbmuxd).

        Non-USB entries reported by usbmuxd are ignored. Does **not**
        establish any persistent connection.
        """
        devices: list[DeviceInfo] = []
        seen_udids: set[str] = set()

        try:
            raw_devices = await list_devices()
        except Exception:
            logger.exception("Failed to list USB usbmux devices")
            return devices

        for raw in raw_devices:
            try:
                if not _is_usb_entry(raw):
                    continue
                if raw.serial in seen_udids:
                    continue
                seen_udids.add(raw.serial)

                lockdown = await create_using_usbmux(serial=raw.serial)
                all_values = lockdown.all_values
                device_name = all_values.get("DeviceName", "Unknown")
                _remember_device_name(raw.serial, device_name)
                info = DeviceInfo(
                    udid=raw.serial,
                    name=device_name,
                    ios_version=all_values.get("ProductVersion", "0.0"),
                    connection_type="USB",
                    is_connected=raw.serial in self._connections,
                )
                # Query Developer Mode status (iOS 16+). Tolerate failure.
                try:
                    ver = _parse_ios_version(info.ios_version)
                    if ver >= (16, 0):
                        info.developer_mode_enabled = await lockdown.get_developer_mode_status()
                except Exception:
                    logger.debug("get_developer_mode_status failed for %s", raw.serial, exc_info=True)
                devices.append(info)
                logger.debug(
                    "Discovered USB device %s (%s) running iOS %s (connected=%s)",
                    info.name, info.udid, info.ios_version, info.is_connected,
                )
            except Exception:
                logger.exception("Failed to query USB device %s", getattr(raw, "serial", "?"))

        return devices

    # ------------------------------------------------------------------
    # Connection (USB only)
    # ------------------------------------------------------------------

    async def connect(self, udid: str) -> None:
        """Establish a USB connection appropriate for the device's iOS version.

        * **iOS 17+** -- USB TCP tunnel via CoreDeviceTunnelProxy + RSD.
        * **iOS 16.x** -- direct usbmux lockdown + legacy location service.
        """
        async with self._lock:
            if udid in self._connections:
                logger.info("Device %s is already connected", udid)
                return

        # Verify the requested UDID is physically present over USB
        try:
            raw_devices = await list_devices()
            usb_present = any(
                raw.serial == udid and _is_usb_entry(raw)
                for raw in raw_devices
            )
            if not usb_present:
                raise RuntimeError(
                    "找不到指定的 USB 裝置。請確認 iPhone 已透過 USB 傳輸線連接、解鎖螢幕並點選「信任這部電腦」。"
                )
        except RuntimeError:
            raise
        except Exception:
            logger.debug("Could not pre-verify USB presence for %s; proceeding with usbmux", udid)

        logger.info("Connecting to %s via USB", udid)

        try:
            lockdown = await create_using_usbmux(serial=udid)
        except Exception:
            logger.exception("Cannot create usbmux lockdown client for %s", udid)
            raise

        ios_version_str: str = lockdown.all_values.get("ProductVersion", "0.0")
        device_name: str = lockdown.all_values.get("DeviceName", "iPhone")
        _remember_device_name(udid, device_name)
        ver = _parse_ios_version(ios_version_str)

        if ver < (16, 0):
            logger.warning(
                "Refusing connect: %s reports iOS %s, below minimum %s",
                udid, ios_version_str, UnsupportedIosVersionError.MIN_VERSION,
            )
            raise UnsupportedIosVersionError(ios_version_str)

        if ver >= (17, 0):
            conn = await self._connect_tunnel(udid, lockdown, ios_version_str)
        else:
            conn = self._connect_legacy(udid, lockdown, ios_version_str)
        conn.connection_type = "USB"
        conn.name = device_name

        async with self._lock:
            self._connections[udid] = conn

        logger.info("Connected to %s (iOS %s) via USB", udid, ios_version_str)

    # -- iOS 17+ via USB CoreDeviceTunnelProxy -----------------------------

    async def _connect_tunnel(
        self, udid: str, lockdown, ios_version: str
    ) -> _ActiveConnection:
        """USB TCP tunnel for iOS 17+ using CoreDeviceTunnelProxy + RSD."""
        logger.debug("Establishing USB TCP tunnel for %s (iOS %s)", udid, ios_version)

        try:
            proxy = await CoreDeviceTunnelProxy.create(lockdown)
            tunnel_ctx = proxy.start_tcp_tunnel()
            tunnel_result = await tunnel_ctx.__aenter__()

            logger.info(
                "USB tunnel established for %s: %s:%s",
                udid, tunnel_result.address, tunnel_result.port,
            )

            rsd = RemoteServiceDiscoveryService((tunnel_result.address, tunnel_result.port))
            await rsd.connect()
            logger.info("RSD connected over USB for %s", udid)

            return _ActiveConnection(
                udid=udid,
                lockdown=rsd,
                ios_version=ios_version,
                connection_type="USB",
                tunnel_proxy=proxy,
                tunnel_context=tunnel_ctx,
                rsd=rsd,
                usbmux_lockdown=lockdown,
            )
        except Exception:
            logger.exception(
                "USB TCP tunnel failed for %s (iOS %s). "
                "Ensure WalkSim-iOS is running with Windows administrator privileges.",
                udid, ios_version,
            )
            raise RuntimeError(
                f"無法建立 USB 裝置通道（iOS {ios_version}）。"
                "請確認已透過 start.bat 以系統管理員身分啟動、已開啟 iPhone 開發者模式，"
                "並檢查 USB 傳輸線連線與「信任這部電腦」狀態。"
            )

    def _connect_legacy(
        self, udid: str, lockdown, ios_version: str
    ) -> _ActiveConnection:
        """Direct usbmux lockdown connection for iOS 16.x devices."""
        logger.info("Using legacy USB lockdown connection for %s (iOS %s)", udid, ios_version)
        return _ActiveConnection(
            udid=udid,
            lockdown=lockdown,
            ios_version=ios_version,
            connection_type="USB",
            usbmux_lockdown=lockdown,
        )

    # ------------------------------------------------------------------
    # Disconnection
    # ------------------------------------------------------------------

    async def disconnect(self, udid: str, *, clear_location: bool = True) -> None:
        """Tear down the USB connection and clean up resources for *udid*."""
        async with self._lock:
            conn = self._connections.pop(udid, None)

        if conn is None:
            logger.warning("Disconnect requested for unknown device %s", udid)
            return

        if clear_location and conn.location_service is not None:
            try:
                await conn.location_service.clear()
            except Exception:
                logger.exception("Error clearing location on disconnect for %s", udid)

        if conn.dvt_provider is not None:
            try:
                await conn.dvt_provider.__aexit__(None, None, None)
            except Exception:
                logger.exception("Error closing DvtProvider for %s", udid)

        if conn.rsd is not None:
            try:
                await conn.rsd.close()
            except Exception:
                logger.exception("Error closing RSD for %s", udid)

        if conn.tunnel_context is not None:
            try:
                await conn.tunnel_context.__aexit__(None, None, None)
            except Exception:
                logger.exception("Error closing USB tunnel for %s", udid)

        if conn.tunnel_proxy is not None:
            try:
                conn.tunnel_proxy.close()
            except Exception:
                logger.exception("Error closing USB tunnel proxy for %s", udid)

        logger.info("Disconnected USB device %s", udid)

    # ------------------------------------------------------------------
    # Location service
    # ------------------------------------------------------------------

    async def get_location_service(self, udid: str) -> LocationService:
        """Return a cached ``LocationService`` instance for the connected USB device."""
        async with self._lock:
            conn = self._connections.get(udid)

        if conn is None:
            raise RuntimeError(
                f"Device {udid} is not connected. Call connect() first."
            )

        if conn.location_service is not None:
            return conn.location_service

        ver = _parse_ios_version(conn.ios_version)
        if ver >= (17, 0):
            loc = await self._create_dvt_location_service(conn)
        else:
            loc = await self._create_legacy_location_service(conn)
        conn.location_service = loc
        return loc

    async def _ensure_personalized_ddi_mounted(self, conn: _ActiveConnection) -> None:
        """Check whether the Personalized DDI is mounted on the iPhone."""
        peer_info = getattr(conn.lockdown, "peer_info", None)
        services = peer_info.get("Services") if isinstance(peer_info, dict) else None
        if isinstance(services, dict) and DvtProvider.RSD_SERVICE_NAME in services:
            logger.info(
                "DVT service %s advertised on %s; developer services available",
                DvtProvider.RSD_SERVICE_NAME, conn.udid,
            )
            try:
                from api.websocket import broadcast
                await broadcast("ddi_mounted", {"udid": conn.udid})
            except Exception:
                pass
            return

        try:
            from pymobiledevice3.services.mobile_image_mounter import MobileImageMounterService
        except ImportError as exc:
            logger.warning(
                "pymobiledevice3 mobile_image_mounter not importable (%s: %s); "
                "skipping DDI status check", type(exc).__name__, exc,
            )
            return

        mounted = False
        try:
            mounter = MobileImageMounterService(lockdown=conn.lockdown)
            try:
                await mounter.connect()
                mounted = await mounter.is_image_mounted("Personalized")
            finally:
                try:
                    await mounter.close()
                except Exception:
                    pass
        except Exception:
            logger.warning("Could not query DDI mount status on %s", conn.udid, exc_info=True)
            return

        if mounted:
            logger.info("Personalized DDI already mounted on %s; DVT should work", conn.udid)
            try:
                from api.websocket import broadcast
                await broadcast("ddi_mounted", {"udid": conn.udid})
            except Exception:
                pass
            return

        logger.warning(
            "Personalized DDI is NOT mounted on %s. Please mount DDI first, then reconnect.",
            conn.udid,
        )
        try:
            from api.websocket import broadcast
            await broadcast("ddi_not_mounted", {
                "udid": conn.udid,
                "hint": (
                    "iPhone 上未偵測到 DDI。請先為這支 iPhone 掛載一次 DDI（Developer Disk Image），"
                    "再重新連接 WalkSim-iOS；或先重開 iPhone 後再試。"
                ),
            })
        except Exception:
            pass

    async def _ensure_classic_ddi_mounted(self, conn: _ActiveConnection) -> None:
        """Best-effort Developer Disk Image mount for iOS 16.x devices."""
        try:
            import pymobiledevice3.services.mobile_image_mounter as mim
        except ImportError as exc:
            logger.warning(
                "mobile_image_mounter not importable for classic DDI (%s: %s); "
                "skipping classic DDI mount",
                type(exc).__name__, exc,
            )
            return

        mounter_cls = getattr(mim, "MobileImageMounterService", None)
        if mounter_cls is not None:
            try:
                mounter = mounter_cls(lockdown=conn.lockdown)
                try:
                    await mounter.connect()
                    if await mounter.is_image_mounted("Developer"):
                        logger.debug("Classic DDI already mounted on %s", conn.udid)
                        return
                finally:
                    try:
                        await mounter.close()
                    except Exception:
                        pass
            except Exception:
                logger.warning("Could not query classic DDI mount state", exc_info=True)

        mount_fn = None
        for name in ("auto_mount_developer", "auto_mount", "auto_mount_disk_image"):
            candidate = getattr(mim, name, None)
            if callable(candidate):
                mount_fn = candidate
                break
        if mount_fn is None:
            logger.warning("No classic DDI auto-mount helper found; continuing without mount")
            return

        logger.info("Classic DDI not mounted on %s; attempting auto-mount", conn.udid)
        try:
            from api.websocket import broadcast
            await broadcast("ddi_mounting", {"udid": conn.udid})
        except Exception:
            pass

        mounted = False
        try:
            await asyncio.wait_for(mount_fn(conn.lockdown), timeout=120.0)
            mounted = True
            logger.info("Classic DDI mounted successfully for %s", conn.udid)
        except Exception:
            logger.warning("Classic DDI auto-mount failed for %s", conn.udid, exc_info=True)
        finally:
            try:
                from api.websocket import broadcast
                event = "ddi_mounted" if mounted else "ddi_mount_failed"
                payload = {"udid": conn.udid}
                if not mounted:
                    payload["error"] = "Classic DDI mount failed"
                await broadcast(event, payload)
            except Exception:
                pass

    async def _create_dvt_location_service(
        self, conn: _ActiveConnection
    ) -> LocationService:
        """Open a DVT provider over USB RSD and return ``DvtLocationService``."""
        try:
            await self._ensure_personalized_ddi_mounted(conn)
        except Exception:
            logger.warning("DDI check failed; DVT may still fail", exc_info=True)

        try:
            dvt = DvtProvider(conn.lockdown)
            await dvt.__aenter__()
            conn.dvt_provider = dvt
            logger.debug("DVT provider opened for %s", conn.udid)
            return DvtLocationService(dvt)
        except Exception as dvt_exc:
            logger.warning(
                "DVT location service failed for %s (%s). Falling back to "
                "legacy DtSimulateLocation over usbmux lockdown.",
                conn.udid, dvt_exc,
            )
            try:
                legacy_lockdown = conn.usbmux_lockdown or conn.lockdown
                legacy = LegacyLocationService(legacy_lockdown)
                logger.info("Using LegacyLocationService fallback for %s", conn.udid)
                return legacy
            except Exception:
                logger.exception(
                    "Both DVT and legacy location services failed for %s", conn.udid
                )
                raise dvt_exc

    async def _create_legacy_location_service(
        self, conn: _ActiveConnection
    ) -> LegacyLocationService:
        """Build the legacy location service for iOS 16.x USB devices."""
        try:
            await self._ensure_classic_ddi_mounted(conn)
        except Exception:
            logger.warning("Classic DDI auto-mount failed; legacy location may still fail", exc_info=True)
        logger.info("Using LegacyLocationService for %s", conn.udid)
        return LegacyLocationService(conn.lockdown)

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @property
    def connected_udids(self) -> list[str]:
        """Return the UDIDs of all currently connected USB devices."""
        return list(self._connections.keys())

    def is_connected(self, udid: str) -> bool:
        """Check whether a USB device is currently connected."""
        return udid in self._connections

    def get_connection_type(self, udid: str) -> str:
        """Return ``'USB'`` for a connected device."""
        conn = self._connections.get(udid)
        return conn.connection_type if conn else "USB"

    async def disconnect_all(self) -> None:
        """Disconnect every active USB device."""
        udids = list(self._connections.keys())
        for udid in udids:
            await self.disconnect(udid)
        logger.info("All USB devices disconnected")
