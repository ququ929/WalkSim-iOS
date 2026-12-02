"""
WalkSim-iOS Location Service

Provides a unified interface for iOS location simulation across different
iOS versions, wrapping pymobiledevice3's location simulation capabilities.

Disconnect policy (strict):
Any connection drop, socket error, or timeout immediately raises
``DeviceLostError`` without retrying or attempting background reconnection.
"""

from __future__ import annotations

import asyncio
import logging
import struct
from abc import ABC, abstractmethod

from pymobiledevice3.exceptions import ConnectionFailedError, ConnectionTerminatedError
from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
from pymobiledevice3.services.dvt.instruments.location_simulation import LocationSimulation
from pymobiledevice3.services.simulate_location import DtSimulateLocation

logger = logging.getLogger(__name__)

_CONNECTION_LOST_ERRORS = (
    ConnectionTerminatedError,
    ConnectionFailedError,
    OSError,
    EOFError,
    BrokenPipeError,
    ConnectionResetError,
    asyncio.TimeoutError,
)


class DeviceLostError(RuntimeError):
    """Raised immediately when a location service detects that the underlying
    USB device connection has dropped (e.g. USB cable unplugged or channel dead).
    Callers MUST stop walking immediately and mark the session disconnected
    without attempting background reconnection.
    """

    REASON_LOCKDOWN_DEAD = "lockdown_dead"
    REASON_DDI_MISSING = "ddi_missing"
    REASON_USB_GONE = "usb_gone"
    REASON_UNKNOWN = "unknown"

    def __init__(self, *args, reason: str = "unknown") -> None:
        super().__init__(*args)
        self.reason = reason


class LocationService(ABC):
    """Abstract base for persistent iOS location simulation services."""

    @abstractmethod
    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location to the given coordinates."""

    @abstractmethod
    async def clear(self) -> None:
        """Stop simulating and restore the real device location."""


class DvtLocationService(LocationService):
    """Location simulation for iOS 17+ devices via the persistent DVT
    LocationSimulation instrument.

    Never reconnects in the background: any dropped channel raises
    ``DeviceLostError`` immediately so the walking engine halts.
    """

    def __init__(self, dvt_provider: DvtProvider) -> None:
        self._dvt = dvt_provider
        self._location_sim: LocationSimulation | None = None
        self._active = False

    async def _ensure_instrument(self) -> LocationSimulation:
        """Lazily create, connect, and cache the LocationSimulation instrument."""
        if self._location_sim is None:
            self._location_sim = LocationSimulation(self._dvt)
            await self._location_sim.connect()
            logger.debug("DVT LocationSimulation instrument initialised and connected")
        return self._location_sim

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the DVT instrument channel."""
        try:
            sim = await self._ensure_instrument()
            await sim.set(lat, lng)
            self._active = True
            logger.debug("DVT location set to (%.6f, %.6f)", lat, lng)
        except _CONNECTION_LOST_ERRORS as exc:
            self._location_sim = None
            logger.warning(
                "DVT channel lost during set (%s: %s); raising DeviceLostError",
                type(exc).__name__, exc,
            )
            raise DeviceLostError(
                f"DVT connection lost: {exc}",
                reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
            ) from exc
        except DeviceLostError:
            raise
        except Exception:
            logger.exception("Failed to set DVT simulated location")
            raise

    async def clear(self) -> None:
        """Clear the simulated location via the DVT instrument channel."""
        if not self._active:
            logger.debug("DVT clear called but no simulation is active")
            return
        try:
            sim = await self._ensure_instrument()
            await sim.clear()
            self._active = False
            logger.info("DVT simulated location cleared")
        except _CONNECTION_LOST_ERRORS as exc:
            self._location_sim = None
            logger.warning(
                "DVT channel lost during clear (%s: %s); raising DeviceLostError",
                type(exc).__name__, exc,
            )
            raise DeviceLostError(
                f"DVT connection lost during clear: {exc}",
                reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
            ) from exc
        except DeviceLostError:
            raise
        except Exception:
            logger.exception("Failed to clear DVT simulated location")
            raise


class LegacyLocationService(LocationService):
    """Location simulation for iOS 16.x devices via DtSimulateLocation.

    Never retries or reconnects on connection failure: raises
    ``DeviceLostError`` immediately so the walking engine halts.
    """

    SERVICE_NAME = DtSimulateLocation.SERVICE_NAME
    _SEND_TIMEOUT_S = 3.0

    def __init__(self, lockdown_client) -> None:
        self._lockdown = lockdown_client
        self._active = False
        self._closing: set[asyncio.Task] = set()

    def _close_later(self, service) -> None:
        """Close a command connection without holding up the caller."""
        task = asyncio.create_task(service.close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    async def _send(self, *chunks: bytes) -> None:
        """Open a command connection and send ``chunks`` on it."""
        service = await self._lockdown.start_lockdown_developer_service(self.SERVICE_NAME)
        try:
            for chunk in chunks:
                await service.sendall(chunk)
        finally:
            self._close_later(service)

    async def _send_set(self, lat: float, lng: float) -> None:
        enc_lat = str(lat).encode()
        enc_lng = str(lng).encode()
        await self._send(
            struct.pack(">I", 0),
            struct.pack(">I", len(enc_lat)) + enc_lat,
            struct.pack(">I", len(enc_lng)) + enc_lng,
        )

    async def _send_clear(self) -> None:
        await self._send(struct.pack(">I", 1))

    async def set(self, lat: float, lng: float) -> None:
        """Simulate the device location using the legacy service."""
        try:
            await asyncio.wait_for(self._send_set(lat, lng), timeout=self._SEND_TIMEOUT_S)
            self._active = True
            logger.debug("Legacy location set to (%.6f, %.6f)", lat, lng)
        except _CONNECTION_LOST_ERRORS as exc:
            logger.warning(
                "Legacy location channel lost (%s: %s); raising DeviceLostError",
                type(exc).__name__, exc,
            )
            raise DeviceLostError(
                f"Legacy location push failed: {exc}",
                reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
            ) from exc
        except DeviceLostError:
            raise
        except Exception:
            logger.exception("Failed to set legacy simulated location")
            raise

    async def clear(self) -> None:
        """Clear the simulated location using the legacy service."""
        if not self._active:
            logger.debug("Legacy clear called but no simulation is active")
            return
        try:
            await asyncio.wait_for(self._send_clear(), timeout=self._SEND_TIMEOUT_S)
            self._active = False
            logger.info("Legacy simulated location cleared")
        except _CONNECTION_LOST_ERRORS as exc:
            logger.warning(
                "Legacy clear channel lost (%s: %s); raising DeviceLostError",
                type(exc).__name__, exc,
            )
            raise DeviceLostError(
                f"Legacy clear failed: {exc}",
                reason=DeviceLostError.REASON_LOCKDOWN_DEAD,
            ) from exc
        except DeviceLostError:
            raise
        except Exception:
            logger.exception("Failed to clear legacy simulated location")
            raise
